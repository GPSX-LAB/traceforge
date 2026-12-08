#!/usr/bin/env python3
"""Multi-run (perturbation ensemble) evaluation for the staged router.

Two tiers, both resumable (finished runs are skipped):

* ``fast``  route-only: export stripped IRs once (``export-irs``, needs KiCad Python),
  then run ``router-cli route --staged --perturb-seed S`` N times per IR and report
  median / IQR of route-time metrics.
* ``full``  scorecard: run ``oss_scorecard.py --perturb-seed S`` N times per board/mode
  (pour closure, gloss, KiCad DRC, renders) and report gate pass rate + medians.

``report`` merges both tiers into ``summary.json`` + ``summary.md`` and, given
``--baseline <summary.json>``, adds comparison columns. A change counts as a real
improvement only when its median is better than the baseline median *and* lies outside
the baseline IQR; any drop in gate pass rate is a regression.

Typical flow (from repo root)::

    PY=/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3
    $PY benchmarks/multi_run_eval.py export-irs --out $RUN --queue compact
    $PY benchmarks/multi_run_eval.py fast --out $RUN --seeds 1-8 --jobs 3
    $PY benchmarks/multi_run_eval.py full --out $RUN --seeds 1-3 --jobs 3
    $PY benchmarks/multi_run_eval.py report --out $RUN --label 940daff
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import pathlib
import re
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

THIS_DIR = pathlib.Path(__file__).resolve().parent
ROUTER_ROOT = THIS_DIR.parent
ADAPTER_DIR = ROUTER_ROOT / "adapters" / "kicad-python"
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

from router_paths import (  # noqa: E402
    OSS_CORPUS_DIR as OSS_DIR,
    OSS_MANIFEST as DEFAULT_MANIFEST,
    find_router_bin,
)

SCORECARD = OSS_DIR / "oss_scorecard.py"
_MAC_KICAD_PY = pathlib.Path(
    "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3"
)
KICAD_PY = _MAC_KICAD_PY if _MAC_KICAD_PY.exists() else pathlib.Path(sys.executable)
GND_RE = re.compile(r"(?i)^(/)?(a|d|p|s)?gnd")

# metric -> +1 when higher is better, -1 when lower is better
FAST_METRICS = {
    "vias": -1,
    "wirelength_mm": -1,
    "unrouted": -1,
    "split_plane_segs": -1,
    "ref_plane_segs": -1,
    "inner_signal_segs": -1,
    "signal_vias": -1,
    "plane_net_vias": -1,
    "multi_task_net_vias": -1,
    "t3_unrouted": -1,
    "t4c_tasks": -1,
    "bus_parallel_ratio": +1,
    "elapsed_s": -1,
}
FULL_METRICS = {
    "via_count": -1,
    "total_track_length_mm": -1,
    "split_plane_tracks": -1,
    "ref_plane_tracks": -1,
    "avg_detour_ratio": -1,
    "elapsed_s": -1,
}


# --------------------------------------------------------------------------- helpers
def _parse_seeds(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def _load_manifest(path: pathlib.Path) -> dict[str, Any]:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _find_router_bin(explicit: str | None) -> pathlib.Path:
    return find_router_bin(explicit, allow_debug=False)


def _dist(values: list[float]) -> dict[str, Any]:
    vals = sorted(float(v) for v in values)
    if not vals:
        return {"n": 0}
    if len(vals) == 1:
        q1 = q3 = vals[0]
    else:
        q1, _, q3 = statistics.quantiles(vals, n=4, method="inclusive")
    return {
        "n": len(vals),
        "median": round(statistics.median(vals), 4),
        "q1": round(q1, 4),
        "q3": round(q3, 4),
        "min": round(vals[0], 4),
        "max": round(vals[-1], 4),
    }


def _layer_roles(ir: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {int(l["id"]): l for l in ir.get("layers", [])}


def _plane_nets(ir: dict[str, Any]) -> set[str]:
    nets = {z.get("net", "") for z in ir.get("zones", []) if z.get("net") and not z.get("is_keepout")}
    nets |= {n for n in nets if n}
    return {n for n in nets if n}


def _is_plane_net(net: str, plane_nets: set[str]) -> bool:
    return net in plane_nets or bool(GND_RE.match(net or ""))


def _copper_stats(tracks: list[dict], vias: list[dict], ir: dict[str, Any]) -> dict[str, Any]:
    roles = _layer_roles(ir)
    pnets = _plane_nets(ir)
    tasks_per_net: dict[str, int] = {}
    for t in ir.get("tasks", []):
        tasks_per_net[t["net"]] = tasks_per_net.get(t["net"], 0) + 1
    multi = {n for n, c in tasks_per_net.items() if c >= 3}
    segs = {"outer_segs": 0, "inner_signal_segs": 0, "split_plane_segs": 0, "ref_plane_segs": 0}
    length = 0.0
    for tr in tracks:
        lay = roles.get(int(tr.get("layer_id", -1)), {})
        role = lay.get("role", "signal")
        if role == "reference_plane":
            segs["ref_plane_segs"] += 1
        elif role == "split_power_plane":
            segs["split_plane_segs"] += 1
        elif lay.get("is_outer", False):
            segs["outer_segs"] += 1
        else:
            segs["inner_signal_segs"] += 1
        s, e = tr["start"], tr["end"]
        length += ((s["x"] - e["x"]) ** 2 + (s["y"] - e["y"]) ** 2) ** 0.5
    plane_v = sum(1 for v in vias if _is_plane_net(v.get("net", ""), pnets))
    out = dict(segs)
    out.update({
        "tracks": len(tracks),
        "wirelength_mm": round(length, 3),
        "vias": len(vias),
        "plane_net_vias": plane_v,
        "signal_vias": len(vias) - plane_v,
        "multi_task_net_vias": sum(1 for v in vias if v.get("net") in multi),
    })
    return out


# --------------------------------------------------------------------------- export
def cmd_export_irs(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(OSS_DIR))
    import oss_scorecard as sc  # noqa: E402  (needs KiCad Python)
    import pcbnew  # noqa: E402

    out = pathlib.Path(args.out).resolve()
    ir_dir = out / "irs"
    ir_dir.mkdir(parents=True, exist_ok=True)
    manifest = _load_manifest(pathlib.Path(args.manifest))
    jobs: list[tuple[str, str, pathlib.Path, dict[str, Any]]] = []
    for b in manifest.get("boards", []):
        if args.boards:
            if b["id"] not in args.boards:
                continue
        elif args.queue != "all" and b.get("queue", "compact") != args.queue:
            continue
        for mode in args.modes:
            jobs.append((b["id"], mode, sc.CACHE_DIR / b["id"] / b["pcb_relpath"], b))


    index_path = ir_dir / "index.json"
    index = json.loads(index_path.read_text()) if index_path.exists() else {}
    for bid, mode, src, entry in jobs:
        key = "%s__%s" % (bid, mode)
        ir_path = ir_dir / ("%s.ir.json" % key)
        if ir_path.exists() and key in index and not args.force:
            print("[export] cached %s" % key)
            continue
        if not src.exists():
            print("[export] MISSING %s (%s)" % (key, src), file=sys.stderr)
            continue
        t0 = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="mre_%s_" % key) as td:
            tdp = pathlib.Path(td)
            staged = sc.stage_board_triplet(src, tdp)
            board = pcbnew.LoadBoard(str(staged))
            oracle_ir, _ = sc.export_board_to_ir(staged, include_tasks=False)
            nwo = sc.extract_net_width_intent(board, staged)
            keep_locked = bool(entry.get("s2_keep_locked", True))
            box = sc._select_s1_window(board, entry.get("s1_mask", {})) if mode == "s1" else None
            removed = sc._strip_tracks_in_box(board, box, keep_locked=keep_locked)
            sc.save_filled_board(board, staged)
            ir, _ = sc.export_board_to_ir(staged, include_tasks=True, net_width_overrides=nwo)
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        ost = _copper_stats(oracle_ir.get("tracks", []), oracle_ir.get("vias", []), ir)
        kept = _copper_stats(ir.get("tracks", []), ir.get("vias", []), ir)
        scope = {k: (round(ost[k] - kept[k], 3) if isinstance(ost[k], (int, float)) else ost[k]) for k in ost}
        index[key] = {
            "board": bid,
            "queue": entry.get("queue", "compact"),
            "mode": mode,
            "src": str(src),
            "layers": len([l for l in ir.get("layers", []) if l.get("role") != "keepout"]),
            "layer_roles": {l["name"]: l["role"] for l in ir.get("layers", [])},
            "tasks": len(ir.get("tasks", [])),
            "stripped_items": removed,
            "mask_box_mm": list(box) if box else None,
            "oracle_scope": scope,
            "export_s": round(time.perf_counter() - t0, 2),
        }
        index_path.write_text(json.dumps(index, indent=1), encoding="utf-8")
        print("[export] %s tasks=%d stripped=%d oracle_scope_vias=%s (%.1fs)" % (
            key, index[key]["tasks"], removed, scope.get("vias"), index[key]["export_s"]))
    return 0


# --------------------------------------------------------------------------- fast tier
def _summarize_route(route_out: pathlib.Path, ir: dict[str, Any]) -> dict[str, Any]:
    res = json.loads(route_out.read_text(encoding="utf-8"))
    m = res.get("metrics", {})
    st = _copper_stats(res.get("committed_tracks", []), res.get("committed_vias", []), ir)
    audits = {a.get("stage"): a for a in res.get("stage_audits", [])}
    t3 = audits.get("T3_bus", {})
    t4c = audits.get("T4C_escape_fallback", {})
    out = {
        "vias": int(m.get("total_vias", st["vias"])),
        "wirelength_mm": round(float(m.get("total_wirelength_mm", st["wirelength_mm"])), 3),
        "routed": int(m.get("routed", 0)),
        "unrouted": int(m.get("unrouted", 0)),
        "bus_groups_count": int(m.get("bus_groups_count", 0)),
        "bus_parallel_ratio": round(float(m.get("bus_parallel_ratio", 0.0)), 4),
        "t3_unrouted": int(t3.get("tasks_unrouted", 0)),
        "t4c_tasks": int(t4c.get("tasks_in", 0)),
        "t4c_split_segs": int(t4c.get("split_plane_tracks_added", 0)),
        "stage_vias": {k: int(v.get("added_vias", 0)) for k, v in audits.items()},
    }
    for k in ("split_plane_segs", "ref_plane_segs", "inner_signal_segs", "outer_segs",
              "signal_vias", "plane_net_vias", "multi_task_net_vias"):
        out[k] = st[k]
    return out


def _run_fast_one(router_bin: pathlib.Path, ir_path: pathlib.Path, seed: int | None,
                  run_path: pathlib.Path, timeout: int, ir: dict[str, Any], keep_route: bool) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mre_fast_") as td:
        out_json = pathlib.Path(td) / "route_out.json"
        cmd = [str(router_bin), "route", "--staged", "--input", str(ir_path), "--output", str(out_json)]
        if seed is not None:
            cmd += ["--perturb-seed", str(seed)]
        t0 = time.perf_counter()
        rec: dict[str, Any] = {"seed": seed, "cmd": " ".join(cmd[1:])}
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            rec["returncode"] = proc.returncode
            if proc.returncode != 0 or not out_json.exists():
                rec["status"] = "error"
                rec["stderr_tail"] = proc.stderr[-800:]
            else:
                rec["status"] = "ok"
                rec.update(_summarize_route(out_json, ir))
                if keep_route:
                    run_path.with_suffix(".route.json").write_bytes(out_json.read_bytes())
        except subprocess.TimeoutExpired:
            rec["status"] = "timeout"
        rec["elapsed_s"] = round(time.perf_counter() - t0, 2)
    run_path.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    return rec


def cmd_fast(args: argparse.Namespace) -> int:
    out = pathlib.Path(args.out).resolve()
    ir_dir = out / "irs"
    index = json.loads((ir_dir / "index.json").read_text())
    router_bin = _find_router_bin(args.router_bin)
    seeds: list[int | None] = list(_parse_seeds(args.seeds))
    if not args.no_unperturbed:
        seeds = [None] + seeds
    keys = [k for k in sorted(index) if not args.keys or k in args.keys]
    if not args.keys and args.queue != "all":
        keys = [k for k in keys if index[k].get("queue", "compact") == args.queue]
    irs = {k: json.loads((ir_dir / ("%s.ir.json" % k)).read_text()) for k in keys}
    work = []
    for k in keys:
        d = out / "fast" / k
        d.mkdir(parents=True, exist_ok=True)
        for s in seeds:
            rp = d / ("seed_%s.json" % ("none" if s is None else s))
            if rp.exists() and not args.force:
                continue
            work.append((k, s, rp))
    # Longest boards first so the pool drains evenly.
    work.sort(key=lambda w: -index[w[0]]["tasks"])
    print("[fast] %d runs pending over %d IRs, jobs=%d" % (len(work), len(keys), args.jobs))
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = {
            ex.submit(_run_fast_one, router_bin, ir_dir / ("%s.ir.json" % k), s, rp, args.timeout, irs[k],
                      args.keep_route and s is None): (k, s)
            for k, s, rp in work
        }
        for f in cf.as_completed(futs):
            k, s = futs[f]
            r = f.result()
            print("[fast] %-28s seed=%-4s %-7s vias=%s len=%s unrouted=%s split=%s %ss" % (
                k, s, r.get("status"), r.get("vias"), r.get("wirelength_mm"), r.get("unrouted"),
                r.get("split_plane_segs"), r.get("elapsed_s")), flush=True)
    return 0


# --------------------------------------------------------------------------- full tier
def _run_full_one(board: str, mode: str, seed: int, run_dir: pathlib.Path, timeout: int,
                  manifest: str) -> dict[str, Any]:
    run_dir.mkdir(parents=True, exist_ok=True)
    report = run_dir / ("seed_%d.json" % seed)
    cmd = [str(KICAD_PY), str(SCORECARD), "--manifest", manifest, "--mode", mode, "--board", board,
           "--fab-profile", "jlc", "--render-dir", str(run_dir / ("renders_seed%d" % seed)),
           "--output", str(report), "--perturb-seed", str(seed)]
    t0 = time.perf_counter()
    rec: dict[str, Any] = {"board": board, "mode": mode, "seed": seed}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        rec["returncode"] = proc.returncode
        rec["status"] = "ok" if proc.returncode == 0 and report.exists() else "error"
        if rec["status"] != "ok":
            rec["stderr_tail"] = proc.stderr[-1500:]
    except subprocess.TimeoutExpired:
        rec["status"] = "timeout"
    rec["wall_s"] = round(time.perf_counter() - t0, 2)
    (run_dir / ("seed_%d.status.json" % seed)).write_text(json.dumps(rec, indent=1), encoding="utf-8")
    return rec


def cmd_full(args: argparse.Namespace) -> int:
    out = pathlib.Path(args.out).resolve()
    manifest = _load_manifest(pathlib.Path(args.manifest))
    seeds = _parse_seeds(args.seeds)
    work = []
    for b in manifest.get("boards", []):
        if args.boards:
            if b["id"] not in args.boards:
                continue
        elif args.queue != "all" and b.get("queue", "compact") != args.queue:
            continue
        modes = args.modes or (["s1", "s2"] if int(b.get("lesson", 99)) <= 4 else ["s2"])
        for mode in modes:
            d = out / "full" / ("%s__%s" % (b["id"], mode))
            for s in seeds:
                st = d / ("seed_%d.status.json" % s)
                if st.exists() and not args.force:
                    continue
                work.append((b["id"], mode, s, d))
    print("[full] %d runs pending, jobs=%d" % (len(work), args.jobs))
    with cf.ThreadPoolExecutor(max_workers=args.jobs) as ex:
        futs = {ex.submit(_run_full_one, b, m, s, d, args.timeout, str(pathlib.Path(args.manifest).resolve())): (b, m, s)
                for b, m, s, d in work}
        for f in cf.as_completed(futs):
            r = f.result()
            print("[full] %-24s %s seed=%d %s %ss" % (r["board"], r["mode"], r["seed"], r["status"], r["wall_s"]),
                  flush=True)
    return 0


# --------------------------------------------------------------------------- timing probe
PROBE_STAGE_FIELDS = ("tasks_in", "tasks_routed", "tasks_unrouted", "added_vias", "smd_vip_count")


def _run_probe_one(router_bin: pathlib.Path, ir_path: pathlib.Path, ir: dict[str, Any], seed: int | None,
                   rec_path: pathlib.Path, stage_dir: pathlib.Path, timeout: int) -> dict[str, Any]:
    out_json = stage_dir / "route_out.json"
    stage_dir.mkdir(parents=True, exist_ok=True)
    cmd = [str(router_bin), "route", "--staged", "--stage-dir", str(stage_dir), "--input", str(ir_path),
           "--output", str(out_json)]
    if seed is not None:
        cmd += ["--perturb-seed", str(seed)]
    t0 = time.perf_counter()
    rec: dict[str, Any] = {"seed": seed, "cmd": " ".join(cmd[1:])}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        rec["returncode"] = proc.returncode
        if proc.returncode != 0 or not out_json.exists():
            rec["status"] = "error"
            rec["stderr_tail"] = proc.stderr[-800:]
        else:
            rec["status"] = "ok"
            rec.update(_summarize_route(out_json, ir))
            audits_path = stage_dir / "stage_audits.json"
            if audits_path.exists():
                try:
                    audits = json.loads(audits_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    audits = []
                if isinstance(audits, dict):
                    audits = list(audits.values())
                rec["stage_timings"] = [
                    {k: a.get(k) for k in ("stage", "elapsed_ms") + PROBE_STAGE_FIELDS}
                    for a in audits if isinstance(a, dict)
                ]
    except subprocess.TimeoutExpired:
        rec["status"] = "timeout"
    rec["elapsed_s"] = round(time.perf_counter() - t0, 2)
    rec_path.write_text(json.dumps(rec, indent=1), encoding="utf-8")
    return rec


def cmd_probe(args: argparse.Namespace) -> int:
    out = pathlib.Path(args.out).resolve()
    ir_dir = out / "irs"
    index = json.loads((ir_dir / "index.json").read_text())
    router_bin = _find_router_bin(args.router_bin)
    seeds: list[int | None] = [None] if args.seeds == "none" else list(_parse_seeds(args.seeds))
    keys = [k for k in sorted(index) if not args.keys or k in args.keys]
    if not args.keys and args.queue != "all":
        keys = [k for k in keys if index[k].get("queue", "compact") == args.queue]
    work = []
    for k in keys:
        d = out / "probe" / k
        d.mkdir(parents=True, exist_ok=True)
        for s in seeds:
            rp = d / ("seed_%s.json" % ("none" if s is None else s))
            if rp.exists() and not args.force:
                continue
            work.append((k, s, rp))
    work.sort(key=lambda w: -index[w[0]]["tasks"])
    print("[probe] %d runs pending over %d IRs (sequential, timeout=%ds)" % (len(work), len(keys), args.timeout))
    irs = {k: json.loads((ir_dir / ("%s.ir.json" % k)).read_text()) for k in keys}
    for k, s, rp in work:
        stage_dir = rp.parent / ("stage_%s" % ("none" if s is None else s))
        rec = _run_probe_one(router_bin, ir_dir / ("%s.ir.json" % k), irs[k], s, rp, stage_dir, args.timeout)
        print("[probe] %-28s seed=%-4s %-7s %ss" % (k, s, rec.get("status"), rec.get("elapsed_s")), flush=True)

    rows = []
    for k in keys:
        d = out / "probe" / k
        for s in seeds:
            rp = d / ("seed_%s.json" % ("none" if s is None else s))
            if not rp.exists():
                continue
            r = json.loads(rp.read_text(encoding="utf-8"))
            top = sorted(r.get("stage_timings", []), key=lambda a: -(a.get("elapsed_ms") or 0))[:3]
            rows.append((
                k, s, index[k].get("tasks"), index[k].get("layers"), r.get("status"), r.get("elapsed_s"),
                r.get("unrouted"), r.get("ref_plane_segs"), int((r.get("stage_timings") or [{}])[-1].get("smd_vip_count") or 0),
                "PASS" if r.get("status") == "ok" and (r.get("elapsed_s") or 1e9) < 300 else "FAIL",
                ", ".join("%s=%.0fms" % (a.get("stage"), a.get("elapsed_ms") or 0) for a in top) or "-",
            ))
    print("\n%-28s %-5s %6s %3s %-8s %8s %8s %9s %8s %-5s %s" % (
        "key", "seed", "tasks", "L", "status", "elapsed_s", "unrouted", "ref_plane", "smd_vip", "<300s", "top stages"))
    for row in rows:
        print("%-28s %-5s %6s %3s %-8s %8s %8s %9s %8s %-5s %s" % row)
    return 0


# --------------------------------------------------------------------------- report
def _full_row(rep: dict[str, Any], roles: dict[str, str]) -> dict[str, Any]:
    b = rep["boards"][0]
    am = b.get("after_metrics", {})
    ad = b.get("after_drc", {})
    split = ref = 0
    for lname, cnt in am.get("tracks_by_layer", {}).items():
        canon = lname.split(" ")[0]
        role = roles.get(canon) or roles.get(lname)
        if role == "split_power_plane":
            split += cnt
        elif role == "reference_plane":
            ref += cnt
    return {
        "gate_passed": bool(b.get("gate_passed")),
        "fatal": ad.get("kicad_fatal_routing_drc"),
        "unconnected": ad.get("kicad_unconnected"),
        "dangling": ad.get("kicad_dangling_drc"),
        "silk": ad.get("kicad_silkscreen_drc"),
        "diff_fn": ad.get("rust_diff_false_negative_count"),
        "smd_vip": sum(int(a.get("smd_vip_count", 0)) for a in b.get("stage_audits", [])),
        "jlc_ready": b.get("after_jlc_dfm", {}).get("jlc_standard_ready"),
        "via_count": am.get("via_count"),
        "total_track_length_mm": am.get("total_track_length_mm"),
        "split_plane_tracks": split,
        "ref_plane_tracks": ref,
        "avg_detour_ratio": am.get("avg_detour_ratio"),
        "elapsed_s": b.get("elapsed_s"),
        "oracle_vias": b.get("oracle_metrics", {}).get("via_count"),
        "oracle_len": b.get("oracle_metrics", {}).get("total_track_length_mm"),
    }


def _verdict(metric: str, sign: int, cand: dict[str, Any], base: dict[str, Any]) -> str:
    if not cand.get("n") or not base.get("n"):
        return "n/a"
    cm, bm = cand["median"], base["median"]
    better = (cm - bm) * sign > 0
    worse = (cm - bm) * sign < 0
    outside = cm < base["q1"] or cm > base["q3"]
    if better and outside:
        return "improved"
    if worse and outside:
        return "regressed"
    return "noise"


def cmd_report(args: argparse.Namespace) -> int:
    out = pathlib.Path(args.out).resolve()
    index = json.loads((out / "irs" / "index.json").read_text()) if (out / "irs" / "index.json").exists() else {}
    summary: dict[str, Any] = {"label": args.label, "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "fast": {}, "full": {}}
    for kd in sorted((out / "fast").glob("*")) if (out / "fast").exists() else []:
        runs = [json.loads(p.read_text()) for p in sorted(kd.glob("seed_*.json")) if not p.name.endswith(".route.json")]
        ok = [r for r in runs if r.get("status") == "ok" and r.get("seed") is not None]
        ref = next((r for r in runs if r.get("seed") is None), None)
        entry = {
            "runs": len([r for r in runs if r.get("seed") is not None]),
            "ok": len(ok),
            "failed": [{"seed": r.get("seed"), "status": r.get("status")} for r in runs
                       if r.get("status") != "ok"],
            "unperturbed": {k: ref.get(k) for k in FAST_METRICS} if ref and ref.get("status") == "ok" else None,
            "dist": {m: _dist([r[m] for r in ok if r.get(m) is not None]) for m in FAST_METRICS},
            "oracle_scope": index.get(kd.name, {}).get("oracle_scope"),
            "tasks": index.get(kd.name, {}).get("tasks"),
            "layers": index.get(kd.name, {}).get("layers"),
        }
        summary["fast"][kd.name] = entry
    for kd in sorted((out / "full").glob("*")) if (out / "full").exists() else []:
        roles = index.get(kd.name, {}).get("layer_roles", {})
        if not roles:
            for k, v in index.items():
                if v.get("board") == kd.name.split("__")[0]:
                    roles = v.get("layer_roles", {})
                    break
        rows, statuses = [], []
        for sp in sorted(kd.glob("seed_*.status.json")):
            st = json.loads(sp.read_text())
            statuses.append(st)
            rp = kd / ("seed_%d.json" % st["seed"])
            if st.get("status") == "ok" and rp.exists():
                row = _full_row(json.loads(rp.read_text()), roles)
                row["seed"] = st["seed"]
                rows.append(row)
        n = len(statuses)
        passed = sum(1 for r in rows if r["gate_passed"])
        summary["full"][kd.name] = {
            "runs": n,
            "gate_pass": passed,
            "gate_pass_rate": round(passed / n, 3) if n else None,
            "failed_runs": [{"seed": s["seed"], "status": s["status"]} for s in statuses if s.get("status") != "ok"],
            "rows": rows,
            "dist": {m: _dist([r[m] for r in rows if r.get(m) is not None]) for m in FULL_METRICS},
        }

    base = json.loads(pathlib.Path(args.baseline).read_text()) if args.baseline else None
    if base:
        summary["baseline_label"] = base.get("label")
        for k, e in summary["fast"].items():
            b = base.get("fast", {}).get(k)
            if b:
                e["vs_baseline"] = {m: {"base_median": b["dist"][m].get("median"),
                                        "verdict": _verdict(m, s, e["dist"][m], b["dist"][m])}
                                    for m, s in FAST_METRICS.items()}
        for k, e in summary["full"].items():
            b = base.get("full", {}).get(k)
            if b:
                v = {m: {"base_median": b["dist"][m].get("median"),
                         "verdict": _verdict(m, s, e["dist"][m], b["dist"][m])} for m, s in FULL_METRICS.items()}
                v["gate_pass_rate"] = {"base": b.get("gate_pass_rate"),
                                       "verdict": "regressed" if (e.get("gate_pass_rate") or 0) < (b.get("gate_pass_rate") or 0) else "ok"}
                e["vs_baseline"] = v

    (out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    (out / "summary.md").write_text(_render_md(summary), encoding="utf-8")
    print("[report] wrote %s and summary.md" % (out / "summary.json"))
    return 0


def _fmt(d: dict[str, Any], digits: int = 1) -> str:
    if not d or not d.get("n"):
        return "-"
    fmt = "%%.%df" % digits
    return "%s [%s, %s]" % (fmt % d["median"], fmt % d["q1"], fmt % d["q3"])


def _render_md(s: dict[str, Any]) -> str:
    lines = ["# Multi-run evaluation: %s" % s.get("label"), "", "Generated %s." % s.get("generated"), ""]
    if s.get("baseline_label"):
        lines += ["Compared against baseline `%s`." % s["baseline_label"], ""]
    lines += ["## Fast tier (route-only, median [Q1, Q3])", "",
              "| IR | L | tasks | ok/runs | vias | signal vias | wirelength mm | split-plane segs | ref-plane segs | unrouted | T3 unrouted | bus ratio | time s | unperturbed vias / len | oracle scope vias / signal / len |",
              "| --- | ---: | ---: | ---: | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for k, e in s["fast"].items():
        d = e["dist"]
        up = e.get("unperturbed") or {}
        osc = e.get("oracle_scope") or {}
        lines.append("| %s | %s | %s | %d/%d | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s / %s | %s / %s / %s |" % (
            k, e.get("layers"), e.get("tasks"), e["ok"], e["runs"], _fmt(d["vias"], 0), _fmt(d["signal_vias"], 0),
            _fmt(d["wirelength_mm"], 1), _fmt(d["split_plane_segs"], 0), _fmt(d["ref_plane_segs"], 0),
            _fmt(d["unrouted"], 0), _fmt(d["t3_unrouted"], 0), _fmt(d["bus_parallel_ratio"], 3),
            _fmt(d["elapsed_s"], 0), up.get("vias", "-"), up.get("wirelength_mm", "-"),
            osc.get("vias", "-"), osc.get("signal_vias", "-"), osc.get("wirelength_mm", "-")))
    if s["full"]:
        lines += ["", "## Full tier (scorecard, median [Q1, Q3])", "",
                  "| board / mode | gate pass | vias | length mm | split-plane tracks | ref-plane tracks | detour | time s | failed runs |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for k, e in s["full"].items():
            d = e["dist"]
            lines.append("| %s | %s/%s | %s | %s | %s | %s | %s | %s | %s |" % (
                k, e["gate_pass"], e["runs"], _fmt(d["via_count"], 0), _fmt(d["total_track_length_mm"], 1),
                _fmt(d["split_plane_tracks"], 0), _fmt(d["ref_plane_tracks"], 0), _fmt(d["avg_detour_ratio"], 3),
                _fmt(d["elapsed_s"], 0), ", ".join("%s:%s" % (f["seed"], f["status"]) for f in e["failed_runs"]) or "-"))
    if s.get("baseline_label"):
        lines += ["", "## Verdicts vs baseline (median outside baseline IQR)", ""]
        for tier in ("fast", "full"):
            for k, e in s[tier].items():
                v = e.get("vs_baseline")
                if not v:
                    continue
                flagged = ["%s=%s" % (m, x["verdict"]) for m, x in v.items() if x.get("verdict") not in ("noise", "ok", "n/a")]
                lines.append("- %s `%s`: %s" % (tier, k, ", ".join(flagged) or "all noise"))
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("export-irs", help="Strip boards and export route IRs (KiCad Python)")
    p.add_argument("--out", required=True)
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    p.add_argument("--boards", nargs="*", default=None)
    p.add_argument("--queue", choices=["compact", "large", "all"], default="compact",
                   help="Queue filter for manifest boards when --boards is not given")
    p.add_argument("--modes", nargs="+", default=["s1", "s2"], choices=["s1", "s2"])
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_export_irs)

    p = sub.add_parser("fast", help="Route-only perturbation ensemble")
    p.add_argument("--out", required=True)
    p.add_argument("--seeds", default="1-8")
    p.add_argument("--keys", nargs="*", default=None)
    p.add_argument("--queue", choices=["compact", "large", "all"], default="compact",
                   help="Queue filter when --keys is not given")
    p.add_argument("--jobs", type=int, default=3)
    p.add_argument("--timeout", type=int, default=1200)
    p.add_argument("--router-bin", default=None)
    p.add_argument("--no-unperturbed", action="store_true")
    p.add_argument("--keep-route", action="store_true", help="Keep route_out.json of the unperturbed run")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_fast)

    p = sub.add_parser("full", help="Scorecard perturbation ensemble")
    p.add_argument("--out", required=True)
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    p.add_argument("--seeds", default="1-3")
    p.add_argument("--boards", nargs="*", default=None)
    p.add_argument("--queue", choices=["compact", "large", "all"], default="compact",
                   help="Queue filter when --boards is not given")
    p.add_argument("--modes", nargs="*", default=None, help="Default: s1+s2 for lessons 1-4, s2 otherwise")
    p.add_argument("--jobs", type=int, default=3)
    p.add_argument("--timeout", type=int, default=1200)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_full)

    p = sub.add_parser("probe", help="Sequential single-board timing probe (jobs=1) for large boards")
    p.add_argument("--out", required=True)
    p.add_argument("--keys", nargs="*", default=None)
    p.add_argument("--queue", choices=["compact", "large", "all"], default="large",
                   help="Queue filter when --keys is not given")
    p.add_argument("--seeds", default="none", help="'none' = unperturbed only, else e.g. 1-3")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--router-bin", default=None)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("report", help="Aggregate fast/full runs into summary.json + summary.md")
    p.add_argument("--out", required=True)
    p.add_argument("--label", default="run")
    p.add_argument("--baseline", default=None)
    p.set_defaults(func=cmd_report)

    args = ap.parse_args()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())

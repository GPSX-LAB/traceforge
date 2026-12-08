#!/usr/bin/env python3
"""Deterministic 5-class Failure Fingerprint Pareto analyzer for TraceForge evaluations."""

from __future__ import annotations

import argparse
import collections
import json
import pathlib
import sys
from typing import Any

THIS_DIR = pathlib.Path(__file__).resolve().parent
ROUTER_ROOT = THIS_DIR.parent
ADAPTER_DIR = ROUTER_ROOT / "adapters" / "kicad-python"
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

from router_paths import BENCHMARKS_DIR, find_router_bin  # noqa: E402, F401

PARETO_CATEGORIES = (
    "pour_island_cut",
    "budget_truncation",
    "fine_pitch_escape_block",
    "min_cut_capacity",
    "via_h2h_deadlock",
)


def _board_record(raw: dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw.get("boards"), list) and raw["boards"]:
        return raw["boards"][0]
    return raw


def _stage_map(audits: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(a.get("stage", "")): a for a in audits if isinstance(a, dict)}


def classify_scorecard_run(
    label: str,
    b: dict[str, Any],
) -> dict[str, Any] | None:
    """Classify a single scorecard run if it failed gate or left residual tasks/DRC."""
    ad = b.get("after_drc", {})
    unconn = int(ad.get("kicad_unconnected", 0))
    fatal = int(ad.get("kicad_fatal_routing_drc", 0))
    diff_fn = int(ad.get("rust_diff_false_negative_count", 0))
    if unconn == 0 and fatal == 0 and diff_fn == 0:
        return None

    rm = b.get("route_metrics", {})
    pc = b.get("pour_closure_stats", {}) or {}
    stages = _stage_map(b.get("stage_audits", []))
    fatal_by_type = ad.get("kicad_fatal_by_type", {}) or {}

    route_unr = int(rm.get("unrouted", 0))
    a6_hit = bool(pc.get("attempt6_budget_hit", False))
    tot_hit = bool(pc.get("total_budget_hit", False))
    t4c_unr = int(stages.get("T4C_escape_fallback", {}).get("tasks_unrouted", 0))
    t3_unr = int(stages.get("T3_bus", {}).get("tasks_unrouted", 0))
    t4b_unr = int(stages.get("T4B_local_negotiate", {}).get("tasks_unrouted", 0))

    tags: list[str] = []
    if route_unr == 0 and unconn > 0:
        tags.append("pour_island_cut")
    if a6_hit or tot_hit:
        tags.append("budget_truncation")
    if route_unr > 0 and t4c_unr > 0:
        tags.append("fine_pitch_escape_block")
    if route_unr > 0 and (t3_unr > 0 or t4b_unr > 0 or t4c_unr == 0):
        tags.append("min_cut_capacity")
    if any(k in fatal_by_type for k in ("hole_clearance", "hole_to_hole", "annular_width", "via_diameter", "via_spec")):
        tags.append("via_h2h_deadlock")
    if not tags:
        tags.append("pour_island_cut" if unconn > 0 else "min_cut_capacity")

    # Primary root cause precedence: budget truncation when pure pour-closure cut short,
    # pure pour_island_cut when route finished cleanly without hitting budget,
    # escape/capacity/via_h2h when native router left tasks or DRC.
    if route_unr == 0 and unconn > 0:
        primary = "budget_truncation" if (a6_hit or tot_hit) else "pour_island_cut"
    elif route_unr > 0:
        if t4c_unr >= max(1, route_unr // 2):
            primary = "fine_pitch_escape_block"
        else:
            primary = "min_cut_capacity"
    elif "via_h2h_deadlock" in tags:
        primary = "via_h2h_deadlock"
    else:
        primary = tags[0]

    return {
        "source": label,
        "board": b.get("id", label),
        "primary": primary,
        "tags": sorted(set(tags)),
        "residual_unconnected": unconn,
        "native_unrouted": route_unr,
        "fatal_drc": fatal,
        "fatal_by_type": fatal_by_type,
        "diff_fn": diff_fn,
        "attempt6_evals": int(pc.get("attempt6_evals", 0)),
        "attempt6_budget_hit": a6_hit,
        "total_budget_hit": tot_hit,
        "elapsed_s": b.get("elapsed_s"),
    }


def classify_probe_tasks(
    probe_json: pathlib.Path,
    frontier_json: pathlib.Path | None = None,
    vdrc_json: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Classify unrouted / hard-grid blocked tasks for a probed large board (e.g. l12_6l_lpddr4_testbed)."""
    p = json.loads(probe_json.read_text(encoding="utf-8"))
    counts: collections.Counter[str] = collections.Counter()
    samples: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    if frontier_json and frontier_json.exists():
        fr = json.loads(frontier_json.read_text(encoding="utf-8"))
        blocked = [t for t in fr.get("tasks", []) if not t.get("connected_in_hard_grid", True)]
        for t in blocked:
            net = str(t.get("net", ""))
            blockers = t.get("blockers", [])
            fp_cnt = sum(1 for blk in blockers if blk.get("kind") == "footprint")
            via_cnt = sum(1 for blk in blockers if "via" in str(blk.get("kind", "")))
            keep_cnt = sum(1 for blk in blockers if blk.get("kind") == "keepout")
            is_plane_net = net == "GND" or net.startswith(("+", "-")) or "VDD" in net or "PWR" in net
            if fp_cnt > 0 or keep_cnt > 0:
                cat = "fine_pitch_escape_block"
            elif via_cnt >= max(2, len(blockers) // 2) and len(blockers) > 0:
                cat = "via_h2h_deadlock"
            elif is_plane_net and len(blockers) <= 2:
                cat = "pour_island_cut"
            else:
                cat = "min_cut_capacity"
            counts[cat] += 1
            if len(samples[cat]) < 3:
                samples[cat].append({
                    "task_id": t.get("task_id"),
                    "net": net,
                    "gap_mm": round(float(t.get("min_frontier_gap_mm", 0.0)), 3),
                    "blockers": len(blockers),
                })

    vdrc_info: dict[str, Any] = {}
    if vdrc_json and vdrc_json.exists():
        vd = json.loads(vdrc_json.read_text(encoding="utf-8"))
        vdrc_info = {
            "summary": vd.get("summary", {}),
            "by_kind": dict(collections.Counter(v.get("kind") for v in vd.get("violations", []))),
        }

    return {
        "board": probe_json.parent.name,
        "tasks_routed": int(p.get("routed", 0)),
        "tasks_unrouted": int(p.get("unrouted", 0)),
        "t3_unrouted": int(p.get("t3_unrouted", 0)),
        "t4c_tasks": int(p.get("t4c_tasks", 0)),
        "elapsed_s": p.get("elapsed_s"),
        "hard_grid_blocked_counts": {k: int(counts.get(k, 0)) for k in PARETO_CATEGORIES},
        "hard_grid_blocked_total": sum(counts.values()),
        "samples": dict(samples),
        "vdrc": vdrc_info,
    }


def classify_session(session_dir: pathlib.Path) -> dict[str, Any]:
    """Summarize residual tasks from a Layer A `board_session.py` run."""
    esc_p = session_dir / "escalation.json"
    res_p = session_dir / "rescue_summary.json"
    esc = json.loads(esc_p.read_text(encoding="utf-8")) if esc_p.exists() else {}
    res = json.loads(res_p.read_text(encoding="utf-8")) if res_p.exists() else {}
    bm = res.get("best_metrics", esc.get("best_metrics", {}))
    unconn_nets = esc.get("unconnected_nets", [])
    blocked = esc.get("blocked_tasks", [])
    cats: collections.Counter[str] = collections.Counter()
    for bt in blocked:
        net = str(bt.get("net", ""))
        blockers = bt.get("blockers", [])
        if net == "GND" or "VDD" in net or net.startswith(("+", "-")):
            cats["pour_island_cut"] += 1
        elif len(blockers) >= 10:
            cats["min_cut_capacity"] += 1
        else:
            cats["fine_pitch_escape_block"] += 1
    if "time_budget_exhausted" in str(esc.get("reason", "")):
        cats["budget_truncation"] += 1

    return {
        "session_dir": str(session_dir),
        "status": res.get("status"),
        "best_cp": res.get("best_cp"),
        "kicad_unconnected": bm.get("kicad_unconnected"),
        "via_count": bm.get("via_count"),
        "wirelength_mm": bm.get("total_track_length_mm"),
        "unconnected_nets": unconn_nets,
        "categories": dict(cats),
    }


def build_pareto_report(
    eval_dir: pathlib.Path | None,
    scorecards: list[pathlib.Path],
    probe_json: pathlib.Path | None,
    probe_frontier: pathlib.Path | None,
    probe_vdrc: pathlib.Path | None,
    sessions: list[pathlib.Path],
) -> tuple[dict[str, Any], str]:
    compact_failures: list[dict[str, Any]] = []
    compact_total_runs = 0
    compact_passed = 0
    compact_fatal_zero = 0
    compact_fn_zero = 0

    if eval_dir and (eval_dir / "full").exists():
        for bdir in sorted((eval_dir / "full").iterdir()):
            if not bdir.is_dir():
                continue
            for sp in sorted(bdir.glob("seed_*.json")):
                if sp.name.endswith(".status.json"):
                    continue
                compact_total_runs += 1
                b = _board_record(json.loads(sp.read_text(encoding="utf-8")))
                ad = b.get("after_drc", {})
                if int(ad.get("kicad_fatal_routing_drc", 0)) == 0:
                    compact_fatal_zero += 1
                if int(ad.get("rust_diff_false_negative_count", 0)) == 0:
                    compact_fn_zero += 1
                rec = classify_scorecard_run(f"{bdir.name}/{sp.stem}", b)
                if rec is None:
                    compact_passed += 1
                else:
                    compact_failures.append(rec)

    large_failures: list[dict[str, Any]] = []
    for scp in scorecards:
        if not scp.exists():
            continue
        b = _board_record(json.loads(scp.read_text(encoding="utf-8")))
        rec = classify_scorecard_run(scp.stem, b)
        if rec is not None:
            large_failures.append(rec)

    all_scorecard_failures = compact_failures + large_failures
    primary_counts = collections.Counter(r["primary"] for r in all_scorecard_failures)
    tag_counts = collections.Counter(tag for r in all_scorecard_failures for tag in r["tags"])
    residual_unconn_by_primary: collections.Counter[str] = collections.Counter()
    for r in all_scorecard_failures:
        residual_unconn_by_primary[r["primary"]] += r["residual_unconnected"]

    probe_summary = (
        classify_probe_tasks(probe_json, probe_frontier, probe_vdrc)
        if probe_json and probe_json.exists()
        else None
    )
    session_summaries = [classify_session(sd) for sd in sessions if sd.exists()]

    report = {
        "schema_version": "1.0",
        "compact_summary": {
            "total_runs": compact_total_runs,
            "gate_passed": compact_passed,
            "fatal_drc_zero_runs": compact_fatal_zero,
            "diff_fn_zero_runs": compact_fn_zero,
            "failed_runs": len(compact_failures),
        },
        "pareto_scorecard_primary": {k: int(primary_counts.get(k, 0)) for k in PARETO_CATEGORIES},
        "pareto_scorecard_residual_unconnected": {
            k: int(residual_unconn_by_primary.get(k, 0)) for k in PARETO_CATEGORIES
        },
        "pareto_scorecard_co_factor_tags": {k: int(tag_counts.get(k, 0)) for k in PARETO_CATEGORIES},
        "compact_failures": compact_failures,
        "large_failures": large_failures,
        "probe_summary": probe_summary,
        "session_summaries": session_summaries,
    }

    lines = [
        "# Failure Fingerprint Pareto Summary",
        "",
        f"- **Compact Full runs**: `{compact_passed}/{compact_total_runs}` gate pass, "
        f"`{compact_fatal_zero}/{compact_total_runs}` 0-fatal DRC, `{compact_fn_zero}/{compact_total_runs}` 0-FN.",
        f"- **Scorecard failed/residual runs analyzed**: `{len(all_scorecard_failures)}` "
        f"(Compact `{len(compact_failures)}` + Large `{len(large_failures)}`).",
        "",
        "## Scorecard Pareto Distribution (Primary vs Co-Factor Tags)",
        "",
        "| Failure Fingerprint Class | Failed Runs (Primary) | Residual KiCad Unconn | Co-Factor Tag Hits |",
        "| --- | ---: | ---: | ---: |",
    ]
    ordered = sorted(
        PARETO_CATEGORIES,
        key=lambda c: (-primary_counts.get(c, 0), -residual_unconn_by_primary.get(c, 0), -tag_counts.get(c, 0)),
    )
    for cat in ordered:
        lines.append(
            f"| `{cat}` | {primary_counts.get(cat, 0)} | {residual_unconn_by_primary.get(cat, 0)} | {tag_counts.get(cat, 0)} |"
        )

    if probe_summary:
        lines.extend([
            "",
            f"## Large-Board Native Probe (`{probe_summary['board']}`)",
            "",
            f"- Routed `{probe_summary['tasks_routed']}`, native unrouted `{probe_summary['tasks_unrouted']}`, "
            f"`T3_bus` unrouted `{probe_summary['t3_unrouted']}`, elapsed `{probe_summary['elapsed_s']}s`.",
            f"- Hard-grid blocked frontier tasks (`{probe_summary['hard_grid_blocked_total']}`):",
        ])
        for cat in PARETO_CATEGORIES:
            cnt = probe_summary["hard_grid_blocked_counts"].get(cat, 0)
            if cnt > 0:
                lines.append(f"  - `{cat}`: {cnt} (samples: {probe_summary['samples'].get(cat, [])})")

    return report, "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="Analyze 5-class Failure Fingerprint Pareto distribution")
    ap.add_argument("--eval-dir", type=pathlib.Path, default=None)
    ap.add_argument("--scorecards", nargs="*", type=pathlib.Path, default=[])
    ap.add_argument("--probe-json", type=pathlib.Path, default=None)
    ap.add_argument("--probe-frontier", type=pathlib.Path, default=None)
    ap.add_argument("--probe-vdrc", type=pathlib.Path, default=None)
    ap.add_argument("--sessions", nargs="*", type=pathlib.Path, default=[])
    ap.add_argument("--out-json", type=pathlib.Path, required=True)
    ap.add_argument("--out-md", type=pathlib.Path, required=True)
    args = ap.parse_args()

    rep, md = build_pareto_report(
        args.eval_dir,
        list(args.scorecards),
        args.probe_json,
        args.probe_frontier,
        args.probe_vdrc,
        list(args.sessions),
    )
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

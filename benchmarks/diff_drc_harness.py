#!/usr/bin/env python3
"""Differential DRC harness comparing `router-cli verify-drc` vs `kicad-cli pcb drc`.

Runs read-only staged copies (via `StagedBoard` in `/tmp`) of OSS boards or explicit `--pcb` files
on clean baselines plus deterministic `±0.02 mm` boundary perturbations:
  1. RoundRect SMD pad corner (`req ± 0.02 mm`)
  2. Via hole clearance & via-to-via hole-to-hole (`req ± 0.02 mm`)
  3. Courtyard rule boundary (`inside` vs `outside` IC courtyard)
  4. Split plane / keepout rule area (`items_not_allowed` & plane connectivity)
  5. Board edge clearance (`edge_clearance ± 0.02 mm`)
  6. Connectivity break (`unconnected_items`)

Gate: `total_false_negatives` (KiCad == FAIL && Rust == PASS) MUST be 0.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import re
import subprocess
import sys
import time
from typing import Any

import pcbnew

THIS_DIR = pathlib.Path(__file__).resolve().parent
ROUTER_ROOT = THIS_DIR.parent
ADAPTER_DIR = ROUTER_ROOT / "adapters" / "kicad-python"
if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))

from router_bridge import KICAD_CLI, export_board_to_ir, find_router_bin  # noqa: E402
from router_paths import (  # noqa: E402
    OSS_CACHE_DIR,
    OSS_MANIFEST,
)
from staged_board import StagedBoard  # noqa: E402


def _load_oss_board_map(manifest_path: pathlib.Path = OSS_MANIFEST) -> dict[str, pathlib.Path]:
    if not manifest_path.exists():
        return {}
    import yaml

    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    return {
        b["id"]: OSS_CACHE_DIR / b["id"] / b["pcb_relpath"]
        for b in manifest.get("boards", [])
        if b.get("id") and b.get("pcb_relpath")
    }


def _resolve_target_boards(
    board_keys: list[str] | None,
    pcb_paths: list[pathlib.Path] | None,
) -> list[tuple[str, pathlib.Path]]:
    targets: list[tuple[str, pathlib.Path]] = []
    oss_map = _load_oss_board_map()

    if pcb_paths:
        for raw in pcb_paths:
            resolved = raw.expanduser().resolve()
            if not resolved.exists():
                raise FileNotFoundError(f"Explicit --pcb file not found: {resolved}")
            targets.append((resolved.stem, resolved))

    if board_keys:
        for key in board_keys:
            if key in oss_map:
                pcb = oss_map[key]
                if not pcb.exists():
                    raise FileNotFoundError(
                        f"OSS board {key!r} is not cached at {pcb}. "
                        f"Run `benchmarks/oss_corpus/fetch_oss_corpus.py --board {key}` or pass --pcb <path>."
                    )
                targets.append((key, pcb))
            else:
                oss_list = ", ".join(sorted(oss_map))
                raise ValueError(
                    f"Unknown board key {key!r}. OSS corpus IDs: [{oss_list}]. You can also pass --pcb <path>."
                )

    if targets:
        return targets

    preferred_oss = ("l3_4l_mcu_qfn", "l1_2l_sensor", *sorted(oss_map))
    for key in preferred_oss:
        cand = oss_map.get(key)
        if cand is not None and cand.exists():
            print(f"[diff_drc] Defaulting to cached OSS board {key!r} ({cand}).")
            return [(key, cand)]

    raise FileNotFoundError(
        f"No cached OSS boards found in {OSS_CACHE_DIR}. Pass --pcb <path> or fetch an OSS board with "
        f"`benchmarks/oss_corpus/fetch_oss_corpus.py`."
    )

NON_ROUTING_KICAD_TYPES = {
    "lib_footprint_issues",
    "lib_footprint_mismatch",
    "footprint_symbol_mismatch",
    "footprint_symbol_field_mismatch",
    "footprint_filters_mismatch",
    "footprint_type_mismatch",
    "duplicate_footprints",
    "extra_footprint",
    "missing_footprint",
    "track_dangling",
    "via_dangling",
    "isolated_copper",
    "starved_thermal",
    "connection_width",
    "copper_sliver",
    "courtyards_overlap",
    "silk_edge_clearance",
    "silk_over_copper",
    "silk_overlap",
    "solder_mask_bridge",
    "text_height",
    "text_thickness",
    "mirrored_text_on_front_layer",
    "nonmirrored_text_on_back_layer",
}

KICAD_TO_CAT = {
    "clearance": "clearance",
    "shorting_items": "clearance",
    "tracks_crossing": "crossing",
    "hole_clearance": "hole_clearance",
    "hole_to_hole": "hole_to_hole",
    "holes_co_located": "hole_to_hole",
    "copper_edge_clearance": "board_edge",
    "track_width": "track_width",
    "via_diameter": "via_spec",
    "drill_out_of_range": "via_spec",
    "annular_width": "via_spec",
    "items_not_allowed": "keepout",
    "zones_intersect": "keepout",
    "unconnected_items": "unconnected",
}

RUST_TO_CAT = {
    "track_to_track": "clearance",
    "track_to_pad": "clearance",
    "track_to_via": "clearance",
    "via_to_via": "clearance",
    "via_to_pad": "clearance",
    "pad_to_pad": "clearance",
    "track_to_copper_graphic": "clearance",
    "via_to_copper_graphic": "clearance",
    "diagonal_crossing": "crossing",
    "hole_clearance": "hole_clearance",
    "hole_to_hole": "hole_to_hole",
    "board_edge_clearance": "board_edge",
    "track_width": "track_width",
    "via_diameter": "via_spec",
    "via_drill": "via_spec",
    "via_annular_width": "via_spec",
    "keepout_intersection": "keepout",
    "unroutable_layer": "keepout",
}


def _run_kicad_drc(pcb_path: pathlib.Path, out_json: pathlib.Path) -> tuple[dict[str, Any], int]:
    t0 = time.monotonic()
    cmd = [
        KICAD_CLI,
        "pcb",
        "drc",
        "--severity-all",
        "--refill-zones",
        "--format",
        "json",
        "-o",
        str(out_json),
        str(pcb_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    ms = int(round((time.monotonic() - t0) * 1000))
    if not out_json.exists():
        raise RuntimeError(f"kicad-cli drc failed (rc={res.returncode}): {res.stderr}\n{res.stdout}")
    return json.loads(out_json.read_text(encoding="utf-8")), ms


def _run_rust_verify_drc(
    pcb_path: pathlib.Path,
    router_bin: pathlib.Path,
    work_dir: pathlib.Path,
) -> tuple[dict[str, Any], int, int]:
    t0 = time.monotonic()
    ir, _ = export_board_to_ir(pcb_path, include_tasks=False)
    ir_path = work_dir / "board_ir.json"
    out_path = work_dir / "rust_drc.json"
    ir_path.write_text(json.dumps(ir), encoding="utf-8")
    export_ms = int(round((time.monotonic() - t0) * 1000))

    subprocess.run(
        [str(router_bin), "verify-drc", "--input", str(ir_path), "--output", str(out_path)],
        capture_output=True,
        text=True,
    )
    if not out_path.exists():
        raise RuntimeError(f"router-cli verify-drc failed to produce {out_path}")
    rep = json.loads(out_path.read_text(encoding="utf-8"))
    return rep, int(rep.get("elapsed_ms", 0)), export_ms


def _extract_nets_from_desc(desc: str) -> set[str]:
    return {m for m in re.findall(r"\[([^\]]+)\]", desc) if m}


def _normalize_kicad(kd: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for v in kd.get("violations", []):
        vtype = v.get("type", "")
        if vtype in NON_ROUTING_KICAD_TYPES:
            continue
        cat = KICAD_TO_CAT.get(vtype)
        if cat is None:
            cat = f"other:{vtype}"
        items = v.get("items", [])
        nets: set[str] = set()
        pts: list[tuple[float, float]] = []
        for it in items:
            nets |= _extract_nets_from_desc(it.get("description", ""))
            pos = it.get("pos") or {}
            if "x" in pos and "y" in pos:
                pts.append((float(pos["x"]), float(pos["y"])))
        if pts:
            px = sum(p[0] for p in pts) / len(pts)
            py = sum(p[1] for p in pts) / len(pts)
        else:
            px, py = 0.0, 0.0
        out.append({
            "cat": cat,
            "raw_type": vtype,
            "nets": sorted(nets),
            "pos": [px, py],
            "pts": pts,
            "desc": v.get("description", ""),
        })
    for u in kd.get("unconnected_items", []):
        items = u.get("items", [])
        nets: set[str] = set()
        pts: list[tuple[float, float]] = []
        for it in items:
            nets |= _extract_nets_from_desc(it.get("description", ""))
            pos = it.get("pos") or {}
            if "x" in pos and "y" in pos:
                pts.append((float(pos["x"]), float(pos["y"])))
        px = sum(p[0] for p in pts) / len(pts) if pts else 0.0
        py = sum(p[1] for p in pts) / len(pts) if pts else 0.0
        out.append({
            "cat": "unconnected",
            "raw_type": "unconnected_items",
            "nets": sorted(nets),
            "pos": [px, py],
            "pts": pts,
            "desc": u.get("description", ""),
        })
    return out


def _normalize_rust(rd: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for v in rd.get("violations", []):
        kind = v.get("kind", "")
        cat = RUST_TO_CAT.get(kind, f"other:{kind}")
        nets = [n for n in (v.get("net_a"), v.get("net_b")) if n]
        pos = v.get("pos") or {}
        px, py = float(pos.get("x", 0.0)), float(pos.get("y", 0.0))
        out.append({
            "cat": cat,
            "raw_type": kind,
            "nets": sorted(set(nets)),
            "pos": [px, py],
            "pts": [(px, py)],
            "desc": v.get("detail", ""),
        })
    for u in rd.get("unconnected", []):
        pa, pb = u.get("pos_a", {}), u.get("pos_b", {})
        pts = [
            (float(pa.get("x", 0.0)), float(pa.get("y", 0.0))),
            (float(pb.get("x", 0.0)), float(pb.get("y", 0.0))),
        ]
        px = 0.5 * (pts[0][0] + pts[1][0])
        py = 0.5 * (pts[0][1] + pts[1][1])
        out.append({
            "cat": "unconnected",
            "raw_type": "unconnected",
            "nets": [u.get("net", "")],
            "pos": [px, py],
            "pts": pts,
            "desc": u.get("detail", ""),
        })
    return out


def _items_match(k: dict[str, Any], r: dict[str, Any]) -> bool:
    if k["cat"] != r["cat"]:
        return False
    kn = set(k["nets"])
    rn = set(r["nets"])
    if kn and rn and not (kn & rn):
        # Allow KiCad {slash} normalization difference
        kn_norm = {n.replace("{slash}", "/") for n in kn}
        rn_norm = {n.replace("{slash}", "/") for n in rn}
        if not (kn_norm & rn_norm):
            return False
    if k["cat"] == "unconnected":
        return True
    # Check spatial proximity between any reported item points
    for kx, ky in (k["pts"] or [tuple(k["pos"])]):
        for rx, ry in (r["pts"] or [tuple(r["pos"])]):
            if math.hypot(kx - rx, ky - ry) <= 6.0:
                return True
    return math.hypot(k["pos"][0] - r["pos"][0], k["pos"][1] - r["pos"][1]) <= 6.0


def _compare_reports(kd: dict[str, Any], rd: dict[str, Any]) -> dict[str, Any]:
    k_items = _normalize_kicad(kd)
    r_items = _normalize_rust(rd)
    r_matched = [False] * len(r_items)
    false_negatives: list[dict[str, Any]] = []
    matched_count = 0

    for ki in k_items:
        hit_idx = None
        for idx, ri in enumerate(r_items):
            if _items_match(ki, ri):
                hit_idx = idx
                break
        if hit_idx is not None:
            r_matched[hit_idx] = True
            matched_count += 1
        else:
            false_negatives.append(ki)

    false_positives = [ri for idx, ri in enumerate(r_items) if not r_matched[idx]]
    return {
        "kicad_count": len(k_items),
        "rust_count": len(r_items),
        "kicad_cats": sorted({x["cat"] for x in k_items}),
        "rust_cats": sorted({x["cat"] for x in r_items}),
        "matched_count": matched_count,
        "false_negatives": false_negatives,
        "false_positives": false_positives,
    }


def _find_open_spot(board: pcbnew.BOARD, layer_id: int, margin_mm: float = 1.2) -> tuple[float, float] | None:
    bb = board.GetBoardEdgesBoundingBox()
    x1, y1 = pcbnew.ToMM(bb.GetLeft()) + 3.0, pcbnew.ToMM(bb.GetTop()) + 3.0
    x2, y2 = pcbnew.ToMM(bb.GetRight()) - 3.0, pcbnew.ToMM(bb.GetBottom()) - 3.0

    obstacles: list[tuple[float, float, float]] = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.IsOnLayer(layer_id) or p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH):
                pos = p.GetPosition()
                sz = p.GetSize()
                obstacles.append((pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y), 0.5 * max(pcbnew.ToMM(sz.x), pcbnew.ToMM(sz.y))))
    for tr in board.GetTracks():
        pos = tr.GetPosition() if tr.Type() == pcbnew.PCB_VIA_T else tr.GetStart()
        obstacles.append((pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y), 0.3))
        if tr.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
            ep = tr.GetEnd()
            obstacles.append((pcbnew.ToMM(ep.x), pcbnew.ToMM(ep.y), 0.3))
            if tr.Type() == pcbnew.PCB_ARC_T:
                mp = tr.GetMid()
                obstacles.append((pcbnew.ToMM(mp.x), pcbnew.ToMM(mp.y), 0.3))

    step = 1.0
    y = y1
    while y <= y2:
        x = x1
        while x <= x2:
            ok = True
            for ox, oy, orad in obstacles:
                if abs(x - ox) < margin_mm + orad and abs(y - oy) < margin_mm + orad:
                    if math.hypot(x - ox, y - oy) < margin_mm + orad:
                        ok = False
                        break
            if ok:
                return (round(x, 3), round(y, 3))
            x += step
        y += step
    return None


def _inject_track(board: pcbnew.BOARD, layer_id: int, net_name: str, x1: float, y1: float, x2: float, y2: float, w: float) -> None:
    net_obj = board.FindNet(net_name)
    if net_obj is None:
        raise RuntimeError(f"Net not found: {net_name}")
    tr = pcbnew.PCB_TRACK(board)
    tr.SetLayer(layer_id)
    tr.SetNet(net_obj)
    tr.SetWidth(pcbnew.FromMM(w))
    tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
    tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x2), pcbnew.FromMM(y2)))
    board.Add(tr)


def _inject_via(board: pcbnew.BOARD, net_name: str, x: float, y: float, dia: float = 0.35, drill: float = 0.20) -> None:
    net_obj = board.FindNet(net_name)
    if net_obj is None:
        raise RuntimeError(f"Net not found: {net_name}")
    fcu = board.GetLayerID("F.Cu")
    bcu = board.GetLayerID("B.Cu")
    v = pcbnew.PCB_VIA(board)
    v.SetNet(net_obj)
    v.SetLayerPair(fcu, bcu)
    v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
    v.SetWidth(fcu, pcbnew.FromMM(dia))
    v.SetDrill(pcbnew.FromMM(drill))
    board.Add(v)


def _pick_foreign_net(board: pcbnew.BOARD, exclude_nets: set[str]) -> str:
    for tr in board.GetTracks():
        nn = tr.GetNetname()
        if not nn or nn in exclude_nets or nn.startswith("unconnected-"):
            continue
        net_obj = board.FindNet(nn)
        if net_obj is not None and net_obj.GetNetClassName() == "Default":
            return nn
    for tr in board.GetTracks():
        nn = tr.GetNetname()
        if nn and nn not in exclude_nets and not nn.startswith("unconnected-"):
            return nn
    return "GND"


def _perturb_pad_corner(board: pcbnew.BOARD, delta_mm: float, default_clr_mm: float = 0.10) -> str | None:
    fcu = board.GetLayerID("F.Cu")
    # Find an isolated RoundRect pad on F.Cu with clear corner diagonal (+1, +1) or (-1, -1)
    for fp in board.GetFootprints():
        if fp.GetReference() in ("U1", "U2", "J1", "J2", "J3", "J4"):
            continue
        for p in fp.Pads():
            if p.GetShape() != pcbnew.PAD_SHAPE_ROUNDRECT or not p.IsOnLayer(fcu):
                continue
            if abs(p.GetOrientationDegrees()) > 1e-3:
                continue
            pnet = p.GetNetname()
            if not pnet:
                continue
            pnet_obj = board.FindNet(pnet)
            if pnet_obj is not None and pnet_obj.GetNetClassName() != "Default":
                continue
            r = pcbnew.ToMM(p.GetRoundRectCornerRadius())
            sz = p.GetSize()
            hw, hh = 0.5 * pcbnew.ToMM(sz.x), 0.5 * pcbnew.ToMM(sz.y)
            if r < 0.03 or hw < 0.15 or hh < 0.15:
                continue
            px, py = pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y)
            # Test outer corner (+1, +1) or (-1, -1)
            ihw, ihh = hw - r, hh - r
            for sx, sy in ((1.0, 1.0), (-1.0, -1.0), (1.0, -1.0), (-1.0, 1.0)):
                cx, cy = px + sx * ihw, py + sy * ihh
                # Place tiny horizontal track ending at diagonal point at distance (r + 0.075 + default_clr + delta_mm) along 45 deg
                req_center_dist = r + 0.075 + default_clr_mm + delta_mm
                tx = cx + sx * req_center_dist / math.sqrt(2.0)
                ty = cy + sy * req_center_dist / math.sqrt(2.0)
                tx2 = tx + sx * 0.6
                # Check neighborhood clear of other objects
                clear = True
                for tr in board.GetTracks():
                    if tr.GetLayer() != fcu and tr.Type() != pcbnew.PCB_VIA_T:
                        continue
                    tp = tr.GetPosition() if tr.Type() == pcbnew.PCB_VIA_T else tr.GetStart()
                    if math.hypot(pcbnew.ToMM(tp.x) - tx, pcbnew.ToMM(tp.y) - ty) < 0.7:
                        clear = False
                        break
                    if tr.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
                        ep = tr.GetEnd()
                        if math.hypot(pcbnew.ToMM(ep.x) - tx, pcbnew.ToMM(ep.y) - ty) < 0.7:
                            clear = False
                            break
                        if tr.Type() == pcbnew.PCB_ARC_T:
                            mp = tr.GetMid()
                            if math.hypot(pcbnew.ToMM(mp.x) - tx, pcbnew.ToMM(mp.y) - ty) < 0.7:
                                clear = False
                                break
                if not clear:
                    continue
                for fp2 in board.GetFootprints():
                    for p2 in fp2.Pads():
                        if p2.GetPosition() == p.GetPosition():
                            continue
                        p2p = p2.GetPosition()
                        if math.hypot(pcbnew.ToMM(p2p.x) - tx, pcbnew.ToMM(p2p.y) - ty) < 0.8:
                            clear = False
                            break
                    if not clear:
                        break
                if clear:
                    fnet = _pick_foreign_net(board, {pnet})
                    _inject_track(board, fcu, fnet, tx, ty, tx2, ty, 0.15)
                    return f"pad={fp.GetReference()}-{p.GetNumber()}, fnet={fnet}, delta={delta_mm:+.2f}"
    return None


def _perturb_via_hole(
    board: pcbnew.BOARD,
    delta_mm: float,
    hole_clr_mm: float = 0.20,
    h2h_mm: float = 0.20,
) -> str | None:
    fcu = board.GetLayerID("F.Cu")
    spot = _find_open_spot(board, fcu, margin_mm=1.8)
    if spot is None:
        return None
    vx, vy = spot
    # Pick two ordinary non-isolated nets
    n1 = _pick_foreign_net(board, {"GND"})
    n2 = _pick_foreign_net(board, {"GND", n1})
    _inject_via(board, n1, vx, vy, dia=0.35, drill=0.20)
    # 1) Track near via: drill_r(0.10) + track_half_w(0.075) + req_hole + delta
    dist_tr = 0.10 + 0.075 + hole_clr_mm + delta_mm
    _inject_track(board, fcu, n2, vx - 0.6, vy + dist_tr, vx + 0.6, vy + dist_tr, 0.15)
    # 2) Same-net via for hole_to_hole on opposite side (-y) so track doesn't interact with it
    dist_v = 0.20 + h2h_mm + delta_mm
    _inject_via(board, n1, vx, vy - dist_v, dia=0.35, drill=0.20)
    return f"via=({vx},{vy}), n1={n1}, n2={n2}, delta={delta_mm:+.2f}"


def _perturb_courtyard_width(board: pcbnew.BOARD, inside: bool) -> str | None:
    fcu = board.GetLayerID("F.Cu")
    # Find PWR_MAIN net (min_width = 0.30mm outside U1/U2, allowed <0.30mm inside U1)
    pwr_net = None
    for net in board.GetNetsByName().values():
        nn = str(net.GetNetname())
        if nn in ("+3V3", "+5V", "+1V8"):
            pwr_net = nn
            break
    if pwr_net is None:
        return None
    u1 = board.FindFootprintByReference("U1")
    if u1 is None:
        return None
    cb = u1.GetCourtyard(fcu).BBox()
    cx, cy = pcbnew.ToMM(cb.GetCenter().x), pcbnew.ToMM(cb.GetCenter().y)
    max_x = pcbnew.ToMM(cb.GetRight())
    if inside:
        # Place short 0.15mm PWR track safely near U1 center on unused layer (In2/In3 or B.Cu)
        # Use B.Cu so it won't collide with F.Cu pads! insideCourtyard('U1') applies across layers!
        bcu = board.GetLayerID("B.Cu")
        _inject_track(board, bcu, pwr_net, cx - 0.3, cy, cx + 0.3, cy, 0.15)
        return f"inside U1 B.Cu {pwr_net} w=0.15"
    else:
        spot = _find_open_spot(board, fcu, margin_mm=1.2)
        if spot is None:
            return None
        sx, sy = spot
        # Ensure outside U1/U2 courtyards
        _inject_track(board, fcu, pwr_net, sx, sy, sx + 0.8, sy, 0.15)
        return f"outside U1 F.Cu {pwr_net} w=0.15 at ({sx},{sy})"


def _perturb_keepout_and_plane(board: pcbnew.BOARD) -> str | None:
    fcu = board.GetLayerID("F.Cu")
    # Add a Track Keepout Rule Area over an existing unlocked F.Cu signal track
    for tr in board.GetTracks():
        if tr.Type() == pcbnew.PCB_TRACE_T and tr.GetLayer() == fcu and not tr.IsLocked():
            nn = tr.GetNetname()
            if not nn or nn == "GND":
                continue
            s, e = tr.GetStart(), tr.GetEnd()
            mx = 0.5 * (pcbnew.ToMM(s.x) + pcbnew.ToMM(e.x))
            my = 0.5 * (pcbnew.ToMM(s.y) + pcbnew.ToMM(e.y))
            z = pcbnew.ZONE(board)
            z.SetLayer(fcu)
            z.SetIsRuleArea(True)
            z.SetDoNotAllowTracks(True)
            z.SetDoNotAllowVias(False)
            z.SetDoNotAllowPads(False)
            z.SetDoNotAllowZoneFills(False)
            poly = z.Outline()
            poly.NewOutline()
            for dx, dy in ((-0.4, -0.4), (0.4, -0.4), (0.4, 0.4), (-0.4, 0.4)):
                poly.Append(pcbnew.FromMM(mx + dx), pcbnew.FromMM(my + dy))
            board.Add(z)
            return f"keepout over {nn} at ({mx:.2f},{my:.2f})"
    return None


def _perturb_board_edge(board: pcbnew.BOARD, delta_mm: float, edge_clr_mm: float = 0.30) -> str | None:
    if edge_clr_mm <= 0.03:
        return None
    fcu = board.GetLayerID("F.Cu")
    ps = pcbnew.SHAPE_POLY_SET()
    if board.GetBoardPolygonOutlines(ps, True) and ps.OutlineCount() > 0:
        ol = ps.Outline(0)
        xs = [pcbnew.ToMM(ol.CPoint(i).x) for i in range(ol.PointCount())]
        ys = [pcbnew.ToMM(ol.CPoint(i).y) for i in range(ol.PointCount())]
        bx1, by1, bx2, by2 = min(xs), min(ys), max(xs), max(ys)
    else:
        bb = board.GetBoardEdgesBoundingBox()
        bx1, by1 = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop())
        bx2, by2 = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom())
    # Find clear x span along top edge (y = by1) or bottom edge (y = by2)
    fnet = _pick_foreign_net(board, {"GND"})
    w = 0.15
    fcu_keepout_boxes: list[tuple[float, float, float, float]] = []
    for z in board.Zones():
        if z.GetIsRuleArea() and z.IsOnLayer(fcu):
            zbb = z.GetBoundingBox()
            fcu_keepout_boxes.append((
                pcbnew.ToMM(zbb.GetLeft()),
                pcbnew.ToMM(zbb.GetTop()),
                pcbnew.ToMM(zbb.GetRight()),
                pcbnew.ToMM(zbb.GetBottom()),
            ))
    x_margin = min(8, max(2, int((bx2 - bx1) / 4.0)))
    for edge_y, sign in ((by1, +1.0), (by2, -1.0)):
        ty = edge_y + sign * (edge_clr_mm + 0.5 * w + delta_mm)
        for x0 in range(int(bx1) + x_margin, int(bx2) - x_margin, 2):
            if any(kx1 - 0.8 <= x0 <= kx2 + 0.8 and ky1 - 0.5 <= ty <= ky2 + 0.5 for kx1, ky1, kx2, ky2 in fcu_keepout_boxes):
                continue
            clear = True
            for fp in board.GetFootprints():
                for p in fp.Pads():
                    pp = p.GetPosition()
                    if abs(pcbnew.ToMM(pp.x) - x0) < 2.0 and abs(pcbnew.ToMM(pp.y) - ty) < 1.5:
                        clear = False
                        break
                if not clear:
                    break
            if not clear:
                continue
            for tr in board.GetTracks():
                sp = tr.GetPosition() if tr.Type() == pcbnew.PCB_VIA_T else tr.GetStart()
                if abs(pcbnew.ToMM(sp.x) - x0) < 2.0 and abs(pcbnew.ToMM(sp.y) - ty) < 1.5:
                    clear = False
                    break
            if clear:
                _inject_track(board, fcu, fnet, x0 - 0.5, ty, x0 + 0.5, ty, w)
                return f"edge y={edge_y:.2f}, track_y={ty:.3f}, delta={delta_mm:+.2f}"
    return None


def _perturb_unconnected_break(board: pcbnew.BOARD) -> str | None:
    # Pick a 2-pad Default signal net with at least 1 unlocked track, and delete all its unlocked tracks
    net_pad_counts: dict[str, int] = {}
    for fp in board.GetFootprints():
        for p in fp.Pads():
            nn = p.GetNetname()
            if nn:
                net_pad_counts[nn] = net_pad_counts.get(nn, 0) + 1
    tracks_by_net: dict[str, list] = {}
    for tr in board.GetTracks():
        if tr.Type() == pcbnew.PCB_TRACE_T and not tr.IsLocked():
            nn = tr.GetNetname()
            if nn and net_pad_counts.get(nn, 0) == 2 and nn not in ("GND", "+3V3", "+5V", "+1V8", "+1V2"):
                tracks_by_net.setdefault(nn, []).append(tr)
    for nn, trs in tracks_by_net.items():
        if trs:
            for tr in trs:
                board.Delete(tr)
            return f"deleted {len(trs)} unlocked segments on {nn}"
    return None


def _extract_board_rule_params(pcb_path: pathlib.Path) -> tuple[float, float, float, float]:
    """Read board-native (default_clr, hole_clr, h2h, edge_clr) from staged IR."""
    with StagedBoard(pcb_path, prefix="diff_rules_") as sb:
        assert sb.work_pcb is not None
        ir, _ = export_board_to_ir(sb.work_pcb, include_tasks=False)
    default_clr = 0.10
    for nc in ir.get("netclasses", []):
        if nc.get("name") == "Default" and nc.get("default_clearance_mm") is not None:
            default_clr = float(nc["default_clearance_mm"])
            break
    ec = ir.get("meta", {}).get("engine_config", {})
    hole_clr = float(ec.get("default_min_hole_clearance_mm") or 0.20)
    h2h = float(ec.get("default_min_hole_to_hole_mm") or 0.20)
    edge_clr = float(ir.get("outline", {}).get("edge_clearance_mm") or 0.30)
    return default_clr, hole_clr, h2h, edge_clr


def run_board_suite(board_key: str, pcb_path: pathlib.Path, router_bin: pathlib.Path) -> dict[str, Any]:
    default_clr, hole_clr, h2h, edge_clr = _extract_board_rule_params(pcb_path)
    cases: list[tuple[str, Any]] = [
        ("baseline", lambda b: "unmodified"),
        ("pad_corner_fail", lambda b: _perturb_pad_corner(b, -0.02, default_clr_mm=default_clr)),
        ("pad_corner_pass", lambda b: _perturb_pad_corner(b, +0.02, default_clr_mm=default_clr)),
        ("via_hole_fail", lambda b: _perturb_via_hole(b, -0.02, hole_clr_mm=hole_clr, h2h_mm=h2h)),
        ("via_hole_pass", lambda b: _perturb_via_hole(b, +0.02, hole_clr_mm=hole_clr, h2h_mm=h2h)),
        ("courtyard_in_pass", lambda b: _perturb_courtyard_width(b, True)),
        ("courtyard_out_fail", lambda b: _perturb_courtyard_width(b, False)),
        ("keepout_fail", _perturb_keepout_and_plane),
        ("board_edge_fail", lambda b: _perturb_board_edge(b, -0.02, edge_clr_mm=edge_clr)),
        ("board_edge_pass", lambda b: _perturb_board_edge(b, +0.02, edge_clr_mm=edge_clr)),
        ("unconnected_break", _perturb_unconnected_break),
    ]

    results: list[dict[str, Any]] = []
    fn_total = 0
    fp_total = 0
    base_k_edge = 0
    base_r_edge = 0
    base_k_unconn = 0
    base_r_unconn = 0

    for cname, mut_fn in cases:
        with StagedBoard(pcb_path, prefix=f"diff_{board_key}_{cname}_") as sb:
            assert sb.work_pcb is not None and sb.tmp_dir is not None
            b = sb.load()
            note = mut_fn(b)
            if note is None:
                results.append({"case": cname, "skipped": True})
                continue
            if cname != "baseline":
                sb.save_filled(b)

            kd, k_ms = _run_kicad_drc(sb.work_pcb, sb.tmp_dir / "kicad_drc.json")
            rd, r_ms, export_ms = _run_rust_verify_drc(sb.work_pcb, router_bin, sb.tmp_dir)
            cmp_res = _compare_reports(kd, rd)
            k_items = _normalize_kicad(kd)
            r_items = _normalize_rust(rd)
            k_edge = sum(1 for x in k_items if x["cat"] == "board_edge")
            r_edge = sum(1 for x in r_items if x["cat"] == "board_edge")
            k_unconn = sum(1 for x in k_items if x["cat"] == "unconnected")
            r_unconn = sum(1 for x in r_items if x["cat"] == "unconnected")
            if cname == "baseline":
                base_k_edge, base_r_edge = k_edge, r_edge
                base_k_unconn, base_r_unconn = k_unconn, r_unconn

            fn_total += len(cmp_res["false_negatives"])
            fp_total += len(cmp_res["false_positives"])
            results.append({
                "case": cname,
                "note": note,
                "kicad_ms": k_ms,
                "rust_ms": r_ms,
                "export_ms": export_ms,
                **cmp_res,
            })
            print(
                f"[{board_key}] {cname:20s} k={cmp_res['kicad_count']:2d} r={cmp_res['rust_count']:2d} "
                f"fn={len(cmp_res['false_negatives'])} fp={len(cmp_res['false_positives'])} "
                f"({k_ms}ms vs {r_ms}ms) cats={cmp_res['rust_cats']} | {note}"
            )
            if cname == "board_edge_fail":
                assert k_edge > base_k_edge and r_edge > base_r_edge, cmp_res
            elif cname == "board_edge_pass":
                assert k_edge <= base_k_edge and r_edge <= base_r_edge, cmp_res
            elif cname == "unconnected_break":
                assert k_unconn > base_k_unconn and r_unconn > base_r_unconn, cmp_res
            for fn in cmp_res["false_negatives"]:
                print(f"    FALSE NEGATIVE: {fn}")
            for fp in cmp_res["false_positives"][:3]:
                print(f"    false positive: {fp}")

    return {
        "board": board_key,
        "pcb": str(pcb_path),
        "total_false_negatives": fn_total,
        "total_false_positives": fp_total,
        "cases": results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Differential DRC harness: router-cli verify-drc vs kicad-cli")
    ap.add_argument(
        "--boards",
        nargs="+",
        default=None,
        help="OSS corpus board IDs from corpus_manifest.yaml",
    )
    ap.add_argument(
        "--pcb",
        nargs="+",
        type=pathlib.Path,
        default=None,
        help="Explicit .kicad_pcb path(s) to evaluate",
    )
    ap.add_argument("--router-bin", type=pathlib.Path, default=None)
    ap.add_argument("--out", type=pathlib.Path, default=THIS_DIR / "diff_drc_report.json")
    args = ap.parse_args()

    router_bin = find_router_bin(args.router_bin)
    targets = _resolve_target_boards(args.boards, args.pcb)
    board_reports = []
    tot_fn = 0
    tot_fp = 0
    for key, pcb_path in targets:
        rep = run_board_suite(key, pcb_path, router_bin)
        board_reports.append(rep)
        tot_fn += rep["total_false_negatives"]
        tot_fp += rep["total_false_positives"]

    summary = {
        "total_false_negatives": tot_fn,
        "total_false_positives": tot_fp,
        "boards": board_reports,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\nSUMMARY: total_false_negatives={tot_fn}, total_false_positives={tot_fp}, report={args.out}")
    return 0 if tot_fn == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

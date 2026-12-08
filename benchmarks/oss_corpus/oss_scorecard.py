#!/usr/bin/env python3
"""Open-Source PCB Corpus Scorecard & Sandbox Evaluator (Phase 0 / S1+S2).

Run with KiCad Python:
  /Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3 \
    tools/pcb-router/benchmarks/oss_corpus/oss_scorecard.py --mode oracle --board all --fab-profile jlc
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import pathlib
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

import pcbnew
import yaml
from PIL import Image, ImageDraw

THIS_DIR = pathlib.Path(__file__).resolve().parent
BENCH_DIR = THIS_DIR.parent
ROUTER_ROOT = BENCH_DIR.parent
ADAPTER_DIR = ROUTER_ROOT / "adapters" / "kicad-python"

if str(ADAPTER_DIR) not in sys.path:
    sys.path.insert(0, str(ADAPTER_DIR))
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

from router_paths import (  # noqa: E402
    OSS_CACHE_DIR as CACHE_DIR,
    OSS_MANIFEST as DEFAULT_MANIFEST,
    format_relative_to_router,
)

DEFAULT_RENDER_DIR = CACHE_DIR / "renders"

from diff_drc_harness import KICAD_TO_CAT, NON_ROUTING_KICAD_TYPES, RUST_TO_CAT  # noqa: E402
from router_bridge import (  # noqa: E402
    _run_kicad_drc,
    apply_route_result,
    close_pour_connectivity,
    export_board_to_ir,
    extract_net_width_intent,
    find_router_bin,
    run_guarded_gloss_and_cleanup,
)
from silkscreen_solver import SILK_TYPES, solve_silkscreen_in_memory  # noqa: E402
from staged_board import discretize_arc_to_segments, save_filled_board, stage_board_triplet  # noqa: E402


def _sanitize_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "layer"


def collect_board_metrics(board: pcbnew.BOARD) -> dict[str, Any]:
    cu_stack = list(board.GetEnabledLayers().CuStack())
    cu_names = [board.GetLayerName(lid) for lid in cu_stack]
    fcu = cu_stack[0] if cu_stack else pcbnew.F_Cu

    bb = board.GetBoardEdgesBoundingBox()
    width_mm = round(pcbnew.ToMM(bb.GetWidth()), 3)
    height_mm = round(pcbnew.ToMM(bb.GetHeight()), 3)

    net_pads: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    pad_count = 0
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            pad_count += 1
            nn = pad.GetNetname()
            if nn:
                p = pad.GetPosition()
                net_pads[nn].append((pcbnew.ToMM(p.x), pcbnew.ToMM(p.y)))

    track_len_by_net: dict[str, float] = collections.defaultdict(float)
    tracks_by_layer: dict[str, int] = {name: 0 for name in cu_names}
    via_pts: list[tuple[float, float]] = []
    track_count = 0
    via_count = 0
    total_track_len = 0.0
    wide_track_len = 0.0
    min_track_w = math.inf
    max_track_w = 0.0
    min_via_dia = math.inf
    min_via_drill = math.inf

    for item in board.GetTracks():
        t = item.Type()
        if t in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
            track_count += 1
            lname = board.GetLayerName(item.GetLayer())
            tracks_by_layer[lname] = tracks_by_layer.get(lname, 0) + 1
            if t == pcbnew.PCB_ARC_T:
                seg_len = pcbnew.ToMM(item.GetLength())
            else:
                s, e = item.GetStart(), item.GetEnd()
                seg_len = math.hypot(pcbnew.ToMM(e.x - s.x), pcbnew.ToMM(e.y - s.y))
            total_track_len += seg_len
            w = pcbnew.ToMM(item.GetWidth())
            if w > 0:
                min_track_w = min(min_track_w, w)
                max_track_w = max(max_track_w, w)
                if w >= 0.40 - 1e-4:
                    wide_track_len += seg_len
            nn = item.GetNetname()
            if nn:
                track_len_by_net[nn] += seg_len
        elif t == pcbnew.PCB_VIA_T:
            via_count += 1
            vp = item.GetPosition()
            via_pts.append((pcbnew.ToMM(vp.x), pcbnew.ToMM(vp.y)))
            dia = pcbnew.ToMM(item.GetWidth(fcu))
            drill = pcbnew.ToMM(
                item.GetDrillValue() if hasattr(item, "GetDrillValue") else item.GetDrill()
            )
            if dia > 0:
                min_via_dia = min(min_via_dia, dia)
            if drill > 0:
                min_via_drill = min(min_via_drill, drill)

    via_dispersion_mm = 0.0
    if len(via_pts) >= 2:
        nn_dists = []
        for idx_a, (xa, ya) in enumerate(via_pts):
            min_d = min(
                math.hypot(xa - xb, ya - yb)
                for idx_b, (xb, yb) in enumerate(via_pts)
                if idx_b != idx_a
            )
            nn_dists.append(min_d)
        via_dispersion_mm = round(sum(nn_dists) / len(nn_dists), 3)

    detour_ratios: list[float] = []
    for nn, pts in net_pads.items():
        if len(pts) < 2 or track_len_by_net.get(nn, 0.0) <= 0.1:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))
        if hpwl >= 0.5:
            detour_ratios.append(track_len_by_net[nn] / hpwl)
    detour_ratios.sort()
    avg_detour = round(sum(detour_ratios) / len(detour_ratios), 3) if detour_ratios else 1.0
    p95_detour = (
        round(detour_ratios[min(len(detour_ratios) - 1, int(0.95 * len(detour_ratios)))], 3)
        if detour_ratios
        else 1.0
    )

    return {
        "layer_count": len(cu_stack),
        "copper_layers": cu_names,
        "board_size_mm": [width_mm, height_mm],
        "footprint_count": len(board.GetFootprints()),
        "pad_count": pad_count,
        "net_count": board.GetNetCount(),
        "track_count": track_count,
        "tracks_by_layer": tracks_by_layer,
        "total_track_length_mm": round(total_track_len, 3),
        "via_count": via_count,
        "via_dispersion_mm": via_dispersion_mm,
        "zone_count": len(board.Zones()),
        "routed_multi_pin_nets": len(detour_ratios),
        "avg_detour_ratio": avg_detour,
        "p95_detour_ratio": p95_detour,
        "min_track_width_mm": None if math.isinf(min_track_w) else round(min_track_w, 4),
        "max_track_width_mm": round(max_track_w, 4) if max_track_w > 0.0 else None,
        "wide_track_length_mm": round(wide_track_len, 3),
        "min_via_diameter_mm": None if math.isinf(min_via_dia) else round(min_via_dia, 4),
        "min_via_drill_mm": None if math.isinf(min_via_drill) else round(min_via_drill, 4),
    }


def check_jlc_dfm(
    board: pcbnew.BOARD,
    fab_profiles: dict[str, Any],
    staged_pcb: pathlib.Path | None = None,
) -> dict[str, Any]:
    jlc = fab_profiles.get("jlc_standard", {})
    cu_stack = list(board.GetEnabledLayers().CuStack())
    fcu = cu_stack[0] if cu_stack else pcbnew.F_Cu
    tier_key = "two_layer" if len(cu_stack) <= 2 else "multi_layer"
    thresh = jlc.get(tier_key, {})
    req_w = float(thresh.get("min_track_width_mm", 0.127))
    req_clr = float(thresh.get("min_clearance_mm", 0.127))
    req_drill = float(thresh.get("min_via_drill_mm", 0.30))
    req_via_dia = float(thresh.get("min_via_diameter_mm", 0.45))

    ds = board.GetDesignSettings()
    board_min_clr = pcbnew.ToMM(ds.m_MinClearance)
    if staged_pcb is not None:
        pro_path = staged_pcb.with_suffix(".kicad_pro")
        if pro_path.exists():
            try:
                pro_data = json.loads(pro_path.read_text(encoding="utf-8"))
                classes = pro_data.get("net_settings", {}).get("classes", [])
                default_nc = next((c for c in classes if c.get("name") == "Default"), classes[0] if classes else None)
                if default_nc and "clearance" in default_nc:
                    board_min_clr = float(default_nc["clearance"])
            except Exception:
                pass
    if board_min_clr <= 0.0 and hasattr(ds, "GetSmallestClearanceValue"):
        board_min_clr = pcbnew.ToMM(ds.GetSmallestClearanceValue())

    below_track = 0
    below_via_dia = 0
    below_via_drill = 0
    min_w = math.inf
    min_vd = math.inf
    min_dr = math.inf
    for item in board.GetTracks():
        t = item.Type()
        if t in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
            w = pcbnew.ToMM(item.GetWidth())
            if w > 0:
                min_w = min(min_w, w)
                if w + 1e-4 < req_w:
                    below_track += 1
        elif t == pcbnew.PCB_VIA_T:
            dia = pcbnew.ToMM(item.GetWidth(fcu))
            drill = pcbnew.ToMM(
                item.GetDrillValue() if hasattr(item, "GetDrillValue") else item.GetDrill()
            )
            if dia > 0:
                min_vd = min(min_vd, dia)
                if dia + 1e-4 < req_via_dia:
                    below_via_dia += 1
            if drill > 0:
                min_dr = min(min_dr, drill)
                if drill + 1e-4 < req_drill:
                    below_via_drill += 1

    return {
        "profile": "jlc_standard",
        "tier": tier_key,
        "thresholds_mm": thresh,
        "default_netclass_clearance_mm": round(board_min_clr, 4),
        "clearance_below_jlc_default": board_min_clr + 1e-4 < req_clr,
        "min_observed_mm": {
            "track_width": None if math.isinf(min_w) else round(min_w, 4),
            "via_diameter": None if math.isinf(min_vd) else round(min_vd, 4),
            "via_drill": None if math.isinf(min_dr) else round(min_dr, 4),
        },
        "below_standard_counts": {
            "tracks": below_track,
            "via_diameter": below_via_dia,
            "via_drill": below_via_drill,
        },
        "jlc_standard_ready": (
            below_track == 0
            and below_via_dia == 0
            and below_via_drill == 0
            and not (board_min_clr + 1e-4 < req_clr)
        ),
    }


def run_drc_pair(
    staged_pcb: pathlib.Path,
    tmp_dir: pathlib.Path,
    router_bin: pathlib.Path,
    exemptions: set[str] | None = None,
    exempt_intrinsic: bool = False,
) -> dict[str, Any]:
    exemptions = exemptions or set()
    drc_json_path = tmp_dir / "kicad_drc.json"
    drc = _run_kicad_drc(staged_pcb, drc_json_path, refill_zones=True)

    # Opt-in per board: a violation whose items reference no track / via / board zone is a
    # footprint-intrinsic property of the source design (pad vs NPTH inside one connector,
    # mounting-hole padstack, pad vs Edge.Cuts) that routing can neither cause nor fix.
    copper_uuids: set[str] = set()
    if exempt_intrinsic:
        _b = pcbnew.LoadBoard(str(staged_pcb))
        copper_uuids = {t.m_Uuid.AsString() for t in _b.GetTracks()}
        copper_uuids |= {z.m_Uuid.AsString() for z in _b.Zones()}
    intrinsic_list: list[dict[str, Any]] = []

    unconnected = len(drc.get("unconnected_items", []))
    fatal_list: list[dict[str, Any]] = []
    silk_list: list[dict[str, Any]] = []
    other_list: list[dict[str, Any]] = []
    dangling_cnt = 0
    for v in drc.get("violations", []):
        vt = v.get("type", "")
        if vt in ("track_dangling", "via_dangling"):
            dangling_cnt += 1
        if vt in SILK_TYPES:
            silk_list.append(v)
        elif vt in NON_ROUTING_KICAD_TYPES:
            other_list.append(v)
        elif vt in exemptions:
            continue
        elif (
            exempt_intrinsic
            and v.get("items")
            and not any(it.get("uuid") in copper_uuids for it in v["items"])
        ):
            intrinsic_list.append(v)
        else:
            fatal_list.append(v)

    ir_dict, _ = export_board_to_ir(staged_pcb, include_tasks=False)
    ir_path = tmp_dir / "verify_board.ir.json"
    ir_path.write_text(json.dumps(ir_dict), encoding="utf-8")
    vd_out = tmp_dir / "rust_verify_drc.json"
    subprocess.run(
        [str(router_bin), "verify-drc", "--input", str(ir_path), "--output", str(vd_out)],
        capture_output=True,
        text=True,
        check=False,
    )
    vd = json.loads(vd_out.read_text(encoding="utf-8")) if vd_out.exists() else {}
    rust_viols = vd.get("violations", [])
    rust_unconn = vd.get("unconnected", [])

    kicad_cats = collections.Counter(KICAD_TO_CAT.get(v.get("type", ""), v.get("type", "")) for v in fatal_list)
    rust_cats = collections.Counter(RUST_TO_CAT.get(v.get("kind", ""), v.get("kind", "")) for v in rust_viols)
    missed_cats = {
        cat: cnt for cat, cnt in kicad_cats.items() if cnt > 0 and rust_cats.get(cat, 0) == 0
    }

    return {
        "kicad_unconnected": unconnected,
        "kicad_fatal_routing_drc": len(fatal_list),
        "kicad_fatal_by_type": dict(collections.Counter(v.get("type", "") for v in fatal_list)),
        "kicad_footprint_intrinsic_drc": len(intrinsic_list),
        "kicad_footprint_intrinsic_by_type": dict(collections.Counter(v.get("type", "") for v in intrinsic_list)),
        "kicad_silkscreen_drc": len(silk_list),
        "kicad_dangling_drc": dangling_cnt,
        "kicad_other_non_routing_drc": len(other_list),
        "rust_verify_violations": len(rust_viols),
        "rust_verify_unconnected": len(rust_unconn),
        "rust_diff_false_negative_cats": missed_cats,
        "rust_diff_false_negative_count": sum(missed_cats.values()),
    }


def render_hidden_ground_pngs(
    board: pcbnew.BOARD,
    out_dir: pathlib.Path,
    prefix: str,
    board_title: str,
    only_layers: set[str] | None = None,
) -> list[str]:
    """Render per-copper-layer PNGs with all zones/ground copper hidden for visual inspection."""
    out_dir.mkdir(parents=True, exist_ok=True)
    bb = board.GetBoardEdgesBoundingBox()
    bx0 = pcbnew.ToMM(bb.GetX()) - 2.0
    by0 = pcbnew.ToMM(bb.GetY()) - 2.0
    bw = max(5.0, pcbnew.ToMM(bb.GetWidth()) + 4.0)
    bh = max(5.0, pcbnew.ToMM(bb.GetHeight()) + 4.0)
    scale = max(8.0, min(20.0, 1800.0 / max(bw, bh)))
    img_w = max(200, int(math.ceil(bw * scale)))
    img_h = max(200, int(math.ceil(bh * scale)))

    def to_px(x_mm: float, y_mm: float) -> tuple[int, int]:
        return (int(round((x_mm - bx0) * scale)), int(round((y_mm - by0) * scale)))

    cu_stack = list(board.GetEnabledLayers().CuStack())
    fcu = cu_stack[0] if cu_stack else pcbnew.F_Cu
    layer_colors = [
        (255, 85, 85),
        (90, 195, 255),
        (255, 180, 70),
        (140, 175, 255),
    ]
    saved_paths: list[str] = []

    for idx, klid in enumerate(cu_stack):
        lname = board.GetLayerName(klid)
        if only_layers is not None and lname not in only_layers:
            continue
        img = Image.new("RGB", (img_w, img_h), (16, 18, 24))
        draw = ImageDraw.Draw(img)

        # Outline box / Edge.Cuts segments
        ox0, oy0 = to_px(pcbnew.ToMM(bb.GetX()), pcbnew.ToMM(bb.GetY()))
        ox1, oy1 = to_px(pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom()))
        draw.rectangle([ox0, oy0, ox1, oy1], outline=(110, 115, 130), width=2)
        for dw in board.GetDrawings():
            if dw.GetLayer() == pcbnew.Edge_Cuts and isinstance(dw, pcbnew.PCB_SHAPE):
                shape = dw.GetShape()
                if shape == pcbnew.SHAPE_T_SEGMENT:
                    s, e = dw.GetStart(), dw.GetEnd()
                    draw.line([to_px(pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)), to_px(pcbnew.ToMM(e.x), pcbnew.ToMM(e.y))], fill=(180, 185, 200), width=2)

        # Pads on this copper layer (rendered at true geometry + drill hole)
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if not pad.GetLayerSet().Contains(klid):
                    continue
                pos = pad.GetPosition()
                sz = pad.GetSize()
                px, py = to_px(pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y))
                w_mm, h_mm = pcbnew.ToMM(sz.x), pcbnew.ToMM(sz.y)
                rx = max(2, int(round(0.5 * w_mm * scale)))
                ry = max(2, int(round(0.5 * h_mm * scale)))
                col = (95, 210, 125) if pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH else (175, 165, 130)
                shape = pad.GetShape()
                deg = float(pad.GetOrientationDegrees())
                deg_mod90 = deg % 90.0
                is_axis_aligned = deg_mod90 < 1e-3 or (90.0 - deg_mod90) < 1e-3
                if shape == pcbnew.PAD_SHAPE_CIRCLE and abs(rx - ry) <= 1:
                    draw.ellipse([px - rx, py - ry, px + rx, py + ry], fill=col)
                elif is_axis_aligned:
                    q90 = int(round(deg / 90.0)) % 2
                    if q90 == 1:
                        rx, ry = ry, rx
                    if shape == pcbnew.PAD_SHAPE_OVAL:
                        draw.rounded_rectangle([px - rx, py - ry, px + rx, py + ry], radius=min(rx, ry), fill=col)
                    elif shape == pcbnew.PAD_SHAPE_ROUNDRECT:
                        draw.rounded_rectangle([px - rx, py - ry, px + rx, py + ry], radius=max(1, int(round(0.25 * min(rx, ry)))), fill=col)
                    else:
                        draw.rectangle([px - rx, py - ry, px + rx, py + ry], fill=col)
                else:
                    cx_mm, cy_mm = pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)
                    hw_mm, hh_mm = 0.5 * w_mm, 0.5 * h_mm
                    rad = math.radians(-deg)
                    cs, sn = math.cos(rad), math.sin(rad)
                    pts = [
                        to_px(cx_mm + lx * cs - ly * sn, cy_mm + lx * sn + ly * cs)
                        for lx, ly in ((-hw_mm, -hh_mm), (hw_mm, -hh_mm), (hw_mm, hh_mm), (-hw_mm, hh_mm))
                    ]
                    draw.polygon(pts, fill=col)
                if pad.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH):
                    dsz = pad.GetDrillSize()
                    dw_mm, dh_mm = pcbnew.ToMM(dsz.x), pcbnew.ToMM(dsz.y)
                    if dw_mm > 0.0 and dh_mm > 0.0:
                        drx = max(1, int(round(0.5 * dw_mm * scale)))
                        dry = max(1, int(round(0.5 * dh_mm * scale)))
                        if is_axis_aligned and int(round(deg / 90.0)) % 2 == 1:
                            drx, dry = dry, drx
                        draw.ellipse([px - drx, py - dry, px + drx, py + dry], fill=(16, 18, 24))

        # Tracks on this layer ONLY (zones hidden!)
        trk_col = layer_colors[idx % len(layer_colors)]
        trk_n = 0
        for item in board.GetTracks():
            if item.GetLayer() != klid:
                continue
            if item.Type() == pcbnew.PCB_TRACE_T:
                trk_n += 1
                s, e = item.GetStart(), item.GetEnd()
                w_px = max(1, int(round(pcbnew.ToMM(item.GetWidth()) * scale)))
                draw.line(
                    [to_px(pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)), to_px(pcbnew.ToMM(e.x), pcbnew.ToMM(e.y))],
                    fill=trk_col,
                    width=w_px,
                )
            elif item.Type() == pcbnew.PCB_ARC_T:
                trk_n += 1
                w_px = max(1, int(round(pcbnew.ToMM(item.GetWidth()) * scale)))
                for (ax, ay), (bx, by) in discretize_arc_to_segments(item):
                    draw.line([to_px(ax, ay), to_px(bx, by)], fill=trk_col, width=w_px)

        # Vias
        via_n = 0
        for item in board.GetTracks():
            if item.Type() == pcbnew.PCB_VIA_T:
                via_n += 1
                p = item.GetPosition()
                cx, cy = to_px(pcbnew.ToMM(p.x), pcbnew.ToMM(p.y))
                r_px = max(2, int(round(0.5 * pcbnew.ToMM(item.GetWidth(fcu)) * scale)))
                hr_px = max(1, int(round(0.35 * r_px)))
                draw.ellipse([cx - r_px, cy - r_px, cx + r_px, cy + r_px], fill=(245, 220, 90))
                draw.ellipse([cx - hr_px, cy - hr_px, cx + hr_px, cy + hr_px], fill=(16, 18, 24))

        draw.rectangle([4, 4, min(img_w - 4, 620), 26], fill=(10, 12, 16))
        draw.text(
            (10, 8),
            f"{board_title} | {lname} | GROUND HIDDEN | tracks={trk_n} vias={via_n}",
            fill=(235, 240, 245),
        )
        out_path = out_dir / f"{prefix}__{_sanitize_name(lname)}_nognd.png"
        img.save(out_path)
        saved_paths.append(format_relative_to_router(out_path))
    return saved_paths


def _select_s1_window(board: pcbnew.BOARD, mask_cfg: dict[str, Any]) -> tuple[float, float, float, float]:
    if "bbox" in mask_cfg:
        b = mask_cfg["bbox"]
        return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
    win_mm = float(mask_cfg.get("window_mm", 8.0))
    pts: list[tuple[float, float]] = []
    for item in board.GetTracks():
        if not item.IsLocked():
            if item.Type() == pcbnew.PCB_TRACE_T:
                s, e = item.GetStart(), item.GetEnd()
                pts.append((0.5 * pcbnew.ToMM(s.x + e.x), 0.5 * pcbnew.ToMM(s.y + e.y)))
            elif item.Type() == pcbnew.PCB_ARC_T:
                m = item.GetMid()
                pts.append((pcbnew.ToMM(m.x), pcbnew.ToMM(m.y)))
    if not pts:
        bb = board.GetBoardEdgesBoundingBox()
        cx = pcbnew.ToMM(bb.GetCenter().x)
        cy = pcbnew.ToMM(bb.GetCenter().y)
    else:
        # Pick unlocked trace cluster centroid with highest neighbor count inside window
        best_score = -1
        best_pt = pts[0]
        half = 0.5 * win_mm
        for px, py in pts[:: max(1, len(pts) // 80)]:
            cnt = sum(1 for qx, qy in pts if abs(qx - px) <= half and abs(qy - py) <= half)
            if cnt > best_score:
                best_score = cnt
                best_pt = (px, py)
        cx, cy = best_pt
    half = 0.5 * win_mm
    return (cx - half, cy - half, cx + half, cy + half)


def _strip_tracks_in_box(board: pcbnew.BOARD, box: tuple[float, float, float, float] | None, keep_locked: bool) -> int:
    removed = 0
    x0, y0, x1, y1 = box if box is not None else (-1e9, -1e9, 1e9, 1e9)
    for item in list(board.GetTracks()):
        if keep_locked and item.IsLocked():
            continue
        t = item.Type()
        if t in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
            s, e = item.GetStart(), item.GetEnd()
            sx, sy = pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)
            ex, ey = pcbnew.ToMM(e.x), pcbnew.ToMM(e.y)
            mx, my = (pcbnew.ToMM(item.GetMid().x), pcbnew.ToMM(item.GetMid().y)) if t == pcbnew.PCB_ARC_T else (0.5 * (sx + ex), 0.5 * (sy + ey))
            in_box = (x0 <= mx <= x1 and y0 <= my <= y1) or (x0 <= sx <= x1 and y0 <= sy <= y1) or (x0 <= ex <= x1 and y0 <= ey <= y1)
            if box is None or in_box:
                board.Delete(item)
                removed += 1
        elif t == pcbnew.PCB_VIA_T:
            if box is None:
                board.Delete(item)
                removed += 1
            else:
                p = item.GetPosition()
                vx, vy = pcbnew.ToMM(p.x), pcbnew.ToMM(p.y)
                if x0 <= vx <= x1 and y0 <= vy <= y1:
                    board.Delete(item)
                    removed += 1
    return removed


def evaluate_board(
    entry: dict[str, Any],
    mode: str,
    fab_profiles: dict[str, Any],
    fab_profile: str | None,
    render_dir: pathlib.Path,
    router_bin: pathlib.Path,
    perturb_seed: int | None = None,
    skip_pour_closure: bool = False,
) -> dict[str, Any]:
    bid = entry["id"]
    src_pcb = CACHE_DIR / bid / entry["pcb_relpath"]
    if not src_pcb.exists():
        raise FileNotFoundError(f"Missing cached board {src_pcb}; run fetch_oss_corpus.py first.")
    exemptions = set(entry.get("known_oracle_exemptions", []))
    exempt_intrinsic = bool(entry.get("exempt_footprint_intrinsic_drc", False))

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix=f"oss_eval_{bid}_{mode}_") as td:
        tdp = pathlib.Path(td)
        staged = stage_board_triplet(src_pcb, tdp)
        board = pcbnew.LoadBoard(str(staged))

        oracle_metrics = collect_board_metrics(board)
        oracle_drc = run_drc_pair(
            staged, tdp / "oracle_drc", router_bin, exemptions=exemptions, exempt_intrinsic=exempt_intrinsic
        )
        result: dict[str, Any] = {
            "id": bid,
            "lesson": entry["lesson"],
            "name": entry["name"],
            "license": entry["license"],
            "commit_sha": entry["commit_sha"],
            "mode": mode,
            "has_pro": (tdp / f"{staged.stem}.kicad_pro").exists(),
            "has_dru": (tdp / f"{staged.stem}.kicad_dru").exists(),
            "oracle_metrics": oracle_metrics,
            "oracle_drc": oracle_drc,
        }
        if fab_profile == "jlc":
            result["oracle_jlc_dfm"] = check_jlc_dfm(board, fab_profiles, staged_pcb=staged)

        if mode == "oracle":
            result["renders"] = render_hidden_ground_pngs(board, render_dir, f"{bid}__oracle", entry["name"])
            result["elapsed_s"] = round(time.perf_counter() - t0, 3)
            return result

        # S1 or S2 sandbox mutation & route
        render_hidden_ground_pngs(board, render_dir, f"{bid}__{mode}_before", f"{entry['name']} BEFORE")
        net_width_overrides = extract_net_width_intent(board, staged)
        keep_locked = bool(entry.get("s2_keep_locked", True))
        mask_box = _select_s1_window(board, entry.get("s1_mask", {})) if mode == "s1" else None
        removed = _strip_tracks_in_box(board, mask_box, keep_locked=keep_locked)
        save_filled_board(board, staged)

        ir_dict, _ = export_board_to_ir(
            staged,
            include_tasks=True,
            net_width_overrides=net_width_overrides,
        )
        ir_path = tdp / "route_in.ir.json"
        route_out = tdp / "route_out.json"
        stage_dir = tdp / "stages"
        ir_path.write_text(json.dumps(ir_dict), encoding="utf-8")

        cmd = [str(router_bin), "route", "--input", str(ir_path), "--output", str(route_out), "--staged"]
        if mode == "s2":
            cmd.extend(["--stage-dir", str(stage_dir)])
        if perturb_seed is not None:
            cmd.extend(["--perturb-seed", str(perturb_seed)])
            result["perturb_seed"] = perturb_seed
        route_res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if route_res.returncode != 0 or not route_out.exists():
            raise RuntimeError(f"router-cli route failed ({route_res.returncode}): {route_res.stderr}")

        route_payload = json.loads(route_out.read_text(encoding="utf-8"))
        stage_renders: list[str] = []
        if mode == "s2" and stage_dir.exists():
            for st_key in ("T0_ground", "T1_power", "T3_bus"):
                st_ir_path = stage_dir / f"stage_{st_key}.ir.json"
                if not st_ir_path.exists():
                    continue
                st_data = json.loads(st_ir_path.read_text(encoding="utf-8"))
                st_td = tdp / f"vis_{st_key}"
                st_pcb = stage_board_triplet(staged, st_td)
                st_res_path = st_td / "res.json"
                st_res_path.write_text(
                    json.dumps({
                        "committed_tracks": st_data.get("tracks", []),
                        "committed_vias": st_data.get("vias", []),
                        "ripped_track_uuids": [],
                        "ripped_via_uuids": [],
                        "moved_footprints": [],
                    }),
                    encoding="utf-8",
                )
                apply_route_result(
                    st_pcb,
                    st_res_path,
                    protected_layers={lyr["name"] for lyr in ir_dict["layers"] if lyr["role"] == "reference_plane"},
                )
                st_board = pcbnew.LoadBoard(str(st_pcb))
                stage_renders.extend(
                    render_hidden_ground_pngs(
                        st_board,
                        render_dir,
                        f"{bid}__{mode}_stage_{st_key}",
                        f"{entry['name']} {mode.upper()} {st_key}",
                        only_layers={"F.Cu"},
                    )
                )

        protected_layers = {lyr["name"] for lyr in ir_dict["layers"] if lyr["role"] == "reference_plane"}
        apply_stats = apply_route_result(staged, route_out, protected_layers=protected_layers)
        routed_board = pcbnew.LoadBoard(str(staged))
        save_filled_board(routed_board, staged)

        if skip_pour_closure:
            pour_closure_stats = {"skipped": True}
        else:
            pour_closure_stats = close_pour_connectivity(
                staged,
                router_bin,
                net_width_overrides=net_width_overrides,
                initial_task_count=len(ir_dict.get("tasks", [])),
            )
        gloss_stats = run_guarded_gloss_and_cleanup(
            staged,
            router_bin,
            net_width_overrides=net_width_overrides,
        )

        routed_board = pcbnew.LoadBoard(str(staged))
        visible_refs = {
            fp.GetReference()
            for fp in routed_board.GetFootprints()
            if fp.Reference().IsVisible()
        }
        silk_stats = solve_silkscreen_in_memory(staged, tdp / "silk", visible_refs=visible_refs)

        final_board = pcbnew.LoadBoard(str(staged))
        after_metrics = collect_board_metrics(final_board)
        after_drc = run_drc_pair(
            staged, tdp / "after_drc", router_bin, exemptions=exemptions, exempt_intrinsic=exempt_intrinsic
        )
        after_renders = render_hidden_ground_pngs(
            final_board, render_dir, f"{bid}__{mode}_after", f"{entry['name']} {mode.upper()} AFTER"
        )

        gate_passed = (
            after_drc["kicad_fatal_routing_drc"] == 0
            and after_drc["kicad_unconnected"] == 0
            and after_drc["rust_diff_false_negative_count"] == 0
        )
        stage_audits = route_payload.get("stage_audits", [])
        route_metrics = route_payload.get("metrics", {})
        p1_audit = next((a for a in stage_audits if a.get("stage") == "P1_referendum_replan"), {})
        t4e_audit = next((a for a in stage_audits if a.get("stage") == "T4E_referendum_settle"), {})
        referendum_stats = {
            "p1_taxed": int(p1_audit.get("tasks_in", 0)),
            "p1_accepted": int(p1_audit.get("tasks_routed", 0)),
            "t4e_candidates": int(t4e_audit.get("tasks_in", 0)),
            "t4e_committed": int(t4e_audit.get("tasks_routed", 0)),
            "t4f_shove_vias_saved": int(route_metrics.get("shove_vias_saved", 0)),
            "t4f_split_evacuated_tracks": int(route_metrics.get("split_evacuated_tracks", 0)),
        }
        bus_stats = {
            "bus_groups_count": int(route_metrics.get("bus_groups_count", 0)),
            "bus_parallel_ratio": float(route_metrics.get("bus_parallel_ratio", 0.0)),
        }

        result.update({
            "stripped_items": removed,
            "mask_box_mm": list(mask_box) if mask_box else None,
            "inferred_net_widths": net_width_overrides,
            "task_count": len(ir_dict.get("tasks", [])),
            "stage_audits": stage_audits,
            "stage_renders": stage_renders,
            "route_metrics": route_metrics,
            "referendum_stats": referendum_stats,
            "bus_stats": bus_stats,
            "apply_stats": apply_stats,
            "pour_closure_stats": pour_closure_stats,
            "gloss_stats": gloss_stats,
            "silkscreen_stats": silk_stats,
            "after_metrics": after_metrics,
            "after_drc": after_drc,
            "renders": after_renders,
            "gate_passed": gate_passed,
            "elapsed_s": round(time.perf_counter() - t0, 3),
        })
        if fab_profile == "jlc":
            result["after_jlc_dfm"] = check_jlc_dfm(final_board, fab_profiles, staged_pcb=staged)
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate OSS PCB Corpus Oracle/S1/S2 Scorecard")
    parser.add_argument("--manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--mode", choices=("oracle", "s1", "s2"), default="oracle")
    parser.add_argument("--board", default="all", help="Board ID or 'all'")
    parser.add_argument("--fab-profile", choices=("none", "jlc"), default="jlc")
    parser.add_argument("--render-dir", type=pathlib.Path, default=DEFAULT_RENDER_DIR)
    parser.add_argument("--output", type=pathlib.Path, default=THIS_DIR / "oracle_baseline.json")
    parser.add_argument(
        "--perturb-seed",
        type=int,
        default=None,
        help="Evaluation-only router perturbation seed for the main staged route (default: off)",
    )
    parser.add_argument("--queue", choices=("compact", "large", "all"), default="compact",
                        help="Board queue filter for --board all (ignored for an explicit --board)")
    parser.add_argument("--skip-pour-closure", action="store_true",
                        help="Skip Python close_pour_connectivity() post-processing (recommended for large boards)")
    args = parser.parse_args()

    manifest = yaml.safe_load(args.manifest.read_text(encoding="utf-8"))
    fab_profiles = manifest.get("fab_profiles", {})
    boards = manifest.get("boards", [])
    if args.board == "all" and args.queue != "all":
        boards = [b for b in boards if b.get("queue", "compact") == args.queue]
    if args.board != "all":
        boards = [b for b in boards if b["id"] == args.board]
        if not boards:
            print(f"Unknown board id: {args.board}", file=sys.stderr)
            return 2

    router_bin = find_router_bin()
    fab = None if args.fab_profile == "none" else args.fab_profile
    rows = [
        evaluate_board(
            b,
            args.mode,
            fab_profiles,
            fab,
            args.render_dir,
            router_bin,
            args.perturb_seed,
            skip_pour_closure=args.skip_pour_closure,
        )
        for b in boards
    ]
    report = {
        "mode": args.mode,
        "fab_profile": args.fab_profile,
        "board_count": len(rows),
        "boards": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for r in rows:
        if args.mode == "oracle":
            od = r["oracle_drc"]
            om = r["oracle_metrics"]
            print(
                f"[{r['id']}] L{r['lesson']} {om['layer_count']}L {om['footprint_count']}fps "
                f"| kicad_fatal={od['kicad_fatal_routing_drc']} unconn={od['kicad_unconnected']} "
                f"rust_viols={od['rust_verify_violations']} diff_fn={od['rust_diff_false_negative_count']} "
                f"| {r['elapsed_s']}s"
            )
        else:
            ad = r["after_drc"]
            am = r["after_metrics"]
            print(
                f"[{r['id']}] L{r['lesson']} {args.mode.upper()} gate={'PASS' if r['gate_passed'] else 'FAIL'} "
                f"| fatal={ad['kicad_fatal_routing_drc']} unconn={ad['kicad_unconnected']} "
                f"dang={ad.get('kicad_dangling_drc', 0)} silk={ad['kicad_silkscreen_drc']} "
                f"rust_viols={ad['rust_verify_violations']} rust_unconn={ad['rust_verify_unconnected']} "
                f"diff_fn={ad['rust_diff_false_negative_count']} "
                f"| len={am['total_track_length_mm']}mm vias={am['via_count']} detour={am['avg_detour_ratio']} "
                f"| {r['elapsed_s']}s"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

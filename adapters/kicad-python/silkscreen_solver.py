#!/usr/bin/env python3
"""In-memory 2D vectorized bounding-box silkscreen collision solver for KiCad `pcbnew` (M5)."""

from __future__ import annotations

import math
import pathlib
import time
from typing import Callable

import numpy as np
import pcbnew

from staged_board import save_filled_board

SILK_TYPES = {"silk_over_copper", "silk_overlap", "silk_edge_clearance", "text_height", "text_thickness"}


def _mm(v: float) -> int:
    return int(pcbnew.FromMM(v))


def _pt(x: float, y: float) -> pcbnew.VECTOR2I:
    return pcbnew.VECTOR2I(_mm(x), _mm(y))


def _board_bbox_mm(board: pcbnew.BOARD) -> tuple[float, float, float, float]:
    bb = board.GetBoardEdgesBoundingBox()
    return (
        pcbnew.ToMM(bb.GetX()),
        pcbnew.ToMM(bb.GetY()),
        pcbnew.ToMM(bb.GetRight()),
        pcbnew.ToMM(bb.GetBottom()),
    )


def _generate_candidate_offsets() -> list[tuple[float, float]]:
    """Deterministic distance-sorted offset search pattern starting at `(0, 0)`."""
    offsets: list[tuple[float, float]] = [(0.0, 0.0)]
    radii = (0.8, 1.15, 1.55, 2.0, 2.5, 3.1, 3.8, 4.6, 5.5, 6.5, 7.6, 8.8)
    for r in radii:
        n_ang = 12 if r <= 2.5 else 16
        for k in range(n_ang):
            ang = 2.0 * math.pi * k / n_ang
            offsets.append((round(r * math.cos(ang), 3), round(r * math.sin(ang), 3)))
    return offsets


def _find_non_overlapping_slot(
    anchor_x: float,
    anchor_y: float,
    center_dx: float,
    center_dy: float,
    hw: float,
    hh: float,
    obs_boxes: np.ndarray,
    placed_boxes: list[list[float]],
    board_bounds: tuple[float, float, float, float],
    candidates: list[tuple[float, float]],
    blocked_centers: list[tuple[float, float]] | None = None,
) -> tuple[float, float] | None:
    """Return first `(pos_x, pos_y)` whose bbox `[cx-hw, cy-hh, cx+hw, cy+hh]` avoids all boxes."""
    bx0, by0, bx1, by1 = board_bounds
    cand_arr = np.asarray(candidates, dtype=np.float64)
    pxs = anchor_x + cand_arr[:, 0]
    pys = anchor_y + cand_arr[:, 1]
    cxs = pxs + center_dx
    cys = pys + center_dy

    xmin = cxs - hw
    ymin = cys - hh
    xmax = cxs + hw
    ymax = cys + hh

    valid = (xmin >= bx0) & (ymin >= by0) & (xmax <= bx1) & (ymax <= by1)
    if blocked_centers:
        for bx, by in blocked_centers:
            valid &= ((cxs - bx) ** 2 + (cys - by) ** 2) > (0.35 ** 2)
    if not valid.any():
        return None

    # Filter candidate indices that fit inside board outline first.
    v_idxs = np.where(valid)[0]
    all_obs = obs_boxes
    if placed_boxes:
        pb = np.asarray(placed_boxes, dtype=np.float64)
        all_obs = pb if len(obs_boxes) == 0 else np.vstack([obs_boxes, pb])

    if len(all_obs) == 0:
        best = int(v_idxs[0])
        return float(pxs[best]), float(pys[best])

    ox0 = all_obs[:, 0][None, :]
    oy0 = all_obs[:, 1][None, :]
    ox1 = all_obs[:, 2][None, :]
    oy1 = all_obs[:, 3][None, :]

    # Vectorized AABB overlap check across all surviving candidates vs all obstacle boxes.
    cx0 = xmin[v_idxs][:, None]
    cy0 = ymin[v_idxs][:, None]
    cx1 = xmax[v_idxs][:, None]
    cy1 = ymax[v_idxs][:, None]
    overlaps = (cx0 < ox1) & (cx1 > ox0) & (cy0 < oy1) & (cy1 > oy0)
    free_mask = ~np.any(overlaps, axis=1)
    if not free_mask.any():
        return None
    best = int(v_idxs[int(np.where(free_mask)[0][0])])
    return float(pxs[best]), float(pys[best])


def _collect_fsilks_obstacles(
    board: pcbnew.BOARD,
    movable_uids: set[str],
    pad_margin_mm: float,
    via_margin_mm: float,
    silk_margin_mm: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Collect `(primary_obs_boxes, mask_silk_only_obs_boxes)` in mm on `F.SilkS` / `F.Mask`."""
    fsilks = board.GetLayerID("F.SilkS")
    fmask = board.GetLayerID("F.Mask")
    fcu = board.GetLayerID("F.Cu")

    mask_silk_obs: list[list[float]] = []
    via_obs: list[list[float]] = []

    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.IsOnLayer(fmask) or pad.IsOnLayer(fcu):
                bb = pad.GetBoundingBox()
                mask_silk_obs.append([
                    pcbnew.ToMM(bb.GetX()) - pad_margin_mm,
                    pcbnew.ToMM(bb.GetY()) - pad_margin_mm,
                    pcbnew.ToMM(bb.GetRight()) + pad_margin_mm,
                    pcbnew.ToMM(bb.GetBottom()) + pad_margin_mm,
                ])
        for gi in fp.GraphicalItems():
            uid = gi.m_Uuid.AsString()
            if uid in movable_uids or not gi.IsOnLayer(fsilks):
                continue
            bb = gi.GetBoundingBox()
            mask_silk_obs.append([
                pcbnew.ToMM(bb.GetX()) - silk_margin_mm,
                pcbnew.ToMM(bb.GetY()) - silk_margin_mm,
                pcbnew.ToMM(bb.GetRight()) + silk_margin_mm,
                pcbnew.ToMM(bb.GetBottom()) + silk_margin_mm,
            ])

    for dw in board.GetDrawings():
        uid = dw.m_Uuid.AsString()
        if uid in movable_uids or not dw.IsOnLayer(fsilks):
            continue
        bb = dw.GetBoundingBox()
        mask_silk_obs.append([
            pcbnew.ToMM(bb.GetX()) - silk_margin_mm,
            pcbnew.ToMM(bb.GetY()) - silk_margin_mm,
            pcbnew.ToMM(bb.GetRight()) + silk_margin_mm,
            pcbnew.ToMM(bb.GetBottom()) + silk_margin_mm,
        ])

    for tr in board.GetTracks():
        if tr.Type() == pcbnew.PCB_VIA_T:
            vp = tr.GetPosition()
            vx, vy = pcbnew.ToMM(vp.x), pcbnew.ToMM(vp.y)
            r = 0.5 * pcbnew.ToMM(tr.GetWidth(fcu)) + via_margin_mm
            via_obs.append([vx - r, vy - r, vx + r, vy + r])

    m_arr = np.asarray(mask_silk_obs, dtype=np.float64) if mask_silk_obs else np.zeros((0, 4), dtype=np.float64)
    v_arr = np.asarray(via_obs, dtype=np.float64) if via_obs else np.zeros((0, 4), dtype=np.float64)
    full_arr = m_arr if len(v_arr) == 0 else (v_arr if len(m_arr) == 0 else np.vstack([m_arr, v_arr]))
    return full_arr, m_arr


def solve_silkscreen_in_memory(
    work_pcb: pathlib.Path,
    tmp_dir: pathlib.Path,
    visible_refs: set[str],
    custom_text_uids: set[str] | None = None,
    run_drc_fn: Callable[[pathlib.Path, pathlib.Path, bool], dict] | None = None,
    text_size_mm: float = 0.80,
    text_thickness_mm: float = 0.12,
    edge_margin_mm: float = 0.45,
    pad_margin_mm: float = 0.20,
    via_margin_mm: float = 0.10,
    silk_margin_mm: float = 0.14,
    max_drc_fallback_rounds: int = 4,
) -> dict:
    """Solve `F.SilkS` collisions in-memory using vectorized 2D AABBs with <=2-call DRC check."""
    t0 = time.perf_counter()
    custom_text_uids = set(custom_text_uids or ())
    board = pcbnew.LoadBoard(str(work_pcb))
    x0, y0, x1, y1 = _board_bbox_mm(board)
    board_bounds = (x0 + edge_margin_mm, y0 + edge_margin_mm, x1 - edge_margin_mm, y1 - edge_margin_mm)

    # 1) Normalize visibility & stroke dimensions once (zero FP_SHAPE edits).
    movable_specs: list[dict] = []
    movable_uids: set[str] = set(custom_text_uids)

    for dw in board.GetDrawings():
        uid = dw.m_Uuid.AsString()
        if isinstance(dw, pcbnew.PCB_TEXT) and uid in custom_text_uids:
            dw.SetTextSize(pcbnew.VECTOR2I(_mm(text_size_mm), _mm(text_size_mm)))
            dw.SetTextThickness(_mm(text_thickness_mm))
            dw.SetVisible(True)
            p = dw.GetPosition()
            bb = dw.GetBoundingBox()
            px, py = pcbnew.ToMM(p.x), pcbnew.ToMM(p.y)
            bw = max(text_size_mm * 0.7, pcbnew.ToMM(bb.GetWidth()))
            bh = max(text_size_mm, pcbnew.ToMM(bb.GetHeight()))
            movable_specs.append({
                "kind": "custom",
                "uid": uid,
                "label": dw.GetText(),
                "area": -1.0,
                "ax": px,
                "ay": py,
                "cdx": pcbnew.ToMM(bb.GetCenter().x) - px,
                "cdy": pcbnew.ToMM(bb.GetCenter().y) - py,
                "hw": 0.5 * bw + 0.08,
                "hh": 0.5 * bh + 0.08,
            })

    for fp in board.GetFootprints():
        fp.Value().SetVisible(False)
        ref = fp.GetReference()
        rfield = fp.Reference()
        if fp.IsFlipped() or ref not in visible_refs:
            rfield.SetVisible(False)
            continue
        rfield.SetVisible(True)
        rfield.SetTextSize(pcbnew.VECTOR2I(_mm(text_size_mm), _mm(text_size_mm)))
        rfield.SetTextThickness(_mm(text_thickness_mm))
        uid = rfield.m_Uuid.AsString()
        movable_uids.add(uid)
        fpos = fp.GetPosition()
        tpos = rfield.GetPosition()
        bb = rfield.GetBoundingBox()
        fp_bb = fp.GetBoundingBox(False, False)
        area = pcbnew.ToMM(fp_bb.GetWidth()) * pcbnew.ToMM(fp_bb.GetHeight())
        tx, ty = pcbnew.ToMM(tpos.x), pcbnew.ToMM(tpos.y)
        bw = max(len(ref) * text_size_mm * 0.65, pcbnew.ToMM(bb.GetWidth()))
        bh = max(text_size_mm, pcbnew.ToMM(bb.GetHeight()))
        movable_specs.append({
            "kind": "ref",
            "uid": uid,
            "ref": ref,
            "label": ref,
            "area": area,
            "ax": pcbnew.ToMM(fpos.x),
            "ay": pcbnew.ToMM(fpos.y),
            "cdx": pcbnew.ToMM(bb.GetCenter().x) - tx,
            "cdy": pcbnew.ToMM(bb.GetCenter().y) - ty,
            "hw": 0.5 * bw + 0.08,
            "hh": 0.5 * bh + 0.08,
        })

    # Custom labels first, then footprints sorted from smallest area (tightest) outward.
    movable_specs.sort(key=lambda d: (0 if d["kind"] == "custom" else 1, d["area"], d["label"]))
    full_obs, mask_silk_obs = _collect_fsilks_obstacles(
        board, movable_uids, pad_margin_mm, via_margin_mm, silk_margin_mm
    )

    candidates = _generate_candidate_offsets()
    placed_boxes: list[list[float]] = []
    placed_by_uid: dict[str, list[float]] = {}
    hidden_fallback: list[str] = []

    custom_by_uid = {
        dw.m_Uuid.AsString(): dw
        for dw in board.GetDrawings()
        if isinstance(dw, pcbnew.PCB_TEXT) and dw.m_Uuid.AsString() in custom_text_uids
    }
    fp_by_ref_uid = {fp.Reference().m_Uuid.AsString(): fp for fp in board.GetFootprints()}

    for sp in movable_specs:
        slot = _find_non_overlapping_slot(
            sp["ax"], sp["ay"], sp["cdx"], sp["cdy"], sp["hw"], sp["hh"],
            full_obs, placed_boxes, board_bounds, candidates,
        )
        if slot is None:
            slot = _find_non_overlapping_slot(
                sp["ax"], sp["ay"], sp["cdx"], sp["cdy"], sp["hw"], sp["hh"],
                mask_silk_obs, placed_boxes, board_bounds, candidates,
            )
        if slot is None:
            if sp["kind"] == "ref":
                fp_by_ref_uid[sp["uid"]].Reference().SetVisible(False)
                hidden_fallback.append(sp["ref"])
            continue

        px, py = slot
        cx, cy = px + sp["cdx"], py + sp["cdy"]
        box = [cx - sp["hw"], cy - sp["hh"], cx + sp["hw"], cy + sp["hh"]]
        placed_boxes.append(box)
        placed_by_uid[sp["uid"]] = box
        if sp["kind"] == "custom":
            custom_by_uid[sp["uid"]].SetPosition(_pt(px, py))
        else:
            fp_by_ref_uid[sp["uid"]].Reference().SetPosition(_pt(px, py))

    save_filled_board(board, work_pcb)

    if run_drc_fn is None:
        return {
            "rem_silk": 0,
            "fp_shape_only_silk": 0,
            "drc_calls": 0,
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "placed_count": len(placed_by_uid),
            "hidden_fallback": hidden_fallback,
        }

    # 2) Verification + targeted local fallback only for any residual DRC silk item.
    drc_json = tmp_dir / "l4_silk_drc.json"
    drc_calls = 0
    rem_silk = 0
    fp_shape_only_silk = 0
    blocked_centers: dict[str, list[tuple[float, float]]] = {}
    spec_by_uid = {sp["uid"]: sp for sp in movable_specs}

    for rnd in range(max_drc_fallback_rounds + 1):
        drc = run_drc_fn(work_pcb, drc_json, rnd == 0)
        drc_calls += 1
        silk_vs = [v for v in drc.get("violations", []) if v.get("type") in SILK_TYPES]
        rem_silk = len(silk_vs)
        if rem_silk == 0 or rnd == max_drc_fallback_rounds:
            fp_shape_only_silk = sum(
                1
                for v in silk_vs
                if not any(it.get("uuid") in spec_by_uid for it in v.get("items", []))
            )
            break

        board = pcbnew.LoadBoard(str(work_pcb))
        custom_by_uid = {
            dw.m_Uuid.AsString(): dw
            for dw in board.GetDrawings()
            if isinstance(dw, pcbnew.PCB_TEXT) and dw.m_Uuid.AsString() in custom_text_uids
        }
        fp_by_ref_uid = {fp.Reference().m_Uuid.AsString(): fp for fp in board.GetFootprints()}
        val_uid_to_fp = {fp.Value().m_Uuid.AsString(): fp for fp in board.GetFootprints()}

        bad_uids: set[str] = set()
        for v in silk_vs:
            for it in v.get("items", []):
                uid = it.get("uuid")
                if uid and uid in spec_by_uid:
                    bad_uids.add(uid)
                elif uid and uid in val_uid_to_fp:
                    val_uid_to_fp[uid].Value().SetVisible(False)
        if not bad_uids:
            fp_shape_only_silk = rem_silk
            break

        for uid in sorted(bad_uids):
            sp = spec_by_uid[uid]
            old_box = placed_by_uid.get(uid)
            if old_box is not None:
                old_cx = 0.5 * (old_box[0] + old_box[2])
                old_cy = 0.5 * (old_box[1] + old_box[3])
                blocked_centers.setdefault(uid, []).append((old_cx, old_cy))
            other_placed = [b for u, b in placed_by_uid.items() if u != uid]
            # Bump bbox padding slightly per DRC fallback round.
            bump = 0.16 * (rnd + 1)
            slot = _find_non_overlapping_slot(
                sp["ax"], sp["ay"], sp["cdx"], sp["cdy"], sp["hw"] + bump, sp["hh"] + bump,
                full_obs, other_placed, board_bounds, candidates,
                blocked_centers=blocked_centers.get(uid),
            )
            if slot is None:
                slot = _find_non_overlapping_slot(
                    sp["ax"], sp["ay"], sp["cdx"], sp["cdy"], sp["hw"] + bump, sp["hh"] + bump,
                    mask_silk_obs, other_placed, board_bounds, candidates,
                    blocked_centers=blocked_centers.get(uid),
                )
            if slot is None:
                if sp["kind"] == "ref":
                    fp_by_ref_uid[uid].Reference().SetVisible(False)
                    placed_by_uid.pop(uid, None)
                    hidden_fallback.append(sp["ref"])
                continue
            px, py = slot
            cx, cy = px + sp["cdx"], py + sp["cdy"]
            placed_by_uid[uid] = [cx - sp["hw"], cy - sp["hh"], cx + sp["hw"], cy + sp["hh"]]
            if sp["kind"] == "custom":
                custom_by_uid[uid].SetPosition(_pt(px, py))
            else:
                fp_by_ref_uid[uid].Reference().SetPosition(_pt(px, py))

        board.Save(str(work_pcb))

    return {
        "rem_silk": rem_silk,
        "fp_shape_only_silk": fp_shape_only_silk,
        "drc_calls": drc_calls,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "placed_count": len(placed_by_uid),
        "hidden_fallback": hidden_fallback,
    }

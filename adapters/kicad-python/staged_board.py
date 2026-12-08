#!/usr/bin/env python3
"""Safe staged KiCad board sandbox & SWIG-isolation helpers (M5 framework)."""

from __future__ import annotations

import math
import pathlib
import shutil
import tempfile
from typing import Any, Callable, Sequence

import pcbnew


def discretize_arc_to_segments(
    arc: Any,
    max_chord_err_mm: float = 0.005,
    max_step_deg: float = 15.0,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Discretize a KiCad `PCB_ARC` into connected `(start_mm, end_mm)` segments.

    Determines sweep direction purely from `(start, mid, end)` around `center` rather than
    relying on `GetAngle()` sign, and forces exact start/end endpoints so adjacent tracks
    preserve bit-identical connectivity.
    """
    s_iu, m_iu, e_iu = arc.GetStart(), arc.GetMid(), arc.GetEnd()
    s = (pcbnew.ToMM(s_iu.x), pcbnew.ToMM(s_iu.y))
    m = (pcbnew.ToMM(m_iu.x), pcbnew.ToMM(m_iu.y))
    e = (pcbnew.ToMM(e_iu.x), pcbnew.ToMM(e_iu.y))

    c_iu = arc.GetCenter()
    cx, cy = pcbnew.ToMM(c_iu.x), pcbnew.ToMM(c_iu.y)
    r = pcbnew.ToMM(arc.GetRadius())

    sa = math.atan2(s[1] - cy, s[0] - cx)
    ma = math.atan2(m[1] - cy, m[0] - cx)
    ea = math.atan2(e[1] - cy, e[0] - cx)
    two_pi = 2.0 * math.pi
    d_mid_ccw = (ma - sa) % two_pi
    d_end_ccw = (ea - sa) % two_pi
    if d_end_ccw <= 1e-9 and math.hypot(e[0] - s[0], e[1] - s[1]) <= 1e-6:
        # Full or degenerate circle: check mid angle directly
        sweep = two_pi if d_mid_ccw >= 0.0 else -two_pi
    elif d_mid_ccw <= d_end_ccw + 1e-9:
        sweep = d_end_ccw
    else:
        sweep = -(two_pi - d_end_ccw)

    if r < 1e-4 or abs(sweep) < 1e-6:
        out: list[tuple[tuple[float, float], tuple[float, float]]] = []
        if math.hypot(m[0] - s[0], m[1] - s[1]) > 1e-6:
            out.append((s, m))
        if math.hypot(e[0] - m[0], e[1] - m[1]) > 1e-6:
            out.append((m, e))
        if not out and math.hypot(e[0] - s[0], e[1] - s[1]) > 1e-6:
            out.append((s, e))
        return out

    step_rad = math.radians(max_step_deg)
    if r > max_chord_err_mm:
        cos_arg = max(-1.0, min(1.0, 1.0 - max_chord_err_mm / r))
        dtheta_err = 2.0 * math.acos(cos_arg)
        if dtheta_err > 1e-6:
            step_rad = min(step_rad, dtheta_err)
    n = max(2, min(32, int(math.ceil(abs(sweep) / step_rad))))

    pts: list[tuple[float, float]] = [s]
    for idx in range(1, n):
        ang = sa + sweep * (idx / n)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append(e)

    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for i in range(len(pts) - 1):
        p0, p1 = pts[i], pts[i + 1]
        if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-7:
            segs.append((p0, p1))
    return segs


def stage_board_triplet(
    src_pcb: pathlib.Path,
    dst_dir: pathlib.Path,
    new_name: str | None = None,
    fallback_dirs: Sequence[pathlib.Path] = (),
) -> pathlib.Path:
    """Copy `.kicad_pcb` along with matching `.kicad_pro` and `.kicad_dru` into `dst_dir`.

    Prevents KiCad ZONE_FILLER / DRC from silently falling back to wide default clearances
    when a standalone `.kicad_pcb` is staged in `/tmp`.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    target_name = new_name or src_pcb.name
    dst_pcb = dst_dir / target_name
    if src_pcb.resolve() != dst_pcb.resolve():
        shutil.copy2(src_pcb, dst_pcb)

    src_stem = src_pcb.stem
    dst_stem = dst_pcb.stem
    search_dirs = [src_pcb.parent, *[pathlib.Path(d) for d in fallback_dirs]]
    for ext in (".kicad_pro", ".kicad_dru"):
        chosen: pathlib.Path | None = None
        for d in search_dirs:
            cand = d / f"{src_stem}{ext}"
            if cand.exists():
                chosen = cand
                break
            any_ext = sorted(d.glob(f"*{ext}"))
            if any_ext:
                chosen = any_ext[0]
                break
        if chosen is not None:
            dst_comp = dst_dir / f"{dst_stem}{ext}"
            if chosen.resolve() != dst_comp.resolve():
                shutil.copy2(chosen, dst_comp)
    return dst_pcb


def save_filled_board(board: pcbnew.BOARD, out_path: pathlib.Path) -> None:
    """Refill all copper zones, rebuild connectivity, and save `.kicad_pcb`."""
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.BuildConnectivity()
    board.Save(str(out_path))


def assert_non_gnd_vias_attached(board: pcbnew.BOARD, tol_mm: float = 0.05) -> list[dict]:
    """Verify every non-GND via touches at least one same-net track or pad on a spanned layer."""
    by_net_tracks: dict[str, list[tuple[int, float, float, float, float, float]]] = {}
    vias: list = []
    for tr in board.GetTracks():
        t = tr.Type()
        if t == pcbnew.PCB_VIA_T:
            vias.append(tr)
        elif t == pcbnew.PCB_TRACE_T:
            nn = tr.GetNetname()
            if nn and nn != "GND":
                s, e = tr.GetStart(), tr.GetEnd()
                by_net_tracks.setdefault(nn, []).append((
                    tr.GetLayer(),
                    pcbnew.ToMM(s.x),
                    pcbnew.ToMM(s.y),
                    pcbnew.ToMM(e.x),
                    pcbnew.ToMM(e.y),
                    0.5 * pcbnew.ToMM(tr.GetWidth()),
                ))
        elif t == pcbnew.PCB_ARC_T:
            nn = tr.GetNetname()
            if nn and nn != "GND":
                hw = 0.5 * pcbnew.ToMM(tr.GetWidth())
                lid = tr.GetLayer()
                for (ax, ay), (bx, by) in discretize_arc_to_segments(tr):
                    by_net_tracks.setdefault(nn, []).append((lid, ax, ay, bx, by, hw))

    by_net_pads: dict[str, list[tuple[float, float, float, float, object]]] = {}
    for fp in board.GetFootprints():
        for p in fp.Pads():
            nn = p.GetNetname()
            if nn and nn != "GND":
                pos = p.GetPosition()
                sz = p.GetSize()
                by_net_pads.setdefault(nn, []).append((
                    pcbnew.ToMM(pos.x),
                    pcbnew.ToMM(pos.y),
                    0.5 * pcbnew.ToMM(sz.x),
                    0.5 * pcbnew.ToMM(sz.y),
                    p.GetLayerSet(),
                ))

    def _pt_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
        vx, vy = bx - ax, by - ay
        l2 = vx * vx + vy * vy
        if l2 <= 1e-12:
            return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
        t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / l2))
        qx, qy = ax + t * vx, ay + t * vy
        return ((px - qx) ** 2 + (py - qy) ** 2) ** 0.5

    fcu = board.GetLayerID("F.Cu")
    orphans: list[dict] = []
    for v in vias:
        nn = v.GetNetname()
        if not nn or nn == "GND":
            continue
        vp = v.GetPosition()
        vx, vy = pcbnew.ToMM(vp.x), pcbnew.ToMM(vp.y)
        vr = 0.5 * pcbnew.ToMM(v.GetWidth(fcu))
        vset = v.GetLayerSet()

        hit = False
        for lid, ax, ay, bx, by, hw in by_net_tracks.get(nn, ()):
            if vset.Contains(lid) and _pt_seg(vx, vy, ax, ay, bx, by) <= vr + hw + tol_mm:
                hit = True
                break
        if not hit:
            for px, py, hw, hh, pset in by_net_pads.get(nn, ()):
                if vset.Overlaps(pset):
                    dx = max(0.0, abs(vx - px) - hw)
                    dy = max(0.0, abs(vy - py) - hh)
                    if (dx * dx + dy * dy) ** 0.5 <= vr + tol_mm:
                        hit = True
                        break
        if not hit:
            orphans.append({"net": nn, "x_mm": round(vx, 4), "y_mm": round(vy, 4), "uuid": v.m_Uuid.AsString()})
    return orphans


class StagedBoard:
    """Context manager staging `.kicad_{pcb,pro,dru}` in an isolated temp directory."""

    def __init__(
        self,
        src_pcb: pathlib.Path,
        prefix: str = "staged_pcb_",
        work_name: str | None = None,
        fallback_dirs: Sequence[pathlib.Path] = (),
    ) -> None:
        self.src_pcb = pathlib.Path(src_pcb)
        self.prefix = prefix
        self.work_name = work_name or self.src_pcb.name
        self.fallback_dirs = tuple(pathlib.Path(d) for d in fallback_dirs)
        self._td: tempfile.TemporaryDirectory | None = None
        self.tmp_dir: pathlib.Path | None = None
        self.work_pcb: pathlib.Path | None = None

    def __enter__(self) -> "StagedBoard":
        self._td = tempfile.TemporaryDirectory(prefix=self.prefix)
        self.tmp_dir = pathlib.Path(self._td.name)
        self.work_pcb = stage_board_triplet(
            self.src_pcb,
            self.tmp_dir,
            new_name=self.work_name,
            fallback_dirs=self.fallback_dirs,
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if self._td is not None:
            self._td.cleanup()
        return False

    def load(self) -> pcbnew.BOARD:
        assert self.work_pcb is not None
        return pcbnew.LoadBoard(str(self.work_pcb))

    def save_filled(self, board: pcbnew.BOARD, out_path: pathlib.Path | None = None) -> None:
        assert self.work_pcb is not None
        save_filled_board(board, out_path or self.work_pcb)

    def safe_delete_unlocked_tracks(self, predicate: Callable[[pcbnew.PCB_TRACK], bool]) -> int:
        """Delete matching unlocked tracks (`PCB_TRACE_T` / `PCB_ARC_T` only, never vias) and save-reload safely."""
        board = self.load()
        deleted = 0
        for tr in list(board.GetTracks()):
            if tr.Type() not in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T) or tr.IsLocked():
                continue
            if predicate(tr):
                board.Delete(tr)
                deleted += 1
        if deleted > 0:
            self.save_filled(board)
        return deleted

    def commit_to(self, dst_pcb: pathlib.Path, sync_companions: bool = False) -> pathlib.Path:
        assert self.work_pcb is not None
        dst_pcb = pathlib.Path(dst_pcb)
        dst_pcb.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.work_pcb, dst_pcb)
        if sync_companions:
            for ext in (".kicad_pro", ".kicad_dru"):
                comp = self.work_pcb.with_suffix(ext)
                if comp.exists():
                    shutil.copy2(comp, dst_pcb.with_suffix(ext))
        return dst_pcb

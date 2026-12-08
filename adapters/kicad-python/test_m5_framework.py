#!/usr/bin/env python3
"""Unit tests for M5 KiCad adapter modules (`staged_board.py` and `silkscreen_solver.py`)."""

from __future__ import annotations

import collections
import contextlib
import json
import math
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import pcbnew

THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import router_paths  # noqa: E402

if str(router_paths.BENCHMARKS_DIR) not in sys.path:
    sys.path.insert(0, str(router_paths.BENCHMARKS_DIR))

import router_bridge  # noqa: E402
import silkscreen_solver as ss  # noqa: E402
from staged_board import StagedBoard, stage_board_triplet  # noqa: E402


def _build_synthetic_sample_triplet(dst_dir: pathlib.Path, stem: str = "synth_m5_sample") -> pathlib.Path:
    """Create a self-contained KiCad triplet (`.kicad_pcb`, `.kicad_pro`, `.kicad_dru`)
    exercising triplet staging, via/locked-track preservation, footprint pose write-back,
    signal-layer filled pours, and 0-pad duplicate-ref courtyard protection.
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    pcb_path = dst_dir / f"{stem}.kicad_pcb"
    pro_path = dst_dir / f"{stem}.kicad_pro"
    dru_path = dst_dir / f"{stem}.kicad_dru"

    pro_path.write_text(json.dumps({
        "board": {
            "design_settings": {
                "rules": {
                    "min_clearance": 0.15,
                    "min_track_width": 0.15,
                    "min_copper_edge_clearance": 0.30,
                    "min_hole_clearance": 0.20,
                    "min_hole_to_hole": 0.25,
                }
            }
        },
        "net_settings": {
            "classes": [{
                "name": "Default",
                "priority": 2147483647,
                "track_width": 0.2,
                "clearance": 0.15,
                "via_diameter": 0.5,
                "via_drill": 0.3,
            }],
            "netclass_patterns": [],
        },
    }, indent=2) + "\n", encoding="utf-8")
    dru_path.write_text(
        '(version 1)\n(rule "SYNTH_MIN_CLR"\n  (constraint clearance (min 0.15mm))\n)\n',
        encoding="utf-8",
    )

    b = pcbnew.BOARD()
    fcu = b.GetLayerID("F.Cu")
    bcu = b.GetLayerID("B.Cu")
    for x0, y0, x1, y1 in ((0, 0, 30, 0), (30, 0, 30, 30), (30, 30, 0, 30), (0, 30, 0, 0)):
        seg = pcbnew.PCB_SHAPE(b)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
        seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
        b.Add(seg)

    nets = {}
    for ncode, name in enumerate(("GND", "+3V3", "SIG_1"), start=1):
        b.Add(pcbnew.NETINFO_ITEM(b, name, ncode))
        nets[name] = b.FindNet(name)

    def _add_rect_courtyard(fp: pcbnew.FOOTPRINT, x0: float, y0: float, x1: float, y1: float) -> None:
        rect = pcbnew.PCB_SHAPE(fp)
        rect.SetShape(pcbnew.SHAPE_T_RECT)
        rect.SetLayer(pcbnew.F_CrtYd)
        rect.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
        rect.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
        fp.Add(rect)

    # 2-pad SMD resistor R1 with courtyard (used by pose write-back & IR export tests)
    fp_r1 = pcbnew.FOOTPRINT(b)
    fp_r1.SetReference("R1")
    fp_r1.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(10.0), pcbnew.FromMM(10.0)))
    for idx, (dx, net_n) in enumerate(((-0.8, "+3V3"), (0.8, "SIG_1")), start=1):
        pad = pcbnew.PAD(fp_r1)
        pad.SetNumber(str(idx))
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetShape(pcbnew.PAD_SHAPE_ROUNDRECT)
        pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.6), pcbnew.FromMM(0.8)))
        pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(10.0 + dx), pcbnew.FromMM(10.0)))
        lset = pcbnew.LSET()
        lset.AddLayer(fcu)
        pad.SetLayerSet(lset)
        pad.SetNet(nets[net_n])
        fp_r1.Add(pad)
    _add_rect_courtyard(fp_r1, 8.6, 9.2, 11.4, 10.8)
    b.Add(fp_r1)

    # Real 2-pad U1 with courtyard + duplicate 0-pad graphic footprint with same ref U1
    fp_u1 = pcbnew.FOOTPRINT(b)
    fp_u1.SetReference("U1")
    fp_u1.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20.0), pcbnew.FromMM(10.0)))
    for idx, (dx, net_n) in enumerate(((-1.0, "SIG_1"), (1.0, "GND")), start=1):
        pad = pcbnew.PAD(fp_u1)
        pad.SetNumber(str(idx))
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetShape(pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.6), pcbnew.FromMM(0.8)))
        pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20.0 + dx), pcbnew.FromMM(10.0)))
        lset = pcbnew.LSET()
        lset.AddLayer(fcu)
        pad.SetLayerSet(lset)
        pad.SetNet(nets[net_n])
        fp_u1.Add(pad)
    _add_rect_courtyard(fp_u1, 18.4, 9.0, 21.6, 11.0)
    b.Add(fp_u1)

    fp_u1_gfx = pcbnew.FOOTPRINT(b)
    fp_u1_gfx.SetReference("U1")
    fp_u1_gfx.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20.0), pcbnew.FromMM(10.0)))
    b.Add(fp_u1_gfx)

    def _add_track(net_n: str, layer_id: int, x1: float, y1: float, x2: float, y2: float, w: float, locked: bool = False) -> None:
        tr = pcbnew.PCB_TRACK(b)
        tr.SetLayer(layer_id)
        b.Add(tr)
        tr.SetNetCode(nets[net_n].GetNetCode())
        tr.SetWidth(pcbnew.FromMM(w))
        tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
        tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x2), pcbnew.FromMM(y2)))
        tr.SetLocked(locked)

    def _add_via(net_n: str, x: float, y: float, dia: float = 0.5, drill: float = 0.3) -> None:
        v = pcbnew.PCB_VIA(b)
        v.SetLayerPair(fcu, bcu)
        b.Add(v)
        v.SetNetCode(nets[net_n].GetNetCode())
        v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
        v.SetWidth(fcu, pcbnew.FromMM(dia))
        v.SetDrill(pcbnew.FromMM(drill))

    # Unlocked +3V3 tracks on F.Cu (deleted by safe_delete_unlocked_tracks), plus locked track & vias (preserved)
    _add_track("+3V3", fcu, 9.2, 10.0, 9.2, 16.0, 0.25, locked=False)
    _add_track("+3V3", fcu, 9.2, 16.0, 14.0, 16.0, 0.25, locked=False)
    _add_track("+3V3", fcu, 14.0, 16.0, 14.0, 20.0, 0.25, locked=True)
    _add_track("SIG_1", fcu, 10.8, 10.0, 19.0, 10.0, 0.20, locked=False)
    _add_via("+3V3", 14.0, 16.0)
    _add_via("GND", 21.0, 14.0)

    # Filled copper zone on signal layer F.Cu
    z = pcbnew.ZONE(b)
    z.SetNet(nets["GND"])
    z.SetLayer(fcu)
    ol = z.Outline()
    ol.NewOutline()
    for x, y in ((2, 2), (28, 2), (28, 28), (2, 28)):
        ol.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    b.Add(z)

    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    b.BuildConnectivity()
    b.Save(str(pcb_path))
    return pcb_path


@contextlib.contextmanager
def _sample_pcb_context():
    """Synthesize a self-contained board triplet for adapter tests."""
    with tempfile.TemporaryDirectory(prefix="m5_synth_sample_") as td:
        yield _build_synthetic_sample_triplet(pathlib.Path(td))


class TestM5Framework(unittest.TestCase):
    def _assert_stage_triplet_and_safe_delete(self, sample_pcb: pathlib.Path) -> None:
        self.assertTrue(sample_pcb.exists(), f"Missing sample PCB: {sample_pcb}")
        with StagedBoard(sample_pcb, prefix="m5_ut_") as sb:
            assert sb.work_pcb is not None
            self.assertTrue(sb.work_pcb.with_suffix(".kicad_pro").exists())
            self.assertTrue(sb.work_pcb.with_suffix(".kicad_dru").exists())

            b0 = sb.load()
            vias_before = sum(1 for t in b0.GetTracks() if t.Type() == pcbnew.PCB_VIA_T)
            locked_before = sum(1 for t in b0.GetTracks() if t.IsLocked())
            self.assertGreater(vias_before, 0)
            self.assertGreater(locked_before, 0)
            # Delete unlocked tracks on F.Cu only on one net; MUST preserve all vias & locked tracks.
            deleted = sb.safe_delete_unlocked_tracks(lambda tr: tr.GetNetname() == "+3V3" and tr.GetLayer() == b0.GetLayerID("F.Cu"))
            self.assertGreater(deleted, 0)

            b1 = sb.load()
            vias_after = sum(1 for t in b1.GetTracks() if t.Type() == pcbnew.PCB_VIA_T)
            locked_after = sum(1 for t in b1.GetTracks() if t.IsLocked())
            self.assertEqual(vias_before, vias_after)
            self.assertEqual(locked_before, locked_after)

        # Test explicit stage_board_triplet fallback_dirs when staging bare .kicad_pcb copy
        with tempfile.TemporaryDirectory(prefix="m5_fb_") as td:
            td_p = pathlib.Path(td)
            bare = td_p / "bare" / sample_pcb.name
            bare.parent.mkdir(parents=True, exist_ok=True)
            bare.write_bytes(sample_pcb.read_bytes())
            staged = stage_board_triplet(bare, td_p / "out", fallback_dirs=[sample_pcb.parent])
            self.assertTrue(staged.with_suffix(".kicad_pro").exists())
            self.assertTrue(staged.with_suffix(".kicad_dru").exists())

    def _assert_apply_route_result_moves_footprint(self, sample_pcb: pathlib.Path) -> None:
        self.assertTrue(sample_pcb.exists(), f"Missing sample PCB: {sample_pcb}")
        with StagedBoard(sample_pcb, prefix="m5_pose_") as sb:
            assert sb.work_pcb is not None
            b0 = sb.load()
            target_fp = next(
                fp for fp in b0.GetFootprints()
                if len(list(fp.Pads())) == 2 and fp.GetReference().startswith(("R", "C"))
            )
            ref = target_fp.GetReference()
            ox = pcbnew.ToMM(target_fp.GetPosition().x)
            oy = pcbnew.ToMM(target_fp.GetPosition().y)
            orot = float(target_fp.GetOrientationDegrees())
            nx, ny, nrot = round(ox + 0.50, 4), round(oy - 0.25, 4), (orot + 90.0) % 360.0

            res_path = sb.work_pcb.parent / "route_result.json"
            res_path.write_text(json.dumps({
                "schema_version": "1.0",
                "committed_tracks": [],
                "committed_vias": [],
                "ripped_track_uuids": [],
                "ripped_via_uuids": [],
                "moved_footprints": [{
                    "ref": ref,
                    "pos": {"x": nx, "y": ny},
                    "rotation_deg": nrot,
                    "layer_id": 0,
                    "flip": False,
                }],
                "metrics": {},
                "diagnostics": {},
            }), encoding="utf-8")

            stats = router_bridge.apply_route_result(sb.work_pcb, res_path)
            self.assertEqual(stats["moved_footprints"], 1)

            b1 = sb.load()
            moved = b1.FindFootprintByReference(ref)
            self.assertIsNotNone(moved)
            self.assertAlmostEqual(pcbnew.ToMM(moved.GetPosition().x), nx, places=2)
            self.assertAlmostEqual(pcbnew.ToMM(moved.GetPosition().y), ny, places=2)
            got_rot = float(moved.GetOrientationDegrees()) % 360.0
            diff_rot = min(abs(got_rot - nrot), 360.0 - abs(got_rot - nrot))
            self.assertLess(diff_rot, 0.05)

    def _assert_export_ir_signal_pours_and_courtyards(self, sample_pcb: pathlib.Path) -> None:
        self.assertTrue(sample_pcb.exists(), f"Missing sample PCB: {sample_pcb}")
        with StagedBoard(sample_pcb, prefix="m5_sigpour_") as sb:
            assert sb.work_pcb is not None
            b0 = sb.load()
            # Ensure a filled copper zone on a signal layer exports more than just raw outline vertices
            # when tracks carve islands/cutouts, and 0-pad duplicate graphic refs don't clobber real footprints.
            ir, _ = router_bridge.export_board_to_ir(sb.work_pcb, include_tasks=False)
            sig_lids = {lyr["id"] for lyr in ir["layers"] if lyr["role"] == "signal"}
            self.assertTrue(len(sig_lids) >= 2)
            # Check no duplicate-ref overwrite on courtyards
            fps_with_pads = {fp.GetReference() for fp in b0.GetFootprints() if len(list(fp.Pads())) > 0}
            for fp in ir["footprints"]:
                if fp["ref"] in fps_with_pads:
                    self.assertIsNotNone(fp["courtyard"])

    def test_stage_board_triplet_and_safe_delete_preserves_vias(self) -> None:
        with _sample_pcb_context() as sample_pcb:
            self._assert_stage_triplet_and_safe_delete(sample_pcb)

    def test_silkscreen_solver_avoids_aabb_obstacles(self) -> None:
        obs = np.array([
            [9.5, 9.5, 10.5, 10.5],  # covers anchor (10, 10)
            [9.5, 8.2, 10.5, 9.2],   # covers top slot
        ], dtype=np.float64)
        placed = []
        slot = ss._find_non_overlapping_slot(
            anchor_x=10.0,
            anchor_y=10.0,
            center_dx=0.0,
            center_dy=0.0,
            hw=0.4,
            hh=0.4,
            obs_boxes=obs,
            placed_boxes=placed,
            board_bounds=(0.0, 0.0, 50.0, 50.0),
            candidates=ss._generate_candidate_offsets(),
        )
        self.assertIsNotNone(slot)
        px, py = slot
        box = [px - 0.4, py - 0.4, px + 0.4, py + 0.4]
        for ob in obs:
            overlap = (box[0] < ob[2] and box[2] > ob[0] and box[1] < ob[3] and box[3] > ob[1])
            self.assertFalse(overlap)

    def test_apply_route_result_writes_back_moved_footprints(self) -> None:
        with _sample_pcb_context() as sample_pcb:
            self._assert_apply_route_result_moves_footprint(sample_pcb)

    def test_export_ir_uses_filled_polygons_on_signal_layers_and_skips_zero_pad_courtyard_overwrite(self) -> None:
        with _sample_pcb_context() as sample_pcb:
            self._assert_export_ir_signal_pours_and_courtyards(sample_pcb)

    def test_extract_net_width_intent_and_courtyard_neckdown_synthesis(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m5_wintent_") as td:
            tdp = pathlib.Path(td)
            pcb_path = tdp / "synth_power.kicad_pcb"
            pro_path = tdp / "synth_power.kicad_pro"
            pro_path.write_text(json.dumps({
                "board": {"design_settings": {"rules": {"min_clearance": 0.0, "min_track_width": 0.0}}},
                "net_settings": {
                    "classes": [{"name": "Default", "priority": 2147483647, "track_width": 0.2, "clearance": 0.2, "via_diameter": 0.6, "via_drill": 0.3}],
                    "netclass_patterns": [],
                },
            }), encoding="utf-8")

            b = pcbnew.BOARD()
            fcu = b.GetLayerID("F.Cu")
            for x0, y0, x1, y1 in ((5, 5, 35, 5), (35, 5, 35, 35), (35, 35, 5, 35), (5, 35, 5, 5)):
                seg = pcbnew.PCB_SHAPE(b)
                seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                seg.SetLayer(pcbnew.Edge_Cuts)
                seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
                seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                b.Add(seg)
            nets = {}
            for ncode, name in enumerate(("PWR_BUS", "SIG_A", "GND"), start=1):
                b.Add(pcbnew.NETINFO_ITEM(b, name, ncode))
                nets[name] = b.FindNet(name)

            # Add a 4-pad fine-pitch IC where pad gap (0.25mm) < 1.0 + 2*0.2 = 1.4mm
            fp = pcbnew.FOOTPRINT(b)
            fp.SetReference("U1")
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(20)))
            for idx, (dx, net_n) in enumerate([(-0.75, "PWR_BUS"), (-0.25, "SIG_A"), (0.25, "GND"), (0.75, "PWR_BUS")], start=1):
                pad = pcbnew.PAD(fp)
                pad.SetNumber(str(idx))
                pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                pad.SetShape(pcbnew.PAD_SHAPE_RECT)
                pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.25), pcbnew.FromMM(0.6)))
                pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20 + dx), pcbnew.FromMM(20)))
                lset = pcbnew.LSET()
                lset.AddLayer(fcu)
                pad.SetLayerSet(lset)
                pad.SetNet(nets[net_n])
                fp.Add(pad)
            b.Add(fp)

            # Add GND copper zone so GND is skipped as a pour net
            z = pcbnew.ZONE(b)
            z.SetNet(nets["GND"])
            z.SetLayer(fcu)
            ol = z.Outline()
            ol.NewOutline()
            for x, y in ((10, 10), (30, 10), (30, 30), (10, 30)):
                ol.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
            b.Add(z)

            def add_trk(net_n: str, x1: float, y1: float, x2: float, y2: float, w: float) -> None:
                tr = pcbnew.PCB_TRACK(b)
                tr.SetLayer(fcu)
                b.Add(tr)
                tr.SetNetCode(nets[net_n].GetNetCode())
                tr.SetWidth(pcbnew.FromMM(w))
                tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x2), pcbnew.FromMM(y2)))

            add_trk("PWR_BUS", 12, 15, 22, 15, 1.0)
            # Non-intersecting 18mm narrow trunk (10/28 = 35.7% wide trunk >= 0.30 threshold)
            add_trk("PWR_BUS", 12, 12, 30, 12, 0.2)
            add_trk("SIG_A", 12, 18, 22, 18, 0.2)
            add_trk("GND", 12, 25, 22, 25, 1.0)
            b.Save(str(pcb_path))

            b_loaded = pcbnew.LoadBoard(str(pcb_path))
            overrides = router_bridge.extract_net_width_intent(b_loaded, pcb_path)
            self.assertEqual(overrides, {"PWR_BUS": 1.0})

            ir, _ = router_bridge.export_board_to_ir(pcb_path, include_tasks=False, net_width_overrides=overrides)
            inferred_ncs = [nc for nc in ir["netclasses"] if nc["name"] == "INFERRED_W_1000UM"]
            self.assertEqual(len(inferred_ncs), 1)
            self.assertAlmostEqual(inferred_ncs[0]["default_width_mm"], 1.0, places=3)
            self.assertEqual(inferred_ncs[0]["patterns"], ["PWR_BUS"])
            neck_rules = [
                sr for sr in ir["spatial_rules"]
                if "INFERRED_W_1000UM" in sr.get("condition", {}).get("netclasses_a", [])
                and sr.get("constraint", {}).get("neckdown_allowed") is True
            ]
            self.assertEqual(len(neck_rules), 1)

    def test_via_candidate_respects_rotated_pad_and_large_footprint_uses_local_neckdown(self) -> None:
        # 1. _via_candidate_is_clear must reject via colliding with 90-degree rotated rectangular SMD pad
        rules = {"via_d": 0.56, "via_drill": 0.30, "clr": 0.1524, "h2h": 0.25, "hole_clr": 0.25, "edge_clr": 0.30, "track_w": 0.1524}
        board_bbox = (0.0, 0.0, 40.0, 40.0)
        # Pad centered at (20, 20) with unrotated hw=0.40, hh=0.20, rotated 90 deg -> spans y=[19.6, 20.4], x=[19.8, 20.2]
        rot_pad = [(20.0, 20.0, 0.40, 0.20, math.cos(math.pi / 2), math.sin(math.pi / 2), False, 0.0)]
        # Candidate directly above pad along rotated long axis at y=20.4 + 0.28 + 0.10 = 20.78 -> clearance gap only 0.10mm < 0.1524+0.03
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                20.0, 20.78, "GND", rules, board_bbox, rot_pad, [], [], []
            )
        )
        # Candidate along unrotated wide axis at x=20.2 + 0.28 + 0.22 = 20.70 -> clearance 0.22mm > 0.1824mm -> valid!
        self.assertTrue(
            router_bridge._via_candidate_is_clear(
                20.70, 20.0, "GND", rules, board_bbox, rot_pad, [], [], []
            )
        )

        # 2. Board-spanning hollow header (>15% board area) should use compact local pad rects, not full board courtyard
        with tempfile.TemporaryDirectory(prefix="m5_hollow_fp_") as td:
            tdp = pathlib.Path(td)
            pcb_path = tdp / "hollow.kicad_pcb"
            pro_path = tdp / "hollow.kicad_pro"
            pro_path.write_text(json.dumps({
                "board": {"design_settings": {"rules": {"min_clearance": 0.0, "min_track_width": 0.0}}},
                "net_settings": {
                    "classes": [{"name": "Default", "priority": 2147483647, "track_width": 0.15, "clearance": 0.15, "via_diameter": 0.56, "via_drill": 0.3}],
                    "netclass_patterns": [],
                },
            }), encoding="utf-8")
            b = pcbnew.BOARD()
            fcu = b.GetLayerID("F.Cu")
            for x0, y0, x1, y1 in ((0, 0, 22, 0), (22, 0, 22, 50), (22, 50, 0, 50), (0, 50, 0, 0)):
                seg = pcbnew.PCB_SHAPE(b)
                seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                seg.SetLayer(pcbnew.Edge_Cuts)
                seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
                seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                b.Add(seg)
            for ncode, name in enumerate(("VIN", "SIG_1", "SIG_2"), start=1):
                b.Add(pcbnew.NETINFO_ITEM(b, name, ncode))
            fp = pcbnew.FOOTPRINT(b)
            fp.SetReference("J_HDR")
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(11), pcbnew.FromMM(25)))
            lset = pcbnew.LSET()
            lset.AddLayer(fcu)
            for idx, (px, py, nn) in enumerate([(2.0, 5.0, "VIN"), (2.6, 5.0, "SIG_1"), (20.0, 45.0, "SIG_2"), (2.0, 45.0, "VIN")], start=1):
                pad = pcbnew.PAD(fp)
                pad.SetNumber(str(idx))
                pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                pad.SetShape(pcbnew.PAD_SHAPE_RECT)
                pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.25), pcbnew.FromMM(0.5)))
                pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py)))
                pad.SetLayerSet(lset)
                pad.SetNet(b.FindNet(nn))
                fp.Add(pad)
            b.Add(fp)
            b.Save(str(pcb_path))

            ir, _ = router_bridge.export_board_to_ir(pcb_path, include_tasks=False, net_width_overrides={"VIN": 0.41})
            neck_rules = [
                sr for sr in ir["spatial_rules"]
                if "INFERRED_W_410UM" in sr.get("condition", {}).get("netclasses_a", [])
            ]
            self.assertEqual(len(neck_rules), 1)
            for reg in neck_rules[0]["condition"]["regions_a"]:
                area = (reg["max_x"] - reg["min_x"]) * (reg["max_y"] - reg["min_y"])
                self.assertLess(area, 25.0, f"expected compact local neckdown box, got area={area}")

    def test_4l_gnd_reference_plane_protected_and_non_gnd_power_plane_high_cost_split(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m5_4l_roles_") as td:
            tdp = pathlib.Path(td)
            pcb_path = tdp / "four_layer.kicad_pcb"
            pro_path = tdp / "four_layer.kicad_pro"
            pro_path.write_text(json.dumps({
                "board": {"design_settings": {"rules": {"min_clearance": 0.15, "min_track_width": 0.15}}},
                "net_settings": {
                    "classes": [{"name": "Default", "priority": 2147483647, "track_width": 0.15, "clearance": 0.15, "via_diameter": 0.56, "via_drill": 0.3}],
                    "netclass_patterns": [],
                },
            }), encoding="utf-8")
            b = pcbnew.BOARD()
            b.SetCopperLayerCount(4)
            in1 = b.GetLayerID("In1.Cu")
            in2 = b.GetLayerID("In2.Cu")
            for x0, y0, x1, y1 in ((0, 0, 20, 0), (20, 0, 20, 20), (20, 20, 0, 20), (0, 20, 0, 0)):
                seg = pcbnew.PCB_SHAPE(b)
                seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                seg.SetLayer(pcbnew.Edge_Cuts)
                seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
                seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                b.Add(seg)
            for ncode, name in enumerate(("GND", "3.3V"), start=1):
                b.Add(pcbnew.NETINFO_ITEM(b, name, ncode))
            for lid, net_n in ((in1, "GND"), (in2, "3.3V")):
                z = pcbnew.ZONE(b)
                z.SetNet(b.FindNet(net_n))
                z.SetLayer(lid)
                ol = z.Outline()
                ol.NewOutline()
                for x, y in ((1, 1), (19, 1), (19, 19), (1, 19)):
                    ol.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
                b.Add(z)
            b.Save(str(pcb_path))

            ir, _ = router_bridge.export_board_to_ir(pcb_path, include_tasks=False)
            by_name = {lyr["name"]: lyr for lyr in ir["layers"]}
            self.assertEqual(by_name["In1.Cu"]["role"], "reference_plane")
            self.assertEqual(by_name["In2.Cu"]["role"], "split_power_plane")
            self.assertAlmostEqual(by_name["In2.Cu"]["routing_cost_mult"], 1.6, places=3)

    def test_close_pour_connectivity_connects_2l_isolated_gnd_via_island(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m5_pour_iso_") as td:
            tdp = pathlib.Path(td)
            pcb_path = tdp / "two_layer_pour.kicad_pcb"
            pro_path = tdp / "two_layer_pour.kicad_pro"
            pro_path.write_text(json.dumps({
                "board": {"design_settings": {"rules": {"min_clearance": 0.15, "min_track_width": 0.2, "min_via_diameter": 0.56, "min_via_drill": 0.3}}},
                "net_settings": {
                    "classes": [{"name": "Default", "priority": 2147483647, "track_width": 0.2, "clearance": 0.15, "via_diameter": 0.56, "via_drill": 0.3}],
                    "netclass_patterns": [],
                },
            }), encoding="utf-8")
            b = pcbnew.BOARD()
            fcu = b.GetLayerID("F.Cu")
            bcu = b.GetLayerID("B.Cu")
            for x0, y0, x1, y1 in ((0, 0, 24, 0), (24, 0, 24, 16), (24, 16, 0, 16), (0, 16, 0, 0)):
                seg = pcbnew.PCB_SHAPE(b)
                seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                seg.SetLayer(pcbnew.Edge_Cuts)
                seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
                seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                b.Add(seg)
            nets = {}
            for ncode, name in enumerate(("GND", "SIG_BAR"), start=1):
                b.Add(pcbnew.NETINFO_ITEM(b, name, ncode))
                nets[name] = b.FindNet(name)

            # Full-board F.Cu GND pour, split vertically at x=10 by a F.Cu barrier track + B.Cu barrier track
            z = pcbnew.ZONE(b)
            z.SetNet(nets["GND"])
            z.SetLayer(fcu)
            ol = z.Outline()
            ol.NewOutline()
            for x, y in ((1, 1), (23, 1), (23, 15), (1, 15)):
                ol.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
            b.Add(z)

            # Barrier track on F.Cu leaving a gap at B.Cu; isolate left side from right main component
            tr = pcbnew.PCB_TRACK(b)
            tr.SetLayer(fcu)
            b.Add(tr)
            tr.SetNetCode(nets["SIG_BAR"].GetNetCode())
            tr.SetWidth(pcbnew.FromMM(0.25))
            tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10), pcbnew.FromMM(0.5)))
            tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(10), pcbnew.FromMM(15.5)))

            # Left isolated GND via (connected to nothing on B.Cu yet) & right main GND pad
            v_left = pcbnew.PCB_VIA(b)
            b.Add(v_left)
            v_left.SetNetCode(nets["GND"].GetNetCode())
            v_left.SetLayerPair(fcu, bcu)
            v_left.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(5), pcbnew.FromMM(8)))
            v_left.SetWidth(fcu, pcbnew.FromMM(0.56))
            v_left.SetDrill(pcbnew.FromMM(0.3))

            fp = pcbnew.FOOTPRINT(b)
            fp.SetReference("J1")
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(18), pcbnew.FromMM(8)))
            pad = pcbnew.PAD(fp)
            pad.SetNumber("1")
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(1.0), pcbnew.FromMM(1.0)))
            pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(18), pcbnew.FromMM(8)))
            lset = pcbnew.LSET()
            lset.AddLayer(fcu)
            pad.SetLayerSet(lset)
            pad.SetNet(nets["GND"])
            fp.Add(pad)
            b.Add(fp)

            pcbnew.ZONE_FILLER(b).Fill(b.Zones())
            b.BuildConnectivity()
            b.Save(str(pcb_path))

            stats = router_bridge.close_pour_connectivity(pcb_path, router_bridge.find_router_bin())
            self.assertEqual(stats["remaining_unconnected"], 0)
            self.assertGreater(stats["routed_tracks"], 0)

    def test_guarded_gloss_monotonic_via_acceptance_and_regression_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            for name, inject_extra_vias in (("accept.kicad_pcb", False), ("reject.kicad_pcb", True)):
                pcb_path = tdp / name
                pro_path = pcb_path.with_suffix(".kicad_pro")
                pro_path.write_text(json.dumps({
                    "meta": {"version": 1},
                    "board": {"design_settings": {"rules": {"min_clearance": 0.15, "min_track_width": 0.15, "min_via_diameter": 0.45, "min_via_drill": 0.3}}},
                    "net_settings": {
                        "classes": [{"name": "Default", "priority": 2147483647, "track_width": 0.2, "clearance": 0.15, "via_diameter": 0.56, "via_drill": 0.3}],
                        "netclass_patterns": [],
                    },
                }), encoding="utf-8")
                b = pcbnew.BOARD()
                fcu = b.GetLayerID("F.Cu")
                bcu = b.GetLayerID("B.Cu")
                for x0, y0, x1, y1 in ((0, 0, 24, 0), (24, 0, 24, 16), (24, 16, 0, 16), (0, 16, 0, 0)):
                    seg = pcbnew.PCB_SHAPE(b)
                    seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                    seg.SetLayer(pcbnew.Edge_Cuts)
                    seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
                    seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                    b.Add(seg)
                b.Add(pcbnew.NETINFO_ITEM(b, "SIG_V", 1))
                sig_net = b.FindNet("SIG_V")
                for ref, px in (("U1", 4), ("U2", 18)):
                    fp = pcbnew.FOOTPRINT(b)
                    fp.SetReference(ref)
                    fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(8)))
                    pad = pcbnew.PAD(fp)
                    pad.SetNumber("1")
                    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                    pad.SetShape(pcbnew.PAD_SHAPE_RECT)
                    pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.8), pcbnew.FromMM(0.8)))
                    pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(8)))
                    lset = pcbnew.LSET()
                    lset.AddLayer(fcu)
                    pad.SetLayerSet(lset)
                    pad.SetNet(sig_net)
                    fp.Add(pad)
                    b.Add(fp)
                for lid, x0, x1 in ((fcu, 4, 8), (bcu, 8, 14), (fcu, 14, 18)):
                    tr = pcbnew.PCB_TRACK(b)
                    tr.SetLayer(lid)
                    b.Add(tr)
                    tr.SetNetCode(sig_net.GetNetCode())
                    tr.SetWidth(pcbnew.FromMM(0.2))
                    tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(8)))
                    tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(8)))
                for vx in (8, 14):
                    v = pcbnew.PCB_VIA(b)
                    b.Add(v)
                    v.SetNetCode(sig_net.GetNetCode())
                    v.SetLayerPair(fcu, bcu)
                    v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(8)))
                    v.SetWidth(fcu, pcbnew.FromMM(0.56))
                    v.SetDrill(pcbnew.FromMM(0.3))
                b.BuildConnectivity()
                b.Save(str(pcb_path))

                rbin = router_bridge.find_router_bin()
                if not inject_extra_vias:
                    res = router_bridge.run_guarded_gloss_and_cleanup(pcb_path, rbin)
                    self.assertTrue(res["applied"], f"expected monotonic acceptance, got {res}")
                    self.assertEqual(res["vias_before"], 2)
                    self.assertEqual(res["vias_after"], 0)
                    b_final = pcbnew.LoadBoard(str(pcb_path))
                    vias_final, _, _ = router_bridge._board_copper_counts(b_final)
                    self.assertEqual(vias_final, 0)
                else:
                    # Patch _board_copper_counts post-call to verify vias_after > vias_before rejects
                    real_counts = router_bridge._board_copper_counts
                    calls = {"n": 0}

                    def counting_spy(board):
                        res_cnt = real_counts(board)
                        calls["n"] += 1
                        if calls["n"] == 2:
                            return (res_cnt[0] + 3, res_cnt[1], res_cnt[2])
                        return res_cnt

                    with mock.patch.object(router_bridge, "_board_copper_counts", side_effect=counting_spy):
                        res = router_bridge.run_guarded_gloss_and_cleanup(pcb_path, rbin)
                    self.assertFalse(res["applied"], f"expected net via increase rejection, got {res}")
                    self.assertGreater(res["vias_after"], res["vias_before"])
                    b_final = pcbnew.LoadBoard(str(pcb_path))
                    vias_final, _, _ = router_bridge._board_copper_counts(b_final)
                    self.assertEqual(vias_final, 2)

    def test_via_candidate_is_clear_enforces_outline_polygon_edge_clearance(self) -> None:
        rules = {"via_d": 0.56, "via_drill": 0.30, "clr": 0.15, "hole_clr": 0.25, "h2h": 0.25, "edge_clr": 0.254}
        board_bbox = (0.0, 0.0, 20.0, 20.0)
        # Square with beveled corner cutting (0,0)-(4,0) and (0,4): boundary runs (4,0)->(0,4)
        outline_poly = [
            {"x": 4.0, "y": 0.0},
            {"x": 20.0, "y": 0.0},
            {"x": 20.0, "y": 20.0},
            {"x": 0.0, "y": 20.0},
            {"x": 0.0, "y": 4.0},
        ]
        # Candidate inside bbox [0..20] and inside polygon (2.0, 2.5), distance to chamfer x+y=4 is 0.5/sqrt(2) ~= 0.354mm
        # Required distance: vr + ec = 0.28 + (0.254 + 0.03) = 0.564mm -> must reject!
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                2.0, 2.5, "GND", rules, board_bbox, [], [], [], [], outline_poly=outline_poly
            )
        )
        # Candidate outside chamfer corner yet still inside rectangular board_bbox -> must reject!
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                1.0, 1.0, "GND", rules, board_bbox, [], [], [], [], outline_poly=outline_poly
            )
        )
        # Deep interior candidate -> must accept!
        self.assertTrue(
            router_bridge._via_candidate_is_clear(
                10.0, 10.0, "GND", rules, board_bbox, [], [], [], [], outline_poly=outline_poly
            )
        )

    def test_close_pour_connectivity_co_stitches_overlapping_top_bottom_islands_with_one_via(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = pathlib.Path(td)
            pcb_path = tdp / "co_stitch.kicad_pcb"
            pcb_path.with_suffix(".kicad_pro").write_text(json.dumps({
                "meta": {"version": 1},
                "board": {"design_settings": {"rules": {"min_clearance": 0.15, "min_track_width": 0.15, "min_via_diameter": 0.45, "min_via_drill": 0.3}}},
                "net_settings": {
                    "classes": [{"name": "Default", "priority": 2147483647, "track_width": 0.2, "clearance": 0.15, "via_diameter": 0.56, "via_drill": 0.3}],
                    "netclass_patterns": [],
                },
            }), encoding="utf-8")
            b = pcbnew.BOARD()
            b.SetCopperLayerCount(4)
            cu4 = list(b.GetEnabledLayers().CuStack())
            fcu, in1, _in2, bcu = cu4[0], cu4[1], cu4[2], cu4[3]
            for x0, y0, x1, y1 in ((0, 0, 26, 0), (26, 0, 26, 16), (26, 16, 0, 16), (0, 16, 0, 0)):
                seg = pcbnew.PCB_SHAPE(b)
                seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                seg.SetLayer(pcbnew.Edge_Cuts)
                seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
                seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                b.Add(seg)
            for ncode, name in enumerate(("GND", "SIG_BAR_F", "SIG_BAR_B"), start=1):
                b.Add(pcbnew.NETINFO_ITEM(b, name, ncode))
            gnd_net = b.FindNet("GND")
            bar_f_net = b.FindNet("SIG_BAR_F")
            bar_b_net = b.FindNet("SIG_BAR_B")

            for lid in (in1, fcu, bcu):
                z = pcbnew.ZONE(b)
                z.SetNet(gnd_net)
                z.SetLayer(lid)
                ol = z.Outline()
                ol.NewOutline()
                for x, y in ((1, 1), (25, 1), (25, 15), (1, 15)):
                    ol.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
                b.Add(z)
            # Split F.Cu & B.Cu at x=10 with distinct barrier nets so left F.Cu & B.Cu GND zones become
            # separate isolated overlapping islands above the continuous In1.Cu GND main plane.
            for lid, bnet in ((fcu, bar_f_net), (bcu, bar_b_net)):
                tr = pcbnew.PCB_TRACK(b)
                tr.SetLayer(lid)
                b.Add(tr)
                tr.SetNetCode(bnet.GetNetCode())
                tr.SetWidth(pcbnew.FromMM(0.25))
                tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10), pcbnew.FromMM(0.5)))
                tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(10), pcbnew.FromMM(15.5)))

            # Main GND PTH anchor on right (x=20), plus left F.Cu SMD GND pad (5,6) and left B.Cu SMD GND pad (5,10)
            fp = pcbnew.FOOTPRINT(b)
            fp.SetReference("J1")
            fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(8)))
            pad = pcbnew.PAD(fp)
            pad.SetNumber("1")
            pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(1.2), pcbnew.FromMM(1.2)))
            pad.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.7), pcbnew.FromMM(0.7)))
            pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(8)))
            pad.SetNet(gnd_net)
            fp.Add(pad)
            b.Add(fp)

            for ref, py, klid in (("J2", 6, fcu), ("J3", 10, bcu)):
                fpi = pcbnew.FOOTPRINT(b)
                fpi.SetReference(ref)
                fpi.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(5), pcbnew.FromMM(py)))
                pd = pcbnew.PAD(fpi)
                pd.SetNumber("1")
                pd.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                pd.SetShape(pcbnew.PAD_SHAPE_RECT)
                pd.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(1.0), pcbnew.FromMM(1.0)))
                pd.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(5), pcbnew.FromMM(py)))
                lset = pcbnew.LSET()
                lset.AddLayer(klid)
                pd.SetLayerSet(lset)
                pd.SetNet(gnd_net)
                fpi.Add(pd)
                b.Add(fpi)

            pcbnew.ZONE_FILLER(b).Fill(b.Zones())
            b.BuildConnectivity()
            b.Save(str(pcb_path))

            stats = router_bridge.close_pour_connectivity(pcb_path, router_bridge.find_router_bin())
            self.assertEqual(stats["remaining_unconnected"], 0)
            self.assertEqual(stats["stitched_vias"], 1, f"expected 1 co-located via to stitch both F.Cu & B.Cu islands: {stats}")

    def test_board_via_rules_enforces_min_annular_width_and_diameter(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m5_via_rules_") as td:
            tdp = pathlib.Path(td)
            pcb_path = tdp / "via_rules.kicad_pcb"
            pro_path = tdp / "via_rules.kicad_pro"
            b = pcbnew.CreateEmptyBoard()
            ds = b.GetDesignSettings()
            if hasattr(ds, "SetCurrentViaSize"):
                ds.SetCurrentViaSize(pcbnew.FromMM(0.40))
            if hasattr(ds, "SetCurrentViaDrill"):
                ds.SetCurrentViaDrill(pcbnew.FromMM(0.30))
            b.Save(str(pcb_path))
            pro_path.write_text(
                json.dumps(
                    {
                        "board": {
                            "design_settings": {
                                "rules": {
                                    "min_via_diameter": 0.45,
                                    "min_through_hole_diameter": 0.25,
                                    "min_via_annular_width": 0.10,
                                }
                            }
                        },
                        "net_settings": {
                            "classes": [
                                {
                                    "name": "Default",
                                    "via_diameter": 0.40,
                                    "via_drill": 0.30,
                                    "clearance": 0.10,
                                    "track_width": 0.15,
                                }
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            b_reloaded = pcbnew.LoadBoard(str(pcb_path))
            rules = router_bridge._board_via_rules(pcb_path, b_reloaded)
            self.assertGreaterEqual(rules["via_drill"], 0.30 - 1e-6)
            self.assertGreaterEqual(rules["via_d"], 0.50 - 1e-6)
            self.assertGreaterEqual(0.5 * (rules["via_d"] - rules["via_drill"]), 0.10 - 1e-6)

    def test_via_candidate_is_clear_rejects_same_net_smd_via_in_pad(self) -> None:
        rules = {"via_d": 0.56, "via_drill": 0.30, "clr": 0.15, "hole_clr": 0.25, "h2h": 0.25, "edge_clr": 0.254}
        board_bbox = (0.0, 0.0, 20.0, 20.0)
        # Same-net SMD pad at (10, 10), hw=0.4, hh=0.4; drill radius dr=0.15 + 0.03 = 0.18
        same_smd = [(10.0, 10.0, 0.4, 0.4, 1.0, 0.0)]
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                10.0, 10.0, "GND", rules, board_bbox, [], [], [], [], same_smd_pads=same_smd
            )
        )
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                10.50, 10.0, "GND", rules, board_bbox, [], [], [], [], same_smd_pads=same_smd
            )
        )
        # Outside drill overlap (dist to pad edge = 0.65 - 0.40 = 0.25 >= 0.18) -> clear!
        self.assertTrue(
            router_bridge._via_candidate_is_clear(
                10.65, 10.0, "GND", rules, board_bbox, [], [], [], [], same_smd_pads=same_smd
            )
        )

    def test_via_candidate_is_clear_rejects_outline_interior_holes(self) -> None:
        rules = {"via_d": 0.56, "via_drill": 0.30, "clr": 0.15, "hole_clr": 0.25, "h2h": 0.25, "edge_clr": 0.254}
        board_bbox = (0.0, 0.0, 20.0, 20.0)
        # Interior cutout (5..8, 5..8)
        hole = [
            {"x": 5.0, "y": 5.0},
            {"x": 8.0, "y": 5.0},
            {"x": 8.0, "y": 8.0},
            {"x": 5.0, "y": 8.0},
        ]
        # vr + ec = 0.28 + (0.254 + 0.03) = 0.564mm
        # Center inside hole -> reject
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                6.5, 6.5, "GND", rules, board_bbox, [], [], [], [], outline_holes=[hole]
            )
        )
        # Outside hole but within edge clearance (0.5mm from x=8 edge) -> reject
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                8.5, 6.5, "GND", rules, board_bbox, [], [], [], [], outline_holes=[hole]
            )
        )
        # Far from hole -> accept
        self.assertTrue(
            router_bridge._via_candidate_is_clear(
                15.0, 15.0, "GND", rules, board_bbox, [], [], [], [], outline_holes=[hole]
            )
        )
        # Empty hole list is accepted as a no-op
        self.assertTrue(
            router_bridge._via_candidate_is_clear(
                6.5, 6.5, "GND", rules, board_bbox, [], [], [], [], outline_holes=[]
            )
        )

    def test_via_candidate_is_clear_respects_copper_graphics_nets(self) -> None:
        rules = {"via_d": 0.56, "via_drill": 0.30, "clr": 0.15, "hole_clr": 0.25, "h2h": 0.25, "edge_clr": 0.254}
        board_bbox = (0.0, 0.0, 20.0, 20.0)
        poly = [
            {"x": 10.0, "y": 10.0},
            {"x": 12.0, "y": 10.0},
            {"x": 12.0, "y": 12.0},
            {"x": 10.0, "y": 12.0},
        ]
        # Required clearance: max(vr + clr, dr + hclr) = max(0.28 + 0.18, 0.15 + 0.28) = 0.46mm
        # Netless board copper graphic -> always blocks
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                11.0, 11.0, "GND", rules, board_bbox, [], [], [], [], copper_graphics=[(poly, "")]
            )
        )
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                9.7, 11.0, "GND", rules, board_bbox, [], [], [], [], copper_graphics=[(poly, "")]
            )
        )
        # Different-net custom pad polygon -> blocks
        self.assertFalse(
            router_bridge._via_candidate_is_clear(
                11.0, 11.0, "GND", rules, board_bbox, [], [], [], [], copper_graphics=[(poly, "VCC")]
            )
        )
        # Same-net custom pad polygon -> allowed
        self.assertTrue(
            router_bridge._via_candidate_is_clear(
                11.0, 11.0, "GND", rules, board_bbox, [], [], [], [], copper_graphics=[(poly, "GND")]
            )
        )
        # Different-net but far enough (0.6mm > 0.46mm) -> allowed
        self.assertTrue(
            router_bridge._via_candidate_is_clear(
                9.4, 11.0, "GND", rules, board_bbox, [], [], [], [], copper_graphics=[(poly, "VCC")]
            )
        )

    def test_diff_drc_harness_maps_copper_graphic_types_to_clearance(self) -> None:
        import diff_drc_harness

        self.assertEqual(diff_drc_harness.RUST_TO_CAT.get("track_to_copper_graphic"), "clearance")
        self.assertEqual(diff_drc_harness.RUST_TO_CAT.get("via_to_copper_graphic"), "clearance")

    def test_extract_board_outline_and_holes_reports_cutouts(self) -> None:
        b = pcbnew.BOARD()
        eco = b.GetLayerID("Edge.Cuts")

        def rect(x0, y0, x1, y1):
            for (ax, ay, bx, by) in ((x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0)):
                seg = pcbnew.PCB_SHAPE(b)
                seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(ax), pcbnew.FromMM(ay)))
                seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(bx), pcbnew.FromMM(by)))
                seg.SetLayer(eco)
                b.Add(seg)

        rect(0, 0, 20, 20)
        rect(5, 5, 8, 8)
        outer, holes = router_bridge._extract_board_outline_and_holes(b)
        self.assertGreaterEqual(len(outer), 4)
        self.assertEqual(len(holes), 1)
        xs = [pt["x"] for pt in holes[0]]
        ys = [pt["y"] for pt in holes[0]]
        self.assertAlmostEqual(min(xs), 5.0, places=2)
        self.assertAlmostEqual(max(xs), 8.0, places=2)
        self.assertAlmostEqual(min(ys), 5.0, places=2)
        self.assertAlmostEqual(max(ys), 8.0, places=2)
        # Backwards-compatible helper still returns just the outer polygon
        self.assertEqual(router_bridge._extract_board_outline_poly(b), outer)

    def test_attempt6_rip_point_sets_targets_isolated_island_and_short_links(self) -> None:
        aa = [{"pos": {"x": float(i), "y": 1.0}} for i in range(9)]
        ab = [{"pos": {"x": 20.0, "y": 20.0}}]
        iso_sets = router_bridge._attempt6_rip_point_sets(
            {"id": "pour-iso-GND-1-66", "anchors_a": aa, "anchors_b": ab}
        )
        self.assertEqual(len(iso_sets), 1)
        self.assertEqual(len(iso_sets[0]), 9)
        self.assertEqual(iso_sets[0][0], (0.0, 1.0))

        short_sets = router_bridge._attempt6_rip_point_sets(
            {
                "id": "task-short",
                "anchors_a": [{"pos": {"x": 10.0, "y": 10.0}}],
                "anchors_b": [{"pos": {"x": 12.2, "y": 11.0}}],
            }
        )
        self.assertEqual(short_sets, [[(10.0, 10.0), (12.2, 11.0)]])

        long_sets = router_bridge._attempt6_rip_point_sets(
            {
                "id": "task-long",
                "anchors_a": [{"pos": {"x": 1.0, "y": 1.0}}],
                "anchors_b": [{"pos": {"x": 25.0, "y": 1.0}}],
            }
        )
        self.assertEqual(long_sets, [[(1.0, 1.0)], [(25.0, 1.0)]])

    def test_attempt6_zone_and_drop_policy_outer_inner_and_no_main(self) -> None:
        base_zones = [
            {"is_keepout": False, "net": "GND", "layer_id": 0, "polygons": [{"vertices": [{"x": 0.0, "y": 0.0}]}]},
            {"is_keepout": False, "net": "GND", "layer_id": 1, "polygons": [{"vertices": [{"x": 1.0, "y": 1.0}]}]},
            {"is_keepout": False, "net": "GND", "layer_id": 2, "polygons": [{"vertices": [{"x": 2.0, "y": 2.0}]}]},
            {"is_keepout": True, "net": "GND", "layer_id": 0, "polygons": [{"vertices": [{"x": 3.0, "y": 3.0}]}]},
            {"is_keepout": False, "net": "3.3V", "layer_id": 0, "polygons": [{"vertices": [{"x": 4.0, "y": 4.0}]}]},
        ]
        role_by_lid = {0: "signal", 1: "signal", 2: "reference_plane"}
        main_poly = [{"vertices": [{"x": 10.0, "y": 10.0}]}]
        st_task = {"id": "pour-iso-GND-1-66", "net": "GND", "allow_plane_drop": True}

        # 1. Outer-layer-only pour: signal polygons narrowed to main_polys, empty layer dropped, keepouts/other nets kept
        ir_outer = {"tasks": [], "zones": [dict(z) for z in base_zones]}
        router_bridge._apply_attempt6_zone_and_drop_policy(
            ir_outer,
            st_task,
            has_near=False,
            rnd=2,
            st_idx=0,
            inner_zone_nets=set(),
            main_polys_by_net_lid={("GND", 0): main_poly},
            rip_role_by_lid=role_by_lid,
        )
        self.assertEqual(len(ir_outer["tasks"]), 1)
        self.assertEqual(ir_outer["tasks"][0]["id"], "pour-rein-2-0-pour-iso-GND-1-66")
        self.assertTrue(ir_outer["tasks"][0]["allow_plane_drop"])
        self.assertEqual(len(ir_outer["zones"]), 4)
        sig0 = next(z for z in ir_outer["zones"] if not z["is_keepout"] and z["net"] == "GND" and z["layer_id"] == 0)
        self.assertEqual(sig0["polygons"], main_poly)
        self.assertFalse(any(not z["is_keepout"] and z["net"] == "GND" and z["layer_id"] == 1 for z in ir_outer["zones"]))

        # 2. Inner-plane pour: signal-layer zones of task_net removed, inner-plane zone preserved
        ir_inner = {"tasks": [], "zones": [dict(z) for z in base_zones]}
        router_bridge._apply_attempt6_zone_and_drop_policy(
            ir_inner,
            st_task,
            has_near=False,
            rnd=1,
            st_idx=3,
            inner_zone_nets={"GND"},
            main_polys_by_net_lid={("GND", 0): main_poly},
            rip_role_by_lid=role_by_lid,
        )
        self.assertEqual(len(ir_inner["tasks"]), 1)
        self.assertTrue(ir_inner["tasks"][0]["allow_plane_drop"])
        self.assertFalse(any(not z["is_keepout"] and z["net"] == "GND" and role_by_lid[z["layer_id"]] == "signal" for z in ir_inner["zones"]))
        self.assertTrue(any(not z["is_keepout"] and z["net"] == "GND" and z["layer_id"] == 2 for z in ir_inner["zones"]))

        # 3. No main pour and no inner plane: allow_plane_drop forced False
        ir_none = {"tasks": [], "zones": [dict(z) for z in base_zones]}
        router_bridge._apply_attempt6_zone_and_drop_policy(
            ir_none,
            st_task,
            has_near=False,
            rnd=1,
            st_idx=1,
            inner_zone_nets=set(),
            main_polys_by_net_lid={},
            rip_role_by_lid=role_by_lid,
        )
        self.assertEqual(len(ir_none["tasks"]), 1)
        self.assertFalse(ir_none["tasks"][0]["allow_plane_drop"])

    def test_is_pour_closure_progress_lexicographic_and_drc_guard(self) -> None:
        # 1. Connecting a non-pour net while temporarily splitting a pour progresses
        self.assertTrue(router_bridge._is_pour_closure_progress((1, 1, 1), (0, 0, 4), 2, 2))
        # 2. Connecting a pad/via on a pour net while total pour splits rise progresses
        self.assertTrue(router_bridge._is_pour_closure_progress((0, 1, 1), (0, 0, 3), 2, 1))
        # 3. Any fatal DRC regression blocks even full unconn=0
        self.assertFalse(router_bridge._is_pour_closure_progress((1, 1, 2), (0, 0, 0), 2, 3))
        # 4. Equal or worse tuples reject
        self.assertFalse(router_bridge._is_pour_closure_progress((0, 0, 2), (0, 0, 2), 0, 0))
        self.assertFalse(router_bridge._is_pour_closure_progress((0, 1, 1), (1, 1, 1), 0, 0))
        self.assertTrue(router_bridge._is_pour_closure_progress((0, 0, 2), (0, 0, 1), 0, 0))

    def test_synthetic_sample_triplet_exercises_stage_pose_and_export_without_hardware(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m5_synth_ut_") as td:
            synth_pcb = _build_synthetic_sample_triplet(pathlib.Path(td))
            self._assert_stage_triplet_and_safe_delete(synth_pcb)
            self._assert_apply_route_result_moves_footprint(synth_pcb)
            self._assert_export_ir_signal_pours_and_courtyards(synth_pcb)

    def test_router_paths_self_contained_and_hardware_fallback(self) -> None:
        self.assertTrue((router_paths.ROUTER_ROOT / "adapters" / "kicad-python" / "router_bridge.py").exists())
        self.assertEqual(router_paths.ADAPTER_DIR, THIS_DIR)
        # Shallow paths must never raise IndexError
        self.assertIsNone(router_paths.resolve_hardware_root(router_root=pathlib.Path("/"), env={}))
        self.assertIsNone(router_paths.resolve_hardware_root(router_root=pathlib.Path("/tmp"), env={}))

        with tempfile.TemporaryDirectory(prefix="m5_rpaths_") as td:
            base = pathlib.Path(td)
            standalone_root = base / "standalone_pcb_router"
            standalone_root.mkdir()
            self.assertIsNone(router_paths.resolve_hardware_root(router_root=standalone_root, env={}))
            with self.assertRaises(FileNotFoundError) as ctx:
                router_paths.require_hardware_root("unit test", router_root=standalone_root, env={})
            self.assertIn("TRACEFORGE_HARDWARE_ROOT", str(ctx.exception))

            # Explicit env override wins, and missing env path does NOT silently fall back to sibling hardware/
            mono_hw = base / "mono" / "hardware"
            mono_router = base / "mono" / "tools" / "pcb-router"
            mono_hw.mkdir(parents=True)
            mono_router.mkdir(parents=True)
            self.assertEqual(
                router_paths.resolve_hardware_root(router_root=mono_router, env={}),
                mono_hw.resolve(),
            )
            custom_hw = base / "custom_hw"
            custom_hw.mkdir()
            self.assertEqual(
                router_paths.resolve_hardware_root(
                    router_root=mono_router,
                    env={"TRACEFORGE_HARDWARE_ROOT": str(custom_hw)},
                ),
                custom_hw.resolve(),
            )
            self.assertIsNone(
                router_paths.resolve_hardware_root(
                    router_root=mono_router,
                    env={"TRACEFORGE_HARDWARE_ROOT": str(base / "does_not_exist")},
                )
            )

            # Binary resolution supports TRACEFORGE_BIN / PCB_ROUTER_BIN overrides and bin/router-cli
            bin_root = base / "bin_root"
            (bin_root / "bin").mkdir(parents=True)
            bin_cli = bin_root / "bin" / "router-cli"
            bin_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertEqual(
                router_paths.find_router_bin(router_root=bin_root, env={}),
                bin_cli.resolve(),
            )
            env_cli = base / "custom_cli"
            env_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertEqual(
                router_paths.find_router_bin(
                    router_root=bin_root,
                    env={"TRACEFORGE_BIN": str(env_cli)},
                ),
                env_cli.resolve(),
            )
            self.assertEqual(
                router_paths.find_router_bin(
                    router_root=bin_root,
                    env={"PCB_ROUTER_BIN": str(env_cli)},
                ),
                env_cli.resolve(),
            )
            with self.assertRaises(FileNotFoundError):
                router_paths.find_router_bin(
                    router_root=bin_root,
                    env={"TRACEFORGE_BIN": str(base / "missing_cli")},
                )

    def test_router_bridge_resolve_framework_dir_guidance(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m5_fwdir_") as td:
            base = pathlib.Path(td)
            pcb = base / "orphan" / "board.kicad_pcb"
            pcb.parent.mkdir(parents=True)
            pcb.write_text("", encoding="utf-8")

            with mock.patch.object(router_bridge, "resolve_hardware_root", return_value=None):
                with self.assertRaises(FileNotFoundError) as ctx:
                    router_bridge._resolve_framework_dir(pcb, need_tx=True, need_judge=True)
            msg = str(ctx.exception)
            self.assertIn("--framework-dir", msg)
            self.assertIn("TRACEFORGE_HARDWARE_ROOT", msg)

            fw = base / "my_fw"
            fw.mkdir()
            (fw / "pcb_tx.py").write_text("", encoding="utf-8")
            (fw / "pcb_judge.py").write_text("", encoding="utf-8")
            resolved = router_bridge._resolve_framework_dir(
                pcb, framework_dir=fw, need_tx=True, need_judge=True
            )
            self.assertEqual(resolved, fw.resolve())

    def test_pcb_arc_discretization_export_verify_and_strip(self) -> None:
        import subprocess
        import oss_corpus.oss_scorecard as osc

        with tempfile.TemporaryDirectory(prefix="m5_arc_") as td:
            tdp = pathlib.Path(td)
            pcb_path = tdp / "arc_board.kicad_pcb"
            pro_path = tdp / "arc_board.kicad_pro"
            pro_path.write_text(json.dumps({
                "board": {"design_settings": {"rules": {"min_clearance": 0.12, "min_track_width": 0.12}}},
                "net_settings": {
                    "classes": [{"name": "Default", "priority": 2147483647, "track_width": 0.20, "clearance": 0.12, "via_diameter": 0.45, "via_drill": 0.25}],
                    "netclass_patterns": [],
                },
            }), encoding="utf-8")

            b = pcbnew.BOARD()
            fcu = b.GetLayerID("F.Cu")
            for x0, y0, x1, y1 in ((0, 0, 30, 0), (30, 0, 30, 30), (30, 30, 0, 30), (0, 30, 0, 0)):
                seg = pcbnew.PCB_SHAPE(b)
                seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
                seg.SetLayer(pcbnew.Edge_Cuts)
                seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x0), pcbnew.FromMM(y0)))
                seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
                b.Add(seg)
            b.Add(pcbnew.NETINFO_ITEM(b, "SIG_ARC", 1))
            net_arc = b.FindNet("SIG_ARC")

            def _add_pad(ref: str, px: float, py: float) -> None:
                fp = pcbnew.FOOTPRINT(b)
                fp.SetReference(ref)
                fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py)))
                pad = pcbnew.PAD(fp)
                pad.SetNumber("1")
                pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                pad.SetShape(pcbnew.PAD_SHAPE_RECT)
                pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.5), pcbnew.FromMM(0.5)))
                pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py)))
                lset = pcbnew.LSET()
                lset.AddLayer(fcu)
                pad.SetLayerSet(lset)
                pad.SetNet(net_arc)
                fp.Add(pad)
                b.Add(fp)

            _add_pad("J1", 5.0, 10.0)
            _add_pad("J2", 15.0, 15.0)

            # Straight segment (5,10) -> (10,10)
            tr1 = pcbnew.PCB_TRACK(b)
            tr1.SetLayer(fcu)
            b.Add(tr1)
            tr1.SetNet(net_arc)
            tr1.SetWidth(pcbnew.FromMM(0.20))
            tr1.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(5.0), pcbnew.FromMM(10.0)))
            tr1.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(10.0), pcbnew.FromMM(10.0)))

            # Quarter-circle PCB_ARC centered at (10,15) R=5 from (10,10) -> (15,15)
            arc = pcbnew.PCB_ARC(b)
            arc.SetLayer(fcu)
            b.Add(arc)
            arc.SetNet(net_arc)
            arc.SetWidth(pcbnew.FromMM(0.20))
            arc.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10.0), pcbnew.FromMM(10.0)))
            arc.SetMid(pcbnew.VECTOR2I(pcbnew.FromMM(10.0 + 5.0 * math.sqrt(0.5)), pcbnew.FromMM(15.0 - 5.0 * math.sqrt(0.5))))
            arc.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(15.0), pcbnew.FromMM(15.0)))
            b.Save(str(pcb_path))

            ir, _ = router_bridge.export_board_to_ir(pcb_path, include_tasks=False)
            arc_segs = [t for t in ir["tracks"] if "#arc" in t["uuid"]]
            self.assertGreaterEqual(len(arc_segs), 4)
            # Midpoint must stay near radius=5 around center (10,15), NOT take the long 270-deg arc
            mid_seg = arc_segs[len(arc_segs) // 2]
            self.assertGreater(mid_seg["start"]["x"], 10.0)
            self.assertLess(mid_seg["start"]["y"], 15.0)

            ir_path = tdp / "ir.json"
            drc_path = tdp / "drc.json"
            ir_path.write_text(json.dumps(ir), encoding="utf-8")
            router_bin = router_bridge.find_router_bin()
            subprocess.run([str(router_bin), "verify-drc", "--input", str(ir_path), "--output", str(drc_path)], check=True)
            drc_rep = json.loads(drc_path.read_text(encoding="utf-8"))
            self.assertEqual(drc_rep["summary"]["unconnected_count"], 0)
            self.assertEqual(drc_rep["summary"]["total_violations"], 0)

            # Unlocked arc must be stripped by S2 strip helper; locked arc must remain
            b_strip = pcbnew.LoadBoard(str(pcb_path))
            removed = osc._strip_tracks_in_box(b_strip, None, keep_locked=True)
            self.assertEqual(removed, 2)
            self.assertEqual(len(list(b_strip.GetTracks())), 0)

            b_lock = pcbnew.LoadBoard(str(pcb_path))
            for tr in b_lock.GetTracks():
                if tr.Type() == pcbnew.PCB_ARC_T:
                    tr.SetLocked(True)
            removed_locked = osc._strip_tracks_in_box(b_lock, None, keep_locked=True)
            self.assertEqual(removed_locked, 1)
            rem = list(b_lock.GetTracks())
            self.assertEqual(len(rem), 1)
            self.assertEqual(rem[0].Type(), pcbnew.PCB_ARC_T)

    def test_close_pour_connectivity_enforces_attempt6_budgets_and_commits_best_partial(self) -> None:
        with tempfile.TemporaryDirectory(prefix="m5_a6_budget_") as td:
            tdp = pathlib.Path(td)
            pcb_path = _build_synthetic_sample_triplet(tdp)
            router_bin = router_bridge.find_router_bin()

            fake_tasks = [
                {
                    "id": f"task-{i:02d}",
                    "net": "SIG_1",
                    "anchors_a": [{"pos": {"x": 10.0 + 0.1 * i, "y": 10.0}}],
                    "anchors_b": [{"pos": {"x": 20.0, "y": 10.0}}],
                    "allow_plane_drop": False,
                }
                for i in range(30)
            ]
            call_log: list[dict[str, object]] = []

            def fake_run_drc(p: pathlib.Path, out_json: pathlib.Path, refill_zones: bool = True) -> dict:
                if "chk_fin" in str(out_json) or "drc_fin" in str(out_json):
                    return {"unconnected_items": [{"items": [{"description": "Pad R1-2 [SIG_1]"}]}], "violations": []}
                if "lrip_drc_" in str(out_json):
                    return {"unconnected_items": [{"items": [{"description": "Pad R1-2 [SIG_1]"}]}], "violations": []}
                return {
                    "unconnected_items": [
                        {"items": [{"description": "Pad R1-2 [SIG_1]"}]},
                        {"items": [{"description": "Pad U1-1 [SIG_1]"}]},
                    ],
                    "violations": [],
                }

            def fake_export_ir(*args, **kwargs):
                return ({
                    "layers": [
                        {"id": 0, "name": "F.Cu", "role": "signal"},
                        {"id": 1, "name": "B.Cu", "role": "signal"},
                    ],
                    "zones": [],
                    "tasks": [dict(t) for t in fake_tasks],
                    "tracks": [],
                }, {0: pcbnew.F_Cu, 1: pcbnew.B_Cu})

            def fake_subproc(cmd, *args, **kwargs):
                call_log.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
                cmd_s = " ".join(str(x) for x in cmd)
                out_idx = cmd.index("--output") + 1
                out_p = pathlib.Path(cmd[out_idx])
                if "lrip_" in cmd_s:
                    out_p.write_text(json.dumps({
                        "committed_tracks": [{"net": "SIG_1", "layer_id": 0, "start": {"x": 10.8, "y": 10.0}, "end": {"x": 19.0, "y": 10.0}, "width_mm": 0.2}],
                        "committed_vias": [],
                        "ripped_track_uuids": [],
                        "ripped_via_uuids": [],
                        "metrics": {"unrouted": 0},
                    }), encoding="utf-8")
                    return mock.MagicMock(returncode=0, stdout="", stderr="")
                out_p.write_text(json.dumps({"committed_tracks": [], "committed_vias": [], "metrics": {"unrouted": 1}}), encoding="utf-8")
                return mock.MagicMock(returncode=0, stdout="", stderr="")

            with mock.patch.object(router_bridge, "_run_kicad_drc", side_effect=fake_run_drc), \
                 mock.patch.object(router_bridge, "export_board_to_ir", side_effect=fake_export_ir), \
                 mock.patch.object(router_bridge, "apply_route_result", return_value={"added_tracks": 1, "added_vias": 0}), \
                 mock.patch.object(router_bridge.subprocess, "run", side_effect=fake_subproc):
                stats = router_bridge.close_pour_connectivity(
                    pcb_path,
                    router_bin,
                    max_rounds=2,
                    attempt6_max_evals=3,
                    attempt6_time_budget_s=30.0,
                    total_time_budget_s=60.0,
                    subproc_timeout_s=7.5,
                )

            self.assertTrue(stats["attempt6_budget_hit"])
            self.assertEqual(stats["attempt6_evals"], 3)
            self.assertEqual(stats["routed_tracks"], 1)  # best_partial committed before breaking!
            lrip_calls = [c for c in call_log if "lrip_" in " ".join(str(x) for x in c["cmd"])]
            self.assertEqual(len(lrip_calls), 3)
            self.assertTrue(all(c["timeout"] == 7.5 for c in lrip_calls))
            # High-residual (>24 tasks) narrows margins to (1.6, 2.2) -> m16, m22, m16
            tags = [str(c["cmd"][c["cmd"].index("--output") + 1]) for c in lrip_calls]
            self.assertTrue(all("_m16_" in t or "_m22_" in t for t in tags))

    def test_track_sort_key_and_canonical_task_ordering_are_deterministic(self) -> None:
        b = pcbnew.BOARD()
        net = pcbnew.NETINFO_ITEM(b, "SIG_TIE")
        b.Add(net)
        # Two traces sharing identical start point & layer, differing only in end point / width
        t_long = pcbnew.PCB_TRACK(b)
        t_long.SetNet(net)
        t_long.SetLayer(pcbnew.F_Cu)
        t_long.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10.0), pcbnew.FromMM(10.0)))
        t_long.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(15.0), pcbnew.FromMM(10.0)))
        t_long.SetWidth(pcbnew.FromMM(0.2))
        b.Add(t_long)

        t_short = pcbnew.PCB_TRACK(b)
        t_short.SetNet(net)
        t_short.SetLayer(pcbnew.F_Cu)
        t_short.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10.0), pcbnew.FromMM(10.0)))
        t_short.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(12.0), pcbnew.FromMM(10.0)))
        t_short.SetWidth(pcbnew.FromMM(0.2))
        b.Add(t_short)

        self.assertLess(router_bridge._track_sort_key(t_short), router_bridge._track_sort_key(t_long))

        eco = b.GetLayerID("Edge.Cuts")
        for (ax, ay, bx, by) in ((0, 0, 20, 0), (20, 0, 20, 20), (20, 20, 0, 20), (0, 20, 0, 0)):
            seg = pcbnew.PCB_SHAPE(b)
            seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
            seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(ax), pcbnew.FromMM(ay)))
            seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(bx), pcbnew.FromMM(by)))
            seg.SetLayer(eco)
            b.Add(seg)

        with tempfile.TemporaryDirectory(prefix="det_ir_") as td:
            pcb_p = pathlib.Path(td) / "det.kicad_pcb"
            b.Save(str(pcb_p))
            drc_a = {
                "unconnected_items": [
                    {
                        "items": [
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 5.0, "y": 5.0}},
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 15.0, "y": 5.0}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 2.0, "y": 12.0}},
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 7.0, "y": 12.0}},
                        ]
                    },
                ],
                "violations": [],
            }
            drc_b = {
                "unconnected_items": [
                    {
                        "items": [
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 7.0, "y": 12.0}},
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 2.0, "y": 12.0}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 15.0, "y": 5.0}},
                            {"description": "Pad [SIG_TIE] on F.Cu", "pos": {"x": 5.0, "y": 5.0}},
                        ]
                    },
                ],
                "violations": [],
            }
            with mock.patch.object(router_bridge, "_run_kicad_drc", return_value=drc_a):
                ir_a, _ = router_bridge.export_board_to_ir(pcb_p, include_tasks=True)
            with mock.patch.object(router_bridge, "_run_kicad_drc", return_value=drc_b):
                ir_b, _ = router_bridge.export_board_to_ir(pcb_p, include_tasks=True)
            self.assertEqual(ir_a["tasks"], ir_b["tasks"])

    def test_pour_closure_tier_classification_and_compact_defaults(self) -> None:
        b2 = pcbnew.BOARD()
        self.assertEqual(len(list(b2.GetEnabledLayers().CuStack())), 2)
        is_large_2l, meta_2l = router_bridge._classify_pour_closure_tier(b2, initial_task_count=50)
        self.assertFalse(is_large_2l)
        self.assertEqual(meta_2l["cu_layers"], 2)

        is_large_many_tasks, _ = router_bridge._classify_pour_closure_tier(b2, initial_task_count=201)
        self.assertTrue(is_large_many_tasks)

        lset6 = pcbnew.LSET()
        for lid in (pcbnew.F_Cu, pcbnew.In1_Cu, pcbnew.In2_Cu, pcbnew.In3_Cu, pcbnew.In4_Cu, pcbnew.B_Cu):
            lset6.AddLayer(lid)
        b6 = pcbnew.BOARD()
        b6.SetEnabledLayers(lset6)
        is_large_6l, meta_6l = router_bridge._classify_pour_closure_tier(b6, initial_task_count=10)
        self.assertTrue(is_large_6l)
        self.assertEqual(meta_6l["cu_layers"], 6)

        with tempfile.TemporaryDirectory(prefix="m5_tier_") as td:
            tdp = pathlib.Path(td)
            pcb_path = _build_synthetic_sample_triplet(tdp)
            router_bin = router_bridge.find_router_bin()
            with mock.patch.object(
                router_bridge,
                "_run_kicad_drc",
                return_value={"unconnected_items": [], "violations": []},
            ):
                compact_stats = router_bridge.close_pour_connectivity(
                    pcb_path, router_bin, max_rounds=1, initial_task_count=40
                )
                large_stats = router_bridge.close_pour_connectivity(
                    pcb_path, router_bin, max_rounds=1, initial_task_count=250
                )
            self.assertEqual(compact_stats["budget_tier"], "compact")
            self.assertEqual(large_stats["budget_tier"], "large")
            self.assertEqual(compact_stats["attempt6_subproc_timeouts"], 0)
            self.assertEqual(
                router_bridge._resolve_pour_closure_budgets(False),
                (900.0, 900.0, 120.0),
            )
            self.assertEqual(
                router_bridge._resolve_pour_closure_budgets(True),
                (240.0, 360.0, 30.0),
            )

    def test_desc_layer_hint_en_zh_and_multilayer(self) -> None:
        lmap = {"F.Cu": 0, "In1.Cu": 1, "In2.Cu": 2, "B.Cu": 3}
        self.assertEqual(
            router_bridge._desc_layer_hint("SMD pad 4 of U1 on B.Cu [SIG]", lmap, 0),
            3,
        )
        self.assertEqual(
            router_bridge._desc_layer_hint("B.Cu 上 U1 的焊盘 4 [SIG]", lmap, 0),
            3,
        )
        self.assertIsNone(
            router_bridge._desc_layer_hint("PTH pad 1 on *.Cu [GND]", lmap, 0)
        )
        self.assertIsNone(
            router_bridge._desc_layer_hint("Through hole pad 1 of J1 [GND]", lmap, 0)
        )
        self.assertIsNone(
            router_bridge._desc_layer_hint("Zone [GND] on F.Cu, B.Cu", lmap, 0)
        )
        self.assertIsNone(
            router_bridge._desc_layer_hint("填充区[GND]在 F.Cu 和 B.Cu 上", lmap, 0)
        )
        self.assertEqual(
            router_bridge._desc_layer_hint("Unknown item [SIG]", lmap, 0),
            0,
        )

    def test_s1_export_ir_canonical_subnet_mst_is_invariant_to_drc_anchor_jitter(self) -> None:
        lset4 = pcbnew.LSET()
        for lid in (pcbnew.F_Cu, pcbnew.In1_Cu, pcbnew.In2_Cu, pcbnew.B_Cu):
            lset4.AddLayer(lid)
        b = pcbnew.BOARD()
        b.SetEnabledLayers(lset4)
        eco = b.GetLayerID("Edge.Cuts")
        for (ax, ay, bx, by) in ((0, 0, 30, 0), (30, 0, 30, 30), (30, 30, 0, 30), (0, 30, 0, 0)):
            seg = pcbnew.PCB_SHAPE(b)
            seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
            seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(ax), pcbnew.FromMM(ay)))
            seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(bx), pcbnew.FromMM(by)))
            seg.SetLayer(eco)
            b.Add(seg)

        n_vusb = pcbnew.NETINFO_ITEM(b, "VUSB")
        n_vin = pcbnew.NETINFO_ITEM(b, "VIN")
        n_bus3 = pcbnew.NETINFO_ITEM(b, "BUS3")
        for n in (n_vusb, n_vin, n_bus3):
            b.Add(n)

        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference("U1")
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(10.0), pcbnew.FromMM(10.0)))
        b.Add(fp)

        def _add_smd_pad(num: str, net: Any, x: float, y: float) -> None:
            pad = pcbnew.PAD(fp)
            pad.SetNumber(num)
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.5), pcbnew.FromMM(0.5)))
            pad_ls = pcbnew.LSET()
            pad_ls.AddLayer(pcbnew.F_Cu)
            pad.SetLayerSet(pad_ls)
            pad.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
            pad.SetNet(net)
            fp.Add(pad)

        # 1. VUSB: B.Cu trace (10,10)-(14,10) with vias at both ends + F.Cu pad at (14.5, 11.5)
        _add_smd_pad("1", n_vusb, 14.5, 11.5)
        tr_vusb = pcbnew.PCB_TRACK(b)
        tr_vusb.SetNet(n_vusb)
        tr_vusb.SetLayer(pcbnew.B_Cu)
        tr_vusb.SetWidth(pcbnew.FromMM(0.25))
        tr_vusb.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(10.0), pcbnew.FromMM(10.0)))
        tr_vusb.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(14.0), pcbnew.FromMM(10.0)))
        b.Add(tr_vusb)
        for vx in (10.0, 14.0):
            v = pcbnew.PCB_VIA(b)
            v.SetNet(n_vusb)
            v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
            v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(10.0)))
            v.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(0.5))
            v.SetDrill(pcbnew.FromMM(0.3))
            b.Add(v)

        # 2. VIN: co-located F.Cu trace & via at (5,5), plus F.Cu pad at (5,8)
        _add_smd_pad("2", n_vin, 5.0, 8.0)
        tr_vin = pcbnew.PCB_TRACK(b)
        tr_vin.SetNet(n_vin)
        tr_vin.SetLayer(pcbnew.F_Cu)
        tr_vin.SetWidth(pcbnew.FromMM(0.25))
        tr_vin.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(5.0), pcbnew.FromMM(5.0)))
        tr_vin.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(3.0), pcbnew.FromMM(5.0)))
        b.Add(tr_vin)
        v_vin = pcbnew.PCB_VIA(b)
        v_vin.SetNet(n_vin)
        v_vin.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        v_vin.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(5.0), pcbnew.FromMM(5.0)))
        v_vin.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(0.5))
        v_vin.SetDrill(pcbnew.FromMM(0.3))
        b.Add(v_vin)

        # 3. BUS3: 3 isolated pads (20,5), (22,5), (25,5)
        _add_smd_pad("3", n_bus3, 20.0, 5.0)
        _add_smd_pad("4", n_bus3, 22.0, 5.0)
        _add_smd_pad("5", n_bus3, 25.0, 5.0)

        with tempfile.TemporaryDirectory(prefix="s1_mst_det_") as td:
            pcb_p = pathlib.Path(td) / "s1_det.kicad_pcb"
            b.Save(str(pcb_p))

            drc_a = {
                "unconnected_items": [
                    {
                        "items": [
                            {"description": "Track [VUSB] (B.Cu)", "pos": {"x": 10.0, "y": 10.0}},
                            {"description": "Pad [VUSB] on F.Cu", "pos": {"x": 14.5, "y": 11.5}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Track [VIN] (F.Cu)", "pos": {"x": 5.0, "y": 5.0}},
                            {"description": "Pad [VIN] on F.Cu", "pos": {"x": 5.0, "y": 8.0}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 20.0, "y": 5.0}},
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 22.0, "y": 5.0}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 20.0, "y": 5.0}},
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 25.0, "y": 5.0}},
                        ]
                    },
                ],
                "violations": [],
            }
            drc_b = {
                "unconnected_items": [
                    {
                        "items": [
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 25.0, "y": 5.0}},
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 22.0, "y": 5.0}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Pad [VIN] on F.Cu", "pos": {"x": 5.0, "y": 8.0}},
                            {"description": "Via [VIN] (F.Cu - B.Cu)", "pos": {"x": 5.0, "y": 5.0}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Pad [VUSB] on F.Cu", "pos": {"x": 14.5, "y": 11.5}},
                            {"description": "Via [VUSB] (F.Cu - B.Cu)", "pos": {"x": 14.0, "y": 10.0}},
                        ]
                    },
                    {
                        "items": [
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 22.0, "y": 5.0}},
                            {"description": "Pad [BUS3] on F.Cu", "pos": {"x": 20.0, "y": 5.0}},
                        ]
                    },
                ],
                "violations": [],
            }

            with mock.patch.object(router_bridge, "_run_kicad_drc", return_value=drc_a):
                ir_a, _ = router_bridge.export_board_to_ir(pcb_p, include_tasks=True)
            with mock.patch.object(router_bridge, "_run_kicad_drc", return_value=drc_b):
                ir_b, _ = router_bridge.export_board_to_ir(pcb_p, include_tasks=True)

            self.assertEqual(ir_a["tasks"], ir_b["tasks"])
            by_net = collections.defaultdict(list)
            for t in ir_a["tasks"]:
                by_net[t["net"]].append(t)

            self.assertEqual(len(by_net["VUSB"]), 1)
            vusb_a0 = by_net["VUSB"][0]["anchors_a"][0]
            self.assertAlmostEqual(vusb_a0["pos"]["x"], 14.0, places=3)
            self.assertAlmostEqual(vusb_a0["pos"]["y"], 10.0, places=3)
            self.assertEqual(vusb_a0["layer_mask"], 15)
            self.assertIsNone(vusb_a0["layer_hint"])

            self.assertEqual(len(by_net["VIN"]), 1)
            vin_a0 = by_net["VIN"][0]["anchors_a"][0]
            self.assertAlmostEqual(vin_a0["pos"]["x"], 5.0, places=3)
            self.assertAlmostEqual(vin_a0["pos"]["y"], 5.0, places=3)
            self.assertEqual(vin_a0["layer_mask"], 15)
            self.assertIsNone(vin_a0["layer_hint"])

            self.assertEqual(len(by_net["BUS3"]), 2)
            bus_dists = sorted(
                round(
                    math.hypot(
                        t["anchors_b"][0]["pos"]["x"] - t["anchors_a"][0]["pos"]["x"],
                        t["anchors_b"][0]["pos"]["y"] - t["anchors_a"][0]["pos"]["y"],
                    ),
                    3,
                )
                for t in by_net["BUS3"]
            )
            self.assertEqual(bus_dists, [2.0, 3.0])


if __name__ == "__main__":
    unittest.main()

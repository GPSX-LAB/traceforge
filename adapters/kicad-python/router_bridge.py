#!/usr/bin/env python3
"""Thin KiCad 10 pcbnew adapter for the standalone Rust pcb-router CLI.

Supports:
  - export-ir: Translate a .kicad_pcb (+ rules_spec.yaml / .kicad_pro / .kicad_dru) to JSON IR v1.
  - diagnose:  Read-only stage to /tmp, export IR, run `router-cli diagnose`, write JSON + SVG.
  - route:     Export IR, run `router-cli route`, apply committed tracks/vias (optionally via PcbTransaction + judge_pcb).
"""

from __future__ import annotations

import argparse
import collections
import fnmatch
import json
import math
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

import pcbnew

_THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from router_paths import (  # noqa: E402
    DEFAULT_ROUTER_DEBUG,
    DEFAULT_ROUTER_RELEASE,
    HARDWARE_ROOT_ENV,
    ROUTER_ROOT,
    find_router_bin as _find_router_bin_shared,
    resolve_hardware_root,
)
from staged_board import discretize_arc_to_segments  # noqa: E402

KICAD_CLI = shutil.which("kicad-cli") or "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"


def find_router_bin(explicit: pathlib.Path | None = None) -> pathlib.Path:
    return _find_router_bin_shared(explicit, allow_debug=True)


def _stage_read_only(pcb_path: pathlib.Path, dst_dir: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path | None, pathlib.Path | None]:
    dst_dir.mkdir(parents=True, exist_ok=True)
    pcb_path = pcb_path.resolve()
    tmp_pcb = dst_dir / pcb_path.name
    shutil.copy2(pcb_path, tmp_pcb)
    stem = pcb_path.stem
    src_dir = pcb_path.parent
    pro_dst = None
    dru_dst = None
    for ext in (".kicad_pro", ".kicad_dru"):
        cand = src_dir / f"{stem}{ext}"
        if not cand.exists():
            matches = sorted(src_dir.glob(f"*{ext}"))
            cand = matches[0] if matches else cand
        if cand.exists():
            out = dst_dir / f"{stem}{ext}"
            shutil.copy2(cand, out)
            if ext == ".kicad_pro":
                pro_dst = out
            else:
                dru_dst = out
    for aux in ("fp-lib-table", "libs"):
        s = src_dir / aux
        if s.exists() and not (dst_dir / aux).exists():
            if s.is_dir():
                shutil.copytree(s, dst_dir / aux, symlinks=True)
            else:
                shutil.copy2(s, dst_dir / aux)
    return tmp_pcb, pro_dst, dru_dst


def _run_kicad_drc(pcb_path: pathlib.Path, out_json: pathlib.Path, refill_zones: bool = True) -> dict:
    cmd = [KICAD_CLI, "pcb", "drc", "--severity-all", "--format", "json", "-o", str(out_json)]
    if refill_zones:
        cmd.append("--refill-zones")
    cmd.append(str(pcb_path))
    res = subprocess.run(cmd, capture_output=True, text=True)
    if not out_json.exists():
        raise RuntimeError(f"kicad-cli drc failed (rc={res.returncode}): {res.stderr}\n{res.stdout}")
    return json.loads(out_json.read_text(encoding="utf-8"))


def _point_in_poly(x: float, y: float, poly: list[dict[str, float]]) -> bool:
    if len(poly) < 3:
        return False
    inside = False
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]["x"], poly[i]["y"]
        bx, by = poly[(i + 1) % n]["x"], poly[(i + 1) % n]["y"]
        if (ay > y) != (by > y):
            xi = (bx - ax) * (y - ay) / (by - ay) + ax
            if x < xi:
                inside = not inside
    return inside


def _extract_poly_set(poly_set: Any) -> list[list[dict[str, float]]]:
    polys: list[list[dict[str, float]]] = []
    if poly_set is None:
        return polys
    cnt = poly_set.OutlineCount()
    for oi in range(cnt):
        outline = poly_set.Outline(oi)
        pts: list[dict[str, float]] = []
        for pi in range(outline.PointCount()):
            c = outline.CPoint(pi)
            pts.append({"x": pcbnew.ToMM(c.x), "y": pcbnew.ToMM(c.y)})
        if len(pts) >= 3:
            polys.append(pts)
    return polys


def _poly_area(pts: list[dict[str, float]]) -> float:
    area = 0.0
    n = len(pts)
    for i in range(n):
        j = (i + 1) % n
        area += pts[i]["x"] * pts[j]["y"] - pts[j]["x"] * pts[i]["y"]
    return abs(area) * 0.5


def _load_yaml_or_none(path: pathlib.Path | None) -> dict | None:
    if path is None or not path.exists():
        return None
    try:
        import yaml
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _build_courtyard_map(
    board: pcbnew.BOARD,
    fcu_lid: int,
    kicad_to_logical: dict[int, int] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, int | None]]:
    courtyards: dict[str, dict[str, Any]] = {}
    fp_layers: dict[str, int | None] = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if ref in courtyards and len(list(fp.Pads())) == 0:
            continue
        fp_klid = fp.GetLayer()
        fp_layers[ref] = kicad_to_logical.get(fp_klid) if kicad_to_logical else None
        cb = fp.GetCourtyard(fp_klid).BBox()
        if cb.GetWidth() <= 0 or cb.GetHeight() <= 0:
            cb = fp.GetCourtyard(fcu_lid).BBox()
        if cb.GetWidth() <= 0 or cb.GetHeight() <= 0:
            cb = fp.GetBoundingBox()
        courtyards[ref] = {
            "kind": "rect",
            "min_x": pcbnew.ToMM(cb.GetLeft()),
            "min_y": pcbnew.ToMM(cb.GetTop()),
            "max_x": pcbnew.ToMM(cb.GetRight()),
            "max_y": pcbnew.ToMM(cb.GetBottom()),
        }
    return courtyards, fp_layers


def _tokenize_sexp(text: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == "#":
            while i < n and text[i] != "\n":
                i += 1
        elif ch in "()":
            tokens.append(ch)
            i += 1
        elif ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                elif c == '"':
                    j += 1
                    break
                else:
                    buf.append(c)
                    j += 1
            tokens.append('"' + "".join(buf) + '"')
            i = j
        else:
            j = i
            while j < n and text[j] not in " \t\r\n()\"#":
                j += 1
            tokens.append(text[i:j])
            i = j
    return tokens


def _parse_sexp_list(tokens: list[str], idx: int = 0) -> tuple[list[Any], int]:
    items: list[Any] = []
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "(":
            sub, idx = _parse_sexp_list(tokens, idx + 1)
            items.append(sub)
        elif tok == ")":
            return items, idx + 1
        else:
            if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
                items.append(tok[1:-1])
            else:
                items.append(tok)
            idx += 1
    return items, idx


def _sexp_to_str(node: Any) -> str:
    if isinstance(node, list):
        return "(" + " ".join(_sexp_to_str(x) for x in node) + ")"
    s = str(node)
    if any(c in s for c in " \t\r\n()\"") or s == "":
        return '"' + s.replace('"', '\\"') + '"'
    return s


def _parse_kicad_dru_file(dru_path: pathlib.Path) -> list[dict[str, Any]]:
    text = dru_path.read_text(encoding="utf-8")
    tokens = _tokenize_sexp(text)
    ast, _ = _parse_sexp_list(tokens, 0)
    rules: list[dict[str, Any]] = []
    for node in ast:
        if not isinstance(node, list) or len(node) < 2 or node[0] != "rule":
            continue
        rname = str(node[1])
        layer = ""
        cond = ""
        prio: int | None = None
        constraints: list[str] = []
        for sub in node[2:]:
            if not isinstance(sub, list) or not sub:
                continue
            head = sub[0]
            if head == "layer" and len(sub) >= 2:
                layer = str(sub[1])
            elif head == "condition" and len(sub) >= 2:
                cond = str(sub[1])
            elif head == "priority" and len(sub) >= 2:
                try:
                    prio = int(sub[1])
                except ValueError:
                    pass
            elif head == "constraint":
                constraints.append(_sexp_to_str(sub))
        entry: dict[str, Any] = {
            "name": rname,
            "layer": layer,
            "condition": cond,
            "constraints": constraints,
        }
        if prio is not None:
            entry["priority"] = prio
        rules.append(entry)
    return rules


def _extract_negated_paren_blocks(expr: str) -> tuple[list[str], str]:
    """Extract balanced `!(...)` blocks and return `(negated_blocks, remainder_expr)`."""
    blocks: list[str] = []
    kept: list[str] = []
    i = 0
    n = len(expr)
    while i < n:
        if i + 1 < n and expr[i] == "!" and expr[i + 1] == "(":
            depth = 0
            j = i + 1
            in_q = False
            while j < n:
                ch = expr[j]
                if ch == "'" and (j == 0 or expr[j - 1] != "\\"):
                    in_q = not in_q
                elif not in_q:
                    if ch == "(":
                        depth += 1
                    elif ch == ")":
                        depth -= 1
                        if depth == 0:
                            j += 1
                            break
                j += 1
            blocks.append(expr[i + 2 : max(i + 2, j - 1)])
            i = j
        else:
            kept.append(expr[i])
            i += 1
    return blocks, "".join(kept)


def _strip_paren_groups(expr: str) -> str:
    """Return top-level condition tokens by removing balanced (...) sub-expressions (respecting single quotes)."""
    out: list[str] = []
    depth = 0
    in_q = False
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == "'" and (i == 0 or expr[i - 1] != "\\"):
            in_q = not in_q
            if depth == 0:
                out.append(ch)
        elif not in_q and ch == "(":
            depth += 1
        elif not in_q and ch == ")" and depth > 0:
            depth -= 1
        elif depth == 0:
            out.append(ch)
        i += 1
    return "".join(out)


def _parse_dru_rules_to_spatial(
    dru_rules: list[dict],
    courtyards: dict[str, dict[str, Any]],
    layer_name_to_logical: dict[str, int] | None = None,
) -> tuple[list[dict], float | None]:
    spatial_rules: list[dict] = []
    edge_clr: float | None = None

    for idx, rule in enumerate(dru_rules):
        name = rule.get("name", f"dru_{idx}")
        cond = rule.get("condition", "") or ""
        layer = rule.get("layer", "") or ""
        constraints = rule.get("constraints", []) or []

        parsed_c: dict[str, Any] = {}
        for c in constraints:
            m = re.search(r"\(constraint\s+(\w+)\s+\(min\s+([0-9.]+)mm\)\)", c)
            if not m:
                continue
            ctype, val = m.group(1), float(m.group(2))
            if ctype == "edge_clearance":
                edge_clr = val if edge_clr is None else max(edge_clr, val)
            elif ctype == "clearance":
                parsed_c["min_clearance_mm"] = val
            elif ctype == "track_width":
                parsed_c["min_width_mm"] = val
            elif ctype == "via_diameter":
                parsed_c["via_diameter_mm"] = val
            elif ctype == "hole_size":
                parsed_c["via_drill_mm"] = val
            elif ctype == "hole_clearance":
                parsed_c["min_hole_clearance_mm"] = val
            elif ctype == "hole_to_hole":
                parsed_c["min_hole_to_hole_mm"] = val

        if not parsed_c:
            continue

        # Parse generic condition tokens using balanced `!(...)` extraction
        neg_b_nc = re.findall(r"!B\.hasNetclass\('([^']+)'\)", cond)
        neg_a_nc = re.findall(r"!A\.hasNetclass\('([^']+)'\)", cond)
        pos_a_nc = re.findall(r"(?<!!)A\.hasNetclass\('([^']+)'\)", cond)
        pos_b_nc = re.findall(r"(?<!!)B\.hasNetclass\('([^']+)'\)", cond)
        net_pats = re.findall(r"A\.NetName\s*==\s*'([^']+)'", cond)

        neg_blocks, pos_cond = _extract_negated_paren_blocks(cond)
        neg_ct_refs: list[str] = []
        for blk in neg_blocks:
            neg_ct_refs.extend(re.findall(r"insideCourtyard\('([^']+)'\)", blk))

        neg_a_ct_refs = re.findall(r"!A\.insideCourtyard\('([^']+)'\)", pos_cond)
        neg_b_ct_refs = re.findall(r"!B\.insideCourtyard\('([^']+)'\)", pos_cond)
        neg_ct_refs.extend(neg_b_ct_refs)

        pos_cond_cleaned = re.sub(r"![AB]\.insideCourtyard\('[^']+'\)", "", pos_cond)
        pos_ct_refs = re.findall(r"insideCourtyard\('([^']+)'\)", pos_cond_cleaned)

        top_cond = _strip_paren_groups(pos_cond)
        obj_a: list[str] = []
        obj_b: list[str] = []
        either_objs: list[str] = []
        if "A.Type == 'Track'" in top_cond and "B.Type == 'Track'" in top_cond:
            obj_a = ["track"]
            obj_b = ["track"]
        else:
            if "A.Type == 'Track'" in top_cond:
                obj_a.append("track")
            if "A.Type == 'Via'" in top_cond:
                obj_a.append("via")
            if "B.Type == 'Track'" in top_cond:
                obj_b.append("track")
            if "B.Type == 'Via'" in top_cond:
                obj_b.append("via")

        # Check parenthesized OR expressions like (A.Type == 'Track' || B.Type == 'Track')
        if not obj_a and not obj_b:
            for grp in re.findall(r"\(([^()]*Type\s*==[^()]*)\)", pos_cond):
                has_a = "A.Type" in grp
                has_b = "B.Type" in grp
                kinds: list[str] = []
                for kname in ("Track", "Via", "Pad"):
                    if f"Type == '{kname}'" in grp:
                        kinds.append(kname.lower())
                if has_a and has_b:
                    for k in kinds:
                        if k not in either_objs:
                            either_objs.append(k)
                elif has_a:
                    for k in kinds:
                        if k not in obj_a:
                            obj_a.append(k)

        is_neckdown = (
            "min_clearance_mm" in parsed_c and parsed_c["min_clearance_mm"] <= 0.11 and bool(pos_ct_refs)
        ) or (
            "via_diameter_mm" in parsed_c and parsed_c["via_diameter_mm"] <= 0.36 and bool(pos_ct_refs)
        )
        if is_neckdown:
            parsed_c["neckdown_allowed"] = True

        # Assign priority cleanly by explicit priority or specificity
        if "priority" in rule:
            prio = int(rule["priority"])
        elif "min_clearance_mm" in parsed_c and parsed_c["min_clearance_mm"] >= 0.39 and not pos_ct_refs and not neg_ct_refs:
            prio = 50
        elif is_neckdown:
            prio = 15
        elif "min_width_mm" in parsed_c and neg_a_ct_refs:
            prio = 10
        elif "min_clearance_mm" in parsed_c and parsed_c["min_clearance_mm"] >= 0.25:
            prio = 8
        else:
            prio = 5

        layer_ids: list[int] = []
        if layer and layer not in ("outer", "inner") and layer_name_to_logical and layer in layer_name_to_logical:
            layer_ids = [layer_name_to_logical[layer]]

        rc: dict[str, Any] = {
            "netclasses_a": pos_a_nc,
            "not_netclasses_a": neg_a_nc,
            "netclasses_b": pos_b_nc,
            "not_netclasses_b": neg_b_nc,
            "net_patterns_a": net_pats,
            "exact_net_match": bool(net_pats),
            "object_types_a": obj_a,
            "object_types_b": obj_b,
            "either_object_types": either_objs,
            "layer_ids": layer_ids,
            "outer_layers_only": (layer == "outer"),
            "inner_layers_only": (layer == "inner"),
            "symmetric": True,
        }
        if pos_ct_refs:
            regs = [courtyards[r] for r in dict.fromkeys(pos_ct_refs) if r in courtyards]
            if "B.insideCourtyard" in cond:
                rc["either_in_regions"] = regs
            else:
                rc["regions_a"] = regs
        if neg_ct_refs:
            rc["neither_in_regions"] = [courtyards[r] for r in dict.fromkeys(neg_ct_refs) if r in courtyards]
        if neg_a_ct_refs:
            rc["exclude_regions_a"] = [courtyards[r] for r in dict.fromkeys(neg_a_ct_refs) if r in courtyards]

        spatial_rules.append({
            "name": name,
            "priority": prio,
            "condition": rc,
            "constraint": parsed_c,
        })

    # If a rule sets min_width_mm outside IC courtyards, also allow neckdown inside those excluded courtyards
    for r in list(spatial_rules):
        if r["constraint"].get("min_width_mm", 0.0) >= 0.25 and r["condition"].get("exclude_regions_a"):
            spatial_rules.append({
                "name": f"{r['name']} (Courtyard Neckdown)",
                "priority": 15,
                "condition": {
                    "netclasses_a": r["condition"].get("netclasses_a", []),
                    "object_types_a": r["condition"].get("object_types_a", []),
                    "regions_a": r["condition"]["exclude_regions_a"],
                    "symmetric": True,
                },
                "constraint": {
                    "min_width_mm": 0.105,
                    "neckdown_allowed": True,
                },
            })

    return spatial_rules, edge_clr


def _desc_layer_hint(desc: str, layer_name_to_logical: dict[str, int], default_lid: int) -> int | None:
    if "过孔" in desc or "PTH" in desc or "Via" in desc or "*.Cu" in desc or "through hole" in desc.lower():
        return None
    matched: list[int] = []
    for lname, lid in layer_name_to_logical.items():
        if f"({lname})" in desc or f"{lname} 上" in desc or f"on {lname}" in desc or f"{lname} on" in desc:
            matched.append(lid)
        elif lname in desc and (" 和 " in desc or ", " in desc or " and " in desc):
            matched.append(lid)
    if len(matched) == 1:
        return matched[0]
    if len(matched) > 1:
        return None
    return default_lid


def _anchor_sort_key(px: float, py: float, pm: int) -> tuple[float, float, int, int]:
    return (round(px, 5), round(py, 5), -bin(pm).count("1"), pm)


def _deterministic_layer_hint(layer_mask: int) -> int | None:
    if layer_mask > 0 and (layer_mask & (layer_mask - 1)) == 0:
        return layer_mask.bit_length() - 1
    return None


def _point_dist_to_pad(qx: float, qy: float, pad: dict[str, Any]) -> float:
    px, py = float(pad["pos"]["x"]), float(pad["pos"]["y"])
    hw, hh = float(pad.get("hw", 0.0)), float(pad.get("hh", 0.0))
    ang = math.radians(float(pad.get("rotation_deg", 0.0)))
    dx0, dy0 = qx - px, qy - py
    if abs(ang) > 1e-6:
        ca, sa = math.cos(-ang), math.sin(-ang)
        dx = dx0 * ca - dy0 * sa
        dy = dx0 * sa + dy0 * ca
    else:
        dx, dy = dx0, dy0
    if pad.get("shape") == "circle":
        return max(0.0, math.hypot(dx, dy) - max(hw, hh))
    ox = max(0.0, abs(dx) - hw)
    oy = max(0.0, abs(dy) - hh)
    return math.hypot(ox, oy)


def _segments_intersect_2d(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> bool:
    if max(ax, bx) < min(cx, dx) - 1e-6 or max(cx, dx) < min(ax, bx) - 1e-6:
        return False
    if max(ay, by) < min(cy, dy) - 1e-6 or max(cy, dy) < min(ay, by) - 1e-6:
        return False

    def _cross(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    d1 = _cross(cx, cy, dx, dy, ax, ay)
    d2 = _cross(cx, cy, dx, dy, bx, by)
    d3 = _cross(ax, ay, bx, by, cx, cy)
    d4 = _cross(ax, ay, bx, by, dx, dy)
    return ((d1 > 1e-9 and d2 < -1e-9) or (d1 < -1e-9 and d2 > 1e-9)) and (
        (d3 > 1e-9 and d4 < -1e-9) or (d3 < -1e-9 and d4 > 1e-9)
    )


def _collect_subnet_anchors(
    nn: str,
    seed_pt: tuple[float, float],
    seed_lhint: int | None,
    pads_by_net: list[dict],
    tracks_by_net: list[dict],
    vias_by_net: list[dict],
    all_layer_mask: int,
    limit: int = 24,
) -> list[dict]:
    tol = 0.025
    init_mask = (1 << seed_lhint) if seed_lhint is not None else all_layer_mask
    queue: collections.deque[tuple[float, float, int]] = collections.deque([(seed_pt[0], seed_pt[1], init_mask)])
    seen: list[tuple[float, float, int]] = [(seed_pt[0], seed_pt[1], init_mask)]
    vis_t = [False] * len(tracks_by_net)
    vis_v = [False] * len(vias_by_net)
    vis_p = [False] * len(pads_by_net)

    def close(x1: float, y1: float, x2: float, y2: float) -> bool:
        return abs(x1 - x2) <= tol and abs(y1 - y2) <= tol and math.hypot(x1 - x2, y1 - y2) <= tol

    while queue and len(seen) < 160:
        qx, qy, qmask = queue.popleft()
        for idx, tr in enumerate(tracks_by_net):
            if vis_t[idx]:
                continue
            lm = 1 << tr["layer_id"]
            if not (qmask & lm):
                continue
            ax, ay = tr["start"]["x"], tr["start"]["y"]
            bx, by = tr["end"]["x"], tr["end"]["y"]
            if close(qx, qy, ax, ay) or close(qx, qy, bx, by):
                vis_t[idx] = True
                for ex, ey in ((ax, ay), (bx, by)):
                    pt = (ex, ey, lm)
                    seen.append(pt)
                    queue.append(pt)
        for idx, via in enumerate(vias_by_net):
            if vis_v[idx]:
                continue
            vx, vy = via["pos"]["x"], via["pos"]["y"]
            if close(qx, qy, vx, vy):
                vis_v[idx] = True
                pt = (vx, vy, all_layer_mask)
                seen.append(pt)
                queue.append(pt)
        for idx, pad in enumerate(pads_by_net):
            if vis_p[idx]:
                continue
            pm = pad["layer_mask"]
            px, py = pad["pos"]["x"], pad["pos"]["y"]
            if (qmask & pm) and close(qx, qy, px, py):
                vis_p[idx] = True
                pt = (px, py, pm)
                seen.append(pt)
                queue.append(pt)

    dedup: dict[tuple[int, int, int], tuple[float, float, int]] = {}
    for px, py, pm in sorted(seen, key=lambda t: _anchor_sort_key(t[0], t[1], t[2])):
        k = (int(round(px * 4.0)), int(round(py * 4.0)), pm)
        if k not in dedup:
            dedup[k] = (px, py, pm)
    ordered = sorted(
        dedup.values(),
        key=lambda t: (
            round(math.hypot(t[0] - seed_pt[0], t[1] - seed_pt[1]), 5),
            _anchor_sort_key(t[0], t[1], t[2]),
        ),
    )
    out = []
    for idx, (px, py, pm) in enumerate(ordered[:limit]):
        out.append({
            "pos": {"x": px, "y": py},
            "layer_mask": pm,
            "layer_hint": seed_lhint if idx == 0 else None,
            "is_plane_attached": False,
        })
    return out


def _build_net_copper_components(
    pads: list[dict[str, Any]],
    tracks: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    zone_entries: list[tuple[int, int, list[list[dict[str, float]]]]],
    all_layer_mask: int,
    use_zones: bool = True,
    tol: float = 0.025,
) -> dict[str, Any]:
    np_ = len(pads)
    nv_ = len(vias)
    nt_ = len(tracks)
    zone_polys: list[tuple[int, list[dict[str, float]], tuple[float, float, float, float]]] = []
    if use_zones:
        for zlid, _zprio, polys_v in zone_entries:
            for poly in polys_v:
                if len(poly) >= 3:
                    zone_polys.append((zlid, poly, _poly_bbox_mm(poly)))
    nz_ = len(zone_polys)
    total = np_ + nv_ + nt_ + nz_
    parent = list(range(total))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def unite(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    cell = 0.5
    pad_grid: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
    via_grid: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
    track_grid: dict[tuple[int, int], list[int]] = collections.defaultdict(list)

    def _cell_range(x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
        return (
            math.floor((x0 - tol) / cell),
            math.floor((y0 - tol) / cell),
            math.floor((x1 + tol) / cell),
            math.floor((y1 + tol) / cell),
        )

    for idx, p in enumerate(pads):
        px, py = float(p["pos"]["x"]), float(p["pos"]["y"])
        r = math.hypot(float(p.get("hw", 0.0)), float(p.get("hh", 0.0)))
        cx0, cy0, cx1, cy1 = _cell_range(px - r, py - r, px + r, py + r)
        for gx in range(cx0, cx1 + 1):
            for gy in range(cy0, cy1 + 1):
                pad_grid[(gx, gy)].append(idx)

    for idx, v in enumerate(vias):
        vx, vy = float(v["pos"]["x"]), float(v["pos"]["y"])
        via_grid[(math.floor(vx / cell), math.floor(vy / cell))].append(idx)

    for idx, tr in enumerate(tracks):
        ax, ay = float(tr["start"]["x"]), float(tr["start"]["y"])
        bx, by = float(tr["end"]["x"]), float(tr["end"]["y"])
        cx0, cy0, cx1, cy1 = _cell_range(min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
        for gx in range(cx0, cx1 + 1):
            for gy in range(cy0, cy1 + 1):
                track_grid[(gx, gy)].append(idx)

    # Pad-Pad
    for i, pi in enumerate(pads):
        px, py = float(pi["pos"]["x"]), float(pi["pos"]["y"])
        r = math.hypot(float(pi.get("hw", 0.0)), float(pi.get("hh", 0.0)))
        cx0, cy0, cx1, cy1 = _cell_range(px - r, py - r, px + r, py + r)
        seen_p: set[int] = set()
        for gx in range(cx0, cx1 + 1):
            for gy in range(cy0, cy1 + 1):
                for j in pad_grid.get((gx, gy), ()):
                    if j <= i or j in seen_p:
                        continue
                    seen_p.add(j)
                    pj = pads[j]
                    if (pi["layer_mask"] & pj["layer_mask"]) == 0:
                        continue
                    if (
                        _point_dist_to_pad(px, py, pj) <= tol
                        or _point_dist_to_pad(float(pj["pos"]["x"]), float(pj["pos"]["y"]), pi) <= tol
                    ):
                        unite(i, j)

    vbase = np_
    for i, vi in enumerate(vias):
        vx, vy = float(vi["pos"]["x"]), float(vi["pos"]["y"])
        gx0, gy0 = math.floor(vx / cell), math.floor(vy / cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in via_grid.get((gx0 + dx, gy0 + dy), ()):
                    if j <= i:
                        continue
                    vj = vias[j]
                    if math.hypot(vx - float(vj["pos"]["x"]), vy - float(vj["pos"]["y"])) <= tol:
                        unite(vbase + i, vbase + j)
                for j in pad_grid.get((gx0 + dx, gy0 + dy), ()):
                    if _point_dist_to_pad(vx, vy, pads[j]) <= tol:
                        unite(vbase + i, j)

    tbase = vbase + nv_
    for i, ti in enumerate(tracks):
        ax, ay = float(ti["start"]["x"]), float(ti["start"]["y"])
        bx, by = float(ti["end"]["x"]), float(ti["end"]["y"])
        tmask = 1 << int(ti["layer_id"])
        cx0, cy0, cx1, cy1 = _cell_range(min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
        seen_v: set[int] = set()
        seen_p: set[int] = set()
        seen_t: set[int] = set()
        for gx in range(cx0, cx1 + 1):
            for gy in range(cy0, cy1 + 1):
                for j in via_grid.get((gx, gy), ()):
                    if j in seen_v:
                        continue
                    seen_v.add(j)
                    vj = vias[j]
                    if _pt_seg_dist(float(vj["pos"]["x"]), float(vj["pos"]["y"]), ax, ay, bx, by) <= tol:
                        unite(tbase + i, vbase + j)
                for j in pad_grid.get((gx, gy), ()):
                    if j in seen_p:
                        continue
                    seen_p.add(j)
                    pj = pads[j]
                    if (pj["layer_mask"] & tmask) == 0:
                        continue
                    px, py = float(pj["pos"]["x"]), float(pj["pos"]["y"])
                    vx_s, vy_s = bx - ax, by - ay
                    l2 = vx_s * vx_s + vy_s * vy_s
                    t_cl = 0.0 if l2 <= 1e-12 else max(0.0, min(1.0, ((px - ax) * vx_s + (py - ay) * vy_s) / l2))
                    cx, cy = ax + t_cl * vx_s, ay + t_cl * vy_s
                    if (
                        _point_dist_to_pad(ax, ay, pj) <= tol
                        or _point_dist_to_pad(bx, by, pj) <= tol
                        or _point_dist_to_pad(cx, cy, pj) <= tol
                    ):
                        unite(tbase + i, j)
                for j in track_grid.get((gx, gy), ()):
                    if j <= i or j in seen_t:
                        continue
                    seen_t.add(j)
                    tj = tracks[j]
                    if int(tj["layer_id"]) != int(ti["layer_id"]):
                        continue
                    cx, cy = float(tj["start"]["x"]), float(tj["start"]["y"])
                    dx_, dy_ = float(tj["end"]["x"]), float(tj["end"]["y"])
                    if (
                        _pt_seg_dist(ax, ay, cx, cy, dx_, dy_) <= tol
                        or _pt_seg_dist(bx, by, cx, cy, dx_, dy_) <= tol
                        or _pt_seg_dist(cx, cy, ax, ay, bx, by) <= tol
                        or _pt_seg_dist(dx_, dy_, ax, ay, bx, by) <= tol
                        or _segments_intersect_2d(ax, ay, bx, by, cx, cy, dx_, dy_)
                    ):
                        unite(tbase + i, tbase + j)

    zbase = tbase + nt_
    if use_zones and nz_ > 0:
        for zi, (zlid, poly_v, (zx0, zy0, zx1, zy1)) in enumerate(zone_polys):
            zmask = 1 << zlid
            cx0, cy0, cx1, cy1 = _cell_range(zx0, zy0, zx1, zy1)
            seen_v = set()
            seen_p = set()
            seen_t = set()
            for gx in range(cx0, cx1 + 1):
                for gy in range(cy0, cy1 + 1):
                    for j in via_grid.get((gx, gy), ()):
                        if j in seen_v:
                            continue
                        seen_v.add(j)
                        vx, vy = float(vias[j]["pos"]["x"]), float(vias[j]["pos"]["y"])
                        if zx0 - tol <= vx <= zx1 + tol and zy0 - tol <= vy <= zy1 + tol:
                            if _point_touches_poly(vx, vy, poly_v, tol):
                                unite(zbase + zi, vbase + j)
                    for j in pad_grid.get((gx, gy), ()):
                        if j in seen_p:
                            continue
                        seen_p.add(j)
                        pj = pads[j]
                        if (pj["layer_mask"] & zmask) == 0:
                            continue
                        px, py = float(pj["pos"]["x"]), float(pj["pos"]["y"])
                        if zx0 - tol <= px <= zx1 + tol and zy0 - tol <= py <= zy1 + tol:
                            if _point_touches_poly(px, py, poly_v, tol):
                                unite(zbase + zi, j)
                    for j in track_grid.get((gx, gy), ()):
                        if j in seen_t:
                            continue
                        seen_t.add(j)
                        tj = tracks[j]
                        if int(tj["layer_id"]) != zlid:
                            continue
                        for pt in (tj["start"], tj["end"]):
                            tx, ty = float(pt["x"]), float(pt["y"])
                            if zx0 - tol <= tx <= zx1 + tol and zy0 - tol <= ty <= zy1 + tol:
                                if _point_touches_poly(tx, ty, poly_v, tol):
                                    unite(zbase + zi, tbase + j)
                                    break

    raw_anchors_by_root: dict[int, list[tuple[float, float, int]]] = collections.defaultdict(list)
    zone_sig_by_root: dict[int, tuple[int, float, float, float, float]] = {}

    for idx, p in enumerate(pads):
        r = find(idx)
        raw_anchors_by_root[r].append((float(p["pos"]["x"]), float(p["pos"]["y"]), int(p["layer_mask"])))
    for idx, v in enumerate(vias):
        r = find(vbase + idx)
        raw_anchors_by_root[r].append((float(v["pos"]["x"]), float(v["pos"]["y"]), all_layer_mask))
    for idx, tr in enumerate(tracks):
        r = find(tbase + idx)
        lm = 1 << int(tr["layer_id"])
        raw_anchors_by_root[r].append((float(tr["start"]["x"]), float(tr["start"]["y"]), lm))
        raw_anchors_by_root[r].append((float(tr["end"]["x"]), float(tr["end"]["y"]), lm))
    for zi, (zlid, _poly_v, (zx0, zy0, zx1, zy1)) in enumerate(zone_polys):
        r = find(zbase + zi)
        cand_zsig = (zlid, round(zx0, 5), round(zy0, 5), round(zx1, 5), round(zy1, 5))
        if r not in zone_sig_by_root or cand_zsig < zone_sig_by_root[r]:
            zone_sig_by_root[r] = cand_zsig

    comp_anchors: dict[int, list[tuple[float, float, int]]] = {}
    comp_sigs: dict[int, tuple[Any, ...]] = {}
    all_roots = set(raw_anchors_by_root.keys()) | set(zone_sig_by_root.keys())
    for r in all_roots:
        dedup: dict[tuple[int, int, int], tuple[float, float, int]] = {}
        for px, py, pm in sorted(raw_anchors_by_root.get(r, ()), key=lambda t: _anchor_sort_key(t[0], t[1], t[2])):
            k = (int(round(px * 4.0)), int(round(py * 4.0)), pm)
            if k not in dedup:
                dedup[k] = (px, py, pm)
        anc_list = sorted(dedup.values(), key=lambda t: _anchor_sort_key(t[0], t[1], t[2]))
        comp_anchors[r] = anc_list
        if anc_list:
            comp_sigs[r] = (0, _anchor_sort_key(*anc_list[0]))
        else:
            comp_sigs[r] = (1, zone_sig_by_root[r])

    return {
        "find": find,
        "vbase": vbase,
        "tbase": tbase,
        "zbase": zbase,
        "pads": pads,
        "vias": vias,
        "tracks": tracks,
        "zone_polys": zone_polys,
        "pad_grid": pad_grid,
        "via_grid": via_grid,
        "track_grid": track_grid,
        "cell": cell,
        "all_layer_mask": all_layer_mask,
        "comp_anchors": comp_anchors,
        "comp_sigs": comp_sigs,
    }


def _map_drc_endpoint_to_component(
    x: float,
    y: float,
    lhint: int | None,
    desc: str,
    comp_index: dict[str, Any],
    virtual_comps: dict[tuple[Any, ...], int],
    next_virtual_id: list[int],
) -> int:
    find = comp_index["find"]
    comp_sigs = comp_index["comp_sigs"]
    zone_polys = comp_index["zone_polys"]
    zbase = comp_index["zbase"]
    all_layer_mask = comp_index["all_layer_mask"]

    if ("填充区" in desc or "Zone" in desc) and zone_polys:
        zone_matches: list[tuple[int, int, tuple[Any, ...], int]] = []
        for zi, (zlid, poly_v, (zx0, zy0, zx1, zy1)) in enumerate(zone_polys):
            if zx0 - 0.05 <= x <= zx1 + 0.05 and zy0 - 0.05 <= y <= zy1 + 0.05:
                if _point_touches_poly(x, y, poly_v, 0.05):
                    r = find(zbase + zi)
                    pref = 0 if (lhint is not None and zlid == lhint) else 1
                    zone_matches.append((pref, zlid, comp_sigs[r], r))
        if zone_matches:
            zone_matches.sort()
            return zone_matches[0][3]

    cell = comp_index["cell"]
    gx0, gy0 = math.floor(x / cell), math.floor(y / cell)
    pads = comp_index["pads"]
    vias = comp_index["vias"]
    tracks = comp_index["tracks"]
    vbase = comp_index["vbase"]
    tbase = comp_index["tbase"]
    pad_grid = comp_index["pad_grid"]
    via_grid = comp_index["via_grid"]
    track_grid = comp_index["track_grid"]

    candidates: list[tuple[float, int, int]] = []
    seen_p: set[int] = set()
    seen_v: set[int] = set()
    seen_t: set[int] = set()
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            cell_key = (gx0 + dx, gy0 + dy)
            for j in pad_grid.get(cell_key, ()):
                if j in seen_p:
                    continue
                seen_p.add(j)
                d = _point_dist_to_pad(x, y, pads[j])
                if d <= 0.05:
                    candidates.append((d, int(pads[j]["layer_mask"]), find(j)))
            for j in via_grid.get(cell_key, ()):
                if j in seen_v:
                    continue
                seen_v.add(j)
                d = math.hypot(x - float(vias[j]["pos"]["x"]), y - float(vias[j]["pos"]["y"]))
                if d <= 0.05:
                    candidates.append((d, all_layer_mask, find(vbase + j)))
            for j in track_grid.get(cell_key, ()):
                if j in seen_t:
                    continue
                seen_t.add(j)
                tj = tracks[j]
                d = _pt_seg_dist(
                    x, y,
                    float(tj["start"]["x"]), float(tj["start"]["y"]),
                    float(tj["end"]["x"]), float(tj["end"]["y"]),
                )
                if d <= 0.05:
                    candidates.append((d, 1 << int(tj["layer_id"]), find(tbase + j)))

    if candidates:
        lmask_hint = (1 << lhint) if lhint is not None else all_layer_mask
        tier1 = [(round(d, 5), comp_sigs[r], r) for d, m, r in candidates if d <= 0.025 and (m & lmask_hint) != 0]
        if tier1:
            tier1.sort()
            return tier1[0][2]
        tier2 = [(round(d, 5), comp_sigs[r], r) for d, m, r in candidates if (m & lmask_hint) != 0]
        if tier2:
            tier2.sort()
            return tier2[0][2]
        tier3 = [(round(d, 5), comp_sigs[r], r) for d, _m, r in candidates]
        tier3.sort()
        return tier3[0][2]

    v_lmask = (1 << lhint) if lhint is not None else all_layer_mask
    vkey = ("virtual", round(x, 4), round(y, 4), v_lmask)
    if vkey not in virtual_comps:
        vid = next_virtual_id[0]
        next_virtual_id[0] -= 1
        virtual_comps[vkey] = vid
        comp_index["comp_anchors"][vid] = [(x, y, v_lmask)]
        comp_sigs[vid] = (2, _anchor_sort_key(x, y, v_lmask))
    return virtual_comps[vkey]


def _closest_anchor_pair(
    anc_a: list[tuple[float, float, int]],
    anc_b: list[tuple[float, float, int]],
    grid_cache_b: dict[tuple[int, int], list[tuple[float, float, int]]] | None = None,
) -> tuple[tuple[float, float, int], tuple[float, float, int], float]:
    if len(anc_a) * len(anc_b) <= 4096:
        best_key: tuple[float, tuple[float, float, int, int], tuple[float, float, int, int]] | None = None
        best_res: tuple[tuple[float, float, int], tuple[float, float, int], float] | None = None
        for pa in anc_a:
            ax, ay = pa[0], pa[1]
            ka = _anchor_sort_key(*pa)
            for pb in anc_b:
                d = math.hypot(ax - pb[0], ay - pb[1])
                cand_key = (round(d, 5), ka, _anchor_sort_key(*pb))
                if best_key is None or cand_key < best_key:
                    best_key = cand_key
                    best_res = (pa, pb, d)
        assert best_res is not None
        return best_res

    swapped = False
    small, large = anc_a, anc_b
    if len(small) > len(large):
        small, large = large, small
        swapped = True
        grid_cache_b = None

    cell = 2.0
    if grid_cache_b is None:
        grid_cache_b = collections.defaultdict(list)
        for pb in large:
            grid_cache_b[(math.floor(pb[0] / cell), math.floor(pb[1] / cell))].append(pb)

    best_d = float("inf")
    best_key = None
    best_pair: tuple[tuple[float, float, int], tuple[float, float, int], float] | None = None
    max_ring = 64
    for pa in small:
        ax, ay = pa[0], pa[1]
        ka = _anchor_sort_key(*pa)
        gx0, gy0 = math.floor(ax / cell), math.floor(ay / cell)
        ring = 0
        while ring <= max_ring:
            min_ring_d = 0.0 if ring <= 1 else (ring - 1) * cell
            if min_ring_d > best_d + 1e-4:
                break
            found_any = False
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    if ring > 0 and max(abs(dx), abs(dy)) < ring:
                        continue
                    pts = grid_cache_b.get((gx0 + dx, gy0 + dy))
                    if not pts:
                        continue
                    found_any = True
                    for pb in pts:
                        d = math.hypot(ax - pb[0], ay - pb[1])
                        if d > best_d + 1e-4:
                            continue
                        p1, p2 = (pb, pa) if swapped else (pa, pb)
                        cand_key = (round(d, 5), _anchor_sort_key(*p1), _anchor_sort_key(*p2))
                        if best_key is None or cand_key < best_key:
                            best_key = cand_key
                            best_d = d
                            best_pair = (p1, p2, d)
            if not found_any and ring > 8:
                # Fall back to exact scan against large if cells are sparse/far
                for pb in large:
                    d = math.hypot(ax - pb[0], ay - pb[1])
                    if d > best_d + 1e-4:
                        continue
                    p1, p2 = (pb, pa) if swapped else (pa, pb)
                    cand_key = (round(d, 5), _anchor_sort_key(*p1), _anchor_sort_key(*p2))
                    if best_key is None or cand_key < best_key:
                        best_key = cand_key
                        best_d = d
                        best_pair = (p1, p2, d)
                break
            ring += 1
    assert best_pair is not None
    return best_pair


def _canonicalize_net_unconnected_tasks(
    nn: str,
    raw_edges: list[tuple[float, float, str, float, float, str]],
    pads_net: list[dict[str, Any]],
    tracks_net: list[dict[str, Any]],
    vias_net: list[dict[str, Any]],
    zone_entries_net: list[tuple[int, int, list[list[dict[str, float]]]]],
    layer_name_to_logical: dict[str, int],
    all_layer_mask: int,
    is_pt_plane_attached: Any,
    subnet_touches_plane: Any,
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    def _build_and_map(use_zones: bool) -> tuple[dict[str, Any], list[tuple[int, int, int, int, str, str, float, float, float, float]]]:
        comp_idx = _build_net_copper_components(
            pads_net, tracks_net, vias_net, zone_entries_net, all_layer_mask, use_zones=use_zones
        )
        vcomps: dict[tuple[Any, ...], int] = {}
        next_vid = [-1]
        mapped: list[tuple[int, int, int, int, str, str, float, float, float, float]] = []
        for x0, y0, ds0, x1, y1, ds1 in raw_edges:
            sl0 = _desc_layer_hint(ds0, layer_name_to_logical, 0)
            sl1 = _desc_layer_hint(ds1, layer_name_to_logical, 0)
            c0 = _map_drc_endpoint_to_component(x0, y0, sl0, ds0, comp_idx, vcomps, next_vid)
            c1 = _map_drc_endpoint_to_component(x1, y1, sl1, ds1, comp_idx, vcomps, next_vid)
            mapped.append((c0, c1, sl0, sl1, ds0, ds1, x0, y0, x1, y1))
        return comp_idx, mapped

    comp_idx, mapped_edges = _build_and_map(use_zones=True)
    if any(c0 == c1 for c0, c1, *_ in mapped_edges):
        comp_idx, mapped_edges = _build_and_map(use_zones=False)

    comp_anchors = comp_idx["comp_anchors"]
    comp_sigs = comp_idx["comp_sigs"]
    comp_drc_pts: dict[int, list[tuple[float, float, int]]] = collections.defaultdict(list)
    comp_plane_attached: dict[int, bool] = {}

    def _make_anchor_dicts(pts: list[tuple[float, float, int]], target: tuple[float, float], limit: int = 24) -> list[dict[str, Any]]:
        ordered = sorted(
            pts,
            key=lambda t: (round(math.hypot(t[0] - target[0], t[1] - target[1]), 5), _anchor_sort_key(t[0], t[1], t[2])),
        )
        out: list[dict[str, Any]] = []
        for idx, (px, py, pm) in enumerate(ordered[:limit]):
            out.append({
                "pos": {"x": px, "y": py},
                "layer_mask": pm,
                "layer_hint": _deterministic_layer_hint(pm) if idx == 0 else None,
                "is_plane_attached": False,
            })
        return out

    normal_edges: list[tuple[int, int, Any]] = []
    self_loop_edges: list[tuple[int, int, str, str, float, float, float, float]] = []
    for c0, c1, sl0, sl1, ds0, ds1, x0, y0, x1, y1 in mapped_edges:
        lm0 = (1 << sl0) if sl0 is not None else all_layer_mask
        lm1 = (1 << sl1) if sl1 is not None else all_layer_mask
        comp_drc_pts[c0].append((x0, y0, lm0))
        comp_drc_pts[c1].append((x1, y1, lm1))
        if is_pt_plane_attached(nn, ds0, x0, y0):
            comp_plane_attached[c0] = True
        if is_pt_plane_attached(nn, ds1, x1, y1):
            comp_plane_attached[c1] = True
        if c0 == c1:
            self_loop_edges.append((sl0, sl1, ds0, ds1, x0, y0, x1, y1))
        else:
            normal_edges.append((c0, c1, (sl0, sl1, ds0, ds1, x0, y0, x1, y1)))

    # Ensure every involved component has at least one anchor and finalized plane_attached flag
    for cid in list(comp_drc_pts.keys()):
        if not comp_anchors.get(cid):
            dedup: dict[tuple[int, int, int], tuple[float, float, int]] = {}
            for px, py, pm in sorted(comp_drc_pts[cid], key=lambda t: _anchor_sort_key(t[0], t[1], t[2])):
                k = (int(round(px * 4.0)), int(round(py * 4.0)), pm)
                if k not in dedup:
                    dedup[k] = (px, py, pm)
            comp_anchors[cid] = sorted(dedup.values(), key=lambda t: _anchor_sort_key(t[0], t[1], t[2]))
        if not comp_plane_attached.get(cid, False):
            anc_dicts = [
                {"pos": {"x": px, "y": py}, "layer_mask": pm}
                for px, py, pm in comp_anchors[cid]
            ]
            comp_plane_attached[cid] = bool(subnet_touches_plane(nn, anc_dicts))

    tasks_with_keys: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _emit_task(
        anc_0: list[dict[str, Any]],
        anc_1: list[dict[str, Any]],
        att0: bool,
        att1: bool,
        dist_euclid: float,
    ) -> None:
        if att0 and not att1:
            anc_a, anc_b, allow_pd = anc_1, anc_0, True
        elif att1 and not att0:
            anc_a, anc_b, allow_pd = anc_0, anc_1, True
        else:
            anc_a, anc_b, allow_pd = anc_0, anc_1, False
        if anc_b and allow_pd:
            anc_b[0]["is_plane_attached"] = True
        ax0 = float(anc_a[0]["pos"]["x"]) if anc_a else 0.0
        ay0 = float(anc_a[0]["pos"]["y"]) if anc_a else 0.0
        bx0 = float(anc_b[0]["pos"]["x"]) if anc_b else 0.0
        by0 = float(anc_b[0]["pos"]["y"]) if anc_b else 0.0
        am0 = int(anc_a[0]["layer_mask"]) if anc_a else 0
        bm0 = int(anc_b[0]["layer_mask"]) if anc_b else 0
        sort_key = (
            round(dist_euclid, 5),
            nn,
            round(ax0, 4),
            round(ay0, 4),
            round(bx0, 4),
            round(by0, 4),
            int(allow_pd),
            am0,
            bm0,
        )
        tasks_with_keys.append((
            sort_key,
            {
                "id": "",
                "net": nn,
                "anchors_a": anc_a,
                "anchors_b": anc_b,
                "allow_plane_drop": allow_pd,
                "priority": 1 if allow_pd else 0,
                "decoupling_ref_pins": [],
            },
        ))

    # Cluster components connected by DRC edges (supports multi-cluster forests cleanly)
    if normal_edges:
        cluster_parent: dict[int, int] = {}

        def cfind(u: int) -> int:
            cluster_parent.setdefault(u, u)
            while cluster_parent[u] != u:
                cluster_parent[u] = cluster_parent[cluster_parent[u]]
                u = cluster_parent[u]
            return u

        for c0, c1, _ in normal_edges:
            r0, r1 = cfind(c0), cfind(c1)
            if r0 != r1:
                cluster_parent[r1] = r0

        clusters: dict[int, list[int]] = collections.defaultdict(list)
        for cid in sorted(cluster_parent.keys(), key=lambda c: comp_sigs[c]):
            clusters[cfind(cid)].append(cid)

        grid_caches: dict[int, dict[tuple[int, int], list[tuple[float, float, int]]]] = {}
        for root in sorted(clusters.keys(), key=lambda c: comp_sigs[clusters[c][0]]):
            cids = sorted(clusters[root], key=lambda c: comp_sigs[c])
            k_cnt = len(cids)
            if k_cnt < 2:
                continue
            cand_edges: list[tuple[float, tuple[Any, ...], tuple[Any, ...], int, int, tuple[float, float, int], tuple[float, float, int], float]] = []
            for idx_i in range(k_cnt):
                ci = cids[idx_i]
                ai = comp_anchors[ci]
                for idx_j in range(idx_i + 1, k_cnt):
                    cj = cids[idx_j]
                    aj = comp_anchors[cj]
                    gc_b = None
                    if len(ai) * len(aj) > 4096 and len(aj) >= len(ai):
                        if cj not in grid_caches:
                            gc: dict[tuple[int, int], list[tuple[float, float, int]]] = collections.defaultdict(list)
                            for pb in aj:
                                gc[(math.floor(pb[0] / 2.0), math.floor(pb[1] / 2.0))].append(pb)
                            grid_caches[cj] = gc
                        gc_b = grid_caches[cj]
                    pa, pb, dist = _closest_anchor_pair(ai, aj, grid_cache_b=gc_b)
                    s_i, s_j = comp_sigs[ci], comp_sigs[cj]
                    if s_i <= s_j:
                        u_c, v_c, pu, pv, su, sv = ci, cj, pa, pb, s_i, s_j
                    else:
                        u_c, v_c, pu, pv, su, sv = cj, ci, pb, pa, s_j, s_i
                    cand_edges.append((round(dist, 5), su, sv, u_c, v_c, pu, pv, dist))

            cand_edges.sort(key=lambda e: (e[0], e[1], e[2]))
            mst_parent = {c: c for c in cids}

            def mfind(u: int) -> int:
                while mst_parent[u] != u:
                    mst_parent[u] = mst_parent[mst_parent[u]]
                    u = mst_parent[u]
                return u

            for _rd, su, sv, ci, cj, pa, pb, dist in cand_edges:
                ri, rj = mfind(ci), mfind(cj)
                if ri == rj:
                    continue
                mst_parent[rj] = ri
                att_i = comp_plane_attached.get(ci, False)
                att_j = comp_plane_attached.get(cj, False)
                if not att_i and not att_j or (att_i and att_j):
                    key_i = (round(pa[0], 4), round(pa[1], 4), su)
                    key_j = (round(pb[0], 4), round(pb[1], 4), sv)
                    if key_i > key_j:
                        ci, cj, pa, pb, att_i, att_j = cj, ci, pb, pa, att_j, att_i
                anc_0 = _make_anchor_dicts(comp_anchors[ci], (pa[0], pa[1]))
                anc_1 = _make_anchor_dicts(comp_anchors[cj], (pb[0], pb[1]))
                _emit_task(anc_0, anc_1, att_i, att_j, dist)

    for sl0, sl1, ds0, ds1, x0, y0, x1, y1 in self_loop_edges:
        if (round(x0, 4), round(y0, 4), ds0) > (round(x1, 4), round(y1, 4), ds1):
            sl0, sl1, ds0, ds1, x0, y0, x1, y1 = sl1, sl0, ds1, ds0, x1, y1, x0, y0
        anc_0 = _collect_subnet_anchors(
            nn, (x0, y0), sl0, pads_net, tracks_net, vias_net, all_layer_mask
        )
        anc_1 = _collect_subnet_anchors(
            nn, (x1, y1), sl1, pads_net, tracks_net, vias_net, all_layer_mask
        )
        att0 = is_pt_plane_attached(nn, ds0, x0, y0) or subnet_touches_plane(nn, anc_0)
        att1 = is_pt_plane_attached(nn, ds1, x1, y1) or subnet_touches_plane(nn, anc_1)
        _emit_task(anc_0, anc_1, att0, att1, math.hypot(x1 - x0, y1 - y0))

    return tasks_with_keys


def _std_layer_name(board: pcbnew.BOARD, klid: int) -> str:
    if hasattr(board, "GetStandardLayerName"):
        return str(board.GetStandardLayerName(klid))
    return str(board.GetLayerName(klid))


def extract_net_width_intent(
    board: pcbnew.BOARD,
    pcb_path: pathlib.Path | None = None,
) -> dict[str, float]:
    """Infer per-net wide-trace intent from length-weighted existing traces (ignoring pour nets & explicit classes)."""
    ds = board.GetDesignSettings()
    default_w = pcbnew.ToMM(ds.GetCurrentTrackWidth()) if hasattr(ds, "GetCurrentTrackWidth") else 0.15
    if default_w <= 0.0:
        default_w = 0.15

    explicit_pats: list[str] = []
    pro_cand: pathlib.Path | None = None
    if pcb_path is not None:
        pro_cand = pathlib.Path(pcb_path).with_suffix(".kicad_pro")
    elif hasattr(board, "GetFileName") and board.GetFileName():
        pro_cand = pathlib.Path(board.GetFileName()).with_suffix(".kicad_pro")
    if pro_cand is not None and pro_cand.exists():
        try:
            pro = json.loads(pro_cand.read_text(encoding="utf-8"))
            ns = pro.get("net_settings", {})
            classes = ns.get("classes", [])
            def_nc = next((c for c in classes if c.get("name") == "Default"), classes[-1] if classes else None)
            if def_nc and float(def_nc.get("track_width", 0.0)) > 0.0:
                default_w = float(def_nc["track_width"])
            for pitem in ns.get("netclass_patterns", []):
                if pitem.get("netclass") != "Default" and pitem.get("pattern"):
                    explicit_pats.append(str(pitem["pattern"]))
        except Exception:
            pass

    pour_nets = {
        z.GetNetname()
        for z in list(board.Zones()) + [gz for fp in board.GetFootprints() for gz in fp.Zones()]
        if not z.GetIsRuleArea() and z.GetNetname()
    }

    len_by_net_w: dict[str, dict[float, float]] = collections.defaultdict(lambda: collections.defaultdict(float))
    total_len_by_net: dict[str, float] = collections.defaultdict(float)
    for tr in sorted(board.GetTracks(), key=_track_sort_key):
        ttype = tr.Type()
        if ttype not in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
            continue
        nn = tr.GetNetname()
        if not nn or nn.startswith("unconnected-") or nn in pour_nets:
            continue
        if any(fnmatch.fnmatchcase(nn, pat) for pat in explicit_pats):
            continue
        if ttype == pcbnew.PCB_ARC_T:
            seg_len = pcbnew.ToMM(tr.GetLength())
        else:
            s, e = tr.GetStart(), tr.GetEnd()
            seg_len = math.hypot(pcbnew.ToMM(e.x - s.x), pcbnew.ToMM(e.y - s.y))
        if seg_len <= 1e-6:
            continue
        w = round(pcbnew.ToMM(tr.GetWidth()), 3)
        len_by_net_w[nn][w] += seg_len
        total_len_by_net[nn] += seg_len

    wide_thresh = max(1.5 * default_w, 0.35)
    overrides: dict[str, float] = {}
    for nn, w_map in sorted(len_by_net_w.items()):
        tot = total_len_by_net[nn]
        if tot <= 1e-6:
            continue
        wide_entries = [(w, l) for w, l in w_map.items() if w >= wide_thresh]
        wide_tot = sum(l for _, l in wide_entries)
        if wide_tot >= 5.0 and wide_tot >= 0.30 * tot:
            w_target = round(max(wide_entries, key=lambda kv: (kv[1], kv[0]))[0], 2)
            overrides[nn] = w_target
    return overrides


def _is_ground_net(net_name: str) -> bool:
    u = net_name.strip().lstrip("/").upper()
    if u in {"GND", "AGND", "DGND", "PGND", "GNDA", "GNDD", "GNDP", "GND_ISO", "VSS", "AVSS", "DVSS"}:
        return True
    return u.startswith("GND_") or u.endswith("_GND")


def _extract_board_outline_poly(board: pcbnew.BOARD) -> list[dict[str, float]]:
    """Return the largest closed board outline polygon in mm, or `[]` if unavailable."""
    try:
        ps_outline = pcbnew.SHAPE_POLY_SET()
        if board.GetBoardPolygonOutlines(ps_outline, True):
            polys_out = _extract_poly_set(ps_outline)
            if polys_out:
                return max(polys_out, key=_poly_area)
    except Exception:
        pass
    return []


def _extract_board_outline_and_holes(
    board: pcbnew.BOARD,
) -> tuple[list[dict[str, float]], list[list[dict[str, float]]]]:
    """Return the largest outer board outline polygon and all interior cutout holes (mm)."""
    try:
        ps_outline = pcbnew.SHAPE_POLY_SET()
        if board.GetBoardPolygonOutlines(ps_outline, True):
            polys_out = _extract_poly_set(ps_outline)
            outer = max(polys_out, key=_poly_area) if polys_out else []
            holes: list[list[dict[str, float]]] = []
            for i in range(ps_outline.OutlineCount()):
                for h in range(ps_outline.HoleCount(i)):
                    chain = ps_outline.Hole(i, h)
                    pts = [
                        {"x": pcbnew.ToMM(chain.CPoint(pi).x), "y": pcbnew.ToMM(chain.CPoint(pi).y)}
                        for pi in range(chain.PointCount())
                    ]
                    if len(pts) >= 3:
                        holes.append(pts)
            return outer, holes
    except Exception:
        pass
    return _extract_board_outline_poly(board), []


def _extract_copper_graphics(board: pcbnew.BOARD, kicad_to_logical: dict[int, int]) -> list[dict[str, Any]]:
    """Export board-level copper drawings and custom pad polygons as static copper polygons.

    Footprint graphical items are intentionally NOT exported: some footprints (e.g. SparkFun
    solder jumpers) use copper PCB_SHAPE bridges that intentionally short their own pads.
    """
    out: list[dict[str, Any]] = []

    def _draw_key(d: Any) -> tuple[int, int, float, float, float, float]:
        bb = d.GetBoundingBox()
        return (
            int(d.GetLayer()),
            int(d.Type()),
            pcbnew.ToMM(bb.GetLeft()),
            pcbnew.ToMM(bb.GetTop()),
            pcbnew.ToMM(bb.GetRight()),
            pcbnew.ToMM(bb.GetBottom()),
        )

    def _poly_or_bbox(shape: Any, klid: int) -> list[list[dict[str, float]]]:
        ps = pcbnew.SHAPE_POLY_SET()
        polys: list[list[dict[str, float]]] = []
        try:
            shape.TransformShapeToPolygon(ps, klid, 0, pcbnew.FromMM(0.02), pcbnew.ERROR_OUTSIDE)
            polys = _extract_poly_set(ps)
        except Exception:
            polys = []
        if not polys:
            bb = shape.GetBoundingBox()
            x0, y0 = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop())
            x1, y1 = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom())
            polys = [[{"x": x0, "y": y0}, {"x": x1, "y": y0}, {"x": x1, "y": y1}, {"x": x0, "y": y1}]]
        return polys

    # (a) Board-level drawings on copper layers only
    drawings = sorted(
        (d for d in board.GetDrawings() if d.GetLayer() in kicad_to_logical),
        key=_draw_key,
    )
    for idx, d in enumerate(drawings):
        klid = d.GetLayer()
        lid = kicad_to_logical[klid]
        polys = _poly_or_bbox(d, klid)
        out.append({
            "uuid": f"cg_board_{idx}_{lid}",
            "layer_id": lid,
            "net": "",
            "polygons": [{"vertices": p} for p in polys],
        })

    # (b) Custom-shape pad polygons
    fps = sorted(
        board.GetFootprints(),
        key=lambda fp: (str(fp.GetReference()), pcbnew.ToMM(fp.GetPosition().x), pcbnew.ToMM(fp.GetPosition().y)),
    )
    for fp in fps:
        ref = str(fp.GetReference())
        pads = sorted(
            (p for p in fp.Pads() if p.GetShape() == pcbnew.PAD_SHAPE_CUSTOM),
            key=lambda p: (str(p.GetNumber()), pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y)),
        )
        for p in pads:
            pnet = p.GetNetname()
            is_pth = p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
            for klid in kicad_to_logical:
                if not (is_pth or p.IsOnLayer(klid)):
                    continue
                lid = kicad_to_logical[klid]
                polys = _poly_or_bbox(p, klid)
                out.append({
                    "uuid": f"cg_pad_{ref}_{p.GetNumber()}_{lid}",
                    "layer_id": lid,
                    "net": pnet,
                    "polygons": [{"vertices": poly} for poly in polys],
                })
    return out


def export_board_to_ir(
    pcb_path: pathlib.Path,
    rules_spec_path: pathlib.Path | None = None,
    pro_path: pathlib.Path | None = None,
    dru_path: pathlib.Path | None = None,
    include_tasks: bool = False,
    seed: int = 42,
    max_iterations: int = 40,
    compact_widths: bool = False,
    net_width_overrides: dict[str, float] | None = None,
) -> tuple[dict[str, Any], dict[int, int]]:
    pcb_path = pcb_path.resolve()
    board = pcbnew.LoadBoard(str(pcb_path))

    cu_stack = list(board.GetEnabledLayers().CuStack())
    kicad_to_logical: dict[int, int] = {klid: idx for idx, klid in enumerate(cu_stack)}
    logical_to_kicad: dict[int, int] = {idx: klid for idx, klid in enumerate(cu_stack)}
    layer_name_to_logical: dict[str, int] = {}
    for idx, klid in enumerate(cu_stack):
        layer_name_to_logical[board.GetLayerName(klid)] = idx
        layer_name_to_logical[_std_layer_name(board, klid)] = idx
    fcu_lid = cu_stack[0]
    all_layer_mask = (1 << len(cu_stack)) - 1

    bb_board = board.GetBoardEdgesBoundingBox()
    bx1 = pcbnew.ToMM(bb_board.GetLeft())
    by1 = pcbnew.ToMM(bb_board.GetTop())
    bx2 = pcbnew.ToMM(bb_board.GetRight())
    by2 = pcbnew.ToMM(bb_board.GetBottom())
    board_area = max(1.0, (bx2 - bx1) * (by2 - by1))

    # Extract outline polygon from Edge.Cuts drawings if closed, fallback bbox
    outline_bbox = {"min_x": bx1, "min_y": by1, "max_x": bx2, "max_y": by2}
    outline_poly, outline_holes = _extract_board_outline_and_holes(board)
    copper_graphics_ir = _extract_copper_graphics(board, kicad_to_logical)

    # Count tracks and zones per copper layer to classify roles generically
    tracks_per_klid: dict[int, int] = collections.Counter()
    for tr in sorted(board.GetTracks(), key=_track_sort_key):
        if tr.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
            tracks_per_klid[tr.GetLayer()] += 1

    raw_zones: list[dict] = []
    zones_by_klid: dict[int, list[tuple[str, float, bool]]] = collections.defaultdict(list)
    all_zones = list(board.Zones()) + [z for fp in board.GetFootprints() for z in fp.Zones()]
    for z in all_zones:
        is_rule = bool(z.GetIsRuleArea())
        ko_tracks = bool(z.GetDoNotAllowTracks()) if (is_rule and hasattr(z, "GetDoNotAllowTracks")) else True
        ko_vias = bool(z.GetDoNotAllowVias()) if (is_rule and hasattr(z, "GetDoNotAllowVias")) else True
        if is_rule and not ko_tracks and not ko_vias:
            continue
        klids = [klid for klid in z.GetLayerSet().CuStack() if klid in kicad_to_logical]
        if not klids:
            klid = z.GetLayer()
            if klid in kicad_to_logical:
                klids = [klid]
        if not klids:
            continue
        is_keepout = is_rule
        net = "" if is_keepout else z.GetNetname()
        polys = _extract_poly_set(z.Outline())
        if not polys:
            continue
        area = sum(_poly_area(p) for p in polys)
        for klid in klids:
            lid = kicad_to_logical[klid]
            zones_by_klid[klid].append((net, area, is_keepout))
            raw_zones.append({
                "uuid": f"{z.m_Uuid.AsString()}_{lid}",
                "net": net,
                "layer_id": lid,
                "priority": int(z.GetAssignedPriority()),
                "polygons": [{"vertices": p} for p in polys],
                "clearance_mm": pcbnew.ToMM(z.GetLocalClearance()),
                "is_keepout": is_keepout,
                "keepout_tracks": ko_tracks,
                "keepout_vias": ko_vias,
                "_area": area,
                "_zone_obj": z,
                "_klid": klid,
            })

    spec = _load_yaml_or_none(rules_spec_path)
    spec_layers_by_name = {
        item["name"]: item
        for item in (spec or {}).get("stackup_layers", [])
        if isinstance(item, dict) and "name" in item
    }

    layers_ir: list[dict] = []
    split_plane_lids: set[int] = set()
    for idx, klid in enumerate(cu_stack):
        lname = _std_layer_name(board, klid)
        is_outer = (idx == 0) or (idx == len(cu_stack) - 1)
        zlist = [z for z in zones_by_klid.get(klid, []) if not z[2] and z[0]]
        uniq_znets = {z[0] for z in zlist}
        tot_zarea = sum(z[1] for z in zlist)
        if lname in spec_layers_by_name:
            sl_cfg = spec_layers_by_name[lname]
            role = sl_cfg["role"]
            pref_dir = sl_cfg.get("preferred_dir", "any")
            cost_mult = float(sl_cfg.get("routing_cost_mult", 1.35 if role == "split_power_plane" else 1.0))
            if role == "split_power_plane":
                split_plane_lids.add(idx)
        else:
            pref_dir = "any"
            if is_outer:
                role = "signal"
                cost_mult = 1.0
            elif len(uniq_znets) == 1 and tracks_per_klid.get(klid, 0) == 0 and tot_zarea >= 0.45 * board_area and all(_is_ground_net(n) for n in uniq_znets):
                role = "reference_plane"
                cost_mult = 1.0
            elif len(zlist) > 0:
                role = "split_power_plane"
                split_plane_lids.add(idx)
                cost_mult = 1.6
            else:
                role = "signal"
                cost_mult = 1.0
        layers_ir.append({
            "id": idx,
            "name": lname,
            "role": role,
            "is_outer": is_outer,
            "preferred_dir": pref_dir,
            "routing_cost_mult": cost_mult,
        })

    # On split power planes, emit net-owned keepout zones for smaller islands so foreign signals cannot cross them
    dominant_net_per_split_lid: dict[int, str] = {}
    area_by_lid_net: dict[int, dict[str, float]] = collections.defaultdict(lambda: collections.defaultdict(float))
    for z in raw_zones:
        if not z["is_keepout"] and z["layer_id"] in split_plane_lids and z["net"]:
            area_by_lid_net[z["layer_id"]][z["net"]] += z["_area"]
    for lid, net_areas in area_by_lid_net.items():
        dominant_net_per_split_lid[lid] = max(net_areas.items(), key=lambda kv: kv[1])[0]

    role_by_lid = {lyr["id"]: lyr["role"] for lyr in layers_ir}
    zones_ir: list[dict] = []
    for z in raw_zones:
        polys_ir = z["polygons"]
        z_obj = z.get("_zone_obj")
        klid = z.get("_klid")
        if (
            not z["is_keepout"]
            and z_obj is not None
            and klid is not None
            and hasattr(z_obj, "IsFilled")
            and z_obj.IsFilled()
            and (
                role_by_lid.get(z["layer_id"]) == "signal"
                or (
                    role_by_lid.get(z["layer_id"]) == "split_power_plane"
                    and tracks_per_klid.get(klid, 0) > 0
                )
            )
        ):
            filled_polys = _extract_poly_set(z_obj.GetFilledPolysList(klid))
            if filled_polys:
                polys_ir = [{"vertices": p} for p in filled_polys]
        z_clean = {
            k: v
            for k, v in z.items()
            if k not in ("_area", "_zone_obj", "_klid")
        }
        z_clean["polygons"] = polys_ir
        zones_ir.append(z_clean)
        if not z["is_keepout"] and z["layer_id"] in split_plane_lids and z["net"]:
            if z["net"] != dominant_net_per_split_lid.get(z["layer_id"]):
                zones_ir.append({
                    "uuid": f"{z['uuid']}-island-guard",
                    "net": z["net"],
                    "layer_id": z["layer_id"],
                    "polygons": polys_ir,
                    "clearance_mm": max(0.25, z["clearance_mm"]),
                    "is_keepout": True,
                })

    # Rules & Netclasses: reverse-parse companion .kicad_pro + .kicad_dru as authoritative SSOT,
    # falling back to rules_spec.yaml only when companion files are absent.
    courtyards, fp_layers = _build_courtyard_map(board, fcu_lid, kicad_to_logical)

    netclasses_ir: list[dict] = []
    spatial_rules_ir: list[dict] = []
    edge_clearance_mm = 0.30
    engine_cfg: dict[str, Any] = {
        "coarse_grid_mm": 0.125,
        "fine_grid_mm": 0.05,
        "max_iterations": max_iterations,
    }

    pro_cand = pro_path if (pro_path and pro_path.exists()) else (pcb_path.parent / f"{pcb_path.stem}.kicad_pro")
    dru_cand = dru_path if (dru_path and dru_path.exists()) else (pcb_path.parent / f"{pcb_path.stem}.kicad_dru")

    if pro_cand.exists():
        pro = json.loads(pro_cand.read_text(encoding="utf-8"))
        bs_rules = pro.get("board", {}).get("design_settings", {}).get("rules", {})
        edge_clearance_mm = float(bs_rules.get("min_copper_edge_clearance", 0.30))
        engine_cfg["default_min_track_width_mm"] = float(bs_rules.get("min_track_width", 0.09))
        engine_cfg["default_min_clearance_mm"] = float(bs_rules.get("min_clearance", 0.09))
        engine_cfg["default_min_via_diameter_mm"] = float(bs_rules.get("min_via_diameter", 0.35))
        engine_cfg["default_min_via_drill_mm"] = float(bs_rules.get("min_through_hole_diameter", 0.20))
        engine_cfg["default_min_hole_to_hole_mm"] = float(bs_rules.get("min_hole_to_hole", 0.20))
        engine_cfg["default_min_hole_clearance_mm"] = float(bs_rules.get("min_hole_clearance", 0.20))
        engine_cfg["default_min_via_annular_width_mm"] = float(bs_rules.get("min_via_annular_width", 0.075))

        ns = pro.get("net_settings", {})
        pats_by_cls: dict[str, list[str]] = collections.defaultdict(list)
        for pitem in ns.get("netclass_patterns", []):
            pats_by_cls[pitem["netclass"]].append(pitem["pattern"])
        for nc in ns.get("classes", []):
            netclasses_ir.append({
                "name": nc["name"],
                "priority": int(nc.get("priority", 0)),
                "default_width_mm": float(nc.get("track_width", 0.15)),
                "default_clearance_mm": float(nc.get("clearance", 0.10)),
                "via_diameter_mm": float(nc.get("via_diameter", 0.40)),
                "via_drill_mm": float(nc.get("via_drill", 0.20)),
                "patterns": pats_by_cls.get(nc["name"], []),
            })
    elif spec is not None:
        bs_rules = spec.get("board_setup", {}).get("rules", {})
        edge_clearance_mm = float(bs_rules.get("min_copper_edge_clearance", 0.30))
        engine_cfg["default_min_track_width_mm"] = float(bs_rules.get("min_track_width", 0.09))
        engine_cfg["default_min_clearance_mm"] = float(bs_rules.get("min_clearance", 0.09))
        engine_cfg["default_min_via_diameter_mm"] = float(bs_rules.get("min_via_diameter", 0.35))
        engine_cfg["default_min_via_drill_mm"] = float(bs_rules.get("min_through_hole_diameter", 0.20))
        engine_cfg["default_min_hole_to_hole_mm"] = float(bs_rules.get("min_hole_to_hole", 0.20))
        engine_cfg["default_min_hole_clearance_mm"] = float(bs_rules.get("min_hole_clearance", 0.20))
        engine_cfg["default_min_via_annular_width_mm"] = float(bs_rules.get("min_via_annular_width", 0.075))

        for nc in spec.get("netclasses", []):
            netclasses_ir.append({
                "name": nc["name"],
                "priority": int(nc.get("priority", 0)),
                "default_width_mm": float(nc["track_width"]),
                "default_clearance_mm": float(nc["clearance"]),
                "via_diameter_mm": float(nc["via_diameter"]),
                "via_drill_mm": float(nc["via_drill"]),
                "patterns": list(nc.get("patterns", [])),
            })

    if dru_cand.exists():
        dru_rules = _parse_kicad_dru_file(dru_cand)
        spatial_rules_ir, dru_edge = _parse_dru_rules_to_spatial(
            dru_rules, courtyards, layer_name_to_logical
        )
        if dru_edge is not None:
            edge_clearance_mm = max(edge_clearance_mm, dru_edge)
    elif spec is not None:
        spatial_rules_ir, dru_edge = _parse_dru_rules_to_spatial(
            spec.get("dru_rules", []), courtyards, layer_name_to_logical
        )
        if dru_edge is not None:
            edge_clearance_mm = max(edge_clearance_mm, dru_edge)

    if not netclasses_ir:
        netclasses_ir.append({
            "name": "Default",
            "priority": 2147483647,
            "default_width_mm": 0.15,
            "default_clearance_mm": 0.10,
            "via_diameter_mm": 0.40,
            "via_drill_mm": 0.20,
            "patterns": [],
        })

    # KiCad .kicad_pro often leaves board.design_settings.rules.{min_clearance,min_track_width}=0.0
    # meaning "defer to netclasses". Derive positive floors from netclasses + spatial rules so Grid3D
    # never rasterizes 0.0mm clearances.
    nc_min_w = min((float(nc["default_width_mm"]) for nc in netclasses_ir if float(nc["default_width_mm"]) > 0.0), default=0.127)
    nc_min_clr = min((float(nc["default_clearance_mm"]) for nc in netclasses_ir if float(nc["default_clearance_mm"]) > 0.0), default=0.127)
    nc_min_vd = min((float(nc["via_diameter_mm"]) for nc in netclasses_ir if float(nc["via_diameter_mm"]) > 0.0), default=0.45)
    nc_min_vdr = min((float(nc["via_drill_mm"]) for nc in netclasses_ir if float(nc["via_drill_mm"]) > 0.0), default=0.25)
    sr_min_clr = min(
        (float(sr["constraint"]["min_clearance_mm"]) for sr in spatial_rules_ir if float(sr.get("constraint", {}).get("min_clearance_mm", 0.0)) > 0.0),
        default=nc_min_clr,
    )
    sr_min_vd = min(
        (float(sr["constraint"]["via_diameter_mm"]) for sr in spatial_rules_ir if float(sr.get("constraint", {}).get("via_diameter_mm", 0.0)) > 0.0),
        default=nc_min_vd,
    )
    if float(engine_cfg.get("default_min_track_width_mm", 0.0)) <= 0.0:
        engine_cfg["default_min_track_width_mm"] = nc_min_w
    if float(engine_cfg.get("default_min_clearance_mm", 0.0)) <= 0.0:
        engine_cfg["default_min_clearance_mm"] = min(nc_min_clr, sr_min_clr)
    eff_vd_floor = min(nc_min_vd, sr_min_vd)
    if float(engine_cfg.get("default_min_via_diameter_mm", 0.0)) <= 0.0:
        engine_cfg["default_min_via_diameter_mm"] = eff_vd_floor
    if float(engine_cfg.get("default_min_via_drill_mm", 0.0)) <= 0.0:
        engine_cfg["default_min_via_drill_mm"] = nc_min_vdr

    if compact_widths:
        dru_min_w_by_nc: dict[str, float] = {}
        for sr in spatial_rules_ir:
            mw = float(sr.get("constraint", {}).get("min_width_mm", 0.0))
            if mw > 0.0:
                for nc_name in sr.get("condition", {}).get("netclasses_a", []):
                    dru_min_w_by_nc[nc_name] = max(dru_min_w_by_nc.get(nc_name, 0.0), mw)
        min_tw = float(engine_cfg.get("default_min_track_width_mm", 0.09))
        compact_w = max(min_tw + 0.015, 0.105)
        for nc in netclasses_ir:
            nname = nc["name"]
            if float(nc.get("default_clearance_mm", 0.10)) < 0.25 and not nname.startswith("DIFF_"):
                if nname in dru_min_w_by_nc:
                    nc["default_width_mm"] = min(float(nc["default_width_mm"]), dru_min_w_by_nc[nname] + 0.005)
                else:
                    nc["default_width_mm"] = min(float(nc["default_width_mm"]), compact_w)

    # Footprints & Pads
    footprints_ir: list[dict] = []
    pads_ir: list[dict] = []
    pads_by_net: dict[str, list[dict]] = collections.defaultdict(list)
    fine_pitch_regs: list[dict] = []

    for fp in sorted(board.GetFootprints(), key=_fp_sort_key):
        ref = fp.GetReference()
        fpos = fp.GetPosition()
        fp_pads = sorted(fp.Pads(), key=_pad_sort_key)
        has_pth = any(p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH) for p in fp_pads)
        ref_u = ref.upper()
        is_ic = len(fp_pads) >= 8 and ref_u.startswith(("U", "IC"))
        if len(ref_u) >= 2 and (ref_u[1].isdigit() or ref_u[1] == "_"):
            if ref_u[0] == "C":
                passive_kind = "capacitor"
            elif ref_u[0] == "R":
                passive_kind = "resistor"
            elif ref_u[0] == "L":
                passive_kind = "inductor"
            else:
                passive_kind = "unknown"
        else:
            passive_kind = "unknown"
        movable_passive = (len(fp_pads) == 2) and (ref_u[:1] in ("C", "R", "L")) and not has_pth
        ct_reg = courtyards.get(ref)
        if compact_widths and ct_reg is not None and len(fp_pads) >= 8:
            pts = [(pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y)) for p in fp_pads]
            min_pitch = 999.0
            for i in range(len(pts)):
                for j in range(i + 1, len(pts)):
                    d = math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1])
                    if 0.05 < d < min_pitch:
                        min_pitch = d
            if min_pitch <= 0.66:
                fine_pitch_regs.append(ct_reg)
        footprints_ir.append({
            "ref": ref,
            "pos": {"x": pcbnew.ToMM(fpos.x), "y": pcbnew.ToMM(fpos.y)},
            "rotation_deg": round(float(fp.GetOrientationDegrees()), 4),
            "layer_id": fp_layers.get(ref),
            "courtyard": ct_reg,
            "movable_passive": movable_passive,
            "is_ic": is_ic,
            "passive_kind": passive_kind,
        })

        fp_local_clr = fp.GetLocalClearance() or 0
        for p in fp_pads:
            att = p.GetAttribute()
            is_pth = att in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
            lmask = 0
            for klid, lid in kicad_to_logical.items():
                if is_pth or p.IsOnLayer(klid):
                    lmask |= (1 << lid)
            if lmask == 0 and not is_pth:
                continue
            if lmask == 0:
                lmask = 1
            sz = p.GetSize()
            hw = max(0.01, pcbnew.ToMM(sz.x) * 0.5)
            hh = max(0.01, pcbnew.ToMM(sz.y) * 0.5)
            sh = p.GetShape()
            corner_radius_mm = 0.0
            if sh == pcbnew.PAD_SHAPE_CIRCLE:
                shape_str = "circle"
            elif sh == pcbnew.PAD_SHAPE_OVAL:
                shape_str = "oval"
            elif sh == pcbnew.PAD_SHAPE_ROUNDRECT:
                shape_str = "round_rect"
                corner_radius_mm = min(hw, hh, max(0.0, pcbnew.ToMM(p.GetRoundRectCornerRadius())))
            else:
                shape_str = "rect"
            drill_sz = p.GetDrillSize()
            drill_w_mm = pcbnew.ToMM(drill_sz.x) if is_pth else 0.0
            drill_h_mm = pcbnew.ToMM(drill_sz.y) if is_pth else 0.0
            drill_mm = max(drill_w_mm, drill_h_mm) if is_pth else 0.0
            ppos = p.GetPosition()
            pnet = p.GetNetname()
            pad_local_clr = p.GetLocalClearance() or 0
            eff_local_clr = pad_local_clr if pad_local_clr > 0 else fp_local_clr
            pad_dict: dict[str, Any] = {
                "id": f"{ref}-{p.GetNumber()}",
                "fp_ref": ref,
                "pos": {"x": pcbnew.ToMM(ppos.x), "y": pcbnew.ToMM(ppos.y)},
                "shape": shape_str,
                "hw": hw,
                "hh": hh,
                "corner_radius_mm": corner_radius_mm,
                "rotation_deg": float(p.GetOrientationDegrees()),
                "net": pnet,
                "layer_mask": lmask,
                "is_pth": is_pth,
                "drill_mm": drill_mm,
                "drill_w_mm": drill_w_mm,
                "drill_h_mm": drill_h_mm,
            }
            if eff_local_clr > 0:
                pad_dict["local_clearance_mm"] = pcbnew.ToMM(eff_local_clr)
            pads_ir.append(pad_dict)
            if pnet:
                pads_by_net[pnet].append(pad_dict)

    if compact_widths and fine_pitch_regs:
        min_vd = float(engine_cfg.get("default_min_via_diameter_mm", 0.35))
        min_vdr = float(engine_cfg.get("default_min_via_drill_mm", 0.20))
        spatial_rules_ir.append({
            "name": "Generic Fine-Pitch Via Allowance",
            "priority": 14,
            "condition": {
                "object_types_a": ["via"],
                "regions_a": fine_pitch_regs,
                "symmetric": True,
            },
            "constraint": {
                "via_diameter_mm": max(min_vd, 0.35),
                "via_drill_mm": max(min_vdr, 0.20),
                "neckdown_allowed": True,
            },
        })

    if net_width_overrides:
        def_nc = next((c for c in netclasses_ir if c.get("name") == "Default"), netclasses_ir[-1])
        def_w = float(def_nc.get("default_width_mm", 0.15))
        def_clr = float(def_nc.get("default_clearance_mm", 0.15))
        def_vd = float(def_nc.get("via_diameter_mm", 0.50))
        def_vdr = float(def_nc.get("via_drill_mm", 0.30))
        if int(def_nc.get("priority", 0)) <= 1:
            def_nc["priority"] = max((int(c.get("priority", 0)) for c in netclasses_ir), default=0) + 1000

        pads_by_fp: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for p_ir in pads_ir:
            pads_by_fp[p_ir["fp_ref"]].append(p_ir)

        nets_by_w: dict[float, list[str]] = collections.defaultdict(list)
        for nn, w_val in net_width_overrides.items():
            w_q = round(float(w_val), 2)
            if w_q > def_w + 1e-4:
                nets_by_w[w_q].append(nn)

        for w_q, nlist in sorted(nets_by_w.items()):
            nc_name = f"INFERRED_W_{int(round(w_q * 1000))}UM"
            netclasses_ir.append({
                "name": nc_name,
                "priority": 1,
                "default_width_mm": w_q,
                "default_clearance_mm": def_clr,
                "via_diameter_mm": def_vd,
                "via_drill_mm": def_vdr,
                "patterns": sorted(nlist),
            })
            neck_thresh = w_q + 2.0 * def_clr
            neck_regs: list[dict[str, Any]] = []
            for fp_ref, fp_pads_ir in sorted(pads_by_fp.items()):
                if len(fp_pads_ir) < 4:
                    continue
                ct = courtyards.get(fp_ref)
                if ct is None:
                    continue
                tight_pad_boxes: list[tuple[float, float, float, float]] = []
                tight_indices: set[int] = set()
                for i in range(len(fp_pads_ir)):
                    p1 = fp_pads_ir[i]
                    rad1 = math.radians(p1.get("rotation_deg", 0.0))
                    ex1 = abs(p1["hw"] * math.cos(rad1)) + abs(p1["hh"] * math.sin(rad1))
                    ey1 = abs(p1["hw"] * math.sin(rad1)) + abs(p1["hh"] * math.cos(rad1))
                    for j in range(i + 1, len(fp_pads_ir)):
                        p2 = fp_pads_ir[j]
                        if p1["net"] == p2["net"] or (p1["layer_mask"] & p2["layer_mask"]) == 0:
                            continue
                        if p1.get("is_pth") and p2.get("is_pth"):
                            center_dist = math.hypot(p1["pos"]["x"] - p2["pos"]["x"], p1["pos"]["y"] - p2["pos"]["y"])
                            if center_dist >= 1.80:
                                continue
                        rad2 = math.radians(p2.get("rotation_deg", 0.0))
                        ex2 = abs(p2["hw"] * math.cos(rad2)) + abs(p2["hh"] * math.sin(rad2))
                        ey2 = abs(p2["hw"] * math.sin(rad2)) + abs(p2["hh"] * math.cos(rad2))
                        dx = max(0.0, abs(p1["pos"]["x"] - p2["pos"]["x"]) - (ex1 + ex2))
                        dy = max(0.0, abs(p1["pos"]["y"] - p2["pos"]["y"]) - (ey1 + ey2))
                        if math.hypot(dx, dy) < neck_thresh:
                            tight_indices.add(i)
                            tight_indices.add(j)
                if not tight_indices:
                    continue
                ct_area = (ct["max_x"] - ct["min_x"]) * (ct["max_y"] - ct["min_y"])
                if ct_area <= 150.0 and (board_area <= 0.0 or ct_area <= 0.15 * board_area):
                    neck_regs.append({
                        "kind": "rect",
                        "min_x": round(ct["min_x"] - 0.35, 4),
                        "min_y": round(ct["min_y"] - 0.35, 4),
                        "max_x": round(ct["max_x"] + 0.35, 4),
                        "max_y": round(ct["max_y"] + 0.35, 4),
                    })
                else:
                    for idx_p in sorted(tight_indices):
                        tp = fp_pads_ir[idx_p]
                        rad = math.radians(tp.get("rotation_deg", 0.0))
                        ex = abs(tp["hw"] * math.cos(rad)) + abs(tp["hh"] * math.sin(rad))
                        ey = abs(tp["hw"] * math.sin(rad)) + abs(tp["hh"] * math.cos(rad))
                        px, py = tp["pos"]["x"], tp["pos"]["y"]
                        box = (px - ex - 0.35, py - ey - 0.35, px + ex + 0.35, py + ey + 0.35)
                        tight_pad_boxes.append(box)
                    merged_boxes: list[list[float]] = []
                    for bx0, by0, bx1, by1 in sorted(tight_pad_boxes):
                        merged = False
                        for mb in merged_boxes:
                            if not (bx1 < mb[0] or bx0 > mb[2] or by1 < mb[1] or by0 > mb[3]):
                                mb[0] = min(mb[0], bx0)
                                mb[1] = min(mb[1], by0)
                                mb[2] = max(mb[2], bx1)
                                mb[3] = max(mb[3], by1)
                                merged = True
                                break
                        if not merged:
                            merged_boxes.append([bx0, by0, bx1, by1])
                    for mb in merged_boxes:
                        neck_regs.append({
                            "kind": "rect",
                            "min_x": round(mb[0], 4),
                            "min_y": round(mb[1], 4),
                            "max_x": round(mb[2], 4),
                            "max_y": round(mb[3], 4),
                        })
            if neck_regs:
                spatial_rules_ir.append({
                    "name": f"{nc_name} Fine-Pitch Courtyard Neckdown",
                    "priority": 15,
                    "condition": {
                        "netclasses_a": [nc_name],
                        "object_types_a": ["track"],
                        "regions_a": neck_regs,
                        "symmetric": True,
                    },
                    "constraint": {
                        "min_width_mm": def_w,
                        "neckdown_allowed": True,
                    },
                })

    # Tracks & Vias
    tracks_ir: list[dict] = []
    vias_ir: list[dict] = []
    tracks_by_net: dict[str, list[dict]] = collections.defaultdict(list)
    vias_by_net: dict[str, list[dict]] = collections.defaultdict(list)

    for tr in sorted(board.GetTracks(), key=_track_sort_key):
        nn = tr.GetNetname()
        ttype = tr.Type()
        if ttype == pcbnew.PCB_VIA_T:
            p = tr.GetPosition()
            dia = pcbnew.ToMM(tr.GetWidth(fcu_lid))
            drill = pcbnew.ToMM(tr.GetDrillValue() if hasattr(tr, "GetDrillValue") else tr.GetDrill())
            v_dict = {
                "uuid": tr.m_Uuid.AsString(),
                "pos": {"x": pcbnew.ToMM(p.x), "y": pcbnew.ToMM(p.y)},
                "diameter_mm": dia,
                "drill_mm": min(dia, drill),
                "net": nn,
                "start_layer": None,
                "end_layer": None,
                "locked": bool(tr.IsLocked()),
            }
            vias_ir.append(v_dict)
            if nn:
                vias_by_net[nn].append(v_dict)
        elif ttype == pcbnew.PCB_TRACE_T:
            klid = tr.GetLayer()
            if klid not in kicad_to_logical:
                continue
            s, e = tr.GetStart(), tr.GetEnd()
            t_dict = {
                "uuid": tr.m_Uuid.AsString(),
                "layer_id": kicad_to_logical[klid],
                "start": {"x": pcbnew.ToMM(s.x), "y": pcbnew.ToMM(s.y)},
                "end": {"x": pcbnew.ToMM(e.x), "y": pcbnew.ToMM(e.y)},
                "width_mm": max(0.01, pcbnew.ToMM(tr.GetWidth())),
                "net": nn,
                "locked": bool(tr.IsLocked()),
            }
            tracks_ir.append(t_dict)
            if nn:
                tracks_by_net[nn].append(t_dict)
        elif ttype == pcbnew.PCB_ARC_T:
            klid = tr.GetLayer()
            if klid not in kicad_to_logical:
                continue
            arc_uuid = tr.m_Uuid.AsString()
            lid_log = kicad_to_logical[klid]
            w_mm = max(0.01, pcbnew.ToMM(tr.GetWidth()))
            is_locked = bool(tr.IsLocked())
            for seg_idx, ((ax, ay), (bx, by)) in enumerate(discretize_arc_to_segments(tr)):
                t_dict = {
                    "uuid": f"{arc_uuid}#arc{seg_idx}",
                    "layer_id": lid_log,
                    "start": {"x": ax, "y": ay},
                    "end": {"x": bx, "y": by},
                    "width_mm": w_mm,
                    "net": nn,
                    "locked": is_locked,
                }
                tracks_ir.append(t_dict)
                if nn:
                    tracks_by_net[nn].append(t_dict)

    # Tasks (optional, extracted from KiCad DRC unconnected_items)
    tasks_ir: list[dict] = []
    if include_tasks:
        non_keepout_zones_by_lid: dict[int, list[tuple[str, int, list[list[dict[str, float]]]]]] = collections.defaultdict(list)
        non_keepout_zone_entries_by_net: dict[str, list[tuple[int, int, list[list[dict[str, float]]]]]] = collections.defaultdict(list)
        for z in zones_ir:
            if not z["is_keepout"] and z["net"]:
                polys_v = [p["vertices"] for p in z["polygons"]]
                prio = int(z.get("priority", 0))
                non_keepout_zones_by_lid[z["layer_id"]].append((z["net"], prio, polys_v))
                non_keepout_zone_entries_by_net[z["net"]].append((z["layer_id"], prio, polys_v))
        plane_layer_mask = sum(
            1 << lyr["id"] for lyr in layers_ir if lyr["role"] in ("reference_plane", "split_power_plane")
        )
        drc_net_to_board_net: dict[str, str] = {}
        for bn in (
            set(pads_by_net.keys())
            | set(tracks_by_net.keys())
            | set(vias_by_net.keys())
            | set(non_keepout_zone_entries_by_net.keys())
        ):
            drc_net_to_board_net[bn] = bn
            drc_net_to_board_net[bn.replace("{slash}", "/")] = bn

        with tempfile.TemporaryDirectory(prefix="bridge_drc_") as td:
            tmp_dir = pathlib.Path(td)
            tmp_pcb, _, _ = _stage_read_only(pcb_path, tmp_dir)
            drc = _run_kicad_drc(tmp_pcb, tmp_dir / "drc.json", refill_zones=True)

        def _point_touches_effective_plane(net_name: str, px: float, py: float) -> bool:
            entries = non_keepout_zone_entries_by_net.get(net_name)
            if not entries:
                return False
            for zlid, zprio, zpolys in entries:
                if not any(_point_in_poly(px, py, poly) for poly in zpolys):
                    continue
                occluded = False
                for onet, oprio, opolys in non_keepout_zones_by_lid.get(zlid, ()):
                    if onet != net_name and oprio > zprio:
                        if any(_point_in_poly(px, py, opoly) for opoly in opolys):
                            occluded = True
                            break
                if not occluded:
                    return True
            return False

        def is_pt_plane_attached(net_name: str, desc: str, px: float, py: float) -> bool:
            if "填充区" in desc or "Zone" in desc:
                return True
            if net_name in non_keepout_zone_entries_by_net and ("过孔" in desc or "Via" in desc or "PTH" in desc):
                return _point_touches_effective_plane(net_name, px, py)
            return False

        def _subnet_touches_plane(net_name: str, anchors: list[dict[str, Any]]) -> bool:
            if net_name not in non_keepout_zone_entries_by_net or plane_layer_mask == 0:
                return False
            for anc in anchors:
                if (int(anc.get("layer_mask", 0)) & plane_layer_mask) == 0:
                    continue
                pos = anc.get("pos", {})
                px, py = float(pos.get("x", 0.0)), float(pos.get("y", 0.0))
                if _point_touches_effective_plane(net_name, px, py):
                    return True
            return False

        raw_edges_by_net: dict[str, list[tuple[float, float, str, float, float, str]]] = collections.defaultdict(list)
        for u in drc.get("unconnected_items", []):
            items = u.get("items", [])
            if len(items) < 2:
                continue
            ds0 = items[0].get("description", "")
            ds1 = items[1].get("description", "")
            if "[" not in ds0 or "]" not in ds0:
                continue
            nn = ds0.split("[", 1)[1].split("]", 1)[0]
            nn = drc_net_to_board_net.get(nn, nn)
            if not nn or nn.startswith("unconnected-"):
                continue
            p0, p1 = items[0].get("pos", {}), items[1].get("pos", {})
            x0, y0 = float(p0.get("x", 0.0)), float(p0.get("y", 0.0))
            x1, y1 = float(p1.get("x", 0.0)), float(p1.get("y", 0.0))
            if math.hypot(x1 - x0, y1 - y0) < 0.01:
                continue
            raw_edges_by_net[nn].append((x0, y0, ds0, x1, y1, ds1))

        canonical_tasks: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for nn in sorted(raw_edges_by_net.keys()):
            canonical_tasks.extend(
                _canonicalize_net_unconnected_tasks(
                    nn,
                    raw_edges_by_net[nn],
                    pads_by_net.get(nn, []),
                    tracks_by_net.get(nn, []),
                    vias_by_net.get(nn, []),
                    non_keepout_zone_entries_by_net.get(nn, []),
                    layer_name_to_logical,
                    all_layer_mask,
                    is_pt_plane_attached,
                    _subnet_touches_plane,
                )
            )
        canonical_tasks.sort(key=lambda item: item[0])
        for seq_idx, (_skey, t_dict) in enumerate(canonical_tasks):
            t_dict["id"] = f"task-{seq_idx:04d}"
            tasks_ir.append(t_dict)

    board_outline_ir: dict[str, Any] = {
        "polygon": outline_poly,
        "bbox": outline_bbox,
        "edge_clearance_mm": edge_clearance_mm,
    }
    if outline_holes:
        board_outline_ir["holes"] = [{"vertices": h} for h in outline_holes]

    board_ir = {
        "meta": {
            "schema_version": "1.0",
            "seed": seed,
            "engine_config": engine_cfg,
        },
        "outline": board_outline_ir,
        "layers": layers_ir,
        "netclasses": netclasses_ir,
        "spatial_rules": spatial_rules_ir,
        "zones": zones_ir,
        "footprints": footprints_ir,
        "pads": pads_ir,
        "tracks": tracks_ir,
        "vias": vias_ir,
        "tasks": tasks_ir,
    }
    if copper_graphics_ir:
        board_ir["copper_graphics"] = copper_graphics_ir
    return board_ir, logical_to_kicad


def _detect_reference_planes(
    board: pcbnew.BOARD,
    protected_layers: set[str] | None = None,
    rules_spec_path: pathlib.Path | None = None,
) -> set[str]:
    if protected_layers is not None:
        return set(protected_layers)
    spec = _load_yaml_or_none(rules_spec_path)
    if spec and spec.get("stackup_layers"):
        return {
            item["name"]
            for item in spec["stackup_layers"]
            if isinstance(item, dict) and item.get("role") == "reference_plane" and "name" in item
        }
    cu_stack = list(board.GetEnabledLayers().CuStack())
    bb = board.GetBoardEdgesBoundingBox()
    board_area = max(1.0, pcbnew.ToMM(bb.GetWidth()) * pcbnew.ToMM(bb.GetHeight()))
    tracks_per_klid: dict[int, int] = collections.Counter()
    for tr in sorted(board.GetTracks(), key=_track_sort_key):
        if tr.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
            tracks_per_klid[tr.GetLayer()] += 1
    cu_set = set(cu_stack)
    zones_by_klid: dict[int, list[tuple[str, float]]] = collections.defaultdict(list)
    for z in board.Zones():
        if bool(z.GetIsRuleArea()):
            continue
        net = z.GetNetname()
        polys = _extract_poly_set(z.Outline())
        if not (net and polys):
            continue
        area = sum(_poly_area(p) for p in polys)
        klids = [lid for lid in z.GetLayerSet().CuStack() if lid in cu_set] if hasattr(z, "GetLayerSet") else []
        if not klids and z.GetLayer() in cu_set:
            klids = [z.GetLayer()]
        for klid in klids:
            zones_by_klid[klid].append((net, area))
    refs: set[str] = set()
    for idx, klid in enumerate(cu_stack):
        if idx == 0 or idx == len(cu_stack) - 1:
            continue
        zlist = zones_by_klid.get(klid, [])
        uniq_nets = {z[0] for z in zlist}
        tot_area = sum(z[1] for z in zlist)
        if (
            len(uniq_nets) == 1
            and tracks_per_klid.get(klid, 0) == 0
            and tot_area >= 0.45 * board_area
            and all(_is_ground_net(n) for n in uniq_nets)
        ):
            refs.add(_std_layer_name(board, klid))
    return refs


def apply_route_result(
    pcb_path: pathlib.Path,
    result_json_path: pathlib.Path,
    protected_layers: set[str] | None = None,
    rules_spec_path: pathlib.Path | None = None,
) -> dict[str, int]:
    result = json.loads(result_json_path.read_text(encoding="utf-8"))
    board = pcbnew.LoadBoard(str(pcb_path))
    cu_stack = list(board.GetEnabledLayers().CuStack())
    logical_to_kicad = {idx: klid for idx, klid in enumerate(cu_stack)}
    fcu = cu_stack[0]
    bcu = cu_stack[-1]
    ref_plane_names = _detect_reference_planes(
        board, protected_layers=protected_layers, rules_spec_path=rules_spec_path
    )

    ripped_t = {u.split("#arc", 1)[0] for u in result.get("ripped_track_uuids", [])}
    ripped_v = set(result.get("ripped_via_uuids", []))
    removed = 0
    if ripped_t or ripped_v:
        for item in list(board.GetTracks()):
            uid = item.m_Uuid.AsString()
            if item.Type() == pcbnew.PCB_VIA_T:
                if uid in ripped_v and not item.IsLocked():
                    board.Delete(item)
                    removed += 1
            elif item.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
                if uid in ripped_t and not item.IsLocked():
                    board.Delete(item)
                    removed += 1

    added_tracks = 0
    for tr_ir in result.get("committed_tracks", []):
        klid = logical_to_kicad[int(tr_ir["layer_id"])]
        lname = _std_layer_name(board, klid)
        if lname in ref_plane_names or board.GetLayerName(klid) in ref_plane_names:
            raise RuntimeError(f"Refusing to commit track onto protected reference plane {lname}")
        net_obj = board.FindNet(tr_ir["net"])
        if net_obj is None:
            continue
        tr = pcbnew.PCB_TRACK(board)
        tr.SetLayer(klid)
        tr.SetNet(net_obj)
        tr.SetWidth(pcbnew.FromMM(float(tr_ir["width_mm"])))
        tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(float(tr_ir["start"]["x"])), pcbnew.FromMM(float(tr_ir["start"]["y"]))))
        tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(float(tr_ir["end"]["x"])), pcbnew.FromMM(float(tr_ir["end"]["y"]))))
        if tr_ir.get("locked"):
            tr.SetLocked(True)
        board.Add(tr)
        added_tracks += 1

    added_vias = 0
    for v_ir in result.get("committed_vias", []):
        net_obj = board.FindNet(v_ir["net"])
        if net_obj is None:
            continue
        v = pcbnew.PCB_VIA(board)
        v.SetNet(net_obj)
        v.SetLayerPair(fcu, bcu)
        v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(float(v_ir["pos"]["x"])), pcbnew.FromMM(float(v_ir["pos"]["y"]))))
        v.SetWidth(fcu, pcbnew.FromMM(float(v_ir["diameter_mm"])))
        v.SetDrill(pcbnew.FromMM(float(v_ir["drill_mm"])))
        if v_ir.get("locked"):
            v.SetLocked(True)
        board.Add(v)
        added_vias += 1

    moved_fps = 0
    for mv in result.get("moved_footprints", []):
        fp = board.FindFootprintByReference(mv["ref"])
        if fp is None:
            continue
        need_flip = bool(mv.get("flip", False))
        if not need_flip and "layer_id" in mv and int(mv["layer_id"]) in logical_to_kicad:
            target_klid = logical_to_kicad[int(mv["layer_id"])]
            if target_klid != fp.GetLayer() and target_klid in (fcu, bcu):
                need_flip = True
        if need_flip:
            fp.Flip(fp.GetPosition(), False)
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(float(mv["pos"]["x"])), pcbnew.FromMM(float(mv["pos"]["y"]))))
        fp.SetOrientationDegrees(float(mv["rotation_deg"]))
        moved_fps += 1

    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.BuildConnectivity()
    board.Save(str(pcb_path))
    return {"removed": removed, "added_tracks": added_tracks, "added_vias": added_vias, "moved_footprints": moved_fps}


def _pt_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    l2 = vx * vx + vy * vy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / l2))
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def _poly_bbox_mm(poly: list[dict[str, float]]) -> tuple[float, float, float, float]:
    xs = [p["x"] for p in poly]
    ys = [p["y"] for p in poly]
    return (min(xs), min(ys), max(xs), max(ys))


def _point_touches_poly(px: float, py: float, poly: list[dict[str, float]], tol_mm: float) -> bool:
    if _point_in_poly(px, py, poly):
        return True
    n = len(poly)
    for i in range(n):
        a, b = poly[i], poly[(i + 1) % n]
        if _pt_seg_dist(px, py, a["x"], a["y"], b["x"], b["y"]) <= tol_mm:
            return True
    return False


def _pad_sort_key(p: Any) -> tuple[str, float, float]:
    """Deterministic pad order (number, x, y) independent of board item order."""
    pos = p.GetPosition()
    return (str(p.GetNumber()), pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y))


def _fp_sort_key(fp: Any) -> tuple[str, float, float]:
    pos = fp.GetPosition()
    return (str(fp.GetReference()), pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y))


def _track_sort_key(tr: Any) -> tuple[int, int, float, float, float, float, float, str]:
    """Deterministic track/via/arc order independent of `m_Uuid` and board list order."""
    tt = int(tr.Type())
    lid = int(tr.GetLayer())
    if tt in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
        s, e = tr.GetStart(), tr.GetEnd()
        sx, sy = round(pcbnew.ToMM(s.x), 4), round(pcbnew.ToMM(s.y), 4)
        ex, ey = round(pcbnew.ToMM(e.x), 4), round(pcbnew.ToMM(e.y), 4)
        w = round(pcbnew.ToMM(tr.GetWidth()), 4)
    else:
        p = tr.GetPosition()
        sx, sy = round(pcbnew.ToMM(p.x), 4), round(pcbnew.ToMM(p.y), 4)
        ex, ey = sx, sy
        try:
            w = round(pcbnew.ToMM(tr.GetWidth(lid if lid >= 0 else pcbnew.F_Cu)), 4)
        except Exception:
            w = 0.0
    return (tt, lid, sx, sy, ex, ey, w, str(tr.GetNetname()))


def _zone_sort_key(z: Any) -> tuple[int, str, tuple[float, float, float, float]]:
    """Deterministic zone order (priority, net, outline bbox) instead of `m_Uuid` order."""
    bb = z.Outline().BBox() if z.Outline().OutlineCount() > 0 else None
    if bb is None:
        bbox = (0.0, 0.0, 0.0, 0.0)
    else:
        bbox = (
            pcbnew.ToMM(bb.GetLeft()),
            pcbnew.ToMM(bb.GetTop()),
            pcbnew.ToMM(bb.GetRight()),
            pcbnew.ToMM(bb.GetBottom()),
        )
    return (int(z.GetAssignedPriority()), str(z.GetNetname()) if not z.GetIsRuleArea() else "", bbox)


def _collect_signal_pour_components(
    board: pcbnew.BOARD,
    net_name: str,
) -> dict[str, Any]:
    """Build connectivity components for `net_name` across pads, vias, tracks, and filled zone islands."""
    cu_stack = list(board.GetEnabledLayers().CuStack())
    fcu = cu_stack[0] if cu_stack else pcbnew.F_Cu

    pads: list[dict[str, Any]] = []
    for fp in sorted(board.GetFootprints(), key=_fp_sort_key):
        for p in sorted(fp.Pads(), key=_pad_sort_key):
            if p.GetNetname() != net_name:
                continue
            pos = p.GetPosition()
            sz = p.GetSize()
            is_pth = p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
            klids = {kl for kl in cu_stack if is_pth or p.IsOnLayer(kl)}
            polys = {kl: p.GetEffectivePolygon(kl) for kl in klids}
            hw_mm = 0.5 * pcbnew.ToMM(sz.x)
            hh_mm = 0.5 * pcbnew.ToMM(sz.y)
            pads.append({
                "x": pcbnew.ToMM(pos.x),
                "y": pcbnew.ToMM(pos.y),
                "hw": hw_mm,
                "hh": hh_mm,
                "rb": math.hypot(hw_mm, hh_mm),
                "pos_iu": pos,
                "klids": klids,
                "polys": polys,
                "is_pth": is_pth,
            })

    vias: list[dict[str, Any]] = []
    tracks: list[dict[str, Any]] = []
    for tr in sorted(board.GetTracks(), key=_track_sort_key):
        if tr.GetNetname() != net_name:
            continue
        t = tr.Type()
        if t == pcbnew.PCB_VIA_T:
            pos = tr.GetPosition()
            vr_mm = 0.5 * pcbnew.ToMM(tr.GetWidth(fcu))
            vias.append({
                "x": pcbnew.ToMM(pos.x),
                "y": pcbnew.ToMM(pos.y),
                "r": vr_mm,
                "pos_iu": pos,
                "shape": pcbnew.SHAPE_CIRCLE(pos, pcbnew.FromMM(vr_mm)),
                "klids": set(cu_stack),
            })
        elif t == pcbnew.PCB_TRACE_T:
            s, e = tr.GetStart(), tr.GetEnd()
            ax, ay = pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)
            bx, by = pcbnew.ToMM(e.x), pcbnew.ToMM(e.y)
            hw_t = 0.5 * pcbnew.ToMM(tr.GetWidth())
            tracks.append({
                "ax": ax,
                "ay": ay,
                "bx": bx,
                "by": by,
                "bbox": (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)),
                "hw": hw_t,
                "s_iu": s,
                "e_iu": e,
                "shape": pcbnew.SHAPE_SEGMENT(s, e, tr.GetWidth()),
                "klid": tr.GetLayer(),
            })
        elif t == pcbnew.PCB_ARC_T:
            hw_t = 0.5 * pcbnew.ToMM(tr.GetWidth())
            w_iu = tr.GetWidth()
            klid = tr.GetLayer()
            for (ax, ay), (bx, by) in discretize_arc_to_segments(tr):
                s_iu = pcbnew.VECTOR2I(pcbnew.FromMM(ax), pcbnew.FromMM(ay))
                e_iu = pcbnew.VECTOR2I(pcbnew.FromMM(bx), pcbnew.FromMM(by))
                tracks.append({
                    "ax": ax,
                    "ay": ay,
                    "bx": bx,
                    "by": by,
                    "bbox": (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)),
                    "hw": hw_t,
                    "s_iu": s_iu,
                    "e_iu": e_iu,
                    "shape": pcbnew.SHAPE_SEGMENT(s_iu, e_iu, w_iu),
                    "klid": klid,
                })

    islands: list[dict[str, Any]] = []
    for z in sorted(board.Zones(), key=_zone_sort_key):
        if z.GetIsRuleArea() or z.GetNetname() != net_name or not z.IsFilled():
            continue
        for klid in z.GetLayerSet().CuStack():
            if klid not in cu_stack:
                continue
            ps = z.GetFilledPolysList(klid)
            for oi in range(ps.OutlineCount()):
                sub_ps = ps.Subset(oi, oi + 1)
                if sub_ps.OutlineCount() <= 0:
                    continue
                sub_polys = _extract_poly_set(sub_ps)
                if not sub_polys:
                    continue
                poly = sub_polys[0]
                islands.append({
                    "klid": klid,
                    "oi": oi,
                    "poly": poly,
                    "bbox": _poly_bbox_mm(poly),
                    "area": _poly_area(poly),
                    "ps": sub_ps,
                    "min_width_mm": max(0.127, pcbnew.ToMM(z.GetMinThickness())) if hasattr(z, "GetMinThickness") else 0.15,
                })

    np_, nv_, nt_, ni_ = len(pads), len(vias), len(tracks), len(islands)
    total = np_ + nv_ + nt_ + ni_
    parent = list(range(total))
    tol_iu = pcbnew.FromMM(0.005)

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def unite(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(np_):
        pi = pads[i]
        for j in range(i + 1, np_):
            pj = pads[j]
            shared = pi["klids"] & pj["klids"]
            if not shared:
                continue
            rb = pi["rb"] + pj["rb"] + 0.05
            if abs(pi["x"] - pj["x"]) > rb or abs(pi["y"] - pj["y"]) > rb:
                continue
            if any(pi["polys"][kl].Collide(pj["polys"][kl], tol_iu) for kl in shared):
                unite(i, j)

    vbase = np_
    for i, vi in enumerate(vias):
        vsh = vi["shape"]
        for j, pj in enumerate(pads):
            shared = vi["klids"] & pj["klids"]
            if not shared:
                continue
            rb = vi["r"] + pj["rb"] + 0.05
            if abs(vi["x"] - pj["x"]) > rb or abs(vi["y"] - pj["y"]) > rb:
                continue
            if any(pj["polys"][kl].Collide(vsh, tol_iu) for kl in shared):
                unite(vbase + i, j)
        for j in range(i + 1, nv_):
            vj = vias[j]
            if math.hypot(vi["x"] - vj["x"], vi["y"] - vj["y"]) <= vi["r"] + vj["r"] + 0.02:
                unite(vbase + i, vbase + j)

    tbase = vbase + nv_
    for i, ti in enumerate(tracks):
        klid = ti["klid"]
        tsh = ti["shape"]
        tx0, ty0, tx1, ty1 = ti["bbox"]
        thw = ti["hw"]
        for j, pj in enumerate(pads):
            if klid not in pj["klids"]:
                continue
            rb = pj["rb"] + thw + 0.05
            if pj["x"] + rb < tx0 or pj["x"] - rb > tx1 or pj["y"] + rb < ty0 or pj["y"] - rb > ty1:
                continue
            if pj["polys"][klid].Collide(tsh, tol_iu):
                unite(tbase + i, j)
        for j, vj in enumerate(vias):
            if klid in vj["klids"] and _pt_seg_dist(vj["x"], vj["y"], ti["ax"], ti["ay"], ti["bx"], ti["by"]) <= vj["r"] + thw + 0.02:
                unite(tbase + i, vbase + j)
        for j in range(i + 1, nt_):
            tj = tracks[j]
            if tj["klid"] == klid:
                tol = thw + tj["hw"] + 0.02
                if (
                    _pt_seg_dist(ti["ax"], ti["ay"], tj["ax"], tj["ay"], tj["bx"], tj["by"]) <= tol
                    or _pt_seg_dist(ti["bx"], ti["by"], tj["ax"], tj["ay"], tj["bx"], tj["by"]) <= tol
                    or _pt_seg_dist(tj["ax"], tj["ay"], ti["ax"], ti["ay"], ti["bx"], ti["by"]) <= tol
                    or _pt_seg_dist(tj["bx"], tj["by"], ti["ax"], ti["ay"], ti["bx"], ti["by"]) <= tol
                ):
                    unite(tbase + i, tbase + j)

    ibase = tbase + nt_
    for i, isl in enumerate(islands):
        klid = isl["klid"]
        sub_ps = isl["ps"]
        x0, y0, x1, y1 = isl["bbox"]
        for j, pj in enumerate(pads):
            if klid not in pj["klids"]:
                continue
            r = pj["rb"] + 0.10
            if pj["x"] + r < x0 or pj["x"] - r > x1 or pj["y"] + r < y0 or pj["y"] - r > y1:
                continue
            if sub_ps.Collide(pj["polys"][klid], tol_iu):
                unite(ibase + i, j)
        for j, vj in enumerate(vias):
            if klid not in vj["klids"]:
                continue
            r = vj["r"] + 0.10
            if vj["x"] + r < x0 or vj["x"] - r > x1 or vj["y"] + r < y0 or vj["y"] - r > y1:
                continue
            if sub_ps.Collide(vj["shape"], tol_iu):
                unite(ibase + i, vbase + j)
        for j, tj in enumerate(tracks):
            if tj["klid"] != klid:
                continue
            tx0, ty0, tx1, ty1 = tj["bbox"]
            r = tj["hw"] + 0.10
            if tx1 + r < x0 or tx0 - r > x1 or ty1 + r < y0 or ty0 - r > y1:
                continue
            if sub_ps.Collide(tj["shape"], tol_iu):
                unite(ibase + i, tbase + j)

    comp_scores: dict[int, tuple[int, float]] = collections.defaultdict(lambda: (0, 0.0))
    for i in range(np_):
        c = find(i)
        pc, ar = comp_scores[c]
        comp_scores[c] = (pc + 1, ar)
    for i, isl in enumerate(islands):
        c = find(ibase + i)
        pc, ar = comp_scores[c]
        comp_scores[c] = (pc, ar + isl["area"])

    main_comp = max(comp_scores.items(), key=lambda kv: (kv[1][0], kv[1][1]))[0] if comp_scores else 0
    return {
        "pads": pads,
        "vias": vias,
        "tracks": tracks,
        "islands": islands,
        "find": find,
        "main_comp": main_comp,
        "ibase": ibase,
    }


def _board_via_rules(pcb_path: pathlib.Path, board: pcbnew.BOARD) -> dict[str, float]:
    ds = board.GetDesignSettings()
    via_d = max(0.35, pcbnew.ToMM(ds.GetCurrentViaSize()) if hasattr(ds, "GetCurrentViaSize") else 0.56)
    via_drill = max(0.20, pcbnew.ToMM(ds.GetCurrentViaDrill()) if hasattr(ds, "GetCurrentViaDrill") else 0.30)
    min_via_d = max(0.35, pcbnew.ToMM(getattr(ds, "m_ViasMinSize", 0) or 0))
    min_via_drill = max(0.20, pcbnew.ToMM(getattr(ds, "m_MinThroughHoleDiameter", 0) or 0))
    min_annular = max(0.075, pcbnew.ToMM(getattr(ds, "m_ViasMinAnnulus", 0) or 0))
    clr = max(0.10, pcbnew.ToMM(ds.m_MinClearance))
    h2h = max(0.20, pcbnew.ToMM(getattr(ds, "m_HoleToHoleMin", 0)) or 0.25)
    hole_clr = max(0.20, pcbnew.ToMM(getattr(ds, "m_HoleClearance", 0)) or 0.25)
    edge_clr = max(0.25, pcbnew.ToMM(getattr(ds, "m_CopperEdgeClearance", 0)) or 0.30)
    track_w = max(0.127, pcbnew.ToMM(ds.GetCurrentTrackWidth()) if hasattr(ds, "GetCurrentTrackWidth") else 0.15)
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if pro_path.exists():
        try:
            pro = json.loads(pro_path.read_text(encoding="utf-8"))
            bs = pro.get("board", {}).get("design_settings", {}).get("rules", {})
            edge_clr = max(edge_clr, float(bs.get("min_copper_edge_clearance", edge_clr)))
            h2h = max(h2h, float(bs.get("min_hole_to_hole", h2h)))
            hole_clr = max(hole_clr, float(bs.get("min_hole_clearance", hole_clr)))
            min_via_d = max(min_via_d, float(bs.get("min_via_diameter", min_via_d)))
            min_via_drill = max(min_via_drill, float(bs.get("min_through_hole_diameter", min_via_drill)))
            min_annular = max(min_annular, float(bs.get("min_via_annular_width", min_annular)))
            classes = pro.get("net_settings", {}).get("classes", [])
            def_nc = next((c for c in classes if c.get("name") == "Default"), classes[0] if classes else None)
            if def_nc:
                via_d = max(via_d, float(def_nc.get("via_diameter", via_d)))
                via_drill = max(via_drill, float(def_nc.get("via_drill", via_drill)))
                clr = max(clr, float(def_nc.get("clearance", clr)))
                track_w = max(track_w, float(def_nc.get("track_width", track_w)))
        except Exception:
            pass
    via_drill = max(via_drill, min_via_drill)
    min_annular_via_d = math.ceil((via_drill + 2.0 * min_annular) * 1e6 - 1e-9) / 1e6
    via_d = max(via_d, min_via_d, min_annular_via_d)
    return {
        "via_d": via_d,
        "via_drill": via_drill,
        "clr": clr,
        "h2h": h2h,
        "hole_clr": hole_clr,
        "edge_clr": edge_clr,
        "track_w": track_w,
    }


def _via_candidate_is_clear(
    x: float,
    y: float,
    net_name: str,
    rules: dict[str, float],
    board_bbox: tuple[float, float, float, float],
    foreign_pads: list[tuple[float, float, float, float, float, float, bool, float]],
    foreign_tracks: list[tuple[float, float, float, float, float]],
    all_vias: list[tuple[float, float, float, float, str]],
    keepout_polys: list[list[dict[str, float]]],
    outline_poly: list[dict[str, float]] | None = None,
    same_smd_pads: list[tuple[float, float, float, float, float, float]] | None = None,
    outline_holes: list[list[dict[str, float]]] | None = None,
    copper_graphics: list[tuple[list[dict[str, float]], str]] | None = None,
) -> bool:
    vr = 0.5 * rules["via_d"]
    dr = 0.5 * rules["via_drill"]
    clr = rules["clr"] + 0.03
    hclr = rules["hole_clr"] + 0.03
    h2h = rules["h2h"] + 0.03
    ec = rules["edge_clr"] + 0.03

    bx0, by0, bx1, by1 = board_bbox
    if x - vr < bx0 + ec or x + vr > bx1 - ec or y - vr < by0 + ec or y + vr > by1 - ec:
        return False
    if outline_poly and len(outline_poly) >= 3:
        if not _point_in_poly(x, y, outline_poly):
            return False
        n_edge = len(outline_poly)
        edge_req = vr + ec
        for idx in range(n_edge):
            a = outline_poly[idx]
            b = outline_poly[(idx + 1) % n_edge]
            if _pt_seg_dist(x, y, a["x"], a["y"], b["x"], b["y"]) < edge_req:
                return False
    for h in outline_holes or []:
        if _point_in_poly(x, y, h):
            return False
        n_h = len(h)
        for idx in range(n_h):
            a = h[idx]
            b = h[(idx + 1) % n_h]
            if _pt_seg_dist(x, y, a["x"], a["y"], b["x"], b["y"]) < vr + ec:
                return False
    for cg_poly, cnet in copper_graphics or []:
        if cnet == "" or cnet != net_name:
            if _point_touches_poly(x, y, cg_poly, max(vr + clr, dr + hclr)):
                return False
    for kp in keepout_polys:
        if _point_touches_poly(x, y, kp, vr + 0.03):
            return False
    if same_smd_pads:
        for px, py, hw, hh, cos_a, sin_a in same_smd_pads:
            rx, ry = x - px, y - py
            lx = rx * cos_a + ry * sin_a
            ly = -rx * sin_a + ry * cos_a
            dx = max(0.0, abs(lx) - hw)
            dy = max(0.0, abs(ly) - hh)
            if math.hypot(dx, dy) < dr + 0.03:
                return False
    for fp_item in foreign_pads:
        px, py, hw, hh, cos_a, sin_a, is_pth, p_dr = fp_item[:8]
        p_clr = fp_item[8] if len(fp_item) > 8 else 0.0
        eff_clr = max(clr, p_clr + 0.03)
        rx, ry = x - px, y - py
        lx = rx * cos_a + ry * sin_a
        ly = -rx * sin_a + ry * cos_a
        dx = max(0.0, abs(lx) - hw)
        dy = max(0.0, abs(ly) - hh)
        d_edge = math.hypot(dx, dy)
        if d_edge < vr + eff_clr or d_edge < dr + hclr:
            return False
        if is_pth and p_dr > 0.0 and math.hypot(rx, ry) < dr + p_dr + h2h:
            return False
    for ax, ay, bx, by, tw_half in foreign_tracks:
        d = _pt_seg_dist(x, y, ax, ay, bx, by) - tw_half
        if d < vr + clr or d < dr + hclr:
            return False
    for vx, vy, v_r, v_dr, v_net in all_vias:
        dist = math.hypot(x - vx, y - vy)
        if dist < dr + v_dr + h2h:
            return False
        if v_net != net_name and dist < vr + v_r + clr:
            return False
        if v_net == net_name and dist < 0.05:
            return False
    return True


def _attempt6_rip_point_sets(st_task: dict[str, Any]) -> list[list[tuple[float, float]]]:
    """Select local rip-box anchor sets for Attempt 6.

    For `pour-iso-*`, `anchors_a` is the isolated component and `anchors_b` is the
    already-connected main pour, so only `anchors_a` should be targeted. Short
    two-ended tasks combine both endpoints into one rip box; longer tasks try each end.
    """
    aa_pts = [(float(a["pos"]["x"]), float(a["pos"]["y"])) for a in st_task.get("anchors_a", [])]
    ab_pts = [(float(a["pos"]["x"]), float(a["pos"]["y"])) for a in st_task.get("anchors_b", [])]
    if str(st_task.get("id", "")).startswith("pour-iso-"):
        if aa_pts:
            return [aa_pts]
        return [ab_pts] if ab_pts else []
    if aa_pts and ab_pts:
        ax = sum(p[0] for p in aa_pts) / len(aa_pts)
        ay = sum(p[1] for p in aa_pts) / len(aa_pts)
        bx = sum(p[0] for p in ab_pts) / len(ab_pts)
        by = sum(p[1] for p in ab_pts) / len(ab_pts)
        if math.hypot(ax - bx, ay - by) <= 6.0:
            return [aa_pts + ab_pts]
        return [aa_pts, ab_pts]
    pts = aa_pts or ab_pts
    return [pts] if pts else []


def _apply_attempt6_zone_and_drop_policy(
    rip_ir: dict[str, Any],
    st_task: dict[str, Any],
    has_near: bool,
    rnd: int,
    st_idx: int,
    inner_zone_nets: set[str],
    main_polys_by_net_lid: dict[tuple[str, int], list[dict[str, Any]]],
    rip_role_by_lid: dict[int, str],
) -> None:
    """Inject re-synthesized Attempt-6 task and narrow signal pour zones to main polygons."""
    task_net = st_task.get("net")
    has_outer_main = bool(task_net) and any(
        zn == task_net and p_list for (zn, _zlid), p_list in main_polys_by_net_lid.items()
    )
    if not has_near:
        inj_task = json.loads(json.dumps(st_task))
        task_id = st_task.get("id", "t")
        inj_task["id"] = f"pour-rein-{rnd}-{st_idx}-{task_id}"
        if task_net in inner_zone_nets or has_outer_main:
            inj_task["allow_plane_drop"] = True
        else:
            inj_task["allow_plane_drop"] = False
        rip_ir.setdefault("tasks", []).append(inj_task)

    if str(st_task.get("id", "")).startswith("pour-iso-") and task_net in inner_zone_nets:
        rip_ir["zones"] = [
            z
            for z in rip_ir.get("zones", [])
            if z.get("is_keepout")
            or z.get("net") != task_net
            or rip_role_by_lid.get(z.get("layer_id")) != "signal"
        ]
    elif task_net and task_net not in inner_zone_nets and has_outer_main:
        filtered: list[dict[str, Any]] = []
        for z in rip_ir.get("zones", []):
            if (
                not z.get("is_keepout")
                and z.get("net") == task_net
                and rip_role_by_lid.get(z.get("layer_id")) == "signal"
            ):
                mpolys = main_polys_by_net_lid.get((task_net, z.get("layer_id")), [])
                if mpolys:
                    z_copy = dict(z)
                    z_copy["polygons"] = mpolys
                    filtered.append(z_copy)
            else:
                filtered.append(z)
        rip_ir["zones"] = filtered


def _is_pour_closure_progress(
    before_score: tuple[int, int, int],
    after_score: tuple[int, int, int],
    before_f: int,
    after_f: int,
) -> bool:
    """Return True when DRC does not regress and (non_pour_u, non_zone_u, total_u) strictly decreases."""
    return after_f <= before_f and (after_score[2] == 0 or after_score < before_score)


def _classify_pour_closure_tier(
    board: Any,
    initial_task_count: int | None = None,
) -> tuple[bool, dict[str, int]]:
    cu_layers = len(list(board.GetEnabledLayers().CuStack()))
    pad_count = sum(1 for fp in board.GetFootprints() for _ in fp.Pads())
    track_count = sum(
        1
        for tr in board.GetTracks()
        if tr.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T)
    )
    is_large = (
        cu_layers >= 6
        or (initial_task_count is not None and initial_task_count > 200)
        or (initial_task_count is None and (pad_count > 500 or track_count > 1200))
    )
    return is_large, {
        "cu_layers": cu_layers,
        "pad_count": pad_count,
        "track_count": track_count,
        "initial_task_count": -1 if initial_task_count is None else int(initial_task_count),
    }


def _resolve_pour_closure_budgets(
    is_large_board: bool,
    attempt6_time_budget_s: float | None = None,
    total_time_budget_s: float | None = None,
    subproc_timeout_s: float | None = None,
) -> tuple[float, float, float]:
    resolved_a6_time = (
        (240.0 if is_large_board else 900.0)
        if attempt6_time_budget_s is None
        else float(attempt6_time_budget_s)
    )
    resolved_total_time = (
        (360.0 if is_large_board else 900.0)
        if total_time_budget_s is None
        else float(total_time_budget_s)
    )
    resolved_subproc_timeout = (
        (30.0 if is_large_board else 120.0)
        if subproc_timeout_s is None
        else float(subproc_timeout_s)
    )
    return resolved_a6_time, resolved_total_time, resolved_subproc_timeout


def close_pour_connectivity(
    pcb_path: pathlib.Path,
    router_bin: pathlib.Path,
    max_rounds: int = 12,
    net_width_overrides: dict[str, float] | None = None,
    *,
    attempt6_max_evals: int = 48,
    attempt6_time_budget_s: float | None = None,
    total_time_budget_s: float | None = None,
    subproc_timeout_s: float | None = None,
    initial_task_count: int | None = None,
) -> dict[str, Any]:
    """Close remaining signal-layer copper pour disconnects via cross-layer stitching vias and targeted routing."""
    pcb_path = pcb_path.resolve()
    t_start = time.monotonic()
    init_board = pcbnew.LoadBoard(str(pcb_path))
    is_large_board, _tier_meta = _classify_pour_closure_tier(
        init_board, initial_task_count=initial_task_count
    )
    resolved_a6_time, resolved_total_time, resolved_subproc_timeout = _resolve_pour_closure_budgets(
        is_large_board,
        attempt6_time_budget_s=attempt6_time_budget_s,
        total_time_budget_s=total_time_budget_s,
        subproc_timeout_s=subproc_timeout_s,
    )
    stitched_vias = 0
    routed_tracks = 0
    routed_vias = 0
    rounds_run = 0
    remaining_unconnected = 0
    attempt6_evals_used = 0
    attempt6_elapsed_s = 0.0
    attempt6_budget_hit = False
    attempt6_subproc_timeouts = 0
    total_budget_hit = False

    with tempfile.TemporaryDirectory(prefix="pour_close_") as td:
        tdp = pathlib.Path(td)
        for rnd in range(1, max_rounds + 1):
            eff_outer_budget = (
                min(resolved_total_time, 150.0)
                if (is_large_board and remaining_unconnected > 12)
                else resolved_total_time
            )
            if (time.monotonic() - t_start) >= eff_outer_budget:
                total_budget_hit = True
                break
            rounds_run = rnd
            chk_pcb, _, _ = _stage_read_only(pcb_path, tdp / f"chk_{rnd}")
            drc = _run_kicad_drc(chk_pcb, tdp / f"drc_{rnd}.json", refill_zones=True)
            unconn_items = drc.get("unconnected_items", [])
            remaining_unconnected = len(unconn_items)
            if remaining_unconnected == 0:
                break
            before_u, before_f, _ = _drc_counts(drc)

            board = pcbnew.LoadBoard(str(pcb_path))
            cu_stack = list(board.GetEnabledLayers().CuStack())
            fcu = cu_stack[0] if cu_stack else pcbnew.F_Cu
            bcu = cu_stack[-1] if cu_stack else pcbnew.B_Cu
            rules = _board_via_rules(pcb_path, board)
            bb = board.GetBoardEdgesBoundingBox()
            board_bbox = (pcbnew.ToMM(bb.GetX()), pcbnew.ToMM(bb.GetY()), pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom()))
            outline_poly = _extract_board_outline_poly(board)
            _, outline_holes = _extract_board_outline_and_holes(board)
            cg_kicad_to_logical = {klid: idx for idx, klid in enumerate(cu_stack)}
            copper_graphics: list[tuple[list[dict[str, float]], str]] = [
                (poly, str(cg.get("net", "")))
                for cg in _extract_copper_graphics(board, cg_kicad_to_logical)
                for poly in [pv["vertices"] for pv in cg.get("polygons", [])]
            ]

            unconn_nets: set[str] = set()
            for u in unconn_items:
                for it in u.get("items", []):
                    ds = it.get("description", "")
                    if "[" in ds and "]" in ds:
                        nn = ds.split("[", 1)[1].split("]", 1)[0]
                        if nn and not nn.startswith("unconnected-"):
                            unconn_nets.add(nn.replace("{slash}", "/"))
                            unconn_nets.add(nn)

            zone_nets = {z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea() and z.GetNetname()}
            target_nets = sorted(unconn_nets & zone_nets)

            round_stitched = 0
            if target_nets and len(cu_stack) >= 2:
                keepout_polys = [
                    p
                    for z in sorted(
                        [z for z in board.Zones()] + [gz for fp in board.GetFootprints() for gz in fp.Zones()],
                        key=_zone_sort_key,
                    )
                    if z.GetIsRuleArea()
                    and (bool(z.GetDoNotAllowVias()) if hasattr(z, "GetDoNotAllowVias") else True)
                    for p in _extract_poly_set(z.Outline())
                ]
                all_vias_list: list[tuple[float, float, float, float, str]] = []
                for tr in sorted(board.GetTracks(), key=_track_sort_key):
                    if tr.Type() == pcbnew.PCB_VIA_T:
                        vp = tr.GetPosition()
                        dr = pcbnew.ToMM(tr.GetDrillValue() if hasattr(tr, "GetDrillValue") else tr.GetDrill())
                        all_vias_list.append((pcbnew.ToMM(vp.x), pcbnew.ToMM(vp.y), 0.5 * pcbnew.ToMM(tr.GetWidth(fcu)), 0.5 * dr, tr.GetNetname()))

                for nn in target_nets:
                    net_obj = board.FindNet(nn)
                    if net_obj is None:
                        continue
                    comp = _collect_signal_pour_components(board, nn)
                    islands = comp["islands"]
                    find = comp["find"]
                    main_comp = comp["main_comp"]
                    ibase = comp["ibase"]
                    if not islands:
                        continue

                    main_islands = [isl for idx, isl in enumerate(islands) if find(ibase + idx) == main_comp]
                    iso_islands = [isl for idx, isl in enumerate(islands) if find(ibase + idx) != main_comp]
                    if not main_islands or not iso_islands:
                        continue

                    foreign_pads = [
                        (
                            pcbnew.ToMM(p.GetPosition().x),
                            pcbnew.ToMM(p.GetPosition().y),
                            0.5 * pcbnew.ToMM(p.GetSize().x),
                            0.5 * pcbnew.ToMM(p.GetSize().y),
                            math.cos(math.radians(float(p.GetOrientationDegrees()))),
                            math.sin(math.radians(float(p.GetOrientationDegrees()))),
                            p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH),
                            0.5 * pcbnew.ToMM(max(p.GetDrillSize().x, p.GetDrillSize().y)) if p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH) else 0.0,
                            max(pcbnew.ToMM(p.GetLocalClearance() or 0), pcbnew.ToMM(fp.GetLocalClearance() or 0)),
                        )
                        for fp in sorted(board.GetFootprints(), key=_fp_sort_key)
                        for p in sorted(fp.Pads(), key=_pad_sort_key)
                        if p.GetNetname() != nn
                    ]
                    same_smd_pads = [
                        (
                            pcbnew.ToMM(p.GetPosition().x),
                            pcbnew.ToMM(p.GetPosition().y),
                            0.5 * pcbnew.ToMM(p.GetSize().x),
                            0.5 * pcbnew.ToMM(p.GetSize().y),
                            math.cos(math.radians(float(p.GetOrientationDegrees()))),
                            math.sin(math.radians(float(p.GetOrientationDegrees()))),
                        )
                        for fp in sorted(board.GetFootprints(), key=_fp_sort_key)
                        for p in sorted(fp.Pads(), key=_pad_sort_key)
                        if p.GetNetname() == nn
                        and p.GetAttribute() not in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
                    ]
                    foreign_tracks: list[tuple[float, float, float, float, float]] = []
                    for tr in sorted(board.GetTracks(), key=_track_sort_key):
                        if tr.GetNetname() == nn:
                            continue
                        tt = tr.Type()
                        if tt == pcbnew.PCB_TRACE_T:
                            foreign_tracks.append((
                                pcbnew.ToMM(tr.GetStart().x),
                                pcbnew.ToMM(tr.GetStart().y),
                                pcbnew.ToMM(tr.GetEnd().x),
                                pcbnew.ToMM(tr.GetEnd().y),
                                0.5 * pcbnew.ToMM(tr.GetWidth()),
                            ))
                        elif tt == pcbnew.PCB_ARC_T:
                            hw_f = 0.5 * pcbnew.ToMM(tr.GetWidth())
                            for (ax, ay), (bx, by) in discretize_arc_to_segments(tr):
                                foreign_tracks.append((ax, ay, bx, by, hw_f))

                    iso_sorted = sorted(
                        iso_islands,
                        key=lambda x: (-round(x["area"], 6), int(x["klid"]), tuple(round(v, 4) for v in x["bbox"])),
                    )
                    stitched_iso_ids: set[int] = set()
                    for i_idx, isl in enumerate(iso_sorted):
                        if i_idx in stitched_iso_ids:
                            continue
                        ix0, iy0, ix1, iy1 = isl["bbox"]
                        other_ov_ids = [
                            j_idx
                            for j_idx, o_isl in enumerate(iso_sorted)
                            if j_idx != i_idx
                            and j_idx not in stitched_iso_ids
                            and o_isl["klid"] != isl["klid"]
                            and min(ix1, o_isl["bbox"][2]) > max(ix0, o_isl["bbox"][0]) + 0.05
                            and min(iy1, o_isl["bbox"][3]) > max(iy0, o_isl["bbox"][1]) + 0.05
                        ]
                        max_co_target = len(other_ov_ids)
                        best_pt: tuple[float, float] | None = None
                        best_score: tuple[int, float] = (-1, -math.inf)
                        best_hits: list[int] = []
                        smd_passes = (
                            [same_smd_pads, None]
                            if (same_smd_pads and rnd == max_rounds)
                            else ([same_smd_pads] if same_smd_pads else [None])
                        )
                        for cur_smd in smd_passes:
                            for m_isl in main_islands:
                                if m_isl["klid"] == isl["klid"]:
                                    continue
                                mx0, my0, mx1, my1 = m_isl["bbox"]
                                ox0, oy0 = max(ix0, mx0), max(iy0, my0)
                                ox1, oy1 = min(ix1, mx1), min(iy1, my1)
                                if ox1 <= ox0 + 0.2 or oy1 <= oy0 + 0.2:
                                    continue
                                ov_cx, ov_cy = 0.5 * (ox0 + ox1), 0.5 * (oy0 + oy1)
                                area_ov = (ox1 - ox0) * (oy1 - oy0)
                                step = max(0.25, math.sqrt(area_ov / 1600.0))
                                cands: list[tuple[float, float]] = [(ov_cx, ov_cy)]
                                nx_s = max(1, int((ox1 - ox0) / step))
                                ny_s = max(1, int((oy1 - oy0) / step))
                                for xi in range(nx_s):
                                    for yi in range(ny_s):
                                        cands.append((ox0 + (xi + 0.5) * step, oy0 + (yi + 0.5) * step))
                                for cx, cy in cands:
                                    pt_iu = pcbnew.VECTOR2I(pcbnew.FromMM(cx), pcbnew.FromMM(cy))
                                    if not (isl["ps"].Contains(pt_iu) and m_isl["ps"].Contains(pt_iu)):
                                        continue
                                    if not _via_candidate_is_clear(cx, cy, nn, rules, board_bbox, foreign_pads, foreign_tracks, all_vias_list, keepout_polys, outline_poly=outline_poly, same_smd_pads=cur_smd, outline_holes=outline_holes, copper_graphics=copper_graphics):
                                        continue
                                    hits = [
                                        j_idx
                                        for j_idx in other_ov_ids
                                        if iso_sorted[j_idx]["ps"].Contains(pt_iu)
                                    ]
                                    score = (len(hits), -math.hypot(cx - ov_cx, cy - ov_cy))
                                    if score > best_score:
                                        best_score = score
                                        best_pt = (cx, cy)
                                        best_hits = hits
                                        if len(hits) >= max_co_target:
                                            break
                                if best_pt is not None and best_score[0] >= max_co_target:
                                    break
                            if best_pt is not None:
                                break
                        if best_pt is not None:
                            vx, vy = best_pt
                            v = pcbnew.PCB_VIA(board)
                            v.SetNet(net_obj)
                            v.SetLayerPair(fcu, bcu)
                            v.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
                            v.SetWidth(fcu, pcbnew.FromMM(rules["via_d"]))
                            v.SetDrill(pcbnew.FromMM(rules["via_drill"]))
                            board.Add(v)
                            stitched_iso_ids.add(i_idx)
                            stitched_iso_ids.update(best_hits)
                            if nn != "GND":
                                touched_klids = {isl["klid"]} | {iso_sorted[j_idx]["klid"] for j_idx in best_hits}
                                for t_klid in sorted(touched_klids):
                                    tr = pcbnew.PCB_TRACK(board)
                                    tr.SetLayer(t_klid)
                                    tr.SetNet(net_obj)
                                    tr.SetWidth(pcbnew.FromMM(rules["track_w"]))
                                    tr.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
                                    tr.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(vx + 0.05), pcbnew.FromMM(vy)))
                                    board.Add(tr)
                            all_vias_list.append((vx, vy, 0.5 * rules["via_d"], 0.5 * rules["via_drill"], nn))
                            round_stitched += 1
                if round_stitched > 0:
                    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
                    board.BuildConnectivity()
                    board.Save(str(pcb_path))
                    stitched_vias += round_stitched
                    continue

            # Stitch vias couldn't close everything: route remaining disconnects targeting main pour components
            ir_dict, logical_to_kicad = export_board_to_ir(
                pcb_path,
                include_tasks=True,
                net_width_overrides=net_width_overrides,
            )

            board_r = pcbnew.LoadBoard(str(pcb_path))
            kicad_to_logical = {klid: lid for lid, klid in logical_to_kicad.items()}
            role_by_lid = {lyr["id"]: lyr["role"] for lyr in ir_dict["layers"]}
            main_polys_by_net_lid: dict[tuple[str, int], list[dict[str, Any]]] = collections.defaultdict(list)
            main_anchors_by_net: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
            plane_mask = sum(
                1 << lyr["id"]
                for lyr in ir_dict["layers"]
                if lyr["role"] in ("reference_plane", "split_power_plane")
            )

            for nn in target_nets:
                comp = _collect_signal_pour_components(board_r, nn)
                find = comp["find"]
                main_comp = comp["main_comp"]
                ibase = comp["ibase"]
                comp_islands: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
                comp_pads: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
                comp_vias: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)

                for idx, isl in enumerate(comp["islands"]):
                    cid = find(ibase + idx)
                    if cid == main_comp:
                        lid = kicad_to_logical.get(isl["klid"])
                        if lid is not None:
                            main_polys_by_net_lid[(nn, lid)].append({"vertices": isl["poly"]})
                    else:
                        comp_islands[cid].append(isl)
                for idx, pad in enumerate(comp["pads"]):
                    cid = find(idx)
                    if cid == main_comp:
                        lmask = sum(1 << kicad_to_logical[k] for k in pad["klids"] if k in kicad_to_logical)
                        if lmask:
                            main_anchors_by_net[nn].append({
                                "pos": {"x": pad["x"], "y": pad["y"]},
                                "layer_mask": lmask,
                                "layer_hint": None,
                                "is_plane_attached": False,
                            })
                    else:
                        comp_pads[cid].append(pad)
                for idx, via in enumerate(comp["vias"]):
                    cid = find(len(comp["pads"]) + idx)
                    if cid == main_comp:
                        main_anchors_by_net[nn].append({
                            "pos": {"x": via["x"], "y": via["y"]},
                            "layer_mask": (1 << len(ir_dict["layers"])) - 1,
                            "layer_hint": None,
                            "is_plane_attached": False,
                        })
                    else:
                        comp_vias[cid].append(via)

                # Synthesize routing tasks for isolated pour/pad/via components missed by KiCad DRC zero-length items
                existing_anchors_nn = [
                    (a["pos"]["x"], a["pos"]["y"])
                    for t in ir_dict["tasks"]
                    if t["net"] == nn
                    for a in t.get("anchors_a", [])
                ]
                iso_cids = sorted((set(comp_islands.keys()) | set(comp_pads.keys()) | set(comp_vias.keys())) - {main_comp})
                has_inner_plane = (plane_mask != 0) and any(
                    not z["is_keepout"] and z["net"] == nn and role_by_lid.get(z["layer_id"]) in ("reference_plane", "split_power_plane")
                    for z in ir_dict["zones"]
                )
                has_main_target = any(zn == nn and p_list for (zn, _zlid), p_list in main_polys_by_net_lid.items()) or has_inner_plane
                all_layer_mask = (1 << len(ir_dict["layers"])) - 1
                for cid in iso_cids:
                    c_pads = comp_pads.get(cid, [])
                    c_vias = comp_vias.get(cid, [])
                    c_isls = comp_islands.get(cid, [])
                    covered = False
                    for cp in c_pads:
                        if any(math.hypot(cp["x"] - ax, cp["y"] - ay) <= 0.3 for ax, ay in existing_anchors_nn):
                            covered = True
                            break
                    if not covered:
                        for cv in c_vias:
                            if any(math.hypot(cv["x"] - ax, cv["y"] - ay) <= 0.3 for ax, ay in existing_anchors_nn):
                                covered = True
                                break
                    if not covered and c_isls:
                        for ax, ay in existing_anchors_nn:
                            pt_iu = pcbnew.VECTOR2I(pcbnew.FromMM(ax), pcbnew.FromMM(ay))
                            if any(isl["ps"].Contains(pt_iu) for isl in c_isls):
                                covered = True
                                break
                    if covered:
                        continue
                    anchors_a_synth: list[dict[str, Any]] = []
                    for cp in c_pads[:4]:
                        lmask = sum(1 << kicad_to_logical[k] for k in cp["klids"] if k in kicad_to_logical)
                        if lmask:
                            anchors_a_synth.append({
                                "pos": {"x": cp["x"], "y": cp["y"]},
                                "layer_mask": lmask,
                                "layer_hint": next((kicad_to_logical[k] for k in sorted(cp["klids"]) if k in kicad_to_logical), 0),
                                "is_plane_attached": False,
                            })
                    for cv in c_vias[:4]:
                        anchors_a_synth.append({
                            "pos": {"x": cv["x"], "y": cv["y"]},
                            "layer_mask": all_layer_mask,
                            "layer_hint": None,
                            "is_plane_attached": False,
                        })
                    for isl in sorted(
                        c_isls,
                        key=lambda item: (-round(item["area"], 6), int(item["klid"]), tuple(round(v, 4) for v in item["bbox"])),
                    ):
                        lid = kicad_to_logical.get(isl["klid"])
                        if lid is None:
                            continue
                        ix0, iy0, ix1, iy1 = isl["bbox"]
                        step_s = max(0.25, math.sqrt(max(0.05, (ix1 - ix0) * (iy1 - iy0)) / 36.0))
                        nx_s = max(1, min(8, int((ix1 - ix0) / step_s) + 1))
                        ny_s = max(1, min(8, int((iy1 - iy0) / step_s) + 1))
                        pts_added = 0
                        cand_pts = [(0.5 * (ix0 + ix1), 0.5 * (iy0 + iy1))]
                        for xi in range(nx_s):
                            for yi in range(ny_s):
                                cand_pts.append((ix0 + (xi + 0.5) * (ix1 - ix0) / nx_s, iy0 + (yi + 0.5) * (iy1 - iy0) / ny_s))
                        for cx, cy in cand_pts:
                            if pts_added >= 4:
                                break
                            pt_iu = pcbnew.VECTOR2I(pcbnew.FromMM(cx), pcbnew.FromMM(cy))
                            if isl["ps"].Contains(pt_iu):
                                anchors_a_synth.append({
                                    "pos": {"x": round(cx, 4), "y": round(cy, 4)},
                                    "layer_mask": 1 << lid,
                                    "layer_hint": lid,
                                    "is_plane_attached": False,
                                })
                                pts_added += 1
                        if pts_added == 0 and len(isl["poly"]) >= 3:
                            poly = isl["poly"]
                            n_poly = len(poly)
                            for ei in range(n_poly):
                                if pts_added >= 4:
                                    break
                                a_p = poly[ei]
                                b_p = poly[(ei + 1) % n_poly]
                                edx = b_p["x"] - a_p["x"]
                                edy = b_p["y"] - a_p["y"]
                                elen = math.hypot(edx, edy)
                                if elen < 0.05:
                                    continue
                                mx, my = 0.5 * (a_p["x"] + b_p["x"]), 0.5 * (a_p["y"] + b_p["y"])
                                nx, ny = -edy / elen, edx / elen
                                for step_d in (0.04, 0.08, 0.14):
                                    for sgn in (1.0, -1.0):
                                        px = mx + sgn * step_d * nx
                                        py = my + sgn * step_d * ny
                                        pt_iu = pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py))
                                        if isl["ps"].Contains(pt_iu):
                                            anchors_a_synth.append({
                                                "pos": {"x": round(px, 4), "y": round(py, 4)},
                                                "layer_mask": 1 << lid,
                                                "layer_hint": lid,
                                                "is_plane_attached": False,
                                            })
                                            pts_added += 1
                                            break
                                    if pts_added >= 4:
                                        break
                    if not anchors_a_synth:
                        continue
                    ax0 = anchors_a_synth[0]["pos"]["x"]
                    ay0 = anchors_a_synth[0]["pos"]["y"]
                    ma = main_anchors_by_net.get(nn, [])
                    anchors_b_synth = [] if has_inner_plane else sorted(
                        ma,
                        key=lambda a: (
                            round(math.hypot(a["pos"]["x"] - ax0, a["pos"]["y"] - ay0), 5),
                            round(a["pos"]["x"], 4),
                            round(a["pos"]["y"], 4),
                            int(a.get("layer_mask", 0)),
                        ),
                    )[:8]
                    if has_inner_plane or (has_main_target and (anchors_b_synth or any(main_polys_by_net_lid.get((nn, _l)) for (_zn, _l) in main_polys_by_net_lid if _zn == nn))) or anchors_b_synth:
                        ir_dict["tasks"].append({
                            "id": f"pour-iso-{nn}-{rnd}-{cid}",
                            "net": nn,
                            "anchors_a": anchors_a_synth,
                            "anchors_b": anchors_b_synth,
                            "allow_plane_drop": bool(has_main_target),
                            "priority": 1,
                            "decoupling_ref_pins": [],
                        })

            if not ir_dict.get("tasks"):
                break

            filtered_zones: list[dict[str, Any]] = []
            for z in ir_dict["zones"]:
                if not z["is_keepout"] and role_by_lid.get(z["layer_id"]) == "signal" and z["net"] in target_nets:
                    mpolys = main_polys_by_net_lid.get((z["net"], z["layer_id"]), [])
                    if mpolys:
                        z_copy = dict(z)
                        z_copy["polygons"] = mpolys
                        filtered_zones.append(z_copy)
                else:
                    filtered_zones.append(z)
            ir_dict["zones"] = filtered_zones

            for t in ir_dict["tasks"]:
                nn = t["net"]
                nn_has_inner = (plane_mask != 0) and any(
                    not z["is_keepout"] and z["net"] == nn and role_by_lid.get(z["layer_id"]) in ("reference_plane", "split_power_plane")
                    for z in ir_dict["zones"]
                )
                if nn in target_nets and t.get("allow_plane_drop"):
                    has_main_zone = any(zn == nn and p_list for (zn, _zlid), p_list in main_polys_by_net_lid.items()) or nn_has_inner
                    if nn_has_inner:
                        t["anchors_b"] = []
                    elif has_main_zone:
                        ma = main_anchors_by_net.get(nn, [])
                        existing_b = t.get("anchors_b", [])
                        if ma and t.get("anchors_a") and (not existing_b or all(b.get("is_plane_attached", False) for b in existing_b)):
                            ax = t["anchors_a"][0]["pos"]["x"]
                            ay = t["anchors_a"][0]["pos"]["y"]
                            t["anchors_b"] = sorted(
                                ma,
                                key=lambda a: (
                                    round(math.hypot(a["pos"]["x"] - ax, a["pos"]["y"] - ay), 5),
                                    round(a["pos"]["x"], 4),
                                    round(a["pos"]["y"], 4),
                                    int(a.get("layer_mask", 0)),
                                ),
                            )[:8]
                    else:
                        ma = main_anchors_by_net.get(nn, [])
                        if ma and t.get("anchors_a"):
                            ax = t["anchors_a"][0]["pos"]["x"]
                            ay = t["anchors_a"][0]["pos"]["y"]
                            ma_sorted = sorted(
                                ma,
                                key=lambda a: (
                                    round(math.hypot(a["pos"]["x"] - ax, a["pos"]["y"] - ay), 5),
                                    round(a["pos"]["x"], 4),
                                    round(a["pos"]["y"], 4),
                                    int(a.get("layer_mask", 0)),
                                ),
                            )
                            t["anchors_b"] = ma_sorted[:8]
                        t["allow_plane_drop"] = False
                elif nn in target_nets and not t.get("allow_plane_drop") and nn_has_inner:
                    t["allow_plane_drop"] = True
                    t["anchors_b"] = []

            ir_dict["tasks"].sort(key=lambda t: t.get("id", ""))
            ir_path = tdp / f"route_{rnd}.ir.json"
            ir_locked_path = tdp / f"route_{rnd}_locked.ir.json"
            ir_wide_forbid_path = tdp / f"route_{rnd}_wide_forbid.ir.json"
            ir_pour_esc_path = tdp / f"route_{rnd}_pour_esc.ir.json"
            ir_fallback_path = tdp / f"route_{rnd}_fallback.ir.json"

            task_pts = [
                (float(a["pos"]["x"]), float(a["pos"]["y"]))
                for t in ir_dict.get("tasks", [])
                for a in (t.get("anchors_a", []) + t.get("anchors_b", []))
            ]
            split_plane_lids = {
                lyr["id"]
                for lyr in ir_dict.get("layers", [])
                if lyr.get("role") == "split_power_plane"
            }

            def _lock_far_and_split(ir_obj: dict[str, Any], radius_mm: float | None) -> None:
                for tr in ir_obj.get("tracks", []):
                    if tr.get("net") in target_nets:
                        continue
                    if tr.get("layer_id") in split_plane_lids or not task_pts:
                        tr["locked"] = True
                        continue
                    if radius_mm is None:
                        continue
                    sx, sy = float(tr["start"]["x"]), float(tr["start"]["y"])
                    ex, ey = float(tr["end"]["x"]), float(tr["end"]["y"])
                    mx, my = 0.5 * (sx + ex), 0.5 * (sy + ey)
                    near = any(
                        min(
                            math.hypot(sx - px, sy - py),
                            math.hypot(ex - px, ey - py),
                            math.hypot(mx - px, my - py),
                        ) <= radius_mm
                        for px, py in task_pts
                    )
                    if not near:
                        tr["locked"] = True
                for v in ir_obj.get("vias", []):
                    if v.get("net") in target_nets:
                        continue
                    if not task_pts:
                        v["locked"] = True
                        continue
                    if radius_mm is None:
                        continue
                    vx, vy = float(v["pos"]["x"]), float(v["pos"]["y"])
                    if not any(math.hypot(vx - px, vy - py) <= radius_mm for px, py in task_pts):
                        v["locked"] = True

            # Protect SplitPowerPlane (e.g. In2.Cu -3V3):
            # 1) all non-target locked + forbid_foreign_signal
            # 2) local radius (4.0mm) non-split unlocked + forbid_foreign_signal
            # 3) wide outer-layer unlocked (split_plane_lids locked) + forbid_foreign_signal
            # 4) wide outer-layer unlocked + forbid_foreign_signal with ONLY pour-closure tasks admitted
            # 5) wide outer-layer unlocked + allow_with_penalty (cost>=15.0) last-resort safety valve
            ir_forbid_base = json.loads(json.dumps(ir_dict))
            ir_forbid_base.setdefault("meta", {}).setdefault("engine_config", {})["split_plane_policy"] = "forbid_foreign_signal"

            ir_locked = json.loads(json.dumps(ir_forbid_base))
            for tr in ir_locked.get("tracks", []):
                if tr.get("net") not in target_nets:
                    tr["locked"] = True
            for v in ir_locked.get("vias", []):
                if v.get("net") not in target_nets:
                    v["locked"] = True
            ir_locked_path.write_text(json.dumps(ir_locked), encoding="utf-8")

            ir_local_forbid = json.loads(json.dumps(ir_forbid_base))
            _lock_far_and_split(ir_local_forbid, 4.0)
            ir_path.write_text(json.dumps(ir_local_forbid), encoding="utf-8")

            ir_wide_forbid = json.loads(json.dumps(ir_forbid_base))
            _lock_far_and_split(ir_wide_forbid, None)
            ir_wide_forbid_path.write_text(json.dumps(ir_wide_forbid), encoding="utf-8")

            ir_wide_pour_esc = json.loads(json.dumps(ir_wide_forbid))
            ir_wide_pour_esc["meta"]["engine_config"]["split_plane_escape_task_ids"] = [
                t["id"] for t in ir_wide_pour_esc.get("tasks", [])
            ]
            for lyr in ir_wide_pour_esc.get("layers", []):
                if lyr.get("role") == "split_power_plane":
                    lyr["routing_cost_mult"] = max(float(lyr.get("routing_cost_mult", 1.0)), 12.0)
            ir_pour_esc_path.write_text(json.dumps(ir_wide_pour_esc), encoding="utf-8")

            ir_fallback = json.loads(json.dumps(ir_dict))
            ir_fallback.setdefault("meta", {}).setdefault("engine_config", {})["split_plane_policy"] = "allow_with_penalty"
            _lock_far_and_split(ir_fallback, None)
            for lyr in ir_fallback.get("layers", []):
                if lyr.get("role") == "split_power_plane":
                    lyr["routing_cost_mult"] = max(float(lyr.get("routing_cost_mult", 1.0)), 15.0)
            ir_fallback_path.write_text(json.dumps(ir_fallback), encoding="utf-8")

            protected_layers = {lyr["name"] for lyr in ir_dict["layers"] if lyr["role"] == "reference_plane"}
            # Unconnected-item classifiers shared by Attempts 1-5 (guarded commit) and Attempt 6.
            zone_uuids = {z.m_Uuid.AsString() for z in board.Zones() if not z.GetIsRuleArea()}

            def _non_zone_unconn_count(drc_obj: dict[str, Any]) -> int:
                cnt = 0
                for u_item in drc_obj.get("unconnected_items", []):
                    its = u_item.get("items", [])
                    if not its or any(it.get("uuid") not in zone_uuids for it in its):
                        cnt += 1
                return cnt

            def _non_pour_net_unconn_count(drc_obj: dict[str, Any]) -> int:
                cnt = 0
                for u_item in drc_obj.get("unconnected_items", []):
                    item_nets: set[str] = set()
                    for it in u_item.get("items", []):
                        ds = it.get("description", "")
                        if "[" in ds and "]" in ds:
                            nn_d = ds.split("[", 1)[1].split("]", 1)[0]
                            if nn_d:
                                item_nets.add(nn_d)
                                item_nets.add(nn_d.replace("{slash}", "/"))
                    if not (item_nets & zone_nets):
                        cnt += 1
                return cnt

            before_non_zone_u = _non_zone_unconn_count(drc)
            before_non_pour = _non_pour_net_unconn_count(drc)
            before_score = (before_non_pour, before_non_zone_u, before_u)

            # Attempts 1-5: route each candidate IR, but only commit the trial board when DRC does
            # not regress and (non_pour_u, non_zone_u, total_u) strictly improves.
            attempt_ok = False
            for cand_idx, cand_ir in enumerate((ir_locked_path, ir_path, ir_wide_forbid_path, ir_pour_esc_path, ir_fallback_path)):
                res_cand = tdp / f"route_{rnd}_out_{cand_idx}.json"
                if res_cand.exists():
                    res_cand.unlink()
                proc_cand = subprocess.run(
                    [str(router_bin), "route", "--input", str(cand_ir), "--output", str(res_cand)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc_cand.returncode != 0 or not res_cand.exists():
                    continue
                try:
                    res_json = json.loads(res_cand.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not (res_json.get("committed_tracks") or res_json.get("committed_vias")):
                    continue
                try:
                    trial_pcb, _, _ = _stage_read_only(pcb_path, tdp / f"try_{rnd}_{cand_idx}")
                    astats_try = apply_route_result(trial_pcb, res_cand, protected_layers=protected_layers)
                    b_try = pcbnew.LoadBoard(str(trial_pcb))
                    pcbnew.ZONE_FILLER(b_try).Fill(b_try.Zones())
                    b_try.BuildConnectivity()
                    b_try.Save(str(trial_pcb))
                    drc_try = _run_kicad_drc(trial_pcb, tdp / f"try_drc_{rnd}_{cand_idx}.json", refill_zones=True)
                    (nu, nf, _) = _drc_counts(drc_try)
                except Exception:
                    continue
                nu_np = _non_pour_net_unconn_count(drc_try)
                nu_nz = _non_zone_unconn_count(drc_try)
                if not _is_pour_closure_progress(before_score, (nu_np, nu_nz, nu), before_f, nf):
                    continue
                shutil.copy2(trial_pcb, pcb_path)
                routed_tracks += astats_try.get("added_tracks", 0)
                routed_vias += astats_try.get("added_vias", 0)
                attempt_ok = True
                break
            if not attempt_ok:
                # Attempt 6: per-task local-box blocker rip-and-reroute (like S1 window rip)
                target_net_set = set(target_nets)
                split_kicad_lids = {
                    logical_to_kicad[lid] for lid in split_plane_lids if lid in logical_to_kicad
                }
                rip_succeeded = False
                prep_cache: dict[tuple[int, int, float], tuple[pathlib.Path, dict[str, Any], set[str]] | None] = {}
                attempt6_tasks = sorted(
                    ir_dict.get("tasks", []),
                    key=lambda t: (t.get("id", "").startswith("pour-iso-"), t.get("id", "")),
                )
                high_residual = len(attempt6_tasks) > 12
                attempt6_margins = (1.6, 2.2) if high_residual else (1.6, 1.4, 1.8, 2.2, 3.0)
                if high_residual:
                    attempt6_tasks = attempt6_tasks[:24]
                    eff_a6_max_evals = min(attempt6_max_evals, 24)
                    if is_large_board:
                        eff_a6_time_budget_s = min(resolved_a6_time, 60.0)
                        eff_total_time_budget_s = min(resolved_total_time, 150.0)
                    else:
                        eff_a6_time_budget_s = resolved_a6_time
                        eff_total_time_budget_s = resolved_total_time
                else:
                    eff_a6_max_evals = attempt6_max_evals
                    eff_a6_time_budget_s = resolved_a6_time
                    eff_total_time_budget_s = resolved_total_time
                policy_passes = (
                    (("f1", "forbid_foreign_signal", True, 20.0),)
                    if not split_plane_lids
                    else (
                        ("f1", "forbid_foreign_signal", True, 20.0),
                        ("fb", "allow_with_penalty", False, 25.0),
                    )
                )
                a6_round_t0 = time.monotonic()

                def _a6_budget_exhausted() -> bool:
                    nonlocal attempt6_budget_hit, total_budget_hit
                    now = time.monotonic()
                    if (now - t_start) >= eff_total_time_budget_s:
                        total_budget_hit = True
                        attempt6_budget_hit = True
                        return True
                    if attempt6_evals_used >= eff_a6_max_evals:
                        attempt6_budget_hit = True
                        return True
                    if (attempt6_elapsed_s + (now - a6_round_t0)) >= eff_a6_time_budget_s:
                        attempt6_budget_hit = True
                        return True
                    return False

                for ptag, pol_mode, admit_split, sp_cost in policy_passes:
                    if _a6_budget_exhausted():
                        break
                    best_partial: tuple[tuple[int, int, int], pathlib.Path, dict[str, Any]] | None = None
                    budget_aborted = False
                    for st_idx, st_task in enumerate(attempt6_tasks):
                        if _a6_budget_exhausted():
                            budget_aborted = True
                            break
                        point_sets = _attempt6_rip_point_sets(st_task)
                        if not point_sets:
                            continue
                        task_net = st_task.get("net")
                        rip_keep_nets = {task_net} if task_net else set(target_net_set)
                        eff_target_nets = set(target_net_set)
                        if task_net:
                            eff_target_nets.add(task_net)
                        for end_idx, st_pts in enumerate(point_sets):
                            if _a6_budget_exhausted():
                                budget_aborted = True
                                break
                            bx0 = min(px for px, _py in st_pts)
                            by0 = min(py for _px, py in st_pts)
                            bx1 = max(px for px, _py in st_pts)
                            by1 = max(py for _px, py in st_pts)
                            for margin_mm in attempt6_margins:
                                if _a6_budget_exhausted():
                                    budget_aborted = True
                                    break
                                cache_key = (st_idx, end_idx, margin_mm)
                                if cache_key not in prep_cache:
                                    rx0, ry0 = bx0 - margin_mm, by0 - margin_mm
                                    rx1, ry1 = bx1 + margin_mm, by1 + margin_mm
                                    scratch_pcb, _, _ = _stage_read_only(
                                        pcb_path, tdp / f"lrip_{rnd}_{st_idx}_e{end_idx}_m{int(margin_mm * 10)}"
                                    )
                                    b_rip = pcbnew.LoadBoard(str(scratch_pcb))
                                    ripped_cnt = 0
                                    had_split_nets: set[str] = set()
                                    for item in sorted(b_rip.GetTracks(), key=_track_sort_key):
                                        if item.IsLocked():
                                            continue
                                        nn = item.GetNetname()
                                        if not nn or nn in rip_keep_nets:
                                            continue
                                        itype = item.Type()
                                        if itype in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T):
                                            lid_k = item.GetLayer()
                                            s, e = item.GetStart(), item.GetEnd()
                                            x0, y0 = pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)
                                            x1, y1 = pcbnew.ToMM(e.x), pcbnew.ToMM(e.y)
                                            pts_chk = [(x0, y0), (x1, y1)]
                                            if itype == pcbnew.PCB_ARC_T:
                                                m = item.GetMid()
                                                pts_chk.append((pcbnew.ToMM(m.x), pcbnew.ToMM(m.y)))
                                            bx0_i = min(px for px, _ in pts_chk)
                                            bx1_i = max(px for px, _ in pts_chk)
                                            by0_i = min(py for _, py in pts_chk)
                                            by1_i = max(py for _, py in pts_chk)
                                            if bx1_i >= rx0 and bx0_i <= rx1 and by1_i >= ry0 and by0_i <= ry1:
                                                if lid_k in split_kicad_lids:
                                                    had_split_nets.add(nn)
                                                b_rip.Delete(item)
                                                ripped_cnt += 1
                                        elif itype == pcbnew.PCB_VIA_T:
                                            vp = item.GetPosition()
                                            vx, vy = pcbnew.ToMM(vp.x), pcbnew.ToMM(vp.y)
                                            if rx0 <= vx <= rx1 and ry0 <= vy <= ry1:
                                                b_rip.Delete(item)
                                                ripped_cnt += 1
                                    if ripped_cnt == 0:
                                        prep_cache[cache_key] = None
                                        continue
                                    pcbnew.ZONE_FILLER(b_rip).Fill(b_rip.Zones())
                                    b_rip.BuildConnectivity()
                                    b_rip.Save(str(scratch_pcb))

                                    rip_ir, _ = export_board_to_ir(
                                        scratch_pcb,
                                        include_tasks=True,
                                        net_width_overrides=net_width_overrides,
                                    )
                                    rip_role_by_lid = {lyr["id"]: lyr["role"] for lyr in rip_ir["layers"]}
                                    inner_zone_nets = {
                                        z["net"]
                                        for z in rip_ir.get("zones", [])
                                        if not z.get("is_keepout")
                                        and rip_role_by_lid.get(z.get("layer_id")) in ("reference_plane", "split_power_plane")
                                    }
                                    has_near = any(
                                        t.get("net") == st_task["net"]
                                        and any(
                                            math.hypot(float(a["pos"]["x"]) - px, float(a["pos"]["y"]) - py) <= 0.3
                                            for a in (t.get("anchors_a", []) + t.get("anchors_b", []))
                                            for px, py in st_pts
                                        )
                                        for t in rip_ir.get("tasks", [])
                                    )
                                    _apply_attempt6_zone_and_drop_policy(
                                        rip_ir,
                                        st_task,
                                        has_near,
                                        rnd,
                                        st_idx,
                                        inner_zone_nets,
                                        main_polys_by_net_lid,
                                        rip_role_by_lid,
                                    )
                                    if not rip_ir.get("tasks"):
                                        prep_cache[cache_key] = None
                                        continue
                                    for t in rip_ir["tasks"]:
                                        if t.get("net") in eff_target_nets:
                                            t["priority"] = -10
                                            if t.get("net") in inner_zone_nets:
                                                t["allow_plane_drop"] = True
                                                t["anchors_b"] = []
                                    rip_ir["tasks"].sort(key=lambda t: (t.get("priority", 0), t.get("id", "")))

                                    for tr in rip_ir.get("tracks", []):
                                        if tr.get("net") not in eff_target_nets and tr.get("layer_id") in split_plane_lids:
                                            tr["locked"] = True
                                    prep_cache[cache_key] = (scratch_pcb, rip_ir, had_split_nets)

                                cached = prep_cache[cache_key]
                                if cached is None:
                                    continue
                                scratch_pcb, base_rip_ir, had_split_nets = cached
                                cand_rip_ir = json.loads(json.dumps(base_rip_ir))
                                ec_rip = cand_rip_ir.setdefault("meta", {}).setdefault("engine_config", {})
                                ec_rip["split_plane_policy"] = pol_mode
                                if pol_mode == "forbid_foreign_signal" and admit_split:
                                    ec_rip["split_plane_escape_task_ids"] = [
                                        t["id"] for t in cand_rip_ir.get("tasks", []) if t.get("net") in had_split_nets
                                    ]
                                else:
                                    ec_rip["split_plane_escape_task_ids"] = []
                                for lyr in cand_rip_ir.get("layers", []):
                                    if lyr.get("role") == "split_power_plane":
                                        lyr["routing_cost_mult"] = max(float(lyr.get("routing_cost_mult", 1.0)), sp_cost)

                                tag = f"{rnd}_{ptag}_{st_idx}_e{end_idx}_m{int(margin_mm * 10)}"
                                rip_ir_path = tdp / f"lrip_{tag}.ir.json"
                                rip_out_path = tdp / f"lrip_{tag}_out.json"
                                rip_ir_path.write_text(json.dumps(cand_rip_ir), encoding="utf-8")
                                attempt6_evals_used += 1
                                try:
                                    pr_rip = subprocess.run(
                                        [str(router_bin), "route", "--input", str(rip_ir_path), "--output", str(rip_out_path)],
                                        capture_output=True,
                                        text=True,
                                        timeout=resolved_subproc_timeout,
                                        check=False,
                                    )
                                except subprocess.TimeoutExpired:
                                    attempt6_subproc_timeouts += 1
                                    continue
                                if pr_rip.returncode != 0 or not rip_out_path.exists():
                                    continue
                                try:
                                    res_rip = json.loads(rip_out_path.read_text(encoding="utf-8"))
                                except Exception:
                                    continue
                                if res_rip.get("metrics", {}).get("unrouted", 1) != 0:
                                    continue
                                trial_pcb, _, _ = _stage_read_only(scratch_pcb, tdp / f"lrip_trial_{tag}")
                                astats_rip = apply_route_result(trial_pcb, rip_out_path, protected_layers=protected_layers)
                                b_trial = pcbnew.LoadBoard(str(trial_pcb))
                                pcbnew.ZONE_FILLER(b_trial).Fill(b_trial.Zones())
                                b_trial.BuildConnectivity()
                                b_trial.Save(str(trial_pcb))
                                _guarded_dangling_cleanup(trial_pcb, tdp / f"lrip_dang_{tag}")
                                drc_rip = _run_kicad_drc(trial_pcb, tdp / f"lrip_drc_{tag}.json", refill_zones=True)
                                nu, nf, _ = _drc_counts(drc_rip)
                                if nu == 0 and nf <= before_f:
                                    shutil.copy2(trial_pcb, pcb_path)
                                    routed_tracks += astats_rip.get("added_tracks", 0)
                                    routed_vias += astats_rip.get("added_vias", 0)
                                    rip_succeeded = True
                                    break
                                nu_np = _non_pour_net_unconn_count(drc_rip)
                                nu_nz = _non_zone_unconn_count(drc_rip)
                                score = (nu_np, nu_nz, nu)
                                if nu > 0 and _is_pour_closure_progress(before_score, score, before_f, nf):
                                    if best_partial is None or score < best_partial[0]:
                                        best_partial = (score, trial_pcb, astats_rip)
                            if rip_succeeded or budget_aborted:
                                break
                        if rip_succeeded or budget_aborted:
                            break
                    if not rip_succeeded and best_partial is not None:
                        _, best_pcb, best_astats = best_partial
                        shutil.copy2(best_pcb, pcb_path)
                        routed_tracks += best_astats.get("added_tracks", 0)
                        routed_vias += best_astats.get("added_vias", 0)
                        rip_succeeded = True
                    if rip_succeeded or budget_aborted:
                        break
                attempt6_elapsed_s += time.monotonic() - a6_round_t0
                if attempt6_budget_hit:
                    break
                if rip_succeeded:
                    continue
                break
        chk_fin, _, _ = _stage_read_only(pcb_path, tdp / "chk_fin")
        drc_fin = _run_kicad_drc(chk_fin, tdp / "drc_fin.json", refill_zones=True)
        remaining_unconnected = len(drc_fin.get("unconnected_items", []))

    return {
        "rounds": rounds_run,
        "stitched_vias": stitched_vias,
        "routed_tracks": routed_tracks,
        "routed_vias": routed_vias,
        "remaining_unconnected": remaining_unconnected,
        "attempt6_evals": attempt6_evals_used,
        "attempt6_elapsed_s": round(attempt6_elapsed_s, 3),
        "attempt6_budget_hit": attempt6_budget_hit,
        "attempt6_subproc_timeouts": attempt6_subproc_timeouts,
        "total_elapsed_s": round(time.monotonic() - t_start, 3),
        "total_budget_hit": total_budget_hit,
        "budget_tier": "large" if is_large_board else "compact",
    }


def _drc_counts(drc: dict[str, Any]) -> tuple[int, int, int]:
    from diff_drc_harness import NON_ROUTING_KICAD_TYPES
    unconn = len(drc.get("unconnected_items", []))
    fatal = sum(
        1
        for v in drc.get("violations", [])
        if v.get("type", "") not in NON_ROUTING_KICAD_TYPES
    )
    dang = sum(
        1
        for v in drc.get("violations", [])
        if v.get("type", "") in ("track_dangling", "via_dangling")
    )
    return unconn, fatal, dang


def _guarded_dangling_cleanup(pcb_path: pathlib.Path, work_dir: pathlib.Path) -> int:
    total = 0
    for step in range(8):
        chk_pcb, _, _ = _stage_read_only(pcb_path, work_dir / f"dang_{step}")
        drc = _run_kicad_drc(chk_pcb, work_dir / f"dang_{step}.json", refill_zones=True)
        before_u, before_f, _ = _drc_counts(drc)
        dang_viols = [v for v in drc.get("violations", []) if v.get("type") in ("track_dangling", "via_dangling")]
        if not dang_viols:
            break
        bad_uids = {
            it.get("uuid")
            for v in dang_viols
            for it in v.get("items", [])
            if it.get("uuid")
        }
        if not bad_uids:
            break
        bak = work_dir / f"dang_bak_{step}.kicad_pcb"
        shutil.copy2(pcb_path, bak)
        b = pcbnew.LoadBoard(str(pcb_path))
        ndel = 0
        for tr in list(b.GetTracks()):
            if not tr.IsLocked() and tr.m_Uuid.AsString() in bad_uids:
                b.Delete(tr)
                ndel += 1
        if ndel == 0:
            break
        pcbnew.ZONE_FILLER(b).Fill(b.Zones())
        b.BuildConnectivity()
        b.Save(str(pcb_path))
        chk2, _, _ = _stage_read_only(pcb_path, work_dir / f"dang_chk_{step}")
        drc2 = _run_kicad_drc(chk2, work_dir / f"dang_chk_{step}.json", refill_zones=True)
        u2, f2, _ = _drc_counts(drc2)
        if u2 <= before_u and f2 <= before_f:
            total += ndel
            continue

        shutil.copy2(bak, pcb_path)
        step_del = 0
        for uid in sorted(bad_uids):
            ibak = work_dir / f"dang_ibak_{step}_{uid[:8]}.kicad_pcb"
            shutil.copy2(pcb_path, ibak)
            bi = pcbnew.LoadBoard(str(pcb_path))
            hit = False
            for tr in list(bi.GetTracks()):
                if not tr.IsLocked() and tr.m_Uuid.AsString() == uid:
                    bi.Delete(tr)
                    hit = True
                    break
            if not hit:
                continue
            pcbnew.ZONE_FILLER(bi).Fill(bi.Zones())
            bi.BuildConnectivity()
            bi.Save(str(pcb_path))
            chki, _, _ = _stage_read_only(pcb_path, work_dir / f"dang_chki_{step}_{uid[:8]}")
            drci = _run_kicad_drc(chki, work_dir / f"dang_chki_{step}_{uid[:8]}.json", refill_zones=True)
            ui, fi, _ = _drc_counts(drci)
            if ui <= before_u and fi <= before_f:
                step_del += 1
                total += 1
            else:
                shutil.copy2(ibak, pcb_path)
        if step_del == 0:
            break
    return total


def _board_copper_counts(board: pcbnew.BOARD) -> tuple[int, int, float]:
    """Return `(via_count, track_count, total_track_length_mm)` for copper tracks & vias."""
    vias = 0
    tracks = 0
    total_len = 0.0
    for tr in sorted(board.GetTracks(), key=_track_sort_key):
        t = tr.Type()
        if t == pcbnew.PCB_VIA_T:
            vias += 1
        elif t == pcbnew.PCB_TRACE_T:
            tracks += 1
            s, e = tr.GetStart(), tr.GetEnd()
            total_len += math.hypot(pcbnew.ToMM(e.x - s.x), pcbnew.ToMM(e.y - s.y))
        elif t == pcbnew.PCB_ARC_T:
            tracks += 1
            total_len += pcbnew.ToMM(tr.GetLength())
    return vias, tracks, total_len


def run_guarded_gloss_and_cleanup(
    pcb_path: pathlib.Path,
    router_bin: pathlib.Path,
    net_width_overrides: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Run guarded dangling cleanup + `router-cli gloss` with monotonic non-regression acceptance."""
    pcb_path = pcb_path.resolve()
    with tempfile.TemporaryDirectory(prefix="guarded_gloss_") as td:
        tdp = pathlib.Path(td)
        pre_del = _guarded_dangling_cleanup(pcb_path, tdp / "pre")

        work_pcb, _, _ = _stage_read_only(pcb_path, tdp / "gloss")
        drc_before = _run_kicad_drc(work_pcb, tdp / "before_drc.json", refill_zones=True)
        bu, bf, bd = _drc_counts(drc_before)

        bw_pre = pcbnew.LoadBoard(str(work_pcb))
        vias_before, tracks_before, len_before = _board_copper_counts(bw_pre)
        zone_uuids = {z.m_Uuid.AsString() for z in bw_pre.Zones() if not z.GetIsRuleArea()}

        ir, _ = export_board_to_ir(
            work_pcb,
            include_tasks=False,
            net_width_overrides=net_width_overrides,
        )
        ir_path = tdp / "gloss_in.json"
        out_path = tdp / "gloss_out.json"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        proc = subprocess.run(
            [str(router_bin), "gloss", "--input", str(ir_path), "--output", str(out_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not out_path.exists():
            return {"applied": False, "pre_dangling_deleted": pre_del, "error": proc.stderr}

        stdout_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
        gm = json.loads(stdout_lines[-1]) if stdout_lines else {}
        glossed = json.loads(out_path.read_text(encoding="utf-8"))

        bw = pcbnew.LoadBoard(str(work_pcb))
        cu_stack = list(bw.GetEnabledLayers().CuStack())
        lid_to_kicad = {i: kl for i, kl in enumerate(cu_stack)}
        ref_planes = _detect_reference_planes(bw)
        kept_via_keys = {
            (round(float(v["pos"]["x"]), 3), round(float(v["pos"]["y"]), 3), str(v.get("net", "")))
            for v in glossed.get("vias", [])
        }
        has_vias_field = "vias" in glossed
        for tr in list(bw.GetTracks()):
            if tr.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T) and not tr.IsLocked():
                bw.Delete(tr)
            elif has_vias_field and tr.Type() == pcbnew.PCB_VIA_T and not tr.IsLocked():
                vp = tr.GetPosition()
                vkey = (round(pcbnew.ToMM(vp.x), 3), round(pcbnew.ToMM(vp.y), 3), tr.GetNetname())
                if vkey not in kept_via_keys:
                    bw.Delete(tr)
        for tr_ir in glossed.get("tracks", []):
            if tr_ir.get("locked"):
                continue
            klid = lid_to_kicad[int(tr_ir["layer_id"])]
            if _std_layer_name(bw, klid) in ref_planes or bw.GetLayerName(klid) in ref_planes:
                continue
            net_obj = bw.FindNet(tr_ir["net"])
            if net_obj is None:
                continue
            nt = pcbnew.PCB_TRACK(bw)
            nt.SetLayer(klid)
            nt.SetNet(net_obj)
            nt.SetWidth(pcbnew.FromMM(float(tr_ir["width_mm"])))
            nt.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(float(tr_ir["start"]["x"])), pcbnew.FromMM(float(tr_ir["start"]["y"]))))
            nt.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(float(tr_ir["end"]["x"])), pcbnew.FromMM(float(tr_ir["end"]["y"]))))
            bw.Add(nt)
        pcbnew.ZONE_FILLER(bw).Fill(bw.Zones())
        bw.BuildConnectivity()
        bw.Save(str(work_pcb))

        post_del = _guarded_dangling_cleanup(work_pcb, tdp / "post")
        drc_after = _run_kicad_drc(work_pcb, tdp / "after_drc.json", refill_zones=True)
        au, af, ad = _drc_counts(drc_after)

        pour_reclose: dict[str, Any] | None = None
        if au > bu and af <= bf and ad <= bd:
            unconn_items = drc_after.get("unconnected_items", [])
            all_zone_involved = bool(unconn_items) and all(
                any(str(it.get("uuid", "")) in zone_uuids for it in ui.get("items", []))
                for ui in unconn_items
            )
            if all_zone_involved:
                pour_reclose = close_pour_connectivity(
                    work_pcb,
                    router_bin,
                    max_rounds=4,
                    net_width_overrides=net_width_overrides,
                )
                post_del += _guarded_dangling_cleanup(work_pcb, tdp / "post_reclose")
                drc_after = _run_kicad_drc(work_pcb, tdp / "after_reclose_drc.json", refill_zones=True)
                au, af, ad = _drc_counts(drc_after)

        unconn_after_descs = (
            [
                [it.get("description", "") for it in ui.get("items", [])]
                for ui in drc_after.get("unconnected_items", [])
            ]
            if au > bu
            else []
        )
        from diff_drc_harness import NON_ROUTING_KICAD_TYPES
        fatal_after_by_type = dict(
            collections.Counter(
                v.get("type", "")
                for v in drc_after.get("violations", [])
                if v.get("type", "") not in NON_ROUTING_KICAD_TYPES
            )
        ) if af > bf else {}

        bw_post = pcbnew.LoadBoard(str(work_pcb))
        vias_after, tracks_after, len_after = _board_copper_counts(bw_post)
        via_gain = vias_before - vias_after
        monotonic = (
            au <= bu
            and af <= bf
            and ad <= bd
            and vias_after <= vias_before
            and (
                (via_gain > 0 and len_after <= len_before + 2.5 * via_gain + 0.05)
                or (via_gain == 0 and tracks_after <= tracks_before and len_after <= len_before + 0.05)
            )
        )
        if monotonic:
            shutil.copy2(work_pcb, pcb_path)
        return {
            **gm,
            "applied": monotonic,
            "pre_dangling_deleted": pre_del,
            "post_dangling_deleted": post_del,
            "unconn_before": bu,
            "unconn_after": au,
            "unconn_after_descs": unconn_after_descs,
            "fatal_before": bf,
            "fatal_after": af,
            "fatal_after_by_type": fatal_after_by_type,
            "dangling_before": bd,
            "dangling_after": ad,
            "vias_before": vias_before,
            "vias_after": vias_after,
            "pour_reclose_stats": pour_reclose,
        }


def cmd_export_ir(args: argparse.Namespace) -> int:
    ir, _ = export_board_to_ir(
        args.pcb,
        rules_spec_path=args.rules_spec,
        pro_path=args.pro,
        dru_path=args.dru,
        include_tasks=args.include_tasks,
        seed=args.seed,
        max_iterations=args.max_iterations,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(ir, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Exported IR v1 -> {args.out} (layers={len(ir['layers'])}, pads={len(ir['pads'])}, tracks={len(ir['tracks'])}, tasks={len(ir['tasks'])})")
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    router_bin = find_router_bin(args.router_bin)
    with tempfile.TemporaryDirectory(prefix="bridge_diag_") as td:
        tmp = pathlib.Path(td)
        tmp_pcb, tmp_pro, _ = _stage_read_only(args.pcb, tmp)
        ir, _ = export_board_to_ir(
            tmp_pcb,
            rules_spec_path=args.rules_spec,
            pro_path=tmp_pro,
            include_tasks=False,
            seed=args.seed,
        )
        ir_path = tmp / "board_ir.json"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        cmd = [str(router_bin), "diagnose", "--input", str(ir_path), "--output", str(args.out_json)]
        if args.out_svg is not None:
            args.out_svg.parent.mkdir(parents=True, exist_ok=True)
            cmd.extend(["--svg", str(args.out_svg)])
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"router-cli diagnose failed (rc={res.returncode}): {res.stderr}\n{res.stdout}")
        print(res.stdout.strip())
    return 0


def _resolve_framework_dir(
    pcb_path: pathlib.Path,
    *,
    rules_spec: pathlib.Path | None = None,
    framework_dir: pathlib.Path | None = None,
    need_tx: bool = False,
    need_judge: bool = False,
) -> pathlib.Path:
    """Locate optional `pcb_tx.py` / `pcb_judge.py` directory when `--tx` or `--judge` is requested."""
    required_files: list[str] = []
    if need_tx:
        required_files.append("pcb_tx.py")
    if need_judge:
        required_files.append("pcb_judge.py")
    if not required_files:
        required_files.append("pcb_judge.py")

    def _has_required(cand: pathlib.Path) -> bool:
        return cand.is_dir() and all((cand / fname).exists() for fname in required_files)

    if framework_dir is not None:
        explicit = framework_dir.expanduser().resolve()
        if _has_required(explicit):
            return explicit
        missing = [f for f in required_files if not (explicit / f).exists()]
        raise FileNotFoundError(
            f"--framework-dir {explicit} is missing required helper(s): {', '.join(missing)}."
        )

    candidates: list[pathlib.Path] = []
    if rules_spec is not None:
        candidates.append(rules_spec.expanduser().resolve().parent)
    pcb_resolved = pcb_path.expanduser().resolve()
    if pcb_resolved.parent.parent != pcb_resolved.parent:
        candidates.append(pcb_resolved.parent.parent / "framework")
    hw_root = resolve_hardware_root()
    if hw_root is not None:
        candidates.append(hw_root / "framework")
        candidates.append(hw_root / pcb_resolved.stem / "framework")

    for cand in candidates:
        if _has_required(cand):
            return cand

    flags = "/".join(flag for flag, enabled in (("--tx", need_tx), ("--judge", need_judge)) if enabled) or "--tx/--judge"
    raise FileNotFoundError(
        f"{flags} requires {', '.join(required_files)}, but no framework directory was found "
        f"(checked --rules-spec parent, <pcb>/../framework, and {HARDWARE_ROOT_ENV}). "
        f"Pass --framework-dir <dir>, provide --rules-spec <dir>/rules_spec.yaml, "
        f"or set {HARDWARE_ROOT_ENV}=/path/to/hardware."
    )


def cmd_route(args: argparse.Namespace) -> int:
    router_bin = find_router_bin(args.router_bin)
    pcb_path = args.pcb.resolve()

    def _mutate(work_pcb: pathlib.Path) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="bridge_route_") as td:
            tmp = pathlib.Path(td)
            ir, _ = export_board_to_ir(
                work_pcb,
                rules_spec_path=args.rules_spec,
                include_tasks=True,
                seed=args.seed,
                max_iterations=args.max_iterations,
                compact_widths=bool(getattr(args, "compact_widths", False)),
            )
            ir_path = tmp / "board_ir.json"
            res_path = tmp / "route_result.json"
            ir_path.write_text(json.dumps(ir), encoding="utf-8")
            cmd = [str(router_bin), "route", "--input", str(ir_path), "--output", str(res_path)]
            export_hist = getattr(args, "export_hist", None)
            prior_hist = getattr(args, "prior_hist", None)
            if export_hist is not None:
                export_hist.parent.mkdir(parents=True, exist_ok=True)
                cmd.extend(["--export-hist", str(export_hist.resolve())])
            if prior_hist is not None:
                cmd.extend(["--prior-hist", str(prior_hist.resolve())])
            if getattr(args, "enable_micro_eco", False):
                cmd.append("--enable-micro-eco")
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode != 0:
                raise RuntimeError(f"router-cli route failed (rc={proc.returncode}): {proc.stderr}\n{proc.stdout}")
            protected_layers = {lyr["name"] for lyr in ir["layers"] if lyr["role"] == "reference_plane"}
            apply_stats = apply_route_result(
                work_pcb,
                res_path,
                protected_layers=protected_layers,
                rules_spec_path=args.rules_spec,
            )
            route_res = json.loads(res_path.read_text(encoding="utf-8"))
            return {"route_metrics": route_res["metrics"], "diagnostics_summary": route_res["diagnostics"]["summary"], "apply": apply_stats}

    if args.tx or args.judge:
        fw_dir = _resolve_framework_dir(
            pcb_path,
            rules_spec=args.rules_spec,
            framework_dir=getattr(args, "framework_dir", None),
            need_tx=bool(args.tx),
            need_judge=bool(args.judge),
        )
        if str(fw_dir) not in sys.path:
            sys.path.insert(0, str(fw_dir))

    report: dict[str, Any] = {}
    if args.tx:
        from pcb_tx import PcbTransaction
        with PcbTransaction(pcb_path, require_no_regression=not args.allow_regression) as work_pcb:
            report = _mutate(work_pcb)
        report["tx_committed"] = True
    else:
        report = _mutate(pcb_path)

    if args.judge:
        from pcb_judge import judge_pcb
        report["judge"] = judge_pcb(pcb_path)

    if args.out_report is not None:
        args.out_report.parent.mkdir(parents=True, exist_ok=True)
        args.out_report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Thin KiCad 10 adapter for standalone Rust pcb-router")
    sub = ap.add_subparsers(dest="subcmd", required=True)

    p_exp = sub.add_parser("export-ir")
    p_exp.add_argument("--pcb", type=pathlib.Path, required=True)
    p_exp.add_argument("--out", type=pathlib.Path, required=True)
    p_exp.add_argument("--rules-spec", type=pathlib.Path, default=None)
    p_exp.add_argument("--pro", type=pathlib.Path, default=None)
    p_exp.add_argument("--dru", type=pathlib.Path, default=None)
    p_exp.add_argument("--include-tasks", action="store_true")
    p_exp.add_argument("--seed", type=int, default=42)
    p_exp.add_argument("--max-iterations", type=int, default=40)

    p_diag = sub.add_parser("diagnose")
    p_diag.add_argument("--pcb", type=pathlib.Path, required=True)
    p_diag.add_argument("--out-json", type=pathlib.Path, required=True)
    p_diag.add_argument("--out-svg", type=pathlib.Path, default=None)
    p_diag.add_argument("--rules-spec", type=pathlib.Path, default=None)
    p_diag.add_argument("--router-bin", type=pathlib.Path, default=None)
    p_diag.add_argument("--seed", type=int, default=42)

    p_rt = sub.add_parser("route")
    p_rt.add_argument("--pcb", type=pathlib.Path, required=True)
    p_rt.add_argument("--rules-spec", type=pathlib.Path, default=None)
    p_rt.add_argument("--framework-dir", type=pathlib.Path, default=None)
    p_rt.add_argument("--out-report", type=pathlib.Path, default=None)
    p_rt.add_argument("--router-bin", type=pathlib.Path, default=None)
    p_rt.add_argument("--tx", action="store_true")
    p_rt.add_argument("--allow-regression", action="store_true")
    p_rt.add_argument("--judge", action="store_true")
    p_rt.add_argument("--seed", type=int, default=42)
    p_rt.add_argument("--max-iterations", type=int, default=40)
    p_rt.add_argument("--compact-widths", action="store_true")
    p_rt.add_argument("--export-hist", type=pathlib.Path, default=None)
    p_rt.add_argument("--prior-hist", type=pathlib.Path, default=None)
    p_rt.add_argument("--enable-micro-eco", action="store_true")

    args = ap.parse_args()
    if args.subcmd == "export-ir":
        return cmd_export_ir(args)
    if args.subcmd == "diagnose":
        return cmd_diagnose(args)
    if args.subcmd == "route":
        return cmd_route(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

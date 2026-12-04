#!/usr/bin/env python3
"""Sanitize EasyEDA Pro / LCEDA -> KiCad imported projects for deterministic review & DRC.

Fixes the four systemic EasyEDA -> KiCad translation defects without destroying
KiCad S-expression formatting, UUIDs, coordinates, or 3D model references:
1. Fake 1 um (<= 0.005 mm) thru_hole pads -> restored to outer-layer SMD pads +
   footprint (attr smd | through_hole) restoration across .kicad_pcb and .pretty/*.kicad_mod
   (cross-verified against native .epro2/.epru pad_truth when supplied).
2. Schematic Short-Symbol* / virtual net-tie ('?' Reference) symbols -> replaced with
   exact 2D schematic wires and unified to canonical PCB net names, recording every
   collapsed star-ground / Kelvin-sense / rail alias in sanitization-report.json.
3. Case-insensitive net splits (e.g. DRV_nFAULT vs DRV_NFAULT) -> unified across
   .kicad_sch and .kicad_pcb (both KiCad 8/9 numeric net IDs and KiCad 10 string nets).
4. Component field normalization -> populates MPN / LCSC / Manufacturer / Value from
   Manufacturer Part, Supplier Part, native .epro2 metadata, and optional --merge-bom (.xlsx/.csv).
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import sys
import uuid
from typing import Any

# Allow importing sibling epru_extract when --epro2 is passed
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))


# ---------------------------------------------------------------------------
# Span-preserving S-expression parser
# ---------------------------------------------------------------------------

@dataclass
class SToken:
    value: str
    quoted: bool
    start: int
    end: int


@dataclass
class SList:
    items: list[SToken | SList]
    start: int
    end: int

    @property
    def head(self) -> str | None:
        if self.items and isinstance(self.items[0], SToken) and not self.items[0].quoted:
            return self.items[0].value
        return None


_SPACE_CHARS = frozenset(" \t\r\n\0")
_ATOM_STOP = frozenset(" \t\r\n\0()")


def parse_sexp_spans(text: str) -> list[SToken | SList]:
    roots: list[SToken | SList] = []
    stack: list[SList] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in _SPACE_CHARS:
            i += 1
            continue
        if ch == "#" and not text[text.rfind("\n", 0, i) + 1:i].strip(" \t\r\0"):
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "(":
            node = SList(items=[], start=i, end=i + 1)
            if stack:
                stack[-1].items.append(node)
            else:
                roots.append(node)
            stack.append(node)
            i += 1
            continue
        if ch == ")":
            if stack:
                closed = stack.pop()
                closed.end = i + 1
            i += 1
            continue
        if ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    nxt = text[j + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "r":
                        buf.append("\r")
                    elif nxt == "t":
                        buf.append("\t")
                    else:
                        buf.append(nxt)
                    j += 2
                    continue
                if c == '"':
                    j += 1
                    break
                buf.append(c)
                j += 1
            tok = SToken(value="".join(buf), quoted=True, start=i, end=j)
            if stack:
                stack[-1].items.append(tok)
            else:
                roots.append(tok)
            i = j
            continue
        j = i
        while j < n and text[j] not in _ATOM_STOP:
            j += 1
        tok = SToken(value=text[i:j], quoted=False, start=i, end=j)
        if stack:
            stack[-1].items.append(tok)
        else:
            roots.append(tok)
        i = j
    return roots


def quote_sexp_str(val: str) -> str:
    escaped = str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "")
    return f'"{escaped}"'


def apply_span_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    if not edits:
        return text
    ordered = sorted(edits, key=lambda e: (e[0], e[1]))
    # Deduplicate identical spans and guard against overlap
    filtered: list[tuple[int, int, str]] = []
    last_end = -1
    for s, e, rep in ordered:
        if s < last_end:
            continue
        filtered.append((s, e, rep))
        last_end = e
    out: list[str] = []
    pos = 0
    for s, e, rep in filtered:
        out.append(text[pos:s])
        out.append(rep)
        pos = e
    out.append(text[pos:])
    return "".join(out)


def find_children(node: SList, head: str) -> list[SList]:
    return [it for it in node.items[1:] if isinstance(it, SList) and it.head == head]


def find_first_child(node: SList, head: str) -> SList | None:
    for it in node.items[1:]:
        if isinstance(it, SList) and it.head == head:
            return it
    return None


def token_str(item: SToken | SList | None, default: str = "") -> str:
    return item.value if isinstance(item, SToken) else default


def get_prop_map(node: SList) -> dict[str, tuple[SList, SToken]]:
    props: dict[str, tuple[SList, SToken]] = {}
    for ch in find_children(node, "property"):
        if len(ch.items) >= 3 and isinstance(ch.items[1], SToken) and isinstance(ch.items[2], SToken):
            props[ch.items[1].value] = (ch, ch.items[2])
    return props


def _indent_of(text: str, pos: int) -> str:
    line_start = text.rfind("\n", 0, pos) + 1
    prefix = text[line_start:pos]
    m = re.match(r"^[ \t]*", prefix)
    return m.group(0) if m else "\t"


# ---------------------------------------------------------------------------
# External BOM (.xlsx / .csv) reader
# ---------------------------------------------------------------------------

_DES_HEADERS = {"designator", "designators", "ref", "refdes", "reference", "位号"}
_MPN_HEADERS = {"manufacturer part", "mpn", "mfr part", "mfg part", "part number", "型号", "厂家型号"}
_LCSC_HEADERS = {"supplier part", "lcsc", "lcsc part", "jlcpcb part", "编号", "供应商编号", "立创商城编号"}
_MFR_HEADERS = {"manufacturer", "mfr", "mfg", "制造商", "品牌", "厂家"}
_VAL_HEADERS = {"value", "comment", "值", "参数"}
_FP_HEADERS = {"footprint", "package", "封装"}


def _split_designators(raw: str) -> list[str]:
    return [d.strip() for d in re.split(r"[,;，；\s]+", str(raw or "").strip()) if d.strip()]


def load_external_bom(bom_path: Path) -> dict[str, dict[str, str]]:
    rows: list[list[str]] = []
    if bom_path.suffix.lower() in (".xlsx", ".xlsm"):
        import openpyxl  # type: ignore
        wb = openpyxl.load_workbook(bom_path, read_only=True, data_only=True)
        ws = wb.active
        for r in ws.iter_rows(values_only=True):
            rows.append(["" if c is None else str(c).strip() for c in r])
        wb.close()
    else:
        raw_bytes = bom_path.read_bytes()
        decoded = None
        for enc in ("utf-8-sig", "utf-16", "gb18030", "latin-1"):
            try:
                decoded = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        decoded = decoded or raw_bytes.decode("utf-8", errors="replace")
        sample = decoded[:4096]
        delim = "\t" if sample.count("\t") > sample.count(",") else ","
        for r in csv.reader(decoded.splitlines(), delimiter=delim):
            rows.append([c.strip() for c in r])

    header_idx = None
    col_map: dict[str, int] = {}
    for idx, r in enumerate(rows[:20]):
        low = [c.lower().strip() for c in r]
        if any(c in _DES_HEADERS for c in low):
            header_idx = idx
            for ci, cname in enumerate(low):
                if cname in _DES_HEADERS and "des" not in col_map:
                    col_map["des"] = ci
                elif cname in _MPN_HEADERS and "mpn" not in col_map:
                    col_map["mpn"] = ci
                elif cname in _LCSC_HEADERS and "lcsc" not in col_map:
                    col_map["lcsc"] = ci
                elif cname in _MFR_HEADERS and "manufacturer" not in col_map:
                    col_map["manufacturer"] = ci
                elif cname in _VAL_HEADERS and "value" not in col_map:
                    col_map["value"] = ci
                elif cname in _FP_HEADERS and "footprint" not in col_map:
                    col_map["footprint"] = ci
            break

    if header_idx is None or "des" not in col_map:
        raise ValueError(f"Could not locate Designator header in external BOM: {bom_path}")

    by_ref: dict[str, dict[str, str]] = {}
    for r in rows[header_idx + 1:]:
        if not r or col_map["des"] >= len(r):
            continue
        refs = _split_designators(r[col_map["des"]])
        if not refs:
            continue
        rec = {
            k: (r[ci].strip() if ci < len(r) else "")
            for k, ci in col_map.items()
            if k != "des"
        }
        for ref in refs:
            by_ref[ref] = rec
    return by_ref


# ---------------------------------------------------------------------------
# 1. Footprint & PCB 1 um Fake Thru-Hole -> SMD Sanitizer
# ---------------------------------------------------------------------------

def _footprint_has_custom_paste(fp_node: SList) -> bool:
    for ghead in ("fp_poly", "fp_rect", "fp_circle"):
        for g in find_children(fp_node, ghead):
            lyr = find_first_child(g, "layer")
            if lyr and len(lyr.items) >= 2 and token_str(lyr.items[1]).endswith(".Paste"):
                return True
    return False


def _drill_diameter_mm(pad_node: SList) -> tuple[SList | None, float | None]:
    dnode = find_first_child(pad_node, "drill")
    if not dnode:
        return None, None
    nums: list[float] = []
    for it in dnode.items[1:]:
        if isinstance(it, SToken) and not it.quoted:
            try:
                nums.append(float(it.value))
            except ValueError:
                continue
    if not nums:
        return dnode, None
    return dnode, min(nums)


def _rewrite_footprint_pads(
    text: str,
    fp_node: SList,
    *,
    is_board_instance: bool,
    pad_truth: dict | None,
    micro_hole_threshold_mm: float,
    stats: dict[str, Any],
) -> list[tuple[int, int, str]]:
    edits: list[tuple[int, int, str]] = []
    fp_lib_id = token_str(fp_node.items[1]) if len(fp_node.items) >= 2 else ""
    fp_short = fp_lib_id.split(":", 1)[-1] if ":" in fp_lib_id else fp_lib_id

    layer_node = find_first_child(fp_node, "layer")
    comp_layer = token_str(layer_node.items[1], "F.Cu") if layer_node and len(layer_node.items) >= 2 else "F.Cu"
    is_back = comp_layer == "B.Cu"
    cu_layer = "B.Cu" if is_back else "F.Cu"
    paste_layer = "B.Paste" if is_back else "F.Paste"
    mask_layer = "B.Mask" if is_back else "F.Mask"

    props = get_prop_map(fp_node)
    ref = props["Reference"][1].value.strip() if "Reference" in props else ""
    has_custom_paste = _footprint_has_custom_paste(fp_node)

    pads = find_children(fp_node, "pad")
    final_pad_types: list[str] = []

    for pad in pads:
        if len(pad.items) < 4:
            continue
        pnum_tok = pad.items[1]
        ptype_tok = pad.items[2]
        pnum = token_str(pnum_tok)
        ptype = token_str(ptype_tok)
        dnode, drill_mm = _drill_diameter_mm(pad)

        should_convert = False
        skip_reason = None
        if ptype in ("thru_hole", "np_thru_hole") and dnode is not None and drill_mm is not None and 0.0 < drill_mm <= micro_hole_threshold_mm:
            if pad_truth is not None:
                comp_truth = (pad_truth.get("components") or {}).get(ref, {}).get(pnum) if is_board_instance and ref else None
                fp_truth = (pad_truth.get("footprints") or {}).get(fp_short, {}).get(pnum)
                t_rec = comp_truth or fp_truth
                if t_rec is not None:
                    if t_rec.get("is_smd"):
                        should_convert = True
                    elif t_rec.get("is_micro_hole_anomaly"):
                        skip_reason = "native_multilayer_micro_hole"
                    else:
                        skip_reason = "native_has_real_hole_or_multilayer"
                else:
                    # Check free pads by coordinate if unreferenced footprint
                    if comp_layer in ("F.Cu", "B.Cu") and (is_board_instance or not pad_truth.get("footprints")):
                        should_convert = True
            else:
                if comp_layer in ("F.Cu", "B.Cu"):
                    should_convert = True

        if skip_reason == "native_multilayer_micro_hole":
            stats["skipped_multilayer_micro_holes"].append({
                "ref": ref or fp_short,
                "pad": pnum,
                "drill_mm": drill_mm,
                "reason": skip_reason,
            })

        if should_convert:
            pad_edits: list[tuple[int, int, str]] = []
            pad_edits.append((ptype_tok.start - pad.start, ptype_tok.end - pad.start, "smd"))
            # Remove (drill ...) and (remove_unused_layers ...) and (zone_layer_connections ...)
            for rm_head in ("drill", "remove_unused_layers"):
                for rm_node in find_children(pad, rm_head):
                    rm_s = rm_node.start - pad.start
                    rm_e = rm_node.end - pad.start
                    # Consume leading whitespace/newline on that line cleanly
                    pad_local = text[pad.start:pad.end]
                    line_s = pad_local.rfind("\n", 0, rm_s)
                    if line_s >= 0 and pad_local[line_s + 1:rm_s].strip(" \t") == "":
                        rm_s = line_s
                    pad_edits.append((rm_s, rm_e, ""))
            layers_node = find_first_child(pad, "layers")
            if layers_node is not None:
                target_layers = (
                    f'(layers "{cu_layer}" "{mask_layer}")'
                    if has_custom_paste
                    else f'(layers "{cu_layer}" "{paste_layer}" "{mask_layer}")'
                )
                pad_edits.append((layers_node.start - pad.start, layers_node.end - pad.start, target_layers))

            new_pad_text = apply_span_edits(text[pad.start:pad.end], pad_edits)
            edits.append((pad.start, pad.end, new_pad_text))
            final_pad_types.append("smd")
            if is_board_instance:
                stats["pcb_pads_restored_to_smd"] += 1
            else:
                stats["lib_pads_restored_to_smd"] += 1
        else:
            final_pad_types.append(ptype)

    # Restore missing (attr smd | through_hole) on footprint
    attr_node = find_first_child(fp_node, "attr")
    if attr_node is None and final_pad_types:
        inferred_attr = None
        if any(t == "thru_hole" for t in final_pad_types):
            inferred_attr = "through_hole"
        elif any(t == "smd" for t in final_pad_types):
            inferred_attr = "smd"
        if inferred_attr:
            anchor = find_first_child(fp_node, "at") or layer_node
            if anchor is not None:
                indent = _indent_of(text, anchor.start)
                edits.append((anchor.end, anchor.end, f"\n{indent}(attr {inferred_attr})"))
                if is_board_instance:
                    stats["pcb_footprints_attr_added"] += 1
                else:
                    stats["lib_footprints_attr_added"] += 1

    return edits


# ---------------------------------------------------------------------------
# 2. Schematic Connectivity, Short-Symbol Bridging, Case Unification & BOM Props
# ---------------------------------------------------------------------------

IU_PER_MM = 10000

_ANGLE_TRANSFORM = {
    0: (1, 0, 0, 1),
    90: (0, 1, -1, 0),
    180: (-1, 0, 0, -1),
    270: (0, -1, 1, 0),
}


def _to_iu(mm: float) -> int:
    v = mm * IU_PER_MM
    return int(v + 0.5) if v >= 0 else int(v - 0.5)


def _point_on_seg_iu(p: tuple[int, int], a: tuple[int, int], b: tuple[int, int]) -> bool:
    px, py = p
    ax, ay = a
    bx, by = b
    sx, sy = bx - ax, by - ay
    vx, vy = px - ax, py - ay
    if sx * vy - sy * vx != 0:
        return False
    return 0 <= sx * vx + sy * vy <= sx * sx + sy * sy


class _UF:
    def __init__(self) -> None:
        self.parent: dict[Any, Any] = {}

    def add(self, x: Any) -> Any:
        if x not in self.parent:
            self.parent[x] = x
        return x

    def find(self, x: Any) -> Any:
        self.add(x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _parse_lib_symbols(sch_root: SList) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    lib_node = find_first_child(sch_root, "lib_symbols")
    if not lib_node:
        return out
    for sym in find_children(lib_node, "symbol"):
        if len(sym.items) < 2:
            continue
        lib_id = token_str(sym.items[1])
        is_power = find_first_child(sym, "power") is not None
        pins: list[dict[str, Any]] = []
        for sub in find_children(sym, "symbol"):
            for pnode in find_children(sub, "pin"):
                at = find_first_child(pnode, "at")
                num_node = find_first_child(pnode, "number")
                if at and len(at.items) >= 3:
                    pins.append({
                        "number": token_str(num_node.items[1]) if num_node and len(num_node.items) >= 2 else "",
                        "x": float(token_str(at.items[1], "0")),
                        "y": float(token_str(at.items[2], "0")),
                    })
        out[lib_id] = {"is_power": is_power, "pins": pins}
    return out


def _placed_symbol_pins(sym_node: SList, lib_def: dict[str, Any]) -> list[dict[str, Any]]:
    at_node = find_first_child(sym_node, "at")
    if not at_node or len(at_node.items) < 3:
        return []
    cx = float(token_str(at_node.items[1], "0"))
    cy = float(token_str(at_node.items[2], "0"))
    angle = int(float(token_str(at_node.items[3], "0"))) if len(at_node.items) >= 4 else 0
    mirror_node = find_first_child(sym_node, "mirror")
    mirror_vals = {token_str(it) for it in (mirror_node.items[1:] if mirror_node else [])}
    mirror_x = "x" in mirror_vals
    mirror_y = "y" in mirror_vals

    x1, y1, x2, y2 = _ANGLE_TRANSFORM.get(angle % 360, (1, 0, 0, 1))
    if mirror_x:
        x1, y1, x2, y2 = x1, y1, -x2, -y2
    if mirror_y:
        x1, y1, x2, y2 = -x1, -y1, x2, y2

    placed_pins = []
    for p in lib_def.get("pins", []):
        px, py = p["x"], p["y"]
        rpx = x1 * px - y1 * py
        rpy = -x2 * px + y2 * py
        wx = round(cx + rpx, 4)
        wy = round(cy - rpy, 4)
        placed_pins.append({"number": p["number"], "x": wx, "y": wy, "pt_iu": (_to_iu(wx), _to_iu(wy))})
    return placed_pins


def _fmt_coord(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _collect_pcb_nets(pcb_roots: list[SToken | SList]) -> tuple[set[str], Counter[str]]:
    nets: set[str] = set()
    counts: Counter[str] = Counter()
    if not pcb_roots or not isinstance(pcb_roots[0], SList):
        return nets, counts
    root = pcb_roots[0]
    for nnode in find_children(root, "net"):
        # KiCad 8/9: (net 1 "AGND"), KiCad 10 (if top-level): (net "AGND")
        if len(nnode.items) >= 3 and isinstance(nnode.items[2], SToken):
            nm = nnode.items[2].value
            if nm:
                nets.add(nm)
        elif len(nnode.items) == 2 and isinstance(nnode.items[1], SToken) and nnode.items[1].quoted:
            nm = nnode.items[1].value
            if nm:
                nets.add(nm)

    def _walk(node: SList) -> None:
        for ch in node.items[1:]:
            if not isinstance(ch, SList):
                continue
            h = ch.head
            if h == "net":
                if len(ch.items) >= 3 and isinstance(ch.items[2], SToken):
                    nm = ch.items[2].value
                    if nm:
                        nets.add(nm)
                        counts[nm] += 1
                elif len(ch.items) == 2 and isinstance(ch.items[1], SToken) and ch.items[1].quoted:
                    nm = ch.items[1].value
                    if nm:
                        nets.add(nm)
                        counts[nm] += 1
            elif h == "net_name" and len(ch.items) >= 2 and isinstance(ch.items[1], SToken):
                nm = ch.items[1].value
                if nm:
                    nets.add(nm)
                    counts[nm] += 1
            elif h in ("footprint", "pad", "segment", "arc", "via", "zone"):
                _walk(ch)

    _walk(root)
    return nets, counts


def sanitize_schematic_and_nets(
    sch_text: str,
    pcb_nets: set[str],
    pcb_net_counts: Counter[str],
    pad_truth: dict | None,
    ext_bom: dict[str, dict[str, str]],
    stats: dict[str, Any],
) -> tuple[str, dict[str, str]]:
    """Sanitize .kicad_sch and return (updated_sch_text, global_case_rename_map)."""
    roots = parse_sexp_spans(sch_text)
    if not roots or not isinstance(roots[0], SList) or roots[0].head != "kicad_sch":
        return sch_text, {}
    root = roots[0]
    lib_syms = _parse_lib_symbols(root)

    wires_iu: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for w in find_children(root, "wire"):
        pts = find_first_child(w, "pts")
        if not pts:
            continue
        xys = find_children(pts, "xy")
        if len(xys) >= 2 and len(xys[0].items) >= 3 and len(xys[1].items) >= 3:
            p1 = (_to_iu(float(token_str(xys[0].items[1]))), _to_iu(float(token_str(xys[0].items[2]))))
            p2 = (_to_iu(float(token_str(xys[1].items[1]))), _to_iu(float(token_str(xys[1].items[2]))))
            wires_iu.append((p1, p2))

    # Collect labels & power symbols with their token spans
    net_tokens: list[dict[str, Any]] = []
    for lhead in ("label", "global_label", "hierarchical_label"):
        for lnode in find_children(root, lhead):
            if len(lnode.items) >= 2 and isinstance(lnode.items[1], SToken):
                at = find_first_child(lnode, "at")
                if at and len(at.items) >= 3:
                    pt = (_to_iu(float(token_str(at.items[1]))), _to_iu(float(token_str(at.items[2]))))
                    net_tokens.append({
                        "kind": lhead,
                        "name": lnode.items[1].value,
                        "token": lnode.items[1],
                        "pt_iu": pt,
                    })

    virtual_short_nodes: list[dict[str, Any]] = []
    real_symbol_nodes: list[tuple[str, SList, dict[str, tuple[SList, SToken]]]] = []

    for snode in find_children(root, "symbol"):
        lid_node = find_first_child(snode, "lib_id")
        lib_id = token_str(lid_node.items[1]) if lid_node and len(lid_node.items) >= 2 else ""
        lib_def = lib_syms.get(lib_id, {"is_power": False, "pins": []})
        props = get_prop_map(snode)
        ref = props["Reference"][1].value.strip() if "Reference" in props else ""
        val_tok = props["Value"][1] if "Value" in props else None
        fp_val = props["Footprint"][1].value.strip() if "Footprint" in props else ""

        is_short = (
            "short-symbol" in lib_id.lower()
            or (ref == "?" and len(lib_def.get("pins", [])) == 2 and fp_val.endswith(":"))
        )
        if is_short:
            pins = _placed_symbol_pins(snode, lib_def)
            if len(pins) == 2:
                u_node = find_first_child(snode, "uuid")
                u_str = token_str(u_node.items[1]) if u_node and len(u_node.items) >= 2 else str(uuid.uuid4())
                virtual_short_nodes.append({
                    "node": snode,
                    "lib_id": lib_id,
                    "uuid": u_str,
                    "pin1": pins[0],
                    "pin2": pins[1],
                })
            continue

        if lib_def.get("is_power"):
            pins = _placed_symbol_pins(snode, lib_def)
            if pins and val_tok is not None and val_tok.value:
                net_tokens.append({
                    "kind": "power_symbol",
                    "name": val_tok.value,
                    "token": val_tok,
                    "pt_iu": pins[0]["pt_iu"],
                })
            continue

        if ref and not ref.startswith("#") and not ref.endswith("?"):
            real_symbol_nodes.append((ref, snode, props))

    # Build pre-bridge connectivity UF
    def _build_uf(extra_bridges: list[tuple[tuple[int, int], tuple[int, int]]]) -> _UF:
        uf = _UF()
        all_segs = wires_iu + extra_bridges
        all_pts: set[tuple[int, int]] = set()
        for a, b in all_segs:
            all_pts.add(a)
            all_pts.add(b)
            uf.union(a, b)
        for nt in net_tokens:
            all_pts.add(nt["pt_iu"])
            uf.add(nt["pt_iu"])
        for vs in virtual_short_nodes:
            all_pts.add(vs["pin1"]["pt_iu"])
            all_pts.add(vs["pin2"]["pt_iu"])
            uf.add(vs["pin1"]["pt_iu"])
            uf.add(vs["pin2"]["pt_iu"])

        # Connect T-junctions & labels lying on wire interiors
        pts_list = list(all_pts)
        for a, b in all_segs:
            xmin, xmax = (a[0], b[0]) if a[0] <= b[0] else (b[0], a[0])
            ymin, ymax = (a[1], b[1]) if a[1] <= b[1] else (b[1], a[1])
            for p in pts_list:
                if xmin <= p[0] <= xmax and ymin <= p[1] <= ymax and p != a and p != b:
                    if _point_on_seg_iu(p, a, b):
                        uf.union(p, a)

        # Same-name labels / power symbols on this sheet join
        by_name: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for nt in net_tokens:
            by_name[nt["name"]].append(nt["pt_iu"])
        for pts in by_name.values():
            first = pts[0]
            for other in pts[1:]:
                uf.union(first, other)
        return uf

    uf_before = _build_uf([])
    names_by_root_before: dict[Any, set[str]] = defaultdict(set)
    for nt in net_tokens:
        names_by_root_before[uf_before.find(nt["pt_iu"])].add(nt["name"])

    bridges_iu = [(vs["pin1"]["pt_iu"], vs["pin2"]["pt_iu"]) for vs in virtual_short_nodes]
    uf_after = _build_uf(bridges_iu)

    edits: list[tuple[int, int, str]] = []
    short_uuids: set[str] = set()
    for vs in virtual_short_nodes:
        snode = vs["node"]
        p1, p2 = vs["pin1"], vs["pin2"]
        n1 = sorted(names_by_root_before.get(uf_before.find(p1["pt_iu"]), set()))
        n2 = sorted(names_by_root_before.get(uf_before.find(p2["pt_iu"]), set()))
        indent = _indent_of(sch_text, snode.start)
        wire_sexp = (
            f"(wire\n"
            f"{indent}\t(pts\n"
            f"{indent}\t\t(xy {_fmt_coord(p1['x'])} {_fmt_coord(p1['y'])}) "
            f"(xy {_fmt_coord(p2['x'])} {_fmt_coord(p2['y'])})\n"
            f"{indent}\t)\n"
            f"{indent}\t(stroke\n"
            f"{indent}\t\t(width 0)\n"
            f"{indent}\t\t(type default)\n"
            f"{indent}\t)\n"
            f'{indent}\t(uuid "{vs["uuid"]}")\n'
            f"{indent})"
        )
        edits.append((snode.start, snode.end, wire_sexp))
        short_uuids.add(vs["uuid"])
        stats["bridged_virtual_shorts"].append({
            "lib_id": vs["lib_id"],
            "uuid": vs["uuid"],
            "pin1_xy_mm": [p1["x"], p1["y"]],
            "pin2_xy_mm": [p2["x"], p2["y"]],
            "side1_nets": n1,
            "side2_nets": n2,
        })

    # Remove orphaned '?' entries in top-level (symbol_instances ...) if present
    sym_inst_node = find_first_child(root, "symbol_instances")
    if sym_inst_node and virtual_short_nodes:
        for pnode in find_children(sym_inst_node, "path"):
            ref_node = find_first_child(pnode, "reference")
            path_val = token_str(pnode.items[1]) if len(pnode.items) >= 2 else ""
            if ref_node and len(ref_node.items) >= 2 and token_str(ref_node.items[1]) == "?":
                if any(u in path_val for u in short_uuids):
                    edits.append((pnode.start, pnode.end, ""))

    # Determine canonical net names for bridged multi-name equivalence classes
    declared_native_nets = set((pad_truth or {}).get("declared_pcb_nets") or [])
    all_pcb_nets = pcb_nets | declared_native_nets
    pcb_lower_map: dict[str, list[str]] = defaultdict(list)
    for pn in sorted(all_pcb_nets):
        pcb_lower_map[pn.lower()].append(pn)

    tokens_by_after_root: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for nt in net_tokens:
        tokens_by_after_root[uf_after.find(nt["pt_iu"])].append(nt)

    token_rename_targets: dict[tuple[int, int], str] = {}
    for aroot, tlist in tokens_by_after_root.items():
        distinct = sorted({t["name"] for t in tlist if t["name"]})
        if len(distinct) <= 1:
            continue
        exact_pcb = [nm for nm in distinct if nm in all_pcb_nets]
        if len(exact_pcb) == 1:
            canon = exact_pcb[0]
        elif len(exact_pcb) > 1:
            canon = max(exact_pcb, key=lambda nm: (pcb_net_counts[nm], nm))
        else:
            ci_matches = []
            for nm in distinct:
                if nm.lower() in pcb_lower_map:
                    ci_matches.extend(pcb_lower_map[nm.lower()])
            if len(set(ci_matches)) == 1:
                canon = ci_matches[0]
            else:
                canon = distinct[0]

        aliases = [nm for nm in distinct if nm != canon]
        for t in tlist:
            if t["name"] != canon:
                tok = t["token"]
                token_rename_targets[(tok.start, tok.end)] = canon
                t["effective_name"] = canon

        # Flag star-ground / Kelvin-sense collapses explicitly for engineering review
        is_kelvin_or_ground = any(
            any(k in nm.upper() for k in ("GND", "SN", "SP", "SH", "SENSE", "KELVIN"))
            for nm in distinct
        )
        stats["net_alias_unifications"].append({
            "canonical_net": canon,
            "merged_aliases": aliases,
            "all_bridged_names": distinct,
            "design_intent_note": (
                "Collapsed EasyEDA Short-Symbol net-tie into single PCB net; verify Kelvin-sense / star-ground layout topology manually."
                if is_kelvin_or_ground
                else "Unified bridged rail aliases to match physical PCB net."
            ),
        })

    # 3. Case-insensitive split unification across schematic + PCB
    effective_sch_names = {
        t.get("effective_name", t["name"]) for t in net_tokens if t.get("effective_name", t["name"])
    }
    combined_nets = effective_sch_names | all_pcb_nets
    by_lower: dict[str, list[str]] = defaultdict(list)
    for nm in sorted(combined_nets):
        by_lower[nm.lower()].append(nm)

    case_rename_map: dict[str, str] = {}
    native_case_canon = {
        v: cs["canonical"]
        for cs in (pad_truth or {}).get("case_splits", [])
        for v in cs.get("variants", [])
    }
    for low_k, variants in sorted(by_lower.items()):
        if len(variants) <= 1:
            continue
        if any(v in native_case_canon for v in variants):
            canon = next(native_case_canon[v] for v in variants if v in native_case_canon)
        else:
            in_pcb = [v for v in variants if v in all_pcb_nets]
            pool = in_pcb if in_pcb else variants
            canon = max(pool, key=lambda v: (pcb_net_counts[v], v))
        for v in variants:
            if v != canon:
                case_rename_map[v] = canon
        stats["case_splits_unified"].append({
            "variants": variants,
            "canonical_net": canon,
        })

    for nt in net_tokens:
        tok = nt["token"]
        cur_name = token_rename_targets.get((tok.start, tok.end), nt["name"])
        final_name = case_rename_map.get(cur_name, cur_name)
        if final_name != nt["name"]:
            edits.append((tok.start, tok.end, quote_sexp_str(final_name)))

    # 4. Component property normalization (MPN / LCSC / Manufacturer / Value)
    native_meta = (pad_truth or {}).get("component_metadata") or {}
    for ref, snode, props in real_symbol_nodes:
        nm_rec = native_meta.get(ref) or {}
        bom_rec = ext_bom.get(ref) or {}

        cur_mpn = (
            (props["MPN"][1].value.strip() if "MPN" in props else "")
            or (props["Manufacturer Part"][1].value.strip() if "Manufacturer Part" in props else "")
            or str(nm_rec.get("mpn") or "").strip()
            or str(bom_rec.get("mpn") or "").strip()
        )
        cur_lcsc = (
            (props["LCSC"][1].value.strip() if "LCSC" in props else "")
            or (props["Supplier Part"][1].value.strip() if "Supplier Part" in props else "")
            or str(nm_rec.get("lcsc") or "").strip()
            or str(bom_rec.get("lcsc") or "").strip()
        )
        cur_mfr = (
            (props["Manufacturer"][1].value.strip() if "Manufacturer" in props else "")
            or str(nm_rec.get("manufacturer") or "").strip()
            or str(bom_rec.get("manufacturer") or "").strip()
        )
        cur_val = props["Value"][1].value.strip() if "Value" in props else ""
        fill_val = str(bom_rec.get("value") or nm_rec.get("value") or cur_mpn).strip()

        if "Value" in props and not cur_val and fill_val:
            vtok = props["Value"][1]
            edits.append((vtok.start, vtok.end, quote_sexp_str(fill_val)))
            stats["properties_backfilled"] += 1
        if "Manufacturer Part" in props and not props["Manufacturer Part"][1].value.strip() and cur_mpn:
            mtok = props["Manufacturer Part"][1]
            edits.append((mtok.start, mtok.end, quote_sexp_str(cur_mpn)))
        if "Supplier Part" in props and not props["Supplier Part"][1].value.strip() and cur_lcsc:
            ltok = props["Supplier Part"][1]
            edits.append((ltok.start, ltok.end, quote_sexp_str(cur_lcsc)))
        if "Manufacturer" in props and not props["Manufacturer"][1].value.strip() and cur_mfr:
            ftok = props["Manufacturer"][1]
            edits.append((ftok.start, ftok.end, quote_sexp_str(cur_mfr)))

        # Append hidden MPN / LCSC properties if absent so KiCad BOM & lifecycle auditors read them directly
        anchor_prop = (
            props.get("Manufacturer Part", props.get("Footprint", props.get("Value")))[0]
            if any(k in props for k in ("Manufacturer Part", "Footprint", "Value"))
            else None
        )
        at_node = find_first_child(snode, "at")
        px = token_str(at_node.items[1], "0") if at_node and len(at_node.items) >= 3 else "0"
        py = token_str(at_node.items[2], "0") if at_node and len(at_node.items) >= 3 else "0"

        extra_props: list[str] = []
        if anchor_prop is not None:
            p_indent = _indent_of(sch_text, anchor_prop.start)
            if "MPN" not in props and cur_mpn:
                extra_props.append(
                    f'\n{p_indent}(property "MPN" {quote_sexp_str(cur_mpn)} (at {px} {py} 0) (hide yes) '
                    f"(effects (font (size 1.27 1.27))))"
                )
                stats["mpn_properties_added"] += 1
            elif "MPN" in props and not props["MPN"][1].value.strip() and cur_mpn:
                edits.append((props["MPN"][1].start, props["MPN"][1].end, quote_sexp_str(cur_mpn)))
                stats["mpn_properties_added"] += 1

            if "LCSC" not in props and cur_lcsc:
                extra_props.append(
                    f'\n{p_indent}(property "LCSC" {quote_sexp_str(cur_lcsc)} (at {px} {py} 0) (hide yes) '
                    f"(effects (font (size 1.27 1.27))))"
                )
                stats["lcsc_properties_added"] += 1
            elif "LCSC" in props and not props["LCSC"][1].value.strip() and cur_lcsc:
                edits.append((props["LCSC"][1].start, props["LCSC"][1].end, quote_sexp_str(cur_lcsc)))
                stats["lcsc_properties_added"] += 1

            if extra_props:
                edits.append((anchor_prop.end, anchor_prop.end, "".join(extra_props)))

    return apply_span_edits(sch_text, edits), case_rename_map


def sanitize_pcb_file(
    pcb_text: str,
    pad_truth: dict | None,
    ext_bom: dict[str, dict[str, str]],
    case_rename_map: dict[str, str],
    micro_hole_threshold_mm: float,
    stats: dict[str, Any],
) -> str:
    # Step A: Rewrite footprints (1um pads -> smd, add (attr smd|through_hole), backfill empty Value)
    roots = parse_sexp_spans(pcb_text)
    if not roots or not isinstance(roots[0], SList) or roots[0].head != "kicad_pcb":
        return pcb_text
    root = roots[0]

    fp_edits: list[tuple[int, int, str]] = []
    native_meta = (pad_truth or {}).get("component_metadata") or {}
    for fp in find_children(root, "footprint"):
        fp_edits.extend(
            _rewrite_footprint_pads(
                pcb_text,
                fp,
                is_board_instance=True,
                pad_truth=pad_truth,
                micro_hole_threshold_mm=micro_hole_threshold_mm,
                stats=stats,
            )
        )
        props = get_prop_map(fp)
        ref = props["Reference"][1].value.strip() if "Reference" in props else ""
        if ref and "Value" in props and not props["Value"][1].value.strip():
            nm_rec = native_meta.get(ref) or {}
            bom_rec = ext_bom.get(ref) or {}
            fill_val = str(
                bom_rec.get("value") or nm_rec.get("value") or bom_rec.get("mpn") or nm_rec.get("mpn") or ""
            ).strip()
            if fill_val:
                vtok = props["Value"][1]
                fp_edits.append((vtok.start, vtok.end, quote_sexp_str(fill_val)))

    stage1_text = apply_span_edits(pcb_text, fp_edits)
    if not case_rename_map:
        return stage1_text

    # Step B: Apply case_rename_map across KiCad 8/9 numeric nets and KiCad 10 string nets
    roots2 = parse_sexp_spans(stage1_text)
    root2 = roots2[0]
    assert isinstance(root2, SList)
    net_edits: list[tuple[int, int, str]] = []

    # Map numeric IDs if KiCad 8/9 top-level (net <id> "<name>") is present
    canon_name_to_id: dict[str, str] = {}
    id_remap: dict[str, str] = {}
    seen_top_net_names: set[str] = set()

    for nnode in find_children(root2, "net"):
        if len(nnode.items) >= 3 and isinstance(nnode.items[1], SToken) and isinstance(nnode.items[2], SToken):
            nid = nnode.items[1].value
            nm = nnode.items[2].value
            target = case_rename_map.get(nm, nm)
            if target == nm:
                canon_name_to_id[target] = nid
    for nnode in find_children(root2, "net"):
        if len(nnode.items) >= 3 and isinstance(nnode.items[1], SToken) and isinstance(nnode.items[2], SToken):
            nid = nnode.items[1].value
            nm = nnode.items[2].value
            target = case_rename_map.get(nm, nm)
            if target in canon_name_to_id and canon_name_to_id[target] != nid:
                id_remap[nid] = canon_name_to_id[target]
                net_edits.append((nnode.start, nnode.end, ""))
            elif target != nm:
                canon_name_to_id[target] = nid
                net_edits.append((nnode.items[2].start, nnode.items[2].end, quote_sexp_str(target)))
        elif len(nnode.items) == 2 and isinstance(nnode.items[1], SToken) and nnode.items[1].quoted:
            nm = nnode.items[1].value
            target = case_rename_map.get(nm, nm)
            if target in seen_top_net_names:
                net_edits.append((nnode.start, nnode.end, ""))
            else:
                seen_top_net_names.add(target)
                if target != nm:
                    net_edits.append((nnode.items[1].start, nnode.items[1].end, quote_sexp_str(target)))

    def _walk_pcb_nets(node: SList, is_root: bool = False) -> None:
        for ch in node.items[1:]:
            if not isinstance(ch, SList):
                continue
            h = ch.head
            if h == "net" and not is_root:
                if len(ch.items) >= 3 and isinstance(ch.items[1], SToken) and isinstance(ch.items[2], SToken):
                    nid_tok, nm_tok = ch.items[1], ch.items[2]
                    if nid_tok.value in id_remap:
                        net_edits.append((nid_tok.start, nid_tok.end, id_remap[nid_tok.value]))
                    if nm_tok.value in case_rename_map:
                        net_edits.append((nm_tok.start, nm_tok.end, quote_sexp_str(case_rename_map[nm_tok.value])))
                elif len(ch.items) == 2 and isinstance(ch.items[1], SToken):
                    tok = ch.items[1]
                    if tok.quoted and tok.value in case_rename_map:
                        net_edits.append((tok.start, tok.end, quote_sexp_str(case_rename_map[tok.value])))
                    elif not tok.quoted and tok.value in id_remap:
                        net_edits.append((tok.start, tok.end, id_remap[tok.value]))
            elif h == "net_name" and len(ch.items) >= 2 and isinstance(ch.items[1], SToken):
                tok = ch.items[1]
                if tok.value in case_rename_map:
                    net_edits.append((tok.start, tok.end, quote_sexp_str(case_rename_map[tok.value])))
            elif h in ("footprint", "pad", "segment", "arc", "via", "zone"):
                _walk_pcb_nets(ch, False)

    _walk_pcb_nets(root2, is_root=True)
    return apply_span_edits(stage1_text, net_edits)


def render_sanitization_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        "# LCEDA -> KiCad Sanitization Report",
        "",
        f"- **Source KiCad Project**: `{report['input_dir']}`",
        f"- **Sanitized Output Project**: `{report['output_dir']}`",
        f"- **Native `.epro2` Truth Used**: `{report.get('epro2_source') or 'None (standalone heuristic mode)'}`",
        f"- **External BOM Merged**: `{report.get('external_bom') or 'None'}`",
        "",
        "## Summary Metrics",
        "",
        f"- PCB pads restored from fake `<= {report['micro_hole_threshold_mm']} mm` thru-hole to `smd`: **{s['pcb_pads_restored_to_smd']}**",
        f"- `.pretty` library pads restored to `smd`: **{s['lib_pads_restored_to_smd']}**",
        f"- Footprints annotated with `(attr smd | through_hole)`: **{s['pcb_footprints_attr_added']}** PCB / **{s['lib_footprints_attr_added']}** library",
        f"- Schematic `Short-Symbol` virtual net-ties bridged with wires: **{len(s['bridged_virtual_shorts'])}**",
        f"- Bridged net alias groups unified to canonical PCB nets: **{len(s['net_alias_unifications'])}**",
        f"- Case-insensitive split net groups unified: **{len(s['case_splits_unified'])}**",
        f"- Component `MPN` / `LCSC` / `Value` fields populated: **MPN={s['mpn_properties_added']}**, **LCSC={s['lcsc_properties_added']}**, **Value={s['properties_backfilled']}**",
        "",
    ]
    if s["net_alias_unifications"]:
        lines.extend(["## Collapsed Virtual-Short Net Aliases (Review Topology Manually)", ""])
        for item in s["net_alias_unifications"]:
            lines.append(
                f"- `{item['merged_aliases']}` -> **`{item['canonical_net']}`**: {item['design_intent_note']}"
            )
        lines.append("")
    if s["case_splits_unified"]:
        lines.extend(["## Case-Split Nets Unified", ""])
        for cs in s["case_splits_unified"]:
            lines.append(f"- `{cs['variants']}` -> **`{cs['canonical_net']}`**")
        lines.append("")
    if s["skipped_multilayer_micro_holes"]:
        lines.extend(["## Skipped Multi-Layer Micro-Hole Pads (Requires Manual DFM Decision)", ""])
        for sk in s["skipped_multilayer_micro_holes"]:
            lines.append(f"- `{sk['ref']}` pad `{sk['pad']}` (`drill={sk['drill_mm']} mm`): `{sk['reason']}`")
        lines.append("")
    return "\n".join(lines)


def _force_rmtree(target: Path) -> None:
    import stat

    def _on_rm_err(func, path, _exc):
        os.chmod(path, stat.S_IWRITE)
        func(path)

    shutil.rmtree(target, onerror=_on_rm_err)


def sanitize_project(
    input_dir: Path,
    output_dir: Path,
    *,
    in_place: bool = False,
    epro2_path: Path | None = None,
    board_selector: str | None = None,
    pad_truth_path: Path | None = None,
    merge_bom_path: Path | None = None,
    micro_hole_threshold_mm: float = 0.005,
) -> dict[str, Any]:
    input_dir = input_dir.resolve()
    output_dir = input_dir if in_place else output_dir.resolve()

    if not in_place:
        if output_dir.exists():
            _force_rmtree(output_dir)
        shutil.copytree(input_dir, output_dir, ignore=shutil.ignore_patterns(".history", ".git"))

    pad_truth: dict | None = None
    if pad_truth_path:
        pad_truth = json.loads(pad_truth_path.read_text(encoding="utf-8"))
    elif epro2_path:
        import epru_extract  # type: ignore

        project_name, docs = epru_extract.parse_epru_documents(epro2_path)
        boards = epru_extract.discover_boards(docs)
        if board_selector:
            b_cfg = epru_extract.match_board(boards, board_selector)
        elif len(boards) == 1:
            b_cfg = boards[0]
        else:
            # Try matching KiCad stem against board/schematic title automatically
            pcb_files = list(output_dir.glob("*.kicad_pcb"))
            stem = pcb_files[0].stem if pcb_files else output_dir.name
            b_cfg = epru_extract.match_board(boards, stem)

        devices = {}
        footprints = {}
        for u, d in docs.items():
            if d["docType"] == "DEVICE":
                devices[u] = next(iter(d["items"].get("META", {}).values()), {})
            elif d["docType"] == "FOOTPRINT":
                footprints[u] = {
                    "meta": next(iter(d["items"].get("META", {}).values()), {}),
                    "pads": list(d["items"].get("PAD", {}).values()),
                }
        native_dir = output_dir / "_native_truth"
        epru_extract.extract_board_bundle(project_name, docs, b_cfg, devices, footprints, native_dir)
        pt_file = native_dir / "pad_truth.json"
        if pt_file.exists():
            pad_truth = json.loads(pt_file.read_text(encoding="utf-8"))

    ext_bom = load_external_bom(merge_bom_path) if merge_bom_path else {}

    stats: dict[str, Any] = {
        "pcb_pads_restored_to_smd": 0,
        "lib_pads_restored_to_smd": 0,
        "pcb_footprints_attr_added": 0,
        "lib_footprints_attr_added": 0,
        "bridged_virtual_shorts": [],
        "net_alias_unifications": [],
        "case_splits_unified": [],
        "skipped_multilayer_micro_holes": [],
        "mpn_properties_added": 0,
        "lcsc_properties_added": 0,
        "properties_backfilled": 0,
    }

    pcb_files = sorted(output_dir.glob("*.kicad_pcb"))
    sch_files = sorted(output_dir.glob("*.kicad_sch"))

    pcb_nets: set[str] = set()
    pcb_net_counts: Counter[str] = Counter()
    for pf in pcb_files:
        p_roots = parse_sexp_spans(pf.read_text(encoding="utf-8", errors="replace"))
        pn, pc = _collect_pcb_nets(p_roots)
        pcb_nets |= pn
        pcb_net_counts.update(pc)

    global_case_map: dict[str, str] = {}
    for sf in sch_files:
        raw_sch = sf.read_text(encoding="utf-8", errors="replace")
        new_sch, cmap = sanitize_schematic_and_nets(
            raw_sch, pcb_nets, pcb_net_counts, pad_truth, ext_bom, stats
        )
        global_case_map.update(cmap)
        sf.write_text(new_sch, encoding="utf-8")

    # Also catch PCB-only case splits from pad_truth if schematic was absent
    if not global_case_map and pad_truth:
        for cs in pad_truth.get("case_splits", []):
            canon = cs["canonical"]
            for v in cs.get("variants", []):
                if v != canon:
                    global_case_map[v] = canon
            stats["case_splits_unified"].append({"variants": cs["variants"], "canonical_net": canon})

    for pf in pcb_files:
        raw_pcb = pf.read_text(encoding="utf-8", errors="replace")
        new_pcb = sanitize_pcb_file(
            raw_pcb, pad_truth, ext_bom, global_case_map, micro_hole_threshold_mm, stats
        )
        pf.write_text(new_pcb, encoding="utf-8")

    # Sanitize .pretty/*.kicad_mod footprint libraries
    for mod_file in sorted(output_dir.glob("*.pretty/*.kicad_mod")):
        raw_mod = mod_file.read_text(encoding="utf-8", errors="replace")
        m_roots = parse_sexp_spans(raw_mod)
        if m_roots and isinstance(m_roots[0], SList) and m_roots[0].head == "footprint":
            m_edits = _rewrite_footprint_pads(
                raw_mod,
                m_roots[0],
                is_board_instance=False,
                pad_truth=pad_truth,
                micro_hole_threshold_mm=micro_hole_threshold_mm,
                stats=stats,
            )
            if m_edits:
                mod_file.write_text(apply_span_edits(raw_mod, m_edits), encoding="utf-8")

    report = {
        "tool": "sanitize_kicad_project",
        "input_dir": str(input_dir),
        "output_dir": str(output_dir),
        "epro2_source": str(epro2_path.resolve()) if epro2_path else None,
        "external_bom": str(merge_bom_path.resolve()) if merge_bom_path else None,
        "micro_hole_threshold_mm": micro_hole_threshold_mm,
        "summary": stats,
    }
    (output_dir / "sanitization-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "sanitization-report.md").write_text(
        render_sanitization_markdown(report), encoding="utf-8"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kicad_project_dir", type=Path, help="Input KiCad project directory")
    parser.add_argument("--out-dir", type=Path, help="Output directory for sanitized KiCad project")
    parser.add_argument("--in-place", action="store_true", help="Sanitize input_dir in place")
    parser.add_argument("--epro2", type=Path, help="Source .epro2 or .epru archive for native pad/net truth")
    parser.add_argument("--board", help="Board name/UUID in --epro2 (auto-matched by stem if omitted)")
    parser.add_argument("--pad-truth", type=Path, help="Pre-extracted pad_truth.json from epru_extract.py")
    parser.add_argument("--merge-bom", type=Path, help="Optional .xlsx or .csv BOM to backfill MPN/LCSC/Value")
    parser.add_argument(
        "--micro-hole-threshold-mm",
        type=float,
        default=0.005,
        help="Maximum drill diameter (mm) treated as fake EasyEDA SMD thru-hole (default: 0.005)",
    )
    args = parser.parse_args(argv)

    if not args.in_place and not args.out_dir:
        parser.error("Provide --out-dir <sanitized_dir> or --in-place")

    try:
        report = sanitize_project(
            args.kicad_project_dir,
            args.out_dir or args.kicad_project_dir,
            in_place=args.in_place,
            epro2_path=args.epro2,
            board_selector=args.board,
            pad_truth_path=args.pad_truth,
            merge_bom_path=args.merge_bom,
            micro_hole_threshold_mm=args.micro_hole_threshold_mm,
        )
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

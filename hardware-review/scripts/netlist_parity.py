"""Netlist parity checker across LCEDA schematic/PCB, LCEDA->KiCad, and board-to-board interfaces."""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

from _common import normalize_net_leaf, parse_protel2, read_data, write_json, write_text

GROUND_DOMAINS = {"ground", "power_ground", "analog_ground", "digital_ground"}

_SIGNAL_QUALIFIER_RE = re.compile(
    r"(?:^|[_./-])(?:EN|ENABLE|DIS|PGOOD|PG|OK|SENSE|SNS|ISNS|VSNS|DET|DETECT|FB|FEEDBACK|"
    r"FLT|FAULT|INT|IRQ|RST|RESET|NRST|DIV|ADC|DAC|PWM|CTRL|CLK|SDA|SCL|TX|RX|MOSI|MISO|CS)(?:$|[_./0-9-])",
    re.IGNORECASE,
)
_V_RKM_RE = re.compile(r"(?:^|[_+-])([+-]?\d+)V(\d+)(?:$|[_A-Z])", re.IGNORECASE)
_V_DEC_RE = re.compile(r"(?:^|[_+])([+-]?\d+(?:\.\d+)?)V(?:$|[_A-Z])", re.IGNORECASE)
_V_NEG_HINT_RE = re.compile(r"(?:^|[_-])(?:VEE|VSS|NEG|MINUS)(?:[_-]|$)", re.IGNORECASE)
_GENERIC_POWER_RE = re.compile(
    r"^(?:[+-]?(?:VBUS|VBAT|VIN|VOUT|VCC|VDD|VDDA|VDDD|VDDIO|VDRV|VSYS|AVDD|DVDD|PVDD|HV|DCBUS))\d*$",
    re.IGNORECASE,
)


def _state_of(item: dict) -> dict:
    out = {}
    out.update(item.get("enumerable") or {})
    out.update(item.get("state") or {})
    out.update(item)
    return out


def _val(state: dict, keys: tuple[str, ...], default: str = "") -> str:
    lower_map = {k.lower(): v for k, v in state.items()}
    for k in keys:
        v = state.get(k)
        if v not in (None, ""):
            return str(v.get("name") if isinstance(v, dict) else v).strip()
        lv = lower_map.get(k.lower())
        if lv not in (None, ""):
            return str(lv.get("name") if isinstance(lv, dict) else lv).strip()
    return default


def _parse_kicad_xml(xml_path: Path) -> dict[str, set[tuple[str, str]]]:
    tree = ET.parse(xml_path)
    root = tree.getroot()
    nets: dict[str, set[tuple[str, str]]] = {}
    for net_elem in root.findall(".//nets/net"):
        name = (net_elem.attrib.get("name") or "").strip()
        if not name:
            continue
        pin_set: set[tuple[str, str]] = set()
        for node in net_elem.findall("node"):
            ref = (node.attrib.get("ref") or "").strip()
            pin = (node.attrib.get("pin") or "").strip()
            if ref and pin:
                pin_set.add((ref, pin))
        # KiCad XML exports single-pin NC stubs as 'unconnected-(Ref-Pin-PadN)'; ignore single-node unconnected stubs
        if name.lower().startswith("unconnected-") and len(pin_set) <= 1:
            continue
        if pin_set:
            nets.setdefault(name, set()).update(pin_set)
    return nets


def _extract_lceda_pcb_pins(pcb_path: Path, board_index: int = 0) -> tuple[dict[str, set[tuple[str, str]]], dict]:
    snap = json.loads(pcb_path.read_text(encoding="utf-8-sig"))
    boards = snap.get("boards") or []
    if board_index >= len(boards):
        raise ValueError(f"PCB snapshot has no board index {board_index}")
    board = boards[board_index]
    prims = board.get("primitives") or {}

    comp_id_to_ref: dict[str, str] = {}
    pcb_refs: set[str] = set()
    for comp in prims.get("components") or []:
        st = _state_of(comp)
        ref = _val(st, ("Designator", "Reference"))
        pid = _val(st, ("PrimitiveId", "Id"))
        if ref:
            pcb_refs.add(ref)
            if pid:
                comp_id_to_ref[pid] = ref

    pad_id_to_ref: dict[str, str] = {}
    nets: dict[str, set[tuple[str, str]]] = defaultdict(set)
    all_pads: set[tuple[str, str]] = set()
    free_pads: list[dict] = []

    for comp_pid, pad_list in (board.get("componentPads") or {}).items():
        if not isinstance(pad_list, list):
            continue
        ref = comp_id_to_ref.get(comp_pid, "")
        for pad in pad_list:
            st = _state_of(pad)
            pad_pid = _val(st, ("PrimitiveId", "Id"))
            if pad_pid and ref:
                pad_id_to_ref[pad_pid] = ref
            num = _val(st, ("Number", "PadNumber", "Name", "Num"))
            net = _val(st, ("Net", "NetName"))
            if ref and num:
                all_pads.add((ref, num))
                if net:
                    nets[net].add((ref, num))

    for pad in prims.get("pads") or []:
        st = _state_of(pad)
        pad_pid = _val(st, ("PrimitiveId", "Id"))
        comp_pid = _val(st, ("ComponentPrimitiveId", "ParentId"))
        ref = (
            _val(st, ("Designator", "ComponentDesignator", "Reference"))
            or pad_id_to_ref.get(pad_pid, "")
            or comp_id_to_ref.get(comp_pid, "")
        )
        num = _val(st, ("Number", "PadNumber", "Name", "Num"))
        net = _val(st, ("Net", "NetName"))
        if ref and num:
            all_pads.add((ref, num))
            if net:
                nets[net].add((ref, num))
        elif not ref:
            free_pads.append({
                "pad_id": pad_pid or None,
                "number": num or None,
                "net": net or None,
                "layer": _val(st, ("Layer", "LayerId")) or None,
            })

    meta = {
        "pcb_component_count": len(pcb_refs),
        "pcb_pad_count": len(all_pads),
        "free_pad_count": len(free_pads),
        "free_pads": free_pads,
        "all_pads": all_pads,
        "pcb_refs": pcb_refs,
    }
    return dict(nets), meta


def _pin_map(nets: dict[str, set[tuple[str, str]]]) -> dict[tuple[str, str], str]:
    pin_to_net: dict[tuple[str, str], str] = {}
    for net, pins in nets.items():
        for pin in pins:
            pin_to_net[pin] = net
    return pin_to_net


def _compare_topologies(
    src_nets: dict[str, set[tuple[str, str]]],
    dst_nets: dict[str, set[tuple[str, str]]],
    src_label: str,
    dst_label: str,
    ignore_nets: set[str],
    all_dst_pads: set[tuple[str, str]] | None = None,
) -> dict:
    src_filtered = {n: p for n, p in src_nets.items() if n not in ignore_nets and p}
    dst_filtered = {n: p for n, p in dst_nets.items() if n not in ignore_nets and p}

    src_pin_to_net = _pin_map(src_filtered)
    dst_pin_to_net = _pin_map(dst_filtered)

    all_pins = set(src_pin_to_net) | set(dst_pin_to_net)
    missing_in_dst: list[dict] = []
    extra_in_dst: list[dict] = []
    unrouted_or_unassigned_in_dst: list[dict] = []
    pin_mismatches: list[dict] = []

    for pin in sorted(all_pins):
        s_net = src_pin_to_net.get(pin)
        d_net = dst_pin_to_net.get(pin)
        if s_net and not d_net:
            if all_dst_pads is not None and pin in all_dst_pads:
                unrouted_or_unassigned_in_dst.append({"ref": pin[0], "pin": pin[1], f"{src_label}_net": s_net})
            else:
                missing_in_dst.append({"ref": pin[0], "pin": pin[1], f"{src_label}_net": s_net})
        elif d_net and not s_net:
            extra_in_dst.append({"ref": pin[0], "pin": pin[1], f"{dst_label}_net": d_net})
        elif s_net != d_net:
            pin_mismatches.append({
                "ref": pin[0],
                "pin": pin[1],
                f"{src_label}_net": s_net,
                f"{dst_label}_net": d_net,
                "case_only": (s_net or "").lower() == (d_net or "").lower(),
            })

    equivalent_renamed: list[dict] = []
    eq_pairs: set[tuple[str, str]] = set()
    split_nets: list[dict] = []
    merged_nets: list[dict] = []
    case_splits: list[dict] = []

    for s_net, s_pins in sorted(src_filtered.items()):
        target_nets = sorted({dst_pin_to_net[p] for p in s_pins if p in dst_pin_to_net})
        if not target_nets:
            continue
        if len(target_nets) == 1:
            d_net = target_nets[0]
            d_pins = dst_filtered[d_net]
            if d_pins == s_pins and d_net != s_net:
                equivalent_renamed.append({
                    src_label: s_net,
                    dst_label: d_net,
                    "pin_count": len(s_pins),
                    "case_only": s_net.lower() == d_net.lower(),
                })
                eq_pairs.add((s_net, d_net))
        else:
            entry = {src_label: s_net, f"{dst_label}_nets": target_nets, "pin_count": len(s_pins)}
            if len({normalize_net_leaf(t).lower() for t in target_nets}) == 1:
                case_splits.append(entry)
            else:
                split_nets.append(entry)

    for d_net, d_pins in sorted(dst_filtered.items()):
        source_nets = sorted({src_pin_to_net[p] for p in d_pins if p in src_pin_to_net})
        if len(source_nets) > 1:
            merged_nets.append({dst_label: d_net, f"{src_label}_nets": source_nets, "pin_count": len(d_pins)})

    blocking = bool(
        missing_in_dst or extra_in_dst or unrouted_or_unassigned_in_dst
        or split_nets or merged_nets or case_splits
        or any((m[f"{src_label}_net"], m[f"{dst_label}_net"]) not in eq_pairs for m in pin_mismatches)
    )
    return {
        "passed": not blocking,
        "summary": {
            f"{src_label}_nets": len(src_filtered),
            f"{dst_label}_nets": len(dst_filtered),
            "missing_in_target": len(missing_in_dst),
            "unassigned_pad_in_target": len(unrouted_or_unassigned_in_dst),
            "extra_in_target": len(extra_in_dst),
            "split_nets": len(split_nets),
            "case_splits": len(case_splits),
            "merged_nets": len(merged_nets),
            "equivalent_renamed": len(equivalent_renamed),
            "pin_mismatches": len(pin_mismatches),
        },
        "missing_in_target": missing_in_dst,
        "unassigned_pad_in_target": unrouted_or_unassigned_in_dst,
        "extra_in_target": extra_in_dst,
        "split_nets": split_nets,
        "case_splits": case_splits,
        "merged_nets": merged_nets,
        "equivalent_renamed": equivalent_renamed,
        "pin_mismatches": pin_mismatches,
    }


def _render_parity_md(title: str, report: dict) -> str:
    s = report["summary"]
    lines = [
        f"# {title}",
        "",
        f"- 结论：{'拓扑一致（通过）' if report['passed'] else '存在网表/焊盘差异（阻断）'}",
        f"- 统计：`{json.dumps(s, ensure_ascii=False)}`",
        "",
    ]
    for key, label in (
        ("case_splits", "大小写拆网（同网被拆开）"),
        ("split_nets", "拆网（源网络被拆成多个目标网络）"),
        ("merged_nets", "并网（多个源网络被合并）"),
        ("unassigned_pad_in_target", "目标板存在焊盘但网络丢失/未赋网"),
        ("missing_in_target", "源引脚在目标侧缺失"),
        ("extra_in_target", "目标侧多出的已连线引脚"),
        ("equivalent_renamed", "拓扑等价的改名网络（非阻塞，已映射）"),
        ("free_pads", "PCB 独立无位号焊盘（供人工核对钻孔与网络）"),
    ):
        items = report.get(key) or []
        if items:
            lines.append(f"## {label} ({len(items)})")
            lines.append("")
            for item in items[:50]:
                lines.append(f"- `{json.dumps(item, ensure_ascii=False)}`")
            if len(items) > 50:
                lines.append(f"- ... 其余 {len(items) - 50} 项见 JSON")
            lines.append("")
    return "\n".join(lines)


def _load_netlist_any(path: Path) -> dict[str, set[tuple[str, str]]]:
    if path.suffix.lower() == ".xml":
        return _parse_kicad_xml(path)
    return parse_protel2(path.read_text(encoding="utf-8-sig"))


def _classify_net(net: str) -> tuple[str, float | None, str]:
    """Return (domain, parsed_voltage_v_or_None, normalized_leaf_name)."""
    leaf = normalize_net_leaf(net)
    if not leaf:
        return ("unconnected", None, "")
    u = leaf.upper()

    # Control / sense / feedback signals containing voltage/ground substrings (e.g. 5V_EN, GND_DET)
    if _SIGNAL_QUALIFIER_RE.search(u):
        return ("signal", None, leaf)

    if re.fullmatch(r"(?:AGND|GNDA|ANALOG_GND)\d*", u):
        return ("analog_ground", 0.0, leaf)
    if re.fullmatch(r"(?:PGND|GNDP|PWR_GND)\d*", u):
        return ("power_ground", 0.0, leaf)
    if re.fullmatch(r"(?:DGND|GNDD|DIG_GND)\d*", u):
        return ("digital_ground", 0.0, leaf)
    if re.fullmatch(r"(?:GND|VSS|0V|COM)\d*", u):
        return ("ground", 0.0, leaf)

    neg_sign = -1.0 if (u.startswith("-") or _V_NEG_HINT_RE.search(u)) else 1.0
    m_rkm = _V_RKM_RE.search(u)
    if m_rkm:
        whole = float(m_rkm.group(1))
        frac = float(f"0.{m_rkm.group(2)}")
        val = (abs(whole) + frac) * (-1.0 if whole < 0 or neg_sign < 0 else 1.0)
        return ("power", val, leaf)

    m_dec = _V_DEC_RE.search(u) or (re.match(r"^(-?\d+(?:\.\d+)?)V(?:$|[_A-Z])", u))
    if m_dec:
        raw_v = float(m_dec.group(1))
        val = -abs(raw_v) if (raw_v < 0 or neg_sign < 0) else abs(raw_v)
        return ("power", val, leaf)

    if _GENERIC_POWER_RE.match(u):
        return ("power", None, leaf)

    return ("signal", None, leaf)


def _pair_explicitly_allowed(leaf_a: str, leaf_b: str, entry: dict) -> tuple[bool, str]:
    ua = leaf_a.upper()
    ub = leaf_b.upper()
    if "expected_net_a" in entry or "expected_net_b" in entry:
        ea = normalize_net_leaf(str(entry.get("expected_net_a") or "")).upper()
        eb = normalize_net_leaf(str(entry.get("expected_net_b") or "")).upper()
        if (not ea or ua == ea) and (not eb or ub == eb):
            return True, ""
        return False, f"不满足显式配对要求 ({entry.get('expected_net_a')} <-> {entry.get('expected_net_b')})"
    if "allow_pair" in entry:
        pair = entry["allow_pair"]
        if isinstance(pair, list) and len(pair) == 2:
            p0 = normalize_net_leaf(str(pair[0])).upper()
            p1 = normalize_net_leaf(str(pair[1])).upper()
            if (ua, ub) == (p0, p1) or (entry.get("bidirectional") and (ua, ub) == (p1, p0)):
                return True, ""
        return False, f"不满足 allow_pair {pair}"
    if "expected_net" in entry:
        exp = normalize_net_leaf(str(entry["expected_net"])).upper()
        if ua == exp and ub == exp:
            return True, ""
        return False, f"与约定接口名 {entry['expected_net']} 不一致"
    return False, ""


def cmd_lceda_sch_pcb(args: argparse.Namespace) -> int:
    sch_nets = parse_protel2(args.netlist.read_text(encoding="utf-8-sig"))
    pcb_nets, meta = _extract_lceda_pcb_pins(args.pcb, args.board_index)
    ignore = set(args.ignore_nets or [])
    report = _compare_topologies(
        sch_nets, pcb_nets, "schematic", "pcb", ignore, all_dst_pads=meta["all_pads"]
    )
    report["mode"] = "lceda-sch-pcb"
    report["pcb_stats"] = {
        "component_count": meta["pcb_component_count"],
        "pad_count": meta["pcb_pad_count"],
        "free_pad_count": meta["free_pad_count"],
    }
    report["free_pads"] = meta["free_pads"]
    write_json(args.out_dir / "netlist-parity.json", report)
    write_text(args.out_dir / "netlist-parity.md", _render_parity_md("立创原理图与 PCB 网表一致性报告", report))
    return 0 if report["passed"] else 2


def cmd_lceda_vs_kicad(args: argparse.Namespace) -> int:
    lceda_nets = parse_protel2(args.lceda_netlist.read_text(encoding="utf-8-sig"))
    kicad_nets = _parse_kicad_xml(args.kicad_xml)
    ignore = set(args.ignore_nets or [])
    report = _compare_topologies(lceda_nets, kicad_nets, "lceda", "kicad", ignore)
    report["mode"] = "lceda-vs-kicad"
    write_json(args.out_dir / "netlist-parity.json", report)
    write_text(args.out_dir / "netlist-parity.md", _render_parity_md("立创与 KiCad 迁移网表一致性报告", report))
    return 0 if report["passed"] else 2


MIL_TO_MM = 0.0254
_STEP_HEIGHT_RE = re.compile(r"[-_]H(\d+(?:\.\d+)?)\.(?:step|stp|wrl)\b", re.IGNORECASE)


def _extract_pcb_mechanical_view(pcb_path: Path, board_index: int = 0) -> dict:
    """Extract normalized right-handed Top-view (X_east_mm, Y_north_mm) connector & board geometry.

    Supports:
    - LCEDA pcb.json (from epru_extract.py or export-pcb.js; native Y-up, mil/mm)
    - KiCad analyze_pcb.py JSON (Y-down -> flipped to Y-up relative to board center)
    - Raw KiCad .kicad_pcb S-expression file (Y-down -> flipped to Y-up relative to board center)
    """
    if pcb_path.suffix.lower() == ".kicad_pcb":
        return _extract_kicad_sexp_mechanical(pcb_path)

    data = json.loads(pcb_path.read_text(encoding="utf-8-sig"))
    if isinstance(data.get("boards"), list) or isinstance(data.get("pcbs"), list):
        boards = data.get("boards") or data.get("pcbs") or []
        if board_index >= len(boards):
            raise ValueError(f"PCB snapshot {pcb_path} has no board_index={board_index}")
        b = boards[board_index]
        outline = b.get("board_outline") or {}
        cx = float(outline.get("center_x_mm") or 0.0)
        cy = float(outline.get("center_y_mm") or 0.0)

        comp_side: dict[str, str] = {}
        comp_xy: dict[str, tuple[float, float]] = {}
        cid_to_ref: dict[str, str] = {}
        for c in (b.get("primitives") or {}).get("components") or []:
            st = c.get("state") or c
            ref = str(st.get("Designator") or "").strip()
            cid = str(st.get("PrimitiveId") or "")
            lid = st.get("Layer")
            side = "Bottom" if str(lid) in {"2", "Bottom", "BottomLayer", "B.Cu"} else "Top"
            if ref:
                comp_side[ref] = side
                x_mm = st.get("X_mm") if st.get("X_mm") is not None else (float(st.get("X") or 0.0) * MIL_TO_MM)
                y_mm = st.get("Y_mm") if st.get("Y_mm") is not None else (float(st.get("Y") or 0.0) * MIL_TO_MM)
                comp_xy[ref] = (round(float(x_mm) - cx, 4), round(float(y_mm) - cy, 4))
            if cid and ref:
                cid_to_ref[cid] = ref

        pads_by_ref: dict[str, dict[str, tuple[float, float]]] = {}
        for cid, plist in (b.get("componentPads") or {}).items():
            for p in plist or []:
                st = p.get("state") or p
                ref = str(st.get("Designator") or cid_to_ref.get(str(cid), "")).strip()
                pnum = str(st.get("Number") or "").strip()
                if not ref or not pnum:
                    continue
                px_mm = st.get("X_mm") if st.get("X_mm") is not None else (float(st.get("X") or 0.0) * MIL_TO_MM)
                py_mm = st.get("Y_mm") if st.get("Y_mm") is not None else (float(st.get("Y") or 0.0) * MIL_TO_MM)
                pads_by_ref.setdefault(ref, {})[pnum] = (round(float(px_mm) - cx, 4), round(float(py_mm) - cy, 4))

        mholes = [
            (round(float(mh["x_mm"]) - cx, 4), round(float(mh["y_mm"]) - cy, 4), float(mh.get("diameter_mm") or 0.0))
            for mh in (b.get("mounting_holes") or [])
            if mh.get("x_mm") is not None and mh.get("y_mm") is not None
        ]
        return {
            "format": "lceda_pcb_json",
            "has_outline": bool(outline.get("has_outline")),
            "center_mm": (cx, cy),
            "comp_side": comp_side,
            "comp_xy": comp_xy,
            "pads_by_ref": pads_by_ref,
            "mounting_holes": mholes,
            "max_height_by_side_mm": {"Top": None, "Bottom": None},
        }

    # KiCad analyze_pcb.py JSON (Y-down screen space)
    bbox = ((data.get("board_outline") or {}).get("bounding_box") or {})
    has_outline = bbox.get("min_x") is not None and bbox.get("max_x") is not None
    cx = (float(bbox["min_x"]) + float(bbox["max_x"])) / 2.0 if has_outline else 0.0
    cy = (float(bbox["min_y"]) + float(bbox["max_y"])) / 2.0 if has_outline else 0.0

    comp_side = {}
    comp_xy = {}
    pads_by_ref = {}
    max_h: dict[str, float | None] = {"Top": None, "Bottom": None}
    for fp in data.get("footprints") or []:
        ref = str(fp.get("reference") or "").strip()
        if not ref:
            continue
        side = "Bottom" if fp.get("layer") == "B.Cu" else "Top"
        comp_side[ref] = side
        if fp.get("x") is not None and fp.get("y") is not None:
            comp_xy[ref] = (round(float(fp["x"]) - cx, 4), round(-(float(fp["y"]) - cy), 4))
        for m3d in fp.get("models_3d") or []:
            mh = _STEP_HEIGHT_RE.search(str(m3d))
            if mh:
                hv = float(mh.group(1))
                max_h[side] = hv if max_h[side] is None else max(max_h[side], hv)
        for pad in fp.get("pads") or []:
            pnum = str(pad.get("number") or pad.get("num") or "").strip()
            px_val = pad.get("abs_x", pad.get("x"))
            py_val = pad.get("abs_y", pad.get("y"))
            if pnum and px_val is not None and py_val is not None:
                pads_by_ref.setdefault(ref, {})[pnum] = (
                    round(float(px_val) - cx, 4),
                    round(-(float(py_val) - cy), 4),
                )

    return {
        "format": "kicad_pcb_json",
        "has_outline": has_outline,
        "center_mm": (cx, cy),
        "comp_side": comp_side,
        "comp_xy": comp_xy,
        "pads_by_ref": pads_by_ref,
        "mounting_holes": [],
        "max_height_by_side_mm": max_h,
    }


def _extract_kicad_sexp_mechanical(pcb_path: Path) -> dict:
    """Lightweight .kicad_pcb extractor for connector sides, world pad coordinates, and Edge.Cuts center."""
    import math as _math

    txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    # Extract Edge.Cuts circle/line/rect/arc extents
    edge_xs: list[float] = []
    edge_ys: list[float] = []
    for m_circ in re.finditer(
        r"\(gr_circle\s+\(center\s+([-+0-9.]+)\s+([-+0-9.]+)\)\s+\(end\s+([-+0-9.]+)\s+([-+0-9.]+)\)[\s\S]*?\(layer\s+\"Edge\.Cuts\"\)",
        txt,
    ):
        ccx, ccy, ex, ey = map(float, m_circ.groups())
        r = _math.hypot(ex - ccx, ey - ccy)
        edge_xs.extend([ccx - r, ccx + r])
        edge_ys.extend([ccy - r, ccy + r])
    for m_ln in re.finditer(
        r"\(gr_line\s+\(start\s+([-+0-9.]+)\s+([-+0-9.]+)\)\s+\(end\s+([-+0-9.]+)\s+([-+0-9.]+)\)[\s\S]*?\(layer\s+\"Edge\.Cuts\"\)",
        txt,
    ):
        x1, y1, x2, y2 = map(float, m_ln.groups())
        edge_xs.extend([x1, x2])
        edge_ys.extend([y1, y2])

    has_outline = bool(edge_xs and edge_ys)
    cx = (min(edge_xs) + max(edge_xs)) / 2.0 if has_outline else 0.0
    cy = (min(edge_ys) + max(edge_ys)) / 2.0 if has_outline else 0.0

    # Walk top-level (footprint ...) blocks via balanced parentheses
    comp_side: dict[str, str] = {}
    comp_xy: dict[str, tuple[float, float]] = {}
    pads_by_ref: dict[str, dict[str, tuple[float, float]]] = {}
    max_h: dict[str, float | None] = {"Top": None, "Bottom": None}

    idx = 0
    n = len(txt)
    while True:
        pos = txt.find("(footprint ", idx)
        if pos < 0:
            break
        depth = 0
        j = pos
        in_q = False
        while j < n:
            ch = txt[j]
            if ch == "\\" and in_q:
                j += 2
                continue
            if ch == '"':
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
        block = txt[pos:j]
        idx = j

        m_ref = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', block)
        if not m_ref:
            continue
        ref = m_ref.group(1).strip()
        m_lyr = re.search(r'\(layer\s+"([^"]+)"\)', block[:300])
        side = "Bottom" if (m_lyr and m_lyr.group(1) == "B.Cu") else "Top"
        comp_side[ref] = side

        m_at = re.search(r"\(at\s+([-+0-9.]+)\s+([-+0-9.]+)(?:\s+([-+0-9.]+))?\)", block[:400])
        if not m_at:
            continue
        fx = float(m_at.group(1))
        fy = float(m_at.group(2))
        fang = float(m_at.group(3) or 0.0)
        comp_xy[ref] = (round(fx - cx, 4), round(-(fy - cy), 4))

        for mh in _STEP_HEIGHT_RE.finditer(block):
            hv = float(mh.group(1))
            max_h[side] = hv if max_h[side] is None else max(max_h[side], hv)

        # KiCad footprint pad transform: KiCad stores pad local coords already mirrored if on B.Cu in board file!
        # Wait: in KiCad .kicad_pcb, pad (at px py ...) is rotated by -fang in Y-down screen coordinates:
        # wx = fx + px*cos(rad) + py*sin(rad); wy = fy - px*sin(rad) + py*cos(rad) (KiCad CCW angle in Y-down)
        rad = _math.radians(fang)
        cos_a, sin_a = _math.cos(rad), _math.sin(rad)
        for m_pad in re.finditer(
            r'\(pad\s+"([^"]+)"\s+\S+\s+\S+\s*\(at\s+([-+0-9.]+)\s+([-+0-9.]+)',
            block,
        ):
            pnum = m_pad.group(1)
            px = float(m_pad.group(2))
            py = float(m_pad.group(3))
            wx = fx + (px * cos_a + py * sin_a)
            wy = fy + (-px * sin_a + py * cos_a)
            pads_by_ref.setdefault(ref, {})[pnum] = (round(wx - cx, 4), round(-(wy - cy), 4))

    return {
        "format": "kicad_pcb_sexp",
        "has_outline": has_outline,
        "center_mm": (cx, cy),
        "comp_side": comp_side,
        "comp_xy": comp_xy,
        "pads_by_ref": pads_by_ref,
        "mounting_holes": [],
        "max_height_by_side_mm": max_h,
    }


def _evaluate_3d_stacking(
    cfg: dict,
    mech_a: dict,
    mech_b: dict,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Verify 3D board-to-board connector side compatibility, XY pin alignment, and Z-clearance."""
    import math as _math

    stack_cfg = dict(cfg.get("stacking") or {})
    mode = str(stack_cfg.get("mode") or "vertical").strip().lower()
    if mode in {"cable", "harness", "none"}:
        return [], [], []

    xy_tol = float(stack_cfg.get("xy_tolerance_mm") or 0.15)
    mated_h = stack_cfg.get("mated_height_mm")
    min_z_clr = float(stack_cfg.get("min_z_clearance_mm") or 1.0)

    mech_errors: list[dict] = []
    mech_warnings: list[dict] = []
    link_summaries: list[dict] = []

    for link in cfg.get("interfaces") or []:
        board_a = link.get("board_a", "BoardA")
        board_b = link.get("board_b", "BoardB")
        conn_a = link["connector_a"]
        conn_b = link["connector_b"]
        l_mode = str((link.get("stacking") or {}).get("mode") or mode).strip().lower()

        side_a = mech_a["comp_side"].get(conn_a)
        side_b = mech_b["comp_side"].get(conn_b)

        # 1. Connector mounting side check
        if side_a and side_b:
            if l_mode == "top-to-bottom" and not (side_a == "Top" and side_b == "Bottom"):
                mech_errors.append({
                    "id": f"B2B-CONNECTOR-SIDE-CONFLICT-{conn_a}-{conn_b}",
                    "severity": "error",
                    "evidence_class": "confirmed",
                    "message": (
                        f"上下叠放（{board_b} 在上、{board_a} 在下）要求下板 {conn_a}=Top、上板 {conn_b}=Bottom，"
                        f"但实际 {board_a}:{conn_a}={side_a}、{board_b}:{conn_b}={side_b}。"
                    ),
                    "details": {"mode": l_mode, "side_a": side_a, "side_b": side_b, "conn_a": conn_a, "conn_b": conn_b},
                    "recommendation": "将面对面插合的一侧连接器改到对向铜面，并同步核对奇偶排引脚镜像关系。",
                })
            elif l_mode == "bottom-to-top" and not (side_a == "Bottom" and side_b == "Top"):
                mech_errors.append({
                    "id": f"B2B-CONNECTOR-SIDE-CONFLICT-{conn_a}-{conn_b}",
                    "severity": "error",
                    "evidence_class": "confirmed",
                    "message": (
                        f"上下叠放（{board_a} 在上、{board_b} 在下）要求上板 {conn_a}=Bottom、下板 {conn_b}=Top，"
                        f"但实际 {board_a}:{conn_a}={side_a}、{board_b}:{conn_b}={side_b}。"
                    ),
                    "details": {"mode": l_mode, "side_a": side_a, "side_b": side_b, "conn_a": conn_a, "conn_b": conn_b},
                    "recommendation": "将面对面插合的一侧连接器改到对向铜面，并同步核对奇偶排引脚镜像关系。",
                })
            elif l_mode == "vertical" and side_a == side_b:
                mech_errors.append({
                    "id": f"B2B-CONNECTOR-SIDE-CONFLICT-{conn_a}-{conn_b}",
                    "severity": "error",
                    "evidence_class": "confirmed",
                    "message": (
                        f"平行上下叠放要求两板对插连接器分处 Top 与 Bottom 面，但 {board_a}:{conn_a} 与 "
                        f"{board_b}:{conn_b} 均位于 {side_a} 面（除非使用反插穿板长针座或将一板翻转导致 X/Y 镜像反接）。"
                    ),
                    "details": {"mode": l_mode, "side_a": side_a, "side_b": side_b, "conn_a": conn_a, "conn_b": conn_b},
                    "recommendation": "将上板母座放 Bottom、下板公头放 Top（或反之），严禁在不翻转奇偶排的前提下直接翻转单板。",
                })

        # 2. Per-pin XY alignment check
        pins = list(link.get("pins") or [])
        if not pins and link.get("pin_count"):
            n = int(link["pin_count"])
            rev = bool(link.get("reverse_order"))
            pins = [{"pin_a": str(i), "pin_b": str(n - i + 1 if rev else i)} for i in range(1, n + 1)]

        pads_a = mech_a["pads_by_ref"].get(conn_a, {})
        pads_b = mech_b["pads_by_ref"].get(conn_b, {})
        pin_deltas = []
        for entry in pins:
            pa = str(entry["pin_a"])
            pb = str(entry["pin_b"])
            if pa not in pads_a or pb not in pads_b:
                continue
            xa, ya = pads_a[pa]
            xb, yb = pads_b[pb]
            if "xflip" in l_mode:
                xb = -xb
            elif "yflip" in l_mode:
                yb = -yb
            dx = round(xa - xb, 4)
            dy = round(ya - yb, 4)
            dist = round(_math.hypot(dx, dy), 4)
            pin_deltas.append({"pin_a": pa, "pin_b": pb, "xy_a": [xa, ya], "xy_b": [xb, yb], "dx_mm": dx, "dy_mm": dy, "dist_mm": dist})

        max_dist = max((d["dist_mm"] for d in pin_deltas), default=0.0)
        mean_dx = round(sum(d["dx_mm"] for d in pin_deltas) / len(pin_deltas), 4) if pin_deltas else 0.0
        mean_dy = round(sum(d["dy_mm"] for d in pin_deltas) / len(pin_deltas), 4) if pin_deltas else 0.0
        max_pattern_residual = (
            round(max(_math.hypot(d["dx_mm"] - mean_dx, d["dy_mm"] - mean_dy) for d in pin_deltas), 4)
            if pin_deltas
            else 0.0
        )

        if pin_deltas and max_dist > xy_tol:
            worst = max(pin_deltas, key=lambda d: d["dist_mm"])
            mech_errors.append({
                "id": f"B2B-PIN-XY-OFFSET-{conn_a}-{conn_b}",
                "severity": "error",
                "evidence_class": "confirmed",
                "message": (
                    f"{board_a}:{conn_a} 与 {board_b}:{conn_b} 对插引脚存在 {max_dist:.3f} mm 机械错位"
                    f"（ΔX={mean_dx:+.3f} mm, ΔY={mean_dy:+.3f} mm，超出公差 {xy_tol:.3f} mm；最差针 {conn_a}-{worst['pin_a']}）。"
                ),
                "details": {
                    "max_offset_mm": max_dist,
                    "mean_dx_mm": mean_dx,
                    "mean_dy_mm": mean_dy,
                    "max_pattern_residual_mm": max_pattern_residual,
                    "tolerance_mm": xy_tol,
                    "worst_pin": worst,
                },
                "recommendation": "统一两板外框圆心/安装孔与板间连接器的 CAD 绝对坐标，消除叠板装配别劲与焊盘撕裂风险。",
            })
        if pin_deltas and max_pattern_residual > xy_tol:
            mech_errors.append({
                "id": f"B2B-PIN-PATTERN-MIRROR-{conn_a}-{conn_b}",
                "severity": "error",
                "evidence_class": "confirmed",
                "message": (
                    f"{board_a}:{conn_a} 与 {board_b}:{conn_b} 扣除整体平移后仍存在 {max_pattern_residual:.3f} mm 针序几何畸变"
                    f"（疑似奇偶排镜像、旋转 180° 或间距不一致）。"
                ),
                "details": {"max_pattern_residual_mm": max_pattern_residual, "tolerance_mm": xy_tol},
                "recommendation": "检查连接器封装第 1 脚朝向、Top/Bottom 镜像及双排针奇偶脚映射。",
            })

        link_summaries.append({
            "connector_a": f"{board_a}:{conn_a}",
            "connector_b": f"{board_b}:{conn_b}",
            "side_a": side_a,
            "side_b": side_b,
            "mode": l_mode,
            "checked_pad_pairs": len(pin_deltas),
            "max_xy_offset_mm": max_dist,
            "mean_dx_mm": mean_dx,
            "mean_dy_mm": mean_dy,
            "max_pattern_residual_mm": max_pattern_residual,
        })

    # 3. Z-axis clearance check
    if mated_h is None or str(mated_h).strip() == "":
        mech_warnings.append({
            "id": "B2B-Z-CLEARANCE-UNCONFIRMED",
            "severity": "warning",
            "evidence_class": "requires measurement",
            "message": "上下叠放对插板间净高 mated_height_mm 暂未填写，尚未完成叠板内侧器件 Z 向碰撞核验。",
            "details": {"mode": mode, "min_z_clearance_mm": min_z_clr},
            "recommendation": "确定排针+排母插合高度及铜柱高度后，在映射文件 stacking.mated_height_mm 中补齐并复核内侧最高器件（如电解电容、电感、接插件）。",
        })
    else:
        mh_val = float(mated_h)
        ha = stack_cfg.get("max_inner_height_a_mm")
        hb = stack_cfg.get("max_inner_height_b_mm")
        if ha is None:
            inner_a = "Top" if mode in {"top-to-bottom", "vertical"} else "Bottom"
            ha = mech_a["max_height_by_side_mm"].get(inner_a)
        if hb is None:
            inner_b = "Bottom" if mode in {"top-to-bottom", "vertical"} else "Top"
            hb = mech_b["max_height_by_side_mm"].get(inner_b)
        if ha is not None or hb is not None:
            used_z = float(ha or 0.0) + float(hb or 0.0)
            clearance = round(mh_val - used_z, 3)
            if clearance < min_z_clr:
                mech_errors.append({
                    "id": "B2B-Z-CLEARANCE-VIOLATION",
                    "severity": "error",
                    "evidence_class": "confirmed",
                    "message": (
                        f"叠板内侧器件总高 {used_z:.2f} mm（A={ha or 0:.2f} mm + B={hb or 0:.2f} mm），"
                        f"在对插高度 {mh_val:.2f} mm 下剩余净空 {clearance:.2f} mm < 最小安全净空 {min_z_clr:.2f} mm。"
                    ),
                    "details": {"mated_height_mm": mh_val, "height_a_mm": ha, "height_b_mm": hb, "clearance_mm": clearance},
                    "recommendation": "改用加高排针/排母+铜柱，或将高大器件（电解电容/直插接插件）移至叠板外侧。",
                })

    return mech_errors, mech_warnings, link_summaries


def cmd_board_to_board(args: argparse.Namespace) -> int:
    cfg = read_data(args.map)
    nets_a = _load_netlist_any(args.netlist_a)
    nets_b = _load_netlist_any(args.netlist_b)
    pin_a_map = _pin_map(nets_a)
    pin_b_map = _pin_map(nets_b)

    results = []
    errors = []
    for link in cfg.get("interfaces") or []:
        board_a = link.get("board_a", "BoardA")
        board_b = link.get("board_b", "BoardB")
        conn_a = link["connector_a"]
        conn_b = link["connector_b"]
        pins = list(link.get("pins") or [])
        if not pins and link.get("pin_count"):
            n = int(link["pin_count"])
            rev = bool(link.get("reverse_order"))
            pins = [
                {"pin_a": str(i), "pin_b": str(n - i + 1 if rev else i)}
                for i in range(1, n + 1)
            ]
        for entry in pins:
            pa = str(entry["pin_a"])
            pb = str(entry["pin_b"])
            net_a = pin_a_map.get((conn_a, pa))
            net_b = pin_b_map.get((conn_b, pb))
            dom_a, volt_a, leaf_a = _classify_net(net_a or "")
            dom_b, volt_b, leaf_b = _classify_net(net_b or "")
            status = "ok"
            note = ""

            has_explicit_rule = any(k in entry for k in ("expected_net", "expected_net_a", "expected_net_b", "allow_pair"))
            explicit_ok, explicit_err = _pair_explicitly_allowed(leaf_a, leaf_b, entry)

            if bool(net_a) != bool(net_b):
                if not entry.get("allow_nc"):
                    status = "error"
                    note = "一侧有网络连接而对侧未接/悬空"
            elif net_a and net_b:
                if dom_a != dom_b:
                    if {dom_a, dom_b} <= GROUND_DOMAINS and entry.get("allow_ground_tie"):
                        status = "ok"
                    else:
                        status = "error"
                        note = f"电源/信号/地域不一致: {dom_a} ({net_a}) vs {dom_b} ({net_b})"
                elif dom_a == "power":
                    if volt_a is not None and volt_b is not None and abs(volt_a - volt_b) > 0.05:
                        status = "error"
                        note = f"跨板电源电压冲突: {volt_a:g}V ({net_a}) vs {volt_b:g}V ({net_b})"
                    elif has_explicit_rule:
                        if not explicit_ok:
                            status = "error"
                            note = explicit_err
                    elif volt_a is not None and volt_b is not None and abs(volt_a - volt_b) <= 0.05:
                        status = "ok"
                    elif leaf_a.upper() != leaf_b.upper():
                        status = "error"
                        note = f"电源网络名不一致且无法证明同电压: {net_a} vs {net_b}"
                elif dom_a in GROUND_DOMAINS:
                    if has_explicit_rule and not explicit_ok:
                        status = "error"
                        note = explicit_err
                else:
                    # Signal domain: require exact normalized net match unless explicitly paired
                    if has_explicit_rule:
                        if not explicit_ok:
                            status = "error"
                            note = explicit_err
                    elif leaf_a.upper() != leaf_b.upper():
                        status = "error"
                        note = f"信号网络名不一致: {net_a} vs {net_b}（若为收发交叉或合法别名，请在映射表配置 allow_pair）"

            row = {
                "interface": f"{board_a}:{conn_a}-{pa} <-> {board_b}:{conn_b}-{pb}",
                "net_a": net_a,
                "net_b": net_b,
                "domain_a": dom_a,
                "domain_b": dom_b,
                "voltage_a": volt_a,
                "voltage_b": volt_b,
                "status": status,
                "note": note,
            }
            results.append(row)
            if status == "error":
                errors.append(row)

    mech_errors: list[dict] = []
    mech_warnings: list[dict] = []
    mech_links: list[dict] = []
    if getattr(args, "pcb_a", None) and getattr(args, "pcb_b", None):
        mech_a = _extract_pcb_mechanical_view(args.pcb_a, getattr(args, "board_index_a", 0))
        mech_b = _extract_pcb_mechanical_view(args.pcb_b, getattr(args, "board_index_b", 0))
        mech_errors, mech_warnings, mech_links = _evaluate_3d_stacking(cfg, mech_a, mech_b)
    elif cfg.get("stacking"):
        mech_warnings.append({
            "id": "B2B-MECH-PCB-SNAPSHOT-MISSING",
            "severity": "warning",
            "evidence_class": "requires measurement",
            "message": "映射表已声明 stacking 叠放关系，但调用时未提供 --pcb-a 与 --pcb-b，无法执行连接器安装面与 XY 坐标核对。",
            "details": {},
            "recommendation": "在调用 netlist_parity.py board-to-board 时同时传入两板 PCB 快照或 .kicad_pcb。",
        })

    total_blockers = len(errors) + len(mech_errors)
    report = {
        "mode": "board-to-board",
        "passed": total_blockers == 0,
        "summary": {
            "checked_pins": len(results),
            "errors": len(errors),
            "mechanical_errors": len(mech_errors),
            "mechanical_warnings": len(mech_warnings),
        },
        "pins": results,
        "errors": errors,
        "mechanical_links": mech_links,
        "mechanical_errors": mech_errors,
        "mechanical_warnings": mech_warnings,
    }
    write_json(args.out_dir / "board-interface-parity.json", report)
    lines = [
        "# 多板接口逐针与 3D 装联核对报告",
        "",
        f"- 结论：{'全部接口电气与机械项通过' if report['passed'] else f'存在 {len(errors)} 处电气错误、{len(mech_errors)} 处 3D 机械阻断错误'}",
        "",
    ]
    if mech_links or mech_errors or mech_warnings:
        lines.extend(["## 3D 叠板机械核对", ""])
        for ml in mech_links:
            lines.append(
                f"- `{ml['connector_a']}` ({ml['side_a']}) <-> `{ml['connector_b']}` ({ml['side_b']}) "
                f"[mode=`{ml['mode']}`]: 最大针脚偏移 `{ml['max_xy_offset_mm']:.3f} mm` "
                f"(ΔX={ml['mean_dx_mm']:+.3f} mm, ΔY={ml['mean_dy_mm']:+.3f} mm)"
            )
        for me in mech_errors:
            lines.append(f"- **[ERROR] {me['id']}**：{me['message']}")
        for mw in mech_warnings:
            lines.append(f"- **[WARNING] {mw['id']}**：{mw['message']}")
        lines.append("")

    lines.extend([
        "## 逐针信号与电源域核对",
        "",
        "| 接口针脚 | A 网名 | B 网名 | 状态 | 说明 |",
        "| --- | --- | --- | --- | --- |",
    ])
    for r in results:
        lines.append(f"| {r['interface']} | {r['net_a'] or 'NC'} | {r['net_b'] or 'NC'} | {r['status']} | {r['note']} |")
    write_text(args.out_dir / "board-interface-parity.md", "\n".join(lines) + "\n")
    return 0 if report["passed"] else 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)

    p1 = sub.add_parser("lceda-sch-pcb", help="Compare LCEDA schematic Protel2 netlist against PCB snapshot pads")
    p1.add_argument("--netlist", type=Path, required=True)
    p1.add_argument("--pcb", type=Path, required=True)
    p1.add_argument("--board-index", type=int, default=0)
    p1.add_argument("--ignore-nets", nargs="*", default=[])
    p1.add_argument("--out-dir", type=Path, required=True)

    p2 = sub.add_parser("lceda-vs-kicad", help="Compare LCEDA Protel2 netlist against KiCad XML netlist")
    p2.add_argument("--lceda-netlist", type=Path, required=True)
    p2.add_argument("--kicad-xml", type=Path, required=True)
    p2.add_argument("--ignore-nets", nargs="*", default=[])
    p2.add_argument("--out-dir", type=Path, required=True)

    p3 = sub.add_parser("board-to-board", help="Verify connector pin-to-pin interface and 3D stacking across two boards")
    p3.add_argument("--map", type=Path, required=True)
    p3.add_argument("--netlist-a", type=Path, required=True)
    p3.add_argument("--netlist-b", type=Path, required=True)
    p3.add_argument("--pcb-a", type=Path, default=None, help="Optional Board A PCB snapshot (pcb.json or .kicad_pcb)")
    p3.add_argument("--pcb-b", type=Path, default=None, help="Optional Board B PCB snapshot (pcb.json or .kicad_pcb)")
    p3.add_argument("--board-index-a", type=int, default=0)
    p3.add_argument("--board-index-b", type=int, default=0)
    p3.add_argument("--out-dir", type=Path, required=True)

    args = parser.parse_args()
    try:
        return {
            "lceda-sch-pcb": cmd_lceda_sch_pcb,
            "lceda-vs-kicad": cmd_lceda_vs_kicad,
            "board-to-board": cmd_board_to_board,
        }[args.mode](args)
    except (OSError, ValueError, KeyError, ET.ParseError, json.JSONDecodeError) as err:
        print(f"netlist_parity error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

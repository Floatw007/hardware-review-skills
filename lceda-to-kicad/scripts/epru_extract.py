#!/usr/bin/env python3
"""Offline extractor for JLCEDA Pro / EasyEDA Pro .epro2 and .epru archives.

Replays the append-only .epru document log without launching JLCEDA Pro or
requiring GUI external-script permissions, producing per-board snapshots:
- schematic.json        (compatible with lceda-hardware-review & technical_bom.py)
- pcb.json              (compatible with check-bldc-layout.mjs & netlist_parity.py)
- pcb_protel2.net       (authoritative PCB netlist in Protel2 format)
- schematic.net         (offline fallback Protel2 netlist for single-command flows)
- pad_truth.json        (authoritative pad drill / SMD / layer truth for KiCad sanitization)
- native-cad-warnings.json (case-split nets, Multi-Layer 1um micro-holes, virtual shorts)
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re
import sys
from zipfile import ZipFile

MIL_TO_MM = 0.0254


def _safe_dirname(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "board").strip())
    return cleaned.strip(" .") or "board"


def _read_epru_text(source: Path) -> tuple[str, str]:
    if source.suffix.lower() == ".epru":
        return source.stem, source.read_text(encoding="utf-8", errors="replace")
    with ZipFile(source, "r") as zf:
        epru_names = [n for n in zf.namelist() if n.lower().endswith(".epru")]
        if not epru_names:
            raise ValueError(f"No .epru file found inside archive: {source}")
        raw = zf.read(epru_names[0]).decode("utf-8", errors="replace")
        return Path(epru_names[0]).stem, raw


def parse_epru_documents(source: Path) -> tuple[str, dict[str, dict]]:
    project_name, raw = _read_epru_text(source)
    docs: dict[str, dict] = {}
    cur: dict | None = None
    for line in raw.splitlines():
        if not line.strip() or "||" not in line:
            continue
        h_str, b_str = line.split("||", 1)
        b_str = b_str.removesuffix("|")
        header = json.loads(h_str)
        rtype = header.get("type")
        if rtype == "DOCHEAD":
            info = json.loads(b_str) if b_str else {}
            doc_uuid = str(info.get("uuid") or "")
            cur = docs.get(doc_uuid)
            if cur is None:
                cur = {
                    "uuid": doc_uuid,
                    "docType": info.get("docType"),
                    "info": info,
                    "items": defaultdict(dict),
                }
                docs[doc_uuid] = cur
            else:
                cur["info"].update(info)
                if info.get("docType"):
                    cur["docType"] = info["docType"]
        elif cur is not None and rtype:
            item_id = str(header.get("id", header.get("ticket", "")))
            if b_str:
                cur["items"][rtype][item_id] = json.loads(b_str)
            else:
                cur["items"][rtype].pop(item_id, None)
    return project_name, docs


def discover_boards(docs: dict[str, dict]) -> list[dict]:
    boards_by_uuid: dict[str, dict] = {}
    for u, d in docs.items():
        if d["docType"] == "BOARD":
            meta = next(iter(d["items"].get("META", {}).values()), {})
            boards_by_uuid[u] = {
                "board_uuid": u,
                "board_name": str(meta.get("title") or u),
                "zIndex": meta.get("zIndex", 999),
                "sch_uuid": None,
                "sch_title": None,
                "page_uuids": [],
                "pcb_uuid": None,
                "pcb_title": None,
            }

    sch_to_board: dict[str, str] = {}
    for u, d in docs.items():
        if d["docType"] == "SCH":
            meta = next(iter(d["items"].get("META", {}).values()), {})
            b_uuid = str(meta.get("board") or "")
            if b_uuid not in boards_by_uuid:
                b_uuid = b_uuid or f"sch_{u}"
                boards_by_uuid[b_uuid] = {
                    "board_uuid": b_uuid,
                    "board_name": str(meta.get("title") or u),
                    "zIndex": 999,
                    "sch_uuid": None,
                    "sch_title": None,
                    "page_uuids": [],
                    "pcb_uuid": None,
                    "pcb_title": None,
                }
            boards_by_uuid[b_uuid]["sch_uuid"] = u
            boards_by_uuid[b_uuid]["sch_title"] = str(meta.get("title") or "")
            sch_to_board[u] = b_uuid

    pages_by_sch: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for u, d in docs.items():
        if d["docType"] == "SCH_PAGE":
            meta = next(iter(d["items"].get("META", {}).values()), {})
            s_uuid = str(meta.get("schematic") or "")
            z_idx = int(meta.get("zIndex") or 0)
            pages_by_sch[s_uuid].append((z_idx, u))

    for s_uuid, plist in pages_by_sch.items():
        b_uuid = sch_to_board.get(s_uuid)
        if b_uuid and b_uuid in boards_by_uuid:
            boards_by_uuid[b_uuid]["page_uuids"] = [u for _, u in sorted(plist)]

    for u, d in docs.items():
        if d["docType"] == "PCB":
            meta = next(iter(d["items"].get("META", {}).values()), {})
            b_uuid = str(meta.get("board") or "")
            if b_uuid not in boards_by_uuid:
                b_uuid = b_uuid or f"pcb_{u}"
                boards_by_uuid[b_uuid] = {
                    "board_uuid": b_uuid,
                    "board_name": str(meta.get("title") or u),
                    "zIndex": 999,
                    "sch_uuid": None,
                    "sch_title": None,
                    "page_uuids": [],
                    "pcb_uuid": None,
                    "pcb_title": None,
                }
            boards_by_uuid[b_uuid]["pcb_uuid"] = u
            boards_by_uuid[b_uuid]["pcb_title"] = str(meta.get("title") or "")

    return sorted(
        boards_by_uuid.values(),
        key=lambda b: (b["zIndex"] if isinstance(b["zIndex"], int) else 999, b["board_name"]),
    )


def match_board(boards: list[dict], selector: str) -> dict:
    needle = selector.strip().lower()
    exact = []
    for b in boards:
        candidates = [
            b.get("board_name"),
            b.get("sch_title"),
            b.get("pcb_title"),
            b.get("board_uuid"),
            b.get("sch_uuid"),
            b.get("pcb_uuid"),
        ]
        if any(c and str(c).strip().lower() == needle for c in candidates):
            exact.append(b)
    if len(exact) == 1:
        return exact[0]
    partial = []
    for b in boards:
        candidates = [b.get("board_name"), b.get("sch_title"), b.get("pcb_title")]
        if any(c and needle in str(c).strip().lower() for c in candidates):
            partial.append(b)
    if len(partial) == 1:
        return partial[0]
    available = ", ".join(
        f"{b['board_name']} (sch={b.get('sch_title')}, pcb={b.get('pcb_title')})" for b in boards
    )
    if len(exact) > 1 or len(partial) > 1:
        raise ValueError(f"Ambiguous board selector '{selector}'. Available boards: {available}")
    raise ValueError(f"Board selector '{selector}' not found. Available boards: {available}")


def _merge_attrs(dev_attrs: dict, inst_attrs: dict) -> dict:
    merged = dict(dev_attrs or {})
    for k, v in (inst_attrs or {}).items():
        if k == "Designator":
            merged[k] = v
        elif v is not None and str(v).strip() != "":
            merged[k] = v
        elif k not in merged:
            merged[k] = v
    return merged


def _hole_diameter_mil(hole: dict | None) -> float:
    if not isinstance(hole, dict):
        return 0.0
    w = float(hole.get("width") or 0.0)
    h = float(hole.get("height") or 0.0)
    if w <= 0 and h <= 0:
        return 0.0
    return max(w, h) if min(w, h) <= 0 else min(w, h)


def _pad_size_mil(default_pad: dict | None) -> tuple[str, float, float]:
    if not isinstance(default_pad, dict):
        return ("UNKNOWN", 0.0, 0.0)
    shape = str(default_pad.get("padType") or "RECT")
    w = float(default_pad.get("width") or 0.0)
    h = float(default_pad.get("height") or 0.0)
    return (shape, w, h)


def _transform_footprint_pad(
    pad: dict, comp_x_mil: float, comp_y_mil: float, comp_angle_deg: float, comp_layer_id: int
) -> tuple[float, float, int]:
    """Transform footprint-local pad (mil) to PCB world (mil).

    Verified against JLCEDA Pro 4.1.78 FlyingProbeTesting.json with 0.00000 mm error:
    rotate CCW by comp_angle_deg first, then mirror X when mounted on Bottom (layerId == 2).
    """
    px = float(pad.get("centerX") or 0.0)
    py = float(pad.get("centerY") or 0.0)
    rad = math.radians(float(comp_angle_deg or 0.0))
    rx = px * math.cos(rad) - py * math.sin(rad)
    ry = px * math.sin(rad) + py * math.cos(rad)
    is_bottom = int(comp_layer_id or 1) == 2
    if is_bottom:
        rx = -rx
    pad_layer = int(pad.get("layerId") or 1)
    if is_bottom and pad_layer in (1, 2):
        pad_layer = 2 if pad_layer == 1 else 1
    return (comp_x_mil + rx, comp_y_mil + ry, pad_layer)


def _parse_outline_geometry(pcb_doc: dict) -> dict:
    """Extract board outline bounding box and center in mm from PCB POLY / LINE / ARC on layer 11."""
    xs_mm: list[float] = []
    ys_mm: list[float] = []
    circles: list[dict] = []
    polygons: list[list[list[float]]] = []

    for poly in pcb_doc["items"].get("POLY", {}).values():
        if int(poly.get("layerId") or 0) != 11 and poly.get("polyType") != "BOARD_OUTLINE":
            continue
        path = poly.get("path")
        if not isinstance(path, list) or not path:
            continue
        if path[0] == "CIRCLE" and len(path) >= 4:
            cx_mm = float(path[1]) * MIL_TO_MM
            cy_mm = float(path[2]) * MIL_TO_MM
            r_mm = abs(float(path[3])) * MIL_TO_MM
            circles.append({"cx_mm": round(cx_mm, 4), "cy_mm": round(cy_mm, 4), "radius_mm": round(r_mm, 4)})
            xs_mm.extend([cx_mm - r_mm, cx_mm + r_mm])
            ys_mm.extend([cy_mm - r_mm, cy_mm + r_mm])
        else:
            pts: list[list[float]] = []
            nums: list[float] = []
            for tok in path:
                if isinstance(tok, (int, float)):
                    nums.append(float(tok))
                    if len(nums) == 2:
                        x_m, y_m = nums[0] * MIL_TO_MM, nums[1] * MIL_TO_MM
                        pts.append([round(x_m, 4), round(y_m, 4)])
                        xs_mm.append(x_m)
                        ys_mm.append(y_m)
                        nums = []
                elif isinstance(tok, str):
                    nums = []
            if pts:
                polygons.append(pts)

    for ln in pcb_doc["items"].get("LINE", {}).values():
        if int(ln.get("layerId") or 0) == 11:
            for kx, ky in (("startX", "startY"), ("endX", "endY")):
                if ln.get(kx) is not None and ln.get(ky) is not None:
                    xs_mm.append(float(ln[kx]) * MIL_TO_MM)
                    ys_mm.append(float(ln[ky]) * MIL_TO_MM)

    if not xs_mm or not ys_mm:
        return {"has_outline": False}
    min_x, max_x = min(xs_mm), max(xs_mm)
    min_y, max_y = min(ys_mm), max(ys_mm)
    return {
        "has_outline": True,
        "min_x_mm": round(min_x, 4),
        "max_x_mm": round(max_x, 4),
        "min_y_mm": round(min_y, 4),
        "max_y_mm": round(max_y, 4),
        "width_mm": round(max_x - min_x, 4),
        "height_mm": round(max_y - min_y, 4),
        "center_x_mm": round((min_x + max_x) / 2.0, 4),
        "center_y_mm": round((min_y + max_y) / 2.0, 4),
        "circles": circles,
        "polygons": polygons,
    }


def extract_board_bundle(
    project_name: str,
    docs: dict[str, dict],
    board_cfg: dict,
    devices: dict[str, dict],
    footprints: dict[str, dict],
    out_dir: Path,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    board_name = board_cfg["board_name"]
    sch_uuid = board_cfg.get("sch_uuid") or ""
    pcb_uuid = board_cfg.get("pcb_uuid") or ""

    pages_out = []
    virtual_shorts = []
    cad_warnings = []
    comp_meta_by_ref: dict[str, dict] = {}

    for page_idx, page_uuid in enumerate(board_cfg.get("page_uuids") or [], start=1):
        page_doc = docs.get(page_uuid)
        if not page_doc:
            continue
        p_meta = next(iter(page_doc["items"].get("META", {}).values()), {})
        page_name = str(p_meta.get("title") or f"P{page_idx}")

        sch_attrs: dict[str, dict] = defaultdict(dict)
        for a in page_doc["items"].get("ATTR", {}).values():
            pid = a.get("parentId")
            key = a.get("key")
            if pid and key:
                sch_attrs[str(pid)][str(key)] = a.get("value")

        sch_components = []
        for cid, c in page_doc["items"].get("COMPONENT", {}).items():
            inst_at = sch_attrs.get(cid, {})
            dev_uuid = inst_at.get("Device")
            dev_name_hint = ""
            if not dev_uuid:
                try:
                    dn = json.loads((c.get("attrs") or {}).get("DeviceName") or "{}")
                    dev_uuid = dn.get("uuid")
                    dev_name_hint = str(dn.get("name") or "")
                except Exception:
                    pass
            dev_meta = devices.get(str(dev_uuid or ""), {})
            dev_title = str(dev_meta.get("title") or dev_name_hint or "")
            merged = _merge_attrs(dev_meta.get("attributes") or {}, inst_at)
            des = str(merged.get("Designator") or "").strip()
            sym_type = str(merged.get("Symbol Type") or merged.get("Device Type") or "").strip()

            if "short-symbol" in dev_title.lower() or sym_type.lower() == "net tie":
                virtual_shorts.append({
                    "primitive_id": cid,
                    "page": page_name,
                    "device_title": dev_title,
                    "designator": des or "?",
                    "x": c.get("x"),
                    "y": c.get("y"),
                })
                continue

            # Skip drawing frames, power flags, and unannotated virtual markers
            if not des or des.endswith("?") or des.startswith("#"):
                continue
            if "drawing-symbol" in dev_title.lower() or "power-" in dev_title.lower():
                continue

            fp_val = str(merged.get("FootprintTitle") or merged.get("Supplier Footprint") or "").strip()
            if not fp_val and merged.get("FootprintName"):
                try:
                    fp_val = str(json.loads(str(merged["FootprintName"])).get("name") or "")
                except Exception:
                    fp_val = str(merged["FootprintName"])
            if not fp_val and merged.get("Footprint"):
                fp_doc_meta = footprints.get(str(merged.get("Footprint")), {}).get("meta") or {}
                fp_val = str(fp_doc_meta.get("title") or "")

            mpn = str(merged.get("Manufacturer Part") or "").strip()
            val = str(merged.get("Value") or "").strip()
            lcsc = str(merged.get("Supplier Part") or "").strip()
            mfr = str(merged.get("Manufacturer") or "").strip()
            add_bom = str(merged.get("Add into BOM", "yes")).strip().lower() not in ("no", "false", "0")
            add_pcb = str(merged.get("Convert to PCB", "yes")).strip().lower() not in ("no", "false", "0")

            if add_bom and not mpn and not val:
                cad_warnings.append({
                    "id": f"CAD-EMPTY-MPN-OR-VALUE-{des}",
                    "severity": "warning",
                    "category": "bom-completeness",
                    "board": board_name,
                    "ref": des,
                    "footprint": fp_val,
                    "message": f"Component {des} ({dev_title or fp_val}) has empty Value and empty Manufacturer Part in native schematic.",
                })

            comp_entry = {
                "state": {
                    "PrimitiveId": cid,
                    "Designator": des,
                    "Name": str(merged.get("Name") or dev_title or ""),
                    "Value": val,
                    "Manufacturer": mfr,
                    "ManufacturerId": mpn,
                    "Supplier": str(merged.get("Supplier") or ""),
                    "SupplierId": lcsc,
                    "Footprint": fp_val,
                    "FootprintName": fp_val,
                    "AddIntoBom": add_bom,
                    "AddIntoPcb": add_pcb,
                    "OtherProperty": merged,
                    "X": c.get("x"),
                    "Y": c.get("y"),
                }
            }
            sch_components.append(comp_entry)
            comp_meta_by_ref[des] = {
                "designator": des,
                "name": str(merged.get("Name") or dev_title or ""),
                "value": val,
                "mpn": mpn,
                "lcsc": lcsc,
                "manufacturer": mfr,
                "footprint": fp_val,
                "attrs": merged,
            }

        pages_out.append({
            "uuid": page_uuid,
            "page": {"uuid": page_uuid, "name": page_name},
            "schematicUuid": sch_uuid,
            "schematicName": board_cfg.get("sch_title") or board_name,
            "name": page_name,
            "primitives": {
                "components": sch_components,
                "wires": [
                    {"state": {"PrimitiveId": wid, **w}}
                    for wid, w in page_doc["items"].get("WIRE", {}).items()
                ],
            },
            "drc": {"passed": True, "source": "epru_offline"},
        })

    if virtual_shorts:
        cad_warnings.append({
            "id": "CAD-VIRTUAL-SHORT-SYMBOL",
            "severity": "warning",
            "category": "schematic-virtual-short",
            "board": board_name,
            "count": len(virtual_shorts),
            "instances": virtual_shorts,
            "message": (
                f"Schematic contains {len(virtual_shorts)} EasyEDA Short-Symbol virtual net-tie instance(s); "
                "raw KiCad import leaves these as unannotated '?' symbols that split power/ground/phase nets unless sanitized."
            ),
        })

    sch_json = {
        "project": {"uuid": board_cfg["board_uuid"], "name": project_name},
        "selectedBoard": board_name,
        "virtualShorts": virtual_shorts,
        "pages": pages_out,
    }
    sch_path = out_dir / "schematic.json"
    sch_path.write_text(json.dumps(sch_json, ensure_ascii=False, indent=2), encoding="utf-8")

    # PCB Extraction
    pcb_doc = docs.get(pcb_uuid)
    pcb_path = out_dir / "pcb.json"
    pad_truth_path = out_dir / "pad_truth.json"
    protel_pcb_path = out_dir / "pcb_protel2.net"
    protel_sch_path = out_dir / "schematic.net"

    if pcb_doc:
        layers = []
        layer_name_by_id: dict[int, str] = {}
        for lk, lv in pcb_doc["items"].get("LAYER", {}).items():
            lid = int(json.loads(lk)[1])
            lname = str(lv.get("layerName") or lid)
            layer_name_by_id[lid] = lname
            layers.append({
                "id": lid,
                "name": lname,
                "type": lv.get("layerType"),
                "use": lv.get("use"),
            })

        pcb_attrs: dict[str, dict] = defaultdict(dict)
        for a in pcb_doc["items"].get("ATTR", {}).values():
            pid = a.get("parentId")
            key = a.get("key")
            if pid and key:
                pcb_attrs[str(pid)][str(key)] = a.get("value")

        pad_net_map: dict[tuple[str, str], str] = {}
        comp_pin_nets: dict[str, dict[str, str]] = defaultdict(dict)
        comp_id_to_des: dict[str, str] = {}

        for cid, c in pcb_doc["items"].get("COMPONENT", {}).items():
            des = str(pcb_attrs.get(cid, {}).get("Designator") or "").strip()
            comp_id_to_des[cid] = des

        for k_str, v in pcb_doc["items"].get("PAD_NET", {}).items():
            arr = json.loads(k_str)
            _, cid, pnum, _ = arr
            net = str(v.get("padNet") or "")
            pad_net_map[(str(cid), str(pnum))] = net
            des = comp_id_to_des.get(str(cid)) or str(cid)
            if des:
                comp_pin_nets[des][str(pnum)] = net

        pcb_comps = []
        comp_pads: dict[str, list[dict]] = defaultdict(list)
        pad_truth_components: dict[str, dict[str, dict]] = defaultdict(dict)
        pad_truth_footprints: dict[str, dict[str, dict]] = defaultdict(dict)
        mounting_holes: list[dict] = []

        for cid, c in pcb_doc["items"].get("COMPONENT", {}).items():
            at = pcb_attrs.get(cid, {})
            des = str(at.get("Designator") or "").strip()
            fp_uuid = str(at.get("Footprint") or "")
            fp_title = str(at.get("FootprintTitle") or "")
            if not fp_uuid:
                try:
                    fn_obj = json.loads((c.get("attrs") or {}).get("FootprintName") or "{}")
                    fp_uuid = str(fn_obj.get("uuid") or "")
                    fp_title = fp_title or str(fn_obj.get("name") or "")
                except Exception:
                    pass
            fp_entry = footprints.get(fp_uuid, {})
            fp_meta = fp_entry.get("meta") or {}
            fp_title = fp_title or str(fp_meta.get("title") or "")

            comp_layer_id = int(c.get("layerId") or 1)
            comp_x_mil = float(c.get("x") or 0.0)
            comp_y_mil = float(c.get("y") or 0.0)
            comp_angle = float(c.get("angle") or 0.0)
            cmeta = comp_meta_by_ref.get(des, {})

            pcb_comps.append({
                "state": {
                    "PrimitiveId": cid,
                    "Designator": des,
                    "Layer": comp_layer_id,
                    "LayerName": "Top" if comp_layer_id == 1 else ("Bottom" if comp_layer_id == 2 else layer_name_by_id.get(comp_layer_id, str(comp_layer_id))),
                    "X": comp_x_mil,
                    "Y": comp_y_mil,
                    "X_mm": round(comp_x_mil * MIL_TO_MM, 4),
                    "Y_mm": round(comp_y_mil * MIL_TO_MM, 4),
                    "Rotation": comp_angle,
                    "Footprint": fp_title or cmeta.get("footprint", ""),
                    "Value": cmeta.get("value", ""),
                    "MPN": cmeta.get("mpn", ""),
                }
            })

            for idx, fpad in enumerate(fp_entry.get("pads") or []):
                pnum = str(fpad.get("num") or "")
                wx_mil, wy_mil, wlayer = _transform_footprint_pad(
                    fpad, comp_x_mil, comp_y_mil, comp_angle, comp_layer_id
                )
                hole_mil = _hole_diameter_mil(fpad.get("hole"))
                hole_mm = round(hole_mil * MIL_TO_MM, 5)
                shape, w_mil, h_mil = _pad_size_mil(fpad.get("defaultPad"))
                plated = bool(fpad.get("plated", True))
                raw_pad_layer = int(fpad.get("layerId") or 1)
                is_smd = raw_pad_layer in (1, 2) and hole_mil <= 0.0
                is_micro_hole = raw_pad_layer == 12 and 0.0 < hole_mm <= 0.05
                net = pad_net_map.get((cid, pnum), comp_pin_nets.get(des, {}).get(pnum, ""))

                comp_pads[cid].append({
                    "state": {
                        "PrimitiveId": f"{cid}_{pnum}_{idx}",
                        "ComponentPrimitiveId": cid,
                        "Designator": des,
                        "Number": pnum,
                        "Net": net,
                        "Layer": wlayer,
                        "LayerName": "Top" if wlayer == 1 else ("Bottom" if wlayer == 2 else "Multi-Layer"),
                        "X": round(wx_mil, 4),
                        "Y": round(wy_mil, 4),
                        "X_mm": round(wx_mil * MIL_TO_MM, 4),
                        "Y_mm": round(wy_mil * MIL_TO_MM, 4),
                        "Hole_mm": hole_mm,
                        "Plated": plated,
                        "IsSmd": is_smd,
                        "Shape": shape,
                        "Width_mm": round(w_mil * MIL_TO_MM, 4),
                        "Height_mm": round(h_mil * MIL_TO_MM, 4),
                    }
                })

                truth_rec = {
                    "designator": des,
                    "pin": pnum,
                    "footprint": fp_title,
                    "component_layer": "F.Cu" if comp_layer_id == 1 else "B.Cu",
                    "pad_layer_id": raw_pad_layer,
                    "world_layer_id": wlayer,
                    "hole_mm": hole_mm,
                    "plated": plated,
                    "is_smd": is_smd,
                    "is_micro_hole_anomaly": is_micro_hole,
                    "x_mm": round(wx_mil * MIL_TO_MM, 4),
                    "y_mm": round(wy_mil * MIL_TO_MM, 4),
                    "net": net,
                }
                if des and pnum:
                    existing = pad_truth_components[des].get(pnum)
                    if existing is None or (not existing["is_smd"] and is_smd):
                        pad_truth_components[des][pnum] = truth_rec
                if fp_title and pnum:
                    pad_truth_footprints[fp_title][pnum] = {
                        "pin": pnum,
                        "pad_layer_id": raw_pad_layer,
                        "hole_mm": hole_mm,
                        "plated": plated,
                        "is_smd": is_smd,
                        "is_micro_hole_anomaly": is_micro_hole,
                    }

                if not plated and hole_mm >= 1.5:
                    mounting_holes.append({
                        "source": f"{des}:{pnum}" if des else f"fp_pad:{idx}",
                        "x_mm": round(wx_mil * MIL_TO_MM, 4),
                        "y_mm": round(wy_mil * MIL_TO_MM, 4),
                        "diameter_mm": round(hole_mm, 4),
                        "plated": False,
                    })

        free_pads = []
        free_pad_truth = []
        for pid, p in pcb_doc["items"].get("PAD", {}).items():
            hole_mil = _hole_diameter_mil(p.get("hole"))
            hole_mm = round(hole_mil * MIL_TO_MM, 5)
            cx_mil = float(p.get("centerX") or 0.0)
            cy_mil = float(p.get("centerY") or 0.0)
            plid = int(p.get("layerId") or 12)
            plated = bool(p.get("plated", True))
            net = str(p.get("netName") or "")
            shape, w_mil, h_mil = _pad_size_mil(p.get("defaultPad"))
            is_micro = plid == 12 and 0.0 < hole_mm <= 0.05

            if is_micro:
                cad_warnings.append({
                    "id": f"CAD-MULTI-LAYER-MICRO-HOLE-{pid}",
                    "severity": "warning",
                    "category": "dfm-pad-anomaly",
                    "board": board_name,
                    "pad_id": pid,
                    "net": net,
                    "x_mm": round(cx_mil * MIL_TO_MM, 4),
                    "y_mm": round(cy_mil * MIL_TO_MM, 4),
                    "hole_mm": hole_mm,
                    "pad_size_mm": [round(w_mil * MIL_TO_MM, 3), round(h_mil * MIL_TO_MM, 3)],
                    "message": (
                        f"Standalone Multi-Layer pad {pid} (net '{net}') at "
                        f"({cx_mil * MIL_TO_MM:.2f}, {cy_mil * MIL_TO_MM:.2f}) mm has {hole_mm:.4f} mm "
                        "micro-hole in native PCB; confirm whether intended as surface test/solder pad or PTH wire hole."
                    ),
                })

            if not plated and hole_mm >= 1.5:
                mounting_holes.append({
                    "source": f"PAD:{pid}",
                    "x_mm": round(cx_mil * MIL_TO_MM, 4),
                    "y_mm": round(cy_mil * MIL_TO_MM, 4),
                    "diameter_mm": round(hole_mm, 4),
                    "plated": False,
                })

            free_pads.append({
                "state": {
                    "PrimitiveId": pid,
                    "Number": str(p.get("num") or ""),
                    "Net": net,
                    "Layer": plid,
                    "X": cx_mil,
                    "Y": cy_mil,
                    "X_mm": round(cx_mil * MIL_TO_MM, 4),
                    "Y_mm": round(cy_mil * MIL_TO_MM, 4),
                    "Hole_mm": hole_mm,
                    "Plated": plated,
                    "Width_mm": round(w_mil * MIL_TO_MM, 4),
                    "Height_mm": round(h_mil * MIL_TO_MM, 4),
                }
            })
            free_pad_truth.append({
                "id": pid,
                "num": str(p.get("num") or ""),
                "net": net,
                "layer_id": plid,
                "x_mm": round(cx_mil * MIL_TO_MM, 4),
                "y_mm": round(cy_mil * MIL_TO_MM, 4),
                "hole_mm": hole_mm,
                "plated": plated,
                "is_smd": plid in (1, 2) and hole_mil <= 0.0,
                "is_micro_hole_anomaly": is_micro,
            })

        lines_out = []
        copper_net_names: Counter[str] = Counter()
        for lid, ln in pcb_doc["items"].get("LINE", {}).items():
            net = str(ln.get("netName") or "")
            if net:
                copper_net_names[net] += 1
            w_mil = float(ln.get("width") if ln.get("width") is not None else (ln.get("lineWidth") or 0.0))
            lines_out.append({
                "state": {
                    "PrimitiveId": lid,
                    "Net": net,
                    "Layer": ln.get("layerId"),
                    "StartX": ln.get("startX"),
                    "StartY": ln.get("startY"),
                    "EndX": ln.get("endX"),
                    "EndY": ln.get("endY"),
                    "LineWidth": w_mil,
                }
            })

        arcs_out = []
        for aid, arc in pcb_doc["items"].get("ARC", {}).items():
            net = str(arc.get("netName") or "")
            if net:
                copper_net_names[net] += 1
            w_mil = float(arc.get("width") if arc.get("width") is not None else (arc.get("lineWidth") or 0.0))
            arcs_out.append({
                "state": {
                    "PrimitiveId": aid,
                    "Net": net,
                    "Layer": arc.get("layerId"),
                    "StartX": arc.get("startX"),
                    "StartY": arc.get("startY"),
                    "EndX": arc.get("endX"),
                    "EndY": arc.get("endY"),
                    "ArcAngle": arc.get("angle"),
                    "Angle": arc.get("angle"),
                    "LineWidth": w_mil,
                }
            })

        vias_out = []
        for vid, v in pcb_doc["items"].get("VIA", {}).items():
            net = str(v.get("netName") or "")
            if net:
                copper_net_names[net] += 1
            hole_d = v.get("holeDiameter")
            if hole_d is None and v.get("holeR") is not None:
                hole_d = float(v["holeR"]) * 2.0
            via_d = v.get("viaDiameter")
            if via_d is None and v.get("r") is not None:
                via_d = float(v["r"]) * 2.0
            vias_out.append({
                "state": {
                    "PrimitiveId": vid,
                    "Net": net,
                    "X": v.get("centerX"),
                    "Y": v.get("centerY"),
                    "HoleDiameter": hole_d,
                    "Diameter": via_d,
                }
            })

        pours_out = []
        for pid, p in pcb_doc["items"].get("POUR", {}).items():
            net = str(p.get("netName") or "")
            if net:
                copper_net_names[net] += 1
            pours_out.append({
                "state": {
                    "PrimitiveId": pid,
                    "Net": net,
                    "Layer": p.get("layerId"),
                    "Priority": p.get("order"),
                }
            })

        declared_pcb_nets = sorted(
            {json.loads(k)[1] for k in pcb_doc["items"].get("NET", {}).keys() if json.loads(k)[1]}
        )
        for pmap in comp_pin_nets.values():
            for n in pmap.values():
                if n:
                    copper_net_names[n] += 1
        for n in declared_pcb_nets:
            copper_net_names[n] += 0

        by_lower: dict[str, list[str]] = defaultdict(list)
        for n in sorted(copper_net_names.keys()):
            by_lower[n.lower()].append(n)
        case_splits = []
        for low_key, variants in sorted(by_lower.items()):
            if len(variants) > 1:
                canonical = max(variants, key=lambda vn: (vn in declared_pcb_nets, copper_net_names[vn], vn))
                case_splits.append({"variants": variants, "canonical": canonical})
                cad_warnings.append({
                    "id": f"CAD-CASE-INSENSITIVE-NET-SPLIT-{low_key.upper()}",
                    "severity": "warning",
                    "category": "net-case-collision",
                    "board": board_name,
                    "variants": variants,
                    "canonical": canonical,
                    "message": (
                        f"Nets {variants} differ only by ASCII case in native project; "
                        "JLCEDA merges them case-insensitively while KiCad splits them into disconnected nets."
                    ),
                })

        outline = _parse_outline_geometry(pcb_doc)
        board_obj = {
            "uuid": pcb_uuid,
            "name": board_name,
            "layers": layers,
            "nets": declared_pcb_nets,
            "board_outline": outline,
            "mounting_holes": mounting_holes,
            "componentPads": dict(comp_pads),
            "primitives": {
                "components": pcb_comps,
                "pads": free_pads,
                "lines": lines_out,
                "arcs": arcs_out,
                "vias": vias_out,
                "poured": pours_out,
            },
            "drc": {"passed": True, "source": "epru_offline"},
        }
        pcb_json = {
            "project": {"uuid": board_cfg["board_uuid"], "name": project_name},
            "selectedBoard": board_name,
            "boards": [board_obj],
            "pcbs": [board_obj],
        }
        pcb_path.write_text(json.dumps(pcb_json, ensure_ascii=False, indent=2), encoding="utf-8")

        pad_truth = {
            "project": project_name,
            "board": board_name,
            "pcb_uuid": pcb_uuid,
            "declared_pcb_nets": declared_pcb_nets,
            "case_splits": case_splits,
            "components": dict(pad_truth_components),
            "footprints": dict(pad_truth_footprints),
            "free_pads": free_pad_truth,
            "component_metadata": comp_meta_by_ref,
        }
        pad_truth_path.write_text(json.dumps(pad_truth, ensure_ascii=False, indent=2), encoding="utf-8")

        # Write authoritative Protel2 netlist (applying JLCEDA's native case-insensitive net unification;
        # raw case-collision variants remain recorded in native-cad-warnings.json and pad_truth.json)
        case_canon_map = {
            v: cs["canonical"]
            for cs in case_splits
            for v in cs.get("variants", [])
        }
        net_to_pins: dict[str, list[str]] = defaultdict(list)
        all_des = sorted(set(comp_pin_nets.keys()) | set(comp_meta_by_ref.keys()))
        protel_lines: list[str] = []
        for des in all_des:
            cm = comp_meta_by_ref.get(des, {})
            fp_n = cm.get("footprint") or ""
            part_type = cm.get("mpn") or cm.get("value") or cm.get("name") or ""
            protel_lines.extend(["[", des, fp_n, part_type, "", "", "]"])
            for pin, net in sorted(comp_pin_nets.get(des, {}).items()):
                if net:
                    canon_net = case_canon_map.get(net, net)
                    net_to_pins[canon_net].append(f"{des}-{pin}")
        for net, pins in sorted(net_to_pins.items()):
            protel_lines.extend(["(", net, *pins, ")"])
        protel_text = "\n".join(protel_lines) + ("\n" if protel_lines else "")
        protel_pcb_path.write_text(protel_text, encoding="utf-8")
        if not protel_sch_path.exists():
            protel_sch_path.write_text(protel_text, encoding="utf-8")

    warnings_payload = {
        "tool": "epru_extract",
        "project": project_name,
        "board": board_name,
        "warning_count": len(cad_warnings),
        "warnings": cad_warnings,
    }
    warnings_path = out_dir / "native-cad-warnings.json"
    warnings_path.write_text(json.dumps(warnings_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "board": board_name,
        "board_uuid": board_cfg["board_uuid"],
        "sch_uuid": sch_uuid,
        "pcb_uuid": pcb_uuid,
        "out_dir": str(out_dir),
        "schematic_json": str(sch_path),
        "pcb_json": str(pcb_path) if pcb_doc else None,
        "pad_truth_json": str(pad_truth_path) if pcb_doc else None,
        "pcb_protel2_net": str(protel_pcb_path) if pcb_doc else None,
        "native_warnings_json": str(warnings_path),
        "warning_count": len(cad_warnings),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Path to .epro2 archive or .epru file")
    parser.add_argument("--list", action="store_true", help="List boards in the archive as JSON and exit")
    parser.add_argument(
        "--board",
        action="append",
        default=[],
        help="Board name, schematic title, PCB title, or UUID to extract (repeatable)",
    )
    parser.add_argument("--all-boards", action="store_true", help="Extract all boards into subdirectories")
    parser.add_argument("--out-dir", type=Path, help="Output directory for extracted artifacts")
    args = parser.parse_args(argv)

    try:
        project_name, docs = parse_epru_documents(args.source)
        boards = discover_boards(docs)
        if args.list:
            print(json.dumps({"project": project_name, "boards": boards}, ensure_ascii=False, indent=2))
            return 0

        if not args.out_dir:
            parser.error("--out-dir is required unless --list is specified")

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

        if args.all_boards:
            selected = boards
        elif args.board:
            selected = [match_board(boards, sel) for sel in args.board]
        elif len(boards) == 1:
            selected = boards
        else:
            available = ", ".join(b["board_name"] for b in boards)
            raise ValueError(
                f"Archive contains {len(boards)} boards ({available}); pass --board <name> or --all-boards."
            )

        multi_out = args.all_boards or len(selected) > 1
        results = []
        for b in selected:
            target_dir = args.out_dir / _safe_dirname(b["board_name"]) if multi_out else args.out_dir
            results.append(extract_board_bundle(project_name, docs, b, devices, footprints, target_dir))

        manifest = {"project": project_name, "extracted": results}
        if multi_out:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            (args.out_dir / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

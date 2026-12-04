"""Seed, validate and export the technical BOM used in hardware reviews."""

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path


def _default_profile_path() -> Path:
    explicit = os.environ.get("HARDWARE_REVIEW_PROFILE")
    if explicit:
        return Path(explicit)
    codex_home = os.environ.get("CODEX_HOME")
    base = Path(codex_home) if codex_home else (Path.home() / ".codex")
    return base / "hardware-review/part-fields.sqlite3"


DEFAULT_PROFILE = _default_profile_path()
KEY = re.compile(r"[a-z][a-z0-9_]*")
LCSC = re.compile(r"C[0-9]+", re.IGNORECASE)
UNKNOWN_STATES = {"unknown", "not-applicable"}
SPEC_STATES = UNKNOWN_STATES | {
    "datasheet-guaranteed", "datasheet-typical", "vendor-claimed",
    "measured", "engineering-estimate",
}
REQUEST_STATES = {"open", "in-progress", "resolved", "unresolved"}

BASE_FIELDS = {
    "capacitor": ("capacitance", "rated_voltage"),
    "inductor": ("inductance", "saturation_current", "temperature_rise_current", "dcr"),
    "ferrite": ("impedance_at_frequency", "rated_current_continuous", "dcr"),
    "resistor": ("resistance", "rated_power", "maximum_working_voltage"),
    "shunt": ("resistance", "rated_power", "tcr"),
    "mosfet": ("vds_max", "vgs_max", "rated_current_continuous", "rds_on", "gate_charge"),
    "transistor": ("rated_voltage", "rated_current_continuous", "power_dissipation"),
    "diode": ("reverse_voltage", "rated_current_continuous"),
    "tvs": ("vrwm", "clamping_voltage", "peak_pulse_current"),
    "protection": ("vrwm", "clamping_voltage", "peak_pulse_current"),
    "connector": ("rated_voltage", "rated_current_continuous"),
    "fuse": ("rated_voltage", "rated_current_continuous", "breaking_capacity"),
    "power_ic": ("supply_operating_range", "output_current_limit"),
    "gate_driver": ("supply_operating_range", "gate_source_current", "gate_sink_current"),
    "crystal": ("frequency", "load_capacitance"),
    "ic": ("supply_operating_range",),
}

CATALOG_CLASS_HINTS = {
    "mosfet": ({"Drain to Source Voltage", "Drain to Source Voltage (Vdss)"}, {"Gate Charge(Qg)", "Gate Charge (Qg)", "Rds(on)"}),
    "gate_driver": ({"Driven Configuration", "Number of Drivers"}, {"Load Type", "Current - Output High(IOH)", "Peak Output Current"}),
    "tvs": ({"Reverse Standoff Voltage(Vrwm)", "Reverse Stand-Off Voltage (Vrwm)", "Working Voltage"}, {"Clamping Voltage", "Clamping Voltage@Ipp"}),
    "connector": ({"Current Rating", "Number of Pins", "Number of Positions"}, {"Pitch", "Number of Rows"}),
    "diode": ({"Diode Configuration", "Reverse Voltage (Vr)"}, {"Current - Rectified", "Forward Voltage (Vf@If)"}),
    "capacitor": ({"Capacitance"}, {"Voltage Rated", "Voltage Rating", "Rated Voltage"}),
    "inductor": ({"Inductance"}, {"DC Resistance(DCR)", "DC Resistance (DCR)", "Current - Saturation(Isat)", "Saturation Current (Isat)"}),
    "resistor": ({"Resistance"}, {"Power(Watts)", "Power (Watts)", "Rated Power"}),
}

_MOSFET_KEYWORDS = re.compile(
    r"\b(?:mosfet|nmos|pmos|fet|ao34\d+|aon\d+|irf[a-z]?\d+|irl[a-z]?\d+|si23\d+|csd\d+|fdn\d+|bss\d+|2n700\d)\b",
    re.IGNORECASE,
)
_TVS_KEYWORDS = re.compile(
    r"\b(?:tvs|esd|smaj|smbj|smcj|pesd|prtr|usblc|tpd\d+|srv05|clamp)\b",
    re.IGNORECASE,
)
_SHUNT_KEYWORDS = re.compile(
    r"\b(?:shunt|current[_\s-]*sense|isense|csense|kelvin)\b|电流采样|电流检测|采样电阻|分流电阻",
    re.IGNORECASE,
)
_VOLTAGE_DIVIDER_EXCLUDE_RE = re.compile(r"\b(?:voltage[_\s-]*sense|vsense|divider|fb)\b|分压", re.IGNORECASE)
_MILLIOHM_VALUE_RE = re.compile(r"^\s*(?:r0\d+|0\.0\d+|\d+(?:\.\d+)?\s*m(?:r|ohm|ω|Ω))\s*$", re.IGNORECASE)
_GATE_DRIVER_KEYWORDS = re.compile(
    r"\b(?:gate[_\s-]*driver|drv\d+|ir2\d+|ucc2\d+|eg2\d+|fd62\d+|lm51\d+)\b",
    re.IGNORECASE,
)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def text(value):
    if isinstance(value, dict):
        value = value.get("name")
    return str(value).strip() if value is not None else ""


def optional_flag(value):
    return value if isinstance(value, bool) else None


def part(ref, manufacturer, mpn, lcsc, footprint, value, in_bom, dnp, on_board, datasheet):
    code = text(lcsc)
    return {
        "ref": text(ref), "manufacturer": text(manufacturer) or None,
        "mpn": text(mpn) or None, "lcsc": code.upper() if LCSC.fullmatch(code) else None,
        "package": None, "footprint": text(footprint) or None, "value": text(value) or None,
        "in_bom": optional_flag(in_bom), "dnp": optional_flag(dnp),
        "on_board": optional_flag(on_board), "datasheet": text(datasheet) or None,
        "part_class": None, "catalog_attributes": {}, "specs": [], "notes": [],
    }


_REF_PREFIX_RE = re.compile(r"^([A-Za-z]+)")
_SMD_RES_FP_RE = re.compile(r"(?:^|[:_\s-])R\d{4}\b", re.IGNORECASE)
_CONN_FP_RE = re.compile(r"(?:conn|hdr|wafer|jst|molex|pinheader|pinsocket|vh-|xh-|gh\d|ph\d)", re.IGNORECASE)


def _infer_lceda_class(attrs, value, mpn, ref="", footprint=""):
    attr_keys = set((attrs or {}).keys())
    matched = [
        kind
        for kind, alias_groups in CATALOG_CLASS_HINTS.items()
        if all(bool(group & attr_keys) for group in alias_groups)
    ]
    hint_text = f"{text(value)} {text(mpn)} {text(footprint)} {' '.join(map(str, (attrs or {}).values()))}"
    if "resistor" in matched:
        is_shunt = not _VOLTAGE_DIVIDER_EXCLUDE_RE.search(hint_text) and (
            _SHUNT_KEYWORDS.search(hint_text) or _MILLIOHM_VALUE_RE.match(text(value))
        )
        return "shunt" if is_shunt else "resistor"
    if len(matched) == 1:
        return matched[0]
    if "mosfet" in matched or _MOSFET_KEYWORDS.search(hint_text):
        return "mosfet"
    if _TVS_KEYWORDS.search(hint_text):
        return "tvs"
    if matched:
        return matched[0]

    # Fallback inference from reference designator + footprint/value
    m_pref = _REF_PREFIX_RE.match(text(ref))
    prefix = m_pref.group(1).upper() if m_pref else ""
    if prefix in {"U", "IC"}:
        if _CONN_FP_RE.search(text(footprint)) or _CONN_FP_RE.search(text(value)):
            return "connector"
        if _SMD_RES_FP_RE.search(text(footprint)) or _MILLIOHM_VALUE_RE.match(text(value)):
            return "shunt" if _MILLIOHM_VALUE_RE.match(text(value)) else "resistor"
        if _GATE_DRIVER_KEYWORDS.search(hint_text):
            return "gate_driver"
        return "ic"
    if prefix == "C":
        return "capacitor"
    if prefix in {"R", "RS"}:
        return "shunt" if _MILLIOHM_VALUE_RE.match(text(value)) else "resistor"
    if prefix == "L":
        return "inductor"
    if prefix in {"FB", "RFB", "B"}:
        return "ferrite"
    if prefix in {"D", "TVS", "ZD", "ESD"}:
        return "tvs" if (prefix in {"TVS", "ESD"} or _TVS_KEYWORDS.search(hint_text)) else "diode"
    if prefix == "Q":
        return "mosfet" if _MOSFET_KEYWORDS.search(hint_text) else "transistor"
    if prefix in {"CN", "J", "P", "H", "CON"}:
        return "connector"
    if prefix in {"Y", "X"}:
        return "crystal"
    if prefix == "F":
        return "fuse"
    return None


def lceda_parts(snapshot, schematic_uuid=None):
    for page in snapshot.get("pages", []):
        if schematic_uuid and str(page.get("schematicUuid") or "").lower() != schematic_uuid.lower():
            continue
        for item in page.get("primitives", {}).get("components", []):
            state = {key.lower(): value for source in (item.get("enumerable", {}), item.get("state", {}))
                     for key, value in source.items()}
            if str(state.get("componenttype", "")).lower() in {"sheet", "netflag", "powerflag", "short_symbol", "netlabel", "bus_entry"}:
                continue
            attrs = state.get("otherproperty") or {}
            mpn = state.get("manufacturerid") or attrs.get("Manufacturer Part") or attrs.get("MPN")
            lcsc = state.get("supplierid") or attrs.get("LCSC Part") or attrs.get("Supplier Part")
            value = attrs.get("Value") or state.get("value") or state.get("name")
            if text(value).startswith("={"):
                value = mpn
            row = part(state.get("designator"), state.get("manufacturer") or attrs.get("Manufacturer"), mpn,
                       lcsc, state.get("footprint"), value,
                       state.get("addintobom"), state.get("dnp"), state.get("addintopcb"),
                       attrs.get("Datasheet"))
            row["catalog_attributes"] = attrs
            row["part_class"] = _infer_lceda_class(attrs, value, mpn, state.get("designator"), state.get("footprint"))
            row["source_anchors"] = [{
                "page": page.get("page", {}).get("name") or page.get("page", {}).get("uuid"),
                "page_uuid": page.get("page", {}).get("uuid"),
                "schematic_uuid": page.get("schematicUuid"),
                "id": state.get("primitiveid"),
                "unit": state.get("subpartname"),
            }]
            yield row


def _infer_kicad_class(comp):
    kind = text(comp.get("type")).lower()
    hint_text = " ".join(
        text(comp.get(k)) for k in ("value", "mpn", "description", "lib_id", "keywords")
    )
    if kind == "resistor":
        is_shunt = (
            not _VOLTAGE_DIVIDER_EXCLUDE_RE.search(hint_text)
            and (_SHUNT_KEYWORDS.search(hint_text) or _MILLIOHM_VALUE_RE.match(text(comp.get("value"))))
        )
        return "shunt" if is_shunt else "resistor"
    if kind == "diode":
        return "tvs" if _TVS_KEYWORDS.search(hint_text) else "diode"
    if kind == "transistor":
        return "mosfet" if _MOSFET_KEYWORDS.search(hint_text) else "transistor"
    if kind == "protection":
        return "tvs" if _TVS_KEYWORDS.search(hint_text) else "protection"
    if kind == "motor_driver":
        return "gate_driver" if _GATE_DRIVER_KEYWORDS.search(hint_text) else "power_ic"
    if kind in BASE_FIELDS:
        return kind
    mapping = {
        "ferrite_bead": "ferrite",
        "power_management": "power_ic",
        "led": "diode",
        "oscillator": "crystal",
        "varistor": "tvs",
        "resistor_network": "resistor",
        "mcu": "ic",
        "adc": "ic",
        "dac": "ic",
        "fpga": "ic",
        "memory": "ic",
        "sensor": "ic",
        "communication": "ic",
        "interface": "ic",
        "audio": "ic",
        "clock": "ic",
        "other_ic": "ic",
    }
    return mapping.get(kind)


def kicad_parts(snapshot):
    sheet_names = {}
    for idx, sheet in enumerate(snapshot.get("sheets") or []):
        if isinstance(sheet, dict):
            sheet_names[idx] = sheet.get("name") or sheet.get("file") or f"sheet_{idx}"
        elif isinstance(sheet, str):
            sheet_names[idx] = sheet

    for comp in snapshot.get("components", []):
        if text(comp.get("reference")).startswith(("#PWR", "#FLG")) or comp.get("type") in {"power_symbol", "power_flag", "flag"}:
            continue
        row = part(comp.get("reference"), comp.get("manufacturer"), comp.get("mpn"),
                   comp.get("lcsc"), comp.get("footprint"), comp.get("value"),
                   comp.get("in_bom"), comp.get("dnp"), comp.get("on_board"), comp.get("datasheet"))
        row["part_class"] = _infer_kicad_class(comp)
        sheet_idx = comp.get("_sheet")
        page_label = sheet_names.get(sheet_idx, f"sheet_{sheet_idx}" if sheet_idx is not None else None)
        row["source_anchors"] = [{
            "page": page_label,
            "sheet_index": sheet_idx,
            "id": comp.get("instance_path") or comp.get("uuid"),
            "unit": comp.get("unit"),
        }]
        yield row


def collect_parts(rows):
    parts = {}
    warnings = []
    for row in rows:
        ref = row["ref"]
        if not ref:
            warnings.append({"issue": "unannotated-component", "candidate": row})
            continue
        if ref not in parts:
            parts[ref] = row
            continue
        existing = parts[ref]
        anchors = existing["source_anchors"] + row["source_anchors"]
        units = [anchor.get("unit") for anchor in anchors]
        sch_uuids = {anchor.get("schematic_uuid") for anchor in anchors if anchor.get("schematic_uuid")}
        identity_fields = ("manufacturer", "mpn", "lcsc", "footprint", "value", "in_bom", "dnp", "on_board")
        same_schematic = len(sch_uuids) <= 1
        if same_schematic and all(units) and len(set(units)) == len(units) and all(
            existing[key] == row[key] for key in identity_fields
        ):
            existing["source_anchors"] = anchors
        else:
            existing["identity_status"] = "conflict"
            warnings.append({"issue": "duplicate-reference", "ref": ref, "candidate": row})
    return list(parts.values()), warnings


@contextmanager
def atomic_output(path, *, encoding="utf-8", newline=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding=encoding, newline=newline, delete=False
    )
    temporary = Path(handle.name)
    try:
        with handle:
            yield handle
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, data):
    with atomic_output(path) as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


_BOM_DES_COLS = {"designator", "designators", "ref", "refdes", "reference", "位号"}
_BOM_MPN_COLS = {"manufacturer part", "mpn", "mfr part", "mfg part", "part number", "型号", "厂家型号"}
_BOM_LCSC_COLS = {"supplier part", "lcsc", "lcsc part", "jlcpcb part", "编号", "供应商编号", "立创商城编号"}
_BOM_MFR_COLS = {"manufacturer", "mfr", "mfg", "制造商", "品牌", "厂家"}
_BOM_VAL_COLS = {"value", "comment", "值", "参数"}
_BOM_FP_COLS = {"footprint", "package", "封装"}


def _load_external_bom_table(bom_path: Path) -> dict[str, dict[str, str]]:
    rows = []
    if bom_path.suffix.lower() in {".xlsx", ".xlsm"}:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(bom_path, read_only=True, data_only=True)
        ws = wb.active
        for r in ws.iter_rows(values_only=True):
            rows.append(["" if c is None else str(c).strip() for c in r])
        wb.close()
    else:
        raw_b = bom_path.read_bytes()
        decoded = None
        for enc in ("utf-8-sig", "utf-16", "gb18030", "latin-1"):
            try:
                decoded = raw_b.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        decoded = decoded or raw_b.decode("utf-8", errors="replace")
        delim = "\t" if decoded[:4096].count("\t") > decoded[:4096].count(",") else ","
        for r in csv.reader(decoded.splitlines(), delimiter=delim):
            rows.append([c.strip() for c in r])

    header_idx = None
    cmap = {}
    for idx, r in enumerate(rows[:20]):
        low = [c.lower().strip() for c in r]
        if any(c in _BOM_DES_COLS for c in low):
            header_idx = idx
            for ci, cn in enumerate(low):
                if cn in _BOM_DES_COLS and "des" not in cmap:
                    cmap["des"] = ci
                elif cn in _BOM_MPN_COLS and "mpn" not in cmap:
                    cmap["mpn"] = ci
                elif cn in _BOM_LCSC_COLS and "lcsc" not in cmap:
                    cmap["lcsc"] = ci
                elif cn in _BOM_MFR_COLS and "manufacturer" not in cmap:
                    cmap["manufacturer"] = ci
                elif cn in _BOM_VAL_COLS and "value" not in cmap:
                    cmap["value"] = ci
                elif cn in _BOM_FP_COLS and "footprint" not in cmap:
                    cmap["footprint"] = ci
            break
    if header_idx is None or "des" not in cmap:
        raise ValueError(f"Could not find Designator column in external BOM: {bom_path}")

    out = {}
    for r in rows[header_idx + 1:]:
        if not r or cmap["des"] >= len(r):
            continue
        refs = [d.strip() for d in re.split(r"[,;，；\s]+", r[cmap["des"]]) if d.strip()]
        if not refs:
            continue
        rec = {k: (r[ci].strip() if ci < len(r) else "") for k, ci in cmap.items() if k != "des"}
        for ref in refs:
            out[ref] = rec
    return out


def _merge_external_bom_into_parts(parts: list[dict], ext_bom: dict[str, dict[str, str]], warnings: list[dict]) -> None:
    seen_refs = set()
    for p in parts:
        ref = p["ref"]
        seen_refs.add(ref)
        ext = ext_bom.get(ref)
        if not ext:
            continue
        filled = []
        for field in ("mpn", "lcsc", "manufacturer", "value", "footprint"):
            ext_val = text(ext.get(field))
            if not ext_val:
                continue
            if field == "lcsc":
                ext_val = ext_val.upper() if LCSC.fullmatch(ext_val) else ""
                if not ext_val:
                    continue
            cur_val = text(p.get(field))
            if not cur_val:
                p[field] = ext_val
                filled.append(field)
            elif field in {"mpn", "lcsc"} and cur_val.lower() != ext_val.lower():
                warnings.append({
                    "issue": "external-bom-conflict",
                    "ref": ref,
                    "field": field,
                    "schematic_value": cur_val,
                    "external_bom_value": ext_val,
                })
        if filled:
            p["part_class"] = _infer_lceda_class(
                p.get("catalog_attributes") or {}, p.get("value"), p.get("mpn"), ref, p.get("footprint")
            ) or p.get("part_class")
            warnings.append({"issue": "filled-from-external-bom", "ref": ref, "fields": filled})

    for ext_ref in sorted(set(ext_bom.keys()) - seen_refs):
        warnings.append({"issue": "external-bom-extra-ref", "ref": ext_ref, "row": ext_bom[ext_ref]})


def seed(args):
    path = args.input.resolve()
    raw = path.read_bytes()
    parsed = json.loads(raw.decode("utf-8-sig"))
    if args.format == "lceda":
        rows = lceda_parts(parsed, schematic_uuid=args.schematic_uuid)
    else:
        rows = kicad_parts(parsed)
    parts, warnings = collect_parts(rows)
    if getattr(args, "merge_bom", None):
        ext_table = _load_external_bom_table(args.merge_bom.resolve())
        _merge_external_bom_into_parts(parts, ext_table, warnings)
    if not parts:
        raise ValueError("The source contains no annotated parts")
    output = args.out_dir / "technical-bom.json"
    if output.exists():
        raise ValueError(f"Technical BOM already exists at {output}. Use a new review directory.")
    input_meta = {"path": str(path), "format": args.format, "sha256": sha256(raw)}
    if getattr(args, "merge_bom", None):
        mb = args.merge_bom.resolve()
        input_meta["merged_external_bom"] = {"path": str(mb), "sha256": sha256(mb.read_bytes())}
    write_json(output, {
        "schema_version": 1,
        "scope": {key: getattr(args, key) for key in ("project", "board", "revision", "variant")},
        "input": input_meta,
        "inventory_warnings": warnings, "parts": parts, "requests": [],
    })
    print(f"{output}: {len(parts)} components, {len(warnings)} inventory warnings")


def identifier(value):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError(f"Invalid category or field key: {value!r}")
    return value


def learn(args):
    kind = identifier(args.part_class)
    field = identifier(args.field)
    args.profile.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.profile)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS fields (part_class TEXT, field TEXT, PRIMARY KEY (part_class, field))")
        db.execute("INSERT OR IGNORE INTO fields VALUES (?, ?)", (kind, field))
    print(f"{kind}.{field} -> {args.profile}")


def fields_from(path):
    profiles = {kind: set(names) for kind, names in BASE_FIELDS.items()}
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for kind, name in db.execute("SELECT part_class, field FROM fields"):
                profiles.setdefault(kind, set()).add(name)
    return profiles


def spec_label(spec):
    value = "待核验" if spec["status"] == "unknown" else "不适用" if spec["status"] == "not-applicable" else spec["value"]
    details = [spec["status"], spec["conditions"], spec["source"]]
    return f'{spec["name"]} = {value} {spec["unit"] or ""}'.rstrip() + " [" + " | ".join(filter(None, details)) + "]"


def _validate_requests(bom):
    requests = bom.get("requests")
    if requests is None:
        bom["requests"] = []
        return 0
    if not isinstance(requests, list):
        raise ValueError("requests must be a list")
    open_count = 0
    for idx, req in enumerate(requests):
        if not isinstance(req, dict):
            raise ValueError(f"requests[{idx}]: expected object")
        for req_key in ("ref", "field", "reason", "status"):
            if not text(req.get(req_key)):
                raise ValueError(f"requests[{idx}]: missing or empty {req_key}")
        identifier(req["field"])
        status = req["status"]
        if status not in REQUEST_STATES:
            raise ValueError(f"requests[{idx}] ({req['ref']}.{req['field']}): invalid request status {status!r}; expected one of {sorted(REQUEST_STATES)}")
        if status in {"open", "in-progress"}:
            open_count += 1
    return open_count


def prepare_parts(bom, profiles):
    if bom.get("schema_version") != 1:
        raise ValueError("Expected technical BOM schema version 1")
    scope = bom["scope"]
    if not all(text(scope.get(key)) for key in ("project", "board", "revision", "variant")):
        raise ValueError("Missing BOM scope")
    seen = set()
    for row in bom["parts"]:
        ref = row.get("ref")
        if not ref or ref in seen:
            raise ValueError(f"Missing or duplicate component reference: {ref!r}")
        seen.add(ref)
        kind = row.get("part_class")
        if kind is not None:
            identifier(kind)
        specs = row.get("specs")
        if not isinstance(specs, list):
            raise ValueError(f"{ref}: specs must be a list")
        fields = set()
        for idx, spec in enumerate(specs):
            if not isinstance(spec, dict):
                raise ValueError(f"{ref}.specs[{idx}]: expected object")
            if "name" not in spec:
                raise ValueError(f"{ref}.specs[{idx}]: missing key 'name'")
            name = identifier(spec["name"])
            for req_key in ("value", "unit", "conditions", "status", "source"):
                if req_key not in spec:
                    raise ValueError(f"{ref}.{name}: missing key '{req_key}'")
            fields.add(name)
            status = spec["status"]
            value = spec["value"]
            if status not in SPEC_STATES:
                raise ValueError(f"{ref}.{name}: invalid evidence status {status!r}")
            if status in UNKNOWN_STATES:
                if value is not None:
                    raise ValueError(f"{ref}.{name}: {status} requires a null value")
            elif (
                isinstance(value, bool) or not isinstance(value, (str, int, float))
                or not text(value) or not text(spec["conditions"]) or not text(spec["source"])
            ):
                raise ValueError(f"{ref}.{name}: evidence requires value, conditions and source")
            if any(spec[key] is not None and not isinstance(spec[key], str)
                   for key in ("unit", "conditions", "source")):
                raise ValueError(f"{ref}.{name}: unit, conditions and source must be text or null")
        for name in sorted(profiles.get(kind, set()) - fields):
            specs.append({"name": name, "value": None, "unit": None, "conditions": None,
                          "status": "unknown", "source": None})
    return _validate_requests(bom)


def safe_cell(value):
    string = text(value)
    return "'" + string if string.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else string


def export(args):
    bom = json.loads(args.input.read_text(encoding="utf-8-sig"))
    open_reqs = prepare_parts(bom, fields_from(args.profile))
    output = args.input.with_suffix(".csv")
    labels = ("板", "原理图修订", "装配变体", "位号", "类别", "制造商", "制造商料号", "立创料号",
              "制造商封装", "工程封装", "符号值", "纳入BOM", "DNP", "纳入PCB", "规格书",
              "技术参数", "身份核对", "备注")
    keys = ("ref", "part_class", "manufacturer", "mpn", "lcsc", "package", "footprint",
            "value", "in_bom", "dnp", "on_board", "datasheet")
    scope = bom["scope"]
    write_json(args.input, bom)
    with atomic_output(output, encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(labels)
        for row in bom["parts"]:
            values = [scope["board"], scope["revision"], scope["variant"]]
            values.extend(row.get(key) for key in keys)
            values.extend([
                "; ".join(map(spec_label, row["specs"])),
                row.get("identity_status"),
                "; ".join(row.get("notes", [])),
            ])
            writer.writerow(map(safe_cell, values))
    print(f"{output}: {len(bom['parts'])} components, {open_reqs} open requests")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("seed", help="Extract parts from a native schematic snapshot or KiCad analyzer JSON")
    init.add_argument("input", type=Path)
    init.add_argument("--format", required=True, choices=("lceda", "kicad"))
    for name in ("project", "board", "revision", "variant"):
        init.add_argument(f"--{name}", required=True)
    init.add_argument("--schematic-uuid", default=None, help="Filter LCEDA pages by schematic UUID")
    init.add_argument("--merge-bom", type=Path, default=None, help="Optional external .xlsx/.csv BOM to backfill missing MPN/LCSC/Value")
    init.add_argument("--out-dir", type=Path, required=True)
    refresh = commands.add_parser("export", help="Apply class fields and export the reviewed BOM as CSV")
    refresh.add_argument("input", type=Path)
    remember = commands.add_parser("learn", help="Remember an additional spec field for a device class")
    remember.add_argument("--class", dest="part_class", required=True)
    remember.add_argument("--field", required=True)
    for command in (refresh, remember):
        command.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    args = parser.parse_args()
    try:
        {"seed": seed, "learn": learn, "export": export}[args.command](args)
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"technical BOM: {error}\n")


if __name__ == "__main__":
    main()

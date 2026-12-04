"""Check component voltage/current/power stress against electrical rail envelopes."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

from _common import normalize_net_leaf, parse_protel2, read_data, write_json, write_text

_UNIT_SCALE = {
    # Voltage
    "uv": 1e-6, "mv": 1e-3, "v": 1.0, "vdc": 1.0, "vac": 1.0, "kv": 1e3,
    # Current
    "na": 1e-9, "ua": 1e-6, "ma": 1e-3, "a": 1.0, "adc": 1.0, "aac": 1.0, "ka": 1e3,
    # Power
    "uw": 1e-6, "mw": 1e-3, "w": 1.0, "kw": 1e3,
    # Resistance
    "uohm": 1e-6, "mohm": 1e-3, "ohm": 1.0, "r": 1.0, "kohm": 1e3, "k": 1e3, "megohm": 1e6, "meg": 1e6,
}
_VAL_NUM_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)\s*([a-zA-Z\u00b5\u03bc\u03a9\u03c9]*)\s*$")
_DEFAULT_GROUND_NAMES = {"GND", "PGND", "AGND", "DGND", "VSS", "GNDP", "GNDA", "GNDD", "0V", "COM"}
_WEAK_STATUSES = {"datasheet-typical", "vendor-claimed", "engineering-estimate"}


def _normalize_unit(unit: str | None) -> str:
    if not unit:
        return ""
    s = unit.strip().replace("\u00b5", "u").replace("\u03bc", "u").replace("\u03a9", "ohm").replace("\u03c9", "ohm")
    return s.lower()


def _parse_quantity(value, unit_hint: str | None, default_unit: str) -> tuple[float | None, str | None]:
    """Return (scaled_float, error_reason). Never silently defaults unknown units to 1.0."""
    if isinstance(value, bool) or value is None:
        return None, "empty"
    if isinstance(value, (int, float)):
        u = _normalize_unit(unit_hint) or default_unit
        if u not in _UNIT_SCALE:
            return None, f"unknown-unit:{unit_hint}"
        return float(value) * _UNIT_SCALE[u], None
    m = _VAL_NUM_RE.match(str(value))
    if not m:
        return None, f"unparseable-value:{value}"
    num = float(m.group(1))
    inline_unit = _normalize_unit(m.group(2))
    hint_u = _normalize_unit(unit_hint)
    u = inline_unit or hint_u or default_unit
    if u not in _UNIT_SCALE:
        return None, f"unknown-unit:{m.group(2) or unit_hint}"
    return num * _UNIT_SCALE[u], None


def _load_nets(netlist_path: Path | None, kicad_sch_path: Path | None) -> dict[str, set[tuple[str, str]]]:
    if netlist_path:
        return parse_protel2(netlist_path.read_text(encoding="utf-8-sig"))
    if kicad_sch_path:
        sch = json.loads(kicad_sch_path.read_text(encoding="utf-8-sig"))
        nets: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for comp in sch.get("components") or []:
            ref = (comp.get("reference") or "").strip()
            if not ref or ref.startswith(("#PWR", "#FLG")):
                continue
            for pin, net in (comp.get("pin_nets") or {}).items():
                if net:
                    nets[str(net)].add((ref, str(pin)))
        return dict(nets)
    raise ValueError("Provide either --netlist (Protel2) or --kicad-schematic (JSON)")


def _make_rail_entry(net: str, nominal_v, minimum_v, maximum_v, transient_maximum_v, continuous_a=None, peak_a=None, role: str | None = None) -> dict | None:
    vals = [float(x) for x in (nominal_v, minimum_v, maximum_v) if x is not None]
    resolved_role = role or ("ground" if normalize_net_leaf(net).upper() in _DEFAULT_GROUND_NAMES else "power")
    if not vals:
        if resolved_role == "ground":
            vals = [0.0]
        elif transient_maximum_v is not None:
            vals = [float(transient_maximum_v)]
        else:
            return None
    v_lo = min(vals)
    v_hi = max(vals)
    t_vals = list(vals)
    if transient_maximum_v is not None:
        t_vals.append(float(transient_maximum_v))
    t_lo = min(t_vals)
    t_hi = max(t_vals)
    return {
        "net": net,
        "v_lo": v_lo,
        "v_hi": v_hi,
        "t_lo": t_lo,
        "t_hi": t_hi,
        "steady_mag_v": max(abs(v_lo), abs(v_hi)),
        "transient_mag_v": max(abs(t_lo), abs(t_hi)),
        "continuous_a": float(continuous_a) if continuous_a is not None else None,
        "peak_a": float(peak_a) if peak_a is not None else None,
        "role": resolved_role,
    }


def _build_rail_resolver(intent_or_rails: dict):
    exact: dict[str, dict] = {}
    folded: dict[str, dict] = {}

    def register(name: str, entry: dict):
        exact[name] = entry
        folded[name.lower()] = entry
        leaf = normalize_net_leaf(name)
        folded.setdefault(leaf.lower(), entry)

    elec = intent_or_rails.get("electrical") if "electrical" in intent_or_rails else intent_or_rails
    for item in (elec or {}).get("rails") or []:
        net = str(item["net"]).strip()
        entry = _make_rail_entry(
            net,
            item.get("nominal_v"),
            item.get("minimum_v"),
            item.get("maximum_v"),
            item.get("transient_maximum_v"),
            item.get("continuous_a"),
            item.get("peak_a"),
            item.get("role"),
        )
        if entry:
            register(net, entry)
            for alias in item.get("aliases") or []:
                register(str(alias).strip(), entry)

    bus_v = (elec or {}).get("bus_voltage") or {}
    if any(bus_v.get(k) is not None for k in ("nominal_v", "minimum_v", "maximum_v", "transient_maximum_v")):
        for net in (intent_or_rails.get("net_classes") or {}).get("dc_bus") or []:
            if net not in exact:
                entry = _make_rail_entry(
                    net,
                    bus_v.get("nominal_v"),
                    bus_v.get("minimum_v"),
                    bus_v.get("maximum_v"),
                    bus_v.get("transient_maximum_v"),
                    ((elec or {}).get("phase_current") or {}).get("continuous_a"),
                    ((elec or {}).get("phase_current") or {}).get("peak_a"),
                    "power",
                )
                if entry:
                    register(net, entry)

    for g in _DEFAULT_GROUND_NAMES:
        if g.lower() not in folded:
            g_entry = _make_rail_entry(g, 0.0, 0.0, 0.0, 0.0, role="ground")
            if g_entry:
                register(g, g_entry)

    def resolve(net_name: str) -> dict | None:
        if net_name in exact:
            return exact[net_name]
        low = net_name.lower()
        if low in folded:
            return folded[low]
        leaf = normalize_net_leaf(net_name)
        if leaf.lower() in folded:
            return folded[leaf.lower()]
        if re.fullmatch(r"(?:a?gnd|p?gnd|d?gnd|vss|0v|com)\d*", leaf, re.IGNORECASE):
            return _make_rail_entry(net_name, 0.0, 0.0, 0.0, 0.0, role="ground")
        return None

    return resolve


def _spec_lookup(part: dict, name: str) -> dict | None:
    for s in part.get("specs") or []:
        if s.get("name") == name:
            return s
    return None


def _evidence_class(spec_status: str | None) -> str:
    if spec_status in _WEAK_STATUSES:
        return "heuristic risk"
    return "confirmed"


_RANGE_UPPER_RE = re.compile(
    r"^\s*[-+]?\d+(?:\.\d+)?\s*[a-zA-Z]*\s*(?:\.\.|~|to|[-–—])\s*([-+]?\d+(?:\.\d+)?)\s*([a-zA-Z\u00b5\u03bc]*)\s*$",
    re.IGNORECASE,
)


def _parse_upper_voltage(value, unit_hint: str | None) -> float | None:
    v, err = _parse_quantity(value, unit_hint, "v")
    if err is None and v is not None:
        return abs(v)
    if isinstance(value, str):
        m = _RANGE_UPPER_RE.match(value)
        if m:
            v2, err2 = _parse_quantity(f"{m.group(1)}{m.group(2)}", unit_hint, "v")
            if err2 is None and v2 is not None:
                return abs(v2)
    return None


def run_stress_check(bom: dict, nets: dict[str, set[tuple[str, str]]], rail_cfg: dict, cap_derating: float = 0.6) -> dict:
    resolve_rail = _build_rail_resolver(rail_cfg)
    ref_nets: dict[str, set[str]] = defaultdict(set)
    for net, pins in nets.items():
        for ref, _ in pins:
            ref_nets[ref].add(net)

    findings: list[dict] = []
    missing_requests: list[dict] = []

    # Pre-index TVS clamping voltages per rail so protected downstream parts can be checked
    tvs_clamps_by_rail: dict[str, list[dict]] = defaultdict(list)
    for part in bom.get("parts") or []:
        if part.get("dnp") is True or part.get("on_board") is False:
            continue
        if part.get("part_class") not in {"tvs", "protection"}:
            continue
        cspec = _spec_lookup(part, "clamping_voltage")
        if not cspec or cspec.get("status") in {None, "unknown", "not-applicable"} or cspec.get("value") is None:
            continue
        clamp_v, cerr = _parse_quantity(cspec.get("value"), cspec.get("unit"), "v")
        if cerr is None and clamp_v is not None:
            attached_nets = sorted(ref_nets.get(part["ref"], set()))
            has_gnd = any((resolve_rail(n) or {}).get("role") == "ground" for n in attached_nets)
            p_rails = [resolve_rail(n) for n in attached_nets]
            p_rails = [r for r in p_rails if r is not None and r.get("role") != "ground"]
            if has_gnd and len(p_rails) == 1:
                tvs_clamps_by_rail[p_rails[0]["net"]].append({
                    "tvs_ref": part["ref"],
                    "clamp_v": abs(clamp_v),
                    "status": cspec.get("status"),
                })

    for part in bom.get("parts") or []:
        if part.get("dnp") is True or part.get("on_board") is False:
            continue
        ref = part["ref"]
        pclass = part.get("part_class")
        attached = sorted(ref_nets.get(ref, set()))
        resolved_pairs = [(n, resolve_rail(n)) for n in attached]
        known_rails = [r for _, r in resolved_pairs if r is not None]
        power_rails = [r for r in known_rails if r.get("role") != "ground"]
        if not power_rails:
            continue

        has_ground = any(r.get("role") == "ground" for r in known_rails)
        unresolved_nets = [n for n, r in resolved_pairs if r is None]
        if pclass in {"capacitor", "diode", "tvs", "protection", "resistor", "shunt"} and not has_ground and len(known_rails) >= 2:
            steady_stress_v = max(
                max(abs(a["v_hi"] - b["v_lo"]), abs(b["v_hi"] - a["v_lo"]))
                for i, a in enumerate(known_rails)
                for j, b in enumerate(known_rails)
                if i != j
            )
            transient_stress_v = max(
                max(abs(a["t_hi"] - b["t_lo"]), abs(b["t_hi"] - a["t_lo"]))
                for i, a in enumerate(known_rails)
                for j, b in enumerate(known_rails)
                if i != j
            )
        else:
            steady_stress_v = max(r["steady_mag_v"] for r in power_rails)
            transient_stress_v = max(r["transient_mag_v"] for r in power_rails)
            if (
                pclass in {"capacitor", "diode", "tvs", "protection", "resistor", "shunt"}
                and not has_ground
                and len(known_rails) == 1
                and unresolved_nets
            ):
                findings.append({
                    "id": f"STRESS-UNRESOLVED-FLOATING-PIN-{ref}",
                    "severity": "warning",
                    "evidence_class": "requires measurement",
                    "ref": ref,
                    "rails": [r["net"] for r in power_rails],
                    "unresolved_nets": unresolved_nets,
                    "message": (
                        f"{ref} 一端接电源轨 {','.join(r['net'] for r in power_rails)}，另一端接未声明浮空/开关节点 "
                        f"{','.join(unresolved_nets)}；当前仅按对地单端电压估算，若存在自举/负压摆幅请在 rails.yaml 声明该节点包络。"
                    ),
                })

        rail_names = [r["net"] for r in power_rails]

        def emit_unparseable(field_name: str, rule_tag: str, spec: dict, reason: str):
            findings.append({
                "id": f"STRESS-UNPARSEABLE-{rule_tag}-{ref}",
                "severity": "warning",
                "evidence_class": "requires measurement",
                "ref": ref,
                "rails": rail_names,
                "field": field_name,
                "raw_value": spec.get("value"),
                "raw_unit": spec.get("unit"),
                "reason": reason,
                "message": f"{ref} 的 {field_name}={spec.get('value')!r}（单位 {spec.get('unit')!r}）无法解析为标准单值（{reason}），需人工核验。",
            })

        def check_voltage(
            field_name: str,
            derate: float,
            rule_tag: str,
            *,
            require_if_missing: bool = True,
            check_transient: bool = True,
        ) -> float | None:
            spec = _spec_lookup(part, field_name)
            if not spec or spec.get("status") == "unknown" or spec.get("value") is None:
                if not require_if_missing:
                    return None
                missing_requests.append({
                    "ref": ref, "mpn": part.get("mpn"), "lcsc": part.get("lcsc"),
                    "part_class": pclass, "field": field_name,
                    "conditions": f"连接电源轨 {','.join(rail_names)}（稳态最高压差 {steady_stress_v:.2f} V，瞬态 {transient_stress_v:.2f} V）",
                    "reason": f"STRESS-{rule_tag}-{ref}", "status": "open",
                })
                findings.append({
                    "id": f"STRESS-MISSING-{rule_tag}-{ref}",
                    "severity": "warning",
                    "evidence_class": "requires measurement",
                    "ref": ref,
                    "rails": rail_names,
                    "message": f"{ref}（{part.get('mpn') or part.get('value') or '未知型号'}）跨接在 {','.join(rail_names)} 上，缺少 {field_name} 核实值。",
                })
                return None
            if spec.get("status") == "not-applicable":
                return None
            rated_v, err = _parse_quantity(spec.get("value"), spec.get("unit"), "v")
            if err or rated_v is None:
                emit_unparseable(field_name, rule_tag, spec, err or "invalid")
                return None
            rated_v = abs(rated_v)
            derated_limit = rated_v * derate
            ev = _evidence_class(spec.get("status"))
            over_limit = (rated_v < transient_stress_v or rated_v < steady_stress_v) if check_transient else (rated_v < steady_stress_v)
            if over_limit:
                msg = (
                    f"{ref} 的 {field_name}={rated_v:.2f} V 低于电源轨应力（稳态 {steady_stress_v:.2f} V / 瞬态 {transient_stress_v:.2f} V）。"
                    if check_transient
                    else f"{ref} 的反向关断电压 {field_name}={rated_v:.2f} V 低于电源轨稳态最高电压 {steady_stress_v:.2f} V，常态工作将导通漏电或烧毁。"
                )
                findings.append({
                    "id": f"STRESS-{rule_tag}-OVERLIMIT-{ref}",
                    "severity": "critical",
                    "evidence_class": ev,
                    "ref": ref,
                    "rails": rail_names,
                    "rated_v": rated_v,
                    "steady_stress_v": steady_stress_v,
                    "transient_stress_v": transient_stress_v,
                    "spec_status": spec.get("status"),
                    "message": msg,
                })
            elif derate < 1.0 and derated_limit < steady_stress_v:
                findings.append({
                    "id": f"STRESS-{rule_tag}-DERATING-{ref}",
                    "severity": "warning",
                    "evidence_class": ev,
                    "ref": ref,
                    "rails": rail_names,
                    "rated_v": rated_v,
                    "derating_factor": derate,
                    "derated_limit_v": derated_limit,
                    "steady_stress_v": steady_stress_v,
                    "spec_status": spec.get("status"),
                    "message": f"{ref} 按 {derate:.0%} 降额后可用上限 {derated_limit:.2f} V（额定 {rated_v:.2f} V），低于稳态工作电压 {steady_stress_v:.2f} V。",
                })
            return rated_v

        device_max_v: float | None = None
        if pclass == "capacitor":
            device_max_v = check_voltage("rated_voltage", cap_derating, "CAP")
        elif pclass in {"tvs", "protection"}:
            # TVS Vrwm is checked against steady-state maximum ONLY (transient surges are meant to clamp!)
            check_voltage("vrwm", 0.95, "TVS", check_transient=False)
            cspec = _spec_lookup(part, "clamping_voltage")
            if cspec and cspec.get("status") not in {None, "unknown", "not-applicable"} and cspec.get("value") is not None:
                clamp_v, cerr = _parse_quantity(cspec.get("value"), cspec.get("unit"), "v")
                if cerr:
                    emit_unparseable("clamping_voltage", "TVS-CLAMP", cspec, cerr)
                elif clamp_v is not None and transient_stress_v > steady_stress_v and abs(clamp_v) > transient_stress_v * 1.02:
                    findings.append({
                        "id": f"STRESS-TVS-CLAMP-EXCEEDS-RAIL-{ref}",
                        "severity": "warning",
                        "evidence_class": _evidence_class(cspec.get("status")),
                        "ref": ref,
                        "rails": rail_names,
                        "clamping_v": abs(clamp_v),
                        "declared_transient_v": transient_stress_v,
                        "message": (
                            f"{ref} 的最大钳位电压 clamping_voltage={abs(clamp_v):.2f} V 高于电源轨声明瞬态上限 "
                            f"{transient_stress_v:.2f} V，浪涌期间后级实际承受电压将达到 {abs(clamp_v):.2f} V。"
                        ),
                    })
        elif pclass == "diode":
            device_max_v = check_voltage("reverse_voltage", 0.8, "DIODE")
        elif pclass == "mosfet":
            device_max_v = check_voltage("vds_max", 0.8, "MOSFET")
        elif pclass in {"ic", "power_ic", "gate_driver"}:
            sspec = _spec_lookup(part, "supply_operating_range")
            if sspec and sspec.get("status") not in {None, "unknown", "not-applicable"} and sspec.get("value") is not None:
                device_max_v = _parse_upper_voltage(sspec.get("value"), sspec.get("unit"))

        # Cross-check non-TVS component max voltage against any TVS clamping voltage on the same rail
        if pclass not in {"tvs", "protection"} and device_max_v is not None and has_ground and len(power_rails) == 1:
            rnet = power_rails[0]["net"]
            for tvs_info in tvs_clamps_by_rail.get(rnet, []):
                if device_max_v < tvs_info["clamp_v"]:
                    findings.append({
                        "id": f"STRESS-TVS-CLAMP-UNPROTECTED-{ref}",
                        "severity": "critical",
                        "evidence_class": _evidence_class(tvs_info["status"]),
                        "ref": ref,
                        "tvs_ref": tvs_info["tvs_ref"],
                        "rails": [rnet],
                        "rated_v": device_max_v,
                        "tvs_clamping_v": tvs_info["clamp_v"],
                        "message": (
                            f"{ref} 额定耐压 {device_max_v:.2f} V 低于同电源轨 {rnet} 上 {tvs_info['tvs_ref']} 的钳位电压 "
                            f"{tvs_info['clamp_v']:.2f} V，TVS 动作完前该器件可能已击穿。"
                        ),
                    })

        if pclass in {"resistor", "shunt"}:
            # Direct rail-to-rail or rail-to-ground connection: check voltage & V^2/R power
            directly_across_rails = len(attached) == 2 and len(known_rails) == 2 and steady_stress_v > 0
            if directly_across_rails and pclass == "resistor":
                check_voltage("maximum_working_voltage", 1.0, "RES-VOLT", require_if_missing=False)
            rspec = _spec_lookup(part, "resistance")
            pspec = _spec_lookup(part, "rated_power")
            r_ohm = None
            if rspec and rspec.get("status") not in {None, "unknown", "not-applicable"} and rspec.get("value") is not None:
                r_ohm, r_err = _parse_quantity(rspec.get("value"), rspec.get("unit"), "ohm")
                if r_err:
                    emit_unparseable("resistance", "RES-OHM", rspec, r_err)
            p_stress_w = None
            if r_ohm and r_ohm > 0:
                if directly_across_rails:
                    p_stress_w = (steady_stress_v ** 2) / r_ohm
                elif pclass == "shunt" and not has_ground:
                    max_a = max((r["continuous_a"] or 0.0 for r in power_rails), default=0.0)
                    if max_a > 0:
                        p_stress_w = (max_a ** 2) * r_ohm
            if p_stress_w is not None and p_stress_w > 0:
                if not pspec or pspec.get("status") == "unknown" or pspec.get("value") is None:
                    missing_requests.append({
                        "ref": ref, "mpn": part.get("mpn"), "lcsc": part.get("lcsc"),
                        "part_class": pclass, "field": "rated_power",
                        "conditions": f"预计功耗 {p_stress_w:.3f} W（轨 {','.join(rail_names)}）",
                        "reason": f"STRESS-RES-PWR-{ref}", "status": "open",
                    })
                    findings.append({
                        "id": f"STRESS-MISSING-RES-PWR-{ref}",
                        "severity": "warning",
                        "evidence_class": "requires measurement",
                        "ref": ref,
                        "rails": rail_names,
                        "estimated_power_w": p_stress_w,
                        "message": f"{ref} 预计耗散功率 {p_stress_w:.3f} W，缺少 rated_power 核实值。",
                    })
                elif pspec.get("status") != "not-applicable":
                    rated_w, p_err = _parse_quantity(pspec.get("value"), pspec.get("unit"), "w")
                    if p_err or rated_w is None:
                        emit_unparseable("rated_power", "RES-PWR", pspec, p_err or "invalid")
                    elif rated_w < p_stress_w:
                        findings.append({
                            "id": f"STRESS-RES-OVERPOWER-{ref}",
                            "severity": "critical",
                            "evidence_class": _evidence_class(pspec.get("status")),
                            "ref": ref,
                            "rails": rail_names,
                            "rated_w": rated_w,
                            "stress_w": p_stress_w,
                            "message": f"{ref} 预计功耗 {p_stress_w:.3f} W 超过额定功率 {rated_w:.3f} W。",
                        })
                    elif rated_w * 0.7 < p_stress_w:
                        findings.append({
                            "id": f"STRESS-RES-DERATING-{ref}",
                            "severity": "warning",
                            "evidence_class": _evidence_class(pspec.get("status")),
                            "ref": ref,
                            "rails": rail_names,
                            "rated_w": rated_w,
                            "stress_w": p_stress_w,
                            "message": f"{ref} 预计功耗 {p_stress_w:.3f} W 超过 70% 功率降额上限（{rated_w * 0.7:.3f} W）。",
                        })
        elif pclass in {"fuse", "connector"}:
            check_voltage("rated_voltage", 1.0, pclass.upper())
            max_a = max((r["continuous_a"] or 0.0 for r in power_rails), default=0.0)
            if max_a > 0:
                cspec = _spec_lookup(part, "rated_current_continuous")
                if not cspec or cspec.get("status") == "unknown" or cspec.get("value") is None:
                    missing_requests.append({
                        "ref": ref, "mpn": part.get("mpn"), "lcsc": part.get("lcsc"),
                        "part_class": pclass, "field": "rated_current_continuous",
                        "conditions": f"电源轨 {','.join(rail_names)} 持续电流 {max_a:.2f} A",
                        "reason": f"STRESS-{pclass.upper()}-CURR-{ref}", "status": "open",
                    })
                elif cspec.get("status") != "not-applicable":
                    rated_a, c_err = _parse_quantity(cspec.get("value"), cspec.get("unit"), "a")
                    if c_err or rated_a is None:
                        emit_unparseable("rated_current_continuous", f"{pclass.upper()}-CURR", cspec, c_err or "invalid")
                    elif rated_a < max_a:
                        findings.append({
                            "id": f"STRESS-{pclass.upper()}-OVERCURRENT-{ref}",
                            "severity": "critical",
                            "evidence_class": _evidence_class(cspec.get("status")),
                            "ref": ref,
                            "rails": rail_names,
                            "rated_a": rated_a,
                            "rail_continuous_a": max_a,
                            "message": f"{ref} 持续额定电流 {rated_a:.4g} A 小于电源轨需求 {max_a:.4g} A。",
                        })

    blocking = any(f["severity"] in {"critical", "error"} for f in findings)
    return {
        "kind": "rail-stress-check",
        "passed": not blocking,
        "summary": {
            "total_findings": len(findings),
            "critical": sum(1 for f in findings if f["severity"] == "critical"),
            "error": sum(1 for f in findings if f["severity"] == "error"),
            "warning": sum(1 for f in findings if f["severity"] == "warning"),
            "missing_spec_requests": len(missing_requests),
        },
        "findings": findings,
        "missing_requests": missing_requests,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bom", type=Path, required=True)
    parser.add_argument("--netlist", type=Path, default=None, help="Protel2 netlist")
    parser.add_argument("--kicad-schematic", type=Path, default=None, help="KiCad analyzer schematic.json")
    parser.add_argument("--intent", type=Path, required=True, help="design-intent.yaml or rails JSON")
    parser.add_argument("--cap-derating", type=float, default=0.6)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        bom = json.loads(args.bom.read_text(encoding="utf-8-sig"))
        nets = _load_nets(args.netlist, args.kicad_schematic)
        rail_cfg = read_data(args.intent)
        report = run_stress_check(bom, nets, rail_cfg, cap_derating=args.cap_derating)
        write_json(args.out_dir / "rail-stress.json", report)
        lines = [
            "# 电源轨与器件应力核查报告",
            "",
            f"- 结论：{'通过（无过应力阻断）' if report['passed'] else '存在过应力阻断项'}",
            f"- 统计：`{json.dumps(report['summary'], ensure_ascii=False)}`",
            "",
        ]
        for f in report["findings"]:
            lines.append(f"- **[{f['severity'].upper()}] {f['id']}** ({f['evidence_class']}): {f['message']}")
        write_text(args.out_dir / "rail-stress.md", "\n".join(lines) + "\n")
        return 0 if report["passed"] else 2
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as err:
        print(f"rail_stress_check error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

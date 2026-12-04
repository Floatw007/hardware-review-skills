"""Quantitative functional-chain margin calculator with sensitivity & critical thresholds."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from _common import read_data, write_json, write_text

_STATUS_RANK = {
    "user-confirmed": 5,
    "measured": 5,
    "datasheet-guaranteed": 4,
    "project-target": 3,
    "datasheet-typical": 2,
    "vendor-claimed": 2,
    "engineering-estimate": 1,
    "unknown": 0,
}


def _opt_float(val: Any, label: str) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"Parameter {label!r}: boolean is not a valid numeric value")
    return float(val)


def _parse_param(name: str, raw: Any, default_status: str = "unknown") -> dict:
    if isinstance(raw, dict):
        val = _opt_float(raw.get("value"), name)
        typ = _opt_float(raw.get("typ"), name)
        if typ is None:
            typ = val
        mn = _opt_float(raw.get("min"), name)
        if mn is None:
            mn = val if val is not None else typ
        mx = _opt_float(raw.get("max"), name)
        if mx is None:
            mx = val if val is not None else typ
        if mn is None and mx is None and typ is None:
            raise ValueError(f"Parameter {name!r} must provide at least one of value/min/typ/max")
        if mn is not None and mx is not None and mn > mx:
            raise ValueError(f"Parameter {name!r} has min ({mn}) > max ({mx})")
        status = str(raw.get("status") or default_status)
        source = raw.get("source")
        return {"min": mn, "typ": typ, "max": mx, "status": status, "source": source}
    num = _opt_float(raw, name)
    if num is None:
        raise ValueError(f"Parameter {name!r} is null")
    return {"min": num, "typ": num, "max": num, "status": default_status, "source": None}


def _bound(params: dict[str, dict], name: str, preferred: str) -> float:
    if name not in params:
        raise KeyError(f"Missing required parameter {name!r}")
    entry = params[name]
    val = entry.get(preferred)
    if val is not None:
        return float(val)
    alt = entry.get("min") if preferred == "max" else entry.get("max")
    if alt is not None:
        return float(alt)
    if entry.get("typ") is not None:
        return float(entry["typ"])
    raise ValueError(f"Parameter {name!r} has no usable numeric bound")


def _weakest_status(params: dict[str, dict], keys: tuple[str, ...] | None = None) -> str:
    chosen = [params[k] for k in keys if k in params] if keys is not None else list(params.values())
    return min((p["status"] for p in chosen), key=lambda s: _STATUS_RANK.get(s, 0), default="unknown")


def _eval_pulse_supply(case: dict) -> dict:
    req_keys = ("v_pre", "i_load", "i_upstream", "t_pulse_s", "c_eff_f", "esr_ohm", "r_path_ohm", "v_min_req")
    p = {k: _parse_param(k, v, "engineering-estimate") for k, v in (case.get("params") or {}).items()}
    i_load_max = _bound(p, "i_load", "max")
    i_up_min = _bound(p, "i_upstream", "min")
    t_pulse_max = _bound(p, "t_pulse_s", "max")
    c_eff_min = _bound(p, "c_eff_f", "min")
    esr_max = _bound(p, "esr_ohm", "max")
    r_path_max = _bound(p, "r_path_ohm", "max")
    v_pre_min = _bound(p, "v_pre", "min")
    v_req = _bound(p, "v_min_req", "max")

    if c_eff_min <= 0:
        raise ValueError(f"Chain {case.get('id')}: c_eff_f must be > 0 (got {c_eff_min})")
    if t_pulse_max < 0 or esr_max < 0 or r_path_max < 0 or i_load_max < 0:
        raise ValueError(f"Chain {case.get('id')}: time, resistance, and load current must be >= 0")

    # Capacitor cannot discharge negatively (no phantom boost above precharge when i_upstream > i_load)
    i_cap_worst = max(0.0, i_load_max - i_up_min)
    q_loss = i_cap_worst * t_pulse_max
    dv_cap = q_loss / c_eff_min
    dv_esr = i_cap_worst * esr_max
    dv_path = i_load_max * r_path_max
    v_end_min = v_pre_min - dv_cap - dv_esr - dv_path
    margin = v_end_min - v_req

    v_pre_crit = v_req + dv_cap + dv_esr + dv_path
    headroom_without_cap = v_pre_min - v_req - dv_esr - dv_path
    if q_loss == 0:
        c_eff_crit = 0.0 if headroom_without_cap >= 0 else None
    else:
        c_eff_crit = (q_loss / headroom_without_cap) if headroom_without_cap > 0 else None

    raw_r_crit = (v_pre_min - v_req - dv_cap - dv_esr) / i_load_max if i_load_max > 0 else None
    r_path_crit = raw_r_crit if (raw_r_crit is not None and raw_r_crit >= 0) else None

    return {
        "predicted_min": round(v_end_min, 6),
        "limit_min": round(v_req, 6),
        "margin": round(margin, 6),
        "unit": "V",
        "breakdown": {
            "i_cap_discharge_a": round(i_cap_worst, 6),
            "charge_loss_c": round(q_loss, 9),
            "dv_cap_v": round(dv_cap, 6),
            "dv_esr_v": round(dv_esr, 6),
            "dv_path_v": round(dv_path, 6),
        },
        "critical_thresholds": {
            "v_pre_min_required_v": round(v_pre_crit, 6),
            "c_eff_min_required_f": round(c_eff_crit, 9) if c_eff_crit is not None else None,
            "r_path_max_allowed_ohm": round(r_path_crit, 6) if r_path_crit is not None else None,
        },
        "weakest_evidence": _weakest_status(p, req_keys),
    }


def _eval_steady_thermal(case: dict) -> dict:
    req_keys = ("p_diss_w", "r_theta_ja_c_per_w", "t_ambient_c", "t_j_max_c")
    p = {k: _parse_param(k, v, "engineering-estimate") for k, v in (case.get("params") or {}).items()}
    t_amb = _bound(p, "t_ambient_c", "max")
    p_diss = _bound(p, "p_diss_w", "max")
    r_th = _bound(p, "r_theta_ja_c_per_w", "max")
    limit = _bound(p, "t_j_max_c", "min")
    if p_diss < 0 or r_th <= 0:
        raise ValueError(f"Chain {case.get('id')}: p_diss_w >= 0 and r_theta_ja_c_per_w > 0 required")

    t_j_max_pred = t_amb + p_diss * r_th
    margin = limit - t_j_max_pred
    raw_p_crit = (limit - t_amb) / r_th
    raw_r_crit = (limit - t_amb) / p_diss if p_diss > 0 else None
    p_crit = raw_p_crit if raw_p_crit >= 0 else None
    r_crit = raw_r_crit if (raw_r_crit is not None and raw_r_crit >= 0) else None
    return {
        "predicted_max": round(t_j_max_pred, 4),
        "limit_max": round(limit, 4),
        "margin": round(margin, 4),
        "unit": "degC",
        "critical_thresholds": {
            "p_diss_max_allowed_w": round(p_crit, 4) if p_crit is not None else None,
            "r_theta_ja_max_allowed_c_per_w": round(r_crit, 4) if r_crit is not None else None,
        },
        "weakest_evidence": _weakest_status(p, req_keys),
    }


def _eval_digital_interface(case: dict) -> dict:
    used_keys = ["v_oh_min", "v_ol_max", "v_ih_min", "v_il_max"]
    raw_params = case.get("params") or {}
    p = {k: _parse_param(k, v, "engineering-estimate") for k, v in raw_params.items()}
    drop = _bound(p, "series_drop_v", "max") if "series_drop_v" in p else 0.0
    gnd = _bound(p, "gnd_offset_v", "max") if "gnd_offset_v" in p else 0.0
    if "series_drop_v" in p:
        used_keys.append("series_drop_v")
    if "gnd_offset_v" in p:
        used_keys.append("gnd_offset_v")

    rx_high_min = _bound(p, "v_oh_min", "min") - drop - gnd
    rx_low_max = _bound(p, "v_ol_max", "max") + drop + gnd
    margin_high = rx_high_min - _bound(p, "v_ih_min", "max")
    margin_low = _bound(p, "v_il_max", "min") - rx_low_max
    return {
        "margin_high_v": round(margin_high, 4),
        "margin_low_v": round(margin_low, 4),
        "margin": round(min(margin_high, margin_low), 4),
        "unit": "V",
        "weakest_evidence": _weakest_status(p, tuple(used_keys)),
    }


def _eval_bounds(case: dict) -> dict:
    p = {k: _parse_param(k, v, "engineering-estimate") for k, v in (case.get("params") or {}).items()}
    margins = []
    used = ["predicted"]
    out: dict[str, Any] = {"unit": case.get("unit", "")}
    if "limit_min" in p and "predicted" in p:
        m_low = _bound(p, "predicted", "min") - _bound(p, "limit_min", "max")
        margins.append(m_low)
        used.append("limit_min")
        out["margin_low"] = round(m_low, 6)
    if "limit_max" in p and "predicted" in p:
        m_high = _bound(p, "limit_max", "min") - _bound(p, "predicted", "max")
        margins.append(m_high)
        used.append("limit_max")
        out["margin_high"] = round(m_high, 6)
    if not margins:
        raise ValueError(f"Case {case.get('id')}: bounds requires predicted + limit_min and/or limit_max")
    out["margin"] = round(min(margins), 6)
    out["weakest_evidence"] = _weakest_status(p, tuple(used))
    return out


_EVALUATORS = {
    "pulse_supply_droop": _eval_pulse_supply,
    "steady_thermal": _eval_steady_thermal,
    "digital_interface": _eval_digital_interface,
    "bounds": _eval_bounds,
}


def run_margin_suite(spec: dict) -> dict:
    results = []
    failed = 0
    for case in spec.get("chains") or []:
        model = case.get("model")
        if model not in _EVALUATORS:
            raise ValueError(f"Chain {case.get('id')}: unknown model {model!r}")
        res = _EVALUATORS[model](case)
        margin = res["margin"]
        status = "fail" if margin < 0 else "boundary" if margin == 0 else "pass"
        if margin < 0:
            failed += 1
        weakest = res["weakest_evidence"]
        conditional = _STATUS_RANK.get(weakest, 0) < _STATUS_RANK["project-target"]
        results.append({
            "id": case["id"],
            "title": case.get("title", case["id"]),
            "model": model,
            "operating_mode": case.get("operating_mode", ""),
            "status": status,
            "conditional": conditional,
            **res,
        })
    return {
        "kind": "functional-margin-report",
        "passed": failed == 0,
        "summary": {
            "total": len(results),
            "fail": failed,
            "conditional": sum(1 for r in results if r["conditional"]),
        },
        "chains": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        spec = read_data(args.input)
        report = run_margin_suite(spec)
        write_json(args.out_dir / "margin-report.json", report)
        lines = [
            "# 关键功能链裕量核算报告",
            "",
            f"- 结论：{'全部链裕量 >= 0' if report['passed'] else '存在负裕量失效风险'}",
            "",
            "| ID | 链路 | 模型 | 裕量 | 单位 | 最弱证据 | 结论性质 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for c in report["chains"]:
            cond = "条件性（含典型值/估算）" if c["conditional"] else "已核实依据"
            lines.append(f"| {c['id']} | {c['title']} | {c['model']} | {c['margin']:+.4g} | {c['unit']} | {c['weakest_evidence']} | {cond} |")
        write_text(args.out_dir / "margin-report.md", "\n".join(lines) + "\n")
        return 0 if report["passed"] else 2
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, RuntimeError, json.JSONDecodeError) as err:
        print(f"margin_calc error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

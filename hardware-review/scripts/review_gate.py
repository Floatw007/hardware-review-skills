"""Unified review manifest, findings ledger, revision diff, and executable release gate."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from _common import compare_revisions, read_data, sha256_file, write_json, write_text

VALID_STAGES = ("schematic", "pcb", "emc", "parity", "bom", "rail_stress", "margin", "visual")

REQUIRED_COVERAGE = {
    "fab": ("schematic", "pcb", "parity", "visual"),
    "assembly": ("schematic", "pcb", "parity", "bom"),
    "first-article": ("schematic", "pcb", "margin"),
    "design-question": (),
}

BLOCKING_SEVERITIES = {"critical", "error"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_input_spec(spec: str) -> tuple[Path, str]:
    """Parse 'path[:role]' without splitting on Windows drive colons like 'C:\\foo'."""
    if ":" in spec:
        left, right = spec.rsplit(":", 1)
        is_windows_drive_only = len(left) == 1 and left.isalpha() and right.startswith(("\\", "/"))
        if not is_windows_drive_only:
            return Path(left).resolve(), (right.strip() or "source")
    return Path(spec).resolve(), "source"


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.+-]+", "-", str(text)).strip("-")
    return s or "x"


def _derived_finding_id(prefix: str, item: dict) -> str:
    explicit = item.get("finding_id")
    if explicit:
        return str(explicit)
    rule = str(item.get("rule_id") or prefix)
    nets = [str(n) for n in (item.get("nets") or []) if n]
    comps = [str(c) for c in (item.get("components") or []) if c]
    pins = [str(p) for p in (item.get("pins") or []) if p]
    if nets:
        loc = ",".join(_slug(n) for n in nets[:2])
    elif comps:
        loc = ",".join(_slug(c) for c in comps[:2])
    elif pins:
        loc = ",".join(_slug(p) for p in pins[:2])
    else:
        digest = hashlib.sha256(
            json.dumps(
                {"s": item.get("summary"), "d": item.get("description")},
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()[:8]
        loc = digest
    return f"{rule}:{loc}"


def _ensure_unique_ids(findings: list[dict]) -> list[dict]:
    counts: dict[str, int] = {}
    out: list[dict] = []
    for f in findings:
        base = str(f["id"])
        n = counts.get(base, 0) + 1
        counts[base] = n
        if n == 1:
            out.append(f)
        else:
            copy = dict(f)
            copy["id"] = f"{base}#{n}"
            copy.setdefault("rule_id", base)
            out.append(copy)
    return out


def cmd_init(args: argparse.Namespace) -> int:
    inputs = []
    for spec in args.input or []:
        p, role = _parse_input_spec(spec)
        if not p.is_file():
            raise FileNotFoundError(f"Input file does not exist: {p}")
        inputs.append({"path": str(p), "role": role, "sha256": sha256_file(p)})

    manifest = {
        "schema_version": 1,
        "created_at": _now_iso(),
        "scope": {
            "project": args.project,
            "board": args.board,
            "revision": args.revision,
            "variant": args.variant,
        },
        "decision": args.decision,
        "inputs": inputs,
        "stages": {},
        "coverage": {
            item: {"status": "not-run", "updated_at": None, "note": ""}
            for item in VALID_STAGES
        },
    }
    out = args.out_dir / "review-manifest.json"
    write_json(out, manifest)
    print(f"Initialized manifest: {out}")
    return 0


def cmd_record_stage(args: argparse.Namespace) -> int:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    consumed = {}
    for p_str in args.consumes or []:
        p = Path(p_str).resolve()
        consumed[str(p)] = sha256_file(p)
    manifest.setdefault("stages", {})[args.stage] = {
        "status": args.status,
        "updated_at": _now_iso(),
        "consumes": consumed,
        "outputs": [str(Path(o).resolve()) for o in (args.outputs or [])],
        "note": args.note or "",
    }
    manifest.setdefault("coverage", {})[args.stage] = {
        "status": args.status,
        "updated_at": _now_iso(),
        "note": args.note or "",
    }
    write_json(args.manifest, manifest)
    print(f"Recorded stage {args.stage}={args.status} in {args.manifest}")
    return 0


def _check_staleness(manifest: dict) -> list[str]:
    stale: list[str] = []
    for item in manifest.get("inputs") or []:
        p = Path(item["path"])
        if not p.is_file():
            stale.append(f"输入文件缺失：{p}")
        elif sha256_file(p) != item.get("sha256"):
            stale.append(f"输入文件自登记后已被修改（SHA-256 变化）：{p}")
    for stage, info in (manifest.get("stages") or {}).items():
        for p_str, recorded_hash in (info.get("consumes") or {}).items():
            p = Path(p_str)
            if not p.is_file():
                stale.append(f"阶段 {stage} 消费的产物已不存在：{p}")
            elif sha256_file(p) != recorded_hash:
                stale.append(f"阶段 {stage} 消费的 {p.name} 已更新，当前结论可能过期")
    return stale


def _normalize_lceda(data: dict, stage: str, blocks_default: str) -> list[dict]:
    out = []
    for issue in data.get("issues") or []:
        sev = issue.get("severity", "info")
        waived = bool(issue.get("waived"))
        out.append({
            "id": issue["id"],
            "rule_id": issue["id"],
            "source": data.get("kind", f"lceda-{stage}"),
            "stage": stage,
            "severity": sev,
            "evidence_class": issue.get("evidence_class", "confirmed"),
            "blocks": blocks_default if sev in BLOCKING_SEVERITIES else "none",
            "status": "accepted-deviation" if waived else "open",
            "waived": waived,
            "anchors": issue.get("details") or {},
            "title": issue.get("title", ""),
            "action": issue.get("recommendation", ""),
            "verification": "",
        })
    return out


def _normalize_kicad(data: dict, stage: str, blocks_default: str) -> list[dict]:
    out = []
    for f in data.get("findings") or []:
        sev = f.get("severity", "info")
        fid = _derived_finding_id("KICAD", f)
        out.append({
            "id": fid,
            "rule_id": f.get("rule_id") or fid,
            "source": data.get("analyzer_type", f"kicad-{stage}"),
            "stage": stage,
            "severity": sev,
            "evidence_class": f.get("confidence", "heuristic"),
            "blocks": blocks_default if sev in BLOCKING_SEVERITIES else "none",
            "status": "accepted-deviation" if f.get("suppressed") else "open",
            "waived": bool(f.get("suppressed")),
            "anchors": {"components": f.get("components"), "nets": f.get("nets"), "pins": f.get("pins")},
            "title": f.get("summary") or f.get("description") or "",
            "action": f.get("recommendation", ""),
            "verification": "",
        })
    return out


def _normalize_emc(data: dict) -> list[dict]:
    out = []
    for f in data.get("findings") or []:
        sev = f.get("severity", "info")
        fid = _derived_finding_id("EMC", f)
        out.append({
            "id": fid,
            "rule_id": f.get("rule_id") or fid,
            "source": "emc",
            "stage": "emc",
            "severity": sev,
            "evidence_class": f.get("confidence", "heuristic risk"),
            "blocks": "first-article" if sev in BLOCKING_SEVERITIES else "none",
            "status": "accepted-deviation" if f.get("suppressed") else "open",
            "waived": bool(f.get("suppressed")),
            "anchors": {"components": f.get("components"), "nets": f.get("nets")},
            "title": f.get("summary") or f.get("description") or "",
            "action": f.get("recommendation", ""),
            "verification": "",
        })
    return out


def _normalize_parity(data: dict) -> list[dict]:
    out: list[dict] = []
    for w in data.get("mechanical_warnings") or []:
        out.append({
            "id": w.get("id", "PARITY-B2B-MECH-WARNING"),
            "rule_id": w.get("id", "PARITY-B2B-MECH-WARNING"),
            "source": "netlist_parity",
            "stage": "parity",
            "severity": w.get("severity", "warning"),
            "evidence_class": w.get("evidence_class", "requires measurement"),
            "blocks": "none",
            "status": "open",
            "waived": False,
            "anchors": w.get("details") or {},
            "title": w.get("message", "板间 3D 机械参数待确认。"),
            "action": w.get("recommendation", "确认叠板高度、连接器选型及限高净空。"),
            "verification": "补充 stacking 参数后重跑 netlist_parity.py board-to-board。",
        })
    if data.get("passed"):
        return out
    for me in data.get("mechanical_errors") or []:
        out.append({
            "id": me.get("id", "PARITY-B2B-MECH-ERROR"),
            "rule_id": me.get("id", "PARITY-B2B-MECH-ERROR"),
            "source": "netlist_parity",
            "stage": "parity",
            "severity": me.get("severity", "error"),
            "evidence_class": me.get("evidence_class", "confirmed"),
            "blocks": "fab",
            "status": "open",
            "waived": False,
            "anchors": me.get("details") or {},
            "title": me.get("message", "板间 3D 机械装联冲突。"),
            "action": me.get("recommendation", "修正两板连接器安装面、坐标基准或孔位镜像。"),
            "verification": "netlist_parity.py board-to-board 返回 exit 0。",
        })
    has_elec_fail = bool(data.get("errors")) or (data.get("mode") != "board-to-board" and not data.get("passed"))
    if has_elec_fail or not (data.get("mechanical_errors") or []):
        mode_tag = _slug(data.get("mode", "NETLIST")).upper()
        out.append({
            "id": f"PARITY-{mode_tag}",
            "rule_id": f"PARITY-{mode_tag}",
            "source": "netlist_parity",
            "stage": "parity",
            "severity": "critical",
            "evidence_class": "confirmed",
            "blocks": "fab",
            "status": "open",
            "waived": False,
            "anchors": data.get("summary") or {},
            "title": f"网表/接口拓扑不一致（{data.get('mode', 'netlist')}）。",
            "action": "先解决拆网、并网、大小写裂网、未同步焊盘或跨板接口错误，再重新运行一致性核对。",
            "verification": "netlist_parity.py 返回 exit 0。",
        })
    return out


def _flatten_role_refs(obj) -> list[str]:
    if isinstance(obj, str):
        return [obj.strip()] if obj.strip() else []
    if isinstance(obj, list):
        out = []
        for it in obj:
            out.extend(_flatten_role_refs(it))
        return out
    if isinstance(obj, dict):
        out = []
        for v in obj.values():
            out.extend(_flatten_role_refs(v))
        return out
    return []


def _audit_intent_board_consistency(
    intent: dict | None,
    kicad_pcb_data: dict | None,
    kicad_sch_data: dict | None,
) -> list[dict]:
    if not intent:
        return []
    issues: list[dict] = []
    expected_layers = (intent.get("board") or {}).get("layer_count")
    if expected_layers is not None and kicad_pcb_data:
        cu_layers = [
            l.get("name")
            for l in (kicad_pcb_data.get("layers") or [])
            if isinstance(l.get("name"), str) and l["name"].endswith(".Cu")
        ]
        if cu_layers and len(cu_layers) != int(expected_layers):
            issues.append({
                "id": "GATE-INTENT-LAYER-MISMATCH",
                "rule_id": "GATE-INTENT-LAYER-MISMATCH",
                "source": "review_gate",
                "stage": "pcb",
                "severity": "error",
                "evidence_class": "confirmed",
                "blocks": "fab",
                "status": "open",
                "waived": False,
                "anchors": {"intent_layer_count": int(expected_layers), "actual_copper_layers": cu_layers},
                "title": f"design-intent 声明 {expected_layers} 层板，但当前 PCB 实际为 {len(cu_layers)} 层铜皮（{', '.join(cu_layers)}）。",
                "action": "检查是否混用了其他板卡/历史版本的 design-intent.yaml，或修正层叠设计。",
                "verification": "design-intent.yaml board.layer_count 与实际铜层数一致。",
            })

    declared_refs = sorted(set(_flatten_role_refs((intent.get("components") or {}).get("roles"))))
    board_refs: set[str] = set()
    if kicad_pcb_data:
        for fp in kicad_pcb_data.get("footprints") or []:
            if fp.get("reference"):
                board_refs.add(str(fp["reference"]).strip())
    elif kicad_sch_data:
        for comp in kicad_sch_data.get("components") or []:
            if comp.get("reference"):
                board_refs.add(str(comp["reference"]).strip())

    if len(declared_refs) >= 3 and board_refs:
        missing = [r for r in declared_refs if r not in board_refs]
        if len(missing) / len(declared_refs) > 0.5:
            issues.append({
                "id": "GATE-INTENT-BOARD-MISMATCH",
                "rule_id": "GATE-INTENT-BOARD-MISMATCH",
                "source": "review_gate",
                "stage": "pcb",
                "severity": "error",
                "evidence_class": "confirmed",
                "blocks": "fab",
                "status": "open",
                "waived": False,
                "anchors": {"declared_refs": declared_refs, "missing_refs": missing},
                "title": (
                    f"design-intent 声明的关键器件位号有 {len(missing)}/{len(declared_refs)}（超过 50%）"
                    f"在当前板卡中不存在（缺失：{', '.join(missing[:10])}），疑似加载了错误板卡的意图文件。"
                ),
                "action": "为每块子板建立独立的 design-intent.yaml，核对位号后再放行。",
                "verification": "关键角色位号均存在于目标板卡。",
            })
    return issues


def _normalize_rail_stress(data: dict) -> list[dict]:
    out = []
    for f in data.get("findings") or []:
        sev = f.get("severity", "warning")
        out.append({
            "id": f["id"],
            "rule_id": f["id"],
            "source": "rail_stress_check",
            "stage": "rail_stress",
            "severity": sev,
            "evidence_class": f.get("evidence_class", "confirmed"),
            "blocks": "fab" if sev in BLOCKING_SEVERITIES else "none",
            "status": "open",
            "waived": False,
            "anchors": {"ref": f.get("ref"), "rails": f.get("rails")},
            "title": f.get("message", ""),
            "action": "核实器件额定值并检查是否需要换型或降额设计。",
            "verification": "更新 technical-bom.json 后重跑 rail_stress_check.py。",
        })
    return out


def _normalize_margin(data: dict) -> list[dict]:
    out = []
    for c in data.get("chains") or []:
        if c.get("status") == "fail":
            out.append({
                "id": f"MARGIN-{c['id']}",
                "rule_id": f"MARGIN-{c['id']}",
                "source": "margin_calc",
                "stage": "margin",
                "severity": "critical",
                "evidence_class": "heuristic risk" if c.get("conditional") else "confirmed",
                "blocks": "fab",
                "status": "open",
                "waived": False,
                "anchors": {"model": c.get("model"), "margin": c.get("margin"), "unit": c.get("unit"), "critical_thresholds": c.get("critical_thresholds")},
                "title": f"功能链 {c['title']} 裕量为 {c['margin']} {c['unit']}（小于 0）。",
                "action": "根据临界阈值调整器件参数或工作边界。",
                "verification": "更新工况参数重算，或按首件条件实测波形。",
            })
    return out


def _normalize_manual(items: list[dict]) -> list[dict]:
    out = []
    for item in items:
        copy = dict(item)
        sev = copy.get("severity", "warning")
        copy.setdefault("stage", "manual")
        copy.setdefault("source", "manual")
        copy.setdefault("evidence_class", "confirmed")
        copy.setdefault("waived", False)
        copy.setdefault("status", "accepted-deviation" if copy["waived"] else "open")
        copy.setdefault("blocks", "fab" if sev in BLOCKING_SEVERITIES else "none")
        out.append(copy)
    return out


def _diff_findings(current: list[dict], prev_path: Path) -> dict:
    prev_data = json.loads(prev_path.read_text(encoding="utf-8-sig"))
    prev_list = prev_data.get("findings") if isinstance(prev_data, dict) else prev_data
    prev_by_id = {item["id"]: item for item in (prev_list or []) if isinstance(item, dict) and "id" in item}
    curr_ids = {item["id"] for item in current}

    resolved = [prev_by_id[fid] for fid in sorted(set(prev_by_id) - curr_ids)]
    still_open = [item for item in current if item["id"] in prev_by_id and item["status"] == "open"]
    new_items = [item for item in current if item["id"] not in prev_by_id and item["status"] == "open"]
    accepted = [item for item in current if item["status"] == "accepted-deviation"]
    return {
        "previous_file": str(prev_path),
        "resolved": resolved,
        "still_open": still_open,
        "new": new_items,
        "accepted_deviation": accepted,
    }


def _apply_and_audit_intent_waivers(findings: list[dict], intent: dict | None, manifest_rev: str | None) -> tuple[list[str], list[str]]:
    """Apply valid intent waivers to findings and return (active_invalid_waivers, stale_unused_waivers)."""
    if not intent:
        return [], []
    cur_rev = (intent.get("project") or {}).get("revision") or manifest_rev
    by_id: dict[str, list[dict]] = {}
    for f in findings:
        by_id.setdefault(f["id"], []).append(f)
        if f.get("rule_id") and f["rule_id"] != f["id"]:
            by_id.setdefault(f["rule_id"], []).append(f)

    active_invalid: list[str] = []
    unused_expired: list[str] = []

    for w in intent.get("waivers") or []:
        iid = str(w.get("issue_id") or "").strip()
        if not iid:
            continue
        has_reason = bool(str(w.get("reason") or "").strip())
        exp = w.get("expires_revision")
        valid = has_reason
        if valid and exp is not None and str(exp).strip() != "":
            if not cur_rev or str(cur_rev).strip() == "":
                valid = False
            else:
                cmp = compare_revisions(cur_rev, exp)
                valid = cmp is not None and cmp < 0

        matched = by_id.get(iid, [])
        if valid:
            for f in matched:
                f["waived"] = True
                f["status"] = "accepted-deviation"
        else:
            if matched:
                for f in matched:
                    f["waived"] = False
                    f["status"] = "open"
                active_invalid.append(iid)
            else:
                unused_expired.append(iid)
    return active_invalid, unused_expired


def _evaluate_gate(manifest: dict, findings: list[dict], stale_notes: list[str], intent: dict | None) -> dict:
    decision = manifest.get("decision", "fab")
    cov = manifest.get("coverage") or {}
    missing_cov = [
        item for item in REQUIRED_COVERAGE.get(decision, ())
        if (cov.get(item) or {}).get("status") not in {"executed", "not-applicable"}
    ]

    manifest_rev = (manifest.get("scope") or {}).get("revision")
    expired_waivers, unused_expired_waivers = _apply_and_audit_intent_waivers(findings, intent, manifest_rev)

    stage_scope = {
        "fab": {"fab"},
        "assembly": {"fab", "assembly"},
        "first-article": {"fab", "assembly", "first-article"},
        "design-question": set(),
    }.get(decision, {"fab"})

    blockers = [
        f for f in findings
        if f.get("status") == "open" and not f.get("waived") and f.get("blocks") in stage_scope
    ]

    if blockers or stale_notes or (expired_waivers and stage_scope):
        verdict = "BLOCKED"
    elif missing_cov:
        verdict = "CONDITIONAL"
    else:
        verdict = "PASS"

    return {
        "decision": decision,
        "verdict": verdict,
        "blocking_findings_count": len(blockers),
        "blocking_finding_ids": [b["id"] for b in blockers],
        "missing_required_coverage": missing_cov,
        "stale_inputs": stale_notes,
        "expired_waivers": expired_waivers,
        "unused_expired_waivers": unused_expired_waivers,
    }


def cmd_collect(args: argparse.Namespace) -> int:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    findings: list[dict] = []

    def _load(p: Path | None) -> dict | None:
        return json.loads(p.read_text(encoding="utf-8-sig")) if p else None

    kicad_sch_loaded = _load(args.kicad_sch) if args.kicad_sch else None
    kicad_pcb_loaded = _load(args.kicad_pcb) if args.kicad_pcb else None

    if args.lceda_sch:
        findings.extend(_normalize_lceda(_load(args.lceda_sch), "schematic", "fab"))
    if args.lceda_pcb:
        findings.extend(_normalize_lceda(_load(args.lceda_pcb), "pcb", "fab"))
    if kicad_sch_loaded:
        findings.extend(_normalize_kicad(kicad_sch_loaded, "schematic", "fab"))
    if kicad_pcb_loaded:
        findings.extend(_normalize_kicad(kicad_pcb_loaded, "pcb", "fab"))
    if args.emc:
        findings.extend(_normalize_emc(_load(args.emc)))
    for parity_path in args.parity or []:
        findings.extend(_normalize_parity(_load(parity_path)))
    if args.rail_stress:
        findings.extend(_normalize_rail_stress(_load(args.rail_stress)))
    if args.margin:
        findings.extend(_normalize_margin(_load(args.margin)))
    if args.manual:
        manual = read_data(args.manual)
        raw_manual = (manual.get("findings") if isinstance(manual, dict) else manual) or []
        findings.extend(_normalize_manual(raw_manual))

    intent = read_data(args.intent) if args.intent else None
    findings.extend(_audit_intent_board_consistency(intent, kicad_pcb_loaded, kicad_sch_loaded))
    findings = _ensure_unique_ids(findings)
    stale_notes = _check_staleness(manifest)
    gate = _evaluate_gate(manifest, findings, stale_notes, intent)
    diff = _diff_findings(findings, args.prev_findings) if args.prev_findings else None

    out_dir = args.out_dir or args.manifest.parent
    ledger = {
        "schema_version": 1,
        "generated_at": _now_iso(),
        "scope": manifest.get("scope"),
        "decision": manifest.get("decision"),
        "gate": gate,
        "findings": findings,
        "revision_diff": diff,
    }
    write_json(out_dir / "findings.json", ledger)
    write_json(out_dir / "gate-summary.json", gate)

    lines = [
        "# 硬件审查放行门禁摘要",
        "",
        f"- 审查对象：`{json.dumps(manifest.get('scope'), ensure_ascii=False)}`",
        f"- 目标决定：**{gate['verdict']}**（阶段：`{gate['decision']}`）",
        f"- 阻断问题数：{gate['blocking_findings_count']}",
    ]
    if gate["missing_required_coverage"]:
        lines.append(f"- 缺失必查覆盖：`{', '.join(gate['missing_required_coverage'])}`")
    if gate["stale_inputs"]:
        lines.append("- **产物过期告警**：")
        for note in gate["stale_inputs"]:
            lines.append(f"  - {note}")
    if gate["expired_waivers"]:
        lines.append(f"- **失效/过期豁免（未放行）**：`{', '.join(gate['expired_waivers'])}`")
    lines.extend(["", "## 阻塞与重点处置队列", ""])
    open_blockers = [f for f in findings if f["id"] in set(gate["blocking_finding_ids"])]
    if not open_blockers:
        lines.append("当前阶段无未解决的阻断项。")
    else:
        for b in open_blockers:
            lines.append(f"- **[{b['severity'].upper()}] {b['id']}**（{b['stage']} / {b['evidence_class']}）：{b['title']}")
            if b.get("action"):
                lines.append(f"  - 动作：{b['action']}")
    if diff:
        lines.extend([
            "",
            "## 复审对比",
            "",
            f"- 已解决：{len(diff['resolved'])} | 仍开放：{len(diff['still_open'])} | 新增：{len(diff['new'])} | 已接受偏差：{len(diff['accepted_deviation'])}",
        ])
    write_text(out_dir / "gate-summary.md", "\n".join(lines) + "\n")

    if gate["verdict"] == "BLOCKED" or (args.strict and gate["verdict"] != "PASS"):
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize review-manifest.json with input SHA-256")
    for k in ("project", "board", "revision", "variant"):
        p_init.add_argument(f"--{k}", required=True)
    p_init.add_argument("--decision", required=True, choices=tuple(REQUIRED_COVERAGE.keys()))
    p_init.add_argument("--input", action="append", help="path[:role]")
    p_init.add_argument("--out-dir", type=Path, required=True)

    p_rec = sub.add_parser("record-stage", help="Record stage execution and consumed artifact hashes")
    p_rec.add_argument("--manifest", type=Path, required=True)
    p_rec.add_argument("--stage", required=True, choices=VALID_STAGES)
    p_rec.add_argument("--status", required=True, choices=("executed", "not-applicable", "skipped", "failed"))
    p_rec.add_argument("--consumes", nargs="*", default=[])
    p_rec.add_argument("--outputs", nargs="*", default=[])
    p_rec.add_argument("--note", default="")

    p_col = sub.add_parser("collect", help="Merge findings, check staleness, and evaluate release gate")
    p_col.add_argument("--manifest", type=Path, required=True)
    p_col.add_argument("--lceda-sch", type=Path)
    p_col.add_argument("--lceda-pcb", type=Path)
    p_col.add_argument("--kicad-sch", type=Path)
    p_col.add_argument("--kicad-pcb", type=Path)
    p_col.add_argument("--emc", type=Path)
    p_col.add_argument("--parity", type=Path, action="append", help="Repeatable parity JSON path")
    p_col.add_argument("--rail-stress", type=Path)
    p_col.add_argument("--margin", type=Path)
    p_col.add_argument("--manual", type=Path)
    p_col.add_argument("--intent", type=Path)
    p_col.add_argument("--prev-findings", type=Path)
    p_col.add_argument("--out-dir", type=Path)
    p_col.add_argument("--strict", action="store_true", help="Also fail on CONDITIONAL (missing required coverage)")

    args = parser.parse_args()
    try:
        return {
            "init": cmd_init,
            "record-stage": cmd_record_stage,
            "collect": cmd_collect,
        }[args.command](args)
    except (OSError, ValueError, KeyError, RuntimeError, json.JSONDecodeError) as err:
        print(f"review_gate error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

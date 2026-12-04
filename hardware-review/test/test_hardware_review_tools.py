"""Regression tests for hardware-review and lceda-to-kicad Python tools."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[2]
HW_SCRIPTS = ROOT / "hardware-review" / "scripts"
L2K_SCRIPTS = ROOT / "lceda-to-kicad" / "scripts"


def _run(script: Path, *args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(script), *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_technical_bom_kicad_and_lceda_mapping_and_validation(tmp_path: Path) -> None:
    sch = {
        "sheets": [{"name": "PowerStage"}],
        "components": [
            {"reference": "Q1", "type": "transistor", "value": "AON6512 NMOS", "mpn": "AON6512", "in_bom": True, "dnp": False, "on_board": True, "_sheet": 0, "instance_path": "/1", "unit": 1},
            {"reference": "Q2", "type": "transistor", "value": "IRG4PC50U IGBT", "mpn": "IRG4PC50U", "in_bom": True, "dnp": False, "on_board": True, "_sheet": 0, "instance_path": "/6", "unit": 1},
            {"reference": "FB1", "type": "ferrite_bead", "value": "600R", "in_bom": True, "dnp": False, "on_board": True, "_sheet": 0, "instance_path": "/2", "unit": 1},
            {"reference": "D1", "type": "protection", "value": "SMBJ24A TVS", "in_bom": True, "dnp": False, "on_board": True, "_sheet": 0, "instance_path": "/3", "unit": 1},
            {"reference": "U1", "type": "power_management", "value": "TPS5430", "in_bom": True, "dnp": False, "on_board": True, "_sheet": 0, "instance_path": "/4", "unit": 1},
            {"reference": "R1", "type": "resistor", "value": "10mR", "description": "Current sense shunt", "in_bom": True, "dnp": False, "on_board": True, "_sheet": 0, "instance_path": "/5", "unit": 1},
            {"reference": "R2", "type": "resistor", "value": "100k", "description": "Voltage sense divider", "in_bom": True, "dnp": False, "on_board": True, "_sheet": 0, "instance_path": "/7", "unit": 1},
        ],
    }
    sch_path = tmp_path / "sch.json"
    sch_path.write_text(json.dumps(sch), encoding="utf-8")
    out_dir = tmp_path / "bom"
    profile = tmp_path / "profile.sqlite3"

    r = _run(HW_SCRIPTS / "technical_bom.py", "seed", sch_path, "--format", "kicad", "--project", "P", "--board", "B", "--revision", "R1", "--variant", "Std", "--out-dir", out_dir)
    assert r.returncode == 0, r.stderr
    bom = json.loads((out_dir / "technical-bom.json").read_text(encoding="utf-8"))
    classes = {p["ref"]: p["part_class"] for p in bom["parts"]}
    assert classes == {
        "Q1": "mosfet",
        "Q2": "transistor",
        "FB1": "ferrite",
        "D1": "tvs",
        "U1": "power_ic",
        "R1": "shunt",
        "R2": "resistor",
    }
    assert bom["parts"][0]["source_anchors"][0]["page"] == "PowerStage"

    # Bad request status should be rejected with exit code 1
    bom["requests"].append({"ref": "Q1", "field": "vds_max", "reason": "check", "status": "bogus"})
    (out_dir / "technical-bom.json").write_text(json.dumps(bom), encoding="utf-8")
    r_bad = _run(HW_SCRIPTS / "technical_bom.py", "export", out_dir / "technical-bom.json", "--profile", profile)
    assert r_bad.returncode == 1
    assert "invalid request status" in r_bad.stderr

    # LCEDA multi-unit + --schematic-uuid strict filtering (pages missing schematicUuid excluded)
    lceda_snap = {
        "pages": [
            {
                "page": {"name": "Main1", "uuid": "p1"},
                "schematicUuid": "sch_main",
                "primitives": {"components": [
                    {"state": {"Designator": "U2", "SubPartName": "U2.1", "ManufacturerId": "LM358", "SupplierId": "C7950", "PrimitiveId": "a"}},
                    {"state": {"Designator": "U2", "SubPartName": "U2.2", "ManufacturerId": "LM358", "SupplierId": "C7950", "PrimitiveId": "b"}},
                ]},
            },
            {
                "page": {"name": "UnmappedPage", "uuid": "p_unmapped"},
                "primitives": {"components": [
                    {"state": {"Designator": "U2", "SubPartName": "U2.3", "ManufacturerId": "OTHER", "PrimitiveId": "c"}},
                ]},
            },
        ]
    }
    lceda_p = tmp_path / "lceda_snap.json"
    lceda_p.write_text(json.dumps(lceda_snap), encoding="utf-8")
    r_lc = _run(HW_SCRIPTS / "technical_bom.py", "seed", lceda_p, "--format", "lceda", "--schematic-uuid", "sch_main", "--project", "P", "--board", "Main", "--revision", "A", "--variant", "Std", "--out-dir", tmp_path / "bom_lc")
    assert r_lc.returncode == 0, r_lc.stderr
    bom_lc = json.loads((tmp_path / "bom_lc" / "technical-bom.json").read_text(encoding="utf-8"))
    assert len(bom_lc["parts"]) == 1
    assert bom_lc["parts"][0].get("identity_status") is None
    assert len(bom_lc["inventory_warnings"]) == 0


def test_netlist_parity_protel_brackets_free_pads_and_strict_board_interface(tmp_path: Path) -> None:
    net = tmp_path / "sch.net"
    net.write_text(
        "[\nDESIGNATOR\nU1\nFOOTPRINT\nQFN-32[4x4]\n(\nFAKE_NET\nU99-1\n)\n]\n"
        "(\nVBUS\nJ1-1\nC1-1\n)\n(\nFAULT\nU1-5\nR1-1\n)\n",
        encoding="utf-8",
    )

    pcb_ok = tmp_path / "pcb_ok.json"
    pcb_ok.write_text(json.dumps({
        "boards": [{
            "primitives": {
                "components": [
                    {"state": {"Designator": "J1", "PrimitiveId": "j1"}},
                    {"state": {"Designator": "C1", "PrimitiveId": "c1"}},
                    {"state": {"Designator": "U1", "PrimitiveId": "u1"}},
                    {"state": {"Designator": "R1", "PrimitiveId": "r1"}},
                ],
                "pads": [
                    {"state": {"PrimitiveId": "free1", "Number": "1", "Net": "6V", "Layer": "1"}},
                ],
            },
            "componentPads": {
                "j1": [{"state": {"Number": "1", "Net": "VBUS"}}],
                "c1": [{"state": {"Number": "1", "Net": "VBUS"}}],
                "u1": [{"state": {"Number": "5", "Net": "FAULT"}}],
                "r1": [{"state": {"Number": "1", "Net": "FAULT"}}],
            },
        }]
    }), encoding="utf-8")
    r_ok = _run(HW_SCRIPTS / "netlist_parity.py", "lceda-sch-pcb", "--netlist", net, "--pcb", pcb_ok, "--out-dir", tmp_path / "p1")
    assert r_ok.returncode == 0, r_ok.stderr
    rep_ok = json.loads((tmp_path / "p1" / "netlist-parity.json").read_text(encoding="utf-8"))
    assert rep_ok["pcb_stats"]["free_pad_count"] == 1
    assert rep_ok["free_pads"][0]["net"] == "6V"

    # KiCad case-split simulation (like 4310 round board Fault vs FAULT)
    xml_case_split = tmp_path / "sch.xml"
    xml_case_split.write_text(
        "<export><nets>"
        "<net name='/VBUS'><node ref='J1' pin='1'/><node ref='C1' pin='1'/></net>"
        "<net name='/Fault'><node ref='U1' pin='5'/></net>"
        "<net name='/FAULT'><node ref='R1' pin='1'/></net>"
        "</nets></export>",
        encoding="utf-8",
    )
    r_k = _run(HW_SCRIPTS / "netlist_parity.py", "lceda-vs-kicad", "--lceda-netlist", net, "--kicad-xml", xml_case_split, "--out-dir", tmp_path / "p3")
    assert r_k.returncode == 2
    rep = json.loads((tmp_path / "p3" / "netlist-parity.json").read_text(encoding="utf-8"))
    assert len(rep["equivalent_renamed"]) == 1
    assert len(rep["case_splits"]) == 1

    # Board-to-board: 24V->3V3, CAN_H->CAN_L, and unmapped 5V_EN->DRV_EN must ALL be errors!
    net_a = tmp_path / "a.net"
    net_b = tmp_path / "b.net"
    net_a.write_text("(\n24V\nJ1-1\n)\n(\nCAN_H\nJ1-2\n)\n(\n5V_EN\nJ1-3\n)\n", encoding="utf-8")
    net_b.write_text("(\n3V3\nJ2-1\n)\n(\nCAN_L\nJ2-2\n)\n(\nDRV_EN\nJ2-3\n)\n", encoding="utf-8")
    imap = tmp_path / "imap.json"
    imap.write_text(json.dumps({
        "interfaces": [{"board_a": "Main", "connector_a": "J1", "board_b": "Round", "connector_b": "J2", "pin_count": 3}]
    }), encoding="utf-8")
    r_b2b = _run(HW_SCRIPTS / "netlist_parity.py", "board-to-board", "--map", imap, "--netlist-a", net_a, "--netlist-b", net_b, "--out-dir", tmp_path / "p4")
    assert r_b2b.returncode == 2
    b2b_rep = json.loads((tmp_path / "p4" / "board-interface-parity.json").read_text(encoding="utf-8"))
    assert b2b_rep["summary"]["errors"] == 3
    # Verify 5V_EN was classified as signal, NOT power
    assert b2b_rep["pins"][2]["domain_a"] == "signal"

    # Explicit allow_pair for 5V_EN <-> DRV_EN and matching 24V/+24V, CAN_H/CAN_H passes!
    net_b_fixed = tmp_path / "b_ok.net"
    net_b_fixed.write_text("(\n+24V\nJ2-1\n)\n(\n/Bus/CAN_H\nJ2-2\n)\n(\nDRV_EN\nJ2-3\n)\n", encoding="utf-8")
    imap_ok = tmp_path / "imap_ok.json"
    imap_ok.write_text(json.dumps({
        "interfaces": [{
            "board_a": "Main", "connector_a": "J1", "board_b": "Round", "connector_b": "J2",
            "pins": [
                {"pin_a": "1", "pin_b": "1"},
                {"pin_a": "2", "pin_b": "2"},
                {"pin_a": "3", "pin_b": "3", "allow_pair": ["5V_EN", "DRV_EN"]},
            ],
        }]
    }), encoding="utf-8")
    assert _run(HW_SCRIPTS / "netlist_parity.py", "board-to-board", "--map", imap_ok, "--netlist-a", net_a, "--netlist-b", net_b_fixed, "--out-dir", tmp_path / "p5").returncode == 0


def test_rail_stress_negative_rails_units_hierarchy_and_resistor_power(tmp_path: Path) -> None:
    bom = {
        "schema_version": 1,
        "scope": {"project": "P", "board": "B", "revision": "A", "variant": "Std"},
        "parts": [
            {
                "ref": "C_NEG", "part_class": "capacitor", "dnp": False, "on_board": True, "mpn": "C6V3",
                "specs": [{"name": "rated_voltage", "value": 6.3, "unit": "V", "conditions": "25C", "status": "datasheet-guaranteed", "source": "DS"}],
            },
            {
                "ref": "F_UA", "part_class": "fuse", "dnp": False, "on_board": True, "mpn": "F500UA",
                "specs": [
                    {"name": "rated_voltage", "value": 32, "unit": "Vdc", "conditions": "DC", "status": "datasheet-guaranteed", "source": "DS"},
                    {"name": "rated_current_continuous", "value": "500uA", "unit": None, "conditions": "25C", "status": "datasheet-guaranteed", "source": "DS"},
                ],
            },
            {
                "ref": "F_OK", "part_class": "fuse", "dnp": False, "on_board": True, "mpn": "F32V10A",
                "specs": [
                    {"name": "rated_voltage", "value": 32, "unit": "V", "conditions": "DC", "status": "datasheet-guaranteed", "source": "DS"},
                    {"name": "rated_current_continuous", "value": 10, "unit": "A", "conditions": "25C", "status": "datasheet-guaranteed", "source": "DS"},
                ],
            },
            {
                "ref": "R_BLEED", "part_class": "resistor", "dnp": False, "on_board": True, "mpn": "R100",
                "specs": [
                    {"name": "resistance", "value": "100", "unit": "Ω", "conditions": "25C", "status": "datasheet-guaranteed", "source": "DS"},
                    {"name": "rated_power", "value": "250mW", "unit": None, "conditions": "70C", "status": "datasheet-guaranteed", "source": "DS"},
                ],
            },
            {
                "ref": "C_BAD_UNIT", "part_class": "capacitor", "dnp": False, "on_board": True, "mpn": "CX",
                "specs": [{"name": "rated_voltage", "value": "10..30V", "unit": None, "conditions": "25C", "status": "vendor-claimed", "source": "Web"}],
            },
        ],
    }
    net = tmp_path / "net.net"
    net.write_text(
        "(\nVEE_15V\nC_NEG-1\n)\n(\ngnd\nC_NEG-2\nR_BLEED-2\nC_BAD_UNIT-2\n)\n"
        "(\n/Power/VBUS\nF_UA-1\nF_OK-1\nR_BLEED-1\nC_BAD_UNIT-1\n)\n(\nVBUS_SW\nF_OK-2\n)\n",
        encoding="utf-8",
    )
    intent = {
        "schema_version": 1,
        "electrical": {
            "rails": [
                {"net": "VEE_15V", "nominal_v": -15.0, "minimum_v": -15.8, "maximum_v": -14.2},
                {"net": "VBUS", "nominal_v": 24, "minimum_v": 20, "maximum_v": 28, "continuous_a": 5},
                {"net": "VBUS_SW", "nominal_v": 24, "minimum_v": 20, "maximum_v": 28, "continuous_a": 5},
            ]
        },
    }
    bom_p = tmp_path / "bom.json"
    int_p = tmp_path / "intent.json"
    bom_p.write_text(json.dumps(bom), encoding="utf-8")
    int_p.write_text(json.dumps(intent), encoding="utf-8")

    r = _run(HW_SCRIPTS / "rail_stress_check.py", "--bom", bom_p, "--netlist", net, "--intent", int_p, "--out-dir", tmp_path / "stress")
    assert r.returncode == 2
    rep = json.loads((tmp_path / "stress" / "rail-stress.json").read_text(encoding="utf-8"))
    ids = {f["id"] for f in rep["findings"]}
    assert "STRESS-CAP-OVERLIMIT-C_NEG" in ids
    assert "STRESS-FUSE-OVERCURRENT-F_UA" in ids
    assert "STRESS-RES-OVERPOWER-R_BLEED" in ids
    assert "STRESS-UNPARSEABLE-CAP-C_BAD_UNIT" in ids
    assert not any("F_OK" in fid for fid in ids)


def test_margin_calc_all_models_and_boundary_conditions(tmp_path: Path) -> None:
    spec = {
        "chains": [
            {
                "id": "PULSE-OK",
                "title": "Worked example @ 12.0V",
                "model": "pulse_supply_droop",
                "params": {
                    "v_pre": {"value": 12.0, "status": "measured"},
                    "i_load": {"value": 2.0, "status": "datasheet-guaranteed"},
                    "i_upstream": {"value": 0.5, "status": "datasheet-guaranteed"},
                    "t_pulse_s": {"value": 200e-6, "status": "user-confirmed"},
                    "c_eff_f": {"value": 500e-6, "status": "datasheet-guaranteed"},
                    "esr_ohm": {"value": 0.04, "status": "datasheet-guaranteed"},
                    "r_path_ohm": {"value": 0.05, "status": "measured"},
                    "v_min_req": {"value": 11.0, "status": "datasheet-guaranteed"},
                },
            },
            {
                "id": "DIG-ONE-SIDED",
                "title": "3.3V CMOS one-sided datasheet bounds",
                "model": "digital_interface",
                "params": {
                    "v_oh_min": {"min": 2.8, "status": "datasheet-guaranteed"},
                    "v_ol_max": {"max": 0.4, "status": "datasheet-guaranteed"},
                    "v_ih_min": {"min": 2.0, "status": "datasheet-guaranteed"},
                    "v_il_max": {"max": 0.8, "status": "datasheet-guaranteed"},
                    "gnd_offset_v": {"max": 0.1, "status": "engineering-estimate"},
                },
            },
            {
                "id": "THERM-OK",
                "title": "LDO steady thermal",
                "model": "steady_thermal",
                "params": {
                    "p_diss_w": {"max": 0.8, "status": "project-target"},
                    "r_theta_ja_c_per_w": {"max": 60.0, "status": "datasheet-typical"},
                    "t_ambient_c": {"max": 55.0, "status": "user-confirmed"},
                    "t_j_max_c": {"min": 125.0, "status": "datasheet-guaranteed"},
                },
            },
            {
                "id": "BOUNDS-OK",
                "title": "ADC input window",
                "model": "bounds",
                "unit": "V",
                "params": {
                    "predicted": {"min": 0.15, "max": 3.10, "status": "measured"},
                    "limit_min": {"max": 0.0, "status": "datasheet-guaranteed"},
                    "limit_max": {"min": 3.30, "status": "datasheet-guaranteed"},
                },
            },
        ]
    }
    inp = tmp_path / "chains.json"
    inp.write_text(json.dumps(spec), encoding="utf-8")
    r_ok = _run(HW_SCRIPTS / "margin_calc.py", "--input", inp, "--out-dir", tmp_path / "m1")
    assert r_ok.returncode == 0, r_ok.stderr
    rep = json.loads((tmp_path / "m1" / "margin-report.json").read_text(encoding="utf-8"))
    by_id = {c["id"]: c for c in rep["chains"]}
    assert by_id["PULSE-OK"]["predicted_min"] == pytest.approx(11.24, abs=1e-6)
    assert by_id["PULSE-OK"]["margin"] == pytest.approx(0.24, abs=1e-6)
    assert by_id["PULSE-OK"]["critical_thresholds"]["v_pre_min_required_v"] == pytest.approx(11.76, abs=1e-6)
    assert by_id["DIG-ONE-SIDED"]["margin"] == pytest.approx(0.3, abs=1e-6)
    assert by_id["DIG-ONE-SIDED"]["conditional"] is True
    assert by_id["THERM-OK"]["margin"] == pytest.approx(22.0, abs=1e-4)
    assert by_id["BOUNDS-OK"]["margin"] == pytest.approx(0.15, abs=1e-6)

    # Upstream current > load current must NOT produce phantom voltage above v_pre (12.0V)!
    phantom_spec = {
        "chains": [{
            "id": "NO-PHANTOM",
            "model": "pulse_supply_droop",
            "params": {
                "v_pre": 12.0, "i_load": 0.5, "i_upstream": 2.0,
                "t_pulse_s": 1e-3, "c_eff_f": 100e-6, "esr_ohm": 0.1,
                "r_path_ohm": 0.05, "v_min_req": 12.5,
            },
        }]
    }
    inp.write_text(json.dumps(phantom_spec), encoding="utf-8")
    r_ph = _run(HW_SCRIPTS / "margin_calc.py", "--input", inp, "--out-dir", tmp_path / "m2")
    assert r_ph.returncode == 2
    rep_ph = json.loads((tmp_path / "m2" / "margin-report.json").read_text(encoding="utf-8"))
    assert rep_ph["chains"][0]["predicted_min"] == pytest.approx(11.975, abs=1e-6)
    assert rep_ph["chains"][0]["critical_thresholds"]["r_path_max_allowed_ohm"] is None


def test_review_gate_windows_path_stage_scope_dedup_diff_and_waivers(tmp_path: Path) -> None:
    bom_p = tmp_path / "technical-bom.json"
    bom_p.write_text('{"v":1}', encoding="utf-8")
    sch_rev = tmp_path / "sch-rev.json"
    sch_rev.write_text(json.dumps({"kind": "schematic-review", "issues": []}), encoding="utf-8")
    pcb_rev = tmp_path / "pcb-rev.json"
    pcb_rev.write_text(json.dumps({"kind": "bldc-pcb-review", "issues": []}), encoding="utf-8")
    parity_p = tmp_path / "parity.json"
    parity_p.write_text(json.dumps({"mode": "lceda-sch-pcb", "passed": True}), encoding="utf-8")
    emc_p = tmp_path / "emc.json"
    emc_p.write_text(json.dumps({
        "findings": [
            {"rule_id": "GP-001", "severity": "error", "nets": ["SPI_CLK"], "summary": "SPI void"},
            {"rule_id": "GP-001", "severity": "error", "nets": ["PWM_U"], "summary": "PWM void"},
        ]
    }), encoding="utf-8")
    intent_p = tmp_path / "intent.json"
    # Expired waiver for OLD-FIXED-ISSUE should NOT block Rev C when OLD-FIXED-ISSUE is absent!
    intent_p.write_text(json.dumps({
        "schema_version": 1,
        "project": {"revision": "v1.2"},
        "waivers": [{"issue_id": "OLD-FIXED-ISSUE", "reason": "proto", "expires_revision": "v1.1"}],
    }), encoding="utf-8")

    out = tmp_path / "gate"
    # Pass bare Windows path (without :role) to verify C:\ colon is NOT misparsed!
    r_init = _run(HW_SCRIPTS / "review_gate.py", "init", "--project", "4310", "--board", "Round", "--revision", "v1.2", "--variant", "Basic", "--decision", "fab", "--input", bom_p, "--out-dir", out)
    assert r_init.returncode == 0, r_init.stderr
    manifest = out / "review-manifest.json"

    for stage in ("schematic", "pcb", "parity", "visual"):
        assert _run(HW_SCRIPTS / "review_gate.py", "record-stage", "--manifest", manifest, "--stage", stage, "--status", "executed", "--consumes", bom_p).returncode == 0

    # Heuristic EMC errors have blocks='first-article', so 'fab' gate passes while recording 2 distinct GP-001 IDs!
    r_col = _run(HW_SCRIPTS / "review_gate.py", "collect", "--manifest", manifest, "--lceda-sch", sch_rev, "--lceda-pcb", pcb_rev, "--parity", parity_p, "--emc", emc_p, "--intent", intent_p, "--strict")
    assert r_col.returncode == 0, r_col.stderr
    ledger1 = json.loads((out / "findings.json").read_text(encoding="utf-8"))
    assert ledger1["gate"]["verdict"] == "PASS"
    assert ledger1["gate"]["unused_expired_waivers"] == ["OLD-FIXED-ISSUE"]
    assert [f["id"] for f in ledger1["findings"]] == ["GP-001:SPI_CLK", "GP-001:PWM_U"]

    # First-article gate MUST block on those same EMC errors; fixing 1 of 2 shows resolved=1, still_open=1!
    out_fa = tmp_path / "gate_fa"
    assert _run(HW_SCRIPTS / "review_gate.py", "init", "--project", "4310", "--board", "Round", "--revision", "v1.3", "--variant", "Basic", "--decision", "first-article", "--out-dir", out_fa).returncode == 0
    emc_p2 = tmp_path / "emc2.json"
    emc_p2.write_text(json.dumps({"findings": [{"rule_id": "GP-001", "severity": "error", "nets": ["PWM_U"], "summary": "PWM void"}]}), encoding="utf-8")
    r_fa = _run(HW_SCRIPTS / "review_gate.py", "collect", "--manifest", out_fa / "review-manifest.json", "--emc", emc_p2, "--prev-findings", out / "findings.json")
    assert r_fa.returncode == 2
    ledger2 = json.loads((out_fa / "findings.json").read_text(encoding="utf-8"))
    assert ledger2["gate"]["verdict"] == "BLOCKED"
    assert len(ledger2["revision_diff"]["resolved"]) == 1
    assert len(ledger2["revision_diff"]["still_open"]) == 1

    # Mutate BOM after PCB ran -> staleness blocks release!
    bom_p.write_text('{"v":2}', encoding="utf-8")
    r_stale = _run(HW_SCRIPTS / "review_gate.py", "collect", "--manifest", manifest, "--lceda-sch", sch_rev, "--lceda-pcb", pcb_rev, "--parity", parity_p)
    assert r_stale.returncode == 2
    gate_stale = json.loads((out / "gate-summary.json").read_text(encoding="utf-8"))
    assert gate_stale["verdict"] == "BLOCKED"
    assert len(gate_stale["stale_inputs"]) >= 1


def test_lceda_to_kicad_split_and_prepare_smd_pads(tmp_path: Path) -> None:
    src_epro = tmp_path / "multi.epro"
    meta = {
        "boards": {
            "Main": {"schematic": "s1", "pcb": "p1"},
            "Round": {"schematic": "s2", "pcb": "p2"},
        },
        "schematics": {
            "s1": {"sheets": [{"id": "1"}]},
            "s2": {"sheets": [{"id": "1"}]},
        },
        "pcbs": {"p1": {}, "p2": {}},
    }
    with ZipFile(src_epro, "w") as zf:
        zf.writestr("project.json", json.dumps(meta))
        zf.writestr("SHEET/s1/1.esch", "sch1")
        zf.writestr("SHEET/s2/1.esch", "sch2")
        zf.writestr("PCB/p1.epcb", "pcb1")
        zf.writestr("PCB/p2.epcb", '["PAD","id1",0,0,1,"1",100,200,0,["ROUND",0.03937,0.03937]]\n')

    split_dir = tmp_path / "split"
    assert _run(L2K_SCRIPTS / "split_epro.py", src_epro, split_dir, "--board", "Round").returncode == 0
    round_epro = split_dir / "Round.epro"
    assert round_epro.is_file()

    v3_epro2 = tmp_path / "src.epro2"
    epru_lines = [
        json.dumps({"type": "DOCHEAD"}) + "||" + json.dumps({"uuid": "v3_pcb_round", "docType": "PCB"}) + "|",
        json.dumps({"type": "PAD", "id": "pad1"}) + "||" + json.dumps({"num": "1", "layerId": 1, "centerX": 100.0, "centerY": 200.0, "hole": {}}) + "|",
    ]
    with ZipFile(v3_epro2, "w") as zf:
        zf.writestr("data.epru", "\n".join(epru_lines) + "\n")

    prepared = tmp_path / "Round_fixed.epro"
    r_prep = _run(L2K_SCRIPTS / "prepare_smd_pads.py", v3_epro2, round_epro, prepared, "--source-pcb", "v3_pcb_round", "--fail-on-unmatched")
    assert r_prep.returncode == 0, r_prep.stderr
    assert json.loads(r_prep.stdout)["rewritten_pad_records"] == 1
    with ZipFile(prepared) as zf:
        pcb_txt = zf.read("PCB/p2.epcb").decode("utf-8")
    assert "null]" in pcb_txt


def test_tvs_vrwm_clamping_and_floating_bootstrap_stress(tmp_path: Path) -> None:
    bom = {
        "schema_version": 1,
        "scope": {"project": "P", "board": "B", "revision": "1", "variant": "default"},
        "parts": [
            {
                "ref": "D1",
                "mpn": "SMBJ15A",
                "part_class": "tvs",
                "specs": [
                    {"name": "vrwm", "value": 15.0, "unit": "V", "conditions": "25C", "status": "datasheet-guaranteed", "source": "ds"},
                    {"name": "clamping_voltage", "value": 24.4, "unit": "V", "conditions": "Ipp", "status": "datasheet-guaranteed", "source": "ds"},
                ],
            },
            {
                "ref": "C_WEAK",
                "mpn": "CAP20V",
                "part_class": "capacitor",
                "specs": [
                    {"name": "rated_voltage", "value": 20.0, "unit": "V", "conditions": "25C", "status": "datasheet-guaranteed", "source": "ds"},
                ],
            },
            {
                "ref": "C_BOOT",
                "mpn": "CAP50V",
                "part_class": "capacitor",
                "specs": [
                    {"name": "rated_voltage", "value": 50.0, "unit": "V", "conditions": "25C", "status": "datasheet-guaranteed", "source": "ds"},
                ],
            },
        ],
    }
    bom_p = tmp_path / "bom.json"
    bom_p.write_text(json.dumps(bom), encoding="utf-8")
    net_p = tmp_path / "sch.net"
    net_p.write_text(
        "(\nVBUS\nD1-1\nC_WEAK-1\nC_BOOT-1\n)\n(\nAGND\nD1-2\nC_WEAK-2\n)\n(\nSW_FLOAT\nC_BOOT-2\n)\n",
        encoding="utf-8",
    )
    rails_p = tmp_path / "rails.yaml"
    rails_p.write_text(
        json.dumps({
            "rails": [
                {"net": "VBUS", "nominal_v": 12.0, "maximum_v": 12.6, "transient_maximum_v": 24.4},
                {"net": "AGND", "nominal_v": 0.0, "role": "ground"},
            ]
        }),
        encoding="utf-8",
    )
    out = tmp_path / "stress"
    r = _run(HW_SCRIPTS / "rail_stress_check.py", "--bom", bom_p, "--netlist", net_p, "--intent", rails_p, "--out-dir", out)
    assert r.returncode == 2
    rep = json.loads((out / "rail-stress.json").read_text(encoding="utf-8"))
    fids = {f["id"] for f in rep["findings"]}
    # SMBJ15A vrwm=15V > steady 12.6V must NOT falsely trigger STRESS-TVS-OVERLIMIT-D1!
    assert "STRESS-TVS-OVERLIMIT-D1" not in fids
    assert "STRESS-TVS-DERATING-D1" not in fids
    # Downstream 20V capacitor < 24.4V TVS clamping voltage triggers clamp interlock
    assert "STRESS-TVS-CLAMP-UNPROTECTED-C_WEAK" in fids
    # Floating bootstrap capacitor C_BOOT between VBUS and undeclared SW_FLOAT triggers floating node warning
    assert "STRESS-UNRESOLVED-FLOATING-PIN-C_BOOT" in fids


def test_board_to_board_3d_vertical_stacking_checks(tmp_path: Path) -> None:
    net_a = tmp_path / "a.net"
    net_b = tmp_path / "b.net"
    net_a.write_text("(\n12V\nH1-1\n)\n(\nAGND\nH1-2\n)\n", encoding="utf-8")
    net_b.write_text("(\n12V\nH1-1\n)\n(\nAGND\nH1-2\n)\n", encoding="utf-8")

    pcb_a = tmp_path / "pcb_a.json"
    pcb_b = tmp_path / "pcb_b.json"
    pcb_a.write_text(json.dumps({
        "boards": [{
            "board_outline": {"has_outline": True, "center_x_mm": 0.0, "center_y_mm": 0.0},
            "primitives": {"components": [{"state": {"PrimitiveId": "c1", "Designator": "H1", "Layer": 2, "X_mm": 0.0, "Y_mm": 10.0}}]},
            "componentPads": {"c1": [
                {"state": {"Designator": "H1", "Number": "1", "X_mm": -1.27, "Y_mm": 10.0}},
                {"state": {"Designator": "H1", "Number": "2", "X_mm": 1.27, "Y_mm": 10.0}},
            ]},
        }]
    }), encoding="utf-8")
    pcb_b.write_text(json.dumps({
        "boards": [{
            "board_outline": {"has_outline": True, "center_x_mm": 0.0, "center_y_mm": 0.0},
            "primitives": {"components": [{"state": {"PrimitiveId": "c2", "Designator": "H1", "Layer": 2, "X_mm": 0.546, "Y_mm": 10.0}}]},
            "componentPads": {"c2": [
                {"state": {"Designator": "H1", "Number": "1", "X_mm": -0.724, "Y_mm": 10.0}},
                {"state": {"Designator": "H1", "Number": "2", "X_mm": 1.816, "Y_mm": 10.0}},
            ]},
        }]
    }), encoding="utf-8")

    b2b_map = tmp_path / "map.json"
    b2b_map.write_text(json.dumps({
        "stacking": {"mode": "top-to-bottom", "xy_tolerance_mm": 0.15, "mated_height_mm": None},
        "interfaces": [{"board_a": "Round", "board_b": "STM32", "connector_a": "H1", "connector_b": "H1", "pin_count": 2}],
    }), encoding="utf-8")

    out = tmp_path / "b2b"
    r = _run(
        HW_SCRIPTS / "netlist_parity.py",
        "board-to-board",
        "--map", b2b_map,
        "--netlist-a", net_a,
        "--netlist-b", net_b,
        "--pcb-a", pcb_a,
        "--pcb-b", pcb_b,
        "--out-dir", out,
    )
    assert r.returncode == 2
    rep = json.loads((out / "board-interface-parity.json").read_text(encoding="utf-8"))
    assert rep["summary"]["errors"] == 0
    mech_err_ids = {e["id"] for e in rep["mechanical_errors"]}
    mech_warn_ids = {w["id"] for w in rep["mechanical_warnings"]}
    assert "B2B-CONNECTOR-SIDE-CONFLICT-H1-H1" in mech_err_ids
    assert "B2B-PIN-XY-OFFSET-H1-H1" in mech_err_ids
    assert "B2B-Z-CLEARANCE-UNCONFIRMED" in mech_warn_ids


def test_technical_bom_merge_external_csv_and_jlceda_4178_keys(tmp_path: Path) -> None:
    snap = {
        "pages": [{
            "page": {"name": "P1", "uuid": "p1"},
            "schematicUuid": "s1",
            "primitives": {
                "components": [
                    {
                        "state": {
                            "PrimitiveId": "id1",
                            "Designator": "C1",
                            "Footprint": "C0805",
                            "Value": "",
                            "OtherProperty": {"Capacitance": "10uF", "Voltage Rating": "25V"},
                        }
                    },
                    {
                        "state": {
                            "PrimitiveId": "id2",
                            "Designator": "D1",
                            "Footprint": "SMB",
                            "Value": "SMBJ15A",
                            "OtherProperty": {"Reverse Stand-Off Voltage (Vrwm)": "15V", "Clamping Voltage": "24.4V"},
                        }
                    },
                ]
            },
        }]
    }
    snap_p = tmp_path / "sch.json"
    snap_p.write_text(json.dumps(snap), encoding="utf-8")
    ext_csv = tmp_path / "ext_bom.csv"
    ext_csv.write_text(
        "Designator,Value,Manufacturer Part,Supplier Part,Manufacturer\n"
        "C1,10uF,CL21A106KAYNNNE,C15850,SAMSUNG\n",
        encoding="utf-8",
    )
    out = tmp_path / "bom_out"
    r = _run(
        HW_SCRIPTS / "technical_bom.py",
        "seed", snap_p,
        "--format", "lceda",
        "--project", "P", "--board", "B", "--revision", "1", "--variant", "default",
        "--merge-bom", ext_csv,
        "--out-dir", out,
    )
    assert r.returncode == 0, r.stderr
    tb = json.loads((out / "technical-bom.json").read_text(encoding="utf-8"))
    by_ref = {p["ref"]: p for p in tb["parts"]}
    assert by_ref["C1"]["part_class"] == "capacitor"
    assert by_ref["C1"]["mpn"] == "CL21A106KAYNNNE"
    assert by_ref["C1"]["lcsc"] == "C15850"
    assert by_ref["D1"]["part_class"] == "tvs"
    assert any(w["issue"] == "filled-from-external-bom" and w["ref"] == "C1" for w in tb["inventory_warnings"])


def test_epru_extract_and_sanitize_kicad_project(tmp_path: Path) -> None:
    epro2 = tmp_path / "demo.epro2"
    epru_records = [
        ({"type": "DOCHEAD"}, {"uuid": "b1", "docType": "BOARD"}),
        ({"type": "META", "id": "m1"}, {"title": "RoundBoard", "zIndex": 1}),
        ({"type": "DOCHEAD"}, {"uuid": "s1", "docType": "SCH"}),
        ({"type": "META", "id": "m2"}, {"title": "RoundBoard_v1", "board": "b1"}),
        ({"type": "DOCHEAD"}, {"uuid": "pg1", "docType": "SCH_PAGE"}),
        ({"type": "META", "id": "m3"}, {"title": "P1", "schematic": "s1", "zIndex": 1}),
        ({"type": "COMPONENT", "id": "c_r1"}, {"x": 0, "y": 0}),
        ({"type": "ATTR", "id": "a1"}, {"parentId": "c_r1", "key": "Designator", "value": "R1"}),
        ({"type": "ATTR", "id": "a2"}, {"parentId": "c_r1", "key": "Device", "value": "dev_r1"}),
        ({"type": "ATTR", "id": "a3"}, {"parentId": "c_r1", "key": "Manufacturer Part", "value": ""}),
        ({"type": "DOCHEAD"}, {"uuid": "dev_r1", "docType": "DEVICE"}),
        ({"type": "META", "id": "m4"}, {"title": "RES_10K", "attributes": {"Manufacturer Part": "RC0603FR-0710KL", "Supplier Part": "C25804", "Value": "10k", "Footprint": "fp_r0603"}}),
        ({"type": "DOCHEAD"}, {"uuid": "fp_r0603", "docType": "FOOTPRINT"}),
        ({"type": "META", "id": "m5"}, {"title": "R0603"}),
        ({"type": "PAD", "id": "fp_p1"}, {"num": "1", "layerId": 1, "centerX": -30.0, "centerY": 0.0, "hole": {}, "defaultPad": {"padType": "RECT", "width": 30, "height": 35}}),
        ({"type": "PAD", "id": "fp_p2"}, {"num": "2", "layerId": 1, "centerX": 30.0, "centerY": 0.0, "hole": {}, "defaultPad": {"padType": "RECT", "width": 30, "height": 35}}),
        ({"type": "DOCHEAD"}, {"uuid": "pcb1", "docType": "PCB"}),
        ({"type": "META", "id": "m6"}, {"title": "PCB_Round", "board": "b1"}),
        ({"type": "LAYER", "id": '["LAYER",1]'}, {"layerName": "TopLayer", "layerType": "SIGNAL", "use": True}),
        ({"type": "LAYER", "id": '["LAYER",2]'}, {"layerName": "BottomLayer", "layerType": "SIGNAL", "use": True}),
        ({"type": "NET", "id": '["NET","AGND"]'}, {}),
        ({"type": "NET", "id": '["NET","DRV_NFAULT"]'}, {}),
        ({"type": "COMPONENT", "id": "pc_r1"}, {"layerId": 1, "x": 100.0, "y": 200.0, "angle": 0, "attrs": '{"FootprintName":"{\\"uuid\\":\\"fp_r0603\\",\\"name\\":\\"R0603\\"}"}' }),
        ({"type": "ATTR", "id": "pa1"}, {"parentId": "pc_r1", "key": "Designator", "value": "R1"}),
        ({"type": "PAD_NET", "id": '["PAD_NET","pc_r1","1","fp_p1"]'}, {"padNet": "AGND"}),
        ({"type": "PAD_NET", "id": '["PAD_NET","pc_r1","2","fp_p2"]'}, {"padNet": "DRV_NFAULT"}),
        ({"type": "LINE", "id": "ln1"}, {"netName": "DRV_nFAULT", "layerId": 1, "startX": 0, "startY": 0, "endX": 10, "endY": 0, "width": 6}),
    ]
    with ZipFile(epro2, "w") as zf:
        zf.writestr(
            "demo.epru",
            "\n".join(json.dumps(h) + "||" + json.dumps(b) + "|" for h, b in epru_records) + "\n",
        )

    ext_dir = tmp_path / "extracted"
    r_ext = _run(L2K_SCRIPTS / "epru_extract.py", epro2, "--board", "RoundBoard", "--out-dir", ext_dir)
    assert r_ext.returncode == 0, r_ext.stderr
    sch_snap = json.loads((ext_dir / "schematic.json").read_text(encoding="utf-8"))
    # Empty instance Manufacturer Part must NOT clobber DEVICE META Manufacturer Part!
    assert sch_snap["pages"][0]["primitives"]["components"][0]["state"]["ManufacturerId"] == "RC0603FR-0710KL"
    warns = json.loads((ext_dir / "native-cad-warnings.json").read_text(encoding="utf-8"))
    assert any(w["category"] == "net-case-collision" for w in warns["warnings"])

    # Now create a synthetic raw EasyEDA -> KiCad 10 project with 1um thru_hole, Short-Symbol, and case split
    raw_kdir = tmp_path / "raw_kicad"
    (raw_kdir / "demo.pretty").mkdir(parents=True)
    (raw_kdir / "demo.kicad_sch").write_text(
        """(kicad_sch
\t(version 20260306)
\t(lib_symbols
\t\t(symbol "lib:Short-Symbol-Auto"
\t\t\t(symbol "Short-Symbol-Auto_1_0"
\t\t\t\t(pin input line (at -2.54 0 0) (length 1.27) (name "Pin1") (number "1"))
\t\t\t\t(pin input line (at 2.54 0 180) (length 1.27) (name "Pin2") (number "2"))
\t\t\t)
\t\t)
\t\t(symbol "lib:RES"
\t\t\t(symbol "RES_1_0"
\t\t\t\t(pin passive line (at -2.54 0 0) (length 1.27) (name "1") (number "1"))
\t\t\t\t(pin passive line (at 2.54 0 180) (length 1.27) (name "2") (number "2"))
\t\t\t)
\t\t)
\t)
\t(wire (pts (xy 90 100) (xy 97.46 100)))
\t(wire (pts (xy 102.54 100) (xy 110 100)))
\t(label "PGND" (at 92 100 0))
\t(label "AGND" (at 108 100 0))
\t(label "DRV_nFAULT" (at 122.54 100 0))
\t(symbol
\t\t(lib_id "lib:Short-Symbol-Auto")
\t\t(at 100 100 0)
\t\t(uuid "11111111-2222-3333-4444-555555555555")
\t\t(property "Reference" "?" (at 100 100 0))
\t\t(property "Value" "" (at 100 100 0))
\t\t(property "Footprint" "lib:" (at 100 100 0))
\t)
\t(symbol
\t\t(lib_id "lib:RES")
\t\t(at 120 100 0)
\t\t(uuid "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
\t\t(property "Reference" "R1" (at 120 100 0))
\t\t(property "Value" "" (at 120 100 0))
\t\t(property "Footprint" "demo:R0603" (at 120 100 0))
\t)
)
""",
        encoding="utf-8",
    )
    (raw_kdir / "demo.kicad_pcb").write_text(
        """(kicad_pcb
\t(version 20260306)
\t(footprint "demo:R0603"
\t\t(layer "F.Cu")
\t\t(at 10 20 0)
\t\t(property "Reference" "R1" (at 0 0 0))
\t\t(property "Value" "" (at 0 0 0))
\t\t(pad "1" thru_hole rect
\t\t\t(at -0.8 0 0)
\t\t\t(size 0.8 0.9)
\t\t\t(drill 0.001)
\t\t\t(layers "*.Cu" "*.Mask")
\t\t\t(remove_unused_layers no)
\t\t\t(net "AGND")
\t\t)
\t\t(pad "2" thru_hole rect
\t\t\t(at 0.8 0 0)
\t\t\t(size 0.8 0.9)
\t\t\t(drill 0.001)
\t\t\t(layers "*.Cu" "*.Mask")
\t\t\t(remove_unused_layers no)
\t\t\t(net "DRV_nFAULT")
\t\t)
\t)
)
""",
        encoding="utf-8",
    )

    san_dir = tmp_path / "sanitized_kicad"
    r_san = _run(
        L2K_SCRIPTS / "sanitize_kicad_project.py",
        raw_kdir,
        "--out-dir", san_dir,
        "--epro2", epro2,
        "--board", "RoundBoard",
    )
    assert r_san.returncode == 0, r_san.stderr
    san_pcb = (san_dir / "demo.kicad_pcb").read_text(encoding="utf-8")
    san_sch = (san_dir / "demo.kicad_sch").read_text(encoding="utf-8")
    assert "(drill 0.001)" not in san_pcb
    assert '(pad "1" smd rect' in san_pcb
    assert "(attr smd)" in san_pcb
    assert '"DRV_NFAULT"' in san_pcb
    assert '"DRV_nFAULT"' not in san_sch
    assert '"PGND"' not in san_sch
    assert '(property "Reference" "?"' not in san_sch
    assert '(property "MPN" "RC0603FR-0710KL"' in san_sch


def test_kicad_edge_cuts_shunt_classification_and_gerber_via_dedup(tmp_path: Path) -> None:
    kicad_scripts = ROOT / "kicad" / "scripts"
    emc_scripts = ROOT / "emc" / "scripts"
    sys.path.insert(0, str(kicad_scripts))
    sys.path.insert(0, str(emc_scripts))

    from kicad_core.classify import classify_component  # type: ignore
    from pcb.presentation import compute_statistics  # type: ignore
    from emc_rules import check_missing_decoupling  # type: ignore
    from analyze_gerbers import analyze_gerbers  # type: ignore

    assert classify_component("U5", "", "10mΩ", footprint="demo:R1206") == "resistor"
    assert classify_component("U6", "", "WAFER-GH1.25-5PWB", footprint="demo:CONN-TH_5P") == "connector"
    assert classify_component("U1", "", "DRV8323RS", footprint="demo:VQFN-40") == "ic"

    stats = compute_statistics(
        footprints=[
            {"layer": "F.Cu", "type": "unspecified", "pads": [{"type": "smd"}]},
            {"layer": "B.Cu", "type": "unspecified", "pads": [{"type": "thru_hole"}]},
        ],
        tracks={"segments": [{"x1": 0, "y1": 0, "x2": 10, "y2": 0, "layer": "F.Cu"}], "total_count": 1},
        vias={"vias": [], "count": 0},
        zones=[{"layers": ["B.Cu"]}, {"layers": ["Edge.Cuts"]}],
        outline={"bounding_box": {"width": 48.0, "height": 48.0}},
        connectivity={"routing_complete": True},
        net_names={1: "GND"},
        layers=[{"name": "F.Cu"}, {"name": "B.Cu"}, {"name": "Edge.Cuts"}],
    )
    assert stats["copper_layers_used"] == 2
    assert "Edge.Cuts" not in stats["copper_layer_names"]
    assert stats["smd_count"] == 1
    assert stats["tht_count"] == 1

    dc_findings = check_missing_decoupling({
        "footprints": [
            {"reference": "U5", "value": "10mΩ", "footprint": "demo:R1206", "pad_count": 2},
            {"reference": "U6", "value": "WAFER", "footprint": "demo:CONN-TH_5P", "pad_count": 5},
            {"reference": "U1", "value": "DRV8323RS", "footprint": "demo:VQFN-40", "pad_count": 41},
        ],
        "decoupling_placement": [],
    })
    dc_refs = {c for f in dc_findings for c in f["components"]}
    assert "U5" not in dc_refs
    assert "U6" not in dc_refs
    assert "U1" in dc_refs

    gdir = tmp_path / "gerbers"
    gdir.mkdir()
    (gdir / "Drill_PTH_Through.DRL").write_text(
        "M48\nMETRIC,LZ\nT1C0.300\nT2C1.000\n%\nT1\nX10.000Y20.000\nX15.000Y25.000\nT2\nX30.000Y40.000\nM30\n",
        encoding="utf-8",
    )
    (gdir / "Drill_PTH_Through_Via.DRL").write_text(
        "M48\nMETRIC,LZ\nT1C0.300\n%\nT1\nX10.000Y20.000\nX15.000Y25.000\nM30\n",
        encoding="utf-8",
    )
    grep = analyze_gerbers(str(gdir))
    assert grep["statistics"]["total_holes"] == 3
    via_drl = next(d for d in grep["drills"] if d["filename"] == "Drill_PTH_Through_Via.DRL")
    assert via_drl["duplicate_subset_of"] == "Drill_PTH_Through.DRL"


def test_render_word_report_modern_and_simhei(tmp_path: Path) -> None:
    import zipfile

    spec_path = tmp_path / "spec.json"
    spec = {
        "title": "Demo Hardware Review Report",
        "subtitle": "Board: MainBoard | Date: 2026-12-04",
        "header": "Demo Review | 2026-12-04",
        "blocks": [
            {"type": "heading", "level": 1, "text": "1  Summary"},
            {"type": "paragraph", "lead": "Decision: ", "text": "NO-GO pending SCH-01."},
            {"type": "bullet", "lead": "SCH-01: ", "text": "Fix crystal load caps."},
            {
                "type": "table",
                "headers": ["ID", "Severity", "Action"],
                "rows": [["SCH-01", "Critical", "Replace C1/C2 with 15 pF C0G"]],
                "col_ratios": [1, 1, 3],
                "aligns": ["center", "center", "left"],
            },
        ],
    }
    spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")

    for preset, expect_cjk, expect_latin in [
        ("modern", "Microsoft YaHei", "Segoe UI"),
        ("simhei", "SimHei", "SimHei"),
    ]:
        out_docx = tmp_path / f"report_{preset}.docx"
        res = _run(
            HW_SCRIPTS / "render_word_report.py",
            "--spec", spec_path,
            "--out", out_docx,
            "--font-preset", preset,
        )
        assert res.returncode == 0, res.stderr
        assert out_docx.exists() and out_docx.stat().st_size > 1000
        with zipfile.ZipFile(out_docx, "r") as zf:
            names = set(zf.namelist())
            assert {"word/document.xml", "word/styles.xml", "word/header1.xml", "word/footer1.xml"} <= names
            doc_xml = zf.read("word/document.xml").decode("utf-8")
            assert f'w:eastAsia="{expect_cjk}"' in doc_xml
            assert f'w:ascii="{expect_latin}"' in doc_xml
            assert "SCH-01" in doc_xml



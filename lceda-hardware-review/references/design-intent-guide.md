# Design intent guide

Read this reference only when creating or updating `design-intent.yaml`, mapping a BLDC design, or explaining rule behavior.

## Minimum useful BLDC intent

Record these facts when known:

- bus nominal, maximum, and transient voltage;
- continuous and peak phase current;
- PWM frequency and control method;
- layer count, copper weight, and stackup;
- DC input and motor connectors;
- high/low-side MOSFETs for phases U/V/W;
- gate drivers and gate resistors;
- high-frequency and bulk DC-link capacitors;
- bootstrap capacitors/diodes;
- current shunts and sense amplifiers;
- MCU, crystal, transceivers, and connector-side protection;
- VBUS, phase switching, gate-drive, current-sense, analog, communication, and ground networks.

Unknown values remain `null` or empty. Never invent a designator, network, threshold, current, voltage, or stackup.

## Schematic assertions

Supported types:

- `net_exists`: the named network must exist.
- `net_contains`: the network must contain every listed reference.
- `pin_on_net`: a Protel2 pin token such as `U1-3` must be on a network.
- `forbid_pin_on_net`: the pin token must not be on a network.
- `no_single_pin_nets`: report one-pin networks except `ignore_nets`.
- `component_present` / `component_absent`: require or forbid a designator.

Start with connectivity invariants that would make the design unsafe or nonfunctional if violated. Examples include driver supplies, bootstrap pins, shunt polarity, connector power pins, and protection paths. Keep reference-design recommendations separate from hard connectivity requirements.

## PCB rules

### Placement

`max_distance` measures component-centre distance. Use it for local relationships such as:

- high-frequency DC-link capacitor to half bridge;
- gate driver/resistor to MOSFET;
- bootstrap capacitor to driver;
- decoupling capacitor to IC;
- TVS/filter to connector.

`group_bbox` measures the component-centre bounding box. It is useful as a conservative loop-area proxy for the DC-link/half-bridge/shunt commutation loop. It is not the electrical loop area and must be checked against the render and actual copper path.

### Network metrics

`net_rules` supports `min_width_mm`, `max_total_length_mm`, and `max_vias`. Length includes both straight `LINE` and `ARC` centerlines (copper pours/regions are not summed). Use current, copper weight, allowable temperature rise, via construction, and manufacturing limits when selecting thresholds.

### Separation

`separation_rules` compares `LINE` and discretized `ARC` track geometry between aggressor and victim networks using **copper edge-to-edge clearance** (`centerline_distance - (width_A + width_B) / 2`, clamped at 0), after normalizing physical layer IDs and names via `board.layers` (so `1` and `TopLayer` resolve to the same physical layer): same-layer (or unspecified-layer) violations emit `PCB-SEPARATION-<id>` at the rule severity, while known different-layer crossings emit a heuristic `warning` `PCB-CROSS-LAYER-PROJECTION-<id>` instead of false-flagging a 0 mm short. Typical aggressors are phase switching nodes and gate-drive nets; typical victims are shunt Kelvin traces, amplifier inputs, crystal nets, ADC references, and communication pairs. The result omits pours, pads, 3D fields, and reference-plane discontinuities.

### Rule validation and waivers

Every enabled rule must specify a valid `type` and required fields; typos or missing parameters emit `*-RULE-INVALID-<id>` errors instead of passing silently. Waivers must specify a non-empty `reason`; when `expires_revision` is set, it is checked against `project.revision` (for example `expires_revision: "B"` expires once the project reaches revision `"B"` or `"C"`), and invalid or expired waivers emit `WAIVER-INVALID-<id>` warnings.

### Electrical rails

For non-BLDC boards or component stress screening, declare `electrical.rails` (`net`, `nominal_v`, `minimum_v`, `maximum_v`, `transient_maximum_v`, `continuous_a`) so `hardware-review/scripts/rail_stress_check.py` can cross-check `technical-bom.json` ratings against actual net voltages.

### Symmetry

`symmetry_rules` with `type: net_length` compares straight-line route lengths. It is a consistency indicator, not a requirement that three power phases be electrically length-matched.

## Severity

- `critical`: likely unsafe, nonfunctional, or high EMC/power-loop risk.
- `error`: violates an explicit design rule or required invariant.
- `warning`: credible concern requiring engineering judgment.
- `info`: missing coverage or a useful observation.

Use `review_policy.fail_on` to choose blocking severities. A waiver must retain the issue ID, justification, approver, and revision scope.

## Evidence classes

- `confirmed`: API data, netlist, DRC, or a configured rule directly proves the claim.
- `heuristic risk`: geometry or visual evidence suggests risk but does not prove failure.
- `requires measurement`: needs scope, near-field probe, LISN, thermal, current, or EMC-lab evidence.

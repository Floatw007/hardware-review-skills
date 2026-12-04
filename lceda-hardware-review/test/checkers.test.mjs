import test from 'node:test';
import assert from 'node:assert/strict';
import { parseProtel2, runSchematicReview } from '../src/check-schematic.mjs';
import { runPcbReview } from '../src/check-bldc-layout.mjs';
import { arcGeometry, compareRevisions } from '../src/common.mjs';

const primitive = (state) => ({ state });

test('Protel2 parser extracts nets and pins', () => {
  const nets = parseProtel2(`
(
 VBUS
 J1-1 CONNECTOR-1 Passive
 C1-1 CAP-1 Passive
)
(
 GND
 J1-2 CONNECTOR-2 Passive
 C1-2 CAP-2 Passive
)
`);
  assert.deepEqual([...nets.get('VBUS')], ['J1-1', 'C1-1']);
  assert.equal(nets.size, 2);
});

test('Protel2 parser ignores component brackets containing ] or parens and preserves net names with parens', () => {
  const nets = parseProtel2(`
[
DESIGNATOR
U1
FOOTPRINT
QFN-32[4x4]
VALUE
DRV8301(GateDriver)
(
FAKE_NET_FROM_COMPONENT
U99-1
)
]
(
VCC(3V3)
U1-1
C1-1
)
(
GND
U1-4
C1-2
)
`);
  assert.deepEqual([...nets.keys()], ['VCC(3V3)', 'GND']);
  assert.deepEqual([...nets.get('VCC(3V3)')], ['U1-1', 'C1-1']);
  assert.deepEqual([...nets.get('GND')], ['U1-4', 'C1-2']);
});

test('schematic review catches missing required net member', () => {
  const intent = {
    schema_version: 1,
    components: { roles: { dc_input_connector: ['J1'], dc_link_hf_capacitors: ['C1'] } },
    schematic: {
      required_component_fields: { designator: true },
      assertions: [{ id: 'vbus-members', enabled: true, type: 'net_contains', net: 'VBUS', refs: ['J1', 'C1', 'Q1'], severity: 'error' }]
    },
    review_policy: { fail_on: ['critical', 'error'] },
    waivers: []
  };
  const snapshot = {
    pages: [{
      page: { name: 'P1' },
      primitives: { components: [primitive({ Designator: 'J1' }), primitive({ Designator: 'C1' })] },
      drc: { passed: true, violations: [] },
      renderPath: 'P1.png'
    }]
  };
  const result = runSchematicReview(intent, snapshot, '(\nVBUS\nJ1-1 X\nC1-1 X\n)');
  assert.equal(result.passed, false);
  assert(result.issues.some((issue) => issue.id === 'SCH-ASSERT-vbus-members'));
});

test('schematic review handles multi-unit parts, catches non-transitive/cross-board conflicts, and deduplicates DRC', () => {
  const intent = {
    schema_version: 1,
    components: { roles: { mcu: ['U2'] } },
    schematic: {
      required_component_fields: {
        designator: true,
        value: true,
        footprint: true,
        manufacturer_part: true,
        supplier_part: true
      },
      assertions: [{ id: 'net', enabled: true, type: 'net_exists', net: 'N' }]
    },
    review_policy: { fail_on: ['critical', 'error'] },
    waivers: []
  };
  const snapshot = {
    pages: [
      {
        page: { name: 'P1', uuid: 'p1' },
        schematicUuid: 'sch_1',
        primitives: {
          components: [
            primitive({ Designator: 'U2', SubPartName: 'U2.1', ManufacturerId: 'LM358DR', SupplierId: 'C7950', Footprint: { name: 'SOIC-8' }, OtherProperty: { Value: 'LM358' } }),
            primitive({ Designator: 'U2', SubPartName: 'U2.2', ManufacturerId: 'LM358DR', SupplierId: 'C7950', Footprint: { name: 'SOIC-8' }, OtherProperty: { Value: 'LM358' } })
          ]
        },
        drc: { passed: true, violations: [] },
        renderPath: 'P1.png'
      },
      {
        page: { name: 'P2', uuid: 'p2' },
        schematicUuid: 'sch_1',
        primitives: { components: [] },
        drc: { sharedWithPage: 'p1', passed: true, violations: [] },
        renderPath: 'P2.png'
      }
    ]
  };
  const result = runSchematicReview(intent, snapshot, '(\nN\nU2-1\nU2-2\n)');
  assert.equal(result.passed, true);
  assert.equal(result.coverage.component_count, 1);
  assert.equal(result.issues.length, 0);

  // Conflicting MPNs when unit[0] has blank MPN must fail with SCH-DUPLICATE
  const conflictSnap = {
    pages: [{
      page: { name: 'P1' },
      schematicUuid: 'sch_1',
      drc: { passed: true, violations: [] },
      primitives: {
        components: [
          primitive({ Designator: 'U1', SubPartName: 'U1.1', ManufacturerId: '' }),
          primitive({ Designator: 'U1', SubPartName: 'U1.2', ManufacturerId: 'LM358' }),
          primitive({ Designator: 'U1', SubPartName: 'U1.3', ManufacturerId: 'STM32G431' })
        ]
      }
    }]
  };
  const conflictRes = runSchematicReview({ schema_version: 1, components: { roles: {} }, schematic: { assertions: [] }, waivers: [] }, conflictSnap, '(\nN\nU1-1\n)');
  assert.equal(conflictRes.passed, false);
  assert(conflictRes.issues.some((i) => i.id === 'SCH-DUPLICATE-U1'));

  // Same designator across two different schematics must fail with SCH-DUPLICATE
  const crossBoardSnap = {
    pages: [
      { page: { name: 'A' }, schematicUuid: 'sch_a', drc: { passed: true, violations: [] }, primitives: { components: [primitive({ Designator: 'U9', SubPartName: 'U9.1' })] } },
      { page: { name: 'B' }, schematicUuid: 'sch_b', drc: { passed: true, violations: [] }, primitives: { components: [primitive({ Designator: 'U9', SubPartName: 'U9.2' })] } }
    ]
  };
  const crossRes = runSchematicReview({ schema_version: 1, components: { roles: {} }, schematic: { assertions: [] }, waivers: [] }, crossBoardSnap, '(\nN\nU9-1\n)');
  assert.equal(crossRes.passed, false);
  assert(crossRes.issues.some((i) => i.id === 'SCH-DUPLICATE-U9'));
});

test('PCB review catches placement, width, via, separation, symmetry and DRC issues', () => {
  const intent = {
    schema_version: 1,
    components: { roles: { dc_link_hf_capacitors: ['C1'], phase_u_mosfets: ['Q1', 'Q2'] } },
    pcb: {
      placement_rules: [
        { id: 'cap-distance', enabled: true, type: 'max_distance', from: 'C1', to: ['Q1'], max_mm: 2, severity: 'critical' },
        { id: 'loop-box', enabled: true, type: 'group_bbox', refs: ['C1', 'Q1', 'Q2'], max_area_mm2: 10, severity: 'error' }
      ],
      net_rules: [{ id: 'phase-rule', enabled: true, nets: ['PHASE_U'], min_width_mm: 1, max_vias: 0, severity: 'error' }],
      separation_rules: [{ id: 'switch-sense', enabled: true, aggressor_nets: ['PHASE_U'], victim_nets: ['IA_P'], min_mm: 1, severity: 'critical' }],
      symmetry_rules: [{ id: 'three-phase', enabled: true, type: 'net_length', nets: ['PHASE_U', 'PHASE_V', 'PHASE_W'], max_deviation_percent: 10, severity: 'warning' }]
    },
    review_policy: { fail_on: ['critical', 'error'], include_drc_violations: true, require_visual_review: true },
    waivers: []
  };
  const snapshot = {
    boards: [{
      pcb: { name: 'Main' },
      renderPath: 'Main.png',
      drc: { passed: false, violations: [{ rule: 'clearance' }] },
      primitives: {
        components: [
          primitive({ Designator: 'C1', PrimitiveId: 'c1', X: 0, Y: 0 }),
          primitive({ Designator: 'Q1', PrimitiveId: 'q1', X: 200, Y: 0 }),
          primitive({ Designator: 'Q2', PrimitiveId: 'q2', X: 200, Y: 200 })
        ],
        lines: [
          primitive({ Net: 'PHASE_U', StartX: 0, StartY: 0, EndX: 100, EndY: 0, LineWidth: 20 }),
          primitive({ Net: 'PHASE_V', StartX: 0, StartY: 100, EndX: 20, EndY: 100, LineWidth: 60 }),
          primitive({ Net: 'PHASE_W', StartX: 0, StartY: 200, EndX: 20, EndY: 200, LineWidth: 60 }),
          primitive({ Net: 'IA_P', StartX: 0, StartY: 10, EndX: 100, EndY: 10, LineWidth: 8 })
        ],
        vias: [primitive({ Net: 'PHASE_U', X: 50, Y: 0 })]
      },
      componentPads: {}
    }]
  };
  const result = runPcbReview(intent, snapshot);
  const ids = new Set(result.issues.map((issue) => issue.id));
  assert.equal(result.passed, false);
  assert(ids.has('PCB-DRC-FAILED'));
  assert(ids.has('PCB-PLACE-cap-distance-Q1'));
  assert(ids.has('PCB-PLACE-loop-box'));
  assert(ids.has('PCB-NET-phase-rule-PHASE_U-MIN-WIDTH'));
  assert(ids.has('PCB-NET-phase-rule-PHASE_U-MAX-VIAS'));
  assert(ids.has('PCB-SEPARATION-switch-sense'));
  assert(ids.has('PCB-SYMMETRY-three-phase'));
});

test('PCB review separates cross-layer projection, normalizes layer ID vs name, subtracts half-widths, and handles 180deg arcs', () => {
  const intent = {
    schema_version: 1,
    components: { roles: {} },
    pcb: {
      net_rules: [{ id: 'arc-len', enabled: true, nets: ['PHASE_U'], max_total_length_mm: 20, severity: 'error' }],
      separation_rules: [{ id: 'sw-sense', enabled: true, aggressor_nets: ['PHASE_U'], victim_nets: ['IA_P'], min_mm: 1, severity: 'critical' }]
    },
    review_policy: { fail_on: ['critical', 'error'], require_visual_review: false },
    waivers: []
  };
  const snapshot = {
    boards: [{
      pcb: { name: 'B' },
      layers: [{ id: 1, name: 'TopLayer' }, { id: 2, name: 'BottomLayer' }],
      drc: { passed: true, violations: [] },
      componentPads: {},
      primitives: {
        components: [],
        lines: [
          primitive({ Net: 'PHASE_U', Layer: 1, StartX: 0, StartY: 0, EndX: 400, EndY: 0, LineWidth: 40 }),
          primitive({ Net: 'IA_P', Layer: 2, StartX: 200, StartY: -200, EndX: 200, EndY: 200, LineWidth: 8 })
        ],
        arcs: [
          primitive({ Net: 'PHASE_U', Layer: 1, StartX: 400, StartY: 0, EndX: 900, EndY: 500, ArcAngle: 90, LineWidth: 40 })
        ],
        vias: []
      }
    }]
  };
  const result = runPcbReview(intent, snapshot);
  const ids = new Set(result.issues.map((issue) => issue.id));
  assert(!ids.has('PCB-SEPARATION-sw-sense'));
  assert(ids.has('PCB-CROSS-LAYER-PROJECTION-sw-sense'));
  assert(ids.has('PCB-NET-arc-len-PHASE_U-MAX-LENGTH'));

  // Layer 1 vs "TopLayer" + wide trace edge-to-edge clearance:
  // Centerline = 63 mil (1.600 mm >= 1.5 mm), widths = 78.74 mil (2.0 mm) + 7.874 mil (0.2 mm) -> copper gap = 0.500 mm < 1.5 mm!
  const samePhysicalSnap = {
    boards: [{
      pcb: { name: 'B2' },
      layers: [{ id: 1, name: 'TopLayer' }],
      drc: { passed: true, violations: [] },
      componentPads: {},
      primitives: {
        components: [],
        vias: [],
        lines: [
          primitive({ Net: 'PHASE_U', Layer: 1, StartX: 0, StartY: 0, EndX: 200, EndY: 0, LineWidth: 78.74 }),
          primitive({ Net: 'IA_P', Layer: 'TopLayer', StartX: 0, StartY: 63, EndX: 200, EndY: 63, LineWidth: 7.874 })
        ]
      }
    }]
  };
  const sepIntent = {
    schema_version: 1,
    components: { roles: {} },
    pcb: { separation_rules: [{ id: 'edge-gap', enabled: true, aggressor_nets: ['PHASE_U'], victim_nets: ['IA_P'], min_mm: 1.5, severity: 'critical' }] },
    review_policy: { require_visual_review: false },
    waivers: []
  };
  const sameRes = runPcbReview(sepIntent, samePhysicalSnap);
  assert.equal(sameRes.passed, false);
  const sepIssue = sameRes.issues.find((i) => i.id === 'PCB-SEPARATION-edge-gap');
  assert(sepIssue);
  assert(Math.abs(sepIssue.details.distance_mm - 0.5) < 0.02);
  assert(Math.abs(sepIssue.details.center_distance_mm - 1.6) < 0.02);

  // 180-deg semicircle arc length (diameter 100 mil -> R=50, arc = 50*pi)
  const half = arcGeometry({ StartX: 0, StartY: 0, EndX: 100, EndY: 0, ArcAngle: 180 });
  assert(Math.abs(half.lengthMil - 50 * Math.PI) < 0.01);
});

test('unknown rule types emit invalid-rule errors instead of passing silently', () => {
  const intent = {
    schema_version: 1,
    project: { revision: 'A' },
    components: { roles: {} },
    pcb: { placement_rules: [{ id: 'bad', enabled: true, type: 'max_distanse', from: 'C1', to: ['Q1'], max_mm: 5 }] },
    review_policy: { require_visual_review: false },
    waivers: []
  };
  const snapshot = { boards: [{ pcb: { name: 'B' }, drc: { passed: true, violations: [] }, componentPads: {}, primitives: { components: [], lines: [], vias: [] } }] };
  const result = runPcbReview(intent, snapshot);
  assert.equal(result.passed, false);
  assert(result.issues.some((i) => i.id === 'PCB-RULE-INVALID-bad'));
});

test('waiver honors active revision and rejects expired revision', () => {
  const baseIntent = {
    schema_version: 1,
    project: { revision: 'A' },
    components: { roles: {} },
    pcb: { placement_rules: [], net_rules: [{ id: 'x', enabled: true, nets: ['N'], max_vias: 0, severity: 'critical' }], separation_rules: [], symmetry_rules: [] },
    review_policy: { fail_on: ['critical', 'error'], require_visual_review: false },
    waivers: [{ issue_id: 'PCB-NET-x-N-MAX-VIAS', reason: 'tested', expires_revision: 'B' }]
  };
  const snapshot = { boards: [{ pcb: { name: 'B' }, drc: { passed: true, violations: [] }, primitives: { components: [], lines: [primitive({ Net: 'N', StartX: 0, StartY: 0, EndX: 1, EndY: 0, LineWidth: 10 })], vias: [primitive({ Net: 'N' })] }, componentPads: {} }] };

  const active = runPcbReview(baseIntent, snapshot);
  assert.equal(active.passed, true);
  assert.equal(active.issues.find((i) => i.id === 'PCB-NET-x-N-MAX-VIAS').waived, true);

  const expiredIntent = { ...baseIntent, project: { revision: 'C' } };
  const expired = runPcbReview(expiredIntent, snapshot);
  assert.equal(expired.passed, false);
  assert.equal(expired.issues.find((i) => i.id === 'PCB-NET-x-N-MAX-VIAS').waived, false);
  assert(expired.issues.some((i) => i.id === 'WAIVER-INVALID-PCB-NET-x-N-MAX-VIAS'));

  assert.equal(compareRevisions('v1.2', 'v1.10'), -1);
  assert.equal(compareRevisions('R5', 'R5'), 0);
  assert.equal(compareRevisions('A', 'v1.0'), null);
});

test('PCB review blocks wrong-board design-intent.yaml layer count and >50% missing role designators', () => {
  const wrongIntent = {
    schema_version: 1,
    board: { layer_count: 4 },
    components: {
      roles: {
        mcu: 'U10',
        can_transceiver: 'U11',
        buck_ic: 'U12',
        main_connector: 'H1'
      }
    },
    pcb: { placement_rules: [], net_rules: [], separation_rules: [], symmetry_rules: [] },
    review_policy: { fail_on: ['critical', 'error'], require_visual_review: false },
    waivers: []
  };
  const twoLayerRoundSnap = {
    boards: [{
      pcb: { name: 'RoundBoard' },
      layers: [
        { id: 1, name: 'TopLayer', type: 'SIGNAL', use: true },
        { id: 2, name: 'BottomLayer', type: 'SIGNAL', use: true }
      ],
      drc: { passed: true, violations: [] },
      componentPads: {},
      primitives: {
        components: [
          primitive({ Designator: 'H1', X: 0, Y: 0 }),
          primitive({ Designator: 'U1', X: 100, Y: 100 })
        ],
        lines: [],
        vias: []
      }
    }]
  };
  const res = runPcbReview(wrongIntent, twoLayerRoundSnap);
  assert.equal(res.passed, false);
  const ids = new Set(res.issues.map((i) => i.id));
  assert(ids.has('PCB-INTENT-LAYER-MISMATCH'));
  assert(ids.has('PCB-INTENT-BOARD-MISMATCH'));
});

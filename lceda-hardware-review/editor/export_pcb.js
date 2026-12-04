// Read-only PCB exporter for lceda-pro invoke.
// It opens PCB documents and changes the viewport for rendering, but never mutates design data.
const options = __CLI__.args || {};
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function scalarize(value, depth = 0, seen = new WeakSet()) {
  if (value === null || value === undefined) return value;
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return value;
  if (typeof value === 'bigint') return String(value);
  if (typeof value === 'function') return undefined;
  if (depth > 6) return '[max-depth]';
  if (typeof value === 'object') {
    if (seen.has(value)) return '[circular]';
    seen.add(value);
  }
  if (Array.isArray(value)) return value.map((item) => scalarize(item, depth + 1, seen));
  const out = {};
  for (const key of Object.keys(value)) {
    try {
      const converted = scalarize(value[key], depth + 1, seen);
      if (converted !== undefined) out[key] = converted;
    } catch (error) {
      out[key] = `[read-error: ${String(error)}]`;
    }
  }
  return out;
}

function stateMethods(object) {
  const names = new Set();
  let proto = object;
  for (let level = 0; proto && level < 5; level += 1, proto = Object.getPrototypeOf(proto)) {
    for (const name of Object.getOwnPropertyNames(proto)) {
      if (name.startsWith('getState_') && typeof object[name] === 'function') names.add(name);
    }
  }
  return [...names].sort();
}

function snapshotPrimitive(object, type) {
  const state = {};
  const errors = {};
  for (const method of stateMethods(object)) {
    const key = method.slice('getState_'.length);
    try {
      state[key] = scalarize(object[method]());
    } catch (error) {
      errors[key] = String(error);
    }
  }
  return {
    type,
    state,
    enumerable: scalarize(object),
    stateErrors: Object.keys(errors).length ? errors : undefined
  };
}

async function collect(api, type) {
  if (!api || typeof api.getAll !== 'function') return { items: [], unsupported: true };
  try {
    const values = await api.getAll();
    return { items: (values || []).map((value) => snapshotPrimitive(value, type)) };
  } catch (error) {
    return { items: [], error: String(error) };
  }
}

async function blobToBase64(blob) {
  if (!blob) return undefined;
  return await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

const project = await eda.dmt_Project.getCurrentProjectInfo();
const allPcbs = await eda.dmt_Pcb.getAllPcbsInfo();

let allBoards = [];
try {
  if (eda.dmt_Board?.getAllBoardsInfo) allBoards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
} catch {
  allBoards = [];
}

const requestedBoard = String(options.boardName || '').trim().toLowerCase();
const requestedPcbUuid = String(options.pcbUuid || '').trim().toLowerCase();
const requestedDoc = String(options.documentName || '').trim().toLowerCase();

let matchedBoard = null;
let targetPcbUuid = requestedPcbUuid;

if (requestedBoard) {
  matchedBoard = allBoards.find(
    (b) => String(b?.name || '').trim().toLowerCase() === requestedBoard || String(b?.uuid || '').trim().toLowerCase() === requestedBoard
  );
  if (!matchedBoard) {
    const available = allBoards.map((b) => b?.name || b?.uuid).filter(Boolean).join(', ');
    throw new Error(`No board matches '${options.boardName}'. Available boards: ${available || '(none)'}`);
  }
  targetPcbUuid = String(matchedBoard?.pcb?.uuid || '').trim().toLowerCase();
  if (!targetPcbUuid) {
    throw new Error(`Board '${matchedBoard.name || options.boardName}' has no associated PCB UUID`);
  }
} else if (!requestedPcbUuid && !requestedDoc && (allPcbs.length > 1 || allBoards.length > 1)) {
  const availableBoards = allBoards.map((b) => b?.name || b?.uuid).filter(Boolean).join(', ');
  const availablePcbs = allPcbs.map((p) => p?.name || p?.uuid).filter(Boolean).join(', ');
  throw new Error(`Multi-board/multi-PCB project detected (boards: ${availableBoards || '(unknown)'}; pcbs: ${availablePcbs}). Specify -Board <name> or -PcbName.`);
}

let pcbs = allPcbs || [];
if (targetPcbUuid) {
  pcbs = pcbs.filter((pcb) => String(pcb.uuid || '').toLowerCase() === targetPcbUuid);
} else if (requestedDoc) {
  pcbs = pcbs.filter((pcb) => String(pcb.name || '').toLowerCase() === requestedDoc || String(pcb.uuid || '').toLowerCase() === requestedDoc);
} else {
  pcbs = pcbs.slice(0, 1);
}

if (!pcbs.length) throw new Error(requestedDoc || requestedBoard ? `No PCB matches: ${options.boardName || options.documentName}` : 'No PCB documents found');

const outputBoards = [];
for (const pcb of pcbs) {
  const tabId = await eda.dmt_EditorControl.openDocument(pcb.uuid);
  await wait(Number(options.openDelayMs || 1500));
  await eda.dmt_EditorControl.zoomToAllPrimitives(tabId);
  await wait(Number(options.renderDelayMs || 800));

  let layers = [];
  try {
    if (eda.pcb_Layer?.getAllLayers) layers = scalarize((await eda.pcb_Layer.getAllLayers()) || []);
  } catch (error) {
    layers = { error: String(error) };
  }

  const collections = await Promise.all([
    collect(eda.pcb_PrimitiveComponent, 'component'),
    collect(eda.pcb_PrimitivePad, 'pad'),
    collect(eda.pcb_PrimitiveLine, 'line'),
    collect(eda.pcb_PrimitiveArc, 'arc'),
    collect(eda.pcb_PrimitivePolyline, 'polyline'),
    collect(eda.pcb_PrimitiveVia, 'via'),
    collect(eda.pcb_PrimitivePour, 'pour'),
    collect(eda.pcb_PrimitivePoured, 'poured'),
    collect(eda.pcb_PrimitiveRegion, 'region'),
    collect(eda.pcb_PrimitiveString, 'string'),
    collect(eda.pcb_PrimitiveAttribute, 'attribute')
  ]);
  const [components, pads, lines, arcs, polylines, vias, pours, poured, regions, strings, attributes] = collections;

  const componentPads = {};
  if (eda.pcb_PrimitiveComponent?.getAllPinsByPrimitiveId) {
    for (const component of components.items) {
      const primitiveId = component.state.PrimitiveId || component.state.primitiveId;
      if (!primitiveId) continue;
      try {
        const values = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(primitiveId);
        componentPads[primitiveId] = (values || []).map((value) => snapshotPrimitive(value, 'component-pad'));
      } catch (error) {
        componentPads[primitiveId] = { error: String(error) };
      }
    }
  }

  let nets = [];
  const netLengths = {};
  try {
    nets = await eda.pcb_Net.getAllNetsName();
    if (typeof eda.pcb_Net.getNetLength === 'function') {
      for (const net of nets) {
        try {
          netLengths[net] = scalarize(await eda.pcb_Net.getNetLength(net));
        } catch (error) {
          netLengths[net] = { error: String(error) };
        }
      }
    }
  } catch (error) {
    nets = { error: String(error) };
  }

  let drc;
  try {
    const violations = await eda.pcb_Drc.check(true, false, true);
    const passed = await eda.pcb_Drc.check(true, false, false);
    drc = { passed, violations: scalarize(violations || []) };
  } catch (error) {
    drc = { error: String(error) };
  }

  let render;
  try {
    const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
    render = blob ? { mimeType: blob.type || 'image/png', size: blob.size, base64: await blobToBase64(blob) } : { error: 'No render returned' };
  } catch (error) {
    render = { error: String(error) };
  }

  outputBoards.push({
    pcb: scalarize(pcb),
    tabId,
    layers,
    primitives: {
      components: components.items,
      pads: pads.items,
      lines: lines.items,
      arcs: arcs.items,
      polylines: polylines.items,
      vias: vias.items,
      pours: pours.items,
      poured: poured.items,
      regions: regions.items,
      strings: strings.items,
      attributes: attributes.items
    },
    collectionStatus: Object.fromEntries(Object.entries({ components, pads, lines, arcs, polylines, vias, pours, poured, regions, strings, attributes }).map(([key, value]) => [key, {
      count: value.items?.length || 0,
      error: value.error,
      unsupported: value.unsupported
    }])),
    componentPads,
    nets: scalarize(nets),
    netLengths,
    drc,
    render
  });
}

return {
  schemaVersion: 1,
  kind: 'lceda-pcb-snapshot',
  readOnly: true,
  generatedAt: new Date().toISOString(),
  editorVersion: eda.sys_Environment?.getEditorCurrentVersion?.(),
  coordinateUnit: 'mil',
  project: scalarize(project),
  board: matchedBoard ? scalarize(matchedBoard) : undefined,
  boardList: scalarize(allBoards),
  boards: outputBoards
};

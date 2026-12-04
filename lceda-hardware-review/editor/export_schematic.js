// Read-only schematic exporter for lceda-pro invoke.
// It opens pages and changes the viewport for rendering, but never calls create/modify/delete/save.
const options = __CLI__.args || {};

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function scalarize(value, depth = 0, seen = new WeakSet()) {
  if (value === null || value === undefined) return value;
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return value;
  if (typeof value === 'bigint') return String(value);
  if (typeof value === 'function') return undefined;
  if (depth > 5) return '[max-depth]';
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

function safeName(value) {
  return String(value || 'schematic').replace(/[^a-zA-Z0-9._-]+/g, '_');
}

const project = await eda.dmt_Project.getCurrentProjectInfo();
const allPages = await eda.dmt_Schematic.getAllSchematicPagesInfo();

let allBoards = [];
try {
  if (eda.dmt_Board?.getAllBoardsInfo) allBoards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
} catch {
  allBoards = [];
}

let allSchematics = [];
try {
  if (eda.dmt_Schematic?.getAllSchematicsInfo) allSchematics = (await eda.dmt_Schematic.getAllSchematicsInfo()) || [];
} catch {
  allSchematics = [];
}

const pageToSchematic = new Map();
for (const sch of allSchematics) {
  const schPages = Array.isArray(sch?.page) ? sch.page : Array.isArray(sch?.pages) ? sch.pages : [];
  for (const p of schPages) {
    if (p?.uuid) pageToSchematic.set(String(p.uuid).toLowerCase(), sch);
  }
}

const requestedBoard = String(options.boardName || '').trim().toLowerCase();
const requestedSchUuid = String(options.schematicUuid || '').trim().toLowerCase();
const requestedPage = String(options.documentName || '').trim().toLowerCase();

let matchedBoard = null;
let targetSchematicUuid = requestedSchUuid;

if (requestedBoard) {
  matchedBoard = allBoards.find(
    (b) => String(b?.name || '').trim().toLowerCase() === requestedBoard || String(b?.uuid || '').trim().toLowerCase() === requestedBoard
  );
  if (!matchedBoard) {
    const available = allBoards.map((b) => b?.name || b?.uuid).filter(Boolean).join(', ');
    throw new Error(`No board matches '${options.boardName}'. Available boards: ${available || '(none)'}`);
  }
  targetSchematicUuid = String(matchedBoard?.schematic?.uuid || '').trim().toLowerCase();
  if (!targetSchematicUuid) {
    throw new Error(`Board '${matchedBoard.name || options.boardName}' has no associated schematic UUID`);
  }
} else if (!requestedSchUuid && !requestedPage && (allBoards.length > 1 || allSchematics.length > 1)) {
  const available = (allBoards.length ? allBoards : allSchematics).map((b) => b?.name || b?.uuid).filter(Boolean).join(', ');
  throw new Error(`Multi-board project detected (${available}). Specify -Board <name> or -SchematicPageName.`);
}

let pages = allPages || [];
if (targetSchematicUuid) {
  const bySch = pages.filter((page) => {
    const pageUuid = String(page?.uuid || '').toLowerCase();
    const mapped = pageToSchematic.get(pageUuid);
    const parentUuid = String(
      mapped?.uuid || page?.parentSchematicUuid || page?.schematicUuid || ''
    ).toLowerCase();
    return parentUuid === targetSchematicUuid;
  });
  if (!bySch.length) {
    throw new Error(`No schematic pages matched schematic UUID '${targetSchematicUuid}' for board '${options.boardName || ''}'`);
  }
  pages = bySch;
}
if (requestedPage) {
  pages = pages.filter(
    (page) => String(page.name || '').toLowerCase() === requestedPage || String(page.uuid || '').toLowerCase() === requestedPage
  );
  const matchedSchUuids = new Set(
    pages.map((page) => {
      const mapped = pageToSchematic.get(String(page?.uuid || '').toLowerCase());
      return String(mapped?.uuid || page?.parentSchematicUuid || page?.schematicUuid || '').toLowerCase();
    }).filter(Boolean)
  );
  if (matchedSchUuids.size > 1) {
    throw new Error(`Page '${options.documentName}' exists on multiple schematics/boards (${[...matchedSchUuids].join(', ')}). Specify -Board <name> to disambiguate.`);
  }
}

if (!pages.length) throw new Error(requestedPage ? `No schematic page matches: ${options.documentName}` : 'No schematic pages found');

const seenSchematics = new Map();
const outputPages = [];
for (const page of pages) {
  const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
  await wait(Number(options.openDelayMs || 1200));
  await eda.dmt_EditorControl.zoomToAllPrimitives(tabId);
  await wait(Number(options.renderDelayMs || 600));

  const pageUuidKey = String(page?.uuid || '').toLowerCase();
  const mappedSch = pageToSchematic.get(pageUuidKey);
  const pageSchUuid = mappedSch?.uuid || page?.parentSchematicUuid || page?.schematicUuid || (allSchematics.length <= 1 ? '__default__' : undefined);

  const [components, wires, pins, attributes, texts, buses] = await Promise.all([
    collect(eda.sch_PrimitiveComponent, 'component'),
    collect(eda.sch_PrimitiveWire, 'wire'),
    collect(eda.sch_PrimitivePin, 'pin'),
    collect(eda.sch_PrimitiveAttribute, 'attribute'),
    collect(eda.sch_PrimitiveText, 'text'),
    collect(eda.sch_PrimitiveBus, 'bus')
  ]);

  const componentPins = {};
  if (eda.sch_PrimitiveComponent?.getAllPinsByPrimitiveId) {
    for (const component of components.items) {
      const primitiveId = component.state.PrimitiveId || component.state.primitiveId;
      if (!primitiveId) continue;
      try {
        const values = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(primitiveId);
        componentPins[primitiveId] = (values || []).map((value) => snapshotPrimitive(value, 'component-pin'));
      } catch (error) {
        componentPins[primitiveId] = { error: String(error) };
      }
    }
  }

  // DRC and netlist in EasyEDA Pro operate at schematic scope; capture once per schematic
  // when schematic identity is known so multi-page boards do not duplicate identical violations.
  let drc;
  let netlist;
  const cached = pageSchUuid ? seenSchematics.get(pageSchUuid) : null;
  if (cached && cached.drcCaptured) {
    drc = { sharedWithPage: cached.drcPageUuid, passed: cached.drcPassed, violations: [] };
  } else {
    try {
      const violations = await eda.sch_Drc.check(true, false, true);
      const passed = await eda.sch_Drc.check(true, false, false);
      drc = { passed, violations: scalarize(violations || []) };
    } catch (error) {
      drc = { error: String(error) };
    }
  }

  if (cached && cached.hasNetlistText) {
    netlist = { sharedWithPage: cached.netlistPageUuid, name: cached.netlistName, size: cached.netlistSize, type: cached.netlistType };
  } else {
    try {
      const file = await eda.sch_ManufactureData.getNetlistFile(`${safeName(page.name)}_NET`, options.netlistType || 'Protel2');
      netlist = { name: file.name, size: file.size, type: options.netlistType || 'Protel2', text: await file.text() };
    } catch (error) {
      netlist = { error: String(error) };
    }
  }

  if (pageSchUuid) {
    const prev = cached || {};
    seenSchematics.set(pageSchUuid, {
      drcCaptured: prev.drcCaptured || Boolean(drc && !drc.error),
      drcPageUuid: prev.drcCaptured ? prev.drcPageUuid : page.uuid,
      drcPassed: prev.drcCaptured ? prev.drcPassed : drc?.passed,
      hasNetlistText: prev.hasNetlistText || Boolean(netlist && netlist.text),
      netlistPageUuid: prev.hasNetlistText ? prev.netlistPageUuid : page.uuid,
      netlistName: prev.hasNetlistText ? prev.netlistName : netlist?.name,
      netlistSize: prev.hasNetlistText ? prev.netlistSize : netlist?.size,
      netlistType: prev.hasNetlistText ? prev.netlistType : netlist?.type
    });
  }

  let render;
  try {
    const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
    render = blob ? { mimeType: blob.type || 'image/png', size: blob.size, base64: await blobToBase64(blob) } : { error: 'No render returned' };
  } catch (error) {
    render = { error: String(error) };
  }

  outputPages.push({
    page: scalarize(page),
    schematicUuid: pageSchUuid === '__default__' ? undefined : pageSchUuid,
    tabId,
    primitives: {
      components: components.items,
      wires: wires.items,
      pins: pins.items,
      attributes: attributes.items,
      texts: texts.items,
      buses: buses.items
    },
    collectionStatus: Object.fromEntries(Object.entries({ components, wires, pins, attributes, texts, buses }).map(([key, value]) => [key, {
      count: value.items?.length || 0,
      error: value.error,
      unsupported: value.unsupported
    }])),
    componentPins,
    drc,
    netlist,
    render
  });
}

return {
  schemaVersion: 1,
  kind: 'lceda-schematic-snapshot',
  readOnly: true,
  generatedAt: new Date().toISOString(),
  editorVersion: eda.sys_Environment?.getEditorCurrentVersion?.(),
  project: scalarize(project),
  board: matchedBoard ? scalarize(matchedBoard) : undefined,
  boards: scalarize(allBoards),
  schematics: scalarize(allSchematics),
  pages: outputPages
};

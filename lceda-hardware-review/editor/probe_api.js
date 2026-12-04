// Read-only runtime capability probe. Executed as an async function body by lceda-pro invoke.
function has(path) {
  let current = eda;
  for (const part of path.split('.')) current = current && current[part];
  return typeof current === 'function' || (current !== undefined && current !== null);
}

const methods = [
  'dmt_Project.getCurrentProjectInfo',
  'dmt_Board.getAllBoardsInfo',
  'dmt_Schematic.getAllSchematicsInfo',
  'dmt_Schematic.getSchematicInfo',
  'dmt_Schematic.getAllSchematicPagesInfo',
  'dmt_Pcb.getAllPcbsInfo',
  'dmt_EditorControl.openDocument',
  'dmt_EditorControl.zoomToAllPrimitives',
  'dmt_EditorControl.getCurrentRenderedAreaImage',
  'sch_PrimitiveComponent.getAll',
  'sch_PrimitiveWire.getAll',
  'sch_Drc.check',
  'sch_ManufactureData.getNetlistFile',
  'pcb_Layer.getAllLayers',
  'pcb_PrimitiveComponent.getAll',
  'pcb_PrimitivePad.getAll',
  'pcb_PrimitiveLine.getAll',
  'pcb_PrimitiveArc.getAll',
  'pcb_PrimitiveVia.getAll',
  'pcb_PrimitivePoured.getAll',
  'pcb_Net.getAllNetsName',
  'pcb_Drc.check',
  'sys_FileManager.getProjectFile'
];

const capabilities = Object.fromEntries(methods.map((name) => [name, has(name)]));
return {
  readOnly: true,
  client: has('sys_Environment.isClient') ? eda.sys_Environment.isClient() : undefined,
  editorVersion: has('sys_Environment.getEditorCurrentVersion')
    ? eda.sys_Environment.getEditorCurrentVersion()
    : undefined,
  capabilities,
  missing: methods.filter((name) => !capabilities[name])
};

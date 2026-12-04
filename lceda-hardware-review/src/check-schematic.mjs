import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import {
  applyWaivers,
  asArray,
  designatorOf,
  enabledRules,
  ensureDir,
  flattenStrings,
  issueSummary,
  makeIssue,
  parseArgs,
  primitiveIdOf,
  readIntent,
  readJson,
  renderMarkdown,
  sortIssues,
  unwrapName,
  validateRules,
  valueOf,
  writeJson
} from './common.mjs';

export function parseProtel2(text) {
  const nets = new Map();
  let state = 'outside';
  let currentNet = null;
  for (const rawLine of String(text || '').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    if (state === 'outside') {
      if (line === '[') {
        state = 'component';
      } else if (line === '(') {
        state = 'net';
        currentNet = null;
      } else if (line.startsWith('(')) {
        const inner = line.endsWith(')') ? line.slice(1, -1).trim() : line.slice(1).trim();
        if (inner) {
          const parts = inner.split(/\s+/);
          currentNet = parts[0];
          if (!nets.has(currentNet)) nets.set(currentNet, new Set());
          for (const tok of parts.slice(1)) {
            if (/[-.][^-.\s]+$/.test(tok)) nets.get(currentNet).add(tok);
          }
          if (!line.endsWith(')')) state = 'net';
          else currentNet = null;
        } else if (!line.endsWith(')')) {
          state = 'net';
          currentNet = null;
        }
      }
    } else if (state === 'component') {
      if (line === ']') state = 'outside';
    } else if (state === 'net') {
      if (line === ')') {
        state = 'outside';
        currentNet = null;
      } else if (currentNet === null) {
        currentNet = line;
        if (!nets.has(currentNet)) nets.set(currentNet, new Set());
      } else {
        const pin = line.split(/\s+/)[0];
        if (pin && /[-.][^-.\s]+$/.test(pin)) nets.get(currentNet).add(pin);
      }
    }
  }
  return nets;
}

function allComponents(snapshot) {
  return asArray(snapshot.pages).flatMap((page) => {
    const schUuid = page?.schematicUuid ? String(page.schematicUuid).toLowerCase() : null;
    return asArray(page?.primitives?.components).map((comp) => ({ ...comp, _schematicUuid: schUuid }));
  });
}

function fieldValue(component, field) {
  const keys = {
    designator: ['Designator', 'Reference'],
    value: ['Value', 'Name', 'Comment'],
    footprint: ['Footprint', 'FootprintName', 'Package'],
    manufacturer_part: ['ManufacturerId', 'Manufacturer Part', 'ManufacturerPart', 'MPN'],
    supplier_part: ['SupplierId', 'Supplier Part', 'SupplierPart', 'LCSC Part', 'LCSC']
  };
  let raw = valueOf(component, keys[field] || [field], '');
  if (field === 'value' && String(raw).trim().startsWith('={')) {
    raw = valueOf(component, ['ManufacturerId', 'Manufacturer Part', 'Name'], '');
  }
  return String(unwrapName(raw) ?? '').trim();
}

function netRefs(pinSet) {
  return new Set([...pinSet].map((pin) => pin.split(/[-.](?=[^-.]+$)/)[0]));
}

function subPartOf(component) {
  return String(valueOf(component, ['SubPartName', 'SubPart', 'Unit'], '')).trim();
}

function isNonPhysicalSymbol(component) {
  const componentType = String(valueOf(component, ['ComponentType', 'Type'], '')).toLowerCase();
  return ['sheet', 'netflag', 'powerflag', 'short_symbol', 'netlabel', 'bus_entry'].some((t) => componentType.includes(t));
}

export function runSchematicReview(intent, snapshot, netlistText) {
  const issues = [...validateRules(intent, 'schematic')];
  const components = allComponents(snapshot);
  const byDesignator = new Map();
  const missingDesignatorSeen = new Set();

  for (let i = 0; i < components.length; i += 1) {
    const component = components[i];
    if (isNonPhysicalSymbol(component)) continue;
    const designator = designatorOf(component);
    if (!designator) {
      const pid = primitiveIdOf(component) || `IDX-${i + 1}`;
      if (!missingDesignatorSeen.has(pid)) {
        missingDesignatorSeen.add(pid);
        const componentType = String(valueOf(component, ['ComponentType', 'Type'], '')).toLowerCase();
        issues.push(makeIssue('warning', `SCH-MISSING-DESIGNATOR-${pid}`, '发现缺少位号的原理图器件。', { primitiveId: pid, componentType }, '给所有进入 BOM/PCB 的器件分配唯一位号。'));
      }
      continue;
    }
    if (!byDesignator.has(designator)) byDesignator.set(designator, []);
    byDesignator.get(designator).push(component);
  }

  const componentSet = new Set(byDesignator.keys());
  const requiredFields = intent.schematic?.required_component_fields || {};

  for (const [designator, units] of byDesignator) {
    if (units.length > 1) {
      const subParts = units.map(subPartOf);
      const uniqueSubParts = new Set(subParts);
      const schUuids = new Set(units.map((u) => u._schematicUuid).filter(Boolean));
      const idKeys = ['value', 'footprint', 'manufacturer_part', 'supplier_part'];
      const identitiesMatch = idKeys.every((key) => {
        const distinctValues = new Set(units.map((unit) => fieldValue(unit, key)).filter(Boolean));
        return distinctValues.size <= 1;
      });
      const validMultiUnit = schUuids.size <= 1 && subParts.every(Boolean) && uniqueSubParts.size === units.length && identitiesMatch;
      if (!validMultiUnit) {
        issues.push(makeIssue('error', `SCH-DUPLICATE-${designator}`, `位号 ${designator} 出现 ${units.length} 次。`, { designator, count: units.length, subParts, schematicCount: schUuids.size }, '确认是否为同一原理图下的多单元器件且各单元身份字段一致；否则重新编号。'));
      }
    }

    for (const [field, required] of Object.entries(requiredFields)) {
      if (!required || field === 'designator') continue;
      const present = units.some((unit) => Boolean(fieldValue(unit, field)));
      if (!present) {
        issues.push(makeIssue('warning', `SCH-${designator}-MISSING-${field.toUpperCase()}`, `${designator} 缺少字段 ${field}。`, { designator, field }, '补齐字段并核对符号、封装和采购料号的一致性。'));
      }
    }
  }

  const roleRefs = flattenStrings(intent.components?.roles);
  for (const ref of roleRefs) {
    if (!componentSet.has(ref)) {
      issues.push(makeIssue('error', `SCH-ROLE-REF-MISSING-${ref}`, `设计意图中的关键器件 ${ref} 未在原理图 API 对象中找到。`, { ref }, '核对 design-intent.yaml 位号或原理图标注。'));
    }
  }

  const seenDrcSignatures = new Set();
  for (const page of asArray(snapshot.pages)) {
    if (page?.drc?.sharedWithPage) continue;
    const violations = asArray(page?.drc?.violations);
    if (page?.drc?.passed === false || violations.length) {
      const sig = JSON.stringify(violations);
      if (seenDrcSignatures.has(sig)) continue;
      seenDrcSignatures.add(sig);
      issues.push(makeIssue('error', `SCH-DRC-${page?.page?.name || page?.page?.uuid || 'PAGE'}`, '原理图 DRC 未通过。', { page: page?.page, violationCount: violations.length, violations }, '先在嘉立创 EDA 中逐条定位并处理 DRC。'));
    }
    if (page?.drc?.error) {
      issues.push(makeIssue('warning', `SCH-DRC-UNAVAILABLE-${page?.page?.name || 'PAGE'}`, '无法获得原理图 DRC 结果。', { error: page.drc.error }, '检查当前文档焦点和客户端 API 版本。'));
    }
  }

  const nets = parseProtel2(netlistText);
  for (const rule of enabledRules(intent.schematic?.assertions)) {
    if (issues.some((i) => i.id === `SCH-RULE-INVALID-${rule.id}`)) continue;
    const severity = rule.severity || 'error';
    const id = `SCH-ASSERT-${rule.id}`;
    const pins = nets.get(rule.net) || new Set();
    const refs = netRefs(pins);
    if (rule.type === 'net_exists' && !nets.has(rule.net)) {
      issues.push(makeIssue(severity, id, `要求的网络 ${rule.net} 不存在。`, { rule }, rule.note || '核对网络标签和连接。'));
    } else if (rule.type === 'net_contains') {
      const missing = asArray(rule.refs).filter((ref) => !refs.has(ref));
      if (!nets.has(rule.net) || missing.length) {
        issues.push(makeIssue(severity, id, `网络 ${rule.net} 缺少要求的器件。`, { required: rule.refs, missing, actualPins: [...pins] }, rule.note || '核对器件引脚和网络标签。'));
      }
    } else if (rule.type === 'pin_on_net' && !pins.has(rule.pin)) {
      issues.push(makeIssue(severity, id, `引脚 ${rule.pin} 不在网络 ${rule.net} 上。`, { expectedNet: rule.net, pin: rule.pin, actualPins: [...pins] }, rule.note || '检查引脚编号、符号映射和接线。'));
    } else if (rule.type === 'forbid_pin_on_net' && pins.has(rule.pin)) {
      issues.push(makeIssue(severity, id, `禁止连接的引脚 ${rule.pin} 出现在网络 ${rule.net}。`, { net: rule.net, pin: rule.pin }, rule.note || '检查是否存在误连。'));
    } else if (rule.type === 'component_present' && !componentSet.has(rule.ref)) {
      issues.push(makeIssue(severity, id, `要求的器件 ${rule.ref} 不存在。`, { ref: rule.ref }, rule.note || '补充器件或更新设计意图。'));
    } else if (rule.type === 'component_absent' && componentSet.has(rule.ref)) {
      issues.push(makeIssue(severity, id, `禁止出现的器件 ${rule.ref} 仍在原理图中。`, { ref: rule.ref }, rule.note || '删除器件或更新设计意图。'));
    } else if (rule.type === 'no_single_pin_nets') {
      const ignored = new Set(asArray(rule.ignore_nets));
      const singles = [...nets.entries()].filter(([name, pinSet]) => !ignored.has(name) && pinSet.size < 2).map(([name, pinSet]) => ({ name, pins: [...pinSet] }));
      if (singles.length) issues.push(makeIssue(severity, id, '发现仅包含一个引脚的网络。', { singles }, rule.note || '确认这些网络是测试点/刻意悬空，还是漏接。'));
    }
  }

  if (!enabledRules(intent.schematic?.assertions).length) {
    issues.push(makeIssue('info', 'SCH-NO-ASSERTIONS', '尚未启用任何原理图连接断言。', {}, '填写 design-intent.yaml 的 schematic.assertions 并将 enabled 设为 true。'));
  }

  const sorted = applyWaivers(sortIssues(issues), intent);
  const failOn = new Set(intent.review_policy?.fail_on || ['critical', 'error']);
  return {
    kind: 'schematic-review',
    generated_at: new Date().toISOString(),
    passed: !sorted.some((issue) => !issue.waived && failOn.has(issue.severity)),
    summary: issueSummary(sorted),
    coverage: {
      api_objects: true,
      netlist: Boolean(netlistText),
      renders: asArray(snapshot.pages).filter((page) => page.renderPath).map((page) => page.renderPath),
      component_count: byDesignator.size,
      unit_count: components.length,
      net_count: nets.size,
      enabled_assertions: enabledRules(intent.schematic?.assertions).length
    },
    issues: sorted
  };
}

function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.intent || !args.snapshot || !args.netlist || !args['out-dir']) {
    throw new Error('Usage: node src/check-schematic.mjs --intent design-intent.yaml --snapshot schematic_snapshot.json --netlist schematic.net --out-dir DIR');
  }
  const intent = readIntent(args.intent);
  const snapshot = readJson(args.snapshot);
  const netlistText = fs.readFileSync(args.netlist, 'utf8');
  const result = runSchematicReview(intent, snapshot, netlistText);
  ensureDir(args['out-dir']);
  writeJson(path.join(args['out-dir'], 'schematic-review.json'), result);
  const visualLines = result.coverage.renders.length
    ? result.coverage.renders.map((item) => `- ${item}`)
    : ['- 未成功导出渲染图；本轮缺少视觉通道。'];
  fs.writeFileSync(path.join(args['out-dir'], 'schematic-review.md'), renderMarkdown('原理图三通道审查报告', result, [
    { title: '覆盖范围', lines: [`- API 唯一器件数：${result.coverage.component_count}（单元对象 ${result.coverage.unit_count}）`, `- 网表网络数：${result.coverage.net_count}`, `- 已启用连接断言：${result.coverage.enabled_assertions}`] },
    { title: '渲染图（需要目视复核）', lines: visualLines }
  ]), 'utf8');
  process.exitCode = result.passed ? 0 : 2;
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) main();

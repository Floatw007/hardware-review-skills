import fs from 'node:fs';
import path from 'node:path';
import YAML from 'yaml';

export const MIL_TO_MM = 0.0254;

export function readJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, 'utf8'));
}

export function readIntent(filePath) {
  const intent = YAML.parse(fs.readFileSync(filePath, 'utf8'));
  if (!intent || intent.schema_version !== 1) {
    throw new Error('design-intent.yaml must contain schema_version: 1');
  }
  return intent;
}

export function ensureDir(dirPath) {
  fs.mkdirSync(dirPath, { recursive: true });
}

export function writeJson(filePath, value) {
  ensureDir(path.dirname(filePath));
  fs.writeFileSync(filePath, `${JSON.stringify(value, null, 2)}\n`, 'utf8');
}

export function stateOf(item) {
  if (!item || typeof item !== 'object') return {};
  return { ...(item.enumerable || {}), ...(item.state || {}), ...item };
}

export function unwrapName(value) {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    if (value.name !== undefined && value.name !== null) return value.name;
    if (value.id !== undefined && value.id !== null) return value.id;
  }
  return value;
}

export function valueOf(item, names, fallback = undefined) {
  const state = stateOf(item);
  const other = state.OtherProperty && typeof state.OtherProperty === 'object'
    ? state.OtherProperty
    : (state.otherProperty && typeof state.otherProperty === 'object' ? state.otherProperty : null);
  const keys = Object.keys(state);
  const otherKeys = other ? Object.keys(other) : [];

  for (const name of names) {
    const direct = state[name];
    if (direct !== undefined && direct !== null && direct !== '') return direct;
    const key = keys.find((candidate) => candidate.toLowerCase() === String(name).toLowerCase());
    if (key && state[key] !== undefined && state[key] !== null && state[key] !== '') return state[key];
    if (other) {
      const oDirect = other[name];
      if (oDirect !== undefined && oDirect !== null && oDirect !== '') return oDirect;
      const oKey = otherKeys.find((candidate) => candidate.toLowerCase() === String(name).toLowerCase());
      if (oKey && other[oKey] !== undefined && other[oKey] !== null && other[oKey] !== '') return other[oKey];
    }
  }
  return fallback;
}

export function numberOf(item, names, fallback = NaN) {
  const value = valueOf(item, names, fallback);
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : fallback;
}

export function asArray(value) {
  if (value === undefined || value === null || value === '') return [];
  return Array.isArray(value) ? value : [value];
}

export function flattenStrings(value) {
  if (typeof value === 'string') return value.trim() ? [value.trim()] : [];
  if (Array.isArray(value)) return value.flatMap(flattenStrings);
  if (value && typeof value === 'object') return Object.values(value).flatMap(flattenStrings);
  return [];
}

export function enabledRules(rules) {
  return asArray(rules).filter((rule) => rule && rule.enabled !== false);
}

export function makeIssue(severity, id, title, details = {}, recommendation = '', evidenceClass = 'confirmed') {
  return { severity, id, title, details, recommendation, evidence_class: evidenceClass };
}

const severityRank = { critical: 0, error: 1, warning: 2, info: 3 };

export function sortIssues(issues) {
  return [...issues].sort((a, b) => {
    const severityDelta = (severityRank[a.severity] ?? 9) - (severityRank[b.severity] ?? 9);
    return severityDelta || a.id.localeCompare(b.id);
  });
}

export function issueSummary(issues) {
  const summary = { critical: 0, error: 0, warning: 0, info: 0, total: issues.length };
  for (const issue of issues) summary[issue.severity] = (summary[issue.severity] || 0) + 1;
  return summary;
}

function parseRevision(value) {
  if (value === undefined || value === null) return null;
  const raw = String(value).trim();
  if (!raw) return null;
  const verMatch = raw.match(/^[vV]?(\d+(?:\.\d+)*)$/);
  if (verMatch) {
    return { kind: 'ver', parts: verMatch[1].split('.').map(Number), raw };
  }
  const revNumMatch = raw.match(/^[rR](\d+(?:\.\d+)*)$/);
  if (revNumMatch) {
    return { kind: 'revnum', parts: revNumMatch[1].split('.').map(Number), raw };
  }
  const alphaMatch = raw.match(/^(?:rev\s*)?([A-Za-z]+)$/i);
  if (alphaMatch) {
    const letters = alphaMatch[1].toUpperCase();
    let rank = 0;
    for (const ch of letters) rank = rank * 26 + (ch.charCodeAt(0) - 64);
    return { kind: 'alpha', parts: [rank], raw };
  }
  return { kind: 'opaque', parts: [raw.toLowerCase()], raw };
}

export function compareRevisions(currentRev, expiresRev) {
  const a = parseRevision(currentRev);
  const b = parseRevision(expiresRev);
  if (!a || !b) return null;
  if (a.raw.toLowerCase() === b.raw.toLowerCase()) return 0;
  if (a.kind !== b.kind || a.kind === 'opaque') return null;
  const maxLen = Math.max(a.parts.length, b.parts.length);
  for (let i = 0; i < maxLen; i += 1) {
    const av = a.parts[i] ?? 0;
    const bv = b.parts[i] ?? 0;
    if (av !== bv) return av < bv ? -1 : 1;
  }
  return 0;
}

export function evaluateWaiver(issue, intent) {
  const matches = asArray(intent?.waivers).filter((waiver) => waiver?.issue_id === issue.id);
  if (!matches.length) return { waived: false, reason: 'no-match' };
  const currentRev = intent?.project?.revision;
  let lastProblem = null;
  for (const waiver of matches) {
    if (!String(waiver.reason || '').trim()) {
      lastProblem = { waived: false, reason: 'missing-reason', waiver };
      continue;
    }
    const expires = waiver.expires_revision;
    if (expires === undefined || expires === null || String(expires).trim() === '') {
      return { waived: true, waiver };
    }
    if (currentRev === undefined || currentRev === null || String(currentRev).trim() === '') {
      lastProblem = { waived: false, reason: 'unverified-current-revision', waiver };
      continue;
    }
    const cmp = compareRevisions(currentRev, expires);
    if (cmp === null) {
      lastProblem = { waived: false, reason: 'uncomparable-revision', waiver };
      continue;
    }
    if (cmp >= 0) {
      lastProblem = { waived: false, reason: 'expired', currentRev, expires, waiver };
      continue;
    }
    return { waived: true, waiver };
  }
  return lastProblem || { waived: false, reason: 'invalid' };
}

export function isWaived(issue, intent) {
  return evaluateWaiver(issue, intent).waived;
}

export function applyWaivers(issues, intent) {
  const extra = [];
  const seenInvalid = new Set();
  const mapped = issues.map((issue) => {
    const status = evaluateWaiver(issue, intent);
    if (!status.waived && status.reason !== 'no-match' && !seenInvalid.has(issue.id)) {
      seenInvalid.add(issue.id);
      extra.push(makeIssue(
        'warning',
        `WAIVER-INVALID-${issue.id}`,
        `豁免 ${issue.id} 未生效（${status.reason}）。`,
        { issue_id: issue.id, reason: status.reason, project_revision: intent?.project?.revision ?? null, expires_revision: status.waiver?.expires_revision ?? null },
        '更新豁免的 expires_revision / reason，或先处理对应问题。',
        'confirmed'
      ));
    }
    return { ...issue, waived: status.waived };
  });
  return [...mapped, ...extra];
}

const SCHEMATIC_RULE_TYPES = {
  net_exists: ['net'],
  net_contains: ['net', 'refs'],
  pin_on_net: ['net', 'pin'],
  forbid_pin_on_net: ['net', 'pin'],
  no_single_pin_nets: [],
  component_present: ['ref'],
  component_absent: ['ref']
};

const VALID_SEVERITIES = new Set(['critical', 'error', 'warning', 'info']);

export function validateRules(intent, section) {
  const issues = [];
  if (!intent || typeof intent !== 'object') {
    issues.push(makeIssue('error', 'INTENT-INVALID-ROOT', '设计意图文件为空或格式无效。', {}, '确认 design-intent.yaml 语法正确。'));
    return issues;
  }

  const checkRuleId = (rule, prefix, index) => {
    const id = String(rule?.id || '').trim();
    if (!id) {
      issues.push(makeIssue('error', `${prefix}-MISSING-ID-${index}`, `第 ${index + 1} 条已启用规则缺少 id。`, { rule }, '为每条规则提供唯一的 id。'));
      return null;
    }
    if (rule.severity !== undefined && !VALID_SEVERITIES.has(rule.severity)) {
      issues.push(makeIssue('error', `${prefix}-INVALID-SEVERITY-${id}`, `规则 ${id} 的 severity '${rule.severity}' 无效。`, { id, severity: rule.severity }, '使用 critical/error/warning/info 之一。'));
    }
    return id;
  };

  if (section === 'schematic') {
    for (const [idx, rule] of enabledRules(intent.schematic?.assertions).entries()) {
      const id = checkRuleId(rule, 'SCH-RULE', idx);
      if (!id) continue;
      if (!Object.hasOwn(SCHEMATIC_RULE_TYPES, rule.type)) {
        issues.push(makeIssue('error', `SCH-RULE-INVALID-${id}`, `原理图断言 ${id} 使用了未知类型 '${rule.type}'。`, { id, type: rule.type, supported: Object.keys(SCHEMATIC_RULE_TYPES) }, '核对 design-intent-guide.md 中的受支持断言类型。'));
        continue;
      }
      for (const reqField of SCHEMATIC_RULE_TYPES[rule.type]) {
        const val = rule[reqField];
        const missing = reqField === 'refs' ? !asArray(val).length : !String(val || '').trim();
        if (missing) {
          issues.push(makeIssue('error', `SCH-RULE-INVALID-${id}`, `原理图断言 ${id}（${rule.type}）缺少必填字段 ${reqField}。`, { id, type: rule.type, missing: reqField }, '补齐规则参数后重新运行。'));
        }
      }
    }
  } else if (section === 'pcb') {
    for (const [idx, rule] of enabledRules(intent.pcb?.placement_rules).entries()) {
      const id = checkRuleId(rule, 'PCB-RULE', idx);
      if (!id) continue;
      if (rule.type === 'max_distance') {
        if (!String(rule.from || '').trim() || !asArray(rule.to).length || !Number.isFinite(Number(rule.max_mm))) {
          issues.push(makeIssue('error', `PCB-RULE-INVALID-${id}`, `布局规则 ${id}（max_distance）缺少 from、to 或数值 max_mm。`, { id, rule }, '补齐规则参数。'));
        }
      } else if (rule.type === 'group_bbox') {
        const hasLimit = ['max_width_mm', 'max_height_mm', 'max_area_mm2'].some((k) => Number.isFinite(Number(rule[k])));
        if (!asArray(rule.refs).length || !hasLimit) {
          issues.push(makeIssue('error', `PCB-RULE-INVALID-${id}`, `布局规则 ${id}（group_bbox）缺少 refs 或尺寸上限。`, { id, rule }, '补齐 refs 与 max_width_mm / max_height_mm / max_area_mm2。'));
        }
      } else {
        issues.push(makeIssue('error', `PCB-RULE-INVALID-${id}`, `布局规则 ${id} 使用了未知类型 '${rule.type}'。`, { id, type: rule.type, supported: ['max_distance', 'group_bbox'] }, '修正 rule.type。'));
      }
    }

    for (const [idx, rule] of enabledRules(intent.pcb?.net_rules).entries()) {
      const id = checkRuleId(rule, 'PCB-RULE', idx);
      if (!id) continue;
      const nets = asArray(rule.nets || rule.net);
      const hasLimit = ['min_width_mm', 'max_total_length_mm', 'max_vias'].some((k) => rule[k] !== undefined && Number.isFinite(Number(rule[k])));
      if (!nets.length || !hasLimit) {
        issues.push(makeIssue('error', `PCB-RULE-INVALID-${id}`, `网络规则 ${id} 缺少 net/nets 或有效限值。`, { id, rule }, '补齐网络名和限值。'));
      }
    }

    for (const [idx, rule] of enabledRules(intent.pcb?.separation_rules).entries()) {
      const id = checkRuleId(rule, 'PCB-RULE', idx);
      if (!id) continue;
      if (!asArray(rule.aggressor_nets).length || !asArray(rule.victim_nets).length || !Number.isFinite(Number(rule.min_mm))) {
        issues.push(makeIssue('error', `PCB-RULE-INVALID-${id}`, `间距规则 ${id} 缺少 aggressor_nets、victim_nets 或数值 min_mm。`, { id, rule }, '补齐间距规则参数。'));
      }
    }

    for (const [idx, rule] of enabledRules(intent.pcb?.symmetry_rules).entries()) {
      const id = checkRuleId(rule, 'PCB-RULE', idx);
      if (!id) continue;
      if (rule.type !== 'net_length') {
        issues.push(makeIssue('error', `PCB-RULE-INVALID-${id}`, `对称性规则 ${id} 使用了未知类型 '${rule.type}'。`, { id, type: rule.type, supported: ['net_length'] }, '修正 rule.type。'));
      } else if (asArray(rule.nets).length < 2 || !Number.isFinite(Number(rule.max_deviation_percent))) {
        issues.push(makeIssue('error', `PCB-RULE-INVALID-${id}`, `对称性规则 ${id} 至少需要 2 个网络和数值 max_deviation_percent。`, { id, rule }, '补齐规则参数。'));
      }
    }
  }
  return issues;
}

export function renderMarkdown(title, result, extraSections = []) {
  const lines = [
    `# ${title}`,
    '',
    `- 生成时间：${result.generated_at}`,
    `- 结论：${result.passed ? '通过自动规则' : '存在阻断项'}`,
    `- 问题统计：critical ${result.summary.critical} / error ${result.summary.error} / warning ${result.summary.warning} / info ${result.summary.info}`,
    '',
    '> 自动检查是几何与规则代理，不等同于 EMC、热、安规或量产认证。渲染图必须由工程师或具备图像能力的审查者再做目视复核。',
    ''
  ];

  for (const section of extraSections) {
    lines.push(`## ${section.title}`, '', ...section.lines, '');
  }

  lines.push('## 问题清单', '');
  if (!result.issues.length) {
    lines.push('未发现已启用规则覆盖范围内的问题。', '');
  } else {
    for (const issue of result.issues) {
      const waiver = issue.waived ? '（已豁免）' : '';
      const ev = issue.evidence_class ? ` [${issue.evidence_class}]` : '';
      lines.push(`### [${issue.severity.toUpperCase()}] ${issue.id}${ev} ${waiver}`.trim(), '', issue.title, '');
      if (Object.keys(issue.details || {}).length) {
        lines.push('```json', JSON.stringify(issue.details, null, 2), '```', '');
      }
      if (issue.recommendation) lines.push(`建议：${issue.recommendation}`, '');
    }
  }
  return `${lines.join('\n')}\n`;
}

export function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token.startsWith('--')) continue;
    const key = token.slice(2);
    const next = argv[i + 1];
    if (next === undefined || next.startsWith('--')) args[key] = true;
    else {
      args[key] = next;
      i += 1;
    }
  }
  return args;
}

export function lineLengthMil(line) {
  const x1 = numberOf(line, ['StartX', 'startX']);
  const y1 = numberOf(line, ['StartY', 'startY']);
  const x2 = numberOf(line, ['EndX', 'endX']);
  const y2 = numberOf(line, ['EndY', 'endY']);
  if (![x1, y1, x2, y2].every(Number.isFinite)) return 0;
  return Math.hypot(x2 - x1, y2 - y1);
}

export function arcGeometry(arc, maxStepDeg = 15) {
  const x1 = numberOf(arc, ['StartX', 'startX']);
  const y1 = numberOf(arc, ['StartY', 'startY']);
  const x2 = numberOf(arc, ['EndX', 'endX']);
  const y2 = numberOf(arc, ['EndY', 'endY']);
  const angleDeg = numberOf(arc, ['ArcAngle', 'arcAngle'], 0);
  if (![x1, y1, x2, y2].every(Number.isFinite)) return { lengthMil: 0, segments: [] };
  const dx = x2 - x1;
  const dy = y2 - y1;
  const chord = Math.hypot(dx, dy);
  if (Math.abs(angleDeg) < 1e-6 || chord < 1e-6) {
    return { lengthMil: chord, segments: chord > 0 ? [{ x1, y1, x2, y2 }] : [] };
  }
  const theta = (angleDeg * Math.PI) / 180;
  const absTheta = Math.abs(theta);
  if (absTheta >= 2 * Math.PI - 1e-4) {
    return { lengthMil: chord, segments: [{ x1, y1, x2, y2 }] };
  }
  const mx = (x1 + x2) / 2;
  const my = (y1 + y2) / 2;
  const isHalfCircle = Math.abs(Math.abs(angleDeg) - 180) < 1e-6;
  const h = isHalfCircle ? 0 : chord / (2 * Math.tan(theta / 2));
  const cx = mx + h * (-dy / chord);
  const cy = my + h * (dx / chord);
  const radius = Math.hypot(x1 - cx, y1 - cy);
  const startAngle = Math.atan2(y1 - cy, x1 - cx);
  const steps = Math.max(4, Math.ceil(Math.abs(angleDeg) / maxStepDeg));
  const segments = [];
  let px = x1;
  let py = y1;
  for (let i = 1; i <= steps; i += 1) {
    const a = startAngle + (theta * i) / steps;
    const nx = i === steps ? x2 : cx + radius * Math.cos(a);
    const ny = i === steps ? y2 : cy + radius * Math.sin(a);
    segments.push({ x1: px, y1: py, x2: nx, y2: ny });
    px = nx;
    py = ny;
  }
  return { lengthMil: radius * absTheta, segments };
}

export function layerOf(item) {
  const raw = valueOf(item, ['Layer', 'layer', 'LayerId', 'layerId'], null);
  if (raw === null || raw === undefined || raw === '') return null;
  const unwrapped = unwrapName(raw);
  if (unwrapped === null || unwrapped === undefined || unwrapped === '') return null;
  return String(unwrapped).trim();
}

export function netNameOf(item) {
  return String(unwrapName(valueOf(item, ['Net', 'NetName', 'net', 'netName'], ''))).trim();
}

export function designatorOf(item) {
  return String(valueOf(item, ['Designator', 'designator', 'Reference', 'reference'], '')).trim();
}

export function primitiveIdOf(item) {
  return String(valueOf(item, ['PrimitiveId', 'primitiveId', 'Id', 'id'], '')).trim();
}

export function pointOf(item) {
  const x = numberOf(item, ['X', 'x', 'CenterX', 'centerX']);
  const y = numberOf(item, ['Y', 'y', 'CenterY', 'centerY']);
  return Number.isFinite(x) && Number.isFinite(y) ? { x, y } : null;
}

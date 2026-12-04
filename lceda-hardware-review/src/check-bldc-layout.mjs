import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import {
  MIL_TO_MM,
  applyWaivers,
  arcGeometry,
  asArray,
  designatorOf,
  enabledRules,
  ensureDir,
  flattenStrings,
  issueSummary,
  layerOf,
  lineLengthMil,
  makeIssue,
  netNameOf,
  numberOf,
  parseArgs,
  pointOf,
  primitiveIdOf,
  readIntent,
  readJson,
  renderMarkdown,
  sortIssues,
  validateRules,
  writeJson
} from './common.mjs';

function componentMap(board) {
  const map = new Map();
  for (const component of asArray(board?.primitives?.components)) {
    const ref = designatorOf(component);
    if (!ref) continue;
    let point = pointOf(component);
    if (!point) {
      const pads = asArray(board?.componentPads?.[primitiveIdOf(component)]);
      const points = pads.map(pointOf).filter(Boolean);
      if (points.length) point = { x: points.reduce((sum, p) => sum + p.x, 0) / points.length, y: points.reduce((sum, p) => sum + p.y, 0) / points.length };
    }
    map.set(ref, { ref, point, raw: component });
  }
  return map;
}

function layerResolver(board) {
  const byId = new Map();
  const aliasToKey = new Map();
  for (const layer of asArray(board?.layers)) {
    const id = layer?.id ?? layer?.layerId;
    const name = layer?.name;
    if (id !== undefined && id !== null && name) {
      const key = String(id).trim();
      const label = String(name).trim();
      byId.set(key, label);
      aliasToKey.set(key.toLowerCase(), key);
      aliasToKey.set(label.toLowerCase(), key);
    }
  }
  return {
    byId,
    resolveKey(rawLayer) {
      if (rawLayer === null || rawLayer === undefined || rawLayer === '') return null;
      const s = String(rawLayer).trim();
      if (!s) return null;
      return aliasToKey.get(s.toLowerCase()) || s;
    },
    displayName(canonicalKey) {
      if (canonicalKey === null || canonicalKey === undefined) return 'unspecified';
      return byId.get(canonicalKey) || canonicalKey;
    }
  };
}

function widthMilOf(item) {
  const w = numberOf(item, ['LineWidth', 'Width', 'lineWidth', 'width'], 0);
  return Number.isFinite(w) && w > 0 ? w : 0;
}

function segmentOf(line, resolver) {
  const x1 = numberOf(line, ['StartX', 'startX']);
  const y1 = numberOf(line, ['StartY', 'startY']);
  const x2 = numberOf(line, ['EndX', 'endX']);
  const y2 = numberOf(line, ['EndY', 'endY']);
  return [x1, y1, x2, y2].every(Number.isFinite)
    ? { x1, y1, x2, y2, widthMil: widthMilOf(line), layer: resolver.resolveKey(layerOf(line)), raw: line }
    : null;
}

function segmentsForTrackPrimitives(lines, arcs, netSet, resolver) {
  const segments = [];
  for (const line of lines) {
    const net = netNameOf(line);
    if (!netSet.has(net)) continue;
    const seg = segmentOf(line, resolver);
    if (seg) segments.push({ ...seg, net });
  }
  for (const arc of arcs) {
    const net = netNameOf(arc);
    if (!netSet.has(net)) continue;
    const layer = resolver.resolveKey(layerOf(arc));
    const widthMil = widthMilOf(arc);
    const geom = arcGeometry(arc);
    for (const seg of geom.segments) {
      segments.push({ ...seg, widthMil, layer, net, isArcApprox: true });
    }
  }
  return segments;
}

function pointSegmentDistance(px, py, segment) {
  const dx = segment.x2 - segment.x1;
  const dy = segment.y2 - segment.y1;
  if (dx === 0 && dy === 0) return Math.hypot(px - segment.x1, py - segment.y1);
  const t = Math.max(0, Math.min(1, ((px - segment.x1) * dx + (py - segment.y1) * dy) / (dx * dx + dy * dy)));
  return Math.hypot(px - (segment.x1 + t * dx), py - (segment.y1 + t * dy));
}

function orientation(ax, ay, bx, by, cx, cy) {
  const value = (by - ay) * (cx - bx) - (bx - ax) * (cy - by);
  return Math.abs(value) < 1e-9 ? 0 : value > 0 ? 1 : 2;
}

function onSegment(px, py, seg) {
  return px >= Math.min(seg.x1, seg.x2) - 1e-9 && px <= Math.max(seg.x1, seg.x2) + 1e-9 &&
    py >= Math.min(seg.y1, seg.y2) - 1e-9 && py <= Math.max(seg.y1, seg.y2) + 1e-9;
}

function segmentsIntersect(a, b) {
  const o1 = orientation(a.x1, a.y1, a.x2, a.y2, b.x1, b.y1);
  const o2 = orientation(a.x1, a.y1, a.x2, a.y2, b.x2, b.y2);
  const o3 = orientation(b.x1, b.y1, b.x2, b.y2, a.x1, a.y1);
  const o4 = orientation(b.x1, b.y1, b.x2, b.y2, a.x2, a.y2);
  if (o1 !== o2 && o3 !== o4) return true;
  if (o1 === 0 && onSegment(b.x1, b.y1, a)) return true;
  if (o2 === 0 && onSegment(b.x2, b.y2, a)) return true;
  if (o3 === 0 && onSegment(a.x1, a.y1, b)) return true;
  if (o4 === 0 && onSegment(a.x2, a.y2, b)) return true;
  return false;
}

function segmentDistance(a, b) {
  if (segmentsIntersect(a, b)) return 0;
  return Math.min(
    pointSegmentDistance(a.x1, a.y1, b),
    pointSegmentDistance(a.x2, a.y2, b),
    pointSegmentDistance(b.x1, b.y1, a),
    pointSegmentDistance(b.x2, b.y2, a)
  );
}

function selectNets(rule) {
  return asArray(rule.nets || rule.net).map(String);
}

export function runPcbReview(intent, snapshot, boardIndex = 0) {
  const board = asArray(snapshot.boards)[boardIndex];
  if (!board) throw new Error(`PCB snapshot does not contain board index ${boardIndex}`);
  const issues = [...validateRules(intent, 'pcb')];
  const components = componentMap(board);
  const lyr = layerResolver(board);
  const layers = lyr.byId;
  const lines = asArray(board?.primitives?.lines);
  const arcs = asArray(board?.primitives?.arcs);
  const vias = asArray(board?.primitives?.vias);
  const poured = asArray(board?.primitives?.poured);
  const requiredRefs = [...new Set(flattenStrings(intent.components?.roles))];

  // Guard against applying another board's design-intent.yaml (layer count & >50% missing refs)
  const expectedLayers = Number(intent.board?.layer_count);
  if (Number.isFinite(expectedLayers) && expectedLayers > 0 && asArray(board?.layers).length > 0) {
    const copperLayers = asArray(board.layers).filter((l) => {
      if (l?.use === false) return false;
      const t = String(l?.type || '').toUpperCase();
      const nm = String(l?.name || '');
      return t === 'SIGNAL' || t === 'PLANE' || /^(?:top|bottom|inner).*layer$|.*\.cu$/i.test(nm);
    });
    if (copperLayers.length > 0 && copperLayers.length !== expectedLayers) {
      issues.push(makeIssue(
        'error',
        'PCB-INTENT-LAYER-MISMATCH',
        `design-intent.yaml 声明 ${expectedLayers} 层板，但当前 PCB 快照实际启用 ${copperLayers.length} 个铜层。`,
        { expected_layers: expectedLayers, actual_copper_layers: copperLayers.map((l) => l.name || l.id) },
        '确认是否为当前子板使用了正确的 design-intent.yaml，或核对层叠设置。'
      ));
    }
  }

  const allDeclaredRefs = new Set(requiredRefs);
  for (const rule of enabledRules(intent.pcb?.placement_rules)) {
    if (rule.from) allDeclaredRefs.add(String(rule.from));
    for (const r of asArray(rule.to)) allDeclaredRefs.add(String(r));
    for (const r of asArray(rule.refs)) allDeclaredRefs.add(String(r));
  }
  if (allDeclaredRefs.size >= 3 && components.size > 0) {
    const missingDeclared = [...allDeclaredRefs].filter((ref) => !components.has(ref));
    if (missingDeclared.length / allDeclaredRefs.size > 0.5) {
      issues.push(makeIssue(
        'error',
        'PCB-INTENT-BOARD-MISMATCH',
        `design-intent.yaml 声明的位号中有 ${missingDeclared.length}/${allDeclaredRefs.size}（超过 50%）在当前 PCB 中不存在，疑似混用了其他板卡的意图文件。`,
        { declared_count: allDeclaredRefs.size, missing_count: missingDeclared.length, missing_refs: missingDeclared },
        '为多板工程的每块子板分别维护独立的 design-intent.yaml。'
      ));
    }
  }

  for (const ref of requiredRefs) {
    if (!components.has(ref)) {
      issues.push(makeIssue('error', `PCB-ROLE-REF-MISSING-${ref}`, `关键器件 ${ref} 未在 PCB 快照中找到。`, { ref }, '核对位号、是否已从原理图导入 PCB，以及 design-intent.yaml。'));
    }
  }

  if (intent.review_policy?.include_drc_violations !== false) {
    const violations = asArray(board?.drc?.violations);
    if (board?.drc?.passed === false || violations.length) {
      issues.push(makeIssue('error', 'PCB-DRC-FAILED', 'PCB DRC 未通过。', { violationCount: violations.length, violations }, '先处理官方 DRC，再评估布局启发式问题。'));
    }
    if (board?.drc?.error) {
      issues.push(makeIssue('warning', 'PCB-DRC-UNAVAILABLE', '无法获取 PCB DRC 结果。', { error: board.drc.error }, '检查客户端版本、文档焦点和 API 能力探测结果。'));
    }
  }

  for (const rule of enabledRules(intent.pcb?.placement_rules)) {
    if (issues.some((i) => i.id === `PCB-RULE-INVALID-${rule.id}`)) continue;
    const severity = rule.severity || 'error';
    const id = `PCB-PLACE-${rule.id}`;
    if (rule.type === 'max_distance') {
      const source = components.get(rule.from);
      for (const targetRef of asArray(rule.to)) {
        const target = components.get(targetRef);
        if (!source?.point || !target?.point) {
          issues.push(makeIssue('warning', `${id}-${targetRef}-UNMEASURABLE`, `无法测量 ${rule.from} 到 ${targetRef} 的距离。`, { sourceFound: Boolean(source), targetFound: Boolean(target), sourcePoint: source?.point, targetPoint: target?.point }, '确认器件 API 对象包含坐标。', 'heuristic risk'));
          continue;
        }
        const distanceMm = Math.hypot(source.point.x - target.point.x, source.point.y - target.point.y) * MIL_TO_MM;
        if (distanceMm > Number(rule.max_mm)) {
          issues.push(makeIssue(severity, `${id}-${targetRef}`, `${rule.from} 到 ${targetRef} 的中心距离 ${distanceMm.toFixed(2)} mm，超过 ${rule.max_mm} mm。`, { from: rule.from, to: targetRef, distance_mm: distanceMm, limit_mm: Number(rule.max_mm) }, rule.rationale || '缩短关键器件间距并检查实际电流回路。', 'heuristic risk'));
        }
      }
    } else if (rule.type === 'group_bbox') {
      const refs = asArray(rule.refs);
      const missing = refs.filter((ref) => !components.get(ref)?.point);
      if (missing.length) {
        issues.push(makeIssue('warning', `${id}-UNMEASURABLE`, '关键回路包围盒无法完整计算。', { missing }, '补齐位号或确认器件坐标。', 'heuristic risk'));
        continue;
      }
      const points = refs.map((ref) => components.get(ref).point);
      const width = (Math.max(...points.map((p) => p.x)) - Math.min(...points.map((p) => p.x))) * MIL_TO_MM;
      const height = (Math.max(...points.map((p) => p.y)) - Math.min(...points.map((p) => p.y))) * MIL_TO_MM;
      const area = width * height;
      const failed = (rule.max_width_mm !== undefined && width > Number(rule.max_width_mm)) ||
        (rule.max_height_mm !== undefined && height > Number(rule.max_height_mm)) ||
        (rule.max_area_mm2 !== undefined && area > Number(rule.max_area_mm2));
      if (failed) {
        issues.push(makeIssue(severity, id, `关键器件包围盒为 ${width.toFixed(2)} × ${height.toFixed(2)} mm（${area.toFixed(1)} mm²），超过约束。`, { refs, width_mm: width, height_mm: height, area_mm2: area, limits: { max_width_mm: rule.max_width_mm, max_height_mm: rule.max_height_mm, max_area_mm2: rule.max_area_mm2 } }, rule.rationale || '缩小关键回路；包围盒只是回路面积的保守代理。', 'heuristic risk'));
      }
    }
  }

  const netMetrics = {};
  const allNets = new Set([...lines.map(netNameOf), ...arcs.map(netNameOf), ...vias.map(netNameOf)].filter(Boolean));
  for (const net of allNets) {
    const netLines = lines.filter((line) => netNameOf(line) === net);
    const netArcs = arcs.filter((arc) => netNameOf(arc) === net);
    const netVias = vias.filter((via) => netNameOf(via) === net);
    const lineWidths = netLines.map((line) => numberOf(line, ['LineWidth', 'Width', 'lineWidth', 'width'])).filter(Number.isFinite);
    const arcWidths = netArcs.map((arc) => numberOf(arc, ['LineWidth', 'Width', 'lineWidth', 'width'])).filter(Number.isFinite);
    const widths = [...lineWidths, ...arcWidths];
    const lineLenMil = netLines.reduce((sum, line) => sum + lineLengthMil(line), 0);
    const arcLenMil = netArcs.reduce((sum, arc) => sum + arcGeometry(arc).lengthMil, 0);
    netMetrics[net] = {
      track_length_mm: (lineLenMil + arcLenMil) * MIL_TO_MM,
      line_length_mm: lineLenMil * MIL_TO_MM,
      arc_length_mm: arcLenMil * MIL_TO_MM,
      min_width_mm: widths.length ? Math.min(...widths) * MIL_TO_MM : null,
      max_width_mm: widths.length ? Math.max(...widths) * MIL_TO_MM : null,
      line_count: netLines.length,
      arc_count: netArcs.length,
      via_count: netVias.length
    };
  }

  for (const rule of enabledRules(intent.pcb?.net_rules)) {
    if (issues.some((i) => i.id === `PCB-RULE-INVALID-${rule.id}`)) continue;
    const severity = rule.severity || 'error';
    for (const net of selectNets(rule)) {
      const metric = netMetrics[net];
      const idBase = `PCB-NET-${rule.id}-${net}`;
      if (!metric) {
        issues.push(makeIssue(severity, `${idBase}-MISSING`, `网络 ${net} 在走线/过孔快照中不存在。`, { net }, '核对网络名称或确认尚未布线。'));
        continue;
      }
      if (rule.min_width_mm !== undefined && (metric.min_width_mm === null || metric.min_width_mm < Number(rule.min_width_mm))) {
        issues.push(makeIssue(severity, `${idBase}-MIN-WIDTH`, `网络 ${net} 最小线宽 ${metric.min_width_mm?.toFixed(3) ?? '未知'} mm，小于 ${rule.min_width_mm} mm。`, { net, ...metric, limit_mm: Number(rule.min_width_mm) }, '结合铜厚、电流、温升和制造能力重新核算线宽。'));
      }
      if (rule.max_total_length_mm !== undefined && metric.track_length_mm > Number(rule.max_total_length_mm)) {
        issues.push(makeIssue(severity, `${idBase}-MAX-LENGTH`, `网络 ${net} 走线总长（直线+圆弧）${metric.track_length_mm.toFixed(2)} mm，超过 ${rule.max_total_length_mm} mm。`, { net, ...metric, limit_mm: Number(rule.max_total_length_mm) }, '缩短路径；当前长度已包含直线和圆弧，不含铜皮。'));
      }
      if (rule.max_vias !== undefined && metric.via_count > Number(rule.max_vias)) {
        issues.push(makeIssue(severity, `${idBase}-MAX-VIAS`, `网络 ${net} 有 ${metric.via_count} 个过孔，超过 ${rule.max_vias} 个。`, { net, ...metric, limit: Number(rule.max_vias) }, '减少关键回路换层或增加并联过孔以满足电流与电感要求。'));
      }
    }
  }

  for (const rule of enabledRules(intent.pcb?.separation_rules)) {
    if (issues.some((i) => i.id === `PCB-RULE-INVALID-${rule.id}`)) continue;
    const severity = rule.severity || 'critical';
    const aggressors = new Set(asArray(rule.aggressor_nets).map(String));
    const victims = new Set(asArray(rule.victim_nets).map(String));
    const aggressorSegments = segmentsForTrackPrimitives(lines, arcs, aggressors, lyr);
    const victimSegments = segmentsForTrackPrimitives(lines, arcs, victims, lyr);

    let closestSameLayer = null;
    let closestCrossLayer = null;

    for (const a of aggressorSegments) {
      for (const b of victimSegments) {
        const centerDistanceMm = segmentDistance(a, b) * MIL_TO_MM;
        const halfWidthsMm = ((a.widthMil + b.widthMil) / 2) * MIL_TO_MM;
        const distance = Math.max(0, centerDistanceMm - halfWidthsMm);
        const knownDifferentLayers = a.layer !== null && b.layer !== null && a.layer !== b.layer;
        if (knownDifferentLayers) {
          if (!closestCrossLayer || distance < closestCrossLayer.distance_mm) {
            closestCrossLayer = {
              aggressor: a.net,
              victim: b.net,
              aggressor_layer: lyr.displayName(a.layer),
              victim_layer: lyr.displayName(b.layer),
              distance_mm: distance,
              center_distance_mm: centerDistanceMm,
              aggressor_width_mm: a.widthMil * MIL_TO_MM,
              victim_width_mm: b.widthMil * MIL_TO_MM
            };
          }
        } else if (!closestSameLayer || distance < closestSameLayer.distance_mm) {
          closestSameLayer = {
            aggressor: a.net,
            victim: b.net,
            layer: a.layer !== null && a.layer === b.layer ? lyr.displayName(a.layer) : 'unspecified',
            layer_verified: a.layer !== null && a.layer === b.layer,
            distance_mm: distance,
            center_distance_mm: centerDistanceMm,
            aggressor_width_mm: a.widthMil * MIL_TO_MM,
            victim_width_mm: b.widthMil * MIL_TO_MM
          };
        }
      }
    }

    if (closestSameLayer && closestSameLayer.distance_mm < Number(rule.min_mm)) {
      issues.push(makeIssue(
        severity,
        `PCB-SEPARATION-${rule.id}`,
        `${closestSameLayer.aggressor} 与 ${closestSameLayer.victim}（层：${closestSameLayer.layer}）的铜边最小净距约 ${closestSameLayer.distance_mm.toFixed(3)} mm（中心距 ${closestSameLayer.center_distance_mm.toFixed(3)} mm），小于 ${rule.min_mm} mm。`,
        { ...closestSameLayer, limit_mm: Number(rule.min_mm), method: 'same-layer 2D copper-edge clearance' },
        '增大同层间距、减少平行长度，并确认敏感信号具有连续参考地。',
        'heuristic risk'
      ));
    }

    if (closestCrossLayer && closestCrossLayer.distance_mm < Number(rule.min_mm)) {
      issues.push(makeIssue(
        'warning',
        `PCB-CROSS-LAYER-PROJECTION-${rule.id}`,
        `${closestCrossLayer.aggressor}（${closestCrossLayer.aggressor_layer}）与 ${closestCrossLayer.victim}（${closestCrossLayer.victim_layer}）存在跨层投影交叉或近距（2D 铜边投影净距约 ${closestCrossLayer.distance_mm.toFixed(3)} mm）。`,
        { ...closestCrossLayer, limit_mm: Number(rule.min_mm), method: '2D cross-layer copper-edge projection' },
        '跨层投影交叉不等于同层短路，但需确认两层之间有连续参考地隔离并减少平行投影耦合；必要时实测噪声。',
        'heuristic risk'
      ));
    }

    if (!aggressorSegments.length || !victimSegments.length) {
      issues.push(makeIssue('info', `PCB-SEPARATION-${rule.id}-COVERAGE`, '间距规则缺少可比较的走线段。', { aggressor_segment_count: aggressorSegments.length, victim_segment_count: victimSegments.length }, '核对网络名称；焊盘和铜皮需结合渲染图或精细几何核查。'));
    }
  }

  for (const rule of enabledRules(intent.pcb?.symmetry_rules)) {
    if (issues.some((i) => i.id === `PCB-RULE-INVALID-${rule.id}`)) continue;
    if (rule.type !== 'net_length') continue;
    const values = asArray(rule.nets).map((net) => ({ net, length_mm: netMetrics[net]?.track_length_mm })).filter((item) => Number.isFinite(item.length_mm));
    if (values.length < 2) {
      issues.push(makeIssue('info', `PCB-SYMMETRY-${rule.id}-COVERAGE`, '相位对称性规则没有足够的已布线网络。', { values }, '核对三相网络名称。'));
      continue;
    }
    const average = values.reduce((sum, item) => sum + item.length_mm, 0) / values.length;
    const maximumDeviation = Math.max(...values.map((item) => Math.abs(item.length_mm - average) / Math.max(average, 1e-9) * 100));
    if (maximumDeviation > Number(rule.max_deviation_percent)) {
      issues.push(makeIssue(rule.severity || 'warning', `PCB-SYMMETRY-${rule.id}`, `三相走线长度最大偏差 ${maximumDeviation.toFixed(1)}%，超过 ${rule.max_deviation_percent}%。`, { values, average_mm: average, maximum_deviation_percent: maximumDeviation }, '检查三相拓扑和电流路径是否保持相近；电气等长未必是功率板的硬要求，应结合结构判断。', 'heuristic risk'));
    }
  }

  const enabledCount = ['placement_rules', 'net_rules', 'separation_rules', 'symmetry_rules']
    .reduce((sum, key) => sum + enabledRules(intent.pcb?.[key]).length, 0);
  if (!enabledCount) issues.push(makeIssue('info', 'PCB-NO-CUSTOM-RULES', '尚未启用任何 BLDC 自定义布局规则。', {}, '填写 design-intent.yaml 的 pcb 规则并将 enabled 设为 true。'));

  if (intent.review_policy?.require_visual_review !== false && !board.renderPath) {
    issues.push(makeIssue('warning', 'PCB-NO-RENDER', 'PCB 渲染图未生成，无法完成人工/视觉通道复核。', {}, '检查 getCurrentRenderedAreaImage API 和画布是否已打开。'));
  }

  const sorted = applyWaivers(sortIssues(issues), intent);
  const failOn = new Set(intent.review_policy?.fail_on || ['critical', 'error']);
  return {
    kind: 'bldc-pcb-review',
    generated_at: new Date().toISOString(),
    board: board.pcb,
    layers: Object.fromEntries(layers),
    passed: !sorted.some((issue) => !issue.waived && failOn.has(issue.severity)),
    summary: issueSummary(sorted),
    coverage: {
      component_count: components.size,
      line_count: lines.length,
      arc_count: arcs.length,
      via_count: vias.length,
      poured_count: poured.length,
      net_count: Object.keys(netMetrics).length,
      enabled_custom_rules: enabledCount,
      render: board.renderPath || null,
      limitations: [
        'Track length uses LINE and ARC centerlines; pours/regions are not summed.',
        'Separation uses 2D copper-edge clearance proxies (track half-widths subtracted; same-layer vs cross-layer separated) and omits copper pours/pads.',
        'Loop area uses component-centre bounding boxes.',
        'No 3D EM, thermal, cable, enclosure or firmware model is included.'
      ]
    },
    net_metrics: netMetrics,
    issues: sorted
  };
}

function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.intent || !args.snapshot || !args['out-dir']) {
    throw new Error('Usage: node src/check-bldc-layout.mjs --intent design-intent.yaml --snapshot pcb_snapshot.json --out-dir DIR [--board-index 0]');
  }
  const intent = readIntent(args.intent);
  const snapshot = readJson(args.snapshot);
  const result = runPcbReview(intent, snapshot, Number(args['board-index'] || 0));
  ensureDir(args['out-dir']);
  writeJson(path.join(args['out-dir'], 'pcb-review.json'), result);
  const visualLines = result.coverage.render ? [`- ${result.coverage.render}`] : ['- 未生成渲染图。'];
  fs.writeFileSync(path.join(args['out-dir'], 'pcb-review.md'), renderMarkdown('BLDC PCB 布局审查报告', result, [
    { title: '覆盖范围', lines: [`- 器件：${result.coverage.component_count}`, `- 直线走线：${result.coverage.line_count}，圆弧：${result.coverage.arc_count}，过孔：${result.coverage.via_count}，铺铜：${result.coverage.poured_count}`, `- 有测量数据的网络：${result.coverage.net_count}`, `- 已启用自定义规则：${result.coverage.enabled_custom_rules}`] },
    { title: 'PCB 渲染图（需要目视复核）', lines: visualLines },
    { title: '自动检查限制', lines: result.coverage.limitations.map((item) => `- ${item}`) }
  ]), 'utf8');
  process.exitCode = result.passed ? 0 : 2;
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) main();

---
name: hardware-review
description: 统一审核立创 EDA 专业版和 KiCad 的原理图、PCB 与 EMC。用于完整硬件审查、复审、制板前审查，或按需只做原理图、PCB、EMC。原理图阶段生成可追溯的技术 BOM，PCB/EMC 阶段补查缺项并交付黑体 Word 审查报告。
---

# Hardware Review

用户可以直接说「用 $hardware-review 完整审查这个工程」「只审原理图」「只审 PCB」「只审 EMC」或「只查 PCB 和 EMC」。完整审查依次做原理图和 PCB+EMC。PCB+EMC 共用布局取证与报告，独立模式按用户指定范围执行。

| 模式 | 执行入口 | 交付 |
| --- | --- | --- |
| 完整 | 按源工程选择原理图后端，再做 PCB+EMC | 技术 BOM 和一份完整 .docx |
| 原理图 | [立创 EDA 原理图](../lceda-hardware-review/SKILL.md)或 [KiCad 原理图](../kicad/SKILL.md) | 原理图结论、证据和技术 BOM |
| PCB、EMC、PCB+EMC | [pcb-emc-review](../pcb-emc-review/SKILL.md) 对应模式 | 一份该范围的 .docx |

## 运行

完整审查和相关专项审查中，优先选取失效会影响当前决定的功能链，按[关键功能链的裕量核算](references/functional-margin.md)执行。原理图阶段给出工况、限值与初算；PCB 阶段用实际路径更新同一项；报告注明最紧裕量、证据强度及首件验收条件。局部复审只重算受改动影响的链路。

1. 解析用户指定的工程或审查产物、目标板、修订、装配变体和本次要支持的决定（`fab` / `assembly` / `first-article` / `design-question`）。涉及复审时记录前版及历史问题 ID。多板工程须按板分别立项与交接（立创传 `-Board`）。优先用明确指定的文件和已有当前证据。定位后给每次审查选择独立输出目录，并用 `python scripts/review_gate.py init` 初始化 `review-manifest.json`（登记输入 SHA-256），设计文件与现有审查产物保持只读。读取[共用审查方法](../kicad/references/hardware-review-method.md)中的相关章节。
2. **立创 → 净化 KiCad + 原生真值双轨流水线**：立创 `.epro2` 工程优先通过 `../lceda-to-kicad/scripts/epru_extract.py`（或已打开的 GUI 会话）取得原生快照、`pcb_protel2.net`、`pad_truth.json` 与 `native-cad-warnings.json`；凡有配套或转换出的 KiCad 工程，先在工作目录运行 `../lceda-to-kicad/scripts/sanitize_kicad_project.py`（修复 1 µm 伪通孔、`Short-Symbol` 拆网、大小写裂网与空属性）并通过 `netlist_parity.py lceda-vs-kicad` 一致性门禁后，再调用 [KiCad](../kicad/SKILL.md) 与 [EMC](../emc/SKILL.md) 全套深度几何/DRC/EMC 分析器。只有纯 KiCad 工程时，直接走 [KiCad](../kicad/SKILL.md) 流程。按[技术 BOM 协议](references/technical-bom.md)运行 `technical_bom.py seed`（若原理图漏填 MPN/LCSC 而用户提供了导出 BOM，传入 `--merge-bom BOM.xlsx` 自动回填并在 `inventory_warnings` 留痕）生成 `technical-bom.json/.csv`。运行 `python scripts/rail_stress_check.py` 交叉核查稳态/瞬态应力、TVS 关断与钳位配合及未声明浮空节点；运行 `python scripts/margin_calc.py` 计算关键功能链最坏情况裕量与临界参数。用 `review_gate.py record-stage` 记录消费文件哈希。
3. 将原理图结论、网表和技术 BOM 交给 PCB+EMC。对立创工程运行 `python scripts/netlist_parity.py lceda-sch-pcb` 核对原理图网表与 PCB 焊盘是否同步并列出独立无位号焊盘；多板工程运行 `netlist_parity.py board-to-board --map interface.yaml --netlist-a ... --netlist-b ... --pcb-a ... --pcb-b ...` 同时核对逐针电气域（异压、地域冲突与未经 `allow_pair` 授权的异名信号直接按 `error` 阻断）与 **3D 机械叠放关系**（`stacking.mode` 支持 `top-to-bottom` / `bottom-to-top` / `vertical` 上下叠放：自动阻断连接器同在 Top/Bottom 面的插合冲突、`> xy_tolerance_mm` 的孔位错位与奇偶排镜像，叠高暂未确认时将 `mated_height_mm` 留空以输出 `B2B-Z-CLEARANCE-UNCONFIRMED` 待确认告警）。涉及改版、局部铜间距、泪滴、盘中孔或制板放行时，按[PCB 量测与放行复核](references/pcb-evidence-and-release.md)补齐关键项的量测、复验和阶段结论，制造文件用 `analyze_gerbers.py` 复核（自动剔除重叠拆分的过孔钻孔文件，避免孔数翻倍误报）。
4. PCB 或 EMC 发现参数缺项时，在同一次任务内按协议调用原理图技能的「元件参数补查」。用更新 BOM 重审受影响的结论，记录来源、工况和未解决的缺项。适用于同类器件的字段通过助手记入用户级字段目录（可通过 `HARDWARE_REVIEW_PROFILE` 环境变量或 `--profile` 指定跨平台路径，未设置时兼容 `~/.codex`），后续 BOM 自动显示。补查不要求重跑完整原理图审查，但须重跑受影响的应力/裕量检查并用 `review_gate.py` 检查产物是否过期。
5. **反证复核与放行门禁**：在写报告首页前，执行 `python scripts/review_gate.py collect` 合并各阶段发现到 `findings.json`（复审传入 `--prev-findings` 生成变更对比），并由 `gate-summary.json` 计算放行结论与必查覆盖矩阵。对每条进入首页的阻断项，必须先用原生对象、物理层别、跨层投影和网表拓扑做一次**反证尝试**，排除跨层误判、转换假象或已记录例外后再写入结论。
6. PCB 阶段统一出报告。完整模式将原理图、PCB、EMC 汇总进一份可编辑 Word `.docx`。优先使用 `scripts/render_word_report.py`（纯标准库 OOXML，支持 `--font-preset modern` 微软雅黑+Segoe UI 舒展版式与 `--font-preset simhei` 全黑体预设，并可用 `--render-qa` 调用本机 Word/LibreOffice + `pdftoppm` 逐页渲染检查）或 documents 技能完成生成。若未安装本地 PDF/图像渲染环境，须向用户如实说明缺口，不得谎称已完成逐页渲染检查。原始证据图保留原貌，以审查修订和日期命名并逐页检查后交付。独立原理图模式可以按用户要求另出 Word。

编写面向用户的完整、专项或复审报告时，按[审查手册写作与图表规范](references/report-writing.md)组织首页、问题说明和证据明细。交付前用首页判断下一步，再从重要问题核对器件位置、原因、处理动作和验收依据。只有报告、截图、转换工程或部分制造文件时，逐项标明覆盖与置信度。旧报告中的数值和操作建议按来源记录，执行范围由当前用户请求决定。读写审查产物与技术 BOM 由当前任务完成。用户级字段目录仅保存类别和字段键。

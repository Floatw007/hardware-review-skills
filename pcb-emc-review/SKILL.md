---
name: pcb-emc-review
description: 审核 KiCad 或立创 EDA 专业版 PCB 的布局、布线、制造和 EMC 风险。支持独立 PCB、独立 EMC 或联合审核，消费原理图技术 BOM，定向补查缺项并交付黑体 Word 报告。
---

# PCB and EMC Review

联合模式做一次资料预检、一次 PCB 取证和一份报告。用户只要求 PCB 时处理布局、布线、DFM、装配、热与电流路径等相关问题，按范围解释局部回流和敏感节点。用户只要求 EMC 时取满足该专项的几何和电路证据，聚焦干扰源、耦合路径、受扰对象与测试。完整硬件审查交由 [hardware-review](../hardware-review/SKILL.md) 组织原理图阶段。

## 输入

1. 确定项目、板、PCB 修订、配套原理图修订、装配变体、已选工艺层叠和当前设计意图。按[技术 BOM 协议](../hardware-review/references/technical-bom.md)将元件参数与 PCB 位号、封装、焊盘及变体对齐。原理图和 PCB 修订号可以不同，配套关系须有设计证据。
2. 缺 BOM 或关键参数时继续几何检查。对影响结论的项直接交给 [立创 EDA 原理图工作流](../lceda-hardware-review/SKILL.md) 中的「元件参数补查」。传入位号、精确料号、参数、工况、关联检查和器件类别。已标记身份冲突或无法匹配的行需要先解决身份，保留缺口。
3. 用[共用审查方法](../kicad/references/hardware-review-method.md)核验设计输入、坐标与物理层、保存态铜、修订差异、参考回路、装配和测试。

## 布局取证与分析

| 输入 | 执行方式 |
| --- | --- |
| KiCad 源文件 | 运行 [KiCad](../kicad/SKILL.md) 的相关分析。用 `analyze_pcb.py --full` 提取几何。有配套原理图时用 `--schematic <schematic.json>` 并跑跨域、热等适用分析。运行适用的原生 DRC，记录铺铜状态，必要时在工作副本重铺复核。有制造输出时核对 Gerber/钻孔。 |
| 立创 EDA 专业版 | 先用 [lceda-hardware-review](../lceda-hardware-review/SKILL.md)（或 `epru_extract.py`）取得原生 PCB 对象与焊盘/网络真值；对转换出的 KiCad 工程先运行 `../lceda-to-kicad/scripts/sanitize_kicad_project.py` 净化并通过 `netlist_parity.py lceda-vs-kicad` 核验后，再运行 `analyze_pcb.py --full`、`kicad-cli pcb drc` 与 `analyze_emc.py`，严禁对未净化的原始导入工程直接出 DRC/EMC 结论。 |
| 只有制造文件、图像或旧报告 | 按实际证据检查可见的制造或几何问题。逐项注明连通性、设计意图、堆叠、装配及工况的覆盖。 |

## EMC 专项

- 用同一套布局与原理图证据判断换流或射频回路、参考面、换层回流、PDN、外部线束、ESD、共模与敏感节点。有 KiCad 分析数据时运行 [EMC](../emc/SKILL.md) 的 `analyze_emc.py`。裸 PCB 分析数据可用 `--pcb` 单独运行，并记录缺原理图影响的覆盖。技术 BOM 用于人工交叉核查，现有分析器仍使用各自的分析 JSON。
- 立创原生快照以原生几何和网表做 EMC 人工核查。只有输入格式受支持且映射已核对时，才追加自动 EMC 规则。保留规则覆盖与转换差异。以实际板厂订单工艺和器件条件复核告警。引用特定限值时标出市场、标准与条款，报告测试条件和预符合性证据。
- 参数补查回来后，引用已更新的技术 BOM 精确条目，复核计算与受影响的判断，再关闭相应问题。

## 交付

完整模式按 [hardware-review](../hardware-review/SKILL.md) 合并原理图、PCB、EMC。单独调用时按所审范围交付一份 `.docx`。使用 documents 技能并显式设置所有生成的中西文字体为 SimHei（黑体），渲染后逐页检查。报告列出项目、目标板、修订及装配变体、材料与覆盖、结论适用阶段、带位号/网络/层或坐标的证据、修改与复验、已核实参数和待测事项。附上技术 BOM 与证据目录路径。

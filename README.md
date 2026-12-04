# hardware-review-skills

一套面向 **嘉立创 EDA 专业版（JLCEDA / EasyEDA Pro `.epro2`/`.epro`）** 与 **KiCad（8/9/10）** 工程的端到端自动化硬件审查 Agent Skill 套件，覆盖从原理图网表、技术 BOM、电源轨应力、关键功能链裕量核算、双板 3D 叠放校验、PCB/EMC 布局布线到正式 Word（`.docx`）评审报告交付的完整闭环。

## 核心能力

- **零 GUI 离线真值提取（`lceda-to-kicad/scripts/epru_extract.py`）**：直接解析 `.epro2` / `.epru` 归档，按子板导出 `schematic.json`、`pcb.json`、`pcb_protel2.net`、`pad_truth.json` 与 `native-cad-warnings.json`，自动识别大小写分裂网络、Multi-Layer 1 µm 微孔异常、`Short-Symbol` 虚拟短接符及空 MPN/Value 器件。
- **LCEDA → 净化 KiCad 双轨流水线（`lceda-to-kicad/scripts/sanitize_kicad_project.py`）**：自动修复原始导入工程中的 1 µm 伪通孔还原 SMD 与 `(attr smd|through_hole)`、桥接 `Short-Symbol` 虚拟短接符并留痕单点接地意图、合并大小写分裂网络并回填 BOM 属性，通过 `netlist_parity.py lceda-vs-kicad` 一致性门禁后再送入 KiCad DRC 与 EMC 分析。
- **技术 BOM、应力与裕量自动化核验（`hardware-review/scripts/`）**：
  - `technical_bom.py`：提取可追溯技术 BOM，支持 `--merge-bom BOM.xlsx/csv` 自动补全空 MPN/LCSC 并留痕冲突。
  - `rail_stress_check.py`：稳态/瞬态耐压降额检查、TVS 关断电压与钳位协同核查、未声明浮空/开关节点告警。
  - `margin_calc.py`：关键功能链最坏情况裕量核算（时钟负载电容、ADC 量程、LDO 压差、功率热耗等）。
  - `netlist_parity.py`：原理图-PCB 网表一致性核对与**双板 3D 机械叠放 + 逐针电气域校验**（异名信号默认 `error` 阻断，自动检查同面插合冲突、孔位 XY 错位与 Z 向净空）。
  - `review_gate.py`：跨阶段哈希追溯与放行门禁汇总。
- **PCB / Gerber / EMC 深度分析（`kicad/` + `emc/`）**：全板几何解析、自动去重子集过孔钻孔文件、铜边净距（扣除两侧半线宽）与 EMC 规则筛查。
- **零依赖 Word 报告生成器（`hardware-review/scripts/render_word_report.py`）**：纯 OOXML 生成专业排版 `.docx` 报告，内置 **`modern`（微软雅黑 + Segoe UI，1.42 倍舒展行距）** 与 **`simhei`（全黑体）** 双预设，并支持 `--render-qa` 调用本机 Word/LibreOffice + `pdftoppm` 逐页渲染复核。

## 技能目录结构

| 目录 | 职责与核心入口 |
| --- | --- |
| [`hardware-review`](hardware-review/SKILL.md) | 顶层总控流程：门禁初始化、技术 BOM、应力/裕量核算、双板 3D 校验、反证复核与 Word 交付。 |
| [`lceda-hardware-review`](lceda-hardware-review/SKILL.md) | 嘉立创原生原理图/PCB/BLDC 布局取证与自动化规则检查（`scripts/run-review.ps1`，支持离线 `.epro2` 自动回退）。 |
| [`lceda-to-kicad`](lceda-to-kicad/SKILL.md) | `.epro2`/`.epro` 离线真值提取（`epru_extract.py`）、旧版拆板（`split_epro.py`）与 KiCad 自动净化流水线（`sanitize_kicad_project.py`）。 |
| [`pcb-emc-review`](pcb-emc-review/SKILL.md) | 联合 PCB 几何、DFM、射频/回流与 EMC 专项评审。 |
| [`kicad`](kicad/SKILL.md) | KiCad 原理图、PCB、Gerber/钻孔与热分析器套件（`scripts/`）。 |
| [`emc`](emc/SKILL.md) | 独立 EMC 风险规则引擎（`scripts/analyze_emc.py`）。 |
| [`documents`](documents/SKILL.md) | Word 文档排版与逐页视觉 QA 规范。 |

## 快速开始

### 1. 安装为 Agent Skill / Plugin

将本仓库克隆到您的 Agent 技能或插件目录（支持 Antigravity / Codex / Claude Code）：

```bash
git clone https://github.com/<your-username>/hardware-review-skills.git
```

- **Antigravity**：放入 `~/.gemini/config/plugins/hardware-review-skills/` 或项目 `.agents/skills/` 目录即可自动发现。
- **Node 依赖（仅 `lceda-hardware-review` 需要）**：在 `lceda-hardware-review/` 下运行 `npm install`（或 Windows 下执行 `scripts/setup.ps1`）。

### 2. 典型使用方式

直接向 Agent 下达自然语言指令：

> 使用 `hardware-review` 对 `project.epro2` 执行完整硬件评审，输出关键功能链裕量核算、反证记录与美化版 Word 评审报告。

或直接调用命令行工具：

```bash
# 1) 离线列出并提取 .epro2 子板原生真值
python lceda-to-kicad/scripts/epru_extract.py path/to/project.epro2 --list
python lceda-to-kicad/scripts/epru_extract.py path/to/project.epro2 --board MainBoard --out-dir work/native

# 2) 净化原始导出的 KiCad 工程
python lceda-to-kicad/scripts/sanitize_kicad_project.py raw_kicad_dir --out-dir work/sanitized_kicad --epro2 path/to/project.epro2 --board MainBoard

# 3) 生成技术 BOM 与运行应力核查
python hardware-review/scripts/technical_bom.py seed work/native/schematic.json --format lceda --project MyProj --board MainBoard --revision v1.0 --variant Default --out-dir work/review
python hardware-review/scripts/rail_stress_check.py --bom work/review/technical-bom.json --netlist work/native/pcb_protel2.net --intent design-intent.yaml --out-dir work/review/stress

# 4) 生成美化版 Word (.docx) 评审报告
python hardware-review/scripts/render_word_report.py --spec report_spec.json --out work/review/report.docx --font-preset modern
```

## 运行自动化测试

```bash
# Python 单元测试（70+ 用例）
python -m pytest hardware-review/test/test_hardware_review_tools.py emc/scripts/test_analyze_harmonic_limits.py -q

# Node.js 单元测试（lceda-hardware-review）
cd lceda-hardware-review && npm test
```

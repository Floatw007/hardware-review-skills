# hardware-review-skills

[![Skills](https://img.shields.io/badge/Agent_Skills-7_Modules-1E3A5F)](./plugin.json)
[![EDA](https://img.shields.io/badge/EDA-JLCEDA_Pro_%7C_KiCad_8--10-2E7D32)](#核心能力)
[![Tests](https://img.shields.io/badge/Tests-84_Passed_(75_Py_+_9_Node)-15803D)](#运行自动化测试)

一套面向 **嘉立创 EDA 专业版（JLCEDA / EasyEDA Pro `.epro2`/`.epro`）** 与 **KiCad（8 / 9 / 10）** 工程的端到端自动化硬件审查 Agent Skill 套件。覆盖从 **原理图网表、技术 BOM、电源轨应力、关键功能链裕量核算、双板 3D 机械叠放校验、PCB/Gerber/EMC 审查** 到 **专业排版 Word（`.docx`）评审报告交付** 的完整工程闭环。

---

## 整体审查流水线

```mermaid
flowchart LR
    A[".epro2 / .epro / KiCad 工程"] --> B["离线原生真值提取<br/>epru_extract.py"]
    A --> C["KiCad 自动净化<br/>sanitize_kicad_project.py"]
    B --> D["原理图与技术 BOM<br/>technical_bom.py"]
    C --> E["网表一致性门禁<br/>netlist_parity.py"]
    B --> E
    D --> F["电源轨应力 & 裕量核算<br/>rail_stress_check.py / margin_calc.py"]
    E --> G["PCB / Gerber / EMC & 3D 叠放<br/>analyze_pcb.py / analyze_emc.py"]
    F --> H["反证复核与放行门禁<br/>review_gate.py"]
    G --> H
    H --> I["美化版 Word 报告 + 逐页渲染 QA<br/>render_word_report.py"]
```

---

## 核心能力

- **零 GUI 离线真值提取（`lceda-to-kicad/scripts/epru_extract.py`）**：直接解析 `.epro2` / `.epru` 归档，无需打开嘉立创客户端或外部脚本权限；按子板导出 `schematic.json`、`pcb.json`、`pcb_protel2.net`、`pad_truth.json` 与 `native-cad-warnings.json`，自动识别大小写分裂网络、Multi-Layer 1 µm 微孔异常、`Short-Symbol` 虚拟短接符及空 MPN/Value 器件。
- **LCEDA → 净化 KiCad 双轨流水线（`lceda-to-kicad/scripts/sanitize_kicad_project.py`）**：自动修复原始导入工程中的 1 µm 伪通孔还原 SMD 与 `(attr smd|through_hole)`、桥接 `Short-Symbol` 虚拟短接符并留痕单点接地/开尔文采样意图、合并大小写分裂网络并回填 BOM 属性，通过 `netlist_parity.py lceda-vs-kicad` 一致性门禁后再进入 KiCad DRC 与 EMC 分析。
- **技术 BOM、应力与功能链裕量核算（`hardware-review/scripts/`）**：
  - `technical_bom.py`：生成可追溯技术 BOM，支持 `--merge-bom BOM.xlsx/csv` 自动补全空 MPN/LCSC 并在 `inventory_warnings` 留痕冲突。
  - `rail_stress_check.py`：稳态/瞬态耐压降额检查、TVS 关断电压（$V_{RWM}$）与钳位电压（$V_C$）协同核查、未声明浮空/开关节点告警。
  - `margin_calc.py`：关键功能链最坏情况裕量核算（晶振负载电容、ADC 量程饱和、LDO 压差、功率热耗、MOSFET/TVS 应力等）。
  - `netlist_parity.py`：原理图-PCB 网表核对，以及**双板 3D 机械叠放 + 逐针电气域校验**（未经 `allow_pair` 授权的异名信号默认 `error` 阻断，自动检查同面插合冲突、孔位 XY 错位与 Z 向净空）。
  - `review_gate.py`：跨阶段输入哈希追溯、放行门禁汇总与复审变更对比。
- **PCB / Gerber / EMC 深度分析（`kicad/` + `emc/`）**：全板几何提取、铜边净距（扣除两侧半线宽）、自动去重重叠拆分的过孔钻孔文件（避免孔数翻倍误报）、以及 18 类 EMC 风险规则筛查。
- **零外部依赖 Word 报告生成器（`hardware-review/scripts/render_word_report.py`）**：纯 Python 标准库生成 OOXML `.docx` 报告，内置 **`modern`（微软雅黑 + Segoe UI，1.42 倍舒展行距）** 与 **`simhei`（全黑体）** 双预设，并支持 `--render-qa` 调用本机 Word/LibreOffice + `pdftoppm` 逐页渲染复核。

---

## 各主流 AI 智能体接入指南

本套件遵循通用 `SKILL.md` 渐进式披露规范，支持所有主流 AI 编程/工程智能体：

### 1. Antigravity（AGY）

- **方式 A：全局插件安装（推荐，所有工作区自动生效）**
  将本仓库组织到 `~/.gemini/config/plugins/hardware-review-skills/`，并把 7 个子技能目录放入 `skills/` 下：
  ```powershell
  # Windows PowerShell 示例
  git clone https://github.com/Floatw007/hardware-review-skills.git "$env:USERPROFILE\hardware-review-skills-src"
  $dst = "$env:USERPROFILE\.gemini\config\plugins\hardware-review-skills"
  New-Item -ItemType Directory -Force -Path "$dst\skills" | Out-Null
  Copy-Item "$env:USERPROFILE\hardware-review-skills-src\plugin.json","$env:USERPROFILE\hardware-review-skills-src\README.md" $dst
  foreach ($s in @("hardware-review","lceda-hardware-review","lceda-to-kicad","pcb-emc-review","kicad","emc","documents")) {
    Copy-Item -Recurse -Force "$env:USERPROFILE\hardware-review-skills-src\$s" "$dst\skills\$s"
  }
  ```
- **方式 B：仅当前项目启用**
  将 7 个子技能目录放入项目根目录的 `.agents/skills/` 下，Antigravity 会自动发现。

### 2. OpenAI Codex CLI

Codex 自动发现 `~/.codex/skills/<skill>/SKILL.md`（全局）或项目根目录 `.codex/skills/<skill>/SKILL.md`：

```bash
git clone https://github.com/Floatw007/hardware-review-skills.git /tmp/hw-skills
mkdir -p ~/.codex/skills
for s in hardware-review lceda-hardware-review lceda-to-kicad pcb-emc-review kicad emc documents; do
  cp -r /tmp/hw-skills/$s ~/.codex/skills/$s
done
```

随后在 Codex 对话中直接用 `$hardware-review`、`$lceda-to-kicad` 或 `$pcb-emc-review` 触发。

### 3. Claude Code

Claude Code 支持全局 `~/.claude/skills/` 与项目级 `.claude/skills/`：

```bash
git clone https://github.com/Floatw007/hardware-review-skills.git /tmp/hw-skills
mkdir -p ~/.claude/skills
for s in hardware-review lceda-hardware-review lceda-to-kicad pcb-emc-review kicad emc documents; do
  cp -r /tmp/hw-skills/$s ~/.claude/skills/$s
done
```

也可在项目的 `CLAUDE.md` 中添加一行指引：
> 硬件原理图、PCB、EMC 评审与嘉立创转 KiCad 任务，请先阅读并严格执行 `~/.claude/skills/hardware-review/SKILL.md`。

### 4. Cursor / Windsurf / Cline / 通用 Agent

对于不自动扫描 `SKILL.md` 的编辑器或智能体：
1. 将本仓库克隆到本地固定目录（如 `~/skills/hardware-review-skills`）；
2. 在项目的 `AGENTS.md`、`.cursor/rules/hardware-review.mdc` 或对话首条消息中直接引用入口文件：
   > 请先阅读 `~/skills/hardware-review-skills/hardware-review/SKILL.md`，严格按其流程对我的工程执行只读硬件评审，并调用仓库内脚本完成网表、BOM、应力与报告生成。

---

## 实战提示词模板（Prompt Cookbook）

安装完成后，可直接复制以下自然语言指令驱动智能体：

1. **完整硬件评审 + Word 报告交付**
   > 使用 `hardware-review` 对 `path/to/board.epro2` 执行完整制板前评审：提取原生真值、生成技术 BOM、核算关键功能链裕量、反证排除误报，并输出一份微软雅黑 + Segoe UI 排版的 Word 评审报告。
2. **结合固件源码做软硬件交叉核查**
   > 请评审 `path/to/foot_sensor.epro2`（最新版本子板），同时对照 `path/to/firmware/` 中的引脚定义、ADC 衰减配置与低功耗睡眠逻辑，检查是否存在引脚错配、ADC 饱和或静态漏电问题。
3. **双板上下叠放（Board-to-Board）电气 + 3D 干涉校验**
   > 对 `project.epro2` 中的 `PowerBoard` 与 `MainBoard` 执行双板上下叠放评审，用 `netlist_parity.py board-to-board` 核查排针逐针信号映射、同面插合冲突、孔位 XY 偏差与 Z 向器件高度干涉。
4. **嘉立创 `.epro2` 迁移并净化为可编辑 KiCad 工程**
   > 按 `lceda-to-kicad` 流程对原始导出的 KiCad 工程执行自动净化（修复 1 µm 伪通孔、`Short-Symbol` 虚拟短接与大小写裂网），并用 `netlist_parity.py lceda-vs-kicad` 验证拆网=0、并网=0。
5. **仅输出纯黑体 Word 报告**
   > 将当前评审结论按 `hardware-review/scripts/render_word_report.py --font-preset simhei` 生成全黑体 Word（`.docx`）文档，并逐页渲染检查排版。

---

## 环境要求与依赖

| 模块 | 必需环境 | 可选增强环境 |
| --- | --- | --- |
| **核心审查与报告生成**（`hardware-review` / `lceda-to-kicad` / `kicad` / `emc`） | **Python 3.10+**（`render_word_report.py` 与离线提取器零第三方依赖） | `openpyxl`（解析 `.xlsx` 外部 BOM）、`matplotlib` / `Pillow`（生成工程对比图） |
| **立创原生规则引擎**（`lceda-hardware-review`） | **Node.js 18+**（运行 `npm install` 或 `scripts/setup.ps1` 安装 `yaml`） | 嘉立创 EDA 专业版客户端（在线导出时使用；离线 `.epro2` 可免客户端） |
| **KiCad 深度 DRC / 转换核对** | **KiCad 8 / 9 / 10**（含 `kicad-cli`） | KiCad MCP Server |
| **Word 逐页视觉 QA 渲染** | — | Windows 本机 **Microsoft Word**（`pywin32`）或 **LibreOffice (`soffice`)** + `pdftoppm` |

---

## 技能目录结构

| 目录 | 职责与核心入口 |
| --- | --- |
| [`hardware-review`](hardware-review/SKILL.md) | 顶层总控流程：门禁初始化、技术 BOM、应力/裕量核算、双板 3D 校验、反证复核与 Word 报告生成（`scripts/render_word_report.py`）。 |
| [`lceda-hardware-review`](lceda-hardware-review/SKILL.md) | 嘉立创原生原理图/PCB/BLDC 布局取证与规则检查（`scripts/run-review.ps1`，支持离线 `.epro2` 自动回退与 PowerShell 5.1+）。 |
| [`lceda-to-kicad`](lceda-to-kicad/SKILL.md) | `.epro2`/`.epro` 离线真值提取（`epru_extract.py`）、旧版拆板（`split_epro.py`）与 KiCad 自动净化流水线（`sanitize_kicad_project.py`）。 |
| [`pcb-emc-review`](pcb-emc-review/SKILL.md) | 联合 PCB 几何、DFM、射频/回流与 EMC 专项评审。 |
| [`kicad`](kicad/SKILL.md) | KiCad 原理图、PCB、Gerber/钻孔与热分析器套件（`scripts/`）。 |
| [`emc`](emc/SKILL.md) | 独立 EMC 风险规则引擎（`scripts/analyze_emc.py`）。 |
| [`documents`](documents/SKILL.md) | Word 文档排版与逐页视觉 QA 规范。 |

---

## CLI 命令行速查

```bash
# 1. 离线列出并提取 .epro2 子板原生真值
python lceda-to-kicad/scripts/epru_extract.py path/to/project.epro2 --list
python lceda-to-kicad/scripts/epru_extract.py path/to/project.epro2 --board MainBoard --out-dir work/native

# 2. 自动净化原始导出的 KiCad 工程（不改动原目录）
python lceda-to-kicad/scripts/sanitize_kicad_project.py raw_kicad_dir \
  --out-dir work/sanitized_kicad --epro2 path/to/project.epro2 --board MainBoard

# 3. 核对原生网表与净化 KiCad 网表一致性
python hardware-review/scripts/netlist_parity.py lceda-vs-kicad \
  --lceda-netlist work/native/pcb_protel2.net --kicad-xml work/sanitized.xml --out-dir work/parity

# 4. 生成技术 BOM（支持合并外部 Excel BOM）与电源轨应力核查
python hardware-review/scripts/technical_bom.py seed work/native/schematic.json \
  --format lceda --project MyProj --board MainBoard --revision v1.0 --variant Default \
  --merge-bom BOM.xlsx --out-dir work/review
python hardware-review/scripts/rail_stress_check.py \
  --bom work/review/technical-bom.json --netlist work/native/pcb_protel2.net \
  --intent design-intent.yaml --out-dir work/review/stress

# 5. 生成美化版 Word (.docx) 评审报告（可选 --render-qa 输出逐页 PNG）
python hardware-review/scripts/render_word_report.py \
  --spec report_spec.json --out work/review/report.docx --font-preset modern
```

---

## 运行自动化测试

```bash
# Python 单元测试（75 项用例）
python -m pytest hardware-review/test/test_hardware_review_tools.py emc/scripts/test_analyze_harmonic_limits.py -q

# Node.js 单元测试（9 项用例，需先在 lceda-hardware-review 下 npm install）
cd lceda-hardware-review && npm test
```

---

## 安全边界与常见问题（FAQ）

- **会不会修改我的原始工程文件？**
  不会。全流程严格保持用户原始 `.epro2` / `.kicad_*` / Gerber / BOM 文件只读，所有中间产物、净化副本与报告均写入独立工作目录。
- **为什么强调“反证复核”？**
  EDA 格式转换或离线提取容易产生伪通孔、单焊盘缺失或跨层投影误报。流程强制要求在将问题写入报告首页前，必须用原生对象、物理层别与网表拓扑完成一次反证尝试，避免拿工具假象误导改板决策。
- **没有安装 `python-docx` 也能生成 Word 报告吗？**
  可以。`hardware-review/scripts/render_word_report.py` 直接生成标准 OOXML `.docx`，仅依赖 Python 标准库。

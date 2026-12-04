---
name: lceda-to-kicad
description: 将嘉立创 EDA 专业版工程导入为可编辑的 KiCad 工程，保留原理图、PCB 和本地工程库，并按用户指定范围核对迁移结果。用于迁移 .epro、.epro2 或专业版项目归档，也用于重跑已有的导入。单纯评审嘉立创原工程使用硬件评审流程。
---

# 嘉立创 EDA 专业版导入 KiCad

1. 确认源工程、目标目录和要检查的板。默认迁移全部有设计内容的板，只对用户选定的板做深入核对。源工程作为基准，在独立目录生成结果，避免覆盖已有工程。区分空拼板文档与有内容的拼板，报告有内容的拼板能否迁移。
2. 用 KiCad MCP 的 `kicad_system(get_version)` 或 `kicad-cli version` 确认实际安装版本。检查 ZIP 目录。`project.json` 和 `SHEET/`、`PCB/` 是已验证可导入的旧版归档。`project2.json` 和 `.epru` 是新版归档。本机 KiCad 10.0.8 已验证新版归档不能直接导入，先用嘉立创专业版另存为旧版 `.epro`。其他版本以实际支持为准，切勿靠改后缀转换。导出与配置细节见[工具与兼容性](references/tools.md)。
3. 在 **KiCad 工程管理器**使用 **文件 → 导入非 KiCad 工程 → EasyEDA (JLCEDA) Pro Project**。多板工程可在导入器中选板，分别导入到独立的空目录。若需可重复地拆分旧版归档，使用 `python scripts/split_epro.py SOURCE.epro OUTPUT_DIR --board 板名`。省略 `--board` 会尝试拆出所有清单中完整配对的板。可用 `--list` 查看板名与 ID。拆分包保留库资源，仅作中间文件。
4. 使用 KiCad 10.0.x 迁移 `.epro2` 时：
   - **原生真值离线提取（无需打开 GUI 或外部脚本权限）**：先运行 `python scripts/epru_extract.py SOURCE.epro2 --list` 查看全部子板，再按目标板运行 `python scripts/epru_extract.py SOURCE.epro2 --board 板名 --out-dir 原生真值目录`，一次性导出 `schematic.json`、`pcb.json`、`pcb_protel2.net`、`pad_truth.json` 与 `native-cad-warnings.json`（自动识别大小写网络冲突、Multi-Layer 1 µm 微孔异常与 `Short-Symbol` 虚拟短接符）。
   - 若旧版 `.epro` 在导入前发现源无孔焊盘被加了 1 µm 孔，可先用 [焊盘预处理流程](references/prepare-epro.md) 生成单板 `.epro`；若已生成原始 KiCad 工程（含 `.kicad_sch`、`.kicad_pcb`、`.pretty`），必须先在独立副本目录运行 **KiCad 自动净化流水线**：
     `python scripts/sanitize_kicad_project.py 原始KiCad目录 --out-dir 净化KiCad目录 --epro2 SOURCE.epro2 --board 板名 [--merge-bom BOM.xlsx]`
     自动修复 1 µm 伪通孔还原 SMD 与 `(attr smd|through_hole)`、桥接原理图 `Short-Symbol`（`?`）虚拟短接符并统一网络别名、合并大小写分裂网络（如 `DRV_nFAULT`/`DRV_NFAULT`），并回填 `MPN`/`LCSC`/`Value` 字段，同时输出 `sanitization-report.json/.md` 记录被折叠的单点接地/开尔文采样意图。
5. 分别保存导入后打开的原理图与 PCB，确认每个工程已有 `.kicad_pro`、`.kicad_sch`、`.kicad_pcb`，并保留项目生成的符号库、封装库和库表。仅导 PCB 时可调用 `kicad-cli pcb import -o 输出.kicad_pcb 输入.epcb` 或 MCP 的 `kicad_board_export(operation="import", format="auto")`。完整工程使用工程管理器，因为 PCB 导入工具只产生板文件。
6. 对净化后的 KiCad 副本运行 `kicad-cli sch export netlist --format kicadxml`、`kicad-cli sch erc` 与 `kicad-cli pcb drc`，并用 `python ../hardware-review/scripts/netlist_parity.py lceda-vs-kicad --lceda-netlist 原生真值目录/pcb_protel2.net --kicad-xml 净化网表.xml --out-dir 对比输出` 自动按 `(位号, 引脚)` 集合验证拆网=0、并网=0、大小写裂网=0。原始导入工程与 `sanitization-report.json` 共同保留作为转换审计证据，禁止直接把未净化的原始导入结果送入下游 DRC/EMC 报告。详见[核对与常见差异](references/verification.md)。
7. 交付可打开的 `.kicad_pro` 路径、核对范围、修复项与未解决项。区分文件已转换、网表已核对与制造规则已通过。

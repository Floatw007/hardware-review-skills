# 工具与兼容性

## 从 .epro2 获得可导入的 .epro

- 用嘉立创 EDA 专业版打开源项目或本地副本。在「文件 → 另存为本地」中选择旧版专业版工程格式（`.epro`，可显示为 V2.2）。若用户的归档已经含 `project.json` 和旧版文档目录，直接使用该归档。
- 支持桌面 CLI 的嘉立创专业版可以在与源工程副本对应的会话中，通过官方扩展 API 调用 `await eda.sys_FileManager.getProjectFile('export', undefined, 'epro')`，然后把返回的 File 保存到本地。先确认会话当前工程确实对应用户输入，处理 `undefined`，并用 ZIP CRC 和文档清单校验。未提供对应权限或接口时走界面另存为。
- 已验证环境为嘉立创 EDA 专业版 4.1.78 和 KiCad 10.0.8。旧版归档格式细节以导出的文件清单为准。拆分脚本针对具有 `boards`、`schematics`、`pcbs` 的旧版项目，其中文档路径形如 `SHEET/<原理图ID>/<图页ID>.esch` 和 `PCB/<PCB ID>.epcb`。未支持的结构走完整归档导入器选板。
- [嘉立创客户端导出说明](https://prodocs.lceda.cn/cn/faq/client/index.html)
- [嘉立创工程导出 API](https://prodocs.easyeda.com/en/api/reference/pro-api.sys_filemanager.getprojectfile.html)
- [KiCad 工程管理器](https://docs.kicad.org/10.0/en/kicad/kicad.html#importing-a-project-from-another-eda-tool)

## KiCad MCP

优先复用已注册的 `kicad`。用 `codex mcp get kicad` 查看注册项，并用 MCP 实际调用 `kicad_system(operation="get_version")` 确认服务与 KiCad 均可达。当前会话未加载新注册工具时，可开启新会话，或用独立 stdio MCP 客户端验证初始化和工具调用。

本机 KiCad 根目录为 `D:\kicad`。目标路径按实际安装位置填写。若用户授权配置并使用 `kicad-eda-mcp`，已验证组合为独立 Python 环境中的 `kicad-eda-mcp==0.1.0`、`mcp==1.30.0` 和 `fastmcp==2.14.7`。复用现有可用服务，安装新服务前先核对包来源与当前依赖。用 `pip check` 检查独立环境。在该服务上，Windows 参数如下，最后一个绝对路径需替换为已安装的入口。

```powershell
codex mcp add kicad --env 'KICAD_BIN_PATH=D:\kicad\bin\kicad.exe' --env 'KICAD_CLI_PATH=D:\kicad\bin\kicad-cli.exe' --env 'KICAD_PYTHON_PATH=D:\kicad\bin\python.exe' --env 'PYTHONUTF8=1' -- 'C:\实际路径\Scripts\kicad-eda-mcp.exe' --auto-launch off
```

通过已加载工具的实际参数定义调用 MCP。此服务用于验证的操作为：

- `kicad_schematic` 的 `export_netlist`，用 `fmt="kicadxml"` 并指定输出文件。另用 `erc` 导出原理图规则检查。
- `kicad_board_check` 的 `drc`，设置 `schematic_parity=true`，保存 JSON 报告。诊断重铺铜时另跑一次，设置 `refill_zones=true` 且保持 `save_board=false`。
- `kicad_board_export` 的 `stats` 用于核对焊盘、过孔与板框。旧版归档的 `import` 可单独转换 PCB，须使用单板归档或确认选定的 PCB。

若 MCP 已检查但缺少完整工程导入命令，使用工程管理器导入，MCP 继续承担核对。在没有 MCP 的环境中也可用 KiCad CLI 做等价验证，并明确记录实际工具。

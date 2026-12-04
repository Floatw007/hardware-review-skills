# 技术 BOM 与参数补查

原理图阶段维护 `technical-bom.json`，并通过助手导出同名 CSV 供人查看。以 JSON 为交接依据。CSV 每个位号一行，包含精确料号、封装、装配状态、已核实或待查参数及出处。项目单独维护采购 BOM。技术 BOM 中的耐压、电流和功耗限值按器件实际功能确定。

## 生成与核对

1. 用[嘉立创原理图流程](../../lceda-hardware-review/SKILL.md)取得保存的 `schematic_snapshot.json` 和 Protel2 网表。KiCad 工程可用原理图分析 JSON。立创快照的 `SupplierId` 是立创物料编号的候选，`ManufacturerId` 是制造商料号，`Footprint.name` 是工程封装，`OtherProperty` 保存目录原始字段。核对用户的实际 BOM、装配变体及符号与封装，保护 DNP 和 BOM 排除状态的区别。有缺失或重复位号时对照原始网表并处理助手列出的冲突。每块板分别交接。
2. 按确切立创 C 编号查询商品页核对品牌、制造商料号、变体与封装。核验本地或商品链接中的制造商规格书，缺失时查制造商正式资料。按精确 MPN 和封装复用资料；区分 EDA 目录原始值、商家标称、规格书保证值、典型值和估算。记录文档位置（版本及页/表/图）和测试条件。不同资料存在冲突时在 `notes` 中说明。不能证明是同一型号时保留原始候选和待核实状态。
3. 补齐 `parts[].part_class`、依据具体器件功能收集参数并填入 `parts[].specs`。可按型号批量取证，再按实际型号与变体写到各位号。留意下表的类别字段。库的 `catalog_attributes` 只保留原始值。
4. 执行助手 `export`，核对器件数、关键位号、料号、变体、单位和缺项。交付 JSON、CSV、原理图问题及网表证据。用户要 Excel 时可按 spreadsheets 技能从这份 JSON 生成。

| `part_class` | 常用字段与条件 |
| --- | --- |
| `capacitor` | 标称容量、容差、额定电压、介质、工作温度。电源路径查工作偏压下有效电容，按需要查 ESR、纹波电流、频率、温度及最大外形。 |
| `inductor` / `ferrite` | 电感或指定频率阻抗、DCR、温升电流、饱和电流和判据、屏蔽。高频场合检查阻抗曲线、偏置和自谐振。 |
| `resistor` / `shunt` | 阻值、精度、额定功率、最高工作电压、温度降额。采样/功率器件加 TCR、脉冲能力、Kelvin 引脚。 |
| `mosfet` | VDS、VGS、持续/脉冲 ID 和热条件、RDS(on) 及 VGS/温度、Qg/Qgd 及测试条件、SOA、热阻。 |
| `diode` / `tvs` | 额定反压或 VRWM、连续/浪涌电流、反向恢复。TVS 加 VBR、指定脉冲下 VC/IPP、结电容。 |
| `connector` / `fuse` | 电压、单触点/总电流与降额、间距和装配条件。保险丝加分断能力和时间电流曲线。 |
| `power_ic` / `gate_driver` | 推荐工作范围和绝对最大值、实际工况下限流/输出能力、开关频率、所需外围、封装和热条件。驱动器加灌拉电流、UVLO 和开关节点限制。 |
| `ic` / `rf` / 其他 | 工作电源、I/O、热条件、封装与引脚。依功能收集逻辑阈值、输入保护、时钟、射频端口、S 参数或其他会影响审查的字段。 |

对技术表中没有适用含义的额定电流等项按需标记不适用。连续、脉冲、温升及限流各有自己的字段。比较使用条件前查温度、偏置、波形、时长、热板和并用触点等条件。板级目标和实际负载仍以设计意图或其他项目证据为准。

## JSON 字段

助手的 `seed` 会生成根对象 `schema_version`、`scope`（项目、板、原理图修订、装配变体）、`input`（输入路径、格式和 SHA-256）、`inventory_warnings`、`parts`、`requests`。范围由审查者确认，快照哈希用于追溯。未知修订/装配可填 `unknown`，下游须显式核对关联。

每个 `parts` 项有 `ref`、`manufacturer`、`mpn`、`lcsc`、`package`（制造商封装，查证后填）、`footprint`、`value`、`in_bom`、`dnp`、`on_board`、`datasheet`、`catalog_attributes`、`part_class`、`specs`、`notes`。源证据不足的状态为 `null`。区分符号值、制造商封装、EDA 封装和实际装配状态。对照配套 PCB 的位号、精确料号、封装与装配变体，优先用原生设计的清单来解决转换丢字段问题。复用旧数据须重新核对准确身份和条件。

`specs` 是数组，同一字段可随条件不同记录多条。字段 `name` 使用小写 ASCII 和下划线，例如 `rated_voltage`、`rated_current_continuous`、`pulse_current`、`effective_capacitance`。约定状态为 `datasheet-guaranteed`、`datasheet-typical`、`vendor-claimed`、`measured`、`engineering-estimate`、`unknown`、`not-applicable`。

```json
{
  "name": "rated_current_continuous",
  "value": null,
  "unit": "A",
  "conditions": "需要核对指定温度和所有触点载流工况",
  "status": "unknown",
  "source": null
}
```

已知参数填写数值或明确范围（也可为文字，例如屏蔽类型）、单位（无量纲或文字可为 `null`）、适用条件和可定位来源。评级、极限、典型值与实测按来源状态如实记录。零值按证据填写。无法访问或无法匹配时保留 `null` 和后续验证事项。

## 从 PCB 或 EMC 补查

1. 在当前 BOM 的 `requests` 加入 `{ref, mpn, lcsc, part_class, field, conditions, reason, status}`。当前项目没有可交接的全板 BOM 时，用独立记录保留同样字段，避免把局部信息当完整库存。用 `reason` 连到 PCB/EMC 检查 ID。按字段和工况合并重复请求。
2. 原理图技能用现有原始资料或公开的立创商品页与制造商规格书定向核验。把有据值填入 `specs`，将请求状态标 `resolved` 或 `unresolved`。同一字段已有条目时，保留其他工况及不同证据。完成后重导出当前 JSON/CSV，重查受影响的 PCB/EMC 结论。
3. 对该类型元件后续也有用的字段，以 `learn` 写入用户级字段目录。用已有的类别和字段键复用语义。后续种子数据经分类并导出后会自动出现这些字段，尚无来源时显示待补查。字段目录只收录类别和字段名。单个封装或一次工况的特例记在当前项目。

## 助手命令

从技能目录或以脚本绝对路径执行。每次审查使用自己的输出目录。原始快照保持只读。

```powershell
python scripts/technical_bom.py seed schematic_snapshot.json --format lceda --project P --board B --revision R --variant Basic --out-dir <review-dir>
python scripts/technical_bom.py learn --class connector --field current_derating_curve
python scripts/technical_bom.py export <review-dir>/technical-bom.json
```

KiCad 种子用 `seed schematic.json --format kicad` 和同样的范围参数。保存原理图审核结论和证据后再把 BOM 交给 PCB。学习字段的默认位置是 Codex 配置目录中的 `hardware-review/part-fields.sqlite3`，也可通过子命令的 `--profile` 指定，用于独立验证或项目专用字段。使用同一个目录可在下一次审查时复用。

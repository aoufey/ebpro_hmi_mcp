# ebpro-hmi-mcp

威纶通 EasyBuilder Pro 工程（`.cmtp` / `.emtp`）编辑 MCP 服务，基于 [langsisi/ebpro_hmi_mcp](https://github.com/langsisi/ebpro_hmi_mcp) 二次开发。

本分支在原项目基础上新增了**画面空间语义提取**、**指示灯颜色解码**、**CMTP 内嵌 TIA 标签库直读**、**外部 Excel/CSV/JSON IO 表直读与西门子地址自动换算**、**文本框与按钮文字批量改写**、**控件/控件组对齐与按序重排**，以及**多余控件无损迁移至预留空窗口**，支持在“工程 1 模板”基础上根据新 IO 表直接改造成“工程 2”。

- **纯 Python 实现，零第三方依赖**（AES-128-ECB 加解密通过 `ctypes` 调用 Windows 系统 `bcrypt.dll`）
- **无损修改**：不重建工程结构，仅精确替换字段字节跨度，写盘前自动回读校验，严禁覆盖原文件

---

## 快速开始

### 1. 环境要求

- **操作系统**：Windows
- **Python**：3.10 及以上（无需 `pip install` 任何依赖）

### 2. 配置到 MCP 客户端

将以下配置添加到你的 AI 客户端（如 Claude Desktop、Cursor、TRAE、Claude Code 等）的 MCP 配置文件中（示例见 [.mcp.example.json](.mcp.example.json)）：

```json
{
  "mcpServers": {
    "ebpro-hmi": {
      "command": "python",
      "args": [
        "C:/你的路径/ebpro-hmi-mcp/mcp_server.py"
      ],
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

> 若系统中 `python` 不在 `PATH` 中，请将 `"command"` 改为 `python.exe` 的完整绝对路径。

### 3. 本地验证

```powershell
# 启动 MCP 服务（stdio JSON-RPC 模式，由客户端自动拉起，无需手动常驻）
python mcp_server.py

# 容器只读自检（验证解包→打包与原文件逐字节一致）
python tools/probe_container.py 工程.cmtp
```

---

## MCP 用法指南（核心）

### 标准工作流：让 AI 自动给画面配点 / 批量改地址

配置好 MCP 后，可以直接用自然语言让 AI 执行以下 5 步流程（详细协作约定见 [AGENTS.md](AGENTS.md)）：

1. **打开工程并自检**：`hmi_open` 打开 `.cmtp`/`.emtp`（可选 `hmi_verify` 验证原样打包字节一致）。
2. **定位目标画面**：`hmi_list_windows(keyword=...)` 查找需要修改的窗口标题。
3. **提取画面空间语义地图**：`hmi_inspect_window(window=...)` 一次性获取该页所有文字、指示灯颜色（解码内嵌 PNG/BMP）、按钮/开关/数值控件的 `offset`、坐标、邻近说明文字与当前绑定地址。
4. **查询 PLC 变量来源**：
   - **外部 IO 表**：`hmi_lookup_io(io_file=..., query=...)` 检索 `.xlsx` / `.csv` / `.json`，自动把西门子地址换算为威纶通 `reg_type + address`。
   - **工程内嵌 TIA 标签**：`hmi_list_embedded_tags(keyword=...)` 读取已导入到 `.cmtp` 里的 UDT / DB 结构。
5. **确认映射表并写盘**：让 AI 先输出「控件 `offset` ↔ 原文本/地址 ↔ 新文本/地址」对照表，确认无误后：
   - 调用 `hmi_set_widgets` 批量修改文本、西门子地址或符号标签；
   - 若新工程点位比模板页少，调用 `hmi_move_widgets_to_window` 将多余的文本框/指示灯/按钮无损迁移到预留的空窗口（后续在 EBPro 中打开该页一键删除即可）；
   - 调用 `hmi_arrange_widgets` 按组（如 `[文本框, 指示灯, 按钮]`）重新排序并整齐对齐；
   - 最后调用 `hmi_save` **另存为新文件**。

#### 对话示例

> 「打开 `D:\proj\工程1.cmtp`，参考 `D:\proj\工程2_IO表.xlsx`，把窗口 `自动线-出口置换室` 里的文本框、指示灯和按钮全部改成工程 2 的名称和西门子地址；多出来的 3 组控件移到预留窗口 `备用回收页`，剩下的按 IO 表顺序排成 2 列并左对齐，我确认对照表后再另存为 `D:\proj\工程2.cmtp`。」

---

### MCP 工具一览（13 个）

| 工具 | 功能 | 常用参数 |
|------|------|----------|
| `hmi_open` | 打开工程，返回容器版本、加密状态、窗口数量 | `file`（绝对路径） |
| `hmi_verify` | 只读自检：解包→重新打包→逐字节比对 | `file` |
| `hmi_list_windows` | 列出所有窗口标题与偏移 | `keyword`（可选关键字） |
| `hmi_inspect_window` | 提取整页空间布局：文字、灯颜色、坐标、邻近文字、当前绑定 | `window`, `part_types`, `include_colors`, `include_texts` |
| `hmi_list_embedded_tags` | 读取 `.cmtp` 内嵌的 TIA UDT 与 DB 标签结构 | `keyword`（可选过滤） |
| `hmi_lookup_io` | 检索外部 `.xlsx`/`.csv`/`.json` IO 表，自动换算西门子地址 | `io_file`, `query`, `sheet`, `area`, `limit` |
| `hmi_find_widgets` | 按描述或标签/地址反查控件，返回槽位与可改字段 | `description`, `tag`, `part_type`, `limit` |
| `hmi_set_widgets` | 按 `offset`（推荐）或 `description` 批量改写文本、地址、标签、位置尺寸与任意字段 | `items`（见下方示例） |
| `hmi_clone_widgets` | 复制工程已有控件（指示灯 `0x17`/`0x18`、文本框 `0x15`、数值显示/输入 `0x1E`/`0x1D` 等）新增到当前或目标窗口，自动重定位全工程 MFC 类标签，并支持同步修改坐标/文字/地址 | `items`, `target_window` |
| `hmi_arrange_widgets` | 对控件或控件组执行对齐（`align`）、等距分布（`distribute`）或按顺序网格重排（`grid`），文字坐标自动跟随 | `mode`, `offsets`/`groups`, `align`/`axis`/`columns` |
| `hmi_move_widgets_to_window` | 将多余控件从当前窗口无损迁移到预留空窗口（保持全工程 MFC 对象总数不变，便于在 EBPro 中一键删除） | `offsets`, `target_window` |
| `hmi_apply_csv` | 按 UTF-8 CSV 文件批量修改控件（支持改文本与地址） | `csv_path` |
| `hmi_save` | 另存为新工程文件（写盘前自动回读校验，禁止覆盖原文件） | `out_path` |

### `hmi_set_widgets` / `hmi_arrange_widgets` / `hmi_move_widgets_to_window` 传参示例

```json
// 1. 批量改文本框文字、按钮文字、西门子地址、多槽位与坐标
{
  "items": [
    {
      "offset": "0xA130D2",
      "text": "2号炉入口光电"
    },
    {
      "offset": "0xA30D2D",
      "siemens_address": "I50.6",
      "device": "Siemens S7-1500"
    },
    {
      "offset": "0xA31140",
      "labels": ["停止", "运行"],
      "slots": [
        { "slot": 0, "siemens_address": "I50.7" },
        { "slot": 1, "siemens_address": "Q24.2" }
      ]
    },
    {
      "offset": "0xA32010",
      "tag": "VAR://AOvenRetain.iOvenTempOffset_Ctrl[2,1]",
      "limits": [-100, 100, 0, 200],
      "dx": 20,
      "dy": 0
    }
  ]
}
```

```json
// 2. 按 IO 表顺序将多组 [文本框, 指示灯, 按钮] 排成 2 列并自动对齐（文字坐标自动联动）
{
  "mode": "grid",
  "groups": [
    ["0xA130D2", "0xA135B5", "0xA13F76"],
    ["0xA14100", "0xA1464E", "0xA14A20"]
  ],
  "columns": 2,
  "start_x": 40,
  "start_y": 80,
  "col_step": 460,
  "row_step": 48
}
```

```json
// 3. 将工程 2 用不到的多余控件无损移入预留的空窗口，方便后续在 EBPro 中一键清理
{
  "offsets": ["0xA1E3AF", "0xA1E720"],
  "target_window": "备用回收页"
}
```

**常用约定与说明**：
- **西门子地址自动换算**：`siemens_address` 支持 `I50.6`、`Q24.2`、`M12.3`、`DB200.DBX102.3` 等格式，自动写入对应的威纶通 `reg_type` 与 `address`；从符号标签切回绝对地址时会自动清空冲突的 `tag`。
- **控件槽位规则**：
  - 位指示灯（`0x17`）、位状态切换开关（`0x19` SB）：默认改 `slot0`。
  - 交替型切换开关（`0x1B` TS）：通常 `slot0` 为读地址（状态反馈）、`slot1` 为写地址（控制命令），可用 `slots` 一次同步修改。
  - 数值输入/显示（`0x1D` / `0x1E`）：默认自动定位到 `slot3`。
- **指示灯颜色语义**（`hmi_inspect_window` 输出，可在对话中覆盖）：
  - 黄色（`yellow`）：默认对应故障 / 过载 / 报警。
  - 绿色（`green`）/ 红色（`red`）：默认对应运行 / 启动 / 到位状态。
  - 灰色（`gray`）：通常为状态 0（熄灭态）。

### CSV 批量修改格式（`hmi_apply_csv`）

支持 UTF-8（含 BOM）CSV，优先按 `offset`（或 `偏移`）定位，无 `offset` 时按 `描述`（或 `description`）定位：

```csv
offset,描述,西门子地址,标签,设备,设备下限,设备上限,输入下限,输入上限,新描述
0xA30D2D,,I50.6,,Siemens S7-1500,,,,,
,A腔3层1区腔内控制温度补偿输入,,VAR://AOvenRetain.iOvenTempOffset_Ctrl[2,1],,-100,100,0,200,
,B腔1层2区腔内控制温度补偿输入,,,,0,150,0,150,补偿输入(改)
```

---

## 可编辑字段与控件支持

| 字段名 | 含义 | 适用控件类型 |
|--------|------|--------------|
| `description` | 控件描述文字 | 全部 |
| `slot0.reg_type` ~ `slot5.reg_type` | 地址区类型码 | 全部 |
| `slot0.address` ~ `slot5.address` | 各地址槽的地址 | 全部 |
| `slot0.tag` ~ `slot5.tag` | 各地址槽的符号标签 | 全部 |
| `slotN.device_name` | PLC 设备名 | 全部 |
| `limits` | 范围上下限 `[设备下限, 设备上限, 输入下限, 输入上限]` | 数值输入/显示 |
| `int_digits` / `frac_digits` | 小数点以上 / 以下位数 | 数值输入/显示 |
| `placeholder0` | 画面显示占位符（如 `###.#`） | 数值输入/显示 |
| `device_frac_digits` / `data_format` | 设备端小数位数 / 资料格式 | 数值输入/显示 |
| `rect.left/top/right/bottom` | 控件矩形区域 | 全部 |
| `op_log_enabled` | 操作记录开关：`1` 启用 / `0` 禁用 | 开关、按钮等通用控件 |
| `op_log_source` | 操作记录描述来源：`4` 元件描述 / `6` 自定义 | 同上 |
| `security_str2` | 操作记录「自定义」来源显示的文字（UTF-8） | 同上 |

**控件支持范围**：
- **完整支持**：数值输入 `0x1D`、数值显示 `0x1E`
- **公共字段与地址槽可改**：文字、位图、位指示灯 `0x17`、位开关 `0x19`、交替开关 `0x1B`、ASCII、功能键、柱状图、趋势图、报警、选项列表等
- **只读跳过**：wtk 复合控件（`0x44`–`0x75`）

---

## 命令行脚本用法（CLI）

除 MCP 服务外，`tools/` 目录还提供可直接运行的独立命令行脚本：

```powershell
# 列出所有窗口（可按标题关键字过滤）
python tools/list_windows.py 工程.cmtp
python tools/list_windows.py 工程.cmtp "温度修正"

# 按描述查控件 / 修改上下限并另存
python tools/probe_pages.py 工程.cmtp --描述 "A腔3层1区腔内控制温度补偿输入"
python tools/probe_pages.py 工程.cmtp --描述 "..." --上下限 "-100,100,0,200" --输出 out\new.cmtp

# 按窗口名称整页批量改小数位（可加 --筛选 "3,1" 只改指定格式，或 --宽度 54 居中调宽）
python tools/window_set.py 工程.cmtp out\new.cmtp --窗口 "A腔温度修正_1" --字段 "int_digits=2,frac_digits=2" --类型 "1D,1E"
python tools/window_set.py 工程.cmtp out\new.cmtp --窗口 "A腔参数设置" --字段 "int_digits=3,frac_digits=2" --类型 "1D,1E" --筛选 "3,1"
python tools/window_set.py 工程.cmtp out\new.cmtp --窗口 "A腔温度修正_1" --类型 "1E" --宽度 54

# 修改单个控件描述
python tools/set_field.py 工程.cmtp out\new.cmtp --描述 "旧描述" --新描述 "新描述"

# 批量设置操作记录（启用/禁用、来源设为元件描述或自定义文字）
python tools/set_oplog.py 工程.cmtp out\new.cmtp --窗口 "手动操作-腔体门" --类型 "1B" --启用 1 --来源 元件描述 --清空文本 1
python tools/set_oplog.py 工程.cmtp out\new.cmtp --窗口 "手动操作-腔体门" --类型 "1B" --地址 "CylManClose" --启用 0
python tools/set_oplog.py 工程.cmtp out\new.cmtp --窗口 "手动操作-腔体门" --类型 "1B" --来源 自定义 --文本 "A腔门开"

# 批量修改资料取样（存盘）通道小数位数
python tools/set_sampling.py 工程.cmtp --只读
python tools/set_sampling.py 工程.cmtp out\new.cmtp --位数 2 --表 "1"
```

> PowerShell 下清空操作记录文本请用 `--清空文本 1`（直接传空字符串会丢失参数）。

---

## 目录结构

```text
ebpro-hmi-mcp/
├── mcp_server.py              # stdio JSON-RPC MCP 服务入口（12 个工具）
├── AGENTS.md                  # AI 协同工作流与指示灯/按钮语义约定
├── .mcp.example.json          # MCP 客户端配置示例
├── ebpro_hmi/
│   ├── container.py           # 容器头解析 + AES-128-ECB 解包/打包（bcrypt.dll）
│   ├── carchive.py            # MFC CArchive 流读写
│   ├── objects.py             # 控件字段布局解析
│   ├── fields.py              # 字段跨度替换（逆序变长替换）
│   ├── anchor.py              # 锚点定位（按 offset / 描述 / 窗口名称）
│   ├── mfc_reloc.py           # MFC CArchive 类索引重定位（支持无损克隆新增控件）
│   ├── document.py            # 会话管理、批量修改、克隆新增、写盘回读校验闸门
│   ├── assets.py              # 内嵌图片解码（指示灯颜色识别）与 TIA 标签库提取
│   ├── io_table.py            # 外部 .xlsx/.csv/.json IO 表解析与西门子地址互转
│   ├── spatial.py             # 窗口空间语义布局提取与邻近文字关联
│   └── sections.py            # 窗口表遍历（诊断用）
└── tools/                     # 独立命令行批处理、测试与诊断脚本
```

---

## 安全机制与已知限制

### 安全机制

1. **未修改时**：解析后重新打包必须与原始文件逐字节一致，否则拒绝写文件。
2. **有修改时**：仅替换登记过的字段字节跨度，其余字节原样保留。
3. **写盘前校验**：用新流重新定位每个被改控件，逐字段比对必须等于期望值。
4. **禁止覆盖原文件**：只允许另存为新文件名。

### 已知限制

1. **仅支持 Windows**：AES 通过 `ctypes` 调用系统 `bcrypt.dll`。
2. **不支持按页号定位**：工程二进制中不直接存页号，请用「窗口名称」或 `offset` 定位。
3. **复合控件只读跳过**：wtk 复合控件（`0x44`–`0x75`）暂不支持写入。

---

## 致谢与许可

- 本项目基于 [langsisi/ebpro_hmi_mcp](https://github.com/langsisi/ebpro_hmi_mcp) 进行二次开发，遵循仓库内 [LICENSE](LICENSE) 协议。
- 二次开发与文档整理协作署名：**GPT** & **Antigravity (Google DeepMind)**。

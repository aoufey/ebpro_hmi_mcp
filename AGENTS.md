# 威纶通 HMI 变量自动替换约定（AGENTS.md）

本目录基于开源项目 `langsisi/ebpro_hmi_mcp` 二次开发，扩展了画面空间语义提取、指示灯颜色识别、CMTP 内嵌 TIA 标签库读取、Excel IO 表直读及按 `offset` 批量改写（同时支持西门子绝对地址与符号标签）。

## 一、标准工作流
1. **打开与自检**：调用 `hmi_open` 打开 `.cmtp`/`.emtp`，必要时用 `hmi_verify` 验证原样打包字节完全一致。
2. **获取窗口列表**：调用 `hmi_list_windows` 找到目标工位画面（如 `自动线-出口置换室`）。
3. **提取画面语义地图**：调用 `hmi_inspect_window(window=...)`，获取该页所有文字、指示灯、按钮、切换开关、数值控件的：
   - 唯一偏移 `offset`（如 `0xA3AE36`）
   - 坐标 `rect` 与自身文字 `labels`
   - 各状态颜色 `appearance.states`（如 `gray` / `green` / `red` / `yellow`）
   - 上下左右最近的说明文字 `nearby_texts`
   - 当前绑定的设备名、西门子地址 `siemens` 与符号标签 `tag`
4. **查询变量来源**：
   - 外部 IO 表 / 地址表：调用 `hmi_lookup_io(io_file=..., query=...)`（支持 `.xlsx` / `.csv` / `.json`，自动将 `I/Q/M/DBnBit` 转为威纶通 `reg_type + address`）。
   - 工程内嵌 TIA 标签：调用 `hmi_list_embedded_tags(keyword=...)` 读取已导入到 `.cmtp` 里的 UDT / DB 结构。
5. **先确认再写盘**：
   - 先整理映射对照表（`offset` | 控件类型 | 工位/邻近文字 | 灯颜色 | 原地址 | 新地址/标签 | 依据），对存在歧义的点位标出待确认。
   - 确认后调用 `hmi_set_widgets` 批量修改文本（`text`/`labels`）与地址/标签；
   - 若工程 2 点位少于工程 1，调用 `hmi_move_widgets_to_window` 将多余的文本框/指示灯/按钮无损迁移到用户预留的空窗口/回收窗口（方便后续在 EBPro 中打开该页一键 `Ctrl+A` 删除）；
   - 需要重新排序和对齐时，调用 `hmi_arrange_widgets` 按组（如 `[文本框, 指示灯, 按钮]`）执行 `align` / `distribute` / `grid` 排版（文字坐标 `label*.lx/ly` 自动联动平移）；
   - 最后调用 `hmi_save` 另存为**新文件名**（严禁覆盖原工程）。

## 二、指示灯颜色与按钮语义约定（可按项目口头覆盖）
- **黄色（`yellow`）指示灯**：默认对应 **故障 / 过载 / 报警**（如 `过载`、`异常反馈`、`FAULT`、`AlarmFault`）。
- **绿色（`green`）或红色（`red`）指示灯**：默认对应 **运行 / 启动 / 到位状态**（结合按钮文字与邻近说明区分，如 `运行`、`开/关`、`升/降`、`阻/放`、`RUNNING`、`FeedbackA/B`）。
- **灰色（`gray`）**：通常为状态 0（熄灭态），判断灯义以状态 1（点亮态）或彩色态为准。
- **位状态切换开关（`0x19` SB）**：通常仅修改 `slot0`（写地址）。
- **交替型切换开关（`0x1B` TS）**：通常 `slot0` 为读地址（反馈/状态），`slot1` 为写地址（控制命令），可用 `slots: [{slot: 0, ...}, {slot: 1, ...}]` 一次同步修改。
- **数值输入/显示（`0x1D` / `0x1E`）**：默认地址槽位于 `slot3`（工具会自动识别）。

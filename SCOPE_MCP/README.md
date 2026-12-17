# 泰克示波器 MCP Server（tek-oscilloscope）

让 AI 客户端（Antigravity / Claude Code / Claude Desktop 等）通过网口直接读取、分析与控制实验室里的泰克示波器：

- **4/5/6 系列 MSO**：MSO44/46/54/56/58/64/66/68 等。
  - **2026-12-17 已在 `MSO44, FV:2.12.8.3595` 实机全量回归**：覆盖全部 20 个 MCP 工具（状态总览、VXI-11 截图、16-bit 二进制波形与多通道同步抓波、零面板污染自动测量、通道/触发/时基/采集控制与回读校验、光标、Math/FFT、总线、SCPI 透传、局域网扫描），仪器现场完整恢复且事件队列为空。
- **MDO3000 系列**：MDO3012/MDO3014、MDO3022/MDO3024、MDO3032/MDO3034、
  MDO3052/MDO3054、MDO3102/MDO3104（型号中的 O 为字母，不是数字 0）。
  - **2026-12-17 已在 `MDO3014, FV:v1.24` 实机全量回归**：覆盖全部 20 个 MCP 工具（状态总览、VXI-11 `HARDCopy` 截图、16-bit 二进制与 ASCII 波形、多通道同步抓波、即时/面板/批量测量、通道/边沿+脉宽触发/时基/采集控制与回读、光标、Math/FFT、无选件总线安全检测、SCPI 透传、局域网扫描），仪器现场完整恢复且事件队列为空。
  - 2026-10-16 已在 **MDO3054、固件 v1.30** 实机验证只读能力；两通道型号自动限制为 CH1/CH2。

支持多台、不同系列的示波器混用：每次调用工具时传入对应 IP 即可。存在代际差异的功能会通过 `*IDN?` 自动识别型号，不需要手工切换配置。

---

## 1. 整体架构

```
AI Client ── (MCP协议, stdio) ──> server.py ──> scope_commands.py ──> scope_client.py ──(网口SCPI)──> 示波器
                                     │                  │                     │
                                注册MCP工具        具体功能实现           TCP socket + 按IP锁
                               (20个工具入口)   (查询/抓波/测量/控制)      (不依赖NI-VISA)
```

三层职责分离：

| 文件 | 职责 |
|---|---|
| `scope_client.py` | 最底层：TCP 连接（端口 4000）、按 IP 可重入线程锁（避免并发互锁）、IEEE 488.2 二进制块解析与错误队列检查 |
| `scope_commands.py` | 业务逻辑层：型号识别、状态查询、截图、16-bit 二进制波形、零污染测量、通道/触发/时基/采集、光标、Math/FFT、总线、Setup、SCPI 透传与局域网扫描 |
| `server.py` | FastMCP 入口：注册全部 20 个 MCP 工具、管理 `scopes.json`、规范截图/CSV 产物路径与异常返回格式 |

**通信方式**：普通 SCPI 命令与二进制波形走 raw socket（端口 4000），纯 Python 标准库实现；截图走 VXI-11（`pyvisa` + `pyvisa-py`，不依赖系统 NI-VISA），二者共享同一把按 IP 的互斥锁。

---

## 2. 安装与测试

### 2.1 示波器一侧

1. 示波器菜单 → Utility → I/O，确认已连网并获取 IP（建议使用固定 IP）
2. 确认 Socket Server（端口 4000）已开启（4/5/6 系列通常默认开启）
3. **MDO3000**：Socket Server 端口设为 **4000**、协议设为 **NONE**（不要使用 TERMINAL 模式），并保持网络 VXI-11 开启

### 2.2 电脑一侧（64 位 Python 3.10+）

```powershell
py -0p
& "C:\Path\To\64-bit\python.exe" -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path scopes.json)) { Copy-Item scopes.example.json scopes.json }
```

### 2.3 运行测试

```powershell
# 无硬件单元测试（模拟 SCPI / VXI-11，不会操作真实示波器）
& .\.venv\Scripts\python.exe -m unittest discover -v

# 独立实机连通性测试（会访问并设置真实仪器）
& .\.venv\Scripts\python.exe test_connection.py 192.0.2.1
```

---

## 3. 配置文件 `scopes.json`

支持纯 IP 字符串列表，也支持附带别名对象（兼容 `manage_scopes` 工具在线增删或局域网自动扫描写入）：

```json
{
  "scopes": [
    "192.0.2.1",
    {"ip": "192.0.2.2", "alias": "Lab-MDO3054"}
  ]
}
```

本机 `scopes.json`、`screenshots/` 与 `waveforms/` 均已被 Git 忽略。

---

## 4. 工具清单（共 20 个）

### 设备管理与状态总览
| 工具 | 说明 |
|---|---|
| `list_scopes` | 列出 `scopes.json` 中登记的示波器 |
| `manage_scopes` | `list`/`add`/`remove`/`scan`：管理配置并支持扫描局域网端口 4000 自动发现泰克示波器 |
| `get_idn` | 查询 `*IDN?`（型号、序列号、固件版本），失败时安全返回错误说明文本 |
| `get_scope_status` | **全机只读总览**：一次查询所有通道、时基、触发及触发状态、采集状态、面板测量、Math/Bus/光标 |

### 截图、波形与自动测量
| 工具 | 说明 |
|---|---|
| `get_screenshot` | 通过 VXI-11 截取当前屏幕 PNG（默认自动带时间戳不覆盖旧图，支持自定义 `filename`） |
| `get_waveform` | 默认 **16-bit 二进制 (`SRIBINARY`, `DATa:WIDth 2`)** 高速抓波；自动拦截未开启通道、按 `XZEro + (i - PT_Off) * XINcr` 精确还原时间轴、全屏均匀降采样（默认 2000 点）+ 全量统计摘要 + 可选全量落盘 CSV |
| `get_multi_waveform` | 多通道同步抓波（默认先冻结当前帧保证对齐，抓完自动恢复运行），支持合并输出 CSV |
| `get_measurement` | 自动测量（支持单源与双源 `source2`，自动映射 `OVERSHOOT`→`POVERSHOOT` 等别名、拦截 `9.91e+37`、检查事件错误；MSO4/5/6 通过动态临时槽位 `ADDMEAS`+`DELete` 做到**零面板污染**并返回统计值） |
| `get_panel_measurements` | 只读读取示波器面板上已配置的全部 `MEAS1..N` 及累计均值/最大/最小/标准差 |
| `batch_measurements` | 单次连接批量执行多项测量，互不阻塞且不污染面板 |

### 硬件控制（均自动回读硬件真实生效值并提示静默忽略/步进量化）
| 工具 | 说明 |
|---|---|
| `set_channel` | 通道开关、挡位、耦合、位置、偏置（Offset）、带宽限制、输入阻抗（50Ω/1MΩ）、反相、标签、探头增益 |
| `set_trigger` | 边沿与脉宽触发：源（CH1–CH8/AUX/LINE）、按通道精确设置触发电平（`TRIGger:A:LEVel:CHx`）、模式、斜率、触发耦合、释抑（Holdoff）、一键 50% 电平 |
| `set_horizontal` | 时基、水平位置、水平模式（AUTO/MANUAL）、采样率、记录长度、延迟模式/时间、滚动模式 |
| `run_acquisition` | `run` / `stop` / `single` / `force`（强制触发） / `autoset` / `clear` / `status`，支持采集模式（SAMPLE/PEAKDETECT/HIRES/AVERAGE/ENVELOPE）及 `single` 搭配 `wait_timeout` 等待触发完成 |

### 进阶功能与通用兜底
| 工具 | 说明 |
|---|---|
| `manage_cursors` | 读取或设置光标（Δt、1/Δt、ΔV、ΔV/Δt） |
| `configure_math_fft` | 查询、创建/配置或删除 Math / FFT 频谱通道（窗函数、dBm/Linear） |
| `get_bus_info` | 查询当前配置的协议解码总线列表与类型（I2C/SPI/RS232/CAN 等） |
| `manage_setup` | 保存/加载仪器配置快照（槽位 1–10 或文件路径），及带 `confirm=True` 保护的恢复出厂默认 |
| `scpi_command` | 通用 SCPI 透传兜底工具（支持任意单条查询/写入并自动返回事件队列错误） |
| `check_scope_errors` | 查询或清空示波器事件队列（`ALLev?` / `*CLS`） |

---

## 5. 关键实机注意事项

- **MSO4/5/6 触发电平语法**：必须使用 `TRIGger:A:LEVel:CH<x> <val>`，不带通道后缀的 `TRIGger:A:LEVel <val>` 会被仪器静默忽略。
- **波形时间轴与量化宽度**：MSO44 默认 1 字节宽度会把 12-bit ADC 截断为 8-bit，且 `WFMOutpre:PT_Off?` 非 0；本项目默认强制 2 字节（`DATa:WIDth 2`）并在时间轴计算中扣减 `PT_Off`。
- **MCP SDK 依赖版本**：`requirements.txt` 锁定 `mcp>=1.28,<2`（MCP 2.x 更改了 FastMCP 模块路径）。
- **修改代码后刷新**：MCP 客户端启动后常驻进程，更新 `server.py` 后需重启/重载 MCP 服务以加载最新工具定义。

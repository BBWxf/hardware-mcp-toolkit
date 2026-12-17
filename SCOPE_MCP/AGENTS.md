# SCOPE_MCP 项目说明（AGENTS.md）

## 项目概述

本目录实现泰克（Tektronix）示波器 MCP Server（`tek-oscilloscope`），支持通过网络 SCPI（Raw Socket 端口 4000）与 VXI-11 远程读取、分析与控制示波器。

- **支持系列**：
  - **4/5/6 系列 MSO**：MSO44/46/54/56/58/64/66/68 等（已在 `MSO44, FV:2.12.8.3595` 全量实机回归全部 20 个 MCP 工具）
  - **MDO3000 系列**：MDO3012–MDO3104（2 通道机型仅允许 CH1/CH2；已在 `MDO3014, FV:v1.24` 全量实机回归全部 20 个 MCP 工具，并在 `MDO3054, v1.30` 验证只读能力）

## 常用运行与测试命令

均在 `SCOPE_MCP` 目录下使用项目虚拟环境执行（必须 64 位 Python 3.10+）：

```powershell
# 启动 MCP Server（stdio 模式）
& .\.venv\Scripts\python.exe server.py

# 运行无硬件单元测试（模拟 SCPI / VXI-11，不碰真实示波器）
& .\.venv\Scripts\python.exe -m unittest discover -v

# 运行独立连通性测试脚本（会操作真实仪器，传真实 IP）
& .\.venv\Scripts\python.exe test_connection.py <示波器IP>
```

## 高层架构

保持清晰的三层解耦结构：

1. **`scope_client.py`（通信层）**：
   - 纯标准库 TCP Socket 连接端口 4000（默认自动发 `HEADER OFF`），支持文本查询与 IEEE 488.2 二进制长度块（`query_raw_block`）。
   - 提供按 IP 粒度的可重入线程锁 `scope_lock(ip)`，避免并发 TCP/VXI-11 请求阻塞同一台示波器。
2. **`scope_commands.py`（命令与业务逻辑层）**：
   - 自动通过 `*IDN?` 识别型号并分发 MSO4/5/6 与 MDO3000 差异命令。
   - 包含设备状态总览、截图（VXI-11）、高精度二进制波形与多通道同步抓波、零面板污染自动测量/面板测量/批量测量、通道/触发/时基/采集控制（带回读校验与告警）、光标、Math/FFT、总线查询、Setup 管理、通用 SCPI 透传及局域网扫描。
3. **`server.py`（MCP 工具入口层）**：
   - 基于 `mcp>=1.28,<2` 的 `FastMCP("tek-oscilloscope")` 注册全部 20 个工具，统一将异常转换为合法返回类型（`str` 或 `dict`），避免 FastMCP Schema 校验报错。

## 关键运行时注意事项

- **依赖版本锁定**：`requirements.txt` 锁定 `mcp>=1.28,<2`（MCP 2.x 移除了 `mcp.server.fastmcp.FastMCP`）；截图依赖 `pyvisa` + `pyvisa-py` 走 VXI-11（`TCPIP0::<IP>::inst0::INSTR`），其余 SCPI 命令走端口 4000 Raw Socket。
- **配置文件与产物**：
  - `scopes.json`（已被 Git 忽略）存储登记的示波器 IP / 别名，可用 `manage_scopes` 工具增删或扫描自动写入；仓库仅保留 `scopes.example.json`。
  - 截图默认输出到 `screenshots/`（自动带时间戳避免覆盖），全量波形 CSV 输出到 `waveforms/`，二者均已加入 `.gitignore`。
- **MSO4/5/6 硬件关键坑点（已修复并固化在代码中）**：
  - **触发电平命令必须带通道后缀**：MSO44 发送 `TRIGger:A:LEVel <v>` 会被静默忽略且不报事件错误，必须发送 `TRIGger:A:LEVel:CH<x> <v>`（`AUX` 为 `AUXin`）。
  - **波形时间轴必须扣减 `PT_Off`**：正确公式为 `t[i] = XZEro + (i - PT_Off) * XINcr`；且默认需设 `DATa:WIDth 2` + `SRIBINARY` 以保留 12-bit ADC 精度。
  - **未开启显示的通道不能直接查 `WFMOutpre`**：MSO44 对关闭通道查询波形前导会直接挂死超时，读取前必须先查通道显示状态。
  - **无效测量哨兵与槽位隔离**：MSO44 无法测量时返回 `9.91E+37`，且错误枚举类型会保留旧测量项；当前通过动态 `MEASUrement:ADDMEAS` 创建临时槽位并在 `finally` 中 `DELete`，配合 `check_error()` 校验，做到零面板污染与零静默误读。
- **MDO3000 硬件关键坑点（已在 MDO3014 v1.24 实机验证并固化）**：
  - **未装总线选件时禁止盲查 `SELect:B1?`/`BUS:B1:TYPe?`**：在纯模拟 MDO3014 上查询会无响应超时并可能阻塞同连接后续命令；当前先查 `*OPT?` 确认含总线/MSO 选件再查总线。
  - **脉宽触发与 FFT 枚举差异**：MDO3014 脉宽触发使用 `TRIGger:A:TYPe PULSe` + `TRIGger:A:PULsewidth:*`（无 `PULse:CLAss`）；FFT 幅度单位用 `DB` 而非 `DBM`（代码已自动映射）；`clear` 使用 `MEASUrement:STATIstics:COUNt RESEt`。
  - **大记录长度防超时**：未显式指定 `stop_point` 时，单次拉取默认上限为二进制 200 万点 / ASCII 100 万点，超限时返回 `truncated_by_limit=True`。
- **写操作默认直接下发且回读校验**：所有设置类工具写完后会回读仪器真实生效值，并在发生步进量化或静默忽略（如 1MΩ 探头忽略 `DCREJECT`）时返回 `warnings`。`manage_setup(action="default")` 强制要求 `confirm=True`。
- **修改 `server.py` 后生效方式**：已运行的 MCP 客户端进程不会热重载新工具定义，修改代码后需重新加载/重启 `tek-oscilloscope` MCP 服务。

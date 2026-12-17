"""
server.py
==========
MCP server 入口。用 FastMCP 把 scope_commands.py 里的功能注册成
AI 客户端可调用的工具。

启动方式：
    python server.py

环境变量：
- TEK_SCOPE_CONFIG: scopes.json 路径（默认同目录 scopes.json）
- TEK_SCREENSHOT_DIR: 截图保存目录（默认同目录 screenshots）
- TEK_WAVEFORM_DIR: 波形 CSV 保存目录（默认同目录 waveforms）
"""

from datetime import datetime
import json
import os
import re

from mcp.server.fastmcp import FastMCP

import scope_commands
from scope_client import ScopeCommandError, ScopeConnectionError

mcp = FastMCP("tek-oscilloscope")

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("TEK_SCOPE_CONFIG", os.path.join(_BASE_DIR, "scopes.json"))
SCREENSHOT_DIR = os.environ.get("TEK_SCREENSHOT_DIR", os.path.join(_BASE_DIR, "screenshots"))
WAVEFORM_DIR = os.environ.get("TEK_WAVEFORM_DIR", os.path.join(_BASE_DIR, "waveforms"))


def _load_scope_entries() -> list[dict]:
    """读取 scopes.json，兼容纯字符串列表与 {ip, alias} 对象列表。"""
    if not os.path.exists(CONFIG_PATH):
        return []
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"配置文件 {CONFIG_PATH} 无法读取: {e}") from e

    if not isinstance(data, dict) or not isinstance(data.get("scopes", []), list):
        raise ValueError(f"配置文件 {CONFIG_PATH} 格式错误，scopes 必须是数组")

    entries = []
    for item in data.get("scopes", []):
        if isinstance(item, str) and item.strip():
            entries.append({"ip": item.strip()})
        elif isinstance(item, dict) and str(item.get("ip", "")).strip():
            entry = {"ip": str(item["ip"]).strip()}
            if item.get("alias"):
                entry["alias"] = str(item["alias"]).strip()
            entries.append(entry)
    return entries


def _save_scope_entries(entries: list[dict]):
    """写回 scopes.json，尽量保持原有简洁格式。"""
    serializable = [
        e["ip"] if set(e.keys()) == {"ip"} else e
        for e in entries
    ]
    parent = os.path.dirname(os.path.abspath(CONFIG_PATH))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"scopes": serializable}, f, indent=2, ensure_ascii=False)
        f.write("\n")


def _load_scope_ips() -> list[str]:
    return [e["ip"] for e in _load_scope_entries()]


def _safe_filename(name: str, default_ext: str) -> str:
    base = os.path.basename(str(name).strip())
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if not base or base in {".", ".."}:
        raise ValueError(f"无效的文件名: {name!r}")
    if not base.lower().endswith(default_ext.lower()):
        base += default_ext
    return base


def _wrap_errors(fn, *args, **kwargs):
    """统一把底层异常转成结构化错误字典，避免整个工具调用崩掉。"""
    try:
        return fn(*args, **kwargs)
    except (ScopeConnectionError, ScopeCommandError, ValueError, TypeError, OSError) as e:
        return {"error": str(e)}


# ---------------------------------------------------------
# 设备列表 / 扫描 / 状态总览
# ---------------------------------------------------------

@mcp.tool()
def list_scopes() -> list:
    """列出配置文件(scopes.json)里登记的所有示波器 IP 地址"""
    try:
        entries = _load_scope_entries()
    except ValueError as e:
        return [{"error": str(e)}]
    if not entries:
        return [f"配置文件 {CONFIG_PATH} 为空或不存在，请添加示波器 IP 或使用 manage_scopes(action='scan') 扫描"]
    return [
        f"{e['ip']} ({e['alias']})" if e.get("alias") else e["ip"]
        for e in entries
    ]


@mcp.tool()
def manage_scopes(
    action: str,
    ip: str = None,
    alias: str = None,
    subnet: str = None,
    save_discovered: bool = False,
) -> dict:
    """
    管理 scopes.json 与局域网泰克示波器自动扫描。
    action:
      - list: 列出已登记设备
      - add: 登记示波器 IP（可选 alias）
      - remove: 删除指定 IP
      - scan: 扫描局域网端口 4000 并用 *IDN? 识别泰克示波器（可指定 subnet 如 '192.0.2.0/24'；save_discovered=True 时自动写入配置）
    """
    try:
        act = str(action).strip().lower()
        if act == "list":
            entries = _load_scope_entries()
            return {"config_path": CONFIG_PATH, "count": len(entries), "scopes": entries}
        if act == "add":
            if not ip or not str(ip).strip():
                return {"error": "add 操作必须提供 ip"}
            target_ip = str(ip).strip()
            entries = _load_scope_entries()
            updated = False
            for e in entries:
                if e["ip"] == target_ip:
                    if alias:
                        e["alias"] = str(alias).strip()
                    updated = True
                    break
            if not updated:
                entry = {"ip": target_ip}
                if alias:
                    entry["alias"] = str(alias).strip()
                entries.append(entry)
            _save_scope_entries(entries)
            return {"action": "add", "ip": target_ip, "scopes": entries}
        if act == "remove":
            if not ip or not str(ip).strip():
                return {"error": "remove 操作必须提供 ip"}
            target_ip = str(ip).strip()
            entries = _load_scope_entries()
            new_entries = [e for e in entries if e["ip"] != target_ip]
            _save_scope_entries(new_entries)
            return {
                "action": "remove",
                "ip": target_ip,
                "removed": len(entries) - len(new_entries),
                "scopes": new_entries,
            }
        if act == "scan":
            scan_res = scope_commands.discover_scopes(subnet=subnet)
            if save_discovered and scan_res["scopes"]:
                entries = _load_scope_entries()
                existing_ips = {e["ip"] for e in entries}
                added = []
                for found in scan_res["scopes"]:
                    if found["ip"] not in existing_ips:
                        entry = {"ip": found["ip"]}
                        if found.get("model"):
                            entry["alias"] = found["model"]
                        entries.append(entry)
                        existing_ips.add(found["ip"])
                        added.append(found["ip"])
                if added:
                    _save_scope_entries(entries)
                scan_res["saved_to_config"] = added
            return scan_res
        return {"error": f"未知 action: {action!r}，只能是 list / add / remove / scan"}
    except (ScopeConnectionError, ScopeCommandError, ValueError, TypeError, OSError) as e:
        return {"error": str(e)}


@mcp.tool()
def get_idn(ip: str) -> str:
    """连接测试：查询指定 IP 示波器的型号/序列号/固件版本，用于验证网络是否连通"""
    result = _wrap_errors(scope_commands.get_idn, ip)
    if isinstance(result, dict) and "error" in result:
        return f"连接失败：{result['error']}"
    return str(result)


@mcp.tool()
def get_scope_status(ip: str) -> dict:
    """一次性只读查询示波器完整当前状态（通道配置、时基、触发及触发状态、采集状态、面板测量项、Math/Bus/光标）"""
    return _wrap_errors(scope_commands.get_scope_status, ip)


# ---------------------------------------------------------
# 只读：截图 / 波形 / 测量值
# ---------------------------------------------------------

@mcp.tool()
def get_screenshot(ip: str, filename: str = None) -> str:
    """
    截取示波器当前屏幕画面并保存为 PNG 文件，返回本地文件路径供查看。
    默认自动附加时间戳避免覆盖历史截图；也可传入 filename 指定文件名。
    """
    os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    try:
        if filename:
            safe_name = _safe_filename(filename, ".png")
        else:
            safe_ip = ip.replace(".", "_")
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_name = f"{safe_ip}_{ts}.png"
        local_path = os.path.join(SCREENSHOT_DIR, safe_name)
    except ValueError as e:
        return f"截图失败：{e}"

    result = _wrap_errors(scope_commands.get_screenshot, ip, local_path)
    if isinstance(result, dict) and "error" in result:
        return f"截图失败：{result['error']}"
    return str(result)


@mcp.tool()
def get_waveform(
    ip: str,
    channel: str = "CH1",
    max_points: int = 2000,
    encoding: str = "binary",
    byte_width: int = 2,
    start_point: int = None,
    stop_point: int = None,
    save_csv: bool = False,
    csv_filename: str = None,
    include_data: bool = True,
) -> dict:
    """
    读取指定通道的波形数据（默认 16-bit 二进制高速传输 + 精确 PT_Off 时间轴 + 全屏均匀降采样 + 全量统计摘要）。
    channel: CH1-CH8 / MATH1-MATH8 / 数字通道（通道必须已开启显示）
    max_points: 返回 JSON 中的最大点数（默认 2000，全屏均匀抽样避免撑爆上下文）
    encoding: 'binary'(默认，快且高精度) 或 'ascii'
    byte_width: 2(默认 16-bit 保留 12-bit ADC 精度) 或 1
    save_csv: True 时将全量未降采样原始波形保存到本地 waveforms/ 目录并返回 csv_path
    include_data: False 时仅返回统计摘要与 CSV 路径，不内联采样数组
    """
    csv_path = None
    if save_csv or csv_filename:
        os.makedirs(WAVEFORM_DIR, exist_ok=True)
        try:
            if csv_filename:
                fname = _safe_filename(csv_filename, ".csv")
            else:
                safe_ip = ip.replace(".", "_")
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                fname = f"{safe_ip}_{channel.strip().upper()}_{ts}.csv"
            csv_path = os.path.join(WAVEFORM_DIR, fname)
        except ValueError as e:
            return {"error": str(e)}

    return _wrap_errors(
        scope_commands.get_waveform,
        ip,
        channel,
        max_points,
        encoding,
        byte_width,
        start_point,
        stop_point,
        csv_path,
        include_data,
    )


@mcp.tool()
def get_multi_waveform(
    ip: str,
    channels: list[str],
    max_points: int = 1000,
    freeze: bool = True,
    encoding: str = "binary",
    byte_width: int = 2,
    save_csv: bool = False,
    csv_filename: str = None,
    include_data: bool = True,
) -> dict:
    """
    多通道同步抓波。默认先暂停采集冻结同一帧，抓完后自动恢复运行；
    支持将多通道全量原始数据合并保存到单个 CSV 文件。
    """
    csv_path = None
    if save_csv or csv_filename:
        os.makedirs(WAVEFORM_DIR, exist_ok=True)
        try:
            if csv_filename:
                fname = _safe_filename(csv_filename, ".csv")
            else:
                safe_ip = ip.replace(".", "_")
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                ch_tag = "_".join(c.strip().upper() for c in channels)
                fname = f"{safe_ip}_{ch_tag}_{ts}.csv"
            csv_path = os.path.join(WAVEFORM_DIR, fname)
        except ValueError as e:
            return {"error": str(e)}

    return _wrap_errors(
        scope_commands.get_multi_waveform,
        ip,
        channels,
        max_points,
        freeze,
        encoding,
        byte_width,
        csv_path,
        include_data,
    )


@mcp.tool()
def get_measurement(
    ip: str,
    channel: str = "CH1",
    meas_type: str = "FREQUENCY",
    source2: str = None,
    include_stats: bool = True,
) -> dict:
    """
    读取自动测量值（自动识别型号并映射别名，不覆盖面板原有 MEAS1 槽位，自动拦截无效值 9.91e+37）。
    meas_type 常见取值: FREQUENCY, PERIOD, PK2PK, AMPLITUDE, MEAN, RMS,
    RISETIME, FALLTIME, PWIDTH, NWIDTH, MAXIMUM, MINIMUM, HIGH, LOW,
    POVERSHOOT/OVERSHOOT, NOVERSHOOT, BURSTWIDTH, DELAY, PHASE
    source2: 双通道测量（如 DELAY/PHASE）的第二个源通道
    """
    return _wrap_errors(
        scope_commands.get_measurement,
        ip,
        channel,
        meas_type,
        source2,
        include_stats,
    )


@mcp.tool()
def get_panel_measurements(ip: str) -> dict:
    """只读读取示波器面板上当前已配置的全部测量项（含类型、源、当前值及累计均值/最大/最小/标准差）"""
    return _wrap_errors(scope_commands.get_panel_measurements, ip)


@mcp.tool()
def batch_measurements(ip: str, items: list[dict]) -> dict:
    """
    在单次连接中批量执行多个自动测量，不污染面板测量槽位。
    items 示例: [{"channel": "CH1", "meas_type": "PK2PK"}, {"channel": "CH1", "meas_type": "DELAY", "source2": "CH2"}]
    """
    return _wrap_errors(scope_commands.batch_measurements, ip, items)


# ---------------------------------------------------------
# 控制：通道 / 触发 / 采集 / 时基
# ---------------------------------------------------------

@mcp.tool()
def set_channel(
    ip: str,
    channel: str,
    enabled: bool = None,
    scale: float = None,
    coupling: str = None,
    position: float = None,
    offset: float = None,
    bandwidth: str = None,
    termination: float = None,
    invert: bool = None,
    label: str = None,
    probe_gain: float = None,
) -> dict:
    """
    设置通道参数（只改传入的字段，写入后自动回读硬件真实值并在被忽略/量化时输出 warnings）。
    channel: CH1-CH8
    enabled: 是否显示
    scale: 垂直挡位 (V/div)
    coupling: AC / DC / DCREJECT
    position: 垂直位置 (格)
    offset: 垂直偏置 (V)
    bandwidth: 'FULL' / '20e6' / '250e6' 等
    termination: 输入阻抗 50 或 1000000 (1MΩ)
    invert: 是否反相
    label: 通道标签名
    probe_gain: 探头增益（如 10X 探头对应 0.1）
    """
    return _wrap_errors(
        scope_commands.set_channel,
        ip,
        channel,
        enabled,
        scale,
        coupling,
        position,
        offset,
        bandwidth,
        termination,
        invert,
        label,
        probe_gain,
    )


@mcp.tool()
def set_trigger(
    ip: str,
    source: str = None,
    level: float = None,
    mode: str = None,
    slope: str = None,
    trigger_type: str = None,
    coupling: str = None,
    holdoff: float = None,
    set_level_50pct: bool = False,
    pulse_polarity: str = None,
    pulse_when: str = None,
    pulse_width: float = None,
    pulse_high_limit: float = None,
    pulse_low_limit: float = None,
) -> dict:
    """
    设置触发参数（支持边沿触发与脉宽触发，修复 MSO44 按通道设置电平，写入后回读真实值）。
    source: CH1-CH8 / AUX / LINE
    level: 触发电平 (V)
    mode: AUTO / NORMAL
    slope: RISE / FALL / EITHER
    trigger_type: EDGE / PULSEWIDTH / RUNT / TIMEOUT / LOGIC / BUS
    coupling: DC / HFREJ / LFREJ / NOISEREJ
    holdoff: 触发释抑时间 (秒)
    set_level_50pct: True 时一键将触发电平设为波形 50% 中点
    """
    return _wrap_errors(
        scope_commands.set_trigger,
        ip,
        source,
        level,
        mode,
        slope,
        trigger_type,
        coupling,
        holdoff,
        set_level_50pct,
        pulse_polarity,
        pulse_when,
        pulse_width,
        pulse_high_limit,
        pulse_low_limit,
    )


@mcp.tool()
def run_acquisition(
    ip: str,
    action: str,
    acquire_mode: str = None,
    num_avg: int = None,
    wait_timeout: float = None,
) -> dict:
    """
    采集控制与模式设置。
    action: run(连续) / stop(停止) / single(单次触发) / force(强制触发) / autoset(自动设置) / clear(清空波形与统计) / status(仅查状态或改模式)
    acquire_mode: SAMPLE / PEAKDETECT / HIRES / AVERAGE / ENVELOPE
    num_avg: 平均次数（AVERAGE 模式）
    wait_timeout: 配合 single 使用，阻塞等待单次触发完成的最大秒数，返回 triggered 状态
    """
    return _wrap_errors(
        scope_commands.run_acquisition,
        ip,
        action,
        acquire_mode,
        num_avg,
        wait_timeout,
    )


@mcp.tool()
def set_horizontal(
    ip: str,
    scale: float = None,
    position: float = None,
    mode: str = None,
    sample_rate: float = None,
    record_length: int = None,
    delay_mode: bool = None,
    delay_time: float = None,
    roll_mode: str = None,
) -> dict:
    """
    设置时基参数（只改传入字段，写入后回读硬件真实状态）。
    scale: 时基 (秒/格)
    position: 水平位置 (0-100 百分比)
    mode: AUTO / MANUAL
    sample_rate: 采样率 (Sa/s，需 mode='MANUAL' 锁定)
    record_length: 记录长度 (点数)
    delay_mode / delay_time: 水平延迟开关与延迟时间 (秒)
    roll_mode: AUTO / OFF（滚动模式）
    """
    return _wrap_errors(
        scope_commands.set_horizontal,
        ip,
        scale,
        position,
        mode,
        sample_rate,
        record_length,
        delay_mode,
        delay_time,
        roll_mode,
    )


# ---------------------------------------------------------
# 进阶：光标 / Math-FFT / 总线 / Setup / 通用 SCPI 透传
# ---------------------------------------------------------

@mcp.tool()
def manage_cursors(
    ip: str,
    action: str = "get",
    enabled: bool = None,
    cursor_function: str = None,
    source_a: str = None,
    source_b: str = None,
    vbar_a: float = None,
    vbar_b: float = None,
    hbar_a: float = None,
    hbar_b: float = None,
) -> dict:
    """
    读取或配置示波器光标（Δt、1/Δt、ΔV、ΔV/Δt）。
    action: 'get'(只读当前光标位置与差值) 或 'set'(修改开关/模式/源/位置并回读)
    cursor_function: SCREEN / WAVEFORM / HBARS / VBARS / OFF
    """
    return _wrap_errors(
        scope_commands.manage_cursors,
        ip,
        action,
        enabled,
        cursor_function,
        source_a,
        source_b,
        vbar_a,
        vbar_b,
        hbar_a,
        hbar_b,
    )


@mcp.tool()
def configure_math_fft(
    ip: str,
    action: str = "list",
    math_slot: str = "MATH1",
    math_type: str = "FFT",
    source1: str = None,
    expression: str = None,
    window: str = None,
    mag_unit: str = None,
) -> dict:
    """
    管理 Math 数学通道 / FFT 频谱。
    action: list(查询) / set(创建或配置) / delete(删除)
    math_type: FFT / BASIC / ADVANCED
    window: HANNING / HAMMING / BLACKMANHARRIS / RECTANGULAR / FLATTOP2 / KAISERBESSEL
    mag_unit: DBM / LINEAR
    """
    return _wrap_errors(
        scope_commands.configure_math_fft,
        ip,
        action,
        math_slot,
        math_type,
        source1,
        expression,
        window,
        mag_unit,
    )


@mcp.tool()
def get_bus_info(ip: str) -> dict:
    """查询示波器当前配置的协议解码总线列表与类型（I2C / SPI / RS232 / CAN / LIN 等）"""
    return _wrap_errors(scope_commands.get_bus_info, ip)


@mcp.tool()
def manage_setup(
    ip: str,
    action: str,
    slot_or_path: str = None,
    confirm: bool = False,
) -> dict:
    """
    保存、加载或恢复示波器出厂设置。
    action: save / recall / default
    slot_or_path: 内部槽位 '1'-'10' 或示波器本地文件路径
    confirm: 当 action='default' 时必须显式传 True 确认恢复出厂默认
    """
    return _wrap_errors(scope_commands.manage_setup, ip, action, slot_or_path, confirm)


@mcp.tool()
def scpi_command(
    ip: str,
    command: str,
    is_query: bool = True,
    timeout: float = 10.0,
) -> dict:
    """
    通用 SCPI 透传兜底工具：向示波器发送任意未封装的高级 SCPI 命令（如数字通道、总线解码事件表等），
    自动附带错误队列诊断。
    """
    return _wrap_errors(scope_commands.scpi_command, ip, command, is_query, timeout)


@mcp.tool()
def check_scope_errors(ip: str, clear: bool = False) -> dict:
    """查询示波器事件/错误队列（ALLev?），clear=True 时同步清空"""
    return _wrap_errors(scope_commands.check_scope_errors, ip, clear)


if __name__ == "__main__":
    mcp.run()

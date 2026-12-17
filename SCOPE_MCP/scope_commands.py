"""
scope_commands.py
===================
具体功能实现层：每个函数对应一个"能力"，内部调用 scope_client.TekScope
发送对应的 SCPI 命令。server.py 里的 MCP 工具只是薄薄一层，直接调用这里的函数。

支持 4/5/6 系列 MSO（MSO44/46/54/56/58/64/66/68 等）和 MDO3000 系列。
对存在代际差异的命令，先查询 *IDN? 自动识别型号，再分发对应指令。
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import ipaddress
import math
import os
import re
import socket
import struct
import time

import pyvisa

from scope_client import ScopeCommandError, ScopeConnectionError, TekScope, scope_lock


_MDO3000_MODELS = {
    "MDO3012", "MDO3014", "MDO3022", "MDO3024", "MDO3032", "MDO3034",
    "MDO3052", "MDO3054", "MDO3102", "MDO3104",
}
_TOKEN_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_ANALOG_CHANNEL_RE = re.compile(r"^CH([1-8])$")
_MATH_CHANNEL_RE = re.compile(r"^MATH([1-8])$")
_DIGITAL_CHANNEL_RE = re.compile(r"^(?:D(?:[0-9]|1[0-5])|CH[1-8]_D[0-7])$")
_REMOTE_SCREENSHOT_PREFIX = "mcp_screenshot"
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_PNG_END = b"\x00\x00\x00\x00IEND\xaeB`\x82"

_INVALID_MEAS_THRESHOLD = 9e37
_DUAL_SOURCE_MEAS_TYPES = {
    "DELAY", "PHASE", "SETUP", "HOLD", "SKEW", "TIMETOSKEW", "RATIO",
}
_MSO_MEAS_ALIASES = {
    "OVERSHOOT": "POVERSHOOT",
    "RISE": "RISETIME",
    "FALL": "FALLTIME",
    "BURST": "BURSTWIDTH",
    "DUTY": "PDUTY",
}
_MDO_MEAS_ALIASES = {
    "RISETIME": "RISE",
    "FALLTIME": "FALL",
    "OVERSHOOT": "POVERSHOOT",
    "BURSTWIDTH": "BURST",
}


# =========================================================
# 内部辅助：型号识别、参数校验与安全解析
# =========================================================

def _get_model(scope) -> str:
    """在当前连接上识别型号；socket 和 VXI-11 连接均支持 query。"""
    idn = scope.query("*IDN?")
    fields = idn.split(",")
    if len(fields) < 2 or not fields[1].strip():
        raise ScopeCommandError(f"无法从 *IDN? 响应识别示波器型号: {idn!r}")
    return fields[1].strip().upper()


def _is_mdo3000(model: str) -> bool:
    return model in _MDO3000_MODELS


def _analog_channel_count(model: str) -> int:
    """根据型号推断模拟通道数量，默认 4 通道。"""
    m = model.upper()
    if m in _MDO3000_MODELS:
        return 2 if m.endswith("2") else 4
    match = re.match(r"^(?:MSO|DPO|MDO)[456]([468])", m)
    if match:
        return int(match.group(1))
    return 4


def _normalize_channel(channel: str, model: str = "", allow_math: bool = False,
                       allow_digital: bool = False) -> str:
    """校验并标准化通道名，避免非法 SCPI 片段直接拼进命令。"""
    if not isinstance(channel, str):
        raise ValueError(f"channel 必须是字符串，收到: {channel!r}")
    normalized = channel.strip().upper()

    analog_match = _ANALOG_CHANNEL_RE.fullmatch(normalized)
    if analog_match:
        idx = int(analog_match.group(1))
        max_ch = _analog_channel_count(model) if model else 8
        if not model and idx > 4:
            # 未传入 model 时也先放行 CH1..CH8，连上设备后再按真实通道数二次校验
            return normalized
        if idx > max_ch:
            supported = "/".join(f"CH{i}" for i in range(1, max_ch + 1))
            raise ValueError(f"{model or '该示波器'} 只有 {supported}，不支持 {normalized}")
        return normalized

    if allow_math and _MATH_CHANNEL_RE.fullmatch(normalized):
        return normalized
    if allow_digital and _DIGITAL_CHANNEL_RE.fullmatch(normalized):
        return normalized

    allowed = "CH1-CH4" if not model else "/".join(f"CH{i}" for i in range(1, _analog_channel_count(model) + 1))
    if allow_math:
        allowed += " 或 MATH1-MATH8"
    if allow_digital:
        allowed += " 或数字通道"
    raise ValueError(f"不支持的通道: {channel!r}，允许: {allowed}")


def _normalize_trigger_source(source: str, model: str = "") -> str:
    """校验触发源，支持模拟通道、AUX 和 LINE。"""
    if not isinstance(source, str):
        raise ValueError(f"source 必须是字符串，收到: {source!r}")
    normalized = source.strip().upper()
    if normalized in {"AUX", "LINE"}:
        return normalized
    return _normalize_channel(normalized, model)


def _normalize_token(value: str, field_name: str) -> str:
    """校验只允许作为单个 SCPI token 传入的字符串。"""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是字符串，收到: {value!r}")
    normalized = value.strip()
    if not normalized or not _TOKEN_PATTERN.fullmatch(normalized):
        raise ValueError(f"{field_name} 包含无效字符: {value!r}")
    return normalized


def _validate_positive_number(value, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} 必须是数值，收到: {value!r}")
    val = float(value)
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"{field_name} 必须是大于 0 的有限数值，收到: {value!r}")
    return val


def _validate_finite_number(value, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} 必须是数值，收到: {value!r}")
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{field_name} 必须是有限数值，收到: {value!r}")
    return val


def _parse_bool(raw: str) -> bool:
    return raw.strip().upper() in {"1", "ON", "TRUE"}


def _parse_float(raw: str):
    try:
        val = float(raw.strip())
        return val
    except (ValueError, AttributeError):
        return raw.strip()


def _unquote(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    return text


def _safe_query(scope, cmd: str, default=None, timeout: float = None):
    """查询可选字段，遇到错误/不支持时不中断整体状态汇总（可选短超时保护）。"""
    sock = getattr(scope, "sock", None)
    orig_timeout = getattr(scope, "timeout", None)
    changed = False
    if timeout is not None and sock is not None and hasattr(sock, "settimeout"):
        try:
            sock.settimeout(timeout)
            scope.timeout = timeout
            changed = True
        except OSError:
            pass
    try:
        return scope.query(cmd)
    except (ScopeConnectionError, ScopeCommandError):
        return default
    finally:
        if changed and orig_timeout is not None:
            try:
                sock.settimeout(orig_timeout)
                scope.timeout = orig_timeout
            except OSError:
                pass


def _is_channel_enabled(scope, model: str, channel: str) -> bool:
    """检查模拟通道或 Math 通道当前是否处于开启显示状态。"""
    if channel.startswith("MATH"):
        if _is_mdo3000(model):
            return _parse_bool(scope.query("SELect:MATH?"))
        math_list = scope.query("MATH:LIST?").strip().upper()
        if not math_list or math_list == "NONE":
            return False
        return channel in {item.strip() for item in math_list.split(",")}
    if channel.startswith("CH") and "_" not in channel:
        cmd = f"SELect:{channel}?" if _is_mdo3000(model) else f"DISplay:GLObal:{channel}:STATE?"
        return _parse_bool(scope.query(cmd))
    return True


def _is_invalid_meas_value(value) -> bool:
    return isinstance(value, (int, float)) and (
        not math.isfinite(value) or abs(value) >= _INVALID_MEAS_THRESHOLD
    )


def _compute_stats(times: list[float], voltages: list[float]) -> dict:
    if not voltages:
        return {}
    n = len(voltages)
    v_min = min(voltages)
    v_max = max(voltages)
    v_mean = sum(voltages) / n
    v_rms = math.sqrt(sum(v * v for v in voltages) / n)
    return {
        "v_min": v_min,
        "v_max": v_max,
        "v_pp": v_max - v_min,
        "v_mean": v_mean,
        "v_rms": v_rms,
        "t_start": times[0] if times else None,
        "t_end": times[-1] if times else None,
        "duration": (times[-1] - times[0]) if len(times) >= 2 else 0.0,
    }


def _decimate_uniform(times: list[float], voltages: list[float], max_points: int):
    """均匀降采样，保留首尾点以覆盖完整时间窗。"""
    n = len(voltages)
    if n <= max_points:
        return times, voltages, False, 1
    if max_points == 1:
        return [times[0]], [voltages[0]], True, n
    step = (n - 1) / (max_points - 1)
    indices = [round(i * step) for i in range(max_points)]
    return (
        [times[i] for i in indices],
        [voltages[i] for i in indices],
        True,
        round(step, 3),
    )


# =========================================================
# 连接测试 / 设备信息 / 全机状态总览
# =========================================================

def get_idn(ip: str, timeout: float = 5.0) -> str:
    """查询示波器型号、序列号、固件版本，用来验证网络连接是否通畅"""
    with TekScope(ip, timeout=timeout) as scope:
        return scope.query("*IDN?")


def _read_channel_state(scope, model: str, channel: str) -> dict:
    is_mdo = _is_mdo3000(model)
    enabled_cmd = f"SELect:{channel}?" if is_mdo else f"DISplay:GLObal:{channel}:STATE?"
    opt_tmo = 2.0 if is_mdo else None
    info = {
        "channel": channel,
        "enabled": _parse_bool(scope.query(enabled_cmd)),
        "scale": _parse_float(scope.query(f"{channel}:SCAle?")),
        "coupling": scope.query(f"{channel}:COUPling?").strip().upper(),
        "position": _parse_float(scope.query(f"{channel}:POSition?")),
        "offset": _parse_float(_safe_query(scope, f"{channel}:OFFSet?", "", timeout=opt_tmo)),
        "bandwidth": _parse_float(_safe_query(scope, f"{channel}:BANdwidth?", "", timeout=opt_tmo)),
        "termination": _parse_float(_safe_query(scope, f"{channel}:TERmination?", "", timeout=opt_tmo)),
        "invert": _parse_bool(_safe_query(scope, f"{channel}:INVert?", "0", timeout=opt_tmo) or "0"),
        "probe_gain": _parse_float(_safe_query(scope, f"{channel}:PROBe:GAIN?", "", timeout=opt_tmo)),
    }
    if not is_mdo:
        info["label"] = _unquote(_safe_query(scope, f"{channel}:LABel:NAMe?", '""') or '""')
        info["probe_type"] = _unquote(_safe_query(scope, f"{channel}:PROBe:ID:TYPe?", '""') or '""')
        info["units"] = _unquote(_safe_query(scope, f"{channel}:PROBe:UNIts?", '""') or '""')
    else:
        info["label"] = _unquote(_safe_query(scope, f"{channel}:LABel?", '""', timeout=opt_tmo) or '""')
        info["units"] = _unquote(_safe_query(scope, f"{channel}:PROBe:UNIts?", '""', timeout=opt_tmo) or '""')
    return info


def _read_horizontal_state(scope, model: str) -> dict:
    is_mdo = _is_mdo3000(model)
    opt_tmo = 2.0 if is_mdo else None
    info = {
        "scale": _parse_float(scope.query("HORizontal:SCAle?")),
        "position": _parse_float(scope.query("HORizontal:POSition?")),
        "record_length": int(float(scope.query("HORizontal:RECOrdlength?"))),
    }
    if not is_mdo:
        info["mode"] = scope.query("HORizontal:MODE?").strip().upper()
        info["sample_rate"] = _parse_float(scope.query("HORizontal:MODE:SAMPLERate?"))
        info["delay_mode"] = _parse_bool(scope.query("HORizontal:DELay:MODe?"))
        info["delay_time"] = _parse_float(scope.query("HORizontal:DELay:TIMe?"))
        info["roll_mode"] = _parse_bool(scope.query("HORizontal:ROLL?"))
    else:
        sr = _safe_query(scope, "HORizontal:SAMPLERate?", None, timeout=opt_tmo)
        info["sample_rate"] = _parse_float(sr) if sr is not None else None
        dm = _safe_query(scope, "HORizontal:DELay:MODe?", None, timeout=opt_tmo)
        info["delay_mode"] = _parse_bool(dm) if dm is not None else None
        dt = _safe_query(scope, "HORizontal:DELay:TIMe?", None, timeout=opt_tmo)
        info["delay_time"] = _parse_float(dt) if dt is not None else None
    return info


_MDO_BUS_OPTION_KEYWORDS = (
    "EMBD", "COMP", "AUTO", "AERO", "AUDIO", "FLEX", "USB", "MSO", "BUS", "I2C", "SPI", "RS232", "CAN",
)


def _mdo_has_bus_option(scope) -> bool:
    """检查 MDO3000 是否安装协议总线/MSO 选件，避免无选件机型查询 SELect:B1? 导致无响应超时。"""
    opt = (_safe_query(scope, "*OPT?", "", timeout=2.0) or "").upper()
    return any(kw in opt for kw in _MDO_BUS_OPTION_KEYWORDS)


def _read_trigger_state(scope, model: str) -> dict:
    is_mdo = _is_mdo3000(model)
    opt_tmo = 2.0 if is_mdo else None
    trig_type = scope.query("TRIGger:A:TYPe?").strip().upper()
    info = {
        "trigger_state": scope.query("TRIGger:STATE?").strip().upper(),
        "type": trig_type,
        "mode": scope.query("TRIGger:A:MODe?").strip().upper(),
        "holdoff_time": _parse_float(_safe_query(scope, "TRIGger:A:HOLDoff:TIMe?", "", timeout=opt_tmo)),
    }
    if not is_mdo:
        info["holdoff_by"] = scope.query("TRIGger:A:HOLDoff:BY?").strip().upper()
    if trig_type == "EDGE":
        source = scope.query("TRIGger:A:EDGE:SOUrce?").strip().upper()
        info["source"] = source
        info["slope"] = scope.query("TRIGger:A:EDGE:SLOpe?").strip().upper()
        cpl = _safe_query(scope, "TRIGger:A:EDGE:COUPling?", "", timeout=opt_tmo)
        info["coupling"] = cpl.strip().upper() if cpl else ""
        if _ANALOG_CHANNEL_RE.fullmatch(source):
            info["level"] = _parse_float(scope.query(f"TRIGger:A:LEVel:{source}?"))
        elif source == "AUX":
            info["level"] = _parse_float(_safe_query(scope, "TRIGger:A:LEVel:AUXin?", "", timeout=opt_tmo))
    elif trig_type in {"PULSE", "PULSEWIDTH", "WIDTH"}:
        # 实机验证：MSO 4/5/6 与 MDO3000 均使用 TRIGger:A:PULsewidth:* 前缀
        pw_prefix = "TRIGger:A:PULsewidth"
        source = (_safe_query(scope, f"{pw_prefix}:SOUrce?", "", timeout=opt_tmo) or "").strip().upper()
        info["source"] = source
        info["pulse_polarity"] = (_safe_query(scope, f"{pw_prefix}:POLarity?", "", timeout=opt_tmo) or "").strip().upper()
        info["pulse_when"] = (_safe_query(scope, f"{pw_prefix}:WHEn?", "", timeout=opt_tmo) or "").strip().upper()
        info["pulse_width"] = _parse_float(_safe_query(scope, f"{pw_prefix}:WIDth?", "", timeout=opt_tmo))
        if _ANALOG_CHANNEL_RE.fullmatch(source):
            info["level"] = _parse_float(scope.query(f"TRIGger:A:LEVel:{source}?"))
    return info


def _read_acquisition_state(scope) -> dict:
    return {
        "running": _parse_bool(scope.query("ACQuire:STATE?")),
        "stop_after": scope.query("ACQuire:STOPAfter?").strip().upper(),
        "mode": scope.query("ACQuire:MODe?").strip().upper(),
        "num_avg": int(float(scope.query("ACQuire:NUMAVg?"))),
        "num_acquisitions": int(float(scope.query("ACQuire:NUMACq?"))),
        "trigger_state": scope.query("TRIGger:STATE?").strip().upper(),
    }


def _read_panel_measurements_on_scope(scope, model: str) -> list[dict]:
    results = []
    if _is_mdo3000(model):
        for idx in range(1, 5):
            slot = f"MEAS{idx}"
            if not _parse_bool(scope.query(f"MEASUrement:{slot}:STATE?")):
                continue
            m_type = scope.query(f"MEASUrement:{slot}:TYPe?").strip().upper()
            src1 = scope.query(f"MEASUrement:{slot}:SOUrce1?").strip().upper()
            raw_val = _parse_float(scope.query(f"MEASUrement:{slot}:VALue?"))
            valid = not _is_invalid_meas_value(raw_val) and isinstance(raw_val, (int, float))
            item = {
                "slot": slot,
                "type": m_type,
                "source1": src1,
                "value": raw_val if valid else None,
                "valid": valid,
            }
            if not valid:
                item["raw_value"] = raw_val
            if m_type in _DUAL_SOURCE_MEAS_TYPES:
                item["source2"] = scope.query(f"MEASUrement:{slot}:SOUrce2?").strip().upper()
            results.append(item)
        return results

    raw_list = scope.query("MEASUrement:LIST?").strip().upper()
    if not raw_list or raw_list == "NONE":
        return results
    for slot in [s.strip() for s in raw_list.split(",") if s.strip()]:
        m_type = scope.query(f"MEASUrement:{slot}:TYPe?").strip().upper()
        src1 = scope.query(f"MEASUrement:{slot}:SOUrce1?").strip().upper()
        cur_val = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:CURRentacq:MEAN?"))
        all_mean = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:MEAN?"))
        all_min = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:MINimum?"))
        all_max = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:MAXimum?"))
        all_std = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:STDDev?"))
        pop_raw = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:POPUlation?"))
        valid = isinstance(cur_val, (int, float)) and not _is_invalid_meas_value(cur_val)
        item = {
            "slot": slot,
            "type": m_type,
            "source1": src1,
            "value": cur_val if valid else None,
            "valid": valid,
            "stats": {
                "mean": None if _is_invalid_meas_value(all_mean) else all_mean,
                "min": None if _is_invalid_meas_value(all_min) else all_min,
                "max": None if _is_invalid_meas_value(all_max) else all_max,
                "stddev": None if _is_invalid_meas_value(all_std) else all_std,
                "population": int(pop_raw) if isinstance(pop_raw, (int, float)) else 0,
            },
        }
        if not valid:
            item["raw_value"] = cur_val
        if m_type in _DUAL_SOURCE_MEAS_TYPES:
            item["source2"] = scope.query(f"MEASUrement:{slot}:SOUrce2?").strip().upper()
        results.append(item)
    return results


def get_scope_status(ip: str) -> dict:
    """一次性只读查询示波器完整当前状态（通道/时基/触发/采集/面板测量/Math/Bus/光标）。"""
    with TekScope(ip) as scope:
        idn = scope.query("*IDN?")
        fields = idn.split(",")
        if len(fields) < 2 or not fields[1].strip():
            raise ScopeCommandError(f"无法从 *IDN? 响应识别示波器型号: {idn!r}")
        model = fields[1].strip().upper()
        ch_count = _analog_channel_count(model)

        channels = {
            f"CH{i}": _read_channel_state(scope, model, f"CH{i}")
            for i in range(1, ch_count + 1)
        }
        horizontal = _read_horizontal_state(scope, model)
        trigger = _read_trigger_state(scope, model)
        acquisition = _read_acquisition_state(scope)
        measurements = _read_panel_measurements_on_scope(scope, model)

        if _is_mdo3000(model):
            math_list = ["MATH"] if _parse_bool(scope.query("SELect:MATH?")) else []
            bus_list = []
            if _mdo_has_bus_option(scope):
                for i in range(1, 3):
                    val = _safe_query(scope, f"SELect:B{i}?", "0", timeout=2.0)
                    if val and _parse_bool(val):
                        bus_list.append(f"B{i}")
            cursor_enabled = scope.query("CURSor:FUNCtion?").strip().upper() != "OFF"
        else:
            raw_math = scope.query("MATH:LIST?").strip().upper()
            math_list = [] if (not raw_math or raw_math == "NONE") else [x.strip() for x in raw_math.split(",") if x.strip()]
            raw_bus = scope.query("BUS:LIST?").strip().upper()
            bus_list = [] if (not raw_bus or raw_bus == "NONE") else [x.strip() for x in raw_bus.split(",") if x.strip()]
            cursor_enabled = _parse_bool(scope.query("DISplay:WAVEView1:CURSor:CURSOR1:STATE?"))

        errors = scope.check_error()

    return {
        "ip": ip,
        "idn": idn,
        "model": model,
        "channel_count": ch_count,
        "acquisition": acquisition,
        "horizontal": horizontal,
        "trigger": trigger,
        "channels": channels,
        "panel_measurements": measurements,
        "math_list": math_list,
        "bus_list": bus_list,
        "cursor_enabled": cursor_enabled,
        "scope_errors": errors,
    }


# =========================================================
# 截图
# =========================================================

def get_screenshot(ip: str, local_path: str) -> str:
    """通过 VXI-11 截取当前屏幕并保存为本地 PNG 文件。"""
    remote_filename = f"{_REMOTE_SCREENSHOT_PREFIX}_{os.getpid()}_{int(time.time() * 1000)}.png"

    with scope_lock(ip):
        resource_manager = pyvisa.ResourceManager("@py")
        instrument = None
        original_filename = None
        original_format = None
        data = b""

        try:
            instrument = resource_manager.open_resource(f"TCPIP0::{ip}::inst0::INSTR")
            instrument.timeout = 60_000  # PyVISA 超时单位毫秒

            if _is_mdo3000(_get_model(instrument)):
                instrument.write("HEADer OFF")
                original_format = instrument.query("SAVE:IMAGe:FILEFormat?").strip()
                instrument.write("SAVE:IMAGe:FILEFormat PNG")
                if instrument.query("*OPC?").strip() != "1":
                    raise ScopeCommandError("MDO3000 未确认截图格式已设置完成")
                # START 将图像发回当前接口；不带 START 会送到打印机。
                instrument.write("HARDCopy STARt")
            else:
                original_filename = instrument.query("SAVE:IMAGe:FILEName?").strip()
                instrument.write(f'SAVE:IMAGe:FILEName "{remote_filename}"')
                instrument.write("SAVE:IMAGe")
                if instrument.query("*OPC?").strip() != "1":
                    raise ScopeCommandError("示波器未确认截图文件已保存完成")
                instrument.write(f'FILESystem:READFile "{remote_filename}"')
            data = instrument.read_raw()
        except pyvisa.errors.VisaIOError as e:
            raise ScopeConnectionError(f"通过 VXI-11 读取示波器截图失败: {e}") from e
        finally:
            if instrument is not None:
                if original_filename is not None:
                    try:
                        instrument.write(f'FILESystem:DELEte "{remote_filename}"')
                    except pyvisa.errors.VisaIOError:
                        pass
                    try:
                        instrument.write(f"SAVE:IMAGe:FILEName {original_filename}")
                    except pyvisa.errors.VisaIOError:
                        pass
                if original_format is not None:
                    try:
                        instrument.write(f"SAVE:IMAGe:FILEFormat {original_format}")
                    except pyvisa.errors.VisaIOError:
                        pass
                instrument.close()
            resource_manager.close()

    end_index = data.find(_PNG_END)
    if not data.startswith(_PNG_HEADER) or end_index < 0:
        raise ScopeCommandError("示波器返回的截图不是完整的 PNG 数据")

    parent = os.path.dirname(os.path.abspath(local_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(local_path, "wb") as f:
        f.write(data[:end_index + len(_PNG_END)])

    return local_path


# =========================================================
# 波形原始数据（高精度二进制 + 精确时间轴 + 降采样 + 落盘 CSV）
# =========================================================

def _read_single_channel_waveform(
    scope,
    model: str,
    channel: str,
    max_points: int = 2000,
    encoding: str = "binary",
    byte_width: int = 2,
    start_point: int = None,
    stop_point: int = None,
    save_csv_path: str = None,
    include_data: bool = True,
) -> dict:
    channel = _normalize_channel(channel, model, allow_math=True, allow_digital=True)

    # 先校验通道是否显示，避免关通道时 WFMOutpre / CURVE? 挂死超时 30 秒
    if not _is_channel_enabled(scope, model, channel):
        raise ScopeCommandError(
            f"通道 {channel} 当前未开启显示，无法读取波形。请先用 set_channel 开启 {channel}"
        )

    scope.clear_errors()
    scope.write(f"DATa:SOUrce {channel}")
    enc_norm = encoding.strip().lower()
    if enc_norm not in {"binary", "ascii"}:
        raise ValueError("encoding 只能是 'binary' 或 'ascii'")
    if byte_width not in {1, 2}:
        raise ValueError("byte_width 只能是 1 或 2")

    record_length = int(float(scope.query("HORizontal:RECOrdlength?")))
    start = 1 if start_point is None else int(start_point)
    stop = record_length if stop_point is None else min(int(stop_point), record_length)
    if start < 1 or stop < start:
        raise ValueError(f"无效的采样范围: start_point={start}, stop_point={stop}, record_length={record_length}")

    # 防止超大记录长度（如 10M 点）一次全量传输导致超时或内存暴涨
    max_transfer_points = 1_000_000 if enc_norm == "ascii" else 2_000_000
    truncated_by_limit = False
    if stop_point is None and (stop - start + 1) > max_transfer_points:
        stop = start + max_transfer_points - 1
        truncated_by_limit = True
    elif enc_norm == "ascii" and _is_mdo3000(model) and (stop - start + 1) > 1_000_000:
        stop = start + 1_000_000 - 1
        truncated_by_limit = True

    scope.write("DATa:ENCdg SRIBINARY" if enc_norm == "binary" else "DATa:ENCdg ASCIi")
    scope.write(f"DATa:WIDth {byte_width}")
    scope.write(f"DATa:STARt {start}")
    scope.write(f"DATa:STOP {stop}")

    # 读取波形换算前导参数（若通道刚开启或尚未触发捕获到任何数据点，MSO4/5/6 会无响应超时）
    try:
        x_incr = float(scope.query("WFMOutpre:XINcr?"))
    except ScopeConnectionError as e:
        raise ScopeCommandError(
            f"读取 {channel} 波形前导参数超时：通道当前可能暂无已采集的有效波形数据"
            f"（例如刚开启通道、处于 NORMAL 等待触发状态或未完成首帧采集）。原始错误: {e}"
        ) from e
    x_zero = float(scope.query("WFMOutpre:XZEro?"))
    pt_off_raw = _safe_query(scope, "WFMOutpre:PT_Off?", "0")
    pt_off = float(pt_off_raw) if pt_off_raw not in (None, "") else 0.0
    y_mult = float(scope.query("WFMOutpre:YMUlt?"))
    y_zero = float(scope.query("WFMOutpre:YZEro?"))
    y_off = float(scope.query("WFMOutpre:YOFf?"))
    actual_width_raw = _safe_query(scope, "WFMOutpre:BYT_Nr?", str(byte_width))
    actual_width = int(float(actual_width_raw)) if actual_width_raw else byte_width
    byte_order = (_safe_query(scope, "WFMOutpre:BYT_Or?", "LSB") or "LSB").strip().upper()
    nr_pt_raw = _safe_query(scope, "WFMOutpre:NR_Pt?", None)
    expected_pts = int(float(nr_pt_raw)) if nr_pt_raw else (stop - start + 1)

    if enc_norm == "binary":
        raw_bytes = scope.query_raw_block("CURVE?")
        if actual_width == 1:
            fmt_char = "b"
        elif actual_width == 2:
            fmt_char = "h"
        elif actual_width == 4:
            fmt_char = "i"
        else:
            raise ScopeCommandError(f"不支持的波形字节宽度: {actual_width}")
        endian = "<" if byte_order.startswith("LSB") else ">"
        count = len(raw_bytes) // actual_width
        raw_values = struct.unpack(f"{endian}{count}{fmt_char}", raw_bytes[:count * actual_width])
    else:
        raw_text = scope.query("CURVE?", max_bytes=max(1 << 20, expected_pts * 32))
        raw_values = [float(v) for v in raw_text.split(",") if v.strip() != ""]

    # 精确时间轴与电压换算：t[i] = XZEro + (i - PT_Off) * XINcr
    full_times = [x_zero + (i - pt_off) * x_incr for i in range(len(raw_values))]
    full_voltages = [(v - y_off) * y_mult + y_zero for v in raw_values]
    stats = _compute_stats(full_times, full_voltages)

    csv_written = None
    if save_csv_path:
        parent = os.path.dirname(os.path.abspath(save_csv_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(save_csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["time_s", f"{channel}_v"])
            for t, v in zip(full_times, full_voltages):
                writer.writerow([f"{t:.12g}", f"{v:.9g}"])
        csv_written = os.path.abspath(save_csv_path)

    if include_data:
        out_times, out_voltages, decimated, dec_step = _decimate_uniform(
            full_times, full_voltages, max_points
        )
    else:
        out_times, out_voltages, decimated, dec_step = [], [], len(full_voltages) > 0, 0

    trigger_state = (_safe_query(scope, "TRIGger:STATE?", "") or "").strip().upper()
    errors = scope.check_error()

    return {
        "channel": channel,
        "n_points": len(out_voltages),
        "total_points": len(full_voltages),
        "record_length": record_length,
        "truncated_by_limit": truncated_by_limit,
        "decimated": decimated,
        "decimation_step": dec_step,
        "encoding": enc_norm,
        "byte_width": actual_width,
        "x_incr": x_incr,
        "sample_rate": (1.0 / x_incr) if x_incr > 0 else None,
        "pt_off": pt_off,
        "trigger_state": trigger_state,
        "stats": stats,
        "csv_path": csv_written,
        "time": out_times,
        "voltage": out_voltages,
        "scope_errors": errors,
    }


def get_waveform(
    ip: str,
    channel: str = "CH1",
    max_points: int = 2000,
    encoding: str = "binary",
    byte_width: int = 2,
    start_point: int = None,
    stop_point: int = None,
    save_csv_path: str = None,
    include_data: bool = True,
) -> dict:
    """
    读取指定通道的波形数据（默认 16-bit 二进制高速传输 + 全屏均匀降采样 + 精确 PT_Off 时间轴）。

    - 通道未显示时立即报错，避免超时挂死。
    - 统计信息 stats 基于全量原始采样计算。
    - 可选通过 save_csv_path 将全量原始波形落盘为 CSV，并用 include_data=False 避免大数组占上下文。
    """
    channel = _normalize_channel(channel, allow_math=True, allow_digital=True)
    if isinstance(max_points, bool) or not isinstance(max_points, int) or max_points <= 0:
        raise ValueError("max_points 必须是大于 0 的整数")
    if start_point is not None and (isinstance(start_point, bool) or not isinstance(start_point, int) or start_point < 1):
        raise ValueError("start_point 必须是大于等于 1 的整数")
    if stop_point is not None and (isinstance(stop_point, bool) or not isinstance(stop_point, int) or stop_point < 1):
        raise ValueError("stop_point 必须是大于等于 1 的整数")

    with TekScope(ip) as scope:
        model = _get_model(scope)
        return _read_single_channel_waveform(
            scope=scope,
            model=model,
            channel=channel,
            max_points=max_points,
            encoding=encoding,
            byte_width=byte_width,
            start_point=start_point,
            stop_point=stop_point,
            save_csv_path=save_csv_path,
            include_data=include_data,
        )


def get_multi_waveform(
    ip: str,
    channels: list[str],
    max_points: int = 1000,
    freeze: bool = True,
    encoding: str = "binary",
    byte_width: int = 2,
    save_csv_path: str = None,
    include_data: bool = True,
) -> dict:
    """
    同步读取多个通道波形。默认先冻结当前采集帧，保证多通道时间戳严格同步，
    读取完毕后若原为运行态则自动恢复运行。
    """
    if not isinstance(channels, list) or not channels:
        raise ValueError("channels 必须是非空通道列表，例如 ['CH1', 'CH2']")
    if isinstance(max_points, bool) or not isinstance(max_points, int) or max_points <= 0:
        raise ValueError("max_points 必须是大于 0 的整数")

    norm_channels = [_normalize_channel(ch, allow_math=True, allow_digital=True) for ch in channels]
    full_series: dict[str, tuple[list[float], list[float]]] = {}
    out_channels: dict[str, dict] = {}

    with TekScope(ip) as scope:
        model = _get_model(scope)
        norm_channels = [_normalize_channel(ch, model, allow_math=True, allow_digital=True) for ch in norm_channels]

        was_running = False
        if freeze:
            was_running = _parse_bool(scope.query("ACQuire:STATE?"))
            if was_running:
                # 若通道刚开启，留出短暂采集缓冲时间，避免暂停在 0 采样点瞬间导致 WFMOutpre 无响应
                time.sleep(0.15)
                scope.write("ACQuire:STATE OFF")
                time.sleep(0.05)

        try:
            for ch in norm_channels:
                # 若需要合并 CSV，这里先全量拿到原始点（通过临时不降采样或直接读）
                res = _read_single_channel_waveform(
                    scope=scope,
                    model=model,
                    channel=ch,
                    max_points=max_points if not save_csv_path else 10_000_000,
                    encoding=encoding,
                    byte_width=byte_width,
                    save_csv_path=None,
                    include_data=True if save_csv_path else include_data,
                )
                if save_csv_path:
                    full_series[ch] = (res["time"], res["voltage"])
                    if include_data:
                        t_dec, v_dec, dec, step = _decimate_uniform(res["time"], res["voltage"], max_points)
                        res["time"] = t_dec
                        res["voltage"] = v_dec
                        res["n_points"] = len(v_dec)
                        res["decimated"] = dec
                        res["decimation_step"] = step
                    else:
                        res["time"] = []
                        res["voltage"] = []
                        res["n_points"] = 0
                out_channels[ch] = res
        finally:
            if freeze and was_running:
                scope.write("ACQuire:STATE ON")

    csv_written = None
    if save_csv_path and full_series:
        parent = os.path.dirname(os.path.abspath(save_csv_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        ref_ch = norm_channels[0]
        ref_times = full_series[ref_ch][0]
        min_len = min(len(full_series[ch][1]) for ch in norm_channels)
        with open(save_csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["time_s"] + [f"{ch}_v" for ch in norm_channels])
            for i in range(min_len):
                row = [f"{ref_times[i]:.12g}"] + [f"{full_series[ch][1][i]:.9g}" for ch in norm_channels]
                writer.writerow(row)
        csv_written = os.path.abspath(save_csv_path)

    return {
        "channels": out_channels,
        "frozen_during_capture": freeze,
        "csv_path": csv_written,
    }


# =========================================================
# 自动测量值（零面板污染 + 统计值 + 批量 + 面板读取）
# =========================================================

def _measure_single_on_scope(
    scope,
    model: str,
    channel: str,
    meas_type: str,
    source2: str = None,
    include_stats: bool = True,
) -> dict:
    channel = _normalize_channel(channel, model, allow_math=True)
    meas_type = _normalize_token(meas_type, "meas_type")
    if source2 is not None:
        source2 = _normalize_channel(source2, model, allow_math=True)

    scope.clear_errors()
    if _is_mdo3000(model):
        mapped_type = _MDO_MEAS_ALIASES.get(meas_type.upper(), meas_type.upper())
        scope.write(f"MEASUrement:IMMed:SOUrce1 {channel}")
        if source2 is not None:
            scope.write(f"MEASUrement:IMMed:SOUrce2 {source2}")
        scope.write(f"MEASUrement:IMMed:TYPe {mapped_type}")
        if scope.query("*OPC?") != "1":
            raise ScopeCommandError("MDO3000 未确认测量设置已完成")
        errs = scope.check_error()
        if errs:
            raise ScopeCommandError(
                f"{model} 拒绝测量配置 ({channel}, {meas_type} -> {mapped_type}): {'; '.join(errs)}"
            )
        value_str = scope.query("MEASUrement:IMMed:VALue?")
        value = _parse_float(value_str)
        if _is_invalid_meas_value(value):
            raise ScopeCommandError(
                f"{model} 无法完成 {channel} 的 {meas_type} 测量（返回 {value_str}）。"
                "请确认通道已显示、信号有效且存在足够边沿/周期"
            )
        res = {"channel": channel, "type": meas_type, "mapped_type": mapped_type, "value": value}
        if source2 is not None:
            res["source2"] = source2
        return res

    # MSO 4/5/6：动态创建临时测量槽位并在 finally 删除，彻底不覆盖用户的 MEAS1
    mapped_type = _MSO_MEAS_ALIASES.get(meas_type.upper(), meas_type.upper())
    before_raw = scope.query("MEASUrement:LIST?").strip().upper()
    before_slots = set() if (not before_raw or before_raw == "NONE") else {
        s.strip() for s in before_raw.split(",") if s.strip()
    }

    scope.write(f"MEASUrement:ADDMEAS {mapped_type}")
    errs = scope.check_error()
    if errs:
        raise ScopeCommandError(
            f"{model} 不支持测量类型 {meas_type!r} (映射为 {mapped_type!r}): {'; '.join(errs)}"
        )

    after_raw = scope.query("MEASUrement:LIST?").strip().upper()
    after_slots = [s.strip() for s in after_raw.split(",") if s.strip() and s.strip() != "NONE"]
    new_slots = [s for s in after_slots if s not in before_slots]
    if not new_slots:
        raise ScopeCommandError(
            f"{model} 无法创建测量类型 {meas_type!r} ({mapped_type!r})，请确认测量类型名称是否受该型号支持"
            f"（当前面板列表: {after_raw}）"
        )
    slot = new_slots[-1]

    try:
        scope.write(f"MEASUrement:{slot}:SOUrce1 {channel}")
        if source2 is not None:
            scope.write(f"MEASUrement:{slot}:SOUrce2 {source2}")
        errs = scope.check_error()
        if errs:
            raise ScopeCommandError(
                f"{model} 设置测量源失败 ({channel}, source2={source2}, {mapped_type}): {'; '.join(errs)}"
            )

        # 轮询等待一次有效测量刷新（最多约 0.8s，拿到有效值立刻结束）
        value = None
        value_str = ""
        for _ in range(5):
            time.sleep(0.16)
            value_str = scope.query(f"MEASUrement:{slot}:RESUlts:CURRentacq:MEAN?")
            value = _parse_float(value_str)
            if isinstance(value, (int, float)) and not _is_invalid_meas_value(value):
                break

        if _is_invalid_meas_value(value):
            raise ScopeCommandError(
                f"{model} 无法完成 {channel} 的 {meas_type} ({mapped_type}) 测量（返回 {value_str}）。"
                "请确认通道已显示、信号有效且窗口内有完整特征（如频率/上升时间需要边沿）"
            )

        result = {
            "channel": channel,
            "type": meas_type,
            "mapped_type": mapped_type,
            "value": value,
        }
        if source2 is not None:
            result["source2"] = source2
        if include_stats:
            all_mean = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:MEAN?"))
            all_min = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:MINimum?"))
            all_max = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:MAXimum?"))
            all_std = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:STDDev?"))
            pop = _parse_float(scope.query(f"MEASUrement:{slot}:RESUlts:ALLAcqs:POPUlation?"))
            result["stats"] = {
                "mean": None if _is_invalid_meas_value(all_mean) else all_mean,
                "min": None if _is_invalid_meas_value(all_min) else all_min,
                "max": None if _is_invalid_meas_value(all_max) else all_max,
                "stddev": None if _is_invalid_meas_value(all_std) else all_std,
                "population": int(pop) if isinstance(pop, (int, float)) else 0,
            }
        return result
    finally:
        try:
            scope.write(f'MEASUrement:DELete "{slot}"')
        except (ScopeConnectionError, ScopeCommandError):
            pass


def get_measurement(
    ip: str,
    channel: str = "CH1",
    meas_type: str = "FREQUENCY",
    source2: str = None,
    include_stats: bool = True,
) -> dict:
    """
    读取自动测量值（自动处理型号差异与别名映射，不污染示波器面板已有测量项）。
    支持单源与双源测量（如 DELAY / PHASE，传入 source2）。
    """
    channel = _normalize_channel(channel, allow_math=True)
    meas_type = _normalize_token(meas_type, "meas_type")
    if source2 is not None:
        source2 = _normalize_channel(source2, allow_math=True)

    with TekScope(ip) as scope:
        model = _get_model(scope)
        return _measure_single_on_scope(
            scope, model, channel, meas_type, source2=source2, include_stats=include_stats
        )


def get_panel_measurements(ip: str) -> dict:
    """只读读取示波器面板上当前已配置的全部测量项（含当前值与累计统计）。"""
    with TekScope(ip) as scope:
        model = _get_model(scope)
        items = _read_panel_measurements_on_scope(scope, model)
        errors = scope.check_error()
    return {"model": model, "count": len(items), "measurements": items, "scope_errors": errors}


def batch_measurements(ip: str, items: list[dict]) -> dict:
    """
    在单次连接中批量执行多个测量项，不污染面板测量槽位。
    items 示例: [{"channel": "CH1", "meas_type": "PK2PK"}, {"channel": "CH1", "meas_type": "DELAY", "source2": "CH2"}]
    """
    if not isinstance(items, list) or not items:
        raise ValueError("items 必须是非空字典列表")
    results = []
    with TekScope(ip) as scope:
        model = _get_model(scope)
        for item in items:
            if not isinstance(item, dict):
                results.append({"error": f"无效测量项: {item!r}"})
                continue
            ch = item.get("channel", "CH1")
            mt = item.get("meas_type", "FREQUENCY")
            src2 = item.get("source2")
            try:
                res = _measure_single_on_scope(scope, model, ch, mt, source2=src2, include_stats=True)
                results.append(res)
            except (ScopeCommandError, ValueError, TypeError) as e:
                results.append({"channel": ch, "type": mt, "error": str(e)})
    return {"model": model, "results": results}


# =========================================================
# 通道设置（完整基础属性 + 回读校验）
# =========================================================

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
    设置通道参数，未传的参数保持原样不动，写入后回读硬件真实状态并提示静默忽略或步进量化。
    """
    channel = _normalize_channel(channel)
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值")
    if invert is not None and not isinstance(invert, bool):
        raise ValueError("invert 必须是布尔值")
    if scale is not None:
        scale = _validate_positive_number(scale, "scale")
    if position is not None:
        position = _validate_finite_number(position, "position")
    if offset is not None:
        offset = _validate_finite_number(offset, "offset")
    if coupling is not None:
        coupling = str(coupling).strip().upper()
        if coupling not in {"AC", "DC", "DCREJECT"}:
            raise ValueError("coupling 只能是 AC、DC 或 DCREJECT")
    if termination is not None:
        termination = _validate_positive_number(termination, "termination")
        if termination not in {50.0, 1e6}:
            raise ValueError("termination 只能是 50 或 1000000 (1MΩ)")
    if bandwidth is not None:
        bw_str = str(bandwidth).strip().upper()
        if bw_str in {"FULL", "TWENTY", "TWOFIFTY"}:
            bw_cmd_val = bw_str
        else:
            bw_num = _validate_positive_number(float(bw_str), "bandwidth")
            bw_cmd_val = f"{bw_num:g}"
    else:
        bw_cmd_val = None
    if probe_gain is not None:
        probe_gain = _validate_positive_number(probe_gain, "probe_gain")
    if label is not None:
        if not isinstance(label, str) or any(c in label for c in ('"', "\n", "\r")):
            raise ValueError("label 不能包含双引号或换行符")

    applied = {}
    warnings = []
    with TekScope(ip) as scope:
        model = _get_model(scope)
        channel = _normalize_channel(channel, model)
        is_mdo = _is_mdo3000(model)
        scope.clear_errors()

        if enabled is not None:
            state = "ON" if enabled else "OFF"
            command = f"SELect:{channel}" if is_mdo else f"DISplay:GLObal:{channel}:STATE"
            scope.write(f"{command} {state}")
            applied["enabled"] = enabled
        if scale is not None:
            scope.write(f"{channel}:SCAle {scale}")
            applied["scale"] = scale
        if coupling is not None:
            scope.write(f"{channel}:COUPling {coupling}")
            applied["coupling"] = coupling
        if position is not None:
            scope.write(f"{channel}:POSition {position}")
            applied["position"] = position
        if offset is not None:
            scope.write(f"{channel}:OFFSet {offset}")
            applied["offset"] = offset
        if bw_cmd_val is not None:
            scope.write(f"{channel}:BANdwidth {bw_cmd_val}")
            applied["bandwidth"] = bw_cmd_val
        if termination is not None:
            scope.write(f"{channel}:TERmination {termination:g}")
            applied["termination"] = termination
        if invert is not None:
            scope.write(f"{channel}:INVert {'ON' if invert else 'OFF'}")
            applied["invert"] = invert
        if label is not None:
            cmd = f"{channel}:LABel" if is_mdo else f"{channel}:LABel:NAMe"
            scope.write(f'{cmd} "{label}"')
            applied["label"] = label
        if probe_gain is not None:
            scope.write(f"{channel}:PROBe:GAIN {probe_gain}")
            applied["probe_gain"] = probe_gain

        errors = scope.check_error()
        actual = _read_channel_state(scope, model, channel)

    # 比对请求值与硬件回读值，捕获静默忽略/步进量化
    if coupling is not None and actual.get("coupling") != coupling:
        warnings.append(f"coupling 请求为 {coupling}，但仪器实际保持为 {actual.get('coupling')}（可能受当前探头/阻抗限制）")
    if termination is not None and isinstance(actual.get("termination"), (int, float)):
        if abs(actual["termination"] - termination) > 1.0:
            warnings.append(f"termination 请求为 {termination:g}Ω，但仪器实际为 {actual['termination']:g}Ω")
    if scale is not None and isinstance(actual.get("scale"), (int, float)):
        if abs(actual["scale"] - scale) > max(1e-9, abs(scale) * 0.02):
            warnings.append(f"scale 请求为 {scale:g}，仪器量化调整为 {actual['scale']:g}")

    return {
        "channel": channel,
        "applied": applied,
        "actual": actual,
        "warnings": warnings,
        "scope_errors": errors,
    }


# =========================================================
# 触发设置（修复 MSO44 电平失效 + 支持脉宽/耦合/释抑/50% + 回读）
# =========================================================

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
    设置触发参数（支持边沿触发与脉宽触发，未传字段保持不变），写入后回读真实生效值。
    """
    if source is not None:
        source = _normalize_trigger_source(source)
    if level is not None:
        level = _validate_finite_number(level, "level")
    if mode is not None:
        mode = str(mode).strip().upper()
        if mode not in {"AUTO", "NORMAL"}:
            raise ValueError("mode 只能是 AUTO 或 NORMAL")
    if slope is not None:
        slope = str(slope).strip().upper()
        if slope not in {"RISE", "FALL", "EITHER"}:
            raise ValueError("slope 只能是 RISE、FALL 或 EITHER")
    if trigger_type is not None:
        trigger_type = str(trigger_type).strip().upper()
        if trigger_type not in {"EDGE", "PULSEWIDTH", "WIDTH", "RUNT", "TIMEOUT", "LOGIC", "BUS"}:
            raise ValueError("trigger_type 只能是 EDGE / PULSEWIDTH / RUNT / TIMEOUT / LOGIC / BUS")
    if coupling is not None:
        coupling = str(coupling).strip().upper()
        if coupling not in {"DC", "HFREJ", "LFREJ", "NOISEREJ"}:
            raise ValueError("coupling 只能是 DC / HFREJ / LFREJ / NOISEREJ")
    if holdoff is not None:
        holdoff = _validate_finite_number(holdoff, "holdoff")
        if holdoff < 0:
            raise ValueError("holdoff 不能为负数")
    if pulse_polarity is not None:
        pulse_polarity = str(pulse_polarity).strip().upper()
        if pulse_polarity not in {"POSITIVE", "NEGATIVE"}:
            raise ValueError("pulse_polarity 只能是 POSITIVE 或 NEGATIVE")
    if pulse_when is not None:
        pulse_when = str(pulse_when).strip().upper()
        if pulse_when not in {"LESSTHAN", "MORETHAN", "EQUAL", "UNEQUAL", "WITHIN", "OUTSIDE"}:
            raise ValueError("pulse_when 只能是 LESSTHAN / MORETHAN / EQUAL / UNEQUAL / WITHIN / OUTSIDE")
    if pulse_width is not None:
        pulse_width = _validate_positive_number(pulse_width, "pulse_width")
    if pulse_high_limit is not None:
        pulse_high_limit = _validate_positive_number(pulse_high_limit, "pulse_high_limit")
    if pulse_low_limit is not None:
        pulse_low_limit = _validate_positive_number(pulse_low_limit, "pulse_low_limit")

    has_pulse_args = any(
        x is not None for x in (pulse_polarity, pulse_when, pulse_width, pulse_high_limit, pulse_low_limit)
    )
    has_edge_args = any(x is not None for x in (slope, coupling))

    applied = {}
    warnings = []
    with TekScope(ip) as scope:
        model = _get_model(scope)
        is_mdo = _is_mdo3000(model)
        if source is not None:
            source = _normalize_trigger_source(source, model)

        # 决定目标触发类型：尽量不破坏用户原有的非边沿触发
        target_type = trigger_type
        if target_type is None:
            if has_pulse_args:
                target_type = "WIDTH" if is_mdo else "PULSEWIDTH"
            elif has_edge_args:
                target_type = "EDGE"

        # 决定设置电平的目标通道（MSO4/5/6 和 MDO3000 均必须带 :CHx！）
        pw_prefix = "TRIGger:A:PULsewidth"
        level_source = source
        if level is not None and level_source is None:
            current_type = target_type or scope.query("TRIGger:A:TYPe?").strip().upper()
            if current_type in {"PULSE", "PULSEWIDTH", "WIDTH"}:
                level_source = _normalize_trigger_source(scope.query(f"{pw_prefix}:SOUrce?"), model)
            else:
                level_source = _normalize_trigger_source(scope.query("TRIGger:A:EDGE:SOUrce?"), model)
        if level is not None and level_source == "LINE":
            raise ValueError("LINE 触发源不支持设置触发电平")

        scope.clear_errors()

        if target_type is not None:
            scpi_type = "PULSe" if (is_mdo and target_type in {"PULSEWIDTH", "WIDTH"}) else target_type
            scope.write(f"TRIGger:A:TYPe {scpi_type}")
            applied["trigger_type"] = target_type

        effective_type = target_type or scope.query("TRIGger:A:TYPe?").strip().upper()

        if effective_type in {"PULSE", "PULSEWIDTH", "WIDTH"}:
            if source is not None:
                scope.write(f"{pw_prefix}:SOUrce {source}")
                applied["source"] = source
            if pulse_polarity is not None:
                scope.write(f"{pw_prefix}:POLarity {pulse_polarity}")
                applied["pulse_polarity"] = pulse_polarity
            if pulse_when is not None:
                scope.write(f"{pw_prefix}:WHEn {pulse_when}")
                applied["pulse_when"] = pulse_when
            if pulse_width is not None:
                scope.write(f"{pw_prefix}:WIDth {pulse_width}")
                applied["pulse_width"] = pulse_width
            if pulse_high_limit is not None:
                scope.write(f"{pw_prefix}:HIGHLimit {pulse_high_limit}")
                applied["pulse_high_limit"] = pulse_high_limit
            if pulse_low_limit is not None:
                scope.write(f"{pw_prefix}:LOWLimit {pulse_low_limit}")
                applied["pulse_low_limit"] = pulse_low_limit
        else:
            if source is not None:
                scope.write(f"TRIGger:A:EDGE:SOUrce {source}")
                applied["source"] = source
            if slope is not None:
                scope.write(f"TRIGger:A:EDGE:SLOpe {slope}")
                applied["slope"] = slope
            if coupling is not None:
                scope.write(f"TRIGger:A:EDGE:COUPling {coupling}")
                applied["coupling"] = coupling

        if set_level_50pct:
            scope.write("TRIGger:A SETLevel")
            applied["set_level_50pct"] = True
        elif level is not None:
            lvl_cmd = "TRIGger:A:LEVel:AUXin" if level_source == "AUX" else f"TRIGger:A:LEVel:{level_source}"
            scope.write(f"{lvl_cmd} {level}")
            applied["level"] = level
            applied["level_source"] = level_source

        if mode is not None:
            scope.write(f"TRIGger:A:MODe {mode}")
            applied["mode"] = mode

        if holdoff is not None:
            if not is_mdo:
                scope.write("TRIGger:A:HOLDoff:BY TIME")
            scope.write(f"TRIGger:A:HOLDoff:TIMe {holdoff}")
            applied["holdoff"] = holdoff

        errors = scope.check_error()
        actual = _read_trigger_state(scope, model)

    if level is not None and not set_level_50pct and isinstance(actual.get("level"), (int, float)):
        if abs(actual["level"] - level) > max(1e-6, abs(level) * 0.02):
            warnings.append(
                f"触发电平请求为 {level:g} V，仪器实际量化/限幅为 {actual['level']:g} V"
            )

    return {
        "applied": applied,
        "actual": actual,
        "warnings": warnings,
        "scope_errors": errors,
    }


# =========================================================
# 采集控制（扩展模式/强制触发/AutoSet/清空/等待单次触发完成）
# =========================================================

def run_acquisition(
    ip: str,
    action: str,
    acquire_mode: str = None,
    num_avg: int = None,
    wait_timeout: float = None,
) -> dict:
    """
    采集控制：
      action: run(连续) / stop(停止) / single(单次) / force(强制触发) / autoset(自动设置) / clear(清空统计) / status(仅设置模式或查状态)
      acquire_mode: SAMPLE / PEAKDETECT / HIRES / AVERAGE / ENVELOPE
      num_avg: 平均次数（用于 AVERAGE 模式）
      wait_timeout: 配合 single 使用，阻塞等待单次触发完成的最大秒数
    """
    if not isinstance(action, str):
        raise ValueError(f"action 必须是字符串，收到: {action!r}")
    action = action.strip().lower()
    if action not in {"run", "stop", "single", "force", "autoset", "clear", "status"}:
        raise ValueError(
            f"未知的 action: {action}，只能是 run/stop/single/force/autoset/clear/status"
        )
    if acquire_mode is not None:
        acquire_mode = str(acquire_mode).strip().upper()
        if acquire_mode not in {"SAMPLE", "PEAKDETECT", "HIRES", "AVERAGE", "ENVELOPE"}:
            raise ValueError("acquire_mode 只能是 SAMPLE / PEAKDETECT / HIRES / AVERAGE / ENVELOPE")
    if num_avg is not None:
        if isinstance(num_avg, bool) or not isinstance(num_avg, int) or num_avg < 2:
            raise ValueError("num_avg 必须是大于等于 2 的整数")
    if wait_timeout is not None:
        wait_timeout = _validate_positive_number(wait_timeout, "wait_timeout")

    triggered = None
    elapsed_s = None
    with TekScope(ip) as scope:
        scope.clear_errors()
        if acquire_mode is not None:
            scope.write(f"ACQuire:MODe {acquire_mode}")
        if num_avg is not None:
            scope.write(f"ACQuire:NUMAVg {num_avg}")

        if action == "run":
            scope.write("ACQuire:STOPAfter RUNSTop")
            scope.write("ACQuire:STATE ON")
        elif action == "stop":
            scope.write("ACQuire:STATE OFF")
        elif action == "single":
            scope.write("ACQuire:STOPAfter SEQuence")
            scope.write("ACQuire:STATE ON")
            if wait_timeout is not None:
                t0 = time.monotonic()
                triggered = False
                while True:
                    state = _parse_bool(scope.query("ACQuire:STATE?"))
                    trig_st = scope.query("TRIGger:STATE?").strip().upper()
                    if not state or trig_st == "SAVE":
                        triggered = True
                        break
                    if time.monotonic() - t0 >= wait_timeout:
                        break
                    time.sleep(0.1)
                elapsed_s = round(time.monotonic() - t0, 3)
        elif action == "force":
            scope.write("TRIGger FORCe")
        elif action == "autoset":
            scope.write("AUTOSet EXECute")
            scope.query("*OPC?")
        elif action == "clear":
            model = _get_model(scope)
            if _is_mdo3000(model):
                scope.write("MEASUrement:STATIstics:COUNt RESEt")
            else:
                scope.write("CLEAR")

        errors = scope.check_error()
        actual = _read_acquisition_state(scope)

    result = {"action": action, "actual": actual, "scope_errors": errors}
    if triggered is not None:
        result["triggered"] = triggered
        result["elapsed_s"] = elapsed_s
    return result


# =========================================================
# 时基设置（扩展采样率/记录长度/模式/延迟/滚动 + 回读）
# =========================================================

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
    """设置水平时基参数，未传字段保持不变，写入后回读硬件真实状态。"""
    if scale is not None:
        scale = _validate_positive_number(scale, "scale")
    if position is not None:
        position = _validate_finite_number(position, "position")
        if not 0.0 <= position <= 100.0:
            raise ValueError("position 必须在 0 到 100（百分比）之间")
    if mode is not None:
        mode = str(mode).strip().upper()
        if mode not in {"AUTO", "MANUAL"}:
            raise ValueError("mode 只能是 AUTO 或 MANUAL")
    if sample_rate is not None:
        sample_rate = _validate_positive_number(sample_rate, "sample_rate")
    if record_length is not None:
        if isinstance(record_length, bool) or not isinstance(record_length, int) or record_length <= 0:
            raise ValueError("record_length 必须是大于 0 的整数")
    if delay_mode is not None and not isinstance(delay_mode, bool):
        raise ValueError("delay_mode 必须是布尔值")
    if delay_time is not None:
        delay_time = _validate_finite_number(delay_time, "delay_time")
    if roll_mode is not None:
        roll_mode = str(roll_mode).strip().upper()
        if roll_mode not in {"AUTO", "OFF"}:
            raise ValueError("roll_mode 只能是 AUTO 或 OFF")

    applied = {}
    warnings = []
    with TekScope(ip) as scope:
        model = _get_model(scope)
        is_mdo = _is_mdo3000(model)
        scope.clear_errors()

        if mode is not None and not is_mdo:
            scope.write(f"HORizontal:MODE {mode}")
            applied["mode"] = mode
        if scale is not None:
            scope.write(f"HORizontal:SCAle {scale}")
            applied["scale"] = scale
        if position is not None:
            scope.write(f"HORizontal:POSition {position}")
            applied["position"] = position
        if sample_rate is not None:
            cmd = "HORizontal:SAMPLERate" if is_mdo else "HORizontal:MODE:SAMPLERate"
            scope.write(f"{cmd} {sample_rate}")
            applied["sample_rate"] = sample_rate
        if record_length is not None:
            cmd = "HORizontal:RECOrdlength" if is_mdo else "HORizontal:MODE:RECOrdlength"
            scope.write(f"{cmd} {record_length}")
            applied["record_length"] = record_length
        if delay_mode is not None:
            scope.write(f"HORizontal:DELay:MODe {'ON' if delay_mode else 'OFF'}")
            applied["delay_mode"] = delay_mode
        if delay_time is not None:
            scope.write(f"HORizontal:DELay:TIMe {delay_time}")
            applied["delay_time"] = delay_time
        if roll_mode is not None and not is_mdo:
            scope.write(f"HORizontal:ROLL {roll_mode}")
            applied["roll_mode"] = roll_mode

        errors = scope.check_error()
        actual = _read_horizontal_state(scope, model)

    if sample_rate is not None and not is_mdo and actual.get("mode") == "AUTO":
        warnings.append("当前水平模式为 AUTO，自定义 sample_rate 可能由仪器自动覆盖；如需锁定请传 mode='MANUAL'")
    if scale is not None and isinstance(actual.get("scale"), (int, float)):
        if abs(actual["scale"] - scale) > max(1e-12, abs(scale) * 0.02):
            warnings.append(f"scale 请求为 {scale:g} s/div，仪器调整为 {actual['scale']:g} s/div")

    return {
        "applied": applied,
        "actual": actual,
        "warnings": warnings,
        "scope_errors": errors,
    }


# =========================================================
# 光标读写控制
# =========================================================

def _read_cursors_on_scope(scope, model: str) -> dict:
    if _is_mdo3000(model):
        func = scope.query("CURSor:FUNCtion?").strip().upper()
        info = {"enabled": func != "OFF", "function": func}
        if func != "OFF":
            info["source"] = scope.query("CURSor:SOUrce?").strip().upper()
            info["vbar_a"] = _parse_float(scope.query("CURSor:VBArs:POSition1?"))
            info["vbar_b"] = _parse_float(scope.query("CURSor:VBArs:POSition2?"))
            info["delta_x"] = _parse_float(scope.query("CURSor:VBArs:DELTa?"))
            info["hbar_a"] = _parse_float(scope.query("CURSor:HBArs:POSition1?"))
            info["hbar_b"] = _parse_float(scope.query("CURSor:HBArs:POSition2?"))
            info["delta_y"] = _parse_float(scope.query("CURSor:HBArs:DELTa?"))
        return info

    prefix = "DISplay:WAVEView1:CURSor:CURSOR1"
    enabled = _parse_bool(scope.query(f"{prefix}:STATE?"))
    func = scope.query(f"{prefix}:FUNCtion?").strip().upper()
    v_a = _parse_float(scope.query(f"{prefix}:VBArs:APOSition?"))
    v_b = _parse_float(scope.query(f"{prefix}:VBArs:BPOSition?"))
    dx = _parse_float(scope.query(f"{prefix}:VBArs:DELTa?"))
    h_a = _parse_float(scope.query(f"{prefix}:HBArs:APOSition?"))
    h_b = _parse_float(scope.query(f"{prefix}:HBArs:BPOSition?"))
    dy = _parse_float(scope.query(f"{prefix}:HBArs:DELTa?"))
    return {
        "enabled": enabled,
        "function": func,
        "source_a": scope.query(f"{prefix}:ASOUrce?").strip().upper(),
        "source_b": scope.query(f"{prefix}:BSOUrce?").strip().upper(),
        "vbar_a": v_a,
        "vbar_b": v_b,
        "delta_x": dx,
        "inv_delta_x": (1.0 / abs(dx)) if isinstance(dx, (int, float)) and dx != 0 else None,
        "hbar_a": h_a,
        "hbar_b": h_b,
        "delta_y": dy,
        "dv_dt": (dy / dx) if isinstance(dy, (int, float)) and isinstance(dx, (int, float)) and dx != 0 else None,
    }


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
    """读取或配置示波器光标（时间差 Δt、频率 1/Δt、电压差 ΔV、斜率 ΔV/Δt）。"""
    action = str(action).strip().lower()
    if action not in {"get", "set"}:
        raise ValueError("action 只能是 'get' 或 'set'")
    if cursor_function is not None:
        cursor_function = str(cursor_function).strip().upper()
        if cursor_function not in {"SCREEN", "WAVEFORM", "HBARS", "VBARS", "OFF"}:
            raise ValueError("cursor_function 只能是 SCREEN / WAVEFORM / HBARS / VBARS / OFF")

    with TekScope(ip) as scope:
        model = _get_model(scope)
        is_mdo = _is_mdo3000(model)
        scope.clear_errors()

        if action == "set":
            if is_mdo:
                if enabled is False:
                    scope.write("CURSor:FUNCtion OFF")
                elif cursor_function is not None:
                    scope.write(f"CURSor:FUNCtion {cursor_function}")
                elif enabled is True:
                    scope.write("CURSor:FUNCtion SCREEN")
                if source_a is not None:
                    scope.write(f"CURSor:SOUrce {_normalize_channel(source_a, model, allow_math=True)}")
                if vbar_a is not None:
                    scope.write(f"CURSor:VBArs:POSition1 {_validate_finite_number(vbar_a, 'vbar_a')}")
                if vbar_b is not None:
                    scope.write(f"CURSor:VBArs:POSition2 {_validate_finite_number(vbar_b, 'vbar_b')}")
                if hbar_a is not None:
                    scope.write(f"CURSor:HBArs:POSition1 {_validate_finite_number(hbar_a, 'hbar_a')}")
                if hbar_b is not None:
                    scope.write(f"CURSor:HBArs:POSition2 {_validate_finite_number(hbar_b, 'hbar_b')}")
            else:
                prefix = "DISplay:WAVEView1:CURSor:CURSOR1"
                if enabled is not None:
                    scope.write(f"{prefix}:STATE {'ON' if enabled else 'OFF'}")
                if cursor_function is not None and cursor_function != "OFF":
                    scope.write(f"{prefix}:FUNCtion {cursor_function}")
                if source_a is not None:
                    src = "AUTO" if source_a.strip().upper() == "AUTO" else _normalize_channel(source_a, model, allow_math=True)
                    scope.write(f"{prefix}:ASOUrce {src}")
                if source_b is not None:
                    src = "AUTO" if source_b.strip().upper() == "AUTO" else _normalize_channel(source_b, model, allow_math=True)
                    scope.write(f"{prefix}:BSOUrce {src}")
                if vbar_a is not None:
                    scope.write(f"{prefix}:VBArs:APOSition {_validate_finite_number(vbar_a, 'vbar_a')}")
                if vbar_b is not None:
                    scope.write(f"{prefix}:VBArs:BPOSition {_validate_finite_number(vbar_b, 'vbar_b')}")
                if hbar_a is not None:
                    scope.write(f"{prefix}:HBArs:APOSition {_validate_finite_number(hbar_a, 'hbar_a')}")
                if hbar_b is not None:
                    scope.write(f"{prefix}:HBArs:BPOSition {_validate_finite_number(hbar_b, 'hbar_b')}")

        errors = scope.check_error()
        cursors = _read_cursors_on_scope(scope, model)

    return {"action": action, "cursors": cursors, "scope_errors": errors}


# =========================================================
# Math / FFT 与 Bus 总线解码查询
# =========================================================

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
    管理 Math 数学通道 / FFT 频谱：
      action: list(查询现有数学通道) / set(创建或配置 FFT 或公式) / delete(删除)
      math_type: FFT / BASIC / ADVANCED
      window: HANNING / HAMMING / BLACKMANHARRIS / RECTANGULAR / FLATTOP2 / KAISERBESSEL
      mag_unit: DBM / LINEAR
    """
    action = str(action).strip().lower()
    if action not in {"list", "set", "delete"}:
        raise ValueError("action 只能是 list / set / delete")
    math_slot = _normalize_channel(math_slot, allow_math=True)
    if not math_slot.startswith("MATH"):
        raise ValueError("math_slot 必须是 MATH1-MATH8")

    with TekScope(ip) as scope:
        model = _get_model(scope)
        is_mdo = _is_mdo3000(model)
        scope.clear_errors()

        if action == "set":
            m_type = str(math_type).strip().upper()
            if m_type not in {"FFT", "BASIC", "ADVANCED"}:
                raise ValueError("math_type 只能是 FFT / BASIC / ADVANCED")
            if is_mdo:
                scope.write("SELect:MATH ON")
                if m_type == "FFT":
                    scope.write("MATH:TYPe FFT")
                    if source1:
                        src = _normalize_channel(source1, model)
                        scope.write(f'MATH:DEFine "FFT({src})"')
                    if window:
                        scope.write(f"MATH:SPECTral:WINdow {_normalize_token(window, 'window').upper()}")
                    if mag_unit:
                        mdo_mag = _normalize_token(mag_unit, "mag_unit").upper()
                        if mdo_mag == "DBM":
                            mdo_mag = "DB"
                        scope.write(f"MATH:SPECTral:MAG {mdo_mag}")
                elif expression:
                    if any(c in expression for c in ('"', "\n", "\r")):
                        raise ValueError("expression 不能包含双引号或换行符")
                    scope.write("MATH:TYPe ADVANCED")
                    scope.write(f'MATH:DEFine "{expression}"')
            else:
                raw_list = scope.query("MATH:LIST?").strip().upper()
                existing = set() if (not raw_list or raw_list == "NONE") else {x.strip() for x in raw_list.split(",")}
                if math_slot not in existing:
                    scope.write(f'MATH:ADDNEW "{math_slot}"')
                scope.write(f"MATH:{math_slot}:TYPe {m_type}")
                if source1 is not None:
                    scope.write(f"MATH:{math_slot}:SOUrce1 {_normalize_channel(source1, model)}")
                if expression is not None:
                    if any(c in expression for c in ('"', "\n", "\r")):
                        raise ValueError("expression 不能包含双引号或换行符")
                    scope.write(f'MATH:{math_slot}:DEFine "{expression}"')
                if window is not None:
                    scope.write(f"MATH:{math_slot}:SPECTral:WINdow {_normalize_token(window, 'window').upper()}")
                if mag_unit is not None:
                    scope.write(f"MATH:{math_slot}:SPECTral:MAG {_normalize_token(mag_unit, 'mag_unit').upper()}")
        elif action == "delete":
            if is_mdo:
                scope.write("SELect:MATH OFF")
            else:
                scope.write(f'MATH:DELete "{math_slot}"')

        errors = scope.check_error()

        # 读取当前 Math 列表及详情
        math_channels = []
        if is_mdo:
            if _parse_bool(scope.query("SELect:MATH?")):
                math_channels.append({
                    "slot": "MATH",
                    "type": scope.query("MATH:TYPe?").strip().upper(),
                    "define": _unquote(scope.query("MATH:DEFine?")),
                })
        else:
            raw_list = scope.query("MATH:LIST?").strip().upper()
            if raw_list and raw_list != "NONE":
                for slot in [x.strip() for x in raw_list.split(",") if x.strip()]:
                    m_t = scope.query(f"MATH:{slot}:TYPe?").strip().upper()
                    entry = {"slot": slot, "type": m_t}
                    if m_t == "FFT":
                        entry["source1"] = scope.query(f"MATH:{slot}:SOUrce1?").strip().upper()
                        entry["window"] = scope.query(f"MATH:{slot}:SPECTral:WINdow?").strip().upper()
                        entry["mag_unit"] = scope.query(f"MATH:{slot}:SPECTral:MAG?").strip().upper()
                    else:
                        entry["define"] = _unquote(_safe_query(scope, f"MATH:{slot}:DEFine?", "") or "")
                    math_channels.append(entry)

    return {"action": action, "math_channels": math_channels, "scope_errors": errors}


def get_bus_info(ip: str) -> dict:
    """查询示波器当前配置的协议解码总线列表与类型（I2C/SPI/RS232/CAN/LIN 等）。"""
    note = None
    with TekScope(ip) as scope:
        model = _get_model(scope)
        is_mdo = _is_mdo3000(model)
        buses = []
        if is_mdo:
            if not _mdo_has_bus_option(scope):
                opt = _safe_query(scope, "*OPT?", "", timeout=2.0) or ""
                note = f"{model} 未检测到协议总线/MSO 解码选件 (*OPT?: {opt})"
            else:
                for i in range(1, 3):
                    slot = f"B{i}"
                    en_raw = _safe_query(scope, f"SELect:{slot}?", None, timeout=2.0)
                    tp_raw = _safe_query(scope, f"BUS:{slot}:TYPe?", None, timeout=2.0)
                    if en_raw is None and tp_raw is None:
                        continue
                    enabled = _parse_bool(en_raw or "0")
                    b_type = (tp_raw or "NONE").strip().upper()
                    if enabled or b_type != "NONE":
                        buses.append({"bus": slot, "enabled": enabled, "type": b_type})
        else:
            raw = scope.query("BUS:LIST?").strip().upper()
            if raw and raw != "NONE":
                for slot in [x.strip() for x in raw.split(",") if x.strip()]:
                    b_type = scope.query(f"BUS:{slot}:TYPe?").strip().upper()
                    state = _parse_bool(scope.query(f"DISplay:GLObal:{slot}:STATE?"))
                    buses.append({"bus": slot, "enabled": state, "type": b_type})
        errors = scope.check_error()
    res = {"model": model, "count": len(buses), "buses": buses, "scope_errors": errors}
    if note:
        res["note"] = note
    return res


# =========================================================
# Setup 保存/加载/恢复默认 & 通用 SCPI 透传/错误诊断
# =========================================================

def manage_setup(ip: str, action: str, slot_or_path: str = None, confirm: bool = False) -> dict:
    """
    管理仪器配置快照：
      action: save(保存设置到槽位 1-10 或示波器文件路径) / recall(加载设置) / default(恢复出厂默认，必须 confirm=True)
    """
    action = str(action).strip().lower()
    if action not in {"save", "recall", "default"}:
        raise ValueError("action 只能是 save / recall / default")

    with TekScope(ip) as scope:
        scope.clear_errors()
        if action == "default":
            if not confirm:
                raise ValueError("恢复出厂默认设置会清空所有当前示波器配置，请显式传入 confirm=True 确认执行")
            scope.write("FACtory")
            scope.query("*OPC?")
        else:
            if slot_or_path is None or not str(slot_or_path).strip():
                raise ValueError("save / recall 需要指定 slot_or_path（内部槽位 1-10 或示波器文件路径）")
            target = str(slot_or_path).strip()
            if any(c in target for c in ('"', "\n", "\r")):
                raise ValueError("slot_or_path 不能包含双引号或换行符")
            cmd_prefix = "SAVE:SETUp" if action == "save" else "RECAll:SETUp"
            if target.isdigit() and 1 <= int(target) <= 10:
                scope.write(f"{cmd_prefix} {target}")
            else:
                scope.write(f'{cmd_prefix} "{target}"')
            scope.query("*OPC?")
        errors = scope.check_error()

    return {"action": action, "target": slot_or_path, "scope_errors": errors}


def scpi_command(ip: str, command: str, is_query: bool = True, timeout: float = 10.0) -> dict:
    """
    通用 SCPI 透传兜底工具：执行任意未封装的高级 SCPI 命令，并自动附带示波器错误队列检查。
    """
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command 必须是非空字符串")
    if "\n" in command or "\r" in command:
        raise ValueError("每次只能发送单行 SCPI 命令，不能包含换行符")
    timeout = _validate_positive_number(timeout, "timeout")
    cmd = command.strip()

    with TekScope(ip, timeout=timeout) as scope:
        scope.clear_errors()
        response = scope.query(cmd) if is_query else None
        if not is_query:
            scope.write(cmd)
        errors = scope.check_error()

    return {"command": cmd, "is_query": is_query, "response": response, "scope_errors": errors}


def check_scope_errors(ip: str, clear: bool = False) -> dict:
    """读取示波器当前事件/错误队列（可选清空）。"""
    with TekScope(ip, timeout=5.0) as scope:
        errors = scope.check_error(max_items=20)
        if clear:
            scope.clear_errors()
    return {"ip": ip, "cleared": clear, "scope_errors": errors}


# =========================================================
# 局域网泰克示波器自动探测扫描
# =========================================================

def _probe_single_ip(ip: str, port: int, timeout: float):
    sock = None
    try:
        sock = socket.create_connection((ip, port), timeout=timeout)
        sock.settimeout(timeout)
        sock.sendall(b"*IDN?\n")
        buf = bytearray()
        while not buf.endswith(b"\n"):
            chunk = sock.recv(1024)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > 4096:
                break
        idn = buf.decode("ascii", errors="replace").strip()
        if idn and "TEKTRONIX" in idn.upper():
            parts = [p.strip() for p in idn.split(",")]
            return {
                "ip": ip,
                "port": port,
                "idn": idn,
                "vendor": parts[0] if len(parts) > 0 else "",
                "model": parts[1] if len(parts) > 1 else "",
                "serial": parts[2] if len(parts) > 2 else "",
                "firmware": parts[3] if len(parts) > 3 else "",
            }
    except OSError:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return None


def _default_local_subnet() -> str:
    """推断本机出站默认路由对应的 /24 子网。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
    except OSError:
        local_ip = socket.gethostbyname(socket.gethostname())
    finally:
        s.close()
    net = ipaddress.ip_network(f"{local_ip}/24", strict=False)
    return str(net)


def discover_scopes(
    subnet: str = None,
    ips: list[str] = None,
    port: int = 4000,
    timeout: float = 0.6,
    max_workers: int = 64,
) -> dict:
    """
    扫描局域网中开启 raw SCPI 端口（默认 4000）的泰克示波器并通过 *IDN? 验证。
    可传入指定 ips 列表，或 CIDR 网段如 '192.0.2.0/24'（单次最多 1024 个主机地址）。
    """
    timeout = _validate_positive_number(timeout, "timeout")
    targets: list[str] = []
    scanned_desc = ""

    if ips:
        targets = [str(x).strip() for x in ips if str(x).strip()]
        scanned_desc = f"{len(targets)} 个指定 IP"
    else:
        cidr = subnet.strip() if subnet else _default_local_subnet()
        network = ipaddress.ip_network(cidr, strict=False)
        hosts = [str(h) for h in network.hosts()]
        if len(hosts) > 1024:
            raise ValueError(f"网段 {cidr} 包含 {len(hosts)} 个地址，单次扫描最多支持 1024 个地址（建议用 /24）")
        targets = hosts
        scanned_desc = str(network)

    found = []
    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(targets)))) as pool:
        futures = {pool.submit(_probe_single_ip, ip, port, timeout): ip for ip in targets}
        for fut in as_completed(futures):
            item = fut.result()
            if item is not None:
                found.append(item)

    found.sort(key=lambda x: tuple(int(p) for p in x["ip"].split(".")))
    return {
        "scanned": scanned_desc,
        "checked_count": len(targets),
        "found_count": len(found),
        "scopes": found,
    }

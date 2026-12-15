"""
server.py
---------
把 NI USB-8451 的 I2C 功能包装成一个 MCP 服务。

只能运行在 Windows 上（因为依赖 Ni845x.dll），且需要：
  1. 已安装 NI-845x 驱动
  2. USB-8451 已连接到本机

稳定性说明：
  - Ni845x.dll 运行在独立子进程（ni845x_worker.py）中，避免驱动在热拔插或异常时
    触发 0xC0000005 崩溃拖垮 MCP 主进程。
  - 所有硬件操作通过异步互斥锁严格串行化并在后台线程等待子进程响应，不阻塞事件循环。

用法：
    pip install "mcp[cli]"
    mcp dev server.py        # 用 MCP Inspector 本地调试
    mcp install server.py    # 安装进 Claude Desktop
或者直接：
    python server.py
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Optional

import anyio
from mcp.server.fastmcp import FastMCP

from ni845x_i2c import (
    DEFAULT_TIMEOUT_MS,
    NI845xError,
    NI845xInvalidReadSizeError,
)
from ni845x_worker import WorkerSession

# 进程内的单例 worker 会话管理（真正加载 Ni845x.dll 的逻辑隔离在子进程中）
_session = WorkerSession()
# 保证并发到达的 MCP 工具调用按顺序串行执行，避免同一时间冲击同一个 USB-8451 设备
_op_lock = anyio.Lock()


@asynccontextmanager
async def lifespan(app: FastMCP):
    try:
        yield
    finally:
        await asyncio.to_thread(_session.shutdown)


mcp = FastMCP("NI USB-8451 I2C", lifespan=lifespan)


def _hex_to_bytes(data_hex: str) -> bytes:
    """接受 '00 10 A5' / '0010a5' / '0x00,0x10' 等宽松格式的十六进制字符串。"""
    normalized = (
        data_hex.replace("0x", "")
        .replace("0X", "")
        .replace(",", " ")
        .replace("-", " ")
        .strip()
    )
    if not normalized:
        return b""

    if any(char.isspace() for char in normalized):
        # 有分隔符：按单个字节逐个解析，例如 "00 10 A5"
        return bytes(int(tok, 16) for tok in normalized.split())

    # 没有分隔符：按连续两位一组的十六进制解析，例如 "0010A5"
    if len(normalized) % 2 != 0:
        raise ValueError(f"十六进制字符串长度必须是偶数：{data_hex!r}")
    return bytes.fromhex(normalized)


def _bytes_to_hex(data: bytes) -> str:
    return " ".join(f"0x{b:02X}" for b in data)


def _format_driver_error(action: str, exc: Exception) -> str:
    if isinstance(exc, NI845xError) and exc.is_fatal:
        return f"{action}失败：{exc}（已自动重置驱动子进程与连接，请检查设备后重新 connect）"
    if isinstance(exc, NI845xInvalidReadSizeError):
        return f"{action}失败：{exc}（已自动重置驱动子进程与连接，请检查设备后重新 connect）"
    return f"{action}失败：{exc}"


@mcp.tool()
async def list_devices() -> list[str]:
    """列出当前通过 USB 连接的所有 NI USB-845x（8451/8452）设备资源名。"""
    async with _op_lock:
        return await asyncio.to_thread(_session.list_devices)


@mcp.tool()
async def connect(
    device_name: Optional[str] = None,
    io_voltage: Optional[float] = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> str:
    """连接一个 NI USB-845x 设备，不执行 I2C 传输。

    Args:
        device_name: 设备资源名，不填时仅在恰好发现一台设备时自动选择。
        io_voltage: 默认不设置。USB-8451 必须留空，I2C 电平由外部上拉决定。
            仅支持可编程参考电压的设备（如 USB-8452）可指定 1.2/1.5/1.8/2.5/3.3V，不支持 5V。
        timeout_ms: 设备通信超时时间（毫秒），范围 100~60000，默认 5000。
    """
    async with _op_lock:
        name, already_connected = await asyncio.to_thread(
            _session.connect, device_name, io_voltage, timeout_ms
        )
        if already_connected:
            return f"已经连接到设备 {name}，无需重复连接。"
        voltage_info = "未设置 I/O 电压" if io_voltage is None else f"I/O 参考电压 {io_voltage}V"
        return f"已连接设备：{name}（{voltage_info}）"


@mcp.tool()
async def disconnect() -> str:
    """断开当前连接的设备，释放所有 I2C 配置句柄并回收驱动子进程。"""
    async with _op_lock:
        name, close_warning = await asyncio.to_thread(_session.disconnect)
        if name is None:
            return "当前没有已连接的设备。"
        if close_warning:
            return f"已断开并重置设备：{name}（底层关闭提示：{close_warning}）"
        return f"已断开设备：{name}"


@mcp.tool()
async def status() -> dict:
    """查看当前连接状态。"""
    async with _op_lock:
        return await asyncio.to_thread(_session.status)


@mcp.tool()
async def i2c_scan(clock_rate_khz: int = 100) -> list[str]:
    """扫描 I2C 总线（地址范围 0x03~0x77），返回所有有应答的从机地址。

    Args:
        clock_rate_khz: I2C 时钟频率，单位 kHz，默认 100（标准模式）。
    """
    async with _op_lock:
        try:
            addrs = await asyncio.to_thread(_session.scan, clock_rate_khz)
        except (NI845xError, NI845xInvalidReadSizeError) as exc:
            raise RuntimeError(_format_driver_error("扫描", exc)) from exc
        return [f"0x{a:02X}" for a in addrs]


@mcp.tool()
async def i2c_write(
    address: int, data_hex: str, clock_rate_khz: int = 100, address_size: int = 7
) -> str:
    """向指定 I2C 地址写入数据。

    Args:
        address: 7 位（或 10 位）从机地址，例如 0x50。
        data_hex: 要写入的数据，十六进制字符串，例如 "00 10 A5" 或 "0010A5"。
        clock_rate_khz: I2C 时钟频率（kHz），默认 100。
        address_size: 地址位数，7 或 10，默认 7。
    """
    data = _hex_to_bytes(data_hex)
    async with _op_lock:
        try:
            await asyncio.to_thread(
                _session.write, address, data, clock_rate_khz, address_size
            )
        except (NI845xError, NI845xInvalidReadSizeError) as exc:
            raise RuntimeError(
                _format_driver_error(f"写入 0x{address:02X}", exc)
            ) from exc
        return f"已向地址 0x{address:02X} 写入 {len(data)} 字节：{_bytes_to_hex(data)}"


@mcp.tool()
async def i2c_read(
    address: int, num_bytes: int, clock_rate_khz: int = 100, address_size: int = 7
) -> str:
    """从指定 I2C 地址读取数据。

    Args:
        address: 7 位（或 10 位）从机地址，例如 0x50。
        num_bytes: 要读取的字节数。
        clock_rate_khz: I2C 时钟频率（kHz），默认 100。
        address_size: 地址位数，7 或 10，默认 7。
    """
    async with _op_lock:
        try:
            data = await asyncio.to_thread(
                _session.read, address, num_bytes, clock_rate_khz, address_size
            )
        except (NI845xError, NI845xInvalidReadSizeError) as exc:
            raise RuntimeError(
                _format_driver_error(f"读取 0x{address:02X}", exc)
            ) from exc
        return _bytes_to_hex(data)


@mcp.tool()
async def i2c_write_read(
    address: int,
    data_hex: str,
    num_bytes_to_read: int,
    clock_rate_khz: int = 100,
    address_size: int = 7,
) -> str:
    """向指定 I2C 地址写入数据，然后立即读取返回数据（常用于"写寄存器地址再读值"）。

    Args:
        address: 7 位（或 10 位）从机地址，例如 0x50。
        data_hex: 先写入的数据（例如寄存器地址），十六进制字符串。
        num_bytes_to_read: 写入之后要读取的字节数。
        clock_rate_khz: I2C 时钟频率（kHz），默认 100。
        address_size: 地址位数，7 或 10，默认 7。
    """
    write_data = _hex_to_bytes(data_hex)
    async with _op_lock:
        try:
            data = await asyncio.to_thread(
                _session.write_read,
                address,
                write_data,
                num_bytes_to_read,
                clock_rate_khz,
                address_size,
            )
        except (NI845xError, NI845xInvalidReadSizeError) as exc:
            raise RuntimeError(
                _format_driver_error(f"写读 0x{address:02X}", exc)
            ) from exc
        return _bytes_to_hex(data)


if __name__ == "__main__":
    mcp.run(transport="stdio")

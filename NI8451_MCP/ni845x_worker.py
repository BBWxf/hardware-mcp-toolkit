"""
ni845x_worker.py
----------------
把 Ni845x.dll 隔离在独立子进程中运行，并提供主进程侧的 WorkerSession 管理器。

设计目标：
1. 防止 Ni845x.dll（如 16.0 在 USB 热拔插/掉线后）触发 0xC0000005 崩溃拖垮 MCP 主进程。
2. 遇到致命驱动错误（-301701/-301707/-301708/-301709）、异常读取长度、RPC 超时或
   disconnect 后，自动销毁旧子进程；下次 connect/list_devices 时拉起全新进程加载干净的 DLL。
3. 严禁第三方输出污染 JSON-Line RPC 通道：worker 启动后立即将 sys.stdout 重定向到 stderr。
"""

from __future__ import annotations

from collections import deque
import json
import logging
from pathlib import Path
import queue
import subprocess
import sys
import threading
from typing import Any, Optional

from ni845x_i2c import (
    DEFAULT_TIMEOUT_MS,
    NI845xError,
    NI845xI2C,
    NI845xInvalidReadSizeError,
)

_LOGGER = logging.getLogger(__name__)
_WORKER_SCRIPT = Path(__file__).with_name("ni845x_worker.py")


class WorkerCrashedError(RuntimeError):
    """NI-845x worker 子进程异常退出或响应超时。"""

    def __init__(self, message: str, *, exit_code: Optional[int] = None):
        super().__init__(message)
        self.exit_code = exit_code


def _format_exit_code(exit_code: Optional[int]) -> str:
    if exit_code is None:
        return "unknown"
    unsigned = exit_code & 0xFFFFFFFF
    if exit_code < 0 or unsigned >= 0x80000000:
        return f"0x{unsigned:08X} ({exit_code})"
    return str(exit_code)


class WorkerSession:
    """管理单个 NI-845x worker 子进程的生命周期与串行 RPC 调用（线程安全）。"""

    def __init__(
        self,
        worker_command: Optional[list[str]] = None,
        *,
        rpc_timeout_margin_s: float = 10.0,
        scan_rpc_timeout_s: float = 35.0,
    ):
        self._worker_command = worker_command or [sys.executable, str(_WORKER_SCRIPT)]
        self._rpc_timeout_margin_s = rpc_timeout_margin_s
        self._scan_rpc_timeout_s = scan_rpc_timeout_s
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._queue: Optional[queue.Queue[Optional[str]]] = None
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._connected_device: Optional[str] = None
        self._timeout_ms: int = DEFAULT_TIMEOUT_MS
        self._next_req_id = 0

    def _next_id(self) -> int:
        self._next_req_id += 1
        return self._next_req_id

    @staticmethod
    def _stdout_reader(proc: subprocess.Popen[str], out_queue: queue.Queue[Optional[str]]):
        stdout = proc.stdout
        if stdout is None:
            out_queue.put(None)
            return
        try:
            for line in stdout:
                stripped = line.strip()
                if stripped:
                    out_queue.put(stripped)
        except Exception:
            pass
        finally:
            out_queue.put(None)

    @staticmethod
    def _stderr_reader(proc: subprocess.Popen[str], tail: deque[str]):
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for line in stderr:
                stripped = line.rstrip()
                if stripped:
                    tail.append(stripped)
        except Exception:
            pass

    def _start_worker(self):
        self._terminate_worker(graceful=False)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            self._worker_command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            cwd=str(_WORKER_SCRIPT.resolve().parent),
            creationflags=creationflags,
        )
        out_queue: queue.Queue[Optional[str]] = queue.Queue()
        stderr_tail: deque[str] = deque(maxlen=20)
        threading.Thread(
            target=self._stdout_reader, args=(proc, out_queue), daemon=True
        ).start()
        threading.Thread(
            target=self._stderr_reader, args=(proc, stderr_tail), daemon=True
        ).start()
        self._proc = proc
        self._queue = out_queue
        self._stderr_tail = stderr_tail

    def _terminate_worker(self, *, graceful: bool = False):
        proc = self._proc
        self._proc = None
        self._queue = None
        self._connected_device = None
        self._timeout_ms = DEFAULT_TIMEOUT_MS
        if proc is None:
            return

        try:
            if graceful and proc.poll() is None and proc.stdin is not None:
                try:
                    req = json.dumps({"id": self._next_id(), "op": "shutdown", "params": {}})
                    proc.stdin.write(req + "\n")
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _is_worker_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _rpc_timeout_for(self, op: str, timeout_ms: Optional[int] = None) -> float:
        if op == "i2c_scan":
            return max(self._scan_rpc_timeout_s, (self._timeout_ms / 1000.0) + 30.0)
        effective_ms = self._timeout_ms if timeout_ms is None else timeout_ms
        return max(15.0, (effective_ms / 1000.0) + self._rpc_timeout_margin_s)

    def _raise_worker_crash(self, proc: subprocess.Popen[str], op: str):
        rc = proc.poll()
        if rc is None:
            try:
                rc = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                rc = proc.poll()
        tail_msg = f"；子进程输出：{' | '.join(list(self._stderr_tail)[-3:])}" if self._stderr_tail else ""
        self._terminate_worker(graceful=False)
        raise WorkerCrashedError(
            f"NI-845x 驱动子进程在执行 {op} 时异常退出（exit code {_format_exit_code(rc)}），"
            f"MCP 服务已自动隔离并重置连接；请检查设备或重新插拔后再调用 connect{tail_msg}",
            exit_code=rc,
        )

    def _call_active(self, op: str, params: dict[str, Any], rpc_timeout: float) -> Any:
        proc = self._proc
        out_queue = self._queue
        if proc is None or out_queue is None or proc.stdin is None:
            raise RuntimeError("NI-845x worker 子进程未运行。")

        req_id = self._next_id()
        payload = json.dumps({"id": req_id, "op": op, "params": params}, ensure_ascii=False)
        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.flush()
        except OSError:
            self._raise_worker_crash(proc, op)

        try:
            raw_line = out_queue.get(timeout=rpc_timeout)
        except queue.Empty:
            self._terminate_worker(graceful=False)
            raise WorkerCrashedError(
                f"NI-845x 驱动子进程执行 {op} 超过 {rpc_timeout:.1f}s 无响应，"
                "已强制终止子进程并重置连接；请检查设备后重新 connect。"
            )

        if raw_line is None:
            self._raise_worker_crash(proc, op)

        try:
            resp = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            self._terminate_worker(graceful=False)
            raise WorkerCrashedError(
                f"NI-845x 驱动子进程返回了无效 RPC 数据（{raw_line[:120]!r}），已重置连接。"
            ) from exc

        if resp.get("id") != req_id:
            self._terminate_worker(graceful=False)
            raise WorkerCrashedError(
                f"NI-845x 驱动子进程响应序号不匹配（期望 {req_id}，实际 {resp.get('id')}），已重置连接。"
            )

        if resp.get("ok"):
            return resp.get("result")

        if resp.get("fatal"):
            self._terminate_worker(graceful=False)

        error_type = resp.get("error_type", "RuntimeError")
        message = resp.get("message", "未知 NI-845x 错误")
        if error_type == "NI845xError":
            status_code = resp.get("status_code")
            # message 已由子进程通过 NI845xError.message 传回原始文本
            raise NI845xError(int(status_code), message)
        if error_type == "NI845xInvalidReadSizeError":
            raise NI845xInvalidReadSizeError(
                message,
                requested=int(resp.get("requested", 0)),
                actual=int(resp.get("actual", 0)),
            )
        if error_type == "ValueError":
            raise ValueError(message)
        raise RuntimeError(message)

    def _require_connected_locked(self):
        if self._connected_device is None or not self._is_worker_alive():
            if self._proc is not None and not self._is_worker_alive():
                self._terminate_worker(graceful=False)
            raise RuntimeError("尚未连接设备，请先调用 connect 工具。")

    # ---------- 高层操作接口 ----------
    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._connected_device is None:
                return {"connected": False}
            if not self._is_worker_alive():
                self._terminate_worker(graceful=False)
                return {"connected": False}
            return {"connected": True, "device_name": self._connected_device}

    def list_devices(self) -> list[str]:
        with self._lock:
            if self._connected_device is not None and self._is_worker_alive():
                result = self._call_active("list_devices", {}, self._rpc_timeout_for("list_devices"))
                return list(result["devices"])

            # 未连接时使用全新短生命周期 worker，避免缓存陈旧的 USB 枚举状态或驻留 DLL。
            self._start_worker()
            try:
                result = self._call_active("list_devices", {}, self._rpc_timeout_for("list_devices"))
                return list(result["devices"])
            finally:
                self._terminate_worker(graceful=True)

    def connect(
        self,
        device_name: Optional[str] = None,
        io_voltage: Optional[float] = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> tuple[str, bool]:
        """连接设备，返回 (device_name, already_connected)。"""
        with self._lock:
            if self._connected_device is not None:
                if self._is_worker_alive():
                    if (
                        device_name not in (None, self._connected_device)
                        or io_voltage is not None
                        or timeout_ms != self._timeout_ms
                    ):
                        raise RuntimeError("已有设备连接；切换设备、电压或超时前请先 disconnect。")
                    return self._connected_device, True
                # 子进程意外退出，清理后直接重连
                self._terminate_worker(graceful=False)

            self._start_worker()
            try:
                result = self._call_active(
                    "connect",
                    {
                        "device_name": device_name,
                        "io_voltage": io_voltage,
                        "timeout_ms": timeout_ms,
                    },
                    self._rpc_timeout_for("connect", timeout_ms=timeout_ms),
                )
            except Exception:
                self._terminate_worker(graceful=False)
                raise

            self._connected_device = str(result["device_name"])
            self._timeout_ms = int(result.get("timeout_ms") or timeout_ms)
            return self._connected_device, False

    def disconnect(self) -> tuple[Optional[str], Optional[str]]:
        """断开设备并销毁 worker 子进程，返回 (原设备名, 底层关闭告警文本或None)。"""
        with self._lock:
            if self._connected_device is None:
                if self._proc is not None:
                    self._terminate_worker(graceful=False)
                return None, None

            name = self._connected_device
            close_warning: Optional[str] = None
            try:
                if self._is_worker_alive():
                    self._call_active("disconnect", {}, rpc_timeout=5.0)
            except Exception as exc:
                close_warning = str(exc)
            finally:
                # 无论底层 ni845xClose 成功与否，都彻底退出 worker 进程释放 DLL 状态。
                self._terminate_worker(graceful=True)
            return name, close_warning

    def scan(self, clock_rate_khz: int = 100) -> list[int]:
        with self._lock:
            self._require_connected_locked()
            result = self._call_active(
                "i2c_scan",
                {"clock_rate_khz": clock_rate_khz},
                self._rpc_timeout_for("i2c_scan"),
            )
            return [int(a) for a in result["addresses"]]

    def write(
        self, address: int, data: bytes, clock_rate_khz: int = 100, address_size: int = 7
    ) -> None:
        with self._lock:
            self._require_connected_locked()
            self._call_active(
                "i2c_write",
                {
                    "address": address,
                    "data_hex": data.hex(),
                    "clock_rate_khz": clock_rate_khz,
                    "address_size": address_size,
                },
                self._rpc_timeout_for("i2c_write"),
            )

    def read(
        self, address: int, num_bytes: int, clock_rate_khz: int = 100, address_size: int = 7
    ) -> bytes:
        with self._lock:
            self._require_connected_locked()
            result = self._call_active(
                "i2c_read",
                {
                    "address": address,
                    "num_bytes": num_bytes,
                    "clock_rate_khz": clock_rate_khz,
                    "address_size": address_size,
                },
                self._rpc_timeout_for("i2c_read"),
            )
            return bytes.fromhex(result["data_hex"])

    def write_read(
        self,
        address: int,
        write_data: bytes,
        num_bytes_to_read: int,
        clock_rate_khz: int = 100,
        address_size: int = 7,
    ) -> bytes:
        with self._lock:
            self._require_connected_locked()
            result = self._call_active(
                "i2c_write_read",
                {
                    "address": address,
                    "write_data_hex": write_data.hex(),
                    "num_bytes_to_read": num_bytes_to_read,
                    "clock_rate_khz": clock_rate_khz,
                    "address_size": address_size,
                },
                self._rpc_timeout_for("i2c_write_read"),
            )
            return bytes.fromhex(result["data_hex"])

    def shutdown(self) -> None:
        with self._lock:
            if self._connected_device is not None and self._is_worker_alive():
                try:
                    self._call_active("disconnect", {}, rpc_timeout=3.0)
                except Exception:
                    pass
            self._terminate_worker(graceful=True)


# ---------- Worker 子进程主循环 ----------
def _serve_worker() -> int:
    rpc_out = sys.stdout
    sys.stdout = sys.stderr
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

    device: Optional[NI845xI2C] = None

    def get_device() -> NI845xI2C:
        nonlocal device
        if device is None:
            device = NI845xI2C()
        return device

    def send(payload: dict[str, Any]):
        rpc_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        rpc_out.flush()

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                send(
                    {
                        "id": None,
                        "ok": False,
                        "error_type": "ValueError",
                        "fatal": False,
                        "message": f"无效请求 JSON：{exc}",
                    }
                )
                continue

            req_id = req.get("id")
            op = req.get("op")
            params = req.get("params") or {}

            if op == "shutdown":
                if device is not None and device.device_handle is not None:
                    try:
                        device.close()
                    except Exception:
                        pass
                send({"id": req_id, "ok": True, "result": {"shutdown": True}})
                break

            try:
                if op == "list_devices":
                    devs = get_device().find_devices()
                    send({"id": req_id, "ok": True, "result": {"devices": devs}})
                elif op == "connect":
                    dev = get_device()
                    dev.open(
                        device_name=params.get("device_name"),
                        io_voltage=params.get("io_voltage"),
                        timeout_ms=params.get("timeout_ms", DEFAULT_TIMEOUT_MS),
                    )
                    send(
                        {
                            "id": req_id,
                            "ok": True,
                            "result": {
                                "device_name": dev.device_name,
                                "timeout_ms": dev.timeout_ms,
                            },
                        }
                    )
                elif op == "disconnect":
                    if device is not None and device.device_handle is not None:
                        device.close()
                    send({"id": req_id, "ok": True, "result": {"disconnected": True}})
                elif op == "i2c_scan":
                    addrs = get_device().scan(clock_rate_khz=params.get("clock_rate_khz", 100))
                    send({"id": req_id, "ok": True, "result": {"addresses": addrs}})
                elif op == "i2c_write":
                    data = bytes.fromhex(params["data_hex"])
                    get_device().write(
                        params["address"],
                        data,
                        clock_rate_khz=params.get("clock_rate_khz", 100),
                        address_size=params.get("address_size", 7),
                    )
                    send({"id": req_id, "ok": True, "result": {"written": len(data)}})
                elif op == "i2c_read":
                    data = get_device().read(
                        params["address"],
                        params["num_bytes"],
                        clock_rate_khz=params.get("clock_rate_khz", 100),
                        address_size=params.get("address_size", 7),
                    )
                    send({"id": req_id, "ok": True, "result": {"data_hex": data.hex()}})
                elif op == "i2c_write_read":
                    write_data = bytes.fromhex(params["write_data_hex"])
                    data = get_device().write_read(
                        params["address"],
                        write_data,
                        params["num_bytes_to_read"],
                        clock_rate_khz=params.get("clock_rate_khz", 100),
                        address_size=params.get("address_size", 7),
                    )
                    send({"id": req_id, "ok": True, "result": {"data_hex": data.hex()}})
                else:
                    send(
                        {
                            "id": req_id,
                            "ok": False,
                            "error_type": "ValueError",
                            "fatal": False,
                            "message": f"不支持的 worker 操作：{op!r}",
                        }
                    )
            except NI845xError as exc:
                send(
                    {
                        "id": req_id,
                        "ok": False,
                        "error_type": "NI845xError",
                        "status_code": exc.status_code,
                        "fatal": exc.is_fatal,
                        "message": exc.message,
                    }
                )
            except NI845xInvalidReadSizeError as exc:
                send(
                    {
                        "id": req_id,
                        "ok": False,
                        "error_type": "NI845xInvalidReadSizeError",
                        "requested": exc.requested,
                        "actual": exc.actual,
                        "fatal": True,
                        "message": str(exc),
                    }
                )
            except ValueError as exc:
                send(
                    {
                        "id": req_id,
                        "ok": False,
                        "error_type": "ValueError",
                        "fatal": False,
                        "message": str(exc),
                    }
                )
            except Exception as exc:
                send(
                    {
                        "id": req_id,
                        "ok": False,
                        "error_type": type(exc).__name__,
                        "fatal": False,
                        "message": str(exc),
                    }
                )
    finally:
        if device is not None and device.device_handle is not None:
            try:
                device.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(_serve_worker())

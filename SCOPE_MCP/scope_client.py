"""
scope_client.py
================
泰克 4/5/6 系列 MSO 和 MDO3000 系列示波器 SCPI 底层通信层。

设计原则：
- 不依赖 NI-VISA / pyvisa，纯 Python 标准库 socket 实现。
  原因：实验室里示波器多、电脑多，装 VISA 驱动是额外负担；
  泰克示波器的网口本身就支持"raw socket SCPI"（本项目使用默认端口 4000），
  直接 TCP 连接发送 ASCII 命令即可，无需额外驱动。
- 提供按 IP 粒度的线程锁（scope_lock），防止同一台示波器并发连接端口 4000
  或与 VXI-11 截图互相阻塞超时。
- 所有网络细节封装在这一个文件里，其他代码只管调用方法、不管 socket。
"""

from contextlib import contextmanager
import socket
import threading

# 4/5/6 MSO 和 MDO3000 的默认 socket 端口；MDO3000 需设为协议 NONE
DEFAULT_PORT = 4000
DEFAULT_TIMEOUT = 30.0  # 秒。截图、大波形传输可能较慢，超时不要设太短

_LOCKS_GUARD = threading.Lock()
_IP_LOCKS: dict[str, threading.RLock] = {}


def _get_ip_lock(ip: str) -> threading.RLock:
    key = str(ip).strip()
    with _LOCKS_GUARD:
        lock = _IP_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _IP_LOCKS[key] = lock
        return lock


@contextmanager
def scope_lock(ip: str):
    """按示波器 IP 串行化访问，避免并发 socket/VXI-11 请求相互阻塞。"""
    lock = _get_ip_lock(ip)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


class ScopeConnectionError(Exception):
    """网络层面的问题：连不上、连接中断、超时等"""
    pass


class ScopeCommandError(Exception):
    """协议层面的问题：返回数据格式不对、命令被示波器拒绝或测量/状态无效等"""
    pass


class TekScope:
    """
    代表一台示波器的一次连接。

    用法：
        with TekScope("192.0.2.1") as scope:
            idn = scope.query("*IDN?")

    也可以手动 connect()/close()，但推荐用 with，保证网络连接和 IP 锁一定会释放。
    """

    def __init__(self, ip, port=DEFAULT_PORT, timeout=DEFAULT_TIMEOUT):
        self.ip = str(ip).strip()
        self.port = port
        self.timeout = timeout
        self.sock = None
        self._lock = _get_ip_lock(self.ip)
        self._lock_acquired = False

    # ---------- 连接管理 ----------

    def connect(self):
        self._lock.acquire()
        self._lock_acquired = True
        try:
            self.sock = socket.create_connection((self.ip, self.port), timeout=self.timeout)
        except (socket.timeout, OSError) as e:
            self._release_lock()
            raise ScopeConnectionError(
                f"无法连接到示波器 {self.ip}:{self.port} —— {e}。"
                f"请检查：1) IP是否正确 2) 电脑和示波器是否在同一网段 "
                f"3) 示波器 Socket Server 是否开启、端口是否为 {self.port}，"
                f"MDO3000 协议是否为 NONE"
            ) from e
        try:
            self.sock.settimeout(self.timeout)
            # HEADER OFF：让查询命令返回纯数值，不带命令名前缀，方便解析
            # 例如 "CH1:SCALE?" 返回 "1.0E+0" 而不是 "CH1:SCALE 1.0E+0"
            self.write("HEADER OFF")
        except Exception:
            self.close()
            raise

    def _release_lock(self):
        if self._lock_acquired:
            self._lock_acquired = False
            try:
                self._lock.release()
            except RuntimeError:
                pass

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self._release_lock()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    # ---------- 基础读写 ----------

    def write(self, cmd: str):
        """发送一条命令，不等待返回（用于设置类命令，如 CH1:SCALE 1.0）"""
        if self.sock is None:
            raise ScopeConnectionError("尚未连接，请先调用 connect()")
        data = (cmd.strip() + "\n").encode("ascii", errors="replace")
        try:
            self.sock.sendall(data)
        except OSError as e:
            raise ScopeConnectionError(f"发送命令失败: {cmd} —— {e}") from e

    def _recv_exact(self, n: int) -> bytes:
        """从 socket 精确读取 n 字节（TCP 可能分片，必须循环读到够为止）"""
        if n < 0:
            raise ScopeCommandError(f"请求读取的字节数不能为负数: {n}")
        if n == 0:
            return b""

        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self.sock.recv(min(65536, n - len(buf)))
            except socket.timeout as e:
                raise ScopeConnectionError(
                    f"读取示波器 {self.ip} 的响应超时（{self.timeout:g} 秒）"
                ) from e
            except OSError as e:
                raise ScopeConnectionError(f"读取示波器响应失败: {e}") from e
            if not chunk:
                raise ScopeConnectionError("连接被对方关闭，数据读取不完整")
            buf.extend(chunk)
        return bytes(buf)

    def _read_line(self, max_bytes: int = 1 << 20) -> bytes:
        """读取一行文本响应，直到遇到换行符"""
        buf = bytearray()
        while not buf.endswith(b"\n"):
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as e:
                raise ScopeConnectionError(
                    f"读取示波器 {self.ip} 的响应超时（{self.timeout:g} 秒）"
                ) from e
            except OSError as e:
                raise ScopeConnectionError(f"读取示波器响应失败: {e}") from e
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ScopeCommandError("响应数据超出预期长度，可能协议解析有误")
        return bytes(buf)

    def query(self, cmd: str, max_bytes: int = 1 << 20) -> str:
        """返回文本响应；大波形可通过 max_bytes 指定响应长度上限。"""
        self.write(cmd)
        raw = self._read_line(max_bytes=max_bytes)
        return raw.decode("ascii", errors="replace").strip()

    def query_raw_block(self, cmd: str) -> bytes:
        """
        读取 IEEE 488.2 "definite length block" 格式的二进制数据。
        用于返回 IEEE 488.2 长度块的命令（如二进制 CURVE?）。

        块格式: '#' + N(1位数字，表示长度字段有几位) + 长度字段(N位数字) + 数据本体
        例如: #800001234<1234字节的数据>
        """
        self.write(cmd)

        header = self._recv_exact(2)  # 读 '#' 和 N
        if header[0:1] != b"#":
            # 有些命令出错时会直接返回错误文本而不是块数据，这里给出更友好的提示
            rest = b"" if header.endswith(b"\n") else self._read_line()
            raise ScopeCommandError(
                f"命令 '{cmd}' 预期返回二进制块数据(以'#'开头)，"
                f"实际收到: {header + rest!r}。"
                f"可能该命令在这台示波器上语法不同，请用 check_error() 查看示波器报错队列"
            )

        try:
            num_digits = int(header[1:2])
        except ValueError as e:
            raise ScopeCommandError(f"命令 '{cmd}' 返回了无效的块数据头: {header!r}") from e
        if not 1 <= num_digits <= 9:
            raise ScopeCommandError(
                f"命令 '{cmd}' 返回了不支持的块数据长度字段: {num_digits}"
            )

        len_field = self._recv_exact(num_digits)
        try:
            data_len = int(len_field.decode("ascii"))
        except (UnicodeDecodeError, ValueError) as e:
            raise ScopeCommandError(
                f"命令 '{cmd}' 返回了无效的块数据长度: {len_field!r}"
            ) from e
        data = self._recv_exact(data_len)

        # 块数据后通常有 \n 或 \r\n，短超时读掉尾部换行，避免污染下一次查询
        try:
            self.sock.settimeout(0.2)
            for _ in range(2):
                tail = self.sock.recv(1)
                if not tail or tail == b"\n":
                    break
        except (socket.timeout, OSError):
            pass
        finally:
            self.sock.settimeout(self.timeout)

        return data

    # ---------- 调试辅助 ----------

    def clear_errors(self):
        """清空示波器状态寄存器与事件队列（*CLS）。"""
        self.write("*CLS")

    def check_error(self, max_items: int = 10):
        """
        查询示波器事件队列（ALLev?）。
        排查"命令语法在我这台示波器上不对"的问题时，这是最有用的工具：
        执行完一条可疑命令后立刻调用这个方法，就能看到示波器是否拒绝了该命令。
        """
        errors = []
        for _ in range(max_items):
            resp = self.query("ALLev?")
            if not resp or resp.startswith("0,") or "No events" in resp:
                break
            errors.append(resp)
        return errors

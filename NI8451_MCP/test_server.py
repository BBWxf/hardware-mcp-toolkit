"""无硬件单元测试：覆盖 MCP 工具、并发串行化、worker 崩溃隔离与自动恢复。"""

from __future__ import annotations

import asyncio
import sys
import unittest
from unittest.mock import patch

from ni845x_worker import WorkerCrashedError, WorkerSession
import server


_FAKE_WORKER_CODE = r"""
import json, os, sys, time

rpc_out = sys.stdout
sys.stdout = sys.stderr
connected = None

def send(obj):
    rpc_out.write(json.dumps(obj) + "\n")
    rpc_out.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    op = req.get("op")
    p = req.get("params") or {}

    if op == "shutdown":
        send({"id": rid, "ok": True, "result": {"shutdown": True}})
        break
    if op == "list_devices":
        send({"id": rid, "ok": True, "result": {"devices": ["USB0::FAKE::RAW"]}})
    elif op == "connect":
        if p.get("device_name") == "FAIL_OPEN":
            send({"id": rid, "ok": False, "error_type": "RuntimeError", "fatal": False, "message": "open failed"})
        else:
            connected = p.get("device_name") or "USB0::FAKE::RAW"
            send({"id": rid, "ok": True, "result": {"device_name": connected, "timeout_ms": p.get("timeout_ms", 5000)}})
    elif op == "disconnect":
        if connected == "CLOSE_ERR":
            send({"id": rid, "ok": False, "error_type": "NI845xError", "status_code": -301707, "fatal": True, "message": "connection lost"})
        else:
            send({"id": rid, "ok": True, "result": {"disconnected": True}})
    elif op == "i2c_read":
        send({"id": rid, "ok": True, "result": {"data_hex": "01a5"}})
    elif op == "i2c_write":
        send({"id": rid, "ok": True, "result": {"written": len(bytes.fromhex(p["data_hex"]))}})
    elif op == "i2c_scan":
        send({"id": rid, "ok": True, "result": {"addresses": [0x50, 0x58]}})
    elif op == "i2c_write_read":
        cmd = p["write_data_hex"]
        if cmd == "cc":
            # 模拟 0xC0000005 (int32: -1073741819) 原生访问冲突崩溃退出
            sys.stderr.write("simulated native crash\n")
            sys.stderr.flush()
            os._exit(-1073741819)
        elif cmd == "ff":
            # 模拟 -301709 致命驱动错误
            send({
                "id": rid,
                "ok": False,
                "error_type": "NI845xError",
                "status_code": -301709,
                "fatal": True,
                "message": "NI-845x internal error",
            })
        elif cmd == "ee":
            # 模拟异常读取长度 624 > 3
            send({
                "id": rid,
                "ok": False,
                "error_type": "NI845xInvalidReadSizeError",
                "requested": 3,
                "actual": 624,
                "fatal": True,
                "message": "驱动返回异常读取长度：624 > 3",
            })
        elif cmd == "aa":
            # 模拟 RPC 超时挂死
            time.sleep(5)
        elif cmd == "11":
            # 模拟轻微耗时以验证串行锁顺序
            time.sleep(0.05)
            send({"id": rid, "ok": True, "result": {"data_hex": "631879"}})
        else:
            send({"id": rid, "ok": True, "result": {"data_hex": "631879"}})
"""


def make_fake_session(**kwargs) -> WorkerSession:
    return WorkerSession(worker_command=[sys.executable, "-c", _FAKE_WORKER_CODE], **kwargs)


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def test_hex_formats(self):
        for text in ("00 10 A5", "0010A5", "0x00,0x10,0xA5", "00-10-A5", "00\t10\nA5"):
            with self.subTest(text=text):
                self.assertEqual(server._hex_to_bytes(text), b"\x00\x10\xa5")

    def test_bad_hex(self):
        for text in ("ABC", "GG", "100 00", "-1"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    server._hex_to_bytes(text)

    async def test_status_without_spawning_worker(self):
        session = make_fake_session()
        with patch.object(server, "_session", session):
            self.assertEqual(await server.status(), {"connected": False})
            self.assertIsNone(session._proc)
            with self.assertRaisesRegex(RuntimeError, "connect"):
                await server.i2c_read(0x50, 1)
            self.assertIsNone(session._proc)

    async def test_failed_connect_does_not_publish_connection_or_leak_worker(self):
        session = make_fake_session()
        with patch.object(server, "_session", session):
            with self.assertRaisesRegex(RuntimeError, "open failed"):
                await server.connect(device_name="FAIL_OPEN")
            self.assertEqual(await server.status(), {"connected": False})
            self.assertIsNone(session._proc)

    async def test_normal_lifecycle_and_read_write_scan(self):
        session = make_fake_session()
        try:
            with patch.object(server, "_session", session):
                self.assertEqual(await server.list_devices(), ["USB0::FAKE::RAW"])
                # 未连接时 list_devices 结束后应立即回收临时 worker
                self.assertIsNone(session._proc)

                msg = await server.connect()
                self.assertIn("USB0::FAKE::RAW", msg)
                self.assertEqual(
                    await server.status(),
                    {"connected": True, "device_name": "USB0::FAKE::RAW"},
                )
                self.assertEqual(await server.i2c_read(0x50, 2), "0x01 0xA5")
                self.assertEqual(await server.i2c_write_read(0x58, "8B", 3), "0x63 0x18 0x79")
                self.assertEqual(await server.i2c_scan(), ["0x50", "0x58"])

                disc = await server.disconnect()
                self.assertEqual(disc, "已断开设备：USB0::FAKE::RAW")
                self.assertEqual(await server.status(), {"connected": False})
                self.assertIsNone(session._proc)
        finally:
            session.shutdown()

    async def test_worker_native_crash_0xc0000005_is_isolated_and_recoverable(self):
        session = make_fake_session()
        try:
            with patch.object(server, "_session", session):
                await server.connect()
                with self.assertRaises(WorkerCrashedError) as raised:
                    await server.i2c_write_read(0x58, "CC", 3)
                self.assertIn("0xC0000005", str(raised.exception))
                self.assertEqual(await server.status(), {"connected": False})
                self.assertIsNone(session._proc)

                # 主 MCP 服务仍然存活，重新 connect 可自动拉起全新干净 worker
                await server.connect()
                self.assertEqual(await server.i2c_write_read(0x58, "8B", 3), "0x63 0x18 0x79")
        finally:
            session.shutdown()

    async def test_fatal_error_and_invalid_read_size_reset_worker(self):
        session = make_fake_session()
        try:
            with patch.object(server, "_session", session):
                await server.connect()
                with self.assertRaisesRegex(RuntimeError, "-301709"):
                    await server.i2c_write_read(0x58, "FF", 3)
                self.assertEqual(await server.status(), {"connected": False})
                self.assertIsNone(session._proc)

                await server.connect()
                with self.assertRaisesRegex(RuntimeError, "624 > 3"):
                    await server.i2c_write_read(0x58, "EE", 3)
                self.assertEqual(await server.status(), {"connected": False})
                self.assertIsNone(session._proc)
        finally:
            session.shutdown()

    async def test_concurrent_calls_are_serialized_and_stop_after_fatal_error(self):
        session = make_fake_session()
        try:
            with patch.object(server, "_session", session):
                await server.connect()
                # 同时发起 4 个调用：第 1 个正常，第 2 个触发 -301709，后 2 个应被锁排在后面并立即看到已断连
                results = await asyncio.gather(
                    server.i2c_write_read(0x58, "11", 3),
                    server.i2c_write_read(0x58, "FF", 3),
                    server.i2c_write_read(0x58, "8B", 3),
                    server.i2c_write_read(0x58, "8C", 3),
                    return_exceptions=True,
                )
                self.assertEqual(results[0], "0x63 0x18 0x79")
                self.assertIsInstance(results[1], RuntimeError)
                self.assertIn("-301709", str(results[1]))
                for follow_up in results[2:]:
                    self.assertIsInstance(follow_up, RuntimeError)
                    self.assertIn("connect", str(follow_up))
        finally:
            session.shutdown()

    async def test_disconnect_recovers_even_when_driver_close_errors(self):
        session = make_fake_session()
        try:
            with patch.object(server, "_session", session):
                await server.connect(device_name="CLOSE_ERR")
                msg = await server.disconnect()
                self.assertIn("已断开并重置设备：CLOSE_ERR", msg)
                self.assertEqual(await server.status(), {"connected": False})
                self.assertIsNone(session._proc)

                # 重置后可以立即正常重连，不再死锁
                await server.connect(device_name="USB0::FAKE::RAW")
                self.assertEqual(await server.status(), {"connected": True, "device_name": "USB0::FAKE::RAW"})
        finally:
            session.shutdown()

    async def test_worker_rpc_timeout_kills_hung_worker_and_resets(self):
        session = make_fake_session(rpc_timeout_margin_s=0.1)
        try:
            with patch.object(server, "_session", session):
                await server.connect(timeout_ms=100)
                with patch.object(session, "_rpc_timeout_for", return_value=0.3):
                    with self.assertRaises(WorkerCrashedError) as raised:
                        await server.i2c_write_read(0x58, "AA", 3)
                self.assertIn("无响应", str(raised.exception))
                self.assertEqual(await server.status(), {"connected": False})
                self.assertIsNone(session._proc)
        finally:
            session.shutdown()


if __name__ == "__main__":
    unittest.main()

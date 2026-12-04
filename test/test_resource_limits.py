# -*- coding: utf-8 -*-
"""**资源上限：入参文件按上限读、daemon 连接数有上限**（#10）。

两处"上限形同虚设"：

  ① **大文件先整读再判上限**（DoS）：`--args-file` / `--batch-file` 改前都是
     `f.read()` 把整个文件读进内存，读完才在 `_enforce_arg_cap` 里比
     `max_arg_bytes`。把一个几十 GB 的文件（或管道/设备）指过来，本进程先把
     内存吃光 —— 上限只能拦住"已经读完"的情况。现在 `getsize` 先判，读也只读
     `limit + 1` 字节。

  ② **daemon 连接数无上限**：accept 一个连接就起一个线程，没有上限。本地任何
     进程都能开几千个连接，每个线程自带接收缓冲、还都能各自读满 64 MB 请求体
     才被拒。现在同时在处理的连接数有上限，满了立刻拒（请求一个字节都没读
     ⇒ retry_safe=True，重试不会重复副作用）。
"""

import json
import os
import socket
import tempfile
import time
import unittest
from unittest import mock

from matlab_cli import core, daemon as daemon_mod
from matlab_cli.errors import CliError

LIMIT = 1024


def _write(path, data, encoding="utf-8"):
    with open(path, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode(encoding))
    return path


class TestBoundedArgFileRead(unittest.TestCase):

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="mc-bounded-")
        self.addCleanup(lambda: __import__("shutil").rmtree(
            self.td, ignore_errors=True))
        patcher = mock.patch.object(core, "_arg_limit", return_value=LIMIT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _big(self, name="big.json"):
        path = os.path.join(self.td, name)
        return _write(path, '{"a": "%s"}' % ("x" * (LIMIT * 4)))

    def test_oversized_file_is_refused_before_reading(self):
        path = self._big()
        with self.assertRaises(CliError) as caught:
            core._read_bounded(path, "--args-file")
        self.assertEqual(caught.exception.code, "INPUT_TOO_LARGE")
        self.assertEqual(caught.exception.detail["bytes"], os.path.getsize(path))
        self.assertEqual(caught.exception.detail["limit_bytes"], LIMIT)
        self.assertEqual(caught.exception.path, "--args-file")

    def test_read_itself_is_bounded_when_size_lies(self):
        """getsize 说谎（管道/正在被追加的文件）时，读也只读 limit+1 字节。"""
        path = self._big()
        with mock.patch.object(core.os.path, "getsize", return_value=8):
            with self.assertRaises(CliError) as caught:
                core._read_bounded(path, "--args-file")
        self.assertEqual(caught.exception.code, "INPUT_TOO_LARGE")
        self.assertEqual(caught.exception.detail["bytes"], LIMIT + 1)

    def test_file_at_the_limit_is_read_in_full(self):
        path = os.path.join(self.td, "ok.json")
        body = '{"a": "%s"}' % ("y" * (LIMIT - len('{"a": ""}')))
        _write(path, body)
        self.assertEqual(len(body.encode("utf-8")), LIMIT)
        self.assertEqual(core._read_bounded(path, "--args-file"), body)

    def test_bom_is_stripped(self):
        path = os.path.join(self.td, "bom.json")
        _write(path, b'\xef\xbb\xbf{"a": 1}')
        self.assertEqual(core._read_bounded(path, "--args-file"), '{"a": 1}')

    def test_crlf_is_preserved_and_still_parses(self):
        path = os.path.join(self.td, "crlf.json")
        _write(path, b'{\r\n  "a": 1\r\n}')
        raw = core._read_bounded(path, "--args-file")
        self.assertEqual(json.loads(raw), {"a": 1})

    def test_non_utf8_is_an_input_error_not_an_internal_one(self):
        """改前 --args-file 只捕 OSError ⇒ 非 UTF-8 直接冒成 INTERNAL_ERROR(5)。"""
        path = os.path.join(self.td, "gbk.json")
        _write(path, '{"a": "中文"}'.encode("gbk"))
        with self.assertRaises(CliError) as caught:
            core._read_bounded(path, "--args-file")
        self.assertEqual(caught.exception.code, "INPUT_INVALID_JSON")
        self.assertEqual(caught.exception.exit_code, 3)

    def test_missing_file_is_a_usage_error(self):
        with self.assertRaises(CliError) as caught:
            core._read_bounded(os.path.join(self.td, "nope.json"), "--args-file")
        self.assertEqual(caught.exception.code, "USAGE_BAD_ARGUMENT")

    def test_batch_file_uses_the_same_gate(self):
        path = self._big("batch.json")
        opts = {"batch_file": path}
        with self.assertRaises(CliError) as caught:
            core._load_batch(opts)
        self.assertEqual(caught.exception.code, "INPUT_TOO_LARGE")
        self.assertEqual(caught.exception.path, "--batch-file")

    def test_args_file_end_to_end_is_refused(self):
        """走 dispatch：超限文件必须以 INPUT_TOO_LARGE 退 3，而不是先读进内存。"""
        path = self._big()
        payload, code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": None, "args_file": path})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_TOO_LARGE")


class _RecordingBackend(object):
    name = "engine"

    def __init__(self):
        self.calls = []

    def ensure_path(self, cap_dir):
        pass

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        self.calls.append((kind, target))
        return {"ok": True, "value": 1}


class TestDaemonConnectionCap(unittest.TestCase):

    def setUp(self):
        self.server = daemon_mod.RequestServer(_RecordingBackend(),
                                               host="127.0.0.1", port=0)
        self.host, self.port = self.server.start()
        self.addCleanup(self.server.stop)
        self.socks = []
        self.addCleanup(self._close_all)

    def _close_all(self):
        for s in self.socks:
            try:
                s.close()
            except OSError:
                pass

    def _connect(self):
        s = socket.create_connection((self.host, self.port), timeout=10)
        self.socks.append(s)
        return s

    def _wait_until_full(self, timeout=15.0):
        # _value 是 BoundedSemaphore 的内部计数：降到 0 说明名额被占满。
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.server._conn_slots._value == 0:
                return True
            time.sleep(0.01)
        return False

    def _read_line(self, sock):
        sock.settimeout(10)
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.decode("utf-8"))

    def test_connections_beyond_the_cap_are_rejected(self):
        for _ in range(daemon_mod.MAX_CONCURRENT_CONNS):
            self._connect()
        self.assertTrue(self._wait_until_full(),
                        "名额应被 %d 个连接占满" % daemon_mod.MAX_CONCURRENT_CONNS)
        resp = self._read_line(self._connect())
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "SESSION_LIMIT_EXCEEDED")
        self.assertTrue(resp["error"]["retry_safe"],
                        "请求一个字节都没读 ⇒ 重试必须安全")
        self.assertEqual(resp["error"]["detail"]["max_concurrent_connections"],
                         daemon_mod.MAX_CONCURRENT_CONNS)
        self.assertEqual(self.server.stats["rejected"], 1)

    def test_slots_are_released_after_a_request_completes(self):
        s = self._connect()
        s.sendall((json.dumps({"op": "run", "target": "add_numbers",
                               "args": {}}) + "\n").encode("utf-8"))
        resp = self._read_line(s)
        self.assertTrue(resp["ok"], resp)
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.server._conn_slots._value == daemon_mod.MAX_CONCURRENT_CONNS:
                return
            time.sleep(0.01)
        self.fail("连接处理完后名额必须归还")

    def test_rejected_connection_is_closed(self):
        for _ in range(daemon_mod.MAX_CONCURRENT_CONNS):
            self._connect()
        self.assertTrue(self._wait_until_full())
        s = self._connect()
        self._read_line(s)
        self.assertEqual(s.recv(16), b"", "拒收后服务端必须关掉连接")

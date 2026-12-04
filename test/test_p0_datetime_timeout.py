# -*- coding: utf-8 -*-
r"""P0 修复回归（本文件为 P0 修复线**新建**，既有测试文件未动）：

  P0-3 datetime 编码：格式串曾把 MATLAB 的月/分记号用反（MATLAB 里 MM=月、
       mm=分钟）。MATLAB 只发 **warning** 不报错，被写坏的值落进 workspace
       （月/分/秒全不对）而调用照常 exit 0 —— 静默降级。现在记号写对，且
       编码失败显式报 code（mc:unsupported -> OUTPUT_TYPE_UNSUPPORTED）。
  P0-4 --timeout：daemon 服务端曾把请求里的 timeout 丢掉，默认快路径上
       --timeout 完全失效（6 s 的任务配 --timeout 2 跑满并退 0）。
       现在透传给后端，daemon 与 engine 两条路径语义一致（都退 6 + TIMEOUT）。

分两类：
  A. **永远跑**（不需要 MATLAB，毫秒级）：daemon 服务端/客户端的 timeout
     透传协议，以及 TIMEOUT 往返后 code 与退出码不丢；
  B. **真 MATLAB**（MATLAB_CLI_REAL_TESTS=1，与 test_real_matlab 同门禁）：
     datetime 往返逐字段一致；--timeout 在默认(daemon)/显式 daemon/engine
     三条路径都退 6 + error.code=TIMEOUT。

环境隔离：B 类用**自己的** MATLAB_CLI_HOME（support.test_home() 下的子目录），
避免与并行任务/其它测试抢同一个共享会话；engine 路径显式带 --session，
避免 find_matlab() 附着到别的工事的 MATLAB。
"""

import json
import os
import socket
import time
import unittest

from matlab_cli import daemon as daemon_mod
from matlab_cli.backends.daemon import DaemonBackend
from matlab_cli.errors import CliError

from . import support

REAL = os.environ.get("MATLAB_CLI_REAL_TESTS") == "1"


class _RecordingBackend(object):
    """记录 execute 实参的最小后端（不起 MATLAB）。"""

    name = "recording"

    def __init__(self):
        self.calls = []

    def ensure_path(self, cap_dir=None):
        pass

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        self.calls.append({"kind": kind, "target": target, "args": args,
                           "cwd": cwd, "capture": capture,
                           "timeout": timeout})
        return {"ok": True, "value": {"echo": target},
                "values": [{"echo": target}],
                "nargout": 1 if nargout is None else nargout,
                "console": "", "diagnostics": []}


class _TimeoutRaisingBackend(_RecordingBackend):
    """模拟引擎后端的软超时：到点抛 TIMEOUT（MATLAB 侧计算不中断）。"""

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        self.calls.append({"kind": kind, "target": target, "args": args,
                           "cwd": cwd, "capture": capture,
                           "timeout": timeout})
        raise CliError(
            "TIMEOUT",
            "MATLAB 调用超时（%s 秒）。注意：引擎无法中断已在执行的 MATLAB 计算，"
            "该次调用可能仍会在 MATLAB 侧跑完。" % (timeout or 0),
            detail={"target": target})


class _DaemonHarness(unittest.TestCase):
    """起一个真的 RequestServer（127.0.0.1，临时端口）做一行 JSON 往返。"""

    def _serve(self, backend):
        server = daemon_mod.RequestServer(backend, host="127.0.0.1", port=0)
        host, port = server.start()
        self.addCleanup(server.stop)
        return host, port

    def _request(self, host, port, payload):
        sock = socket.create_connection((host, port), timeout=30)
        try:
            sock.sendall(
                (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        finally:
            sock.close()


class TestDaemonTimeoutPlumbing(_DaemonHarness):
    """P0-4 的协议层回归（不需要 MATLAB）。"""

    def test_server_forwards_request_timeout_to_backend(self):
        """修复前：服务端 execute() 不传 timeout，请求里的 2.0 被丢。"""
        backend = _RecordingBackend()
        host, port = self._serve(backend)
        resp = self._request(host, port, {
            "op": "run", "target": "slow_add",
            "args": {"a": 1, "seconds": 6}, "cwd": None,
            "capture": False, "timeout": 2.0})
        self.assertTrue(resp.get("ok"), resp)
        self.assertEqual(len(backend.calls), 1)
        self.assertEqual(backend.calls[0]["timeout"], 2.0)
        self.assertEqual(backend.calls[0]["target"], "slow_add")

    def test_server_without_timeout_field_stays_none(self):
        """没有 timeout 字段的请求：透传 None（后端用自带口径）。"""
        backend = _RecordingBackend()
        host, port = self._serve(backend)
        resp = self._request(host, port, {
            "op": "run", "target": "add_numbers", "args": {},
            "capture": False})
        self.assertTrue(resp.get("ok"), resp)
        self.assertIsNone(backend.calls[0]["timeout"])

    def test_client_sends_per_call_timeout_override(self):
        """DaemonBackend.execute(timeout=...) 覆盖构造口径，写进请求体。"""
        backend = _RecordingBackend()
        host, port = self._serve(backend)
        client = DaemonBackend(
            endpoint={"host": host, "port": port, "session": "MATLAB_test"},
            timeout=None, queue_timeout=10.0)
        out = client.execute("run", "slow_add", {"a": 1, "seconds": 6},
                             timeout=2.5)
        self.assertTrue(out.get("ok"))
        self.assertEqual(backend.calls[0]["timeout"], 2.5)

    def test_client_falls_back_to_constructed_timeout(self):
        """不传 per-call timeout 时用构造口径（CLI 的 --timeout）。"""
        backend = _RecordingBackend()
        host, port = self._serve(backend)
        client = DaemonBackend(
            endpoint={"host": host, "port": port, "session": "MATLAB_test"},
            timeout=9.0, queue_timeout=10.0)
        client.execute("run", "slow_add", {"a": 1, "seconds": 6})
        self.assertEqual(backend.calls[0]["timeout"], 9.0)

    def test_timeout_error_round_trips_with_code_and_exit_6(self):
        """后端 TIMEOUT 必须原样带回：code=TIMEOUT、退出码 6、有 hint。"""
        backend = _TimeoutRaisingBackend()
        host, port = self._serve(backend)
        client = DaemonBackend(
            endpoint={"host": host, "port": port, "session": "MATLAB_test"},
            timeout=2.0, queue_timeout=10.0)
        with self.assertRaises(CliError) as cm:
            client.execute("run", "slow_add", {"a": 1, "seconds": 6})
        self.assertEqual(cm.exception.code, "TIMEOUT")
        self.assertEqual(cm.exception.exit_code, 6)
        self.assertTrue(cm.exception.hint)


@unittest.skipUnless(REAL, "需要 MATLAB_CLI_REAL_TESTS=1")
class TestP0RealMatlab(unittest.TestCase):
    """P0-3/P0-4 的真 MATLAB 端到端回归。

    一个共享会话；方法按字母序执行，datetime 在前、timeout 在后
    （软超时后 MATLAB 侧计算仍在跑，排最后不影响前面的断言）。
    """

    HOME = os.path.join(support.test_home(), "p0-datetime-timeout")

    @classmethod
    def _cli(cls, args, **kw):
        kw.setdefault("timeout", 300)
        kw["extra_env"] = dict(kw.get("extra_env") or {},
                               **{"MATLAB_CLI_HOME": cls.HOME})
        return support.cli_json(args, **kw)

    @classmethod
    def _stop_all_sessions(cls):
        # 只停**本隔离 home 登记表里**的会话：`session list` 的
        # `output.sessions` 是**机器级**的（含别人的）⇒ 拿它去 stop 会
        # **误杀他人的会话**，也会杀掉同一次真机档里别的模块的会话。
        for _ in range(4):
            _code, payload, _p = cls._cli(["session", "list"])
            registered = (payload.get("output") or {}).get("registered") or []
            if not registered:
                return
            for it in registered:
                n = it.get("session")
                if n:
                    support.run_cli(["session", "stop", "--name", n],
                                    timeout=300,
                                    extra_env={"MATLAB_CLI_HOME": cls.HOME})
            time.sleep(1)

    @classmethod
    def setUpClass(cls):
        # 换过驱动 .m（mc_encode.m）必须换新会话：常驻会话缓存函数定义
        cls._stop_all_sessions()
        code, payload, _p = cls._cli(["session", "start", "--detached"])
        if not payload.get("ok"):
            raise unittest.SkipTest("起共享会话失败：%s" % payload)
        cls.session_name = payload["output"]["session"]

    @classmethod
    def tearDownClass(cls):
        try:
            # **按名字停自己起的那个**（不带 --name 会停"机器上最后一个共享
            # 会话" ⇒ 可能停掉别人的）
            name = getattr(cls, "session_name", None)
            if name:
                cls._cli(["session", "stop", "--name", name])
        finally:
            time.sleep(2)

    # ------------------------------------------------------ P0-3 datetime
    def test_datetime_scalar_components_round_trip(self):
        """2026-11-29 12:00:00 必须逐字段一致。

        改前：坏格式串让 MATLAB 只发 warning、char() 静默返回空，以表达式
        收尾时 output.value=[]（静默降级），workspace 里是错值
        '2026-00-29T12:11:00'（月/分/秒全不对）。
        """
        # ① 以**表达式**收尾（进 ans）：value 必须是 ISO 字符串而不是 []
        code, payload, _ = self._cli([
            "run", "--expr", "datetime([2026 11 29 12 00 00])",
            "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 0, payload)
        self.assertIsNone(payload.get("error"))
        value = payload["output"]["value"]
        self.assertIsInstance(value, str)
        self.assertEqual(value, "2026-11-29T12:00:00")
        date_part, clock = value.split("T")
        y, mo, d = (int(x) for x in date_part.split("-"))
        hh, mi, ss = (int(x) for x in clock.split(":"))
        self.assertEqual((y, mo, d), (2026, 11, 29))
        self.assertEqual((hh, mi, ss), (12, 0, 0))
        # ② workspace 捕获走同一条编码路径（改前这里是错值）
        code, payload, _ = self._cli([
            "run", "--expr", "d=datetime([2026 11 29 12 00 00]); d",
            "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 0, payload)
        ws = (payload["output"].get("workspace") or {}).get("d") or {}
        self.assertEqual(ws.get("class"), "datetime")
        self.assertEqual(ws.get("value"), "2026-11-29T12:00:00")

    def test_datetime_array_round_trip(self):
        """非标量分支：逐元素 ISO 8601，月/分不再互换。"""
        code, payload, _ = self._cli([
            "run", "--expr",
            "datetime([2026 11 29 12 00 00; 2027 1 2 3 4 5])",
            "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["value"],
                         ["2026-11-29T12:00:00", "2027-01-02T03:04:05"])

    # ------------------------------------------------------ P0-4 timeout
    def _run_timeout(self, extra):
        return self._cli(
            ["run", "slow_add", "--args", '{"a": 1, "seconds": 6}',
             "--timeout", "2", "--cap-dir", support.CAP_DIR] + extra)

    def test_timeout_default_fast_path(self):
        """默认(auto)路径：有会话就走 daemon，也必须退 6 + TIMEOUT。

        改前这条 exit=0、跑满 6 s（timeout 被丢）。
        """
        code, payload, _ = self._run_timeout([])
        self.assertEqual(code, 6, payload)
        self.assertEqual(payload["error"]["code"], "TIMEOUT")
        self.assertTrue(payload["error"].get("hint"))
        # 注：错误信封的 provenance 为空是既有行为（err_envelope 默认不带
        # provenance）；"默认路径就是 daemon" 由 test_backend_daemon 的
        # auto 解析测试与下面显式 --backend daemon 的用例共同锁定。

    def test_timeout_engine_backend(self):
        """engine 路径：显式 --session 锁定本测试自己的会话。"""
        code, payload, _ = self._run_timeout(
            ["--backend", "engine", "--session", self.session_name])
        self.assertEqual(code, 6, payload)
        self.assertEqual(payload["error"]["code"], "TIMEOUT")

    def test_timeout_explicit_daemon_backend(self):
        code, payload, _ = self._run_timeout(["--backend", "daemon"])
        self.assertEqual(code, 6, payload)
        self.assertEqual(payload["error"]["code"], "TIMEOUT")


if __name__ == "__main__":
    unittest.main()

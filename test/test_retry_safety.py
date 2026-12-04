# -*- coding: utf-8 -*-
"""**重放安全**（retry_safe）的回归。

病灶：``core._execute`` 的降级链（① 后端不可用 → 换后端、② 会话已死 → 自愈重试）
只看**错误码**，不看"请求到底送没送达能力"。于是：

  · daemon 发完请求后断连 / 响应读不出来 → ``BACKEND_UNAVAILABLE`` → 换 engine
    **再跑一遍** ⇒ 文件写入等副作用**翻倍**，第一次那个不确定的结果被掩盖；
  · engine 调用中途报 "Unknown exception" → 判定会话已死 → 重建后**再跑一遍**
    ⇒ 同上。

纪律（唯一事实源 ``CliError.retry_safe``）：只有**确定还没送达能力**的失败才允许
自动重放/降级；其余一律显式报"结果不确定、未自动重放"，由调用方决定。

全部打桩，毫秒级、不启动 MATLAB。
"""

import json
import os
import socket
import sys
import threading
import types
import unittest
from unittest import mock

from matlab_cli import core as core_mod
from matlab_cli import daemon as daemon_mod
from matlab_cli import session as session_mod
from matlab_cli.backends.batch import BatchBackend
from matlab_cli.backends.daemon import DaemonBackend
from matlab_cli.backends.engine import EngineBackend
from matlab_cli.backends.fake import FakeBackend
from matlab_cli.backends.runmat import RunMatBackend
from matlab_cli.errors import CliError

from . import support


def _ctx(backend="daemon", **over):
    opts = dict(core_mod.DEFAULT_OPTIONS)
    opts.update(over)
    opts["backend"] = backend
    return core_mod.Ctx(opts)


class _RaisingBackend(FakeBackend):
    """第一次 execute 抛指定错误；记录被调用了几次。"""

    def __init__(self, error, name="daemon", **kwargs):
        super(_RaisingBackend, self).__init__(**kwargs)
        self._error = error
        self.name = name
        self.execute_calls = 0

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        self.execute_calls += 1
        raise self._error


class TestCliErrorRetrySafeContract(unittest.TestCase):
    def test_defaults_to_false(self):
        """默认**不可**重放：一旦请求可能已发出，绝不替调用方偷偷再跑一遍。"""
        self.assertFalse(CliError("BACKEND_UNAVAILABLE", "boom").retry_safe)

    def test_constructor_param_is_honored(self):
        err = CliError("BACKEND_UNAVAILABLE", "boom", retry_safe=True)
        self.assertTrue(err.retry_safe)

    def test_coerced_to_bool(self):
        self.assertIs(CliError("INTERNAL_ERROR", "x", retry_safe=1).retry_safe,
                      True)


class TestPreSendSitesAreMarked(unittest.TestCase):
    """**确定没送达能力**的失败点必须标 retry_safe，否则降级链会被闸门误伤。"""

    def test_engine_import_failure_is_replayable(self):
        be = EngineBackend(cap_dir=support.CAP_DIR)
        with mock.patch.dict(sys.modules, {"matlab": None,
                                           "matlab.engine": None}):
            with self.assertRaises(CliError) as cm:
                be.start()
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertTrue(cm.exception.retry_safe)

    def test_engine_connect_failure_is_replayable(self):
        """握手阶段失败 ⇒ 能力一次都没跑过 ⇒ 可安全降级重放。"""
        be = EngineBackend(cap_dir=support.CAP_DIR)
        fake_mod = mock.Mock()
        fake_mod.connect_matlab.side_effect = RuntimeError(
            "Session is not available")
        # `import matlab.engine as m` 取的是 matlab 包的 engine **属性**，
        # 所以包本身必须是带 engine 属性的真模块（Mock 会自动造一个空属性）。
        pkg = types.ModuleType("matlab")
        pkg.engine = fake_mod
        with mock.patch.dict(sys.modules, {"matlab": pkg,
                                           "matlab.engine": fake_mod}):
            be.session_name = "MATLAB_X"
            with self.assertRaises(CliError) as cm:
                be.start()
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertTrue(cm.exception.retry_safe)

    def test_batch_missing_exe_is_replayable(self):
        be = BatchBackend(cap_dir=support.CAP_DIR)
        with mock.patch("matlab_cli.backends.batch.shutil.which",
                        return_value=None):
            with self.assertRaises(CliError) as cm:
                be._exe()
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertTrue(cm.exception.retry_safe)

    def test_runmat_missing_exe_is_replayable(self):
        be = RunMatBackend(cap_dir=support.CAP_DIR)
        with mock.patch.object(be, "_exe_path", return_value=None):
            with self.assertRaises(CliError) as cm:
                be._exe()
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertTrue(cm.exception.retry_safe)


class TestDaemonClientRetrySafe(unittest.TestCase):
    """daemon 客户端：**连接前/连接中**失败可重放，**发送后**一律不可。"""

    def test_no_endpoint_is_replayable(self):
        be = DaemonBackend(endpoint=None, cap_dir=support.CAP_DIR)
        with self.assertRaises(CliError) as cm:
            be.execute("run", "add_numbers", {})
        self.assertTrue(cm.exception.retry_safe)

    def test_connect_refused_is_replayable(self):
        """连接被**拒绝**（端点确实没了）⇒ 请求尚未发出 ⇒ 可重放。

        不能靠"连一个真实关着的端口"来测：本机 127.0.0.1:1 会被**丢弃**
        （2 秒后 TimeoutError，而不是 ConnectionRefusedError）——那是"连不上
        但端点未必没了"，按新的口径**不可**重放（否则自愈会拆掉活着的会话）。
        """
        be = DaemonBackend(endpoint={"host": "127.0.0.1", "port": 1},
                           queue_timeout=2.0, cap_dir=support.CAP_DIR)
        with mock.patch("matlab_cli.backends.daemon.socket.create_connection",
                        side_effect=ConnectionRefusedError("refused")):
            with self.assertRaises(CliError) as cm:
                be.execute("run", "add_numbers", {})
        self.assertEqual(cm.exception.detail.get("phase"), "connect")
        self.assertTrue(cm.exception.retry_safe)

    def test_connect_timeout_is_not_replayable(self):
        """连接**超时**（accept 队列满 / 端口被丢弃）⇒ 端点未必没了 ⇒ 不可重放。

        改前它落进 `except OSError` 被判成"端点没了"+retry_safe ⇒ 编排层触发
        破坏性自愈（把一个活着的会话收掉重建）。
        """
        be = DaemonBackend(endpoint={"host": "127.0.0.1", "port": 1},
                           queue_timeout=2.0, cap_dir=support.CAP_DIR)
        with mock.patch("matlab_cli.backends.daemon.socket.create_connection",
                        side_effect=socket.timeout("timed out")):
            with self.assertRaises(CliError) as cm:
                be.execute("run", "add_numbers", {})
        self.assertEqual(cm.exception.code, "SESSION_QUEUE_TIMEOUT")
        self.assertEqual(cm.exception.detail.get("phase"), "connect")
        self.assertFalse(cm.exception.retry_safe)

    def test_post_send_disconnect_is_not_replayable(self):
        """服务端收下请求后直接关连接 ⇒ MATLAB 可能已跑过 ⇒ 绝不可重放。"""
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            try:
                conn.recv(65536)
            finally:
                conn.close()
                srv.close()

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        be = DaemonBackend(endpoint={"host": "127.0.0.1", "port": port},
                           queue_timeout=5.0, cap_dir=support.CAP_DIR)
        with self.assertRaises(CliError) as cm:
            be.execute("run", "add_numbers", {})
        th.join(5)
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertFalse(cm.exception.retry_safe)
        self.assertIn("未自动重放", cm.exception.hint)

    def test_server_reported_retry_safe_is_propagated(self):
        for flag, want in ((True, True), (False, False), (None, False)):
            with self.subTest(flag=flag):
                err = {"code": "BACKEND_UNAVAILABLE", "message": "起不来"}
                if flag is not None:
                    err["retry_safe"] = flag
                self._serve_once({"ok": False, "error": err})
                be = DaemonBackend(endpoint={"host": "127.0.0.1",
                                             "port": self._port},
                                   queue_timeout=5.0,
                                   cap_dir=support.CAP_DIR)
                with self.assertRaises(CliError) as cm:
                    be.execute("run", "add_numbers", {})
                self.assertEqual(cm.exception.retry_safe, want)

    def _serve_once(self, payload):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self._port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            try:
                conn.recv(65536)
                conn.sendall(
                    (json.dumps(payload, ensure_ascii=False) + "\n").encode())
            finally:
                conn.close()
                srv.close()

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        self.addCleanup(th.join, 5)


class TestDaemonServerPropagatesRetrySafe(unittest.TestCase):
    """服务端必须把"请求有没有送达能力"如实回给客户端。"""

    def _roundtrip(self, backend):
        srv = daemon_mod.RequestServer(backend)
        host, port = srv.start()
        try:
            be = DaemonBackend(endpoint={"host": host, "port": port},
                               queue_timeout=5.0, cap_dir=support.CAP_DIR)
            with self.assertRaises(CliError) as cm:
                be.execute("run", "add_numbers", {})
            return cm.exception
        finally:
            srv.stop()

    def test_backend_pre_send_error_reaches_client_as_replayable(self):
        be = _RaisingBackend(
            CliError("BACKEND_UNAVAILABLE", "引擎握手失败", retry_safe=True))
        err = self._roundtrip(be)
        self.assertEqual(err.code, "BACKEND_UNAVAILABLE")
        self.assertTrue(err.retry_safe)

    def test_backend_post_send_error_reaches_client_as_unsafe(self):
        be = _RaisingBackend(CliError("RUNTIME_ERROR", "MATLAB 调用失败：boom"))
        err = self._roundtrip(be)
        self.assertEqual(err.code, "RUNTIME_ERROR")
        self.assertFalse(err.retry_safe)

    def test_batch_error_carries_retry_safe(self):
        err = CliError("BACKEND_UNAVAILABLE", "起不来", retry_safe=True)
        payload = daemon_mod._batch_error(err)
        self.assertTrue(payload["retry_safe"])
        self.assertFalse(
            daemon_mod._batch_error(CliError("RUNTIME_ERROR", "x"))["retry_safe"])


class TestExecuteReplayGate(unittest.TestCase):
    """``_execute`` 的重放闸门：不可重放的失败**绝不换后端再跑一遍**。"""

    def _run(self, error, next_name="engine"):
        ctx = _ctx(backend="daemon")
        ctx.backend_name = "auto"
        first = _RaisingBackend(error, name="daemon", cap_dir=support.CAP_DIR)
        ctx._backend = first
        second = FakeBackend(cap_dir=support.CAP_DIR)
        with mock.patch.object(ctx, "next_backend", lambda: next_name), \
                mock.patch.object(ctx, "switch_to_backend", lambda name: second), \
                mock.patch.object(ctx, "heal_daemon_endpoint",
                                  return_value=None), \
                mock.patch.object(core_mod.session_mod, "heal"):
            try:
                core_mod._execute(ctx, "run", "add_numbers", {"a": 1, "b": 2})
                raised = None
            except CliError as e:
                raised = e
        ctx.close()
        return first, second, raised

    def test_post_send_backend_unavailable_is_not_replayed(self):
        """发送后的断连 ⇒ 不降级、不重放（否则副作用翻倍）。"""
        first, second, err = self._run(
            CliError("BACKEND_UNAVAILABLE", "常驻会话请求失败：连接已重置"))
        self.assertIsNotNone(err)
        self.assertEqual(first.execute_calls, 1)
        self.assertEqual(second.calls, [], "绝不能换后端再跑一遍")
        self.assertIn("未自动重放", err.hint)
        self.assertEqual(err.detail["outcome"], "uncertain")
        self.assertIs(err.detail["replayed"], False)

    def test_pre_send_backend_unavailable_still_degrades(self):
        """确定没送达 ⇒ 降级链照常工作（可用性不回归）。"""
        first, second, err = self._run(
            CliError("BACKEND_UNAVAILABLE", "连不上常驻会话", retry_safe=True))
        self.assertIsNone(err)
        self.assertEqual(len(second.calls), 1)

    def test_post_send_dead_session_is_not_replayed(self):
        """调用中途的 "Unknown exception" ⇒ MATLAB 可能已跑过 ⇒ 不自愈重试。"""
        first, second, err = self._run(
            CliError("RUNTIME_ERROR", "MATLAB 调用失败：Unknown exception"))
        self.assertIsNotNone(err)
        self.assertEqual(first.execute_calls, 1)
        self.assertEqual(second.calls, [])
        self.assertIn("未自动重放", err.hint)

    def test_pre_send_dead_session_still_self_heals(self):
        """握手阶段的 "Unknown exception" ⇒ 确定没送达 ⇒ 允许自愈重试。"""
        first, second, err = self._run(
            CliError("BACKEND_UNAVAILABLE",
                     "无法启动/连接 MATLAB 引擎：Unknown exception",
                     retry_safe=True))
        self.assertIsNone(err)
        self.assertEqual(len(second.calls), 1)

    def test_workspace_preclear_failure_stays_replayable(self):
        """预清失败时能力**一次都没跑过** ⇒ 必须仍可降级（不能被闸门误伤）。"""
        ctx = _ctx(backend="daemon")
        ctx.backend_name = "auto"

        class _ClearFails(_RaisingBackend):
            def execute(self, kind, target, args=None, cwd=None, capture=False,
                        timeout=None, nargout=None):
                self.execute_calls += 1
                # 只有预清（exec）失败；正式调用正常
                if kind == "exec":
                    raise CliError("BACKEND_UNAVAILABLE", "连不上常驻会话")
                return {"ok": True, "value": 1, "nargout": 1,
                        "console": "", "diagnostics": []}

        first = _ClearFails(None, name="daemon", cap_dir=support.CAP_DIR)
        ctx._backend = first
        second = FakeBackend(cap_dir=support.CAP_DIR)
        with mock.patch.object(ctx, "next_backend", lambda: "engine"), \
                mock.patch.object(ctx, "switch_to_backend", lambda name: second), \
                mock.patch.object(ctx, "heal_daemon_endpoint", return_value=None):
            core_mod._execute(ctx, "run", "add_numbers", {"a": 1, "b": 2},
                              capture=True)
        ctx.close()
        self.assertEqual(len(second.calls), 1)


class TestAnnotateUncertain(unittest.TestCase):
    def test_note_is_appended_once(self):
        err = CliError("BACKEND_UNAVAILABLE", "boom", hint="原提示",
                       detail={"k": 1})
        core_mod._annotate_uncertain(err)
        core_mod._annotate_uncertain(err)
        self.assertEqual(err.hint.count("未自动重放"), 1)
        self.assertIn("原提示", err.hint)
        self.assertEqual(err.detail["k"], 1)
        self.assertEqual(err.detail["outcome"], "uncertain")

    def test_non_dict_detail_is_left_alone(self):
        err = CliError("BACKEND_UNAVAILABLE", "boom", detail=["a"])
        core_mod._annotate_uncertain(err)
        self.assertEqual(err.detail, ["a"])
        self.assertIn("未自动重放", err.hint)

    def test_empty_hint_gets_the_note(self):
        err = CliError("BACKEND_UNAVAILABLE", "boom", hint="")
        core_mod._annotate_uncertain(err)
        self.assertIn("未自动重放", err.hint)


if __name__ == "__main__":
    unittest.main()

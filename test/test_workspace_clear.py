# -*- coding: utf-8 -*-
"""**基础工作区预清**的回归（单条路径 + daemon 批量路径）。

两个病灶：

1. **daemon 批量项从不清工作区，还把 workspace_cleared 报成 null**（= 无残留
   通道）。holder 构造请求服务端的后端时只设 ``eng`` / ``matlab_pid``，
   **从不设 attached**，而服务端照搬了客户端口径（要求 ``attached``）⇒ 恒判
   "不持久" ⇒ 上一项、乃至上一次 CLI 调用留在 base 里的变量，会被本项的
   ``--capture-workspace`` 读回去，而信封却声称没有残留通道。
2. **清失败仍报 workspace_cleared=true**：引擎后端把 MATLAB 侧的异常写进结果
   文件并**返回** ``{"ok": false}``（不抛），调用方不看 ok 就把"清失败"当成
   "已清空"，脏工作区照跑用户代码——正是这条护栏要防的事。

全部打桩，毫秒级、不启动 MATLAB。
"""

import json
import unittest
from unittest import mock

from matlab_cli import core
from matlab_cli import daemon as daemon_mod
from matlab_cli.backends.daemon import DaemonBackend
from matlab_cli.errors import CliError

from . import support


class _HolderStyleBackend(object):
    """**和真 holder 一样**：engine 后端、握着长驻 MATLAB、**没有 attached**。

    真 holder（core.py 的 holder 主函数）只做 ``d_backend.eng = eng`` 与
    ``d_backend.matlab_pid = matlab_pid``，从不设 attached。
    """

    name = "engine"

    def __init__(self, clear_result=None):
        self.cap_dir = "original-cap-dir"
        self.calls = []
        self.ensured = []
        self.clear_result = clear_result

    def ensure_path(self, cap_dir=None):
        self.ensured.append(cap_dir)

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        self.calls.append({"kind": kind, "target": target, "capture": capture,
                           "cap_dir": self.cap_dir})
        if kind == "exec" and self.clear_result is not None:
            return self.clear_result
        return {"ok": True, "value": {"kind": kind},
                "values": [{"kind": kind}],
                "nargout": 1 if nargout is None else nargout,
                "console": "", "diagnostics": []}


class TestBatchWorkspacePersistence(unittest.TestCase):
    """服务端口径：常驻进程里的 engine **必然**跨请求存活，与 attached 无关。"""

    def test_engine_without_attached_is_persistent(self):
        be = _HolderStyleBackend()
        self.assertFalse(hasattr(be, "attached"),
                         "本用例必须复现真 holder：不带 attached")
        self.assertTrue(daemon_mod._batch_workspace_persistent(be))

    def test_attached_flag_does_not_matter_server_side(self):
        for attached in (True, False):
            with self.subTest(attached=attached):
                be = _HolderStyleBackend()
                be.attached = attached
                self.assertTrue(daemon_mod._batch_workspace_persistent(be))

    def test_process_isolated_backends_are_not_persistent(self):
        for name in ("batch", "runmat", "fake"):
            with self.subTest(name=name):
                be = _HolderStyleBackend()
                be.name = name
                self.assertFalse(daemon_mod._batch_workspace_persistent(be))


class TestBatchWorkspaceCleared(unittest.TestCase):
    def test_capture_item_clears_and_reports_true(self):
        be = _HolderStyleBackend()
        got = daemon_mod._batch_workspace_cleared(be, False, True, None)
        self.assertIs(got, True)
        self.assertEqual([c["kind"] for c in be.calls], ["exec"])

    def test_non_capture_item_has_no_residual_channel(self):
        be = _HolderStyleBackend()
        self.assertIsNone(daemon_mod._batch_workspace_cleared(be, False, False,
                                                              None))
        self.assertEqual(be.calls, [])

    def test_keep_workspace_reports_false(self):
        be = _HolderStyleBackend()
        self.assertIs(daemon_mod._batch_workspace_cleared(be, True, True, None),
                      False)
        self.assertEqual(be.calls, [])

    def test_failed_clear_is_not_reported_as_cleared(self):
        """清失败 ⇒ 必须抛，绝不能报 workspace_cleared=true。"""
        be = _HolderStyleBackend(clear_result={
            "ok": False, "identifier": "MATLAB:boom", "message": "clear 失败"})
        with self.assertRaises(CliError) as cm:
            daemon_mod._batch_workspace_cleared(be, False, True, None)
        self.assertEqual(cm.exception.code, "RUNTIME_ERROR")
        self.assertEqual(cm.exception.detail["phase"], "workspace_clear")
        self.assertEqual(cm.exception.detail["identifier"], "MATLAB:boom")


class TestDaemonBatchRoundTrip(unittest.TestCase):
    """端到端：批量项之间必须真的清工作区，且信封如实标注。"""

    def _dispatch(self, items, client, endpoint):
        opts = {"backend": "daemon", "cap_dir": support.CAP_DIR,
                "batch": json.dumps(items)}
        with mock.patch.object(core.Ctx, "_resolve_daemon_endpoint",
                               return_value=endpoint), \
                mock.patch.object(core, "make_backend",
                                  lambda *a, **kw: client):
            return core.dispatch("run", [], opts)

    def test_every_capture_item_is_preceded_by_a_clear(self):
        be = _HolderStyleBackend()
        server = daemon_mod.RequestServer(be, host="127.0.0.1", port=0)
        host, port = server.start()
        self.addCleanup(server.stop)
        endpoint = {"host": host, "port": port, "session": "MATLAB_fake"}
        client = DaemonBackend(endpoint=endpoint, queue_timeout=10.0)
        payload, code = self._dispatch([
            {"name": "add_numbers", "args": {"a": 1, "b": 2}, "capture": True},
            {"name": "add_numbers", "args": {"a": 3, "b": 4}, "capture": True},
        ], client, endpoint)
        self.assertEqual(code, 0, payload.get("error"))
        # 修复前是 ["run", "run"] + workspace_cleared [null, null]
        self.assertEqual([c["kind"] for c in be.calls],
                         ["exec", "run", "exec", "run"])
        self.assertEqual([r["output"]["workspace_cleared"]
                          for r in payload["output"]["results"]], [True, True])
        self.assertEqual(be.cap_dir, "original-cap-dir",
                         "批量结束后必须恢复后端自己的 cap_dir")


class TestSingleCallClearHonesty(unittest.TestCase):
    """单条路径：预清失败必须向上抛，不能报 workspace_cleared=true。"""

    def test_failed_clear_raises(self):
        be = _HolderStyleBackend(clear_result={
            "ok": False, "identifier": "MATLAB:boom", "message": "clear 失败"})
        be.name = "daemon"          # 让 _workspace_is_persistent 判定为持久
        with self.assertRaises(CliError) as cm:
            core._clear_workspace_before_call(be, False, "run", capture=True)
        self.assertEqual(cm.exception.code, "RUNTIME_ERROR")
        self.assertEqual(cm.exception.detail["phase"], "workspace_clear")

    def test_successful_clear_reports_true(self):
        be = _HolderStyleBackend()
        be.name = "daemon"
        self.assertIs(
            core._clear_workspace_before_call(be, False, "run", capture=True),
            True)

    def test_backend_without_ok_key_is_tolerated(self):
        """后端不回 ok 字段时不误判（只有显式 ok=false 才算失败）。"""
        be = _HolderStyleBackend(clear_result={"value": 1})
        be.name = "daemon"
        self.assertIs(
            core._clear_workspace_before_call(be, False, "run", capture=True),
            True)


if __name__ == "__main__":
    unittest.main()

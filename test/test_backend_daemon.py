# -*- coding: utf-8 -*-
"""**显式 --backend daemon** 必须真的走本地 socket（契约级）。

合同（CONTRACT §9.3）明写「--backend daemon 选本地 socket 传输」，
但实现曾经把 endpoint=None 传给 DaemonBackend（只有 auto 路径的
_auto_first() 会去登记表取端点）⇒ 显式指定 daemon **必然**退 4
「常驻会话没有可用的请求服务端端点」。

这两条锁住修复后的行为：
  1. 登记表里有端点 ⇒ 显式 daemon 直接用它（available() 为 True）；
  2. 没有端点且禁用了自动拉起 ⇒ 给**可判定错误码**，绝不静默换后端。
"""

import os
import unittest

from matlab_cli import session as session_mod
from matlab_cli.core import DEFAULT_OPTIONS, Ctx
from matlab_cli.errors import CliError

from . import support


class TestExplicitDaemonBackend(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        os.environ["MATLAB_CLI_HOME"] = support.test_home()
        session_mod._save([])

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home

    def _ctx(self, **over):
        opts = dict(DEFAULT_OPTIONS)
        opts.update(over)
        return Ctx(opts)

    def test_explicit_daemon_uses_registry_endpoint(self):
        session_mod.register("MATLAB_4242", matlab_pid=4242, holder_pid=4243,
                             alias="default")
        session_mod.set_daemon_endpoint(
            "MATLAB_4242",
            {"host": "127.0.0.1", "port": 55555, "matlab_pid": 4242})
        ctx = self._ctx(backend="daemon")
        try:
            backend = ctx.backend()
            self.assertEqual(backend.name, "daemon")
            self.assertTrue(backend.available())
            self.assertEqual(backend.endpoint["port"], 55555)
        finally:
            ctx.close()

    def test_explicit_daemon_without_endpoint_is_decidable_error(self):
        """没有端点、又禁用了自动拉起 ⇒ 可判定错误码（不静默换后端）。"""
        ctx = self._ctx(backend="daemon", auto_session=False)
        try:
            with self.assertRaises(CliError) as cm:
                ctx.backend()
            self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
            self.assertTrue(cm.exception.hint)
        finally:
            ctx.close()

    def test_auto_path_still_prefers_daemon(self):
        """auto 路径不受影响：有端点就选 daemon。"""
        session_mod.register("MATLAB_4242", matlab_pid=4242, holder_pid=4243,
                             alias="default")
        session_mod.set_daemon_endpoint(
            "MATLAB_4242",
            {"host": "127.0.0.1", "port": 55555, "matlab_pid": 4242})
        ctx = self._ctx(backend="auto")
        try:
            backend = ctx.backend()
            self.assertEqual(backend.name, "daemon")
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()

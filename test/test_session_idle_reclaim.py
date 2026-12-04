# -*- coding: utf-8 -*-
"""P1-2：空闲回收按"距最近一次使用"（last_used_at）判定，不是注册时间。

修复前 touch() 全仓无调用点 ⇒ last_used_at 永远是注册时刻 ⇒
  - 一直挂着不调的会话要等满 TTL（从注册算起）才回收，~885 MB 白占；
  - 更糟：**正在被调用**的会话也会被回收（每次调用都不刷新）；
  - 长任务（单次调用 > TTL）直接被误杀。

锁住的行为：
  1. 每次调用结束（daemon 快路径 / engine 附着）都刷新 last_used_at；
  2. **失败**调用也刷新（口径：距最近一次调用结束，含失败——TIMEOUT 时
     MATLAB 还在算，更不能回收）；
  3. 回收判定用 last_used_at（idle_seconds / idle_remaining 口径），
     默认 TTL 1800 s 仍生效；
  4. register 持久化 exit_after_call（"用完即回收"开关的登记面）。

不启动 MATLAB：daemon 路径用**真 RequestServer + FakeBackend**（本地
socket，与快路径同一套协议），engine 路径用桩后端。
"""

import os
import shutil
import tempfile
import time
import unittest

from matlab_cli import core
from matlab_cli import session as session_mod
from matlab_cli.backends import make_backend
from matlab_cli.core import DEFAULT_OPTIONS, Ctx, _execute
from matlab_cli.daemon import RequestServer
from matlab_cli.errors import CliError

from . import support


class IdleReclaimTestBase(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        # **不用** support.test_home()：那是固定路径，并行跑测试（多 Agent 同时
        # 验证）会互相撞 sessions.json.tmp（实测 PermissionError）。
        self._home = tempfile.mkdtemp(prefix="matlab-cli-idle-test-")
        os.environ["MATLAB_CLI_HOME"] = self._home
        session_mod._save([])

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home
        shutil.rmtree(self._home, ignore_errors=True)

    def _ctx(self, **over):
        opts = dict(DEFAULT_OPTIONS)
        opts.update(over)
        return Ctx(opts)

    def _stale_entry(self, name, idle=60, age=50.0):
        """登记一个会话并把 last_used_at 推到 age 秒以前（模拟"很久没用"）。"""
        session_mod.register(name, matlab_pid=4242, holder_pid=4243,
                             alias="default", idle_timeout_sec=idle)
        items = session_mod.list_registered()
        for it in items:
            if it.get("session") == name:
                it["last_used_at"] = time.time() - age
        session_mod._save(items)

    @staticmethod
    def _last_used(name):
        for it in session_mod.list_registered():
            if it.get("session") == name:
                return it.get("last_used_at")
        return None


class TestDaemonCallTouchesLastUsed(IdleReclaimTestBase):
    """daemon 快路径（默认路径）：调用结束必须刷新 last_used_at。"""

    def _serve_fake(self, name):
        """起一个真请求服务端（FakeBackend），返回 (server, host, port)。"""
        fake = make_backend("fake", matlab_exe=None, driver_dir=None,
                            cap_dir=None, timeout=None)
        server = RequestServer(fake)
        host, port = server.start()
        session_mod.set_daemon_endpoint(
            name, {"host": host, "port": port, "matlab_pid": 4242})
        return server

    def test_successful_call_refreshes_last_used(self):
        name = "MATLAB_4242"
        self._stale_entry(name)
        before = self._last_used(name)
        server = self._serve_fake(name)
        try:
            ctx = self._ctx(backend="daemon")
            try:
                out, backend, _mode, _w, *_rest = _execute(
                    ctx, "run", "add_numbers", {"a": 1, "b": 2})
            finally:
                ctx.close()
            self.assertTrue(out.get("ok"))
            self.assertEqual(backend.attached_session, name)
            after = self._last_used(name)
            self.assertGreater(
                after, before + 40,
                "last_used_at 没被调用刷新（修复前 touch() 无调用点）")
        finally:
            server.stop()

    def test_failed_call_also_refreshes_last_used(self):
        """失败调用也刷新：口径是"距最近一次调用结束"，含失败。"""
        name = "MATLAB_4243"
        self._stale_entry(name)
        before = self._last_used(name)
        old = os.environ.get("MATLAB_CLI_FAKE")
        os.environ["MATLAB_CLI_FAKE"] = '{"fail": true, "code": "RUNTIME_ERROR"}'
        server = self._serve_fake(name)
        try:
            ctx = self._ctx(backend="daemon")
            try:
                with self.assertRaises(CliError) as cm:
                    _execute(ctx, "run", "add_numbers", {"a": 1, "b": 2})
                self.assertEqual(cm.exception.code, "RUNTIME_ERROR")
            finally:
                ctx.close()
            after = self._last_used(name)
            self.assertGreater(after, before + 40,
                               "失败调用后 last_used_at 没刷新")
        finally:
            server.stop()
            if old is None:
                os.environ.pop("MATLAB_CLI_FAKE", None)
            else:
                os.environ["MATLAB_CLI_FAKE"] = old


class _StubAttachedEngine(object):
    """桩：模拟**附着**在共享会话上的 engine 后端（不碰 MATLAB）。"""

    name = "engine"
    attached = True
    attached_session = "MATLAB_7777"

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        return {"ok": True, "value": 42, "console": "", "diagnostics": [],
                "nargout": 1 if nargout is None else nargout}


class TestEngineAttachCallTouchesLastUsed(IdleReclaimTestBase):
    """engine 附着路径：CLI 自己 connect_matlab，也要刷新 last_used_at。"""

    def _run_with_stub(self, stub):
        ctx = self._ctx(backend="engine")
        ctx._backend = stub
        old = core._shared_sessions
        core._shared_sessions = lambda: []   # 不枚举本机真实共享会话
        try:
            return _execute(ctx, "run", "add_numbers", {"a": 1, "b": 2})
        finally:
            core._shared_sessions = old
            ctx.close()

    def test_attached_call_refreshes_last_used(self):
        name = "MATLAB_7777"
        self._stale_entry(name)
        before = self._last_used(name)
        out, backend, _mode, _w, *_rest = self._run_with_stub(_StubAttachedEngine())
        self.assertTrue(out.get("ok"))
        self.assertEqual(backend.attached_session, name)
        self.assertGreater(self._last_used(name), before + 40,
                           "engine 附着调用后 last_used_at 没刷新")

    def test_self_started_engine_is_noop(self):
        """自起引擎没有登记会话 ⇒ 空操作（不得报错、不得写登记表）。"""

        class _StubSelfStarted(_StubAttachedEngine):
            attached = False
            attached_session = None

        out, _b, _m, _w, *_rest = self._run_with_stub(_StubSelfStarted())
        self.assertTrue(out.get("ok"))
        self.assertEqual(session_mod.list_registered(), [])


class TestReclaimJudgementUsesLastUsed(IdleReclaimTestBase):
    """回收判定口径：last_used_at，不是 registered_at。"""

    def test_fresh_last_used_survives_even_if_registered_long_ago(self):
        """注册很久但最近用过 ⇒ 不该被判空闲（修复前正是被误杀）。"""
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2,
                             idle_timeout_sec=1800)
        items = session_mod.list_registered()
        items[0]["registered_at"] = "2020-01-01T00:00:00"   # 注册于远古
        items[0]["last_used_at"] = time.time()              # 但刚刚用过
        session_mod._save(items)
        entry = session_mod.list_registered()[0]
        self.assertLess(session_mod.idle_seconds(entry), 5)
        self.assertGreater(session_mod.idle_remaining(entry), 1790)

    def test_old_last_used_is_reclaimed_even_if_just_registered(self):
        """刚注册但很久没用（last_used_at 旧）⇒ 应被判空闲（默认 TTL 生效）。"""
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2,
                             idle_timeout_sec=5)
        items = session_mod.list_registered()
        items[0]["last_used_at"] = time.time() - 10
        session_mod._save(items)
        entry = session_mod.list_registered()[0]
        self.assertGreaterEqual(session_mod.idle_seconds(entry), 9)
        self.assertLessEqual(session_mod.idle_remaining(entry), 0)

    def test_default_ttl_is_1800(self):
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2)
        entry = session_mod.list_registered()[0]
        self.assertEqual(entry["idle_timeout_sec"], 1800)
        self.assertAlmostEqual(session_mod.idle_remaining(entry), 1800, delta=2)


class TestExitAfterCallRegistration(IdleReclaimTestBase):
    """"用完即回收"开关的登记面（holder 主循环的判定在真 MATLAB 侧验）。"""

    def test_register_persists_flag(self):
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2,
                             exit_after_call=True)
        entry = session_mod.list_registered()[0]
        self.assertTrue(entry["exit_after_call"])

    def test_default_is_off(self):
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2)
        entry = session_mod.list_registered()[0]
        self.assertFalse(entry["exit_after_call"])

    def test_touch_unknown_session_is_noop(self):
        session_mod.touch("MATLAB_nope")
        self.assertEqual(session_mod.list_registered(), [])


if __name__ == "__main__":
    unittest.main()
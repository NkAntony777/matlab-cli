# -*- coding: utf-8 -*-
"""**端点自愈**（B8-b）：会话在、端点没了 ⇒ 重建会话 ⇒ 重试一次。

这些是**默认档**用例（不需要 MATLAB）：全部打桩，锁住三条纪律：

  1. **有界**：一个 CLI 进程里最多自愈/重建一次，绝不无限重试；
  2. **只重建我们自己的**：不在本 HOME 登记表里的会话（= 可能是**别人**
     正在用的）**绝不**被终止/重建；
  3. **失败可判定**：重建不起来 ⇒ 退出码 4 的**具体**错误码 + hint，
     绝不静默挂住、绝不假装成功。

对应承诺：docs/PERFORMANCE.md §8「崩溃自愈（杀掉 holder 后的下一次调用）
自动重建会话并完成调用」。
"""

import contextlib
import os
import unittest
from unittest import mock

from matlab_cli import core as core_mod
from matlab_cli import session as session_mod
from matlab_cli.backends.daemon import DaemonBackend
from matlab_cli.backends.fake import FakeBackend
from matlab_cli.errors import CliError

from . import support


#: "没给端点"与"端点是 None"的区别（后者 = 端点彻底没了）
_DEFAULT = object()


class SelfHealTestBase(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        os.environ["MATLAB_CLI_HOME"] = support.test_home()
        session_mod._save([])

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home


class TestOwnership(SelfHealTestBase):
    """**别人的会话绝不动**（共享会话是机器级的）。"""

    def test_foreign_session_is_refused(self):
        with self.assertRaises(CliError) as cm:
            session_mod.terminate_our_session("MATLAB_NOT_OURS")
        self.assertEqual(cm.exception.code, "SESSION_UNAVAILABLE")
        self.assertEqual(cm.exception.exit_code, 4)
        self.assertIn("别人的会话", cm.exception.message)

    def test_rebuild_never_touches_foreign_sessions(self):
        """机器上还有**别人**的共享会话时，重建只动我们登记表里的。"""
        session_mod.register("MATLAB_OURS", matlab_pid=999991, holder_pid=999992)
        terminated = []
        with mock.patch.object(session_mod, "find_shared_sessions",
                               return_value=["MATLAB_FOREIGN"]), \
                mock.patch.object(session_mod, "wait_for_ready",
                                  return_value=None), \
                mock.patch.object(session_mod, "terminate_our_session",
                                  side_effect=lambda name, **kw:
                                  terminated.append(name)), \
                mock.patch.object(session_mod, "check_session_limit"), \
                mock.patch.object(session_mod, "spawn_holder",
                                  return_value=mock.Mock(pid=4242)), \
                mock.patch.object(session_mod, "wait_for_new_session",
                                  return_value={"session": "MATLAB_NEW"}), \
                mock.patch.object(session_mod, "daemon_endpoint",
                                  return_value={"host": "127.0.0.1",
                                                "port": 5555}):
            name, ep, how = session_mod.rebuild_our_session()
        self.assertEqual(name, "MATLAB_NEW")
        self.assertEqual(how, "rebuilt")
        self.assertEqual(ep["port"], 5555)
        self.assertIn("MATLAB_OURS", terminated)
        self.assertNotIn("MATLAB_FOREIGN", terminated)


class TestRebuild(SelfHealTestBase):
    """重建本身：有界、失败可判定。"""

    def _stack(self, terminated, spawn_error=None, endpoint=_DEFAULT):
        """把重建路径上的外部动作全部打桩（不碰真进程、不起 MATLAB）。"""
        endpoint = endpoint if endpoint is not _DEFAULT else {
            "host": "127.0.0.1", "port": 5555}
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(
            session_mod, "wait_for_ready", return_value=None))
        stack.enter_context(mock.patch.object(
            session_mod, "terminate_our_session",
            side_effect=lambda name, **kw: terminated.append(name)))
        stack.enter_context(mock.patch.object(
            session_mod, "check_session_limit"))
        stack.enter_context(mock.patch.object(
            session_mod, "spawn_holder", return_value=mock.Mock(pid=4242)))
        if spawn_error is not None:
            stack.enter_context(mock.patch.object(
                session_mod, "wait_for_new_session", side_effect=spawn_error))
        else:
            stack.enter_context(mock.patch.object(
                session_mod, "wait_for_new_session",
                return_value={"session": "MATLAB_NEW"}))
        stack.enter_context(mock.patch.object(
            session_mod, "daemon_endpoint", return_value=endpoint))
        return stack

    def test_broken_session_is_replaced_and_endpoint_returns(self):
        """会话在、端点没了 ⇒ 旧会话被收掉 ⇒ 新端点拿回来了。"""
        session_mod.register("MATLAB_OLD", matlab_pid=999991, holder_pid=999992)
        terminated = []
        with self._stack(terminated):
            name, ep, how = session_mod.rebuild_our_session()
        self.assertEqual(name, "MATLAB_NEW")
        self.assertEqual(how, "rebuilt")
        self.assertEqual(ep["port"], 5555)
        self.assertIn("MATLAB_OLD", terminated)

    def test_rebuild_failure_is_decidable_error(self):
        """起不来 ⇒ **可判定错误**（退出码 4）+ 失败原因，绝不静默挂住。"""
        session_mod.register("MATLAB_OLD", matlab_pid=999991, holder_pid=999992)
        terminated = []
        boom = CliError("BACKEND_UNAVAILABLE", "会话 holder 进程已退出（返回码 1）",
                        detail={"holder_log_tail": "boom"})
        with self._stack(terminated, spawn_error=boom):
            with self.assertRaises(CliError) as cm:
                session_mod.rebuild_our_session()
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertEqual(cm.exception.exit_code, 4)
        self.assertTrue(cm.exception.hint)
        self.assertIn("重建", cm.exception.message)

    def test_session_without_endpoint_after_rebuild_is_cleaned_up(self):
        """重建后仍没有端点 ⇒ 收掉刚起的会话 + 可判定错误（不留残留）。"""
        terminated = []
        with self._stack(terminated, endpoint=None):
            with self.assertRaises(CliError) as cm:
                session_mod.rebuild_our_session()
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertIn("MATLAB_NEW", terminated)


class TestRebuildForceAndInitializing(SelfHealTestBase):
    """force=True 的两条纪律：死端点不许原样吐回；初始化中的会话不许杀。"""

    def _patch(self, terminated, ready=None, endpoint=None):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(
            session_mod, "wait_for_ready", return_value=ready))
        stack.enter_context(mock.patch.object(
            session_mod, "terminate_our_session",
            side_effect=lambda name, **kw: terminated.append(name)))
        stack.enter_context(mock.patch.object(
            session_mod, "check_session_limit"))
        stack.enter_context(mock.patch.object(
            session_mod, "spawn_holder", return_value=mock.Mock(pid=4242)))
        stack.enter_context(mock.patch.object(
            session_mod, "wait_for_new_session",
            return_value={"session": "MATLAB_NEW"}))
        stack.enter_context(mock.patch.object(
            session_mod, "daemon_endpoint", return_value=endpoint))
        return stack

    def test_force_does_not_hand_back_the_dead_endpoint(self):
        """端点登记还在但已确认连不上 ⇒ 必须真重建，不能把死端点当 existing。"""
        session_mod.register("MATLAB_OLD", matlab_pid=999991, holder_pid=999992)
        session_mod.set_daemon_endpoint("MATLAB_OLD",
                                        {"host": "127.0.0.1", "port": 4444})
        terminated = []
        dead = {"host": "127.0.0.1", "port": 4444}
        with self._patch(terminated, ready={"session": "MATLAB_OLD",
                                            "ready": True},
                         endpoint=dead):
            name, ep, how = session_mod.rebuild_our_session(force=True)
        self.assertEqual(how, "rebuilt")
        self.assertEqual(name, "MATLAB_NEW")
        self.assertIn("MATLAB_OLD", terminated)

    def test_initializing_session_is_never_terminated(self):
        """holder 活着但还没 ready ⇒ 那是**正在初始化**，绝不能杀。"""
        import subprocess
        import sys
        holder = subprocess.Popen([sys.executable, "-c",
                                   "import time; time.sleep(30)"])
        try:
            session_mod.register("MATLAB_BOOT", matlab_pid=999991,
                                 holder_pid=holder.pid)
            terminated = []
            with self._patch(terminated, ready=None):
                with self.assertRaises(CliError) as cm:
                    session_mod.rebuild_our_session(force=True)
            self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
            self.assertEqual(cm.exception.exit_code, 4)
            self.assertIn("初始化", cm.exception.message)
            self.assertNotIn("MATLAB_BOOT", terminated)
        finally:
            holder.kill()
            holder.communicate(timeout=30)

    def test_dead_holder_that_never_became_ready_is_terminated(self):
        """holder 已死且没 ready ⇒ 那是崩溃遗留，照常收掉重建。"""
        session_mod.register("MATLAB_CRASH", matlab_pid=999991,
                             holder_pid=999992)
        terminated = []
        with self._patch(terminated, ready=None,
                         endpoint={"host": "127.0.0.1", "port": 5555}):
            name, ep, how = session_mod.rebuild_our_session(force=True)
        self.assertEqual(how, "rebuilt")
        self.assertIn("MATLAB_CRASH", terminated)


class TestCoreWiring(SelfHealTestBase):
    """core 接线：显式 daemon 自愈 / 请求时自愈 / 有界。"""

    def _ctx(self, backend="daemon", **over):
        opts = dict(core_mod.DEFAULT_OPTIONS)
        opts.update(over)
        opts["backend"] = backend
        return core_mod.Ctx(opts)

    def test_explicit_daemon_rebuilds_when_endpoint_missing(self):
        """显式 --backend daemon 找不到端点 ⇒ 自愈重建 ⇒ 拿到新端点。"""
        ctx = self._ctx(backend="daemon")
        try:
            with mock.patch.object(
                    core_mod.session_mod, "rebuild_our_session",
                    return_value=("MATLAB_NEW",
                                  {"host": "127.0.0.1", "port": 5555},
                                  "rebuilt")) as rebuild:
                backend = ctx.backend()
            rebuild.assert_called_once()
            self.assertEqual(backend.name, "daemon")
            self.assertTrue(backend.available())
            self.assertEqual(backend.endpoint["port"], 5555)
        finally:
            ctx.close()

    def test_explicit_daemon_rebuild_failure_is_decidable(self):
        """重建失败 ⇒ 退出码 4 的可判定错误（不静默换后端、不挂住）。"""
        ctx = self._ctx(backend="daemon")
        try:
            with mock.patch.object(
                    core_mod.session_mod, "rebuild_our_session",
                    side_effect=CliError("BACKEND_UNAVAILABLE",
                                         "重建常驻会话失败：起不来",
                                         hint="看许可状态")):
                with self.assertRaises(CliError) as cm:
                    ctx.backend()
            self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
            self.assertEqual(cm.exception.exit_code, 4)
            self.assertTrue(cm.exception.hint)
        finally:
            ctx.close()

    def test_request_time_failure_rebuilds_once_and_retries(self):
        """端点连不上（请求**未送达**）⇒ 重建 ⇒ 重试一次并成功。"""
        ctx = self._ctx(backend="daemon")
        ctx.backend_name = "auto"
        ctx._backend = DaemonBackend(
            endpoint={"host": "127.0.0.1", "port": 1, "session": "dead"},
            cap_dir=support.CAP_DIR)
        fake_be = FakeBackend(cap_dir=support.CAP_DIR)
        healed = {"host": "127.0.0.1", "port": 5555, "session": "MATLAB_NEW"}
        with mock.patch.object(ctx, "heal_daemon_endpoint",
                               return_value=healed) as heal, \
                mock.patch.object(ctx, "switch_to_backend",
                                  lambda name: fake_be), \
                mock.patch.object(ctx, "next_backend",
                                  lambda: "engine"):
            _out, backend, _mode, warnings, *_rest = core_mod._execute(
                ctx, "run", "add_numbers", {"a": 1, "b": 2})
        self.assertEqual(heal.call_count, 1)
        self.assertEqual(len(fake_be.calls), 1)
        self.assertIn("SESSION_RESTARTED", [w["code"] for w in warnings])
        self.assertIs(backend, fake_be)

    def test_self_heal_is_bounded_to_one_per_process(self):
        """**有界**：自愈最多一次；再失败就按降级链走（绝不无限重试）。"""
        ctx = self._ctx(backend="daemon")
        ctx.backend_name = "auto"
        ctx._backend = DaemonBackend(
            endpoint={"host": "127.0.0.1", "port": 1, "session": "dead"},
            cap_dir=support.CAP_DIR)
        fake_be = FakeBackend(cap_dir=support.CAP_DIR)
        healed = {"host": "127.0.0.1", "port": 5555, "session": "MATLAB_NEW"}
        with mock.patch.object(ctx, "heal_daemon_endpoint",
                               return_value=healed) as heal, \
                mock.patch.object(ctx, "switch_to_backend",
                                  lambda name: fake_be), \
                mock.patch.object(ctx, "next_backend",
                                  lambda: "engine"):
            core_mod._execute(ctx, "run", "add_numbers", {"a": 1, "b": 2})
        self.assertEqual(heal.call_count, 1)
        self.assertTrue(ctx.self_healed)

    def test_no_self_heal_for_a_session_that_is_not_ours(self):
        """失效的端点**不属于我们** ⇒ 不重建（走原有降级链）。

        共享会话是机器级的：端点背后若是**别人**的会话，我们既不该重建它，
        也不该把别人的会话收掉。
        """
        ctx = self._ctx(backend="daemon")
        ctx.backend_name = "auto"
        ctx.daemon_endpoint = {"host": "127.0.0.1", "port": 1,
                               "session": "dead"}
        ctx._backend = DaemonBackend(
            endpoint=ctx.daemon_endpoint, cap_dir=support.CAP_DIR)
        fake_be = FakeBackend(cap_dir=support.CAP_DIR)
        with mock.patch.object(core_mod.session_mod, "entry_of",
                               return_value=None), \
                mock.patch.object(core_mod.session_mod, "rebuild_our_session",
                                  side_effect=AssertionError("不该重建")), \
                mock.patch.object(ctx, "switch_to_backend",
                                  lambda name: fake_be), \
                mock.patch.object(ctx, "next_backend",
                                  lambda: "engine"):
            _out, _backend, _mode, warnings, *_rest = core_mod._execute(
                ctx, "run", "add_numbers", {"a": 1, "b": 2})
        self.assertNotIn("SESSION_RESTARTED", [w["code"] for w in warnings])

    def test_self_heal_only_for_our_own_session(self):
        """端点背后是**我们登记表里**的会话 ⇒ 允许自愈重建。"""
        ctx = self._ctx(backend="daemon")
        ctx.backend_name = "auto"
        ctx.daemon_endpoint = {"host": "127.0.0.1", "port": 1,
                               "session": "MATLAB_OURS"}
        ctx._backend = DaemonBackend(
            endpoint=ctx.daemon_endpoint, cap_dir=support.CAP_DIR)
        healed = {"host": "127.0.0.1", "port": 5555, "session": "MATLAB_NEW"}
        with mock.patch.object(core_mod.session_mod, "entry_of",
                               return_value={"session": "MATLAB_OURS"}), \
                mock.patch.object(core_mod.session_mod, "rebuild_our_session",
                                  return_value=("MATLAB_NEW", healed,
                                                "rebuilt")) as rebuild, \
                mock.patch.object(ctx, "switch_to_backend",
                                  lambda name: FakeBackend(
                                      cap_dir=support.CAP_DIR)):
            core_mod._execute(ctx, "run", "add_numbers", {"a": 1, "b": 2})
        rebuild.assert_called_once()
        self.assertTrue(ctx.self_healed)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""**别杀错进程**的回归（heal / kill_pid / 自起引擎的归属判定）。

三个病灶，都属于"我们杀了一个不能证明是自己的进程"：

1. ``heal()`` 用 ``pid_alive(mp)`` 判存活，而它对 ``None`` 返回 False ⇒
   "没登记上 matlab_pid" 被当成 "MATLAB 已死" ⇒ 把一个**健康的 holder** 杀掉。
   修复：判定走 ``procstat.pid_state`` 三态，未知 ⇒ 一个进程都不杀。
2. ``kill_pid`` 无条件 ``return True``（丢掉了 taskkill / os.kill 的失败），
   调用方把"没杀掉"当成"已回收"，残留 MATLAB 继续占单用户许可；而且杀之前
   不核对镜像名 ⇒ pid 被系统回收复用时会误杀一个毫不相干的进程。
3. 自起引擎用"启动前后 MATLAB 进程差分"定归属：冷启动要 5.4~8.9 s，这个
   窗口里别人也完全可能起一个 MATLAB ⇒ 它的 pid 落进差集 ⇒ ``stop()`` 把它
   当"我们的"强杀。修复：只认 MATLAB 自己报的权威 pid。

全部打桩，不起真进程、不启动 MATLAB。
"""

import os
import unittest
from unittest import mock

from matlab_cli import procstat
from matlab_cli import session as session_mod
from matlab_cli.backends.engine import EngineBackend
from matlab_cli.errors import CliError

from . import support


class TestPidStateIsTriState(unittest.TestCase):
    def test_unknown_pids_are_not_dead(self):
        for bad in (None, 0, -1, "", "abc", [], {}):
            with self.subTest(pid=bad):
                self.assertIsNone(procstat.pid_state(bad),
                                  "未知 pid 绝不能当成已死")

    def test_live_and_dead_are_booleans(self):
        self.assertIs(procstat.pid_state(os.getpid()), True)
        # 找一个几乎不可能存在的 pid
        self.assertIs(procstat.pid_state(999999999), False)

    def test_pid_alive_keeps_its_boolean_contract(self):
        """pid_alive 仍是布尔（大量调用方依赖），三态只在 pid_state。"""
        self.assertIs(procstat.pid_alive(None), False)
        self.assertIs(procstat.pid_alive(os.getpid()), True)


class TestHealNeverKillsOnUnknownPid(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        os.environ["MATLAB_CLI_HOME"] = support.test_home()
        session_mod._save([])

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home

    def _entry(self, **over):
        base = {"session": "MATLAB_X", "matlab_pid": 4321, "holder_pid": 8765}
        base.update(over)
        return base

    def test_unknown_matlab_pid_does_not_kill_healthy_holder(self):
        """**核心回归**：matlab_pid=None + holder 活着 ⇒ 一个进程都不能杀。"""
        session_mod._save([self._entry(matlab_pid=None)])
        killed = []
        with mock.patch.object(session_mod, "kill_pid",
                               side_effect=lambda *a, **k: killed.append(a)), \
                mock.patch.object(procstat, "pid_alive",
                                  side_effect=lambda pid: pid == 8765):
            report = session_mod.heal()
        self.assertEqual(killed, [], "未知 matlab_pid 绝不能触发杀 holder")
        self.assertIn("MATLAB_X", report["unknown"])
        self.assertNotIn("MATLAB_X", report["stale_removed"])

    def test_unknown_matlab_pid_entry_is_not_dropped_from_registry(self):
        session_mod._save([self._entry(matlab_pid=None)])
        with mock.patch.object(procstat, "pid_alive", return_value=True):
            session_mod.heal()
        self.assertEqual([i["session"] for i in session_mod.list_registered()],
                         ["MATLAB_X"])

    def test_dead_matlab_still_reaps_live_holder(self):
        """正常路径不能被改坏：MATLAB 确实死了 ⇒ 通知 holder。"""
        session_mod._save([self._entry()])
        killed = []
        with mock.patch.object(session_mod, "kill_pid",
                               side_effect=lambda pid, **k: killed.append(pid)
                               or True), \
                mock.patch.object(procstat, "pid_alive",
                                  side_effect=lambda pid: pid == 8765):
            session_mod.heal()
        self.assertEqual(killed, [8765])

    def test_orphan_matlab_is_still_reaped(self):
        """holder 确实死了 ⇒ 回收孤儿 MATLAB。"""
        session_mod._save([self._entry()])
        killed = []
        with mock.patch.object(session_mod, "kill_pid",
                               side_effect=lambda pid, **k: killed.append(pid)
                               or True), \
                mock.patch.object(procstat, "pid_alive",
                                  side_effect=lambda pid: pid == 4321):
            report = session_mod.heal()
        self.assertEqual(killed, [4321])
        self.assertEqual(report["reaped"], [4321])

    def test_failed_kill_is_not_reported_as_reaped(self):
        """杀不成 ⇒ 不能进 reaped/stale_removed（否则残留继续占许可）。"""
        session_mod._save([self._entry()])
        with mock.patch.object(session_mod, "kill_pid", return_value=False), \
                mock.patch.object(procstat, "pid_alive",
                                  side_effect=lambda pid: pid == 4321):
            report = session_mod.heal()
        self.assertEqual(report["reaped"], [])
        self.assertEqual(report["stale_removed"], [])


class TestKillPidHonesty(unittest.TestCase):
    def test_invalid_pid_returns_false(self):
        for bad in (None, 0, -5, "x", []):
            with self.subTest(pid=bad):
                self.assertFalse(session_mod.kill_pid(bad))

    def test_image_mismatch_refuses_to_kill(self):
        """pid 被回收给别的程序 ⇒ 拒绝杀（宁可漏杀，绝不误杀）。"""
        with mock.patch.object(procstat, "pid_image", return_value="notepad.exe"):
            self.assertFalse(session_mod.kill_pid(1234,
                                                  expect_image="matlab"))

    def test_unknown_image_refuses_to_kill(self):
        with mock.patch.object(procstat, "pid_image", return_value=None):
            self.assertFalse(session_mod.kill_pid(1234, expect_image="matlab"))

    def test_matching_image_kills(self):
        with mock.patch.object(procstat, "pid_image", return_value="MATLAB.exe"), \
                mock.patch("matlab_cli.session.subprocess.run") as run, \
                mock.patch.object(session_mod.os, "kill") as kill:
            run.return_value = mock.Mock(returncode=0)
            kill.return_value = None
            self.assertTrue(session_mod.kill_pid(1234, expect_image="matlab"))

    def test_any_of_tuple_matches(self):
        for image in ("python.exe", "matlab-cli.exe"):
            with self.subTest(image=image):
                with mock.patch.object(procstat, "pid_image",
                                       return_value=image), \
                        mock.patch("matlab_cli.session.subprocess.run") as run, \
                        mock.patch.object(session_mod.os, "kill") as kill:
                    run.return_value = mock.Mock(returncode=0)
                    kill.return_value = None
                    self.assertTrue(session_mod.kill_pid(
                        1234, expect_image=("python", "matlab")))

    def test_taskkill_failure_is_reported(self):
        """taskkill 失败（非 0 且非 128）⇒ 必须返回 False。"""
        if os.name != "nt":
            self.skipTest("Windows 专属分支")
        with mock.patch.object(procstat, "pid_image", return_value="MATLAB.exe"), \
                mock.patch("matlab_cli.session.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=1)
            self.assertFalse(session_mod.kill_pid(1234, expect_image="matlab"))

    def test_already_gone_counts_as_success(self):
        if os.name != "nt":
            self.skipTest("Windows 专属分支")
        with mock.patch.object(procstat, "pid_image", return_value="MATLAB.exe"), \
                mock.patch("matlab_cli.session.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=128)
            self.assertTrue(session_mod.kill_pid(1234, expect_image="matlab"))


class TestOwnPidsAreAuthoritative(unittest.TestCase):
    """自起引擎的归属判定：只认权威 pid，绝不用"启动前后差分"。"""

    def _started(self, reported_pid):
        be = EngineBackend(cap_dir=support.CAP_DIR)
        eng = mock.Mock()
        # MATLAB 自己报的权威 pid（start() 用 feature('getpid') 取）
        eng.feval.return_value = reported_pid
        engmod = mock.Mock()
        engmod.connect_matlab.return_value = eng
        engmod.start_matlab.return_value = eng
        engmod.find_matlab.return_value = []
        import types
        pkg = types.ModuleType("matlab")
        pkg.engine = engmod
        with mock.patch.dict(os.sys.modules, {"matlab": pkg,
                                              "matlab.engine": engmod}), \
                mock.patch.object(be, "_refresh_matlab_cache"), \
                mock.patch.object(be, "_detach_from_atexit"), \
                mock.patch("matlab_cli.session.matlab_pids",
                           return_value={111, 222, 333}):
            be.start()
        return be

    def test_no_diff_is_used_when_pid_is_known(self):
        be = self._started(4321)
        self.assertEqual(be._own_pids, {4321},
                         "别人的 MATLAB 绝不能进 _own_pids")

    def test_unknown_pid_means_kill_nothing(self):
        be = self._started(None)
        self.assertEqual(be._own_pids, set(),
                         "拿不到权威 pid ⇒ 一个都不杀（宁可残留也不误杀）")

    def test_stop_only_kills_own_pids(self):
        be = EngineBackend(cap_dir=support.CAP_DIR)
        be.attached = False
        be.eng = mock.Mock()
        be.matlab_pid = 4321
        be._own_pids = {4321}
        killed = []
        with mock.patch("matlab_cli.session.pid_alive", return_value=True), \
                mock.patch("matlab_cli.session.wait_gone", return_value=False), \
                mock.patch("matlab_cli.session.kill_pid",
                           side_effect=lambda pid, **k: killed.append(pid)
                           or True):
            be.stop()
        self.assertEqual(killed, [4321])

    def test_stop_does_not_kill_foreign_matlab_pid(self):
        """附着/复用场景下 matlab_pid 不是我们的 ⇒ stop() 绝不能补杀它。"""
        be = EngineBackend(cap_dir=support.CAP_DIR)
        be.attached = False
        be.eng = mock.Mock()
        be.matlab_pid = 9999          # 别人的
        be._own_pids = set()          # 我们没有权威归属
        killed = []
        with mock.patch("matlab_cli.session.pid_alive", return_value=True), \
                mock.patch("matlab_cli.session.wait_gone", return_value=False), \
                mock.patch("matlab_cli.session.kill_pid",
                           side_effect=lambda pid, **k: killed.append(pid)
                           or True):
            be.stop()
        self.assertEqual(killed, [])


if __name__ == "__main__":
    unittest.main()

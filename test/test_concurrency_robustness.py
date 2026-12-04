# -*- coding: utf-8 -*-
"""并发与健壮性回归：登记表损坏、文件互斥锁期限、破锁/删锁 TOCTOU。

三条纪律：
  1. 登记表损坏**绝不静默当空表**（那会把活着的会话清成孤儿），必须留证 + 报错；
  2. 任何跨进程互斥锁都**有等待期限**（绝不无限期挂）；
  3. 「读 pid → 判活 → os.remove」必须**原子**：绝不删掉别人刚拿到的活锁。
"""

import glob
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from unittest import mock

from matlab_cli import cli, core, session as session_mod
from matlab_cli.backends.base import Backend, kill_tree
from matlab_cli.backends.batch import BatchBackend
from matlab_cli.backends.engine import EngineBackend
from matlab_cli.backends.runmat import RunMatBackend
from matlab_cli.errors import CliError

from . import support


class HomeBase(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        # 每个用例独立 HOME：损坏登记表的 quarantine 备份会留在目录里，
        # 共享 HOME 会让后一个用例看到上一个用例的 .corrupt-* 备份（CI 随机红）。
        self._home = tempfile.mkdtemp(prefix="matlab-cli-concurrency-",
                                      dir=support._tmp_root())
        self.addCleanup(shutil.rmtree, self._home, True)
        os.environ["MATLAB_CLI_HOME"] = self._home
        session_mod._save([])

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home

    def _write_lock(self, name, payload):
        path = session_mod.lock_path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(payload)
        return path


class TestCorruptRegistry(HomeBase):
    """① sessions.json 损坏：留证 + 显式报错，绝不静默清空。"""

    def _corrupt(self, text):
        path = session_mod.registry_path()
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _backups(self):
        return glob.glob(session_mod.registry_path() + ".corrupt-*")

    def test_invalid_json_raises_and_quarantines(self):
        path = self._corrupt("{ 这不是 JSON")
        with self.assertRaises(CliError) as ctx:
            session_mod.list_registered()
        err = ctx.exception
        self.assertEqual(err.code, "INTERNAL_ERROR")
        self.assertEqual(err.exit_code, 5)
        self.assertIn("已损坏", err.message)
        backups = self._backups()
        self.assertEqual(len(backups), 1, backups)
        with open(backups[0], "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{ 这不是 JSON")
        self.assertFalse(os.path.exists(path), "损坏文件必须搬走，不能留给下次写入覆盖")
        self.assertEqual(err.detail.get("backup"), backups[0])

    def test_top_level_not_a_list_raises_and_quarantines(self):
        self._corrupt('{"session": "MATLAB_1"}')
        with self.assertRaises(CliError) as ctx:
            session_mod.list_registered()
        self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
        self.assertIn("顶层不是数组", ctx.exception.message)
        self.assertEqual(len(self._backups()), 1)

    def test_corrupt_registry_never_gets_silently_overwritten(self):
        """写路径同样必须报错——否则第一次写入就把活会话清成孤儿。"""
        self._corrupt("[1, 2")
        with self.assertRaises(CliError) as ctx:
            session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2)
        self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
        self.assertEqual(len(self._backups()), 1)

    def test_quarantine_failure_still_reports(self):
        """留证本身失败（文件被占）也要给可判定错误，不能变成"空表"。"""
        self._corrupt("[1, 2")
        with mock.patch("os.replace", side_effect=OSError("busy")):
            with self.assertRaises(CliError) as ctx:
                session_mod.list_registered()
        self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
        self.assertIsNone(ctx.exception.detail.get("backup"))
        self.assertIn("备份失败", ctx.exception.hint)

    def test_missing_registry_is_still_an_empty_list(self):
        """没有登记表 ≠ 损坏：正常路径不许被这层防御误伤。"""
        os.remove(session_mod.registry_path())
        self.assertEqual(session_mod.list_registered(), [])

    def test_quarantined_registry_keeps_reporting_until_resolved(self):
        """搬走留证之后必须**继续**报错，绝不能退回空表。

        改前：登记表被搬走 ⇒ 下一次读走 FileNotFoundError 返回 `[]` ⇒ 活着的
        会话当场变成无登记孤儿（占着单用户许可，gc/heal 再也不追踪），而调用方
        只看到"没有会话"、连诊断都没有。
        """
        self._corrupt("{ 这不是 JSON")
        with self.assertRaises(CliError):
            session_mod.list_registered()
        self.assertFalse(os.path.exists(session_mod.registry_path()))
        with self.assertRaises(CliError) as ctx:
            session_mod.list_registered()
        self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
        self.assertIn("待人工处理", ctx.exception.message)
        self.assertTrue(os.path.exists(session_mod._corrupt_marker_path()))
        # 人把哨兵删掉之后才回到"没有登记表 = 空表"
        os.remove(session_mod._corrupt_marker_path())
        self.assertEqual(session_mod.list_registered(), [])

    def test_writing_a_fresh_registry_clears_the_sentinel(self):
        """写下一份合法登记表 = 损坏事件了结，哨兵必须清掉。

        否则以后正常删除 sessions.json（换 HOME、清理状态目录）会被永久误判成
        "损坏待人工处理"。
        """
        self._corrupt("{ 这不是 JSON")
        with self.assertRaises(CliError):
            session_mod.list_registered()
        self.assertTrue(os.path.exists(session_mod._corrupt_marker_path()))
        session_mod._save([])
        self.assertFalse(os.path.exists(session_mod._corrupt_marker_path()))
        self.assertEqual(session_mod.list_registered(), [])


class TestFileMutexDeadline(HomeBase):
    """② 跨进程互斥锁必须有等待期限（POSIX 分支改前是永久阻塞）。"""

    def test_posix_branch_uses_non_blocking_lock_with_deadline(self):
        src = inspect.getsource(session_mod._file_mutex)
        self.assertIn("fcntl.LOCK_EX | fcntl.LOCK_NB", src)
        self.assertIn("FILE_MUTEX_TIMEOUT_SEC", src)
        self.assertNotIn("fcntl.flock(f.fileno(), fcntl.LOCK_EX)", src)

    def test_registry_and_lockfile_guards_use_distinct_files(self):
        """两把互斥锁必须是不同文件，否则同进程嵌套会自锁到超时。"""
        reg = inspect.getsource(session_mod._registry_lock)
        guard = inspect.getsource(session_mod._lockfile_guard)
        self.assertIn("sessions.registry.lock", reg)
        self.assertIn("sessions.lockfiles.lock", guard)

    def test_contended_mutex_times_out_instead_of_hanging(self):
        home = os.environ["MATLAB_CLI_HOME"]
        ready = os.path.join(home, "mutex-ready-%d" % time.time_ns())
        env = dict(os.environ)
        env["PYTHONPATH"] = support.REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        code = "\n".join([
            "import time",
            "from matlab_cli import session",
            "with session._file_mutex('test.mutex', '测试锁'):",
            "    open(%r, 'w').close()" % ready,
            "    time.sleep(60)",
        ])
        proc = subprocess.Popen([sys.executable, "-c", code], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 30
            while not os.path.exists(ready) and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(os.path.exists(ready), "持锁子进程没起来")
            started = time.time()
            with mock.patch.object(session_mod, "FILE_MUTEX_TIMEOUT_SEC", 0.3):
                with self.assertRaises(CliError) as ctx:
                    with session_mod._file_mutex("test.mutex", "测试锁"):
                        self.fail("互斥锁被两个进程同时持有了")
            self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
            self.assertLess(time.time() - started, 20, "等待期限没有生效")
        finally:
            proc.kill()
            proc.communicate(timeout=30)


class TestBreakStaleLockAtomicity(HomeBase):
    """③ 破锁/删锁 TOCTOU：判定与删除必须原子，且删除前复核身份。"""

    def test_lock_rewritten_between_liveness_and_remove_is_kept(self):
        path = self._write_lock("MATLAB_RACE", '{"pid": 999999, "at": 0}')
        live = os.getpid()

        def racing_pid_alive(_pid):
            # 判活之后、删除之前：别的进程重建/重写了同名锁（活锁）
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"pid": live, "at": time.time()}))
            return False

        with mock.patch.object(session_mod, "pid_alive", racing_pid_alive):
            self.assertEqual(session_mod._break_stale_lock_file(path), "held")
        self.assertTrue(os.path.exists(path), "别人的活锁被误删了")
        with open(path, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["pid"], live)

    def test_dead_lock_is_removed(self):
        path = self._write_lock("MATLAB_DEAD", '{"pid": 999999, "at": 0}')
        self.assertEqual(session_mod._break_stale_lock_file(path), "removed")
        self.assertFalse(os.path.exists(path))

    def test_missing_lock_reports_gone(self):
        path = session_mod.lock_path("MATLAB_NONE")
        self.assertEqual(session_mod._break_stale_lock_file(path), "gone")

    def test_live_lock_is_held(self):
        path = self._write_lock("MATLAB_LIVE",
                                json.dumps({"pid": os.getpid(), "at": 0}))
        self.assertEqual(session_mod._break_stale_lock_file(path), "held")
        self.assertTrue(os.path.exists(path))

    def test_fresh_unparseable_lock_is_held_then_old_one_broken(self):
        path = self._write_lock("MATLAB_EMPTY", "")
        self.assertEqual(session_mod._break_stale_lock_file(path), "held")
        old = time.time() - session_mod.STALE_LOCK_GRACE_SEC - 5
        os.utime(path, (old, old))
        self.assertEqual(session_mod._break_stale_lock_file(path), "removed")

    def test_every_lock_file_mutation_takes_the_guard(self):
        calls = []
        real = session_mod._lockfile_guard

        @contextmanager
        def spy():
            calls.append("enter")
            with real():
                yield
            calls.append("exit")

        with mock.patch.object(session_mod, "_lockfile_guard", spy):
            lock = session_mod.SessionLock("MATLAB_GUARD", timeout_sec=1)
            lock.acquire()
            lock.release()
            # 破锁路径同样必须在守卫里
            self._write_lock("MATLAB_GUARD2", '{"pid": 999999, "at": 0}')
            session_mod.SessionLock("MATLAB_GUARD2", timeout_sec=1).acquire()
        self.assertGreaterEqual(len(calls), 6, calls)

    def test_release_never_deletes_another_holders_lock(self):
        """我们的锁若已被别处破掉、别人重建了同名锁，release 不许动它。"""
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            lock = session_mod.SessionLock("MATLAB_RELEASE", timeout_sec=1)
            lock.acquire()
            self._write_lock("MATLAB_RELEASE",
                             json.dumps({"pid": other.pid, "at": time.time()}))
            lock.release()
            self.assertTrue(os.path.exists(session_mod.lock_path("MATLAB_RELEASE")),
                            "release 删掉了别人的活锁")
        finally:
            other.kill()
            other.communicate(timeout=30)
            path = session_mod.lock_path("MATLAB_RELEASE")
            if os.path.exists(path):
                os.remove(path)


class TestHealLockSweep(HomeBase):
    def test_heal_breaks_stale_locks_and_keeps_live_ones(self):
        session_mod._save([])
        stale = self._write_lock("MATLAB_STALE", '{"pid": 999999, "at": 0}')
        live = self._write_lock("MATLAB_ALIVE",
                                json.dumps({"pid": os.getpid(), "at": 0}))
        report = session_mod.heal()
        self.assertIn("lock-MATLAB_STALE.lock", report["locks_broken"])
        self.assertNotIn("lock-MATLAB_ALIVE.lock", report["locks_broken"])
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(live))
        os.remove(live)

    def test_heal_uses_the_atomic_break_helper(self):
        src = inspect.getsource(session_mod.heal)
        self.assertIn("_break_stale_lock_file", src)
        self.assertNotIn("os.remove(os.path.join(state_dir(), nm))", src)


class TestDaemonQueueTimeoutZero(HomeBase):
    """⑦ `--queue-timeout 0` 只能"不等就失败"，绝不能触发破坏性自愈。"""

    def _backend(self, queue_timeout):
        from matlab_cli.backends.daemon import DaemonBackend
        return DaemonBackend(endpoint={"host": "127.0.0.1", "port": 9},
                             queue_timeout=queue_timeout)

    def test_explicit_zero_is_not_silently_turned_into_thirty(self):
        self.assertEqual(self._backend(0).queue_timeout, 0.0)
        self.assertEqual(self._backend(None).queue_timeout, 30.0)

    def test_connect_never_uses_a_non_positive_timeout(self):
        import socket as socket_mod
        from matlab_cli.backends import daemon as daemon_mod
        seen = []

        def fake_connect(addr, timeout=None):
            seen.append(timeout)
            raise socket_mod.timeout("timed out")

        with mock.patch.object(daemon_mod.socket, "create_connection",
                               side_effect=fake_connect):
            with self.assertRaises(CliError) as ctx:
                self._backend(0).execute("run", "add_numbers", {"a": 1})
        self.assertEqual(seen, [daemon_mod.MIN_CONNECT_TIMEOUT_SEC])
        # 连接超时是**排队**问题：不是"端点没了"⇒ 不许 retry_safe（那会自愈重建）
        self.assertEqual(ctx.exception.code, "SESSION_QUEUE_TIMEOUT")
        self.assertEqual(ctx.exception.exit_code, 6)
        self.assertFalse(ctx.exception.retry_safe)

    def test_refused_connection_is_still_retry_safe(self):
        import socket as socket_mod
        from matlab_cli.backends import daemon as daemon_mod
        with mock.patch.object(daemon_mod.socket, "create_connection",
                               side_effect=ConnectionRefusedError("refused")):
            with self.assertRaises(CliError) as ctx:
                self._backend(0).execute("run", "add_numbers", {"a": 1})
        self.assertEqual(ctx.exception.code, "BACKEND_UNAVAILABLE")
        self.assertTrue(ctx.exception.retry_safe)

    def test_negative_queue_timeout_is_a_usage_error(self):
        from matlab_cli import core as core_mod
        with self.assertRaises(CliError) as ctx:
            core_mod.Ctx(dict(core_mod.DEFAULT_OPTIONS, queue_timeout=-1))
        self.assertEqual(ctx.exception.code, "USAGE_BAD_ARGUMENT")
        self.assertEqual(ctx.exception.exit_code, 2)


class _AsciiOnlyStream(io.StringIO):
    """模拟 cp936 交互终端：非 ASCII 一律 UnicodeEncodeError。"""

    def write(self, s):
        if any(ord(ch) > 127 for ch in s):
            raise UnicodeEncodeError("cp936", s, 0, 1, "终端代码页装不下")
        return io.StringIO.write(self, s)


class _BrokenStream(io.StringIO):
    """模拟已断开的管道 / 已关闭的句柄。"""

    def write(self, s):
        raise BrokenPipeError("管道已断")


class TestCliEnvelopeIsNeverLost(unittest.TestCase):
    """⑧ 兜底路径自身不能成为"丢信封"的原因。"""

    ARGV = ["run", "add_numbers", "--args", '{"a":1,"b":2}',
            "--cap-dir", support.CAP_DIR, "--backend", "fake"]

    def _run(self, argv, exc):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(core, "dispatch", side_effect=exc):
            with mock.patch.object(sys, "stdout", out), \
                    mock.patch.object(sys, "stderr", err):
                code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_keyboard_interrupt_still_emits_a_decidable_envelope(self):
        code, out, _err = self._run(self.ARGV, KeyboardInterrupt())
        self.assertEqual(code, 6)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "TIMEOUT")
        self.assertTrue(payload["error"]["detail"]["interrupted"])

    def test_envelope_survives_a_terminal_that_cannot_encode_chinese(self):
        out, err = _AsciiOnlyStream(), io.StringIO()
        with mock.patch.object(core, "dispatch",
                               side_effect=RuntimeError("模拟未预期异常")):
            with mock.patch.object(sys, "stdout", out), \
                    mock.patch.object(sys, "stderr", err):
                code = cli.main(list(self.ARGV))
        self.assertEqual(code, 5)
        text = out.getvalue()
        self.assertTrue(text.isascii(), "cp936 终端上必须退到纯 ASCII 转义")
        payload = json.loads(text)
        self.assertEqual(payload["error"]["code"], "INTERNAL_ERROR")
        self.assertIn("模拟未预期异常", payload["error"]["message"])

    def test_envelope_falls_back_to_stderr_when_stdout_is_broken(self):
        out, err = _BrokenStream(), io.StringIO()
        with mock.patch.object(core, "dispatch",
                               side_effect=RuntimeError("模拟未预期异常")):
            with mock.patch.object(sys, "stdout", out), \
                    mock.patch.object(sys, "stderr", err):
                code = cli.main(list(self.ARGV))
        self.assertEqual(code, 5)
        self.assertEqual(out.getvalue(), "")
        payload = json.loads(err.getvalue())
        self.assertEqual(payload["error"]["code"], "INTERNAL_ERROR")

    def test_text_mode_falls_back_to_the_json_envelope(self):
        out, err = _BrokenStream(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            code = cli.main(["--help", "--text"])
        self.assertEqual(code, 0)
        payload = json.loads(err.getvalue())
        self.assertEqual(payload["type"], "help")

    def test_emit_never_raises_even_when_both_streams_are_broken(self):
        out, err = _BrokenStream(), _BrokenStream()
        with mock.patch.object(core, "dispatch",
                               side_effect=RuntimeError("模拟未预期异常")):
            with mock.patch.object(sys, "stdout", out), \
                    mock.patch.object(sys, "stderr", err):
                code = cli.main(list(self.ARGV))
        self.assertEqual(code, 5)


class _TmpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="matlab-cli-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path


class TestTruncatedResultFile(_TmpBase):
    """⑩ 半截 out.json 必须是 RUNTIME_ERROR（退 1），不是 INTERNAL_ERROR（退 5）。"""

    def test_truncated_json_is_a_runtime_error(self):
        path = self._write("out.json", '{"ok": true, "value": [1, 2')
        with self.assertRaises(CliError) as ctx:
            Backend._read_out(path)
        err = ctx.exception
        self.assertEqual(err.code, "RUNTIME_ERROR")
        self.assertEqual(err.exit_code, 1)
        self.assertIn("不完整", err.message)

    def test_missing_and_empty_still_mean_no_result(self):
        self.assertIsNone(Backend._read_out(os.path.join(self.tmp, "nope.json")))
        self.assertIsNone(Backend._read_out(self._write("empty.json", "   \n")))

    def test_runmat_override_stays_tolerant(self):
        path = self._write("out.json", '{"ok": true, "value": [1, 2')
        self.assertIsNone(RunMatBackend._read_out(path))


class TestBatchKillsTheWholeTree(_TmpBase):
    """⑫ 超时不能只杀启动器（真正的 MATLAB 是它的子进程）。"""

    def _backend(self):
        be = BatchBackend(matlab_exe=os.path.join(self.tmp, "matlab.exe"))
        be._paths = lambda: (self.tmp,
                             os.path.join(self.tmp, "args.json"),
                             os.path.join(self.tmp, "out.json"))
        return be

    def test_timeout_kills_the_process_tree(self):
        from matlab_cli.backends import batch as batch_mod
        be = self._backend()
        killed = []

        class _Proc(object):
            pid = 4242
            returncode = None

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired("matlab", timeout or 0)

        with mock.patch.object(batch_mod, "popen_isolated",
                               return_value=_Proc()), \
                mock.patch.object(batch_mod, "kill_tree",
                                  side_effect=lambda p: killed.append(p)):
            with self.assertRaises(CliError) as ctx:
                be.execute("run", "add_numbers", {"a": 1})
        self.assertEqual(ctx.exception.code, "TIMEOUT")
        self.assertEqual(len(killed), 1)

    def test_batch_never_calls_subprocess_run(self):
        """`subprocess.run(timeout=)` 只杀直接子进程 ⇒ 代码里不许再有。"""
        import ast
        from matlab_cli.backends import batch as batch_mod
        tree = ast.parse(inspect.getsource(batch_mod))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "run"
                 and isinstance(n.func.value, ast.Name)
                 and n.func.value.id == "subprocess"]
        self.assertEqual(calls, [])
        self.assertIn("popen_isolated(", inspect.getsource(batch_mod))

    def test_kill_tree_uses_taskkill_on_windows(self):
        class _Proc(object):
            pid = 4242

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        calls = []
        with mock.patch("subprocess.run",
                        side_effect=lambda *a, **kw: calls.append(a[0])):
            kill_tree(_Proc())
        if os.name == "nt":
            self.assertEqual(calls[0][:4], ["taskkill", "/PID", "4242", "/T"])

    def test_corrupt_info_file_does_not_break_a_good_call(self):
        be = self._backend()

        def fake_run(exe, cmd, timeout, what, detail=None):
            self._write("info.json", "{ 半截")
            self._write("out.json", '{"ok": true, "value": 3}')
            return 0, b"", b""

        with mock.patch.object(BatchBackend, "_run_batch", staticmethod(fake_run)):
            out = be.execute("run", "add_numbers", {"a": 1, "b": 2})
        self.assertTrue(out["ok"])
        self.assertIsNone(be._info)

    def test_corrupt_out_file_is_a_runtime_error(self):
        be = self._backend()

        def fake_run(exe, cmd, timeout, what, detail=None):
            self._write("info.json", '{"ok": true}')
            self._write("out.json", "{ 半截")
            return 0, b"", b""

        with mock.patch.object(BatchBackend, "_run_batch", staticmethod(fake_run)):
            with self.assertRaises(CliError) as ctx:
                be.execute("run", "add_numbers", {"a": 1})
        self.assertEqual(ctx.exception.code, "RUNTIME_ERROR")
        self.assertEqual(ctx.exception.exit_code, 1)


class TestEngineSoftTimeoutKeepsTmpdir(_TmpBase):
    """⑪ 软超时后 MATLAB 可能还在写 ⇒ 那一刻绝不能 rmtree。"""

    def _backend(self):
        be = EngineBackend()
        be.start = lambda: None
        be._paths = lambda: (self.tmp,
                             os.path.join(self.tmp, "args.json"),
                             os.path.join(self.tmp, "out.json"))
        return be

    def test_soft_timeout_leaves_the_directory_alone(self):
        be = self._backend()
        with mock.patch.object(be, "_feval",
                               side_effect=CliError("TIMEOUT", "超时")):
            with self.assertRaises(CliError) as ctx:
                be.execute("run", "add_numbers", {"a": 1})
        err = ctx.exception
        self.assertEqual(err.code, "TIMEOUT")
        self.assertEqual(err.detail["tmpdir"], self.tmp)
        self.assertTrue(os.path.isdir(self.tmp), "软超时后目录被删了")
        self.assertEqual(be._deferred_tmpdirs, [self.tmp])

    def test_normal_call_still_removes_the_directory(self):
        be = self._backend()

        def fake_feval(fn, *args, **kw):
            self._write("out.json", '{"ok": true, "value": 3}')
            return None

        with mock.patch.object(be, "_feval", side_effect=fake_feval):
            out = be.execute("run", "add_numbers", {"a": 1})
        self.assertTrue(out["ok"])
        self.assertFalse(os.path.isdir(self.tmp))
        self.assertEqual(be._deferred_tmpdirs, [])

    def test_deferred_dirs_are_recycled_only_when_old_enough(self):
        from matlab_cli.backends import engine as engine_mod
        be = self._backend()
        old = os.path.join(self.tmp, "old")
        os.makedirs(old)
        stale = time.time() - engine_mod.DEFERRED_TMPDIR_GRACE_SEC - 60
        os.utime(old, (stale, stale))
        be._deferred_tmpdirs = [old, self.tmp]
        be._gc_deferred_tmpdirs()
        self.assertFalse(os.path.isdir(old))
        self.assertEqual(be._deferred_tmpdirs, [self.tmp])

    def test_exit_hook_reclaims_the_dir_of_a_self_started_engine(self):
        """一次性进程没有"下一次调用" ⇒ 退出钩子必须把软超时留下的目录收掉。

        改前只靠下一次 `execute()` 里的 `_gc_deferred_tmpdirs` 回收：daemon 常驻
        进程等得到，`--backend engine` 的一次性 CLI 进程等不到 ⇒ 每次软超时都在
        TEMP 永久留一个 `matlab-cli-*` 目录（跑一遍单测也会多一个）。
        """
        be = self._backend()
        with mock.patch.object(be, "_feval",
                               side_effect=CliError("TIMEOUT", "超时")):
            with self.assertRaises(CliError):
                be.execute("run", "add_numbers", {"a": 1})
        self.assertTrue(os.path.isdir(self.tmp), "软超时那一刻不该删")
        self.assertEqual(be._deferred_tmpdirs, [self.tmp])
        # 退出钩子是**注册过的**（不是只挂在方法上等人来调）
        with mock.patch("atexit.register") as reg:
            probe = self._backend()
        reg.assert_called_once_with(probe._cleanup_deferred_at_exit)
        be._cleanup_deferred_at_exit()
        self.assertFalse(os.path.isdir(self.tmp), "退出后目录还留着")
        self.assertEqual(be._deferred_tmpdirs, [])

    def test_attached_engine_keeps_a_fresh_dir_at_exit(self):
        """附着在共享会话上：进程退了 MATLAB 还可能在写 ⇒ 仍只清超过宽限期的。"""
        from matlab_cli.backends import engine as engine_mod
        be = self._backend()
        be.attached = True
        old = os.path.join(self.tmp, "old")
        fresh = os.path.join(self.tmp, "fresh")
        os.makedirs(old)
        os.makedirs(fresh)
        stale = time.time() - engine_mod.DEFERRED_TMPDIR_GRACE_SEC - 60
        os.utime(old, (stale, stale))
        be._deferred_tmpdirs = [old, fresh]
        be._cleanup_deferred_at_exit()
        self.assertFalse(os.path.isdir(old))
        self.assertTrue(os.path.isdir(fresh))
        self.assertEqual(be._deferred_tmpdirs, [fresh])


if __name__ == "__main__":
    unittest.main()

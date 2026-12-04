# -*- coding: utf-8 -*-
"""会话机制测试：命名 / 空闲回收 / 并发上限 / 崩溃自愈 / pid 登记与 gc /
许可排队锁。"""

import os
import subprocess
import sys
import time
import unittest

from matlab_cli import session as session_mod
from matlab_cli.errors import CliError

from . import support


class SessionTestBase(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        os.environ["MATLAB_CLI_HOME"] = support.test_home()
        session_mod._save([])


class TestRegistry(SessionTestBase):
    def _run_registry_workers(self, worker_codes):
        """同步放行一组独立 Python 进程，真实竞争同一登记表。"""
        home = os.environ["MATLAB_CLI_HOME"]
        gate = os.path.join(home, "registry-test-gate-%d" % time.time_ns())
        env = dict(os.environ)
        env["PYTHONPATH"] = support.REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        procs = []
        ready_paths = []
        try:
            for i, body in enumerate(worker_codes):
                ready = os.path.join(home, "registry-test-ready-%d-%d"
                                     % (time.time_ns(), i))
                ready_paths.append(ready)
                code = os.linesep.join([
                    "import os, time",
                    "from matlab_cli import session",
                    "open(%r, 'w').close()" % ready,
                    "while not os.path.exists(%r): time.sleep(0.005)" % gate,
                    body,
                ])
                procs.append(subprocess.Popen(
                    [sys.executable, "-c", code], env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            deadline = time.time() + 20
            while True:
                ready_count = sum(1 for path in ready_paths if os.path.exists(path))
                if ready_count == len(procs) or time.time() >= deadline:
                    break
                time.sleep(0.01)
            self.assertLess(time.time(), deadline, "worker 未在 20 秒内就绪")
            open(gate, "w").close()
            outputs = []
            for p in procs:
                out, err = p.communicate(timeout=60)
                self.assertEqual(p.returncode, 0,
                                 (out + err).decode("utf-8", errors="replace"))
                outputs.append((out + err).decode("utf-8", errors="replace"))
            return outputs
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.communicate(timeout=10)
            for p in procs:
                for stream in (p.stdout, p.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()
            if os.path.exists(gate):
                os.remove(gate)

    def test_concurrent_process_registration_keeps_all_updates(self):
        workers = 12
        per_worker = 40
        codes = [
            "for j in range(%d): session.register('R-%d-%%d' %% j)"
            % (per_worker, i)
            for i in range(workers)
        ]
        self._run_registry_workers(codes)
        items = session_mod.list_registered()
        self.assertEqual(len(items), workers * per_worker)
        self.assertEqual(len({i["session"] for i in items}), workers * per_worker)

    def test_concurrent_setters_preserve_all_fields(self):
        session_mod.register("MATLAB_BASE", matlab_pid=1, holder_pid=2)
        bodies = [
            "session.set_ready('MATLAB_BASE')",
            "session.touch('MATLAB_BASE')",
            "session.set_daemon_endpoint('MATLAB_BASE', {'port': 55555})",
            "session.set_cap_fingerprint('MATLAB_BASE', 'cap-fp')",
            "session.set_driver_fingerprint('MATLAB_BASE', 'driver-fp')",
            "session.set_cached_matlab_info('MATLAB_BASE', {'version': 'R2026b'})",
            "session.set_exit_after_call('MATLAB_BASE', True)",
            "session.set_stop_servicehost('MATLAB_BASE', True)",
            "session.set_servicehost_baseline('MATLAB_BASE', ['old.log'])",
        ]
        self._run_registry_workers(bodies)
        entry = session_mod.list_registered()[0]
        self.assertTrue(entry["ready"])
        self.assertIn("last_used_at", entry)
        self.assertEqual(entry["daemon_endpoint"]["port"], 55555)
        self.assertEqual(entry["cap_fingerprint"], "cap-fp")
        self.assertEqual(entry["driver_fingerprint"], "driver-fp")
        self.assertEqual(entry["matlab_info"]["version"], "R2026b")
        self.assertTrue(entry["exit_after_call"])
        self.assertTrue(entry["stop_servicehost"])
        self.assertEqual(entry["servicehost_baseline"], ["old.log"])

    def test_register_and_list(self):
        session_mod.register("MATLAB_1", matlab_pid=111, holder_pid=222,
                             alias="default")
        items = session_mod.list_registered()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["session"], "MATLAB_1")
        self.assertEqual(items[0]["matlab_pid"], 111)
        self.assertEqual(items[0]["holder_pid"], 222)

    def test_unregister(self):
        session_mod.register("MATLAB_1", matlab_pid=111, holder_pid=222)
        session_mod.unregister("MATLAB_1")
        self.assertEqual(session_mod.list_registered(), [])

    def test_touch_refreshes_last_used(self):
        session_mod.register("MATLAB_1", matlab_pid=111, holder_pid=222,
                             idle_timeout_sec=100)
        entry = session_mod.list_registered()[0]
        entry["last_used_at"] = time.time() - 50
        session_mod._save([entry])
        self.assertGreaterEqual(session_mod.idle_seconds(
            session_mod.list_registered()[0]), 49)
        session_mod.touch("MATLAB_1")
        self.assertLess(session_mod.idle_seconds(
            session_mod.list_registered()[0]), 5)

    def test_idle_remaining(self):
        session_mod.register("MATLAB_1", matlab_pid=111, holder_pid=222,
                             idle_timeout_sec=100)
        entry = session_mod.list_registered()[0]
        entry["last_used_at"] = time.time() - 30
        session_mod._save([entry])
        entry = session_mod.list_registered()[0]
        self.assertAlmostEqual(session_mod.idle_remaining(entry), 70, delta=3)


class TestConcurrencyLimit(SessionTestBase):
    def test_limit_exceeded_raises_with_code(self):
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2)
        with self.assertRaises(CliError) as ctx:
            session_mod.check_session_limit(1)
        self.assertEqual(ctx.exception.code, "SESSION_LIMIT_EXCEEDED")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_within_limit_is_ok(self):
        """上限=1：0 个会话时可以起；已有 1 个时**不能再起**（并发上限）。"""
        session_mod.check_session_limit(1)
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2)
        with self.assertRaises(CliError):
            session_mod.check_session_limit(1)

    def test_limit_is_configurable(self):
        session_mod.register("MATLAB_1", matlab_pid=1, holder_pid=2)
        session_mod.check_session_limit(2)


class TestQueueLock(SessionTestBase):
    def test_acquire_and_release(self):
        lock = session_mod.SessionLock("MATLAB_1", timeout_sec=1)
        lock.acquire()
        self.assertTrue(lock.acquired)
        self.assertTrue(os.path.exists(session_mod.lock_path("MATLAB_1")))
        lock.release()
        self.assertFalse(os.path.exists(session_mod.lock_path("MATLAB_1")))

    def test_queue_timeout_is_decidable_error(self):
        """第二个实例排队超时要给**可判定错误**（不是无限等）。"""
        first = session_mod.SessionLock("MATLAB_1", timeout_sec=1)
        first.acquire()
        try:
            second = session_mod.SessionLock("MATLAB_1", timeout_sec=0.4)
            with self.assertRaises(CliError) as ctx:
                second.acquire()
            self.assertEqual(ctx.exception.code, "SESSION_QUEUE_TIMEOUT")
            self.assertEqual(ctx.exception.exit_code, 6)
            self.assertIn("session", ctx.exception.detail)
        finally:
            first.release()

    def test_stale_lock_from_dead_process_is_broken(self):
        """崩溃后自愈：死进程留下的锁不能永久占住会话。"""
        path = session_mod.lock_path("MATLAB_1")
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"pid": 999999, "at": 0}')
        lock = session_mod.SessionLock("MATLAB_1", timeout_sec=2)
        lock.acquire()
        self.assertTrue(lock.acquired)
        lock.release()


class TestCrashHealing(SessionTestBase):
    def test_orphan_matlab_is_reaped_when_holder_died(self):
        """holder 没了但 MATLAB 还活着 -> MATLAB 成孤儿 -> 必须回收。"""
        import subprocess
        import sys
        from unittest import mock

        from matlab_cli import procstat
        dummy = subprocess.Popen([sys.executable, "-c",
                                   "import time; time.sleep(30)"])
        try:
            session_mod.register("MATLAB_1", matlab_pid=dummy.pid,
                                 holder_pid=999999)
            # 真进程是 python.exe，heal 杀之前要核对镜像名（防 pid 复用误杀），
            # 这里显式声明它就是 MATLAB，才能验证"孤儿照常回收"。
            with mock.patch.object(procstat, "pid_image",
                                   return_value="matlab.exe"):
                report = session_mod.heal()
            self.assertIn(dummy.pid, report["reaped"])
            self.assertFalse(session_mod.pid_alive(dummy.pid))
        finally:
            if dummy.poll() is None:
                dummy.kill()
            dummy.wait(timeout=10)

    def test_foreign_image_is_never_killed_by_heal(self):
        """pid 被系统回收复用后指向别的程序 -> heal **必须拒绝杀**。

        这条护栏是 #9 的核心：宁可漏杀一个残留 MATLAB（占许可），也绝不
        误杀一个毫不相干的进程。镜像核对不上（或查不到）都算"不是我们的"。
        """
        import subprocess
        import sys
        dummy = subprocess.Popen([sys.executable, "-c",
                                   "import time; time.sleep(30)"])
        try:
            session_mod.register("MATLAB_1", matlab_pid=dummy.pid,
                                 holder_pid=999999)
            report = session_mod.heal()
            self.assertNotIn(dummy.pid, report["reaped"])
            self.assertTrue(session_mod.pid_alive(dummy.pid))
        finally:
            if dummy.poll() is None:
                dummy.kill()
            dummy.wait(timeout=10)

    def test_dead_session_entries_are_dropped(self):
        session_mod.register("MATLAB_1", matlab_pid=999998, holder_pid=999997)
        session_mod.heal()
        self.assertEqual(session_mod.list_registered(), [])

    def test_gc_reports_foreign_orphans_without_killing(self):
        report = session_mod.gc()
        self.assertIn("alive_orphans_not_ours", report)
        self.assertIn("reaped", report)


class TestSessionCommand(SessionTestBase):
    def test_session_list_envelope(self):
        code, payload, _ = support.cli_json(["session", "list"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["type"], "session-list")
        self.assertIn("sessions", payload["output"])

    def test_session_status_without_session_is_error(self):
        code, payload, _ = support.cli_json(["session", "status"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "SESSION_UNAVAILABLE")

    def test_session_gc_envelope(self):
        code, payload, _ = support.cli_json(["session", "gc"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["type"], "session-gc")

    def test_session_bad_action_is_usage_error(self):
        code, payload, _ = support.cli_json(["session", "nope"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_session_stop_unknown_name_is_error(self):
        """`session stop --name <不存在的名字>` 必须**显式报错**——
        绝不"返回 ok 却什么也没停"（实测踩过：静默空转，MATLAB 与 holder 都还在）。
        """
        code, payload, _ = support.cli_json(["session", "stop", "--name", "nope"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "SESSION_UNAVAILABLE")

    def test_session_stop_by_alias_unregisters(self):
        """`--name` 也能给**别名**（默认 `default`）⇒ 真的停掉并注销。"""
        session_mod.register("MATLAB_999999", matlab_pid=999999,
                             holder_pid=999998, alias="default")
        code, payload, _ = support.cli_json(["session", "stop", "--name", "default"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["session"], "MATLAB_999999")
        self.assertEqual(session_mod.list_registered(), [])


if __name__ == "__main__":
    unittest.main()

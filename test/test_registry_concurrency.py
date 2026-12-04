# -*- coding: utf-8 -*-
"""Windows 登记表：真实原始读句柄竞争 + 替换重试边界。"""

import errno
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from matlab_cli import session as session_mod
from matlab_cli.errors import CliError

from . import support
from . import test_session

SessionTestBase = test_session.SessionTestBase


class TestRegistryReplace(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        self.home = tempfile.mkdtemp(prefix="matlab-cli-registry-")
        os.environ["MATLAB_CLI_HOME"] = self.home

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home
        for name in os.listdir(self.home):
            os.remove(os.path.join(self.home, name))
        os.rmdir(self.home)

    def test_each_save_uses_unique_temporary_name(self):
        names = []
        real_create = tempfile.NamedTemporaryFile

        def record(*args, **kwargs):
            f = real_create(*args, **kwargs)
            names.append(f.name)
            return f

        # session 现在就地导入 tempfile（启动省 ~12 ms），所以打桩打 stdlib 模块本身。
        with mock.patch.object(tempfile, "NamedTemporaryFile",
                               side_effect=record):
            session_mod._save([{"session": "A"}])
            session_mod._save([{"session": "B"}])
        self.assertEqual(len(names), 2)
        self.assertNotEqual(names[0], names[1])
        for name in names:
            self.assertEqual(os.path.dirname(name), self.home)
            self.assertTrue(os.path.basename(name).startswith(
                "sessions.json.%d." % os.getpid()))
            self.assertTrue(name.endswith(".tmp"))
            self.assertFalse(os.path.exists(name))
        self.assertEqual(session_mod._load_unlocked(), [{"session": "B"}])

    def test_permission_error_retries_and_succeeds(self):
        real_replace = os.replace
        failures = []

        def flaky(src, dst):
            if len(failures) < 2:
                failures.append((src, dst))
                raise PermissionError(errno.EACCES, "reader holds handle", src, dst)
            return real_replace(src, dst)

        with mock.patch.object(session_mod.os, "replace", side_effect=flaky), \
                mock.patch.object(session_mod.time, "sleep") as sleep:
            session_mod._save([{"session": "A"}])
        self.assertEqual(len(failures), 2)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(session_mod._load_unlocked(), [{"session": "A"}])
        self.assertEqual([n for n in os.listdir(self.home) if n.endswith(".tmp")], [])

    def test_permission_error_timeout_is_explainable(self):
        original = PermissionError(errno.EACCES, "raw reader handle", "tmp", "dest")
        with mock.patch.object(session_mod, "REGISTRY_REPLACE_RETRY_SEC", 0.03), \
                mock.patch.object(session_mod.os, "replace",
                                  side_effect=original) as replace:
            with self.assertRaises(CliError) as ctx:
                session_mod._save([{"session": "A"}])
        exc = ctx.exception
        self.assertEqual(exc.code, "INTERNAL_ERROR")
        self.assertEqual(exc.exit_code, 5)
        self.assertEqual(exc.detail["path"], session_mod.registry_path())
        self.assertGreaterEqual(exc.detail["attempts"], 2)
        self.assertIn("raw reader handle", exc.detail["last_error"])
        self.assertIn("句柄", exc.hint)
        self.assertIs(exc.__cause__, original)
        self.assertGreater(replace.call_count, 1)
        self.assertEqual([n for n in os.listdir(self.home) if n.endswith(".tmp")], [])

    def test_non_permission_replace_error_is_not_retried(self):
        original = OSError(errno.ENOSPC, "disk full")
        with mock.patch.object(session_mod.os, "replace",
                               side_effect=original) as replace:
            with self.assertRaises(OSError) as ctx:
                session_mod._save([])
        self.assertIs(ctx.exception, original)
        self.assertEqual(replace.call_count, 1)
        self.assertEqual([n for n in os.listdir(self.home) if n.endswith(".tmp")], [])

    def test_missing_registry_is_empty(self):
        self.assertEqual(session_mod._load_unlocked(), [])

    def test_load_permission_error_is_not_silently_empty(self):
        original = PermissionError(errno.EACCES, "raw reader handle")
        with mock.patch("builtins.open", side_effect=original):
            with self.assertRaises(CliError) as ctx:
                session_mod._load_unlocked()
        self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
        self.assertEqual(ctx.exception.detail["path"], session_mod.registry_path())
        self.assertIn("raw reader handle", ctx.exception.detail["last_error"])
        self.assertIs(ctx.exception.__cause__, original)

    def test_load_other_oserror_is_not_silently_empty(self):
        original = OSError(errno.EIO, "device error")
        with mock.patch("builtins.open", side_effect=original):
            with self.assertRaises(CliError) as ctx:
                session_mod._load_unlocked()
        self.assertEqual(ctx.exception.code, "INTERNAL_ERROR")
        self.assertIn("device error", ctx.exception.detail["last_error"])

    def test_load_and_update_do_not_deadlock(self):
        session_mod.register("MATLAB_LOCK")
        self.assertEqual(session_mod.list_registered()[0]["session"], "MATLAB_LOCK")
        session_mod.touch("MATLAB_LOCK")
        self.assertEqual(len(session_mod.list_registered()), 1)

    def test_holder_log_tail_is_read_only_and_bounded(self):
        path = os.path.join(self.home, "holder.log")
        text = "前文" + "x" * 5000 + "失败原文"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        before = os.stat(path).st_mtime_ns
        tail = session_mod.holder_log_tail(20)
        self.assertEqual(tail, text[-20:])
        self.assertEqual(session_mod.holder_log_tail(0), "")
        self.assertEqual(os.stat(path).st_mtime_ns, before)
        self.assertTrue(os.path.exists(path))

    def test_holder_log_tail_missing_is_empty(self):
        self.assertEqual(session_mod.holder_log_tail(), "")

    def test_wait_for_exited_holder_includes_log_tail(self):
        with open(os.path.join(self.home, "holder.log"), "w", encoding="utf-8") as f:
            f.write("holder traceback original\n")
        proc = mock.Mock(returncode=7)
        proc.poll.return_value = 7
        with self.assertRaises(CliError) as ctx:
            session_mod.wait_for_new_session(set(), proc, timeout_sec=0.1)
        self.assertEqual(ctx.exception.code, "BACKEND_UNAVAILABLE")
        self.assertIn("返回码 7", ctx.exception.message)
        with open(os.path.join(self.home, "holder.log"), "rb") as f:
            self.assertEqual(ctx.exception.detail["holder_log_tail"],
                             f.read().decode("utf-8"))


@unittest.skipUnless(os.name == "nt", "Windows 原始读句柄竞争")
class TestRawReaderCompetition(SessionTestBase):
    def test_raw_readers_and_registration_writers(self):
        readers = 4
        writers = 4
        per_worker = 25
        stop = os.path.join(os.environ["MATLAB_CLI_HOME"], "raw-readers-stop")
        reader_code = "\n".join([
            "import json, os, time",
            "from matlab_cli import session",
            "count = 0",
            "end = time.time() + 5.0",
            "while time.time() < end:",
            "    try:",
            "        with open(session.registry_path(), 'r', encoding='utf-8') as f:",
            "            json.load(f)",
            "    except PermissionError:",
            "        # 原始读者不参与登记表锁；替换瞬间 open 被拒时稍后重开。",
            "        time.sleep(0.001)",
            "        continue",
            "    count += 1",
            "    time.sleep(0.001)",
            "print(count)",
        ])
        writer_codes = [
            "for j in range(%d): session.register('RAW-%%d-%%d' %% (%d, j))"
            % (per_worker, i)
            for i in range(writers)
        ]
        try:
            outputs = test_session.TestRegistry._run_registry_workers(
                self, [reader_code] * readers + writer_codes)
            read_counts = [int(out.strip()) for out in outputs[:readers]]
            self.assertTrue(all(n > 0 for n in read_counts), read_counts)
            for out in outputs[readers:]:
                self.assertNotIn("WinError 5", out)
                self.assertNotIn("INTERNAL_ERROR", out)
            items = session_mod.list_registered()
            expected = {"RAW-%d-%d" % (i, j)
                        for i in range(writers) for j in range(per_worker)}
            self.assertEqual(len(items), writers * per_worker)
            self.assertEqual({item["session"] for item in items}, expected)
        finally:
            if not os.path.exists(stop):
                open(stop, "w").close()


class TestTouchIsNotDurable(unittest.TestCase):
    """touch() 是每次调用都走的热路径：只刷心跳时间戳，**不落盘**。

    实测 Windows 上 os.fsync 要 6.9 ms/次，而 os.replace 已经保证了并发读者
    不会看到半个文件；掉电后时间戳旧几秒没有任何语义后果。
    结构性变更（登记/注销）仍然必须 fsync。
    """

    def setUp(self):
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        self.home = tempfile.mkdtemp(prefix="matlab-cli-touch-")
        os.environ["MATLAB_CLI_HOME"] = self.home
        session_mod._save([{"session": "A", "last_used_at": 0.0}])

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home
        for name in os.listdir(self.home):
            os.remove(os.path.join(self.home, name))
        os.rmdir(self.home)

    def test_touch_does_not_fsync(self):
        with mock.patch.object(session_mod.os, "fsync") as fsync:
            session_mod.touch("A")
        self.assertEqual(fsync.call_count, 0)
        self.assertGreater(session_mod._load_unlocked()[0]["last_used_at"], 0.0)

    def test_structural_write_still_fsyncs(self):
        with mock.patch.object(session_mod.os, "fsync") as fsync:
            session_mod._save([{"session": "B"}])
        self.assertEqual(fsync.call_count, 1)


if __name__ == "__main__":
    unittest.main()


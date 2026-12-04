# -*- coding: utf-8 -*-
r"""2026-12 全量审核的回归锁：每条修复一个（或一组）用例。

覆盖的修复（编号对应 CHANGELOG 的 [Unreleased]）：

  契约 / 判定
    A1  `session restart` 一半失败 ⇒ ok=false 必带非零退出码与非空 error
    A2  dispatch 先判命令名再构造 Ctx（§2.1 判定优先级）
    A3  handler 不抛异常却返回 ok=false ⇒ 退出码仍由 error.code 推导
    A4  `--help` 列出 CLI 认识的**每一个**选项
    A5  错误码字典的 hint 不再指向不存在的选项
  会话 / 进程
    B1  `state_dir()`：honors MATLAB_CLI_HOME、默认值不再写死 D 盘、不再写探针
    B2  `session stop` 不点名只停登记表里的会话（绝不碰别人的 MATLAB）
    B3  `session restart` 默认后台起（不阻塞）
    B4  `SessionLock`：刚建好还没写 pid 的锁不被当孤儿破掉；老的空锁才破
    B5  `pid_alive()`：活/死判定正确且不起子进程（毫秒内完成 200 次）
    B6  `holder_log_tail()` 在日志刚轮换时回落到 .1
  能力发现 / 类型
    C1  注释里的 `...` 不是续行符（类方法不丢）
    C2  续行符后的说明文字被丢弃；字符串里的 `...` 不是续行
    C3  `_strip_comment` 认得转置运算符与 `''` 转义
    C4  声明类型校验与映射表一致：logical[]/string[] 放行；out-only 类型拦下
  性能
    P1  daemon 收包 O(n)：服务端与客户端都能在合理时间内吃下 MB 级报文
    P2  `ensure_path` 没变就不做 addpath/rehash
    P3  大信封紧凑输出、小信封照旧缩进；入参回显超限给 LARGE_INPUT_ECHO
    P4  `_feval` 带 timeout 时不再吞掉 MATLAB 异常
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from matlab_cli import core, envelope, errors, procstat, session as session_mod
from matlab_cli import discovery, types
from matlab_cli.backends import daemon as daemon_backend
from matlab_cli.backends import engine as engine_backend
from matlab_cli.daemon import RequestServer
from matlab_cli.errors import CliError
from . import support


def _ok(action, **extra):
    return core.ok_envelope(type_="session", provider="matlab-cli",
                            input_={"action": action}, output=dict(extra))


class _HomeBase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        os.environ["MATLAB_CLI_HOME"] = support.test_home()

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home
        super().tearDown()


# ================================================================ 契约 / 判定

class TestRestartVerdict(_HomeBase):
    """A1：restart 的一半失败时，信封与退出码必须同时说"失败"。"""

    def _run(self, stop_ok, start_ok):
        def stop(ctx, opts):
            if stop_ok:
                return _ok("stop", session="MATLAB_1")
            raise CliError("SESSION_UNAVAILABLE", "模拟：没有可停的会话")

        def start(ctx, opts):
            if start_ok:
                return _ok("start", session="MATLAB_2")
            raise CliError("BACKEND_UNAVAILABLE", "模拟：holder 起不来")

        with mock.patch.object(core, "_session_stop", stop), \
                mock.patch.object(core, "_session_start", start):
            return core.dispatch("session", ["restart"], {})

    def test_stop_ok_start_fails_is_not_exit_0(self):
        payload, code = self._run(stop_ok=True, start_ok=False)
        self.assertFalse(payload["ok"])
        self.assertNotEqual(code, 0)
        self.assertEqual(code, errors.ERR_CODES["BACKEND_UNAVAILABLE"]["exit"])
        self.assertEqual(payload["error"]["code"], "BACKEND_UNAVAILABLE")
        self.assertEqual(payload["error"]["message"], "模拟：holder 起不来")

    def test_stop_fails_start_ok_carries_stop_error(self):
        payload, code = self._run(stop_ok=False, start_ok=True)
        self.assertFalse(payload["ok"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "SESSION_UNAVAILABLE")

    def test_both_ok_is_exit_0_with_null_error(self):
        payload, code = self._run(stop_ok=True, start_ok=True)
        self.assertTrue(payload["ok"])
        self.assertEqual(code, 0)
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["output"]["stopped"]["session"], "MATLAB_1")
        self.assertEqual(payload["output"]["started"]["session"], "MATLAB_2")

    def test_restart_defaults_to_detached_start(self):
        """restart 是一次性命令：不带 --hold 时 start 必须后台起，不能阻塞。"""
        seen = {}

        def start(ctx, opts):
            seen["detached"] = bool(opts.get("detached"))
            return _ok("start", session="MATLAB_2")

        with mock.patch.object(core, "_session_stop",
                               lambda ctx, opts: _ok("stop", session="MATLAB_1")), \
                mock.patch.object(core, "_session_start", start), \
                mock.patch.object(core, "_session_start_hold",
                                  lambda *a: self.fail("restart 不该走前台持有")), \
                mock.patch.object(core, "_session_start_detached",
                                  lambda *a: self.fail("start 自己决定走哪条路；这里只验 opts")):
            payload, code = core.dispatch("session", ["restart"], {})
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertIsNone(payload["error"])
        self.assertTrue(seen["detached"], "restart 没有把 detached=True 传给 start")

    def test_explicit_hold_is_respected(self):
        seen = {}

        def start(ctx, opts):
            seen["detached"] = bool(opts.get("detached"))
            return _ok("start", session="MATLAB_2")

        with mock.patch.object(core, "_session_stop",
                               lambda ctx, opts: _ok("stop", session="MATLAB_1")), \
                mock.patch.object(core, "_session_start", start):
            core.dispatch("session", ["restart"], {"hold": True})
        self.assertFalse(seen["detached"])


class TestDispatchOrder(unittest.TestCase):
    """A2：未知命令的判定优先于选项合法性（CONTRACT §2.1）。"""

    def test_unknown_command_wins_over_bad_cap_dir(self):
        payload, code = core.dispatch(
            "no-such-command", [], {"cap_dir": os.path.join(support.REPO_ROOT, "__nope__")})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_COMMAND")

    def test_known_command_still_reports_bad_cap_dir(self):
        payload, code = core.dispatch(
            "list", [], {"cap_dir": os.path.join(support.REPO_ROOT, "__nope__")})
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_unknown_command_wins_over_bad_out_format(self):
        """1.8.0：落盘出口的取值校验同样排在命令名之后。

        `--out-format` 不带 `--out-file` 是选项错；改前 `_validate_out_sink` 排在
        命令名校验**之前** ⇒ `matlab-cli <unknown> --out-format value` 报
        USAGE_BAD_ARGUMENT，USAGE_UNKNOWN_COMMAND 永远发不出来（与上一条同病）。
        """
        payload, code = core.dispatch(
            "no-such-command", [], {"out_format": "value"})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_COMMAND")
        # 已知命令照旧报选项错
        payload, code = core.dispatch("schema", [], {"out_format": "value"})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")


class TestExitCodeIsFunctionOfError(_HomeBase):
    """A3：handler 返回 ok=false 时退出码由 error.code 推导；error 缺失退 5。"""

    def test_missing_error_is_internal(self):
        with mock.patch.dict(core._HANDLERS, {"list": lambda ctx, p, o: {"ok": False, "type": "x"} }):
            payload, code = core.dispatch("list", [], {})
        self.assertEqual(code, 5)

    def test_error_code_decides(self):
        bad = core.err_envelope(CliError("TIMEOUT", "x"))
        bad["type"] = "not-batch"
        with mock.patch.dict(core._HANDLERS, {"list": lambda ctx, p, o: bad}):
            payload, code = core.dispatch("list", [], {})
        self.assertEqual(code, 6)


class TestHelpAndHints(unittest.TestCase):
    """A4 / A5"""

    def test_help_lists_every_option_the_cli_accepts(self):
        import matlab_cli.cli as cli
        listed = {k.replace("-", "_") for k in core.GLOBAL_OPTIONS}
        missing = sorted(set(cli._ALL_OPTIONS) - listed)
        self.assertEqual(missing, [], "--help 漏了：%s" % ", ".join(missing))
        for must in ("expr", "set", "capture_workspace", "args_file", "human",
                     "version", "detached"):
            self.assertIn(must, listed)

    def test_every_help_entry_is_a_real_option(self):
        import matlab_cli.cli as cli
        bogus = sorted({k.replace("-", "_") for k in core.GLOBAL_OPTIONS} - set(cli._ALL_OPTIONS))
        self.assertEqual(bogus, [])

    def test_hints_do_not_point_at_nonexistent_options(self):
        hint = errors.ERR_CODES["INPUT_TYPE_UNSUPPORTED"]["hint"]
        self.assertIn("schema --what type-mapping", hint)
        self.assertNotIn("schema --type-mapping", hint)
        # hint 里提到的每个选项都得是 CLI 认识的（中文 hint 不按空格分词，用正则抽）
        import re
        import matlab_cli.cli as cli
        for code, row in errors.ERR_CODES.items():
            for opt in re.findall(r"--([a-z][a-z0-9-]*)", row["hint"]):
                self.assertIn(opt.replace("-", "_"), cli._ALL_OPTIONS,
                              "%s 的 hint 提到不存在的选项 --%s" % (code, opt))


# ================================================================ 会话 / 进程

class TestStateDir(_HomeBase):
    """B1"""

    def test_home_env_wins(self):
        self.assertEqual(os.path.abspath(session_mod.state_dir()),
                         os.path.abspath(support.test_home()))

    def test_default_is_platform_dir_not_hardcoded_drive(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MATLAB_CLI_HOME", None)
            session_mod._STATE_DIR_CACHE.clear()
            try:
                d = session_mod.state_dir()
            finally:
                session_mod._STATE_DIR_CACHE.clear()
        self.assertEqual(d, session_mod.default_state_dir())
        self.assertFalse("D:" + os.sep + "dev" in d, d)
        self.assertIn("matlab-cli", d)

    def test_no_probe_file_is_written(self):
        session_mod.state_dir()
        session_mod.registry_path()
        self.assertFalse(os.path.exists(os.path.join(support.test_home(), ".probe")))

    def test_default_dir_is_not_created_by_a_read(self):
        """纯解析不创建目录（以前 state_dir() 自己 makedirs）。"""
        target = os.path.join(support.test_home(), "not-yet")
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": target}):
            self.assertEqual(session_mod.state_dir(), os.path.abspath(target))
        self.assertFalse(os.path.exists(target))


class TestSessionStopOnlyTouchesRegistered(_HomeBase):
    """B2：不点名的 stop 绝不碰未登记的共享会话。"""

    def test_foreign_sessions_are_left_alone(self):
        killed = []
        with mock.patch.object(core, "_shared_sessions", lambda: ["MATLAB_777"]), \
                mock.patch.object(session_mod, "list_registered", lambda: []), \
                mock.patch.object(session_mod, "kill_pid", lambda pid: killed.append(pid)), \
                mock.patch.object(core, "make_backend", side_effect=AssertionError("不该起后端")):
            payload, code = core.dispatch("session", ["stop"], {})
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "SESSION_UNAVAILABLE")
        self.assertEqual(payload["error"]["detail"]["shared_not_ours"], ["MATLAB_777"])
        self.assertEqual(killed, [])

    def test_picks_most_recently_used_registered(self):
        now = time.time()
        entries = [{"session": "MATLAB_1", "alias": "default", "last_used_at": now - 50,
                    "matlab_pid": 900001, "holder_pid": 900002},
                   {"session": "MATLAB_2", "alias": "two", "last_used_at": now - 1,
                    "matlab_pid": 900003, "holder_pid": 900004}]
        stopped = []
        with mock.patch.object(session_mod, "list_registered", lambda: [dict(e) for e in entries]), \
                mock.patch.object(core, "_entry_of",
                                  lambda n: next((dict(e) for e in entries if e["session"] == n), None)), \
                mock.patch.object(core, "_shared_sessions", lambda: ["MATLAB_2"]), \
                mock.patch.object(session_mod, "pid_alive", lambda pid: False), \
                mock.patch.object(session_mod, "unregister",
                                  lambda n: stopped.append(n)), \
                mock.patch.object(core, "make_backend", side_effect=AssertionError("不该起后端")):
            payload, code = core.dispatch("session", ["stop"], {})
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["session"], "MATLAB_2")
        self.assertEqual(stopped, ["MATLAB_2"])


class TestStaleLockGrace(_HomeBase):
    """B4"""

    def test_fresh_empty_lock_is_not_broken(self):
        path = session_mod.lock_path("MATLAB_1")
        with open(path, "w", encoding="utf-8") as f:
            f.write("")                      # 另一进程刚 O_EXCL 建好、还没写 pid
        lock = session_mod.SessionLock("MATLAB_1", timeout_sec=0.3)
        try:
            with self.assertRaises(CliError) as ctx:
                lock.acquire()
            self.assertEqual(ctx.exception.code, "SESSION_QUEUE_TIMEOUT")
            self.assertTrue(os.path.exists(path), "活进程的锁被误删了")
        finally:
            lock.release()
            if os.path.exists(path):
                os.remove(path)

    def test_old_empty_lock_is_broken(self):
        path = session_mod.lock_path("MATLAB_2")
        with open(path, "w", encoding="utf-8") as f:
            f.write("")
        old = time.time() - session_mod.STALE_LOCK_GRACE_SEC - 5
        os.utime(path, (old, old))
        lock = session_mod.SessionLock("MATLAB_2", timeout_sec=1)
        lock.acquire()
        self.assertTrue(lock.acquired)
        lock.release()

    def test_lock_with_dead_pid_is_broken_immediately(self):
        path = session_mod.lock_path("MATLAB_3")
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"pid": 999999, "at": 0}')
        lock = session_mod.SessionLock("MATLAB_3", timeout_sec=1)
        lock.acquire()
        self.assertTrue(lock.acquired)
        lock.release()


class TestPidAlive(unittest.TestCase):
    """B5"""

    def test_self_is_alive_and_garbage_is_not(self):
        self.assertTrue(procstat.pid_alive(os.getpid()))
        for bad in (None, 0, "x", -1, 99999999):
            self.assertFalse(procstat.pid_alive(bad), bad)

    def test_exited_child_is_dead(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(procstat.pid_alive(p.pid))

    def test_no_subprocess_and_fast(self):
        real_run = subprocess.run
        with mock.patch.object(subprocess, "run",
                               side_effect=AssertionError("pid_alive 不该起子进程")):
            t0 = time.perf_counter()
            for _ in range(200):
                procstat.pid_alive(os.getpid())
            elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.25, "200 次 pid_alive 用了 %.3f s" % elapsed)
        self.assertIs(subprocess.run, real_run)


class TestHolderLogTail(_HomeBase):
    """B6"""

    def test_falls_back_to_rotated_log(self):
        d = session_mod.state_dir()
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "holder.log"), "w", encoding="utf-8") as f:
            f.write("")
        with open(os.path.join(d, "holder.log.1"), "w", encoding="utf-8") as f:
            f.write("old crash evidence\n")
        self.assertIn("old crash evidence", session_mod.holder_log_tail())

    def test_rotates_when_too_big(self):
        d = session_mod.state_dir()
        os.makedirs(d, exist_ok=True)
        path = session_mod.holder_log_path()
        with open(path, "w", encoding="utf-8") as f:
            f.write("x" * (session_mod.HOLDER_LOG_MAX_BYTES + 10))
        session_mod._rotate_log(path)
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(path + ".1"))


# ================================================================ 发现 / 类型

class TestContinuationParsing(unittest.TestCase):
    """C1 / C2"""

    def test_comment_ending_with_dots_does_not_eat_end(self):
        src = ("classdef Thing\n    methods\n"
               "        function y = f(obj)\n            y = 1;\n            % Done...\n        end\n"
               "        function z = g(obj)\n            z = 2;\n        end\n"
               "    end\nend\n")
        self.assertEqual([m["name"] for m in discovery.parse_class_methods(src)["methods"]],
                         ["f", "g"])

    def test_text_after_dots_is_dropped(self):
        sig = discovery.parse_signature("function out = f(a, ... first arg\n    b)\nend\n")
        self.assertEqual(sig["params"], ["a", "b"])

    def test_two_continuations(self):
        sig = discovery.parse_signature("function out = f(a, ...\n    b, ... second\n    c)\nend\n")
        self.assertEqual(sig["params"], ["a", "b", "c"])

    def test_dots_inside_string_are_not_a_continuation(self):
        self.assertEqual(discovery._join_continuations("s = '...';\nt = 1;"),
                         ["s = '...';", "t = 1;"])

    def test_docstring_lines_are_preserved(self):
        self.assertEqual(discovery.parse_docstring("function y = f(a)\n% doc line...\nend\n", 0),
                         "doc line...")


class TestStripComment(unittest.TestCase):
    """C3"""

    def test_transpose_then_comment(self):
        self.assertEqual(discovery._strip_comment("y = x'; % c..."), "y = x'; ")

    def test_escaped_quote_keeps_percent_in_string(self):
        self.assertEqual(discovery._strip_comment("s = 'a''%b'; % real"), "s = 'a''%b'; ")

    def test_plain_cases(self):
        self.assertEqual(discovery._strip_comment("x = 1; % c"), "x = 1; ")
        self.assertEqual(discovery._strip_comment("s = '50%';"), "s = '50%';")
        self.assertEqual(discovery._strip_comment("s = \"a%b\"; % c"), 's = "a%b"; ')


class TestDeclaredTypesMatchMappingTable(unittest.TestCase):
    """C4"""

    def _check(self, decl, value):
        try:
            types.validate_declared_args({"x": value}, {"x": decl}, "f")
            return None
        except CliError as e:
            return e

    def test_logical_and_string_arrays_are_accepted(self):
        for decl, value in (("logical", [True, False]), ("logical", [[True], [False]]),
                            ("string", ["a", "b"]), ("char", ["a"]),
                            ("cellstr", ["a", "b"])):
            e = self._check(decl, value)
            self.assertIsNone(e, "%s + %r -> %s" % (decl, value, e and e.code))

    def test_mixed_or_empty_arrays_still_rejected(self):
        for decl, value in (("logical", [True, 1]), ("logical", []), ("logical", [[True], [False, True]]),
                            ("string", ["a", 1]), ("string", [])):
            e = self._check(decl, value)
            self.assertIsNotNone(e, (decl, value))
            self.assertEqual(e.code, "INPUT_SCHEMA_VIOLATION")

    def test_out_only_types_rejected_as_input_before_matlab(self):
        for decl in ("table", "timetable", "categorical", "datetime", "duration", "sparse", "complex"):
            e = self._check(decl, {"a": 1} if decl != "datetime" else "2020-01-01")
            self.assertIsNotNone(e, decl)
            self.assertEqual(e.code, "INPUT_TYPE_UNSUPPORTED", decl)
            self.assertEqual(e.exit_code, 3)

    def test_numeric_arrays_unchanged(self):
        self.assertIsNone(self._check("double", [1, 2.5]))
        self.assertIsNone(self._check("double", [[1, 2], [3, 4]]))
        self.assertEqual((self._check("double", [[1, 2], [3]]) or CliError("X")).code,
                         "INPUT_SCHEMA_VIOLATION")
        self.assertEqual((self._check("double", [True]) or CliError("X")).code,
                         "INPUT_SCHEMA_VIOLATION")

    def test_classify_json_unchanged(self):
        self.assertEqual(types.classify_json([True, False]), ("logical", "array"))
        self.assertEqual(types.classify_json([1, 2, 3]), ("double", "vector"))
        self.assertEqual(types.classify_json([[1], [2]]), ("double", "matrix"))
        self.assertEqual(types.classify_json([1, "a", True]), ("cell", "array"))
        self.assertEqual(types.classify_json([]), ("cell", "array"))


# ================================================================ 性能

class _FakeFuture(object):
    def __init__(self, exc):
        self._exc = exc

    def done(self):
        return True

    def result(self):
        raise self._exc

    def cancel(self):
        return True


class _FakeEng(object):
    """记录 addpath/rehash 调用的假引擎（engine 后端只用到这几个入口）。"""

    def __init__(self):
        self.calls = []
        self.exc = None

    def addpath(self, p):
        self.calls.append(("addpath", p))

    def feval(self, fn, *args, **kw):
        self.calls.append(("feval", fn))
        if self.exc is not None and kw.get("background"):
            return _FakeFuture(self.exc)
        return None


class TestEnsurePathSkipsWhenUnchanged(_HomeBase):
    """P2"""

    def test_second_identical_call_makes_no_matlab_calls(self):
        cap = support.write_cap_dir({"f.m": "function y = f(x)\ny = x;\nend\n"})
        b = engine_backend.EngineBackend(driver_dir=cap, cap_dir=cap)
        b.eng = _FakeEng()
        b.attached = False
        b.ensure_path(cap)
        first = len(b.eng.calls)
        self.assertGreater(first, 0)
        b.ensure_path(cap)
        self.assertEqual(len(b.eng.calls), first, "目录没变却又 addpath/rehash 了")

    def test_new_file_triggers_ensure(self):
        cap = support.write_cap_dir({"f.m": "function y = f(x)\ny = x;\nend\n"})
        b = engine_backend.EngineBackend(driver_dir=cap, cap_dir=cap)
        b.eng = _FakeEng()
        b.ensure_path(cap)
        n = len(b.eng.calls)
        with open(os.path.join(cap, "g.m"), "w", encoding="utf-8") as f:
            f.write("function y = g(x)\ny = x;\nend\n")
        b.ensure_path(cap)
        self.assertGreater(len(b.eng.calls), n, "新增了 .m 却没有 rehash")


class _FlakyEng(_FakeEng):
    """可按需让 addpath / rehash 失败的假引擎。"""

    def __init__(self):
        super(_FlakyEng, self).__init__()
        self.addpath_exc = None
        self.rehash_exc = None

    def addpath(self, p):
        if self.addpath_exc is not None:
            raise self.addpath_exc
        super(_FlakyEng, self).addpath(p)

    def feval(self, fn, *args, **kw):
        if fn == "eval" and self.rehash_exc is not None:
            raise self.rehash_exc
        return super(_FlakyEng, self).feval(fn, *args, **kw)


class TestEnsurePathFailureIsNotSwallowed(_HomeBase):
    """失败不许"记已处理 + 静默"：addpath 失败致命且可重试，rehash 失败留痕重试。"""

    def _backend(self, cap):
        b = engine_backend.EngineBackend(driver_dir=cap, cap_dir=cap)
        b.eng = _FlakyEng()
        b.attached = False
        return b

    def test_addpath_failure_raises_and_is_retried(self):
        cap = support.write_cap_dir({"f.m": "function y = f(x)\ny = x;\nend\n"})
        b = self._backend(cap)
        b.eng.addpath_exc = RuntimeError("路径不可读")
        with self.assertRaises(CliError) as cm:
            b.ensure_path(cap)
        self.assertEqual(cm.exception.code, "BACKEND_UNAVAILABLE")
        self.assertIn("路径不可读", cm.exception.message)
        # 没记"已处理" ⇒ 修好之后下一次调用真的会重做
        b.eng.addpath_exc = None
        b.eng.calls = []
        b.ensure_path(cap)
        self.assertTrue(any(c[0] == "addpath" for c in b.eng.calls), b.eng.calls)

    def test_rehash_failure_is_diagnosed_and_retried(self):
        cap = support.write_cap_dir({"f.m": "function y = f(x)\ny = x;\nend\n"})
        b = self._backend(cap)
        b.eng.rehash_exc = RuntimeError("MATLAB 正忙")
        b.ensure_path(cap)                      # 不致命：addpath 已经扫过目录
        self.assertIn("MATLAB 正忙", b._ensure_path_error)
        n = len(b.eng.calls)
        b.eng.rehash_exc = None
        b.ensure_path(cap)                      # 没记戳 ⇒ 这次重做
        self.assertGreater(len(b.eng.calls), n)
        self.assertIsNone(b._ensure_path_error)
        n = len(b.eng.calls)
        b.ensure_path(cap)                      # 成功了才记戳
        self.assertEqual(len(b.eng.calls), n)


class TestRecvIsLinear(_HomeBase):
    """P1：MB 级报文在服务端与客户端都是线性时间。"""

    PAYLOAD = b'{"op": "run", "args": {"v": [' + b"1.5," * 2_000_000 + b'1.5]}}\n'   # ~10 MB

    def _roundtrip(self, handler):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        received = {}

        def server():
            conn, _ = srv.accept()
            received["data"] = handler(conn)
            conn.close()

        th = threading.Thread(target=server, daemon=True)
        th.start()
        cl = socket.create_connection(srv.getsockname())
        # Linux 的 TCP 发送缓冲区通常小于 10 MB；服务端的 handler 在收完请求
        # 后才发响应，而客户端若同步 sendall 后才 recv，就会形成双向死锁：
        # client 等服务端继续 drain request，server 等 client drain response。
        # Windows 恰好有更大的缓冲区，原写法只在 Linux runner 挂住。
        send_error = []

        def send_request():
            try:
                cl.sendall(self.PAYLOAD)
            except OSError as exc:
                send_error.append(exc)

        sender = threading.Thread(target=send_request, daemon=True)
        sender.start()
        t0 = time.perf_counter()
        cl.settimeout(60)
        # 必须读到完整响应行：只 recv 一个 64K chunk 就关 socket，会让仍在
        # sendall 的发送线程在 Linux 上偶发 EBADF（CI 随机红）。
        resp = daemon_backend._recv_line(cl)
        cost = time.perf_counter() - t0
        sender.join(60)
        cl.close()
        srv.close()
        th.join(30)
        self.assertEqual(send_error, [], "客户端发送请求失败：%s" % send_error)
        return resp, cost, received

    def test_server_handle_conn(self):
        class B(object):
            name = "fake"
            cap_dir = None

            def execute(self, *a, **k):
                return {"ok": True, "value": 1}

        backend = B()
        server = RequestServer(backend)

        def handler(conn):
            server._handle_conn(conn)
            return None

        resp, cost, _ = self._roundtrip(handler)
        self.assertTrue(json.loads(resp.decode("utf-8").split("\n")[0])["ok"])
        # 改前 O(n²)：10 MB 要 ~200 ms+ 的纯 memcpy/重扫；现在远低于此。
        # 阈值放宽到 2 s 只为挡住回归成 O(n²)，不做性能门禁。
        self.assertLess(cost, 2.0, "10 MB 请求耗时 %.2f s" % cost)

    def test_client_recv_line(self):
        def handler(conn):
            # 先完整 drain 请求再发响应；只读一个 chunk 会让客户端发送线程
            # 在服务端提前关闭时收到 BrokenPipe/EBADF。
            daemon_backend._recv_line(conn)
            conn.sendall(b'{"ok": true, "result": {"value": [' + b"1.5," * 2_000_000 + b'1.5]}}\n')

        resp, cost, _ = self._roundtrip(handler)
        self.assertGreater(len(resp), 0)
        self.assertLess(cost, 2.0, "10 MB 响应耗时 %.2f s" % cost)

    def test_recv_line_content_is_exact(self):
        payload = ("x" * 70000).encode("utf-8")      # 跨多个 64K chunk
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)

        def server():
            conn, _ = srv.accept()
            conn.sendall(payload + b"\ntrailing")
            conn.close()

        threading.Thread(target=server, daemon=True).start()
        cl = socket.create_connection(srv.getsockname())
        self.assertEqual(daemon_backend._recv_line(cl), payload)
        cl.close()
        srv.close()


class TestCanonicalJsonAndEchoWarning(_HomeBase):
    """P3"""

    def test_small_envelope_is_indented(self):
        text = envelope.canonical_json({"ok": True, "x": 1})
        self.assertTrue(text.startswith('{\n  "ok": true,'), text[:40])

    def test_large_envelope_is_compact_single_line(self):
        payload = {"ok": True, "v": list(range(60000))}   # 紧凑形态 > 256 KB
        text = envelope.canonical_json(payload)
        self.assertNotIn("\n", text)
        self.assertEqual(json.loads(text), payload)
        self.assertGreater(len(text), envelope.PRETTY_LIMIT_CHARS)

    def test_threshold_boundary(self):
        small = {"v": "x" * 1000}
        self.assertIn("\n", envelope.canonical_json(small))

    def test_large_input_echo_warns_but_succeeds(self):
        home = support.test_home()
        with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"max_response_bytes": 2000}, f)      # 上限压到 2 KB 以便用小数据触发
        values = list(range(2000))                         # ~9 KB 的入参
        # 假后端默认回显 args ⇒ output 也会超限；这里让它只回一个标量，
        # 好把"入参回显超限"与"回包超限"两件事分开验
        with mock.patch.dict(os.environ, {"MATLAB_CLI_FAKE": json.dumps({"value": 1})}):
            payload, code = core.dispatch("run", ["sum_array"], {
                "args": json.dumps({"values": values}), "backend": "fake",
                "cap_dir": support.CAP_DIR})
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"]["value"], 1)
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("LARGE_INPUT_ECHO", codes)
        msg = " ".join(w["message"] for w in payload["warnings"] if w["code"] == "LARGE_INPUT_ECHO")
        self.assertIn("KB", msg)                       # 字节数要点名，且单位可读
        self.assertIn("2.0 KB", msg)

    def test_output_cap_still_applies_to_output(self):
        home = support.test_home()
        with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"max_response_bytes": 2000}, f)
        with mock.patch.dict(os.environ, {"MATLAB_CLI_FAKE": json.dumps({"value": list(range(2000))})}):
            payload, code = core.dispatch("run", ["add_numbers"], {
                "args": '{"a": 1, "b": 2}', "backend": "fake", "cap_dir": support.CAP_DIR})
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "OUTPUT_TOO_LARGE")

    def test_small_input_does_not_warn(self):
        payload, code = core.dispatch("run", ["add_numbers"], {
            "args": '{"a": 1, "b": 2}', "backend": "fake", "cap_dir": support.CAP_DIR})
        self.assertEqual(code, 0)
        self.assertEqual([w["code"] for w in payload["warnings"]], [])


class TestFevalRethrows(_HomeBase):
    """P4：带 timeout 时 MATLAB 侧异常要带着真实消息回到调用方。"""

    def _execute_with(self, exc):
        b = engine_backend.EngineBackend(driver_dir=support.CAP_DIR, cap_dir=support.CAP_DIR,
                                         timeout=5)
        b.eng = _FakeEng()
        b.eng.exc = exc
        b._cache_refreshed = True
        with self.assertRaises(CliError) as ctx:
            b.execute("run", "add_numbers", {"a": 1, "b": 2})
        return ctx.exception

    def test_matlab_error_message_is_preserved(self):
        e = self._execute_with(RuntimeError("Undefined function 'mc_run' for input arguments."))
        self.assertEqual(e.code, "RUNTIME_ERROR")
        self.assertIn("Undefined function 'mc_run'", e.message)

    def test_real_timeout_still_reports_timeout(self):
        class _NeverDone(object):
            def done(self):
                return False

            def cancel(self):
                return True

        b = engine_backend.EngineBackend(driver_dir=support.CAP_DIR, cap_dir=support.CAP_DIR,
                                         timeout=0.1)
        eng = _FakeEng()
        eng.feval = lambda fn, *a, **k: _NeverDone()
        b.eng = eng
        b._cache_refreshed = True
        with self.assertRaises(CliError) as ctx:
            b.execute("run", "add_numbers", {"a": 1, "b": 2})
        self.assertEqual(ctx.exception.code, "TIMEOUT")


if __name__ == "__main__":
    unittest.main()

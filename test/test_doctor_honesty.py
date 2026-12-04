# -*- coding: utf-8 -*-
"""诊断诚实性三条缺陷的锁定（doctor 数字矛盾 / ok 语义 / 缺依赖误报内部错）。

  ① `_perf_verdict` 在冷路径上**优先用本次现场测量**（cold_samples），
     不再拿基线里的陈旧中位数冒充"单次调用耗时"（实测低估 2.3×）；
  ② doctor 有 FAIL 检查项仍 ok=true/退 0 ⇒ 补机器可读的 `healthy` /
     `failed_checks`，并给可选 `--strict`（FAIL ⇒ 退 4）；
  ③ 缺 matlabengine 时 `session start` 报 INTERNAL_ERROR（退 5）+「加 --debug」
     ⇒ 改报 BACKEND_UNAVAILABLE（退 4）+ 可复制 pip 命令；holder.log 尾部脱敏，
     不再把**别人**会话的 pid 塞进 error.detail。

纪律：全部走假后端 / 纯 Python，不启动 MATLAB。
"""

import contextlib
import os
import sys
import tempfile
import unittest
from unittest import mock

from matlab_cli import core, session as session_mod

from . import support


class _StubBatchBackend(object):
    """冒充 batch 后端：matlab_info() 立刻返回，耗时由 sleep_sec 控制。"""

    def __init__(self, sleep_sec=0.0, info=None):
        self.sleep_sec = sleep_sec
        self._info = info or {"version": "9.14", "release": "R2023a",
                              "license_matlab": 1, "toolboxes": []}

    def matlab_info(self):
        if self.sleep_sec:
            import time
            time.sleep(self.sleep_sec)
        return dict(self._info)


class DoctorTestBase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="matlab-cli-doctor-",
                                     dir=support._tmp_root())
        self._env = mock.patch.dict(os.environ,
                                    {"MATLAB_CLI_HOME": self.home})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.cap_dir = support.write_cap_dir(
            {"f.m": "function out = f(a)\n% f\nout = a;\nend\n"})

    def _doctor(self, **opts):
        opts.setdefault("cap_dir", self.cap_dir)
        with mock.patch.object(core, "make_backend",
                               lambda *a, **kw: _StubBatchBackend()), \
                mock.patch.object(core, "_shared_sessions", lambda: []):
            return core.dispatch("doctor", [], opts)


# ---------------------------------------------------------------- ① 数字矛盾
class TestPerfVerdictPrefersLiveCold(unittest.TestCase):
    def test_live_cold_wins_over_stale_baseline(self):
        support.require_perf_baseline(core.PERF_BASELINE_PATH)
        base = core._load_perf_baseline()
        cold_med = base["thresholds"]["cold_path_ms"]["median"]
        verdict = core._perf_verdict(None, "one-shot-batch", {}, baseline=base,
                                     live_cold_ms=37089.0)
        # 现场测量必须进 summary（改前只有基线的 15.82 s）
        self.assertIn("37.09", verdict["summary"])
        self.assertIn("现场测量", verdict["summary"])
        self.assertEqual(verdict["live_cold_ms"], 37089.0)
        # 基线仍如实保留为"仅供对照"，且典型值字段不被现场值覆盖
        self.assertEqual(verdict["cold_path_ms_typical"], cold_med)
        self.assertIn("仅供对照", verdict["summary"])
        self.assertIn("冷启动 37.089 s", verdict["source"])

    def test_without_live_measurement_baseline_is_used(self):
        support.require_perf_baseline(core.PERF_BASELINE_PATH)
        base = core._load_perf_baseline()
        verdict = core._perf_verdict(None, "one-shot-batch", {}, baseline=base)
        self.assertIsNone(verdict["live_cold_ms"])
        self.assertIn("基线中位", verdict["summary"])
        self.assertNotIn("现场测量", verdict["summary"])

    def test_live_cold_without_baseline_is_not_empty(self):
        verdict = core._perf_verdict(None, "degraded-batch", {}, baseline=None,
                                     live_cold_ms=12000.0)
        self.assertIn("12.00", verdict["summary"])
        self.assertNotIn("无基线数据", verdict["summary"])

    def test_attached_mode_untouched(self):
        support.require_perf_baseline(core.PERF_BASELINE_PATH)
        base = core._load_perf_baseline()
        verdict = core._perf_verdict(None, "attached", {}, baseline=base,
                                     live_attach_ms=312.5)
        self.assertIn("基线中位", verdict["summary"])
        self.assertEqual(verdict["live_attach_ms"], 312.5)


class TestDoctorColdSamplesReachVerdict(DoctorTestBase):
    def test_one_shot_batch_reports_live_cold(self):
        payload, code = self._doctor()
        self.assertEqual(code, 0)
        out = payload["output"]
        self.assertEqual(out["mode"], "one-shot-batch")
        self.assertTrue(out["cold_samples"])
        perf = out["performance"]
        # 现场样本的中位数（秒）必须换算成毫秒进 verdict
        self.assertIsNotNone(perf["live_cold_ms"])
        self.assertAlmostEqual(perf["live_cold_ms"],
                               out["cold_samples"][0] * 1000.0, places=1)
        self.assertIn("现场测量", perf["summary"])


# ---------------------------------------------------------------- ② ok 语义
class TestDoctorHealthSummary(DoctorTestBase):
    def test_healthy_false_when_a_check_fails(self):
        # 没有共享会话 + matlabengine 不可导入 ⇒ 至少两项 FAIL
        payload, code = self._doctor()
        self.assertEqual(code, 0, "默认不加 --strict 必须照常给全报告")
        self.assertTrue(payload["ok"])
        out = payload["output"]
        self.assertFalse(out["healthy"])
        self.assertIn("shared-session", out["failed_checks"])
        failed = [c["name"] for c in out["checks"] if not c["ok"]]
        self.assertEqual(sorted(failed), sorted(out["failed_checks"]))

    def test_strict_turns_failures_into_exit_4(self):
        payload, code = self._doctor(strict=True)
        self.assertEqual(code, 4)
        self.assertFalse(payload["ok"])
        err = payload["error"]
        self.assertEqual(err["code"], "BACKEND_UNAVAILABLE")
        self.assertIn("shared-session", err["detail"]["failed_checks"])
        self.assertIn("--strict", err["hint"])

    @staticmethod
    def _everything_ok_stack():
        """把 doctor 的各项检查都打成"通过"——**包括 matlab.exe 在 PATH 上**。

        改前只打桩了引擎可导入/共享会话/后端：`matlab-exe` 这一项仍然真去 PATH
        找 matlab.exe ⇒ 没装 MATLAB 的机器（CI runner）上它 FAIL，--strict 如设计
        退 4，于是"全部通过时应退 0"的断言在 CI 上必红。这里把 Ctx.matlab_exe
        这个 property 也打桩成"找到了"，用例才真正只验证 --strict 的语义。
        """
        return [
            mock.patch.object(core, "_engine_importable", lambda: True),
            mock.patch.object(core, "_shared_sessions", lambda: ["MATLAB_1"]),
            mock.patch.object(core, "make_backend",
                              lambda *a, **kw: _StubBatchBackend()),
            mock.patch.object(core.Ctx, "matlab_exe",
                              new_callable=mock.PropertyMock,
                              return_value="C:\\MATLAB\\bin\\matlab.exe"),
        ]

    def test_strict_passes_when_everything_is_ok(self):
        with contextlib.ExitStack() as stack:
            for patcher in self._everything_ok_stack():
                stack.enter_context(patcher)
            payload, code = core.dispatch(
                "doctor", [], {"cap_dir": self.cap_dir, "strict": True})
        self.assertEqual(code, 0, payload.get("error"))
        self.assertTrue(payload["output"]["healthy"])
        self.assertEqual(payload["output"]["failed_checks"], [])

    def test_input_echoes_strict(self):
        payload, _ = self._doctor()
        self.assertFalse(payload["input"]["strict"])
        with contextlib.ExitStack() as stack:
            for patcher in self._everything_ok_stack():
                stack.enter_context(patcher)
            payload, _ = core.dispatch(
                "doctor", [], {"cap_dir": self.cap_dir, "strict": True})
        self.assertEqual(payload.get("error"), None, payload.get("error"))
        self.assertTrue(payload["input"]["strict"])


# ---------------------------------------------------------------- ③ 缺依赖
class TestMissingEngineIsNotInternalError(unittest.TestCase):
    def test_session_start_hold_reports_backend_unavailable(self):
        ctx = core.Ctx({"cap_dir": support.CAP_DIR})
        with mock.patch.dict(sys.modules, {"matlab": None,
                                           "matlab.engine": None}):
            with self.assertRaises(core.CliError) as box:
                core._session_start_hold(ctx, {}, 1800)
        err = box.exception
        self.assertEqual(err.code, "BACKEND_UNAVAILABLE")
        self.assertEqual(err.exit_code, 4)
        self.assertIn("pip install matlabengine", err.hint)
        self.assertNotIn("--debug", err.hint or "")

    def test_engine_backend_start_already_reports_backend_unavailable(self):
        """反向自检：另一条入口早就是退 4，两条入口口径一致。"""
        from matlab_cli.backends.engine import EngineBackend
        be = EngineBackend(cap_dir=support.CAP_DIR)
        with mock.patch.dict(sys.modules, {"matlab": None,
                                           "matlab.engine": None}):
            with self.assertRaises(core.CliError) as box:
                be.start()
        self.assertEqual(box.exception.code, "BACKEND_UNAVAILABLE")
        self.assertEqual(box.exception.exit_code, 4)


class TestHolderLogTailRedaction(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("MATLAB_CLI_HOME")
        self.home = tempfile.mkdtemp(prefix="matlab-cli-holderlog-",
                                     dir=support._tmp_root())
        os.environ["MATLAB_CLI_HOME"] = self.home
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old

    def _write(self, text):
        with open(os.path.join(self.home, "holder.log"), "w",
                  encoding="utf-8") as f:
            f.write(text)

    def test_other_session_pid_is_masked(self):
        self._write("attached MATLAB_26028 (pid=26028) 进程 4242 起来了\n")
        tail = session_mod.holder_log_tail()
        self.assertNotIn("26028", tail)
        self.assertNotIn("4242", tail)
        self.assertIn("MATLAB_<pid>", tail)
        self.assertIn("pid=<pid>", tail)

    def test_non_pid_numbers_survive(self):
        """退出码/行号这类诊断线索不能被误伤。"""
        self._write("Traceback line 42: exit code 7\n")
        tail = session_mod.holder_log_tail()
        self.assertIn("line 42", tail)
        self.assertIn("exit code 7", tail)

    def test_wait_for_new_session_detail_is_redacted(self):
        self._write("别人的会话 MATLAB_99999 崩了\n")
        proc = mock.Mock(returncode=3)
        proc.poll.return_value = 3
        with self.assertRaises(core.CliError) as box:
            session_mod.wait_for_new_session(set(), proc, timeout_sec=0.1)
        detail = box.exception.detail
        self.assertNotIn("99999", detail["holder_log_tail"])
        self.assertIn("MATLAB_<pid>", detail["holder_log_tail"])


if __name__ == "__main__":
    unittest.main()

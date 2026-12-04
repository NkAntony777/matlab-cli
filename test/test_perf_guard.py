# -*- coding: utf-8 -*-
"""**性能回归护栏**的可执行测试。

三层：
    1. 基线文件必须存在且结构合法（永远跑，秒级）；
    2. 判定逻辑本身要正确（合成数据，永远跑，秒级）——含**注入式负例**：
       中位数超标必红、p95 撞参考红线必红、单个 8 s 离群样本**不许**红
       （n≥20 + 预热 + 中位数硬门禁的机制证明）、测不出来必须显式红；
    3. 真跑一遍 measure-latency.py --check（**需要真 MATLAB**，默认跳过；
       用 MATLAB_CLI_PERF_GUARD=1 打开）——含 **CLI 级注入式负例**：
       临时把基线某项改严，确认 --check 非零退出并打印超标明细，
       复原后必须通过。

第 3 层是"以后任何改动悄悄变慢都会被抓到"的那一层。

口径（2026-11-30 P1 重定）：硬门禁看**中位数**（超过基线 ×1.2/×1.3
一律红）；p95 只是**参考红线**（基线 ×1.5，富余吸收单次负载尖峰）；
测量前预热、快路径 n=20；测不出来显式红，不静默跳过。
崩溃/自愈注入层另验证：身份变化本身即重启事件；疑似重启与未解释慢也只剔除 p95，
但必须显著报告；已证明崩溃失败不单独红，未知失败/持续真实慢/中位超标/
剔除后样本不足仍红。fresh_session 必须等旧进程退场，大数据每规模先预热。
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from . import support

TOOLS_DIR = os.path.join(support.REPO_ROOT, "tools")
BASELINE = os.path.join(TOOLS_DIR, "perf-baseline.json")
MEASURE = os.path.join(TOOLS_DIR, "measure-latency.py")

sys.path.insert(0, TOOLS_DIR)
try:
    import measure_latency as ml  # type: ignore
except Exception:  # pragma: no cover - 文件名带连字符，用 importlib 兜底
    import importlib.util
    _spec = importlib.util.spec_from_file_location("measure_latency", MEASURE)
    ml = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(ml)


class TestBaselinePathOverride(unittest.TestCase):
    """`--baseline` 选项：护栏测试据此指向**副本** ⇒ 仓库基线零改动（S10）。

    这几条是**默认档**（毫秒级）——把"选项解析 + 副本流程不碰仓库文件"钉死，
    不用跑重负载真机压测就能证明 S10 的机制成立。
    """

    def test_default_baseline_is_repo_file(self):
        path, err = ml._baseline_path_from_argv(["--check"])
        self.assertIsNone(err)
        self.assertEqual(os.path.normcase(path), os.path.normcase(BASELINE))

    def test_baseline_override_is_absolute(self):
        target = os.path.join(support._tmp_root(), "copy.json")
        path, err = ml._baseline_path_from_argv(
            ["--check", "--baseline", target])
        self.assertIsNone(err)
        self.assertEqual(os.path.normcase(path),
                         os.path.normcase(os.path.abspath(target)))

    def test_missing_baseline_value_is_usage_error(self):
        path, err = ml._baseline_path_from_argv(["--check", "--baseline"])
        self.assertIsNotNone(err)
        self.assertIsNone(path)

    def test_copy_flow_leaves_repo_baseline_untouched(self):
        """注入式负例的**副本**流程不得碰仓库里的基线文件。"""
        support.require_perf_baseline(BASELINE)
        before = support.sha256_of(BASELINE)
        tmp_dir = tempfile.mkdtemp(prefix="matlab-cli-baseline-",
                                   dir=support._tmp_root())
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        copy_path = os.path.join(tmp_dir, "perf-baseline.json")
        shutil.copyfile(BASELINE, copy_path)
        with open(copy_path, "r", encoding="utf-8") as f:
            base = json.load(f)
        base["thresholds"]["fast_path_ms"]["median"] = 1.0
        with open(copy_path, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False, indent=2)
        self.assertEqual(before, support.sha256_of(BASELINE),
                         "副本流程污染了仓库里的 tools/perf-baseline.json")


class TestBaselineFile(unittest.TestCase):
    """基线文件：存在、结构合法、阈值合理（schema 2.0）。"""

    def setUp(self):
        support.require_perf_baseline(BASELINE)

    def test_baseline_exists(self):
        self.assertTrue(os.path.exists(BASELINE),
                        "缺少性能基线 %s（跑 measure-latency.py --write-baseline 生成）"
                        % BASELINE)

    def test_baseline_structure(self):
        with open(BASELINE, "r", encoding="utf-8") as f:
            base = json.load(f)
        self.assertEqual(base.get("schema_version"), "2.0")
        self.assertTrue(base.get("measured_at"), "基线必须记测量日期")
        self.assertTrue(base.get("machine"), "基线必须记机器状态")
        self.assertTrue(base.get("assumptions"), "基线必须写机器状态假设")
        th = base.get("thresholds") or {}
        for key in ("fast_path_ms", "cold_path_ms", "bigdata_file_wall_ms"):
            self.assertIn(key, th)

    def test_baseline_records_n_median_p95(self):
        """P1 硬性要求：每项都记 n / 中位 / p95，不许只押一个数。"""
        with open(BASELINE, "r", encoding="utf-8") as f:
            base = json.load(f)
        th = base.get("thresholds") or {}
        for key in ("fast_path_ms", "cold_path_ms"):
            spec = th[key]
            for field in ("n", "median", "p95", "median_max_factor",
                          "p95_max_factor"):
                self.assertIn(field, spec, "%s 缺 %s" % (key, field))
            self.assertGreater(spec["median"], 0)
            self.assertGreater(spec["p95"], 0)
            self.assertGreaterEqual(spec["n"], 3)
            self.assertGreater(spec["median_max_factor"], 1.0)
            self.assertGreater(spec["p95_max_factor"],
                               spec["median_max_factor"],
                               "p95 参考红线必须比中位数硬门禁富余")
        for k, spec in (th.get("bigdata_file_wall_ms") or {}).items():
            self.assertGreater(spec["median"], 0, k)
            self.assertGreaterEqual(spec["n"], 3, k)


class TestCheckLogic(unittest.TestCase):
    """判定逻辑（合成数据，不碰 MATLAB）。"""

    def _fast(self, median=250.0, p95=300.0, n=20):
        return {"n": n, "median": median, "p95": p95}

    def _result(self, fast=None, cold=None, big=None, **proc):
        base_proc = {
            "fast_path_auto": self._fast() if fast is None else fast,
            "cold_path_batch": ({"n": 3, "median": 15000.0, "p95": 16000.0}
                                if cold is None else cold),
            "fast_path_warmup_ok": True,
            "fast_path_sample_errors": 0,
        }
        base_proc.update(proc)
        r = {"process": base_proc, "measurement_errors": []}
        if big is not None:
            r["bigdata"] = {"sizes": {"10000": {
                "file_channel": {"wall": big}}}}
        return r

    def _baseline(self, fast_med=250.0, fast_p95=300.0, big_med=300.0):
        return {"schema_version": "2.0", "thresholds": {
            "fast_path_ms": {"n": 20, "median": fast_med, "p95": fast_p95,
                             "median_max_factor": 1.2,
                             "p95_max_factor": 1.5},
            "cold_path_ms": {"n": 3, "median": 15000.0, "p95": 16000.0,
                             "median_max_factor": 1.3,
                             "p95_max_factor": 1.5},
            "bigdata_file_wall_ms": {"10000": {
                "n": 3, "median": big_med, "p95": 400.0,
                "median_max_factor": 1.3, "p95_max_factor": 1.5}},
        }}

    def test_within_threshold_passes(self):
        passed, problems, report = ml.check(self._result(), self._baseline())
        self.assertTrue(passed, problems)
        self.assertTrue(report)

    def test_median_regression_fails(self):
        """硬门禁：中位数超基线 ×1.2 一律红。"""
        passed, problems, _ = ml.check(
            self._result(fast=self._fast(median=400.0)), self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_median_ms"
                            for p in problems), problems)

    def test_cold_path_median_regression_fails(self):
        passed, problems, _ = ml.check(
            self._result(cold={"n": 3, "median": 25000.0, "p95": 26000.0}),
            self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "cold_path_median_ms"
                            for p in problems), problems)

    def test_bigdata_median_regression_fails(self):
        big = {"n": 3, "median": 500.0, "p95": 520.0}
        passed, problems, _ = ml.check(self._result(big=big),
                                        self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any("bigdata_10000" in p["check"]
                            for p in problems), problems)

    def test_p95_reference_line_fails(self):
        """p95 是参考红线：中位数正常但 p95 撞 ×1.5 也要红。"""
        passed, problems, _ = ml.check(
            self._result(fast=self._fast(median=250.0, p95=500.0)),
            self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_p95_ms"
                            for p in problems), problems)

    def test_single_outlier_does_not_redden(self):
        """**A/B 机制的证明**：n=20 时一个 8 s 离群样本顶不穿门禁。"""
        samples = [250.0] * 19 + [8000.0]
        st = ml.stats(samples, "ms")
        self.assertEqual(st["n"], 20)
        self.assertLess(st["p95"], 400.0,
                        "n=20 的 nearest-rank p95 不该等于最大值")
        self.assertLess(st["median"], 300.0)
        passed, problems, _ = ml.check(self._result(fast=st),
                                        self._baseline())
        self.assertTrue(passed, problems)

    def test_warmup_failure_fails(self):
        """预热调用失败 ⇒ 样本不可信 ⇒ 显式红（不静默通过）。"""
        passed, problems, _ = ml.check(
            self._result(fast_path_warmup_ok=False), self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_warmup"
                            for p in problems), problems)

    def test_sample_errors_fail(self):
        """采样中有调用失败 ⇒ 显式红。"""
        passed, problems, _ = ml.check(
            self._result(fast_path_sample_errors=2), self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_sample_errors"
                            for p in problems), problems)

    def test_missing_samples_fail(self):
        """没有有效样本（n=0）⇒ 显式红，绝不静默跳过。

        改前正是这个洞：1e5 测不出来时基线为 null，被悄悄放过。
        """
        passed, problems, _ = ml.check(
            self._result(fast={"n": 0}), self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any("fast_path" in p["check"]
                            for p in problems), problems)

    def test_quick_mode_skips_bigdata_with_note(self):
        """--quick 不测大数据 ⇒ 跳过门禁但要留备注（不是静默）。"""
        passed, problems, report = ml.check(self._result(),
                                            self._baseline())
        self.assertTrue(passed, problems)
        self.assertTrue(any("未测量" in line for line in report), report)

    def test_measurement_errors_fail_with_readable_context(self):
        result = self._result()
        result["measurement_errors"] = [{
            "stage": "measure_bigdata", "session": "MATLAB_probe",
            "size": 100000,
            "error": {"code": "BACKEND_UNAVAILABLE",
                      "message": "会话 holder 进程已退出（返回码 5）"},
            "holder_log_tail": "holder raw\nsecond line",
            "explanation": "规模 100000 的新会话启动失败；继续其它规模。",
        }]
        passed, problems, report = ml.check(result, self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "measurement_error"
                            for p in problems), problems)
        text = "\n".join(report)
        self.assertIn("measure_bigdata", text)
        self.assertIn("MATLAB_probe", text)
        self.assertIn("holder raw\nsecond line", text)

    def test_quick_without_bigdata_or_errors_does_not_redden(self):
        result = self._result()
        result["quick"] = True
        self.assertEqual(result["measurement_errors"], [])
        passed, problems, report = ml.check(result, self._baseline())
        self.assertTrue(passed, problems)
        self.assertFalse(any("measurement_error" in p["check"]
                             for p in problems), problems)
        self.assertTrue(any("未测量" in line for line in report), report)

    def test_stability_failure_fails(self):
        result = self._result()
        result["stability"] = {"runs": 20, "ok": 18, "failed": 2,
                              "timeouts": 0, "failure_rate": 0.1}
        passed, problems, _ = ml.check(result, self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "stability_failed"
                            for p in problems), problems)

    def test_old_schema_baseline_fails_loudly(self):
        """旧 schema 基线不许静默通过（新键名取不到 ≠ 没超标）。"""
        old = {"schema_version": "1.0",
               "thresholds": {"fast_path_p95_ms": {"baseline": 523.02,
                                                   "max_factor": 1.2}}}
        passed, problems, _ = ml.check(self._result(), old)
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "baseline_schema"
                            for p in problems), problems)

    def test_throughput_is_informational(self):
        """吞吐比只是中位数门禁的另一种表述 ⇒ 不再单设硬门禁。"""
        big = {"n": 3, "median": 380.0, "p95": 400.0}  # x1.27 < x1.3 门禁
        passed, problems, _ = ml.check(self._result(big=big),
                                        self._baseline())
        self.assertTrue(passed, problems)


class TestCrashRecovery(unittest.TestCase):
    """崩溃/自愈识别（注入逐样本元数据，不碰 MATLAB）。"""

    def _identity(self, tag, matlab_pid, holder_pid, port):
        return {
            "session": "matlab-" + tag,
            "matlab_pid": matlab_pid,
            "holder_pid": holder_pid,
            "owner_pid": holder_pid,
            "registered_at": "2026-11-30T10:00:0" + tag,
            "endpoint": {"host": "127.0.0.1", "port": port,
                         "matlab_pid": matlab_pid},
        }

    def _sample(self, index, ms, before, after, rc=0, warnings=None,
                error=None, stderr_tail=""):
        return {
            "sample_index": index, "duration_ms": ms, "returncode": rc,
            "before": before, "after": after, "warnings": warnings or [],
            "error": error, "provenance_session": {}, "stderr_tail": stderr_tail,
        }

    def _samples(self, values, event_index=None, rc=0, warnings=None,
                 error=None, identity_change=True):
        old = self._identity("1", 101, 201, 3001)
        new = self._identity("2", 102, 202, 3002)
        samples = []
        for index, ms in enumerate(values, 1):
            is_event = index == event_index
            before = new if event_index and index > event_index else old
            after = new if (is_event and identity_change) else before
            samples.append(self._sample(
                index, ms, before, after,
                rc=rc if is_event else 0,
                warnings=warnings if is_event else None,
                error=error if is_event else None))
        return samples

    def _measure(self, samples, fast_n=None, warm_ok=True):
        successful = [s["duration_ms"] for s in samples
                      if s.get("returncode") == 0]
        cold_sample = self._sample(1, 15000.0, None, None)

        def fake_cli(args, n, with_peak=False, return_samples=False,
                     session_name=None, measurement_errors=None):
            if "--backend" in args and "batch" in args:
                return [15000.0], [None], [cold_sample]
            return successful, [None] * len(samples), samples

        with mock.patch.object(ml, "_subprocess_time", return_value=[1.0] * 5), \
                mock.patch.object(ml, "warmup_fast_path",
                                  return_value=(1.0, warm_ok, 1, "")), \
                mock.patch.object(ml, "_cli_wall", side_effect=fake_cli):
            return ml.measure_process(
                cold_n=1, fast_n=len(samples) if fast_n is None else fast_n)

    def _baseline(self):
        return {"schema_version": "2.0", "thresholds": {
            "fast_path_ms": {"n": 20, "median": 250.0, "p95": 300.0,
                             "median_max_factor": 1.2,
                             "p95_max_factor": 1.5},
            "cold_path_ms": {"n": 3, "median": 15000.0, "p95": 16000.0,
                             "median_max_factor": 1.3,
                             "p95_max_factor": 1.5},
            "bigdata_file_wall_ms": {},
        }}

    def _check(self, proc):
        return ml.check({"process": proc}, self._baseline())

    def test_single_18_8s_recovery_sample_does_not_redden_p95(self):
        warning = {"code": "SESSION_RESTARTED",
                   "message": "会话已失效，已重建会话并重试"}
        samples = self._samples([250.0, 250.0, 18800.0], event_index=3,
                                warnings=[warning])
        proc = self._measure(samples)
        crash = proc["crash_recovery"]
        self.assertEqual(proc["fast_path_auto"]["p95"], 18800.0)
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["n"], 2)
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["p95"], 250.0)
        self.assertEqual(crash["event_count"], 1)
        self.assertEqual(crash["excluded_sample_indices"], [3])
        self.assertEqual(crash["events"][0]["sample_index"], 3)
        self.assertEqual(crash["events"][0]["duration_ms"], 18800.0)
        self.assertEqual(crash["events"][0]["old_session"]["matlab_pid"], 101)
        self.assertEqual(crash["events"][0]["new_session"]["matlab_pid"], 102)
        self.assertEqual(crash["events"][0]["basis"],
                         "identity_change+recovery_evidence")
        self.assertTrue(samples[2]["crash_recovery"])
        self.assertTrue(samples[2]["excluded_from_p95"])
        passed, problems, report = self._check(proc)
        self.assertTrue(passed, problems)
        self.assertTrue(any("可证明会话重启/自愈" in line for line in report))

    def test_sustained_real_slow_samples_still_redden(self):
        warning = {"code": "SESSION_RESTARTED", "message": "rebuilt"}
        samples = self._samples(
            [250.0, 250.0, 250.0, 250.0, 600.0, 700.0, 18800.0],
            event_index=7, warnings=[warning])
        proc = self._measure(samples)
        self.assertEqual(proc["crash_recovery"]["event_count"], 1)
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["median"], 250.0)
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["p95"], 700.0)
        passed, problems, _ = self._check(proc)
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_p95_ms" for p in problems),
                        problems)

    def test_raw_median_hard_gate_still_reddens_with_recovery(self):
        warning = {"code": "SESSION_RESTARTED", "message": "rebuilt"}
        samples = self._samples([400.0, 400.0, 18800.0], event_index=3,
                                warnings=[warning])
        proc = self._measure(samples)
        self.assertEqual(proc["fast_path_auto"]["median"], 400.0)
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["median"], 400.0)
        passed, problems, _ = self._check(proc)
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_median_ms" for p in problems),
                        problems)

    def test_unexplained_slow_is_reported_and_excluded_but_not_alone_red(self):
        samples = self._samples([250.0, 250.0, 18800.0])
        proc = self._measure(samples)
        crash = proc["crash_recovery"]
        self.assertEqual(crash["event_count"], 0)
        self.assertEqual(crash["unexplained_slow_count"], 1)
        self.assertEqual(crash["excluded_sample_indices"], [3])
        self.assertTrue(samples[2]["unexplained_slow"])
        self.assertTrue(samples[2]["excluded_from_p95"])
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["p95"], 250.0)
        passed, problems, report = self._check(proc)
        self.assertTrue(passed, problems)
        self.assertTrue(any("1 次未解释慢样本" in line for line in report), report)

    def test_identity_change_without_evidence_is_confirmed_restart(self):
        samples = self._samples([250.0, 250.0, 18800.0], event_index=3,
                                identity_change=True)
        proc = self._measure(samples)
        crash = proc["crash_recovery"]
        self.assertEqual(crash["event_count"], 1)
        self.assertEqual(crash["events"][0]["basis"], "identity_change")
        self.assertEqual(crash["events"][0]["old_session_name"], "matlab-1")
        self.assertEqual(crash["events"][0]["new_session_name"], "matlab-2")
        self.assertEqual(crash["excluded_sample_indices"], [3])
        self.assertTrue(samples[2]["excluded_from_p95"])
        passed, problems, report = self._check(proc)
        self.assertTrue(passed, problems)
        self.assertTrue(any("判定依据=identity_change" in line for line in report),
                        report)

    def test_slow_with_recovery_evidence_is_suspected_restart(self):
        warning = {"code": "SESSION_RESTARTED", "message": "rebuilt"}
        samples = self._samples([250.0, 250.0, 18800.0], event_index=3,
                                warnings=[warning], identity_change=False)
        proc = self._measure(samples)
        crash = proc["crash_recovery"]
        self.assertEqual(crash["event_count"], 0)
        self.assertEqual(crash["suspected_count"], 1)
        self.assertEqual(crash["excluded_sample_indices"], [3])
        self.assertTrue(samples[2]["suspected_restart"])
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["p95"], 250.0)
        passed, problems, report = self._check(proc)
        self.assertTrue(passed, problems)
        self.assertTrue(any("1 次疑似重启" in line for line in report), report)

    def test_fewer_than_two_samples_after_exclusion_still_reddens(self):
        warning = {"code": "SESSION_RESTARTED", "message": "rebuilt"}
        samples = self._samples([18800.0, 250.0], event_index=1,
                                warnings=[warning])
        proc = self._measure(samples)
        self.assertEqual(proc["fast_path_auto_without_crash_recovery"]["n"], 1)
        passed, problems, _ = self._check(proc)
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_p95_samples"
                            for p in problems), problems)

    def test_proven_crash_failure_is_reported_but_not_alone_red(self):
        warning = {"code": "SESSION_RESTARTED", "message": "rebuilt"}
        error = {"code": "BACKEND_UNAVAILABLE",
                 "message": "Session is not available"}
        samples = self._samples([250.0, 18800.0, 250.0], event_index=2, rc=1,
                                warnings=[warning], error=error)
        proc = self._measure(samples)
        self.assertEqual(proc["fast_path_sample_errors"], 1)
        self.assertEqual(proc["fast_path_unexplained_sample_errors"], 0)
        self.assertEqual(proc["fast_path_samples_attempted"], 3)
        self.assertEqual(proc["fast_path_samples_not_attempted"], 0)
        self.assertEqual(proc["fast_path_auto"]["n"], 2)
        self.assertEqual(proc["crash_recovery"]["event_count"], 1)
        self.assertEqual(proc["crash_recovery"]["proven_recovery_failure_count"], 1)
        self.assertEqual(proc["crash_recovery"]["excluded_sample_count"], 0)
        self.assertFalse(samples[1]["excluded_from_p95"])
        passed, problems, report = self._check(proc)
        self.assertTrue(passed, problems)
        self.assertTrue(any("不单独判红" in line for line in report), report)

    def test_unexplained_sample_failure_still_reddens(self):
        samples = self._samples([250.0, 18800.0, 250.0], event_index=2, rc=1,
                                identity_change=False)
        proc = self._measure(samples)
        self.assertEqual(proc["fast_path_sample_errors"], 1)
        self.assertEqual(proc["fast_path_unexplained_sample_errors"], 1)
        self.assertEqual(proc["crash_recovery"]["proven_recovery_failure_count"], 0)
        passed, problems, _ = self._check(proc)
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_sample_errors"
                            for p in problems), problems)

    def test_provenance_can_prove_switch_when_snapshot_is_stale(self):
        old = self._identity("1", 101, 201, 3001)
        new = self._identity("2", 102, 202, 3002)
        sample = self._sample(1, 18800.0, old, old)
        sample["provenance_session"] = {
            "name": new["session"], "matlab_pid": new["matlab_pid"]}
        crash = ml._crash_recovery([sample])
        self.assertEqual(crash["event_count"], 1)
        self.assertEqual(crash["events"][0]["basis"], "identity_change")
        self.assertEqual(crash["events"][0]["new_session"]["matlab_pid"], 102)

    def test_baseline_uses_raw_median_and_filtered_p95(self):
        warning = {"code": "SESSION_RESTARTED", "message": "rebuilt"}
        samples = self._samples([250.0, 250.0, 18800.0], event_index=3,
                                warnings=[warning])
        proc = self._measure(samples)
        baseline = ml.build_baseline({"process": proc, "resources": {}})
        fast = baseline["thresholds"]["fast_path_ms"]
        self.assertEqual(fast["median"], 250.0)
        self.assertEqual(fast["p95"], 250.0)
        self.assertEqual(fast["p95_n"], 2)

    def test_warmup_failure_is_not_excused_by_recovery(self):
        warning = {"code": "SESSION_RESTARTED", "message": "rebuilt"}
        samples = self._samples([250.0, 250.0, 18800.0], event_index=3,
                                warnings=[warning])
        proc = self._measure(samples, warm_ok=False)
        passed, problems, _ = self._check(proc)
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "fast_path_warmup"
                            for p in problems), problems)

    def test_cli_wall_keeps_failed_stdout_and_success_list_separate(self):
        import subprocess as sp

        old = self._identity("1", 101, 201, 3001)
        new = self._identity("2", 102, 202, 3002)
        payload = {"ok": False, "warnings": [],
                   "error": {"code": "BACKEND_UNAVAILABLE",
                             "message": "Session is not available"}}
        proc = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 1,
            stdout=json.dumps(payload).encode("utf-8"), stderr=b"")
        with mock.patch.object(ml, "_session_snapshot", side_effect=[old, new]), \
                mock.patch.object(ml.subprocess, "run", return_value=proc):
            xs, peaks, samples = ml._cli_wall(
                ["run", "add_numbers"], 1, return_samples=True)
        self.assertEqual(xs, [], "失败耗时不能混入成功 stats")
        self.assertEqual(peaks, [])
        self.assertEqual(samples[0]["returncode"], 1)
        self.assertEqual(samples[0]["error"]["code"], "BACKEND_UNAVAILABLE")
        crash = ml._crash_recovery(samples)
        self.assertEqual(crash["event_count"], 1)
        self.assertEqual(crash["failed_sample_count"], 1)
        self.assertEqual(crash["excluded_sample_count"], 0)

    def test_cli_wall_continues_after_proven_crash_failure(self):
        import subprocess as sp

        old = self._identity("1", 101, 201, 3001)
        new = self._identity("2", 102, 202, 3002)
        failed = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 1,
            stdout=json.dumps({"ok": False, "warnings": [],
                               "error": {"code": "INTERNAL_ERROR",
                                         "message": "generic failure"}}
                              ).encode("utf-8"), stderr=b"")
        succeeded = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 0,
            stdout=json.dumps({"ok": True, "warnings": [], "error": None,
                               "provenance": {"session": {
                                   "name": new["session"],
                                   "matlab_pid": new["matlab_pid"]}}}
                              ).encode("utf-8"), stderr=b"")
        with mock.patch.object(ml, "_session_snapshot",
                               side_effect=[old, new, new]), \
                mock.patch.object(ml.subprocess, "run",
                                  side_effect=[failed, succeeded]):
            xs, _peaks, samples = ml._cli_wall(
                ["run", "add_numbers"], 2, return_samples=True)
        self.assertEqual(len(samples), 2, "已证明崩溃失败后必须继续采样")
        self.assertEqual(len(xs), 1, "只把恢复后的成功样本放入 stats")
        crash = ml._crash_recovery(samples)
        self.assertEqual(crash["event_count"], 1)
        self.assertEqual(crash["events"][0]["basis"], "identity_change")
        self.assertEqual(crash["proven_recovery_failure_count"], 1)
        self.assertEqual(crash["successful_sample_count"], 1)

    def test_cli_wall_reads_registry_n_plus_one_times(self):
        import subprocess as sp

        old = self._identity("1", 101, 201, 3001)
        new = self._identity("2", 102, 202, 3002)
        proc = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 0,
            stdout=json.dumps({"ok": True, "warnings": [], "error": None,
                               "provenance": {"session": {
                                   "name": new["session"],
                                   "matlab_pid": new["matlab_pid"]}}}).encode("utf-8"),
            stderr=b"")
        with mock.patch.object(ml, "_session_snapshot",
                               side_effect=[old, new, new, new]) as snapshot, \
                mock.patch.object(ml.subprocess, "run", return_value=proc):
            _xs, _peaks, samples = ml._cli_wall(
                ["run", "add_numbers"], 3, return_samples=True)
        self.assertEqual(snapshot.call_count, 4, "N 个样本只应读 N+1 次登记表")
        self.assertEqual(samples[1]["before"], samples[0]["after"])
        self.assertEqual(samples[2]["before"], samples[1]["after"])
        self.assertTrue(all(s["snapshot_error"] is None for s in samples))

    def test_empty_registry_identity_is_incomplete_and_reddens(self):
        import subprocess as sp

        empty = {"session": None, "matlab_pid": None,
                 "daemon_endpoint": {"port": 3001, "matlab_pid": None}}
        with mock.patch("matlab_cli.session.list_registered", return_value=[empty]):
            self.assertIsNone(ml._session_snapshot("MATLAB_missing"))
        proc = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 0,
            stdout=json.dumps({"ok": True, "warnings": [], "error": None}
                              ).encode("utf-8"), stderr=b"")
        errors = []
        with mock.patch("matlab_cli.session.list_registered", return_value=[empty]), \
                mock.patch.object(ml.subprocess, "run", return_value=proc):
            _xs, _peaks, samples = ml._cli_wall(
                ["run", "add_numbers"], 1, return_samples=True,
                measurement_errors=errors)
        self.assertEqual(errors, [])
        crash = ml._crash_recovery(samples)
        self.assertEqual(crash["event_count"], 0)
        self.assertEqual(crash["unconfirmed_count"], 1)
        self.assertTrue(crash["unconfirmed"][0]["identity_evidence_incomplete"])
        st = ml.stats([s["duration_ms"] for s in samples
                       if s.get("returncode") == 0], "ms")
        result = {"process": {
            "fast_path_warmup_ok": True,
            "fast_path_auto": st,
            "fast_path_auto_without_crash_recovery": st,
            "fast_path_sample_errors": 0,
            "crash_recovery": crash,
        }}
        passed, problems, _report = ml.check(result, self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "crash_identity_evidence_incomplete"
                            for p in problems), problems)

    def test_snapshot_read_failure_is_recorded_and_reddens(self):
        import subprocess as sp

        proc = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 0,
            stdout=json.dumps({"ok": True, "warnings": [], "error": None}
                              ).encode("utf-8"), stderr=b"")
        errors = []
        with mock.patch("matlab_cli.session.list_registered",
                        side_effect=PermissionError("registry busy")), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch.object(ml.subprocess, "run", return_value=proc):
            _xs, _peaks, samples = ml._cli_wall(
                ["run", "add_numbers"], 1, return_samples=True,
                measurement_errors=errors)
        self.assertEqual(len(errors), 2, "首样本前和样本后都要保留读取失败")
        self.assertEqual(samples[0]["snapshot_error"]["stage"], "read_registry")
        self.assertIn("registry busy",
                      samples[0]["snapshot_error"]["error"]["message"])
        crash = ml._crash_recovery(samples)
        self.assertEqual(crash["event_count"], 0)
        self.assertEqual(crash["unconfirmed_count"], 1)
        self.assertTrue(crash["unconfirmed"][0]["identity_evidence_incomplete"])
        st = {"n": 1, "median": 250.0, "p95": 250.0}
        result = {"process": {
            "fast_path_warmup_ok": True,
            "fast_path_auto": st,
            "fast_path_auto_without_crash_recovery": st,
            "fast_path_sample_errors": 0,
            "crash_recovery": crash,
        }, "measurement_errors": errors}
        passed, problems, report = ml.check(result, self._baseline())
        self.assertFalse(passed)
        checks = {p["check"] for p in problems}
        self.assertIn("measurement_error", checks)
        self.assertIn("crash_identity_evidence_incomplete", checks)
        self.assertIn("holder raw", "\n".join(report))


class TestFreshSession(unittest.TestCase):
    """fresh_session 只停显式私有 HOME，并等旧 MATLAB/holder 真正退场。"""

    def _entry(self):
        return {"session": "MATLAB_OLD", "matlab_pid": 101,
                "holder_pid": 201}

    def test_waits_for_delayed_old_pid_exit_before_ensure(self):
        from matlab_cli import session as session_mod

        state = {"alive": True}
        sleeps = []
        pid_checks = []

        def sleep(seconds):
            sleeps.append(seconds)
            state["alive"] = False

        def alive(pid):
            pid_checks.append(pid)
            return state["alive"]

        def ensure():
            self.assertFalse(state["alive"], "ensure_session 不能在旧 PID 仍存活时调用")
            return "MATLAB_NEW", "started"

        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")}), \
                mock.patch.object(ml, "_STARTED_SESSIONS", []), \
                mock.patch.object(session_mod, "list_registered",
                                  side_effect=lambda: ([self._entry()]
                                                       if state["alive"] else [])), \
                mock.patch.object(ml, "_shared_sessions_strict",
                                  side_effect=lambda: (["MATLAB_OLD"]
                                                       if state["alive"] else [])), \
                mock.patch.object(session_mod, "pid_alive", side_effect=alive), \
                mock.patch.object(session_mod, "ensure_session",
                                  side_effect=ensure) as ensure_session, \
                mock.patch.object(ml.subprocess, "run",
                                  return_value=subprocess.CompletedProcess(
                                      [], 0, stdout=b"", stderr=b"")), \
                mock.patch.object(ml.time, "sleep", side_effect=sleep):
            name = ml.fresh_session()
        self.assertEqual(name, "MATLAB_NEW")
        self.assertEqual(sleeps, [ml.FRESH_SESSION_POLL_INTERVAL_SEC])
        self.assertEqual(pid_checks, [101, 201, 101, 201])
        ensure_session.assert_called_once_with()

    def test_timeout_reports_session_pids_and_registry_state(self):
        from matlab_cli import session as session_mod
        from matlab_cli.errors import CliError

        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")}), \
                mock.patch.object(ml, "FRESH_SESSION_TIMEOUT_SEC", 0.0), \
                mock.patch.object(session_mod, "list_registered",
                                  return_value=[self._entry()]), \
                mock.patch.object(ml, "_shared_sessions_strict",
                                  return_value=["MATLAB_OLD"]), \
                mock.patch.object(session_mod, "pid_alive", return_value=True), \
                mock.patch.object(session_mod, "ensure_session") as ensure_session, \
                mock.patch.object(ml.subprocess, "run",
                                  return_value=subprocess.CompletedProcess(
                                      [], 0, stdout=b"", stderr=b"")):
            with self.assertRaises(CliError) as caught:
                ml.fresh_session()
        exc = caught.exception
        self.assertEqual(exc.code, "BACKEND_UNAVAILABLE")
        self.assertIn("MATLAB_OLD", exc.message)
        self.assertIn("0.000", exc.message)
        self.assertIn("101", exc.message)
        self.assertIn("201", exc.message)
        self.assertIn("登记表", exc.message)
        self.assertIn("共享列表", exc.message)
        self.assertEqual(exc.detail["registry_sessions"], ["MATLAB_OLD"])
        self.assertEqual(exc.detail["shared_sessions"], ["MATLAB_OLD"])
        ensure_session.assert_not_called()

    def test_stop_failure_is_readable_and_does_not_continue(self):
        from matlab_cli import session as session_mod
        from matlab_cli.errors import CliError

        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")}), \
                mock.patch.object(session_mod, "list_registered",
                                  return_value=[self._entry()]), \
                mock.patch.object(ml, "_shared_sessions_strict",
                                  return_value=["MATLAB_OLD"]), \
                mock.patch.object(session_mod, "pid_alive", return_value=True), \
                mock.patch.object(session_mod, "ensure_session") as ensure_session, \
                mock.patch.object(ml.subprocess, "run",
                                  return_value=subprocess.CompletedProcess(
                                      [], 1, stdout=b"", stderr=b"stop boom")):
            with self.assertRaises(CliError) as caught:
                ml.fresh_session()
        self.assertEqual(caught.exception.code, "BACKEND_UNAVAILABLE")
        self.assertIn("stop boom", caught.exception.message)
        self.assertIn("MATLAB_OLD", caught.exception.message)
        self.assertIn("仍存活 PID", caught.exception.message)
        ensure_session.assert_not_called()

    def test_slow_stop_does_not_consume_exit_wait_budget(self):
        from matlab_cli import session as session_mod

        clock = {"now": 0.0}
        state = {"alive": True}
        sleeps = []

        def stop(*_args, **_kwargs):
            clock["now"] += 5.0
            return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")

        def sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds
            state["alive"] = False

        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")}), \
                mock.patch.object(ml, "FRESH_SESSION_TIMEOUT_SEC", 1.0), \
                mock.patch.object(ml, "_STARTED_SESSIONS", []), \
                mock.patch.object(ml.time, "monotonic",
                                  side_effect=lambda: clock["now"]), \
                mock.patch.object(session_mod, "list_registered",
                                  side_effect=lambda: ([self._entry()]
                                                       if state["alive"] else [])), \
                mock.patch.object(ml, "_shared_sessions_strict",
                                  side_effect=lambda: (["MATLAB_OLD"]
                                                       if state["alive"] else [])), \
                mock.patch.object(session_mod, "pid_alive",
                                  side_effect=lambda _pid: state["alive"]), \
                mock.patch.object(session_mod, "ensure_session",
                                  return_value=("MATLAB_NEW", "started")) as ensure, \
                mock.patch.object(ml.subprocess, "run", side_effect=stop), \
                mock.patch.object(ml.time, "sleep", side_effect=sleep):
            name = ml.fresh_session()
        self.assertEqual(name, "MATLAB_NEW")
        self.assertEqual(sleeps, [ml.FRESH_SESSION_POLL_INTERVAL_SEC])
        ensure.assert_called_once_with()

    def test_poll_registry_failure_has_session_and_wait_context(self):
        from matlab_cli import session as session_mod
        from matlab_cli.errors import CliError

        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")}), \
                mock.patch.object(session_mod, "list_registered",
                                  side_effect=[[self._entry()],
                                               PermissionError("registry boom")]), \
                mock.patch.object(ml, "_shared_sessions_strict",
                                  return_value=["MATLAB_OLD"]), \
                mock.patch.object(session_mod, "pid_alive", return_value=True), \
                mock.patch.object(session_mod, "ensure_session") as ensure, \
                mock.patch.object(ml.subprocess, "run",
                                  return_value=subprocess.CompletedProcess(
                                      [], 0, stdout=b"", stderr=b"")):
            with self.assertRaises(CliError) as caught:
                ml.fresh_session()
        self.assertEqual(caught.exception.code, "BACKEND_UNAVAILABLE")
        self.assertIn("读取旧会话退场状态失败", caught.exception.message)
        self.assertIn("registry boom", caught.exception.message)
        self.assertIn("MATLAB_OLD", caught.exception.message)
        self.assertIn("已等待", caught.exception.message)
        self.assertEqual(caught.exception.detail["status_error"], "registry boom")
        ensure.assert_not_called()

    def test_initial_registry_failure_has_home_and_zero_wait_context(self):
        from matlab_cli import session as session_mod
        from matlab_cli.errors import CliError

        home = os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": home}), \
                mock.patch.object(session_mod, "list_registered",
                                  side_effect=PermissionError("initial registry boom")), \
                mock.patch.object(ml, "_shared_sessions_strict", return_value=[]), \
                mock.patch.object(session_mod, "ensure_session") as ensure, \
                mock.patch.object(ml.subprocess, "run") as run:
            with self.assertRaises(CliError) as caught:
                ml.fresh_session()
        exc = caught.exception
        self.assertEqual(exc.code, "BACKEND_UNAVAILABLE")
        self.assertIn("读取初始会话登记表失败", exc.message)
        self.assertIn("initial registry boom", exc.message)
        self.assertEqual(exc.detail["matlab_cli_home"], home)
        self.assertEqual(exc.detail["waited_seconds"], 0.0)
        self.assertEqual(exc.detail["status_error"], "initial registry boom")
        ensure.assert_not_called()
        run.assert_not_called()

    def test_shared_engine_failure_fails_fresh_before_ensure(self):
        import types
        from matlab_cli import session as session_mod
        from matlab_cli.errors import CliError

        fake_engine = types.ModuleType("matlab.engine")

        def find_matlab():
            raise RuntimeError("engine boom")

        fake_engine.find_matlab = find_matlab
        fake_matlab = types.ModuleType("matlab")
        fake_matlab.engine = fake_engine
        home = os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": home}), \
                mock.patch.object(session_mod, "list_registered", return_value=[]), \
                mock.patch.object(session_mod, "ensure_session") as ensure, \
                mock.patch.object(ml.subprocess, "run") as run, \
                mock.patch.dict(sys.modules, {"matlab": fake_matlab,
                                              "matlab.engine": fake_engine}):
            with self.assertRaises(CliError) as caught:
                ml.fresh_session()
        exc = caught.exception
        self.assertEqual(exc.code, "BACKEND_UNAVAILABLE")
        self.assertIn("engine boom", exc.message)
        self.assertEqual(exc.detail["matlab_cli_home"], home)
        self.assertEqual(exc.detail["waited_seconds"], 0.0)
        self.assertIn("engine boom", exc.detail["status_error"])
        ensure.assert_not_called()
        run.assert_not_called()

    def test_requires_explicit_private_home(self):
        from matlab_cli.errors import CliError

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(ml.subprocess, "run") as run:
            with self.assertRaises(CliError) as caught:
                ml.fresh_session()
        self.assertEqual(caught.exception.code, "BACKEND_UNAVAILABLE")
        self.assertIn("MATLAB_CLI_HOME", caught.exception.message)
        run.assert_not_called()

    def test_refuses_unmanaged_shared_session(self):
        from matlab_cli import session as session_mod
        from matlab_cli.errors import CliError

        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-fresh-test")}), \
                mock.patch.object(session_mod, "list_registered", return_value=[]), \
                mock.patch.object(ml, "_shared_sessions_strict",
                                  return_value=["MATLAB_OTHER_HOME"]), \
                mock.patch.object(ml.subprocess, "run") as run:
            with self.assertRaises(CliError) as caught:
                ml.fresh_session()
        self.assertEqual(caught.exception.code, "BACKEND_UNAVAILABLE")
        self.assertIn("MATLAB_OTHER_HOME", caught.exception.message)
        run.assert_not_called()


class TestMeasurementFailures(unittest.TestCase):
    """阶段异常必须进入 JSON/护栏，不能冒 traceback。"""

    def _process(self):
        st = {"n": 20, "median": 250.0, "p95": 300.0}
        return {
            "fast_path_auto": st,
            "fast_path_auto_without_crash_recovery": st,
            "cold_path_batch": {"n": 2, "median": 15000.0, "p95": 16000.0},
            "fast_path_warmup_ok": True,
            "fast_path_sample_errors": 0,
            "fast_path_unexplained_sample_errors": 0,
            "fast_path_samples_not_attempted": 0,
            "crash_recovery": {"event_count": 0, "events": [],
                               "unconfirmed_count": 0, "unconfirmed": []},
        }

    def _baseline(self):
        return {"schema_version": "2.0", "thresholds": {
            "fast_path_ms": {"n": 20, "median": 250.0, "p95": 300.0,
                             "median_max_factor": 1.2,
                             "p95_max_factor": 1.5},
            "cold_path_ms": {"n": 2, "median": 15000.0, "p95": 16000.0,
                             "median_max_factor": 1.3,
                             "p95_max_factor": 1.5},
            "bigdata_file_wall_ms": {},
        }}

    def test_main_catches_every_measurement_stage_and_prints_json(self):
        from matlab_cli.errors import CliError

        output = io.StringIO()
        with mock.patch.object(sys, "argv", [MEASURE]), \
                mock.patch.object(ml, "pre_existing_sessions", return_value=set()), \
                mock.patch.object(ml, "ensure_session", side_effect=CliError(
                    "BACKEND_UNAVAILABLE", "会话 holder 进程已退出（返回码 5）")), \
                mock.patch.object(ml, "measure_process",
                                  side_effect=RuntimeError("process boom")), \
                mock.patch.object(ml, "measure_transport",
                                  side_effect=RuntimeError("transport boom")), \
                mock.patch.object(ml, "measure_resources",
                                  side_effect=RuntimeError("resources boom")), \
                mock.patch.object(ml, "measure_bigdata",
                                  side_effect=RuntimeError("bigdata boom")), \
                mock.patch.object(ml, "measure_stability",
                                  side_effect=RuntimeError("stability boom")), \
                mock.patch.object(ml, "recycle_ours", return_value=[]), \
                mock.patch.object(ml, "_matlab_process_count", return_value=0), \
                mock.patch.object(ml, "build_baseline", return_value={}), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw\nline2"), \
                contextlib.redirect_stdout(output):
            code = ml.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        errors = payload["measurement_errors"]
        self.assertEqual({item["stage"] for item in errors}, {
            "ensure_session", "measure_process", "measure_transport",
            "measure_resources", "measure_bigdata", "measure_stability",
        })
        for item in errors:
            self.assertIn("session", item)
            self.assertIn("code", item["error"])
            self.assertIn("message", item["error"])
            expected_code = ("BACKEND_UNAVAILABLE"
                             if item["stage"] == "ensure_session"
                             else "INTERNAL_ERROR")
            self.assertEqual(item["error"]["code"], expected_code)
            self.assertEqual(item["holder_log_tail"], "holder raw\nline2")
            self.assertTrue(item["explanation"])

    def test_json_option_without_path_is_usage_error(self):
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", [MEASURE, "--json"]), \
                contextlib.redirect_stderr(stderr):
            code = ml.main()
        self.assertEqual(code, 2)
        self.assertIn("--json", stderr.getvalue())

    def test_build_baseline_failure_is_reported_in_json(self):
        output = io.StringIO()
        with mock.patch.object(sys, "argv", [MEASURE, "--quick"]), \
                mock.patch.object(ml, "pre_existing_sessions", return_value=set()), \
                mock.patch.object(ml, "ensure_session",
                                  return_value=("MATLAB_test", False)), \
                mock.patch.object(ml, "measure_process", return_value=self._process()), \
                mock.patch.object(ml, "measure_transport", return_value={}), \
                mock.patch.object(ml, "measure_resources", return_value={}), \
                mock.patch.object(ml, "recycle_ours", return_value=[]), \
                mock.patch.object(ml, "_matlab_process_count", return_value=0), \
                mock.patch.object(ml, "build_baseline",
                                  side_effect=RuntimeError("baseline boom")), \
                contextlib.redirect_stdout(output):
            code = ml.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(payload["measurement_errors"][-1]["stage"],
                         "build_baseline")
        self.assertEqual(payload["measurement_errors"][-1]["error"]["code"],
                         "INTERNAL_ERROR")

    def test_serialization_failure_falls_back_to_complete_json(self):
        output = io.StringIO()
        with mock.patch.object(sys, "argv", [MEASURE, "--quick"]), \
                mock.patch.object(ml, "pre_existing_sessions", return_value=set()), \
                mock.patch.object(ml, "ensure_session",
                                  return_value=("MATLAB_test", False)), \
                mock.patch.object(ml, "measure_process", return_value=self._process()), \
                mock.patch.object(ml, "measure_transport",
                                  return_value={"bad": object()}), \
                mock.patch.object(ml, "measure_resources", return_value={}), \
                mock.patch.object(ml, "recycle_ours", return_value=[]), \
                mock.patch.object(ml, "_matlab_process_count", return_value=0), \
                mock.patch.object(ml, "build_baseline", return_value={}), \
                contextlib.redirect_stdout(output):
            code = ml.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(payload["measurement_errors"][-1]["stage"],
                         "serialize_report")
        self.assertIsInstance(payload["transport"]["bad"], str)

    def test_report_write_failure_returns_two_without_traceback(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", [MEASURE, "--quick", "--json", "out.json"]), \
                mock.patch.object(ml, "pre_existing_sessions", return_value=set()), \
                mock.patch.object(ml, "ensure_session",
                                  return_value=("MATLAB_test", False)), \
                mock.patch.object(ml, "measure_process", return_value=self._process()), \
                mock.patch.object(ml, "measure_transport", return_value={}), \
                mock.patch.object(ml, "measure_resources", return_value={}), \
                mock.patch.object(ml, "recycle_ours", return_value=[]), \
                mock.patch.object(ml, "_matlab_process_count", return_value=0), \
                mock.patch.object(ml, "build_baseline", return_value={}), \
                mock.patch("builtins.open", side_effect=OSError("disk boom")), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = ml.main()
        self.assertEqual(code, 2)
        self.assertIn("measurement_errors", json.loads(stdout.getvalue()))
        self.assertIn("disk boom", stderr.getvalue())

    def test_main_bigdata_fresh_session_failures_are_reported_and_red(self):
        import types
        from matlab_cli.errors import CliError

        fake_engine = types.ModuleType("matlab.engine")
        fake_engine.find_matlab = lambda: []
        fake_matlab = types.ModuleType("matlab")
        fake_matlab.engine = fake_engine
        output = io.StringIO()
        with mock.patch.object(sys, "argv", [MEASURE]), \
                mock.patch.object(ml, "pre_existing_sessions", return_value=set()), \
                mock.patch.object(ml, "ensure_session",
                                  return_value=("MATLAB_test", False)), \
                mock.patch.object(ml, "measure_process", return_value=self._process()), \
                mock.patch.object(ml, "measure_transport", return_value={}), \
                mock.patch.object(ml, "measure_resources", return_value={}), \
                mock.patch.object(ml, "fresh_session", side_effect=CliError(
                    "BACKEND_UNAVAILABLE", "会话 holder 进程已退出（返回码 5）")), \
                mock.patch.object(ml, "measure_stability", return_value={}), \
                mock.patch.object(ml, "recycle_ours", return_value=[]), \
                mock.patch.object(ml, "_matlab_process_count", return_value=0), \
                mock.patch.object(ml, "build_baseline", return_value={}), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch.dict(sys.modules, {"matlab": fake_matlab,
                                              "matlab.engine": fake_engine}), \
                contextlib.redirect_stdout(output):
            code = ml.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        errors = payload["measurement_errors"]
        self.assertEqual(len(errors), len(ml.BIG_SIZES))
        self.assertEqual({item["size"] for item in errors}, set(ml.BIG_SIZES))
        self.assertTrue(all(item["stage"] == "measure_bigdata_size"
                            for item in errors))
        self.assertTrue(all(item["holder_log_tail"] == "holder raw"
                            for item in errors))
        passed, problems, _report = ml.check(payload, self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "measurement_error"
                            for p in problems), problems)

    def test_bigdata_continues_after_one_scale_subprocess_failure(self):
        import subprocess as sp
        import types

        fake_engine = types.ModuleType("matlab.engine")
        fake_engine.find_matlab = lambda: []
        fake_matlab = types.ModuleType("matlab")
        fake_matlab.engine = fake_engine
        succeeded = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 0, stdout=b"", stderr=b"")
        errors = []
        with mock.patch.object(ml, "fresh_session",
                               side_effect=["MATLAB_10", "MATLAB_20"]), \
                mock.patch.object(ml, "matlab_pid", return_value=None), \
                mock.patch.object(ml.subprocess, "run",
                                  side_effect=[OSError("spawn failed"),
                                               succeeded, succeeded]) as run, \
                mock.patch("matlab_cli.procstat.process_stats_handle",
                           return_value={"peak_rss_mb": None}), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch.dict(sys.modules, {"matlab": fake_matlab,
                                              "matlab.engine": fake_engine}):
            out = ml.measure_bigdata(
                sizes=(10, 20), repeats=1, measurement_errors=errors)
        self.assertEqual(run.call_count, 3,
                         "首规模预热失败停一次，第二规模预热+样本共两次")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["stage"], "measure_bigdata_size")
        self.assertEqual(errors[0]["size"], 10)
        self.assertEqual(errors[0]["session"], "MATLAB_10")
        self.assertEqual(errors[0]["holder_log_tail"], "holder raw")
        self.assertIn("measurement_error", out["sizes"]["10"])
        self.assertEqual(out["sizes"]["20"]["file_channel"]["wall"]["n"], 1)

    def test_bigdata_continues_after_one_scale_fresh_session_failure(self):
        import subprocess as sp
        import types
        from matlab_cli.errors import CliError

        fake_engine = types.ModuleType("matlab.engine")
        fake_engine.find_matlab = lambda: []
        fake_matlab = types.ModuleType("matlab")
        fake_matlab.engine = fake_engine
        proc = sp.CompletedProcess(
            ["python", "-m", "matlab_cli"], 0, stdout=b"", stderr=b"")
        errors = []
        with mock.patch.object(ml, "fresh_session", side_effect=[
                CliError("BACKEND_UNAVAILABLE", "holder exited"), "MATLAB_ok"]), \
                mock.patch.object(ml, "matlab_pid", return_value=None), \
                mock.patch.object(ml.subprocess, "run", return_value=proc), \
                mock.patch("matlab_cli.procstat.process_stats_handle",
                           return_value={"peak_rss_mb": None}), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch.dict(sys.modules, {"matlab": fake_matlab,
                                              "matlab.engine": fake_engine}):
            out = ml.measure_bigdata(
                sizes=(10, 20), repeats=1, measurement_errors=errors)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["size"], 10)
        self.assertEqual(errors[0]["holder_log_tail"], "holder raw")
        self.assertEqual(set(out["sizes"]), {"10", "20"})
        self.assertEqual(out["sizes"]["20"]["file_channel"]["wall"]["n"], 1)

    def test_bigdata_warms_once_before_three_samples(self):
        succeeded = subprocess.CompletedProcess(
            ["python", "-m", "matlab_cli"], 0, stdout=b"", stderr=b"")
        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch.object(ml, "matlab_pid", return_value=None), \
                mock.patch.object(ml.subprocess, "run",
                                  return_value=succeeded) as run, \
                mock.patch("matlab_cli.procstat.process_stats_handle",
                           return_value={"peak_rss_mb": None}):
            size_out, _pid = ml._measure_bigdata_size(tmpdir, 10, 3)
        self.assertEqual(run.call_count, 4, "一次预热 + 三次正式样本")
        self.assertEqual(size_out["file_channel"]["wall"]["n"], 3)
        self.assertIsNotNone(size_out["file_channel"]["warmup_ms"])

    def test_bigdata_warmup_failure_is_reported_and_red(self):
        import types

        fake_engine = types.ModuleType("matlab.engine")
        fake_engine.find_matlab = lambda: []
        fake_matlab = types.ModuleType("matlab")
        fake_matlab.engine = fake_engine
        failed = subprocess.CompletedProcess(
            ["python", "-m", "matlab_cli"], 1, stdout=b"", stderr=b"warmup boom")
        errors = []
        with mock.patch.object(ml, "fresh_session", return_value="MATLAB_big"), \
                mock.patch.object(ml, "matlab_pid", return_value=None), \
                mock.patch.object(ml.subprocess, "run",
                                  return_value=failed) as run, \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch.dict(sys.modules, {"matlab": fake_matlab,
                                              "matlab.engine": fake_engine}):
            out = ml.measure_bigdata(
                sizes=(10,), repeats=3, measurement_errors=errors)
        self.assertEqual(run.call_count, 1, "预热失败后不能取正式样本")
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["stage"], "measure_bigdata_size")
        self.assertEqual(errors[0]["error"]["code"], "BACKEND_UNAVAILABLE")
        self.assertIn("warmup boom", errors[0]["error"]["message"])
        self.assertIn("measurement_error", out["sizes"]["10"])
        result = {"process": self._process(), "bigdata": out,
                  "measurement_errors": errors}
        passed, problems, _report = ml.check(result, self._baseline())
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "measurement_error"
                            for p in problems), problems)


class TestWarmupRetry(unittest.TestCase):
    """预热重试逻辑（合成数据，不碰 MATLAB）。

    实测背景（2026-11-30 基线重测第一轮）：并行线的 measure-latency 恰好
    在预热瞬间 recycle 掉共享会话 ⇒ 单次预热调用失败。预热的职责就是吸收
    这类一次性成本，所以重试；**次次都失败**才让 --check 显式红。
    """

    def _run_with(self, returncodes):
        import subprocess as sp
        from unittest import mock

        def fake_run(cmd, **kw):
            rc = returncodes.pop(0) if returncodes else 0
            return sp.CompletedProcess(cmd, rc, stdout=b"", stderr=b"boom")

        with mock.patch.object(sp, "run", fake_run):
            result = ml.warmup_fast_path()
        return result

    def test_retry_until_success(self):
        ms, ok, attempts, err = self._run_with([1, 1, 0])
        self.assertTrue(ok)
        self.assertEqual(attempts, 3, "前两次失败后第三次必须成功")
        self.assertEqual(err, "")

    def test_all_attempts_fail_is_explicit(self):
        ms, ok, attempts, err = self._run_with([1, 1, 1])
        self.assertFalse(ok)
        self.assertEqual(attempts, ml.WARMUP_ATTEMPTS)
        self.assertIn("boom", err, "最后一次失败的 stderr 要留痕（可诊断）")


@unittest.skipUnless(os.environ.get("MATLAB_CLI_PERF_GUARD") == "1",
                     "需要 MATLAB_CLI_PERF_GUARD=1（会真起 MATLAB，且要几分钟）")
class TestPerfGuardExecutable(unittest.TestCase):
    """**真跑**护栏：measure-latency.py --check 超标就非零退出。"""

    def _run_check(self, baseline=None):
        cmd = [sys.executable, MEASURE, "--check", "--quick"]
        if baseline:
            # --baseline 指向**副本** ⇒ 仓库里的基线文件零改动（S10）
            cmd += ["--baseline", baseline]
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=support.REPO_ROOT, env=support.cli_env(), timeout=1800)

    def test_check_passes_on_current_code(self):
        proc = self._run_check()
        self.assertEqual(
            proc.returncode, 0,
            "性能回归护栏不通过：%s" % proc.stdout.decode("utf-8", "replace")[-2000:])

    def test_injected_regression_must_fail(self):
        """**CLI 级注入式负例**：把基线 fast_path 中位数改严到 1 ms，
        --check 必须非零退出、打印超标明细。

        **S10：绝不改仓库里的基线文件**——把基线**复制**到临时目录再改副本，
        用 `--baseline` 指过去 ⇒ tools/perf-baseline.json **零改动**。
        （改前是"改仓库文件 → finally 写回原文"：中途崩/被杀就留下脏文件，
        且并行跑测试时另一个进程会读到被改严的基线 ⇒ 假红。）
        """
        before = support.sha256_of(BASELINE)
        tmp_dir = tempfile.mkdtemp(prefix="matlab-cli-baseline-",
                                   dir=support._tmp_root())
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        copy_path = os.path.join(tmp_dir, "perf-baseline.json")
        shutil.copyfile(BASELINE, copy_path)
        with open(copy_path, "r", encoding="utf-8") as f:
            base = json.load(f)
        base["thresholds"]["fast_path_ms"]["median"] = 1.0
        with open(copy_path, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False, indent=2)
        proc = self._run_check(baseline=copy_path)
        out = proc.stdout.decode("utf-8", "replace")
        self.assertNotEqual(proc.returncode, 0,
                            "注入劣化后 --check 竟然通过了：%s" % out[-1500:])
        self.assertIn("不通过", out)
        self.assertIn("fast_path_median_ms", out)
        self.assertIn("硬门禁", out)
        # 仓库里的基线文件必须**逐字节未变**
        self.assertEqual(before, support.sha256_of(BASELINE),
                         "护栏测试污染了仓库里的 tools/perf-baseline.json")

    def test_check_passes_after_restore(self):
        """复原后必须通过（注入式负例的另一半）。"""
        proc = self._run_check()
        self.assertEqual(
            proc.returncode, 0,
            "复原后护栏不通过：%s" % proc.stdout.decode("utf-8", "replace")[-2000:])


if __name__ == "__main__":
    unittest.main()

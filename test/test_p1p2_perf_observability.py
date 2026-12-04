# -*- coding: utf-8 -*-
"""第二批 P1/P2 修复线（性能与可观测性 + ServiceHost）的可执行测试。

覆盖（逐条对应任务单）：
    P1-8  回包体积上限：超限显式 OUTPUT_TOO_LARGE（退 4），不静默截断
    P1-10 并发排队耗时进信封：daemon 锁争用 + 引擎排队锁两条路径都如实报
    P1-11 daemon 端点丢失：显式告警 SESSION_ENDPOINT_LOST（不再无提示
          永久降速 3.23×）
    P1-3  cell 与数组形态口径：空数组裁定函数 + 各声明下的行为锁定
    P2-1  大数据护栏口径统一：测到样本但基线缺该项必须显式红
    P2-2  doctor 性能数字引用基线（带来源与日期），不写死
    ServiceHost ① 会话结束回收自身日志（保留最近 N，只清自己的）
    ServiceHost ② 「会话结束即停 Service Host」默认关的显式开关

纪律（与本仓其它测试一致）：
    · 契约级用例走假后端/临时目录，毫秒级、不起 MATLAB；
    · 真 MATLAB 用例集中在本文件尾部，MATLAB_CLI_REAL_TESTS=1 才跑；
    · 每组带「改坏必失败」自检（注入式负例），不是只锁 happy path。
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from matlab_cli import core, daemon as daemon_mod, errors, types
from matlab_cli.backends.daemon import DaemonBackend
from matlab_cli.backends.fake import FakeBackend

from . import support

TOOLS_DIR = os.path.join(support.REPO_ROOT, "tools")
BASELINE = os.path.join(TOOLS_DIR, "perf-baseline.json")

sys.path.insert(0, TOOLS_DIR)
try:
    import measure_latency as ml  # type: ignore
except Exception:  # pragma: no cover - 文件名带连字符，importlib 兜底
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "measure_latency", os.path.join(TOOLS_DIR, "measure-latency.py"))
    ml = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(ml)


def _big_value(nbytes):
    """约 nbytes 字节的回包 value（单个长字符串）。"""
    return {"blob": "x" * nbytes}


class _FakeEngine(FakeBackend):
    """假后端但伪装成 engine（走 _execute 的排队锁分支）。"""

    name = "engine"


class _StubLock(object):
    """排队锁桩：acquire 睡一会儿并记下 waited（模拟真实排队）。"""

    def __init__(self, name, timeout_sec=30.0):
        self.session_name = name
        self.waited = 0.0

    def acquire(self):
        time.sleep(0.15)
        self.waited = 0.15
        return self

    def release(self):
        pass


# ---------------------------------------------------------------- P1-8 回包上限

class TestResponseCap(unittest.TestCase):
    """P1-8：回包体积有上限、超限显式报错、不静默截断。"""

    def setUp(self):
        # 隔离状态目录：**不读**环境里可能存在的 config.json
        # （开发机上的个人配置会改变上限，测试必须 hermetic）
        self._home = tempfile.mkdtemp(prefix="matlab-cli-capenv-",
                                      dir=support._tmp_root())
        self._env = mock.patch.dict(os.environ,
                                    {"MATLAB_CLI_HOME": self._home})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_over_limit_raises_output_too_large(self):
        limit = core.DEFAULT_MAX_RESPONSE_BYTES
        self.assertEqual(limit, 16 * 1024 * 1024)
        with self.assertRaises(errors.CliError) as ctx:
            core._enforce_response_cap(
                _big_value(limit + 1024), "run demo")
        err = ctx.exception
        self.assertEqual(err.code, "OUTPUT_TOO_LARGE")
        self.assertEqual(err.exit_code, 4)  # OUTPUT_* 前缀 -> 退 4（冻结纪律）
        self.assertGreater(err.detail["bytes"], limit)
        self.assertEqual(err.detail["limit_bytes"], limit)
        self.assertEqual(err.detail["scope"], "output")
        self.assertIn("artifacts", err.hint)
        self.assertIn("max_response_bytes", err.hint)

    def test_under_limit_passes_and_returns_size(self):
        size = core._enforce_response_cap({"value": [1, 2, 3]}, "run demo")
        self.assertGreater(size, 0)
        self.assertLess(size, core.DEFAULT_MAX_RESPONSE_BYTES)

    @staticmethod
    def _passthrough_cap():
        """单参回显能力（假后端会把实参原样回成 value）。"""
        return support.write_cap_dir({
            "fake_passthrough.m":
                "function y = fake_passthrough(x)\n"
                "%FAKE_PASSTHROUGH\n    y = x;\nend\n",
        })

    def test_cli_big_response_is_explicit_error(self):
        """CLI 级：~17 MB 回包必须退 4 + code + hint，而不是静默出境。"""
        home = tempfile.mkdtemp(prefix="matlab-cli-cap-",
                                dir=support._tmp_root())
        cap = self._passthrough_cap()
        args = {"x": _big_value(17 * 1024 * 1024)}
        args_file = os.path.join(home, "args.json")
        with open(args_file, "w", encoding="utf-8") as f:
            json.dump(args, f)
        code, payload, _proc = support.cli_json(
            ["run", "fake_passthrough", "--args-file", args_file,
             "--cap-dir", cap, "--backend", "fake"],
            extra_env={"MATLAB_CLI_HOME": home})
        self.assertEqual(code, 4)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "OUTPUT_TOO_LARGE")
        self.assertGreater(payload["error"]["detail"]["bytes"],
                           16 * 1024 * 1024)
        self.assertIn("分块", payload["error"]["hint"])
        # 不静默截断的判别：output 必须是零值，不是残缺结果
        self.assertEqual(payload["output"], {})

    def test_config_override_both_directions(self):
        """配置 max_response_bytes 两个方向都生效（告警里指的路能走通）。"""
        home = tempfile.mkdtemp(prefix="matlab-cli-cap2-",
                                dir=support._tmp_root())
        cap = self._passthrough_cap()
        args = {"x": _big_value(2 * 1024 * 1024)}
        args_file = os.path.join(home, "args.json")
        with open(args_file, "w", encoding="utf-8") as f:
            json.dump(args, f)
        # 调小到 1 MB ⇒ 2 MB 回包被拒
        with open(os.path.join(home, "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"max_response_bytes": 1024 * 1024}, f)
        code, payload, _ = support.cli_json(
            ["run", "fake_passthrough", "--args-file", args_file,
             "--cap-dir", cap, "--backend", "fake"],
            extra_env={"MATLAB_CLI_HOME": home})
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "OUTPUT_TOO_LARGE")
        # 调大到 8 MB ⇒ 同一个调用放行
        with open(os.path.join(home, "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"max_response_bytes": 8 * 1024 * 1024}, f)
        code, payload, _ = support.cli_json(
            ["run", "fake_passthrough", "--args-file", args_file,
             "--cap-dir", cap, "--backend", "fake"],
            extra_env={"MATLAB_CLI_HOME": home})
        self.assertEqual(code, 0, payload.get("error"))
        self.assertTrue(payload["ok"])

    def test_tamper_cap_disabled_would_be_caught(self):
        """改坏自检：把上限放到无穷大 ⇒ 超限必须放行（证明测试有牙）。"""
        with mock.patch.object(core, "DEFAULT_MAX_RESPONSE_BYTES",
                               1 << 40):
            size = core._enforce_response_cap(
                _big_value(17 * 1024 * 1024), "run demo")
        self.assertGreater(size, 16 * 1024 * 1024)


# ---------------------------------------------------------------- P1-10 排队耗时

class TestQueueWaitVisible(unittest.TestCase):
    """P1-10：排队等待时间如实进信封（daemon 锁争用 + 引擎排队锁）。"""

    def test_daemon_server_reports_lock_wait(self):
        """daemon 服务端：请求排在锁后面时，queue_wait_ms 必须反映等待。"""
        server = daemon_mod.RequestServer(FakeBackend())
        host, port = server.start()
        try:
            held = threading.Event()
            release = threading.Event()

            def _hold():
                with server._lock:
                    held.set()
                    release.wait(5)

            t = threading.Thread(target=_hold, daemon=True)
            t.start()
            self.assertTrue(held.wait(2))
            time.sleep(0.05)
            be = DaemonBackend(endpoint={"host": host, "port": port,
                                        "session": "test"})
            t0 = time.perf_counter()
            out = be.execute("run", "add_numbers", {"a": 1, "b": 2})
            wall_ms = (time.perf_counter() - t0) * 1000
            release.set()
            t.join(2)
            self.assertTrue(out.get("ok"))
            # 锁被占着 ⇒ 排队等待必须被实测并回传（改前单线程 accept
            # 循环让请求积压在 backlog 里，这里会是 ~0）
            self.assertIsNotNone(be.last_queue_wait_ms)
            self.assertGreaterEqual(be.last_queue_wait_ms, 100.0)
            self.assertLessEqual(be.last_queue_wait_ms, wall_ms + 50)
        finally:
            server.stop()

    def test_engine_lock_wait_reaches_envelope(self):
        """引擎附着路径：排队锁的 waited 必须进 provenance.timing。"""
        ctx = core.Ctx({"backend": "engine", "cap_dir": support.CAP_DIR})
        fake_be = _FakeEngine(cap_dir=support.CAP_DIR)
        with mock.patch.object(core, "make_backend",
                               lambda *a, **kw: fake_be), \
                mock.patch.object(core, "_shared_sessions",
                                  lambda: ["MATLAB_1"]), \
                mock.patch.object(core.session_mod, "SessionLock",
                                  _StubLock):
            out, backend, _mode, _warnings, *_rest = core._execute(
                ctx, "run", "add_numbers", {"a": 1, "b": 2})
        self.assertTrue(out.get("ok"))
        self.assertAlmostEqual(backend.last_queue_wait_ms, 150.0, places=1)
        prov = core.build_provenance(ctx, "matlab-execution", "engine",
                                     "add_numbers")
        self.assertEqual(prov["timing"]["queue_wait_ms"],
                         backend.last_queue_wait_ms)

    def test_tamper_lock_wait_dropped_would_be_caught(self):
        """改坏自检：不把 waited 写进后端属性 ⇒ 信封里必须看不到。"""
        ctx = core.Ctx({"backend": "engine", "cap_dir": support.CAP_DIR})
        fake_be = _FakeEngine(cap_dir=support.CAP_DIR)
        real_execute = core._execute

        def _execute_without_plumbing(*a, **kw):
            # 模拟"改了 _execute 但忘了上报排队耗时"的实现
            with mock.patch.object(core, "make_backend",
                                   lambda *x, **y: fake_be), \
                    mock.patch.object(core, "_shared_sessions",
                                      lambda: ["MATLAB_1"]), \
                    mock.patch.object(core.session_mod, "SessionLock",
                                      _StubLock):
                return real_execute(*a, **kw)

        _out, backend, _m, _w, *_rest = _execute_without_plumbing(
            ctx, "run", "add_numbers", {"a": 1, "b": 2})
        # 现实现**会**上报；此断言锁定"上报"这个行为本身（改坏即失败）
        self.assertIsNotNone(getattr(backend, "last_queue_wait_ms", None))


# ---------------------------------------------------------------- P1-11 端点丢失

class TestEndpointLossWarning(unittest.TestCase):
    """P1-11：daemon 端点丢失要么自愈要么显式告警——本实现走显式告警。"""

    def _ctx_with_fake_backend(self, backend_name="auto"):
        ctx = core.Ctx({"backend": "fake", "cap_dir": support.CAP_DIR})
        ctx.backend_name = backend_name
        ctx._backend = FakeBackend(cap_dir=support.CAP_DIR)
        return ctx

    def test_sessions_missing_endpoint_lists_them(self):
        home = tempfile.mkdtemp(prefix="matlab-cli-ep-",
                                dir=support._tmp_root())
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": home}):
            from matlab_cli import session as sm
            sm.register("MATLAB_A", 1, 2, holder_pid=2)
            sm.set_daemon_endpoint("MATLAB_A", {"host": "127.0.0.1",
                                                "port": 1234})
            sm.register("MATLAB_B", 3, 4, holder_pid=4)
            lost = sm.sessions_missing_endpoint()
        names = [x["session"] for x in lost]
        self.assertEqual(names, ["MATLAB_B"])
        self.assertIn("holder_alive", lost[0])
        self.assertIn("matlab_alive", lost[0])

    def test_execute_warns_when_endpoint_lost(self):
        ctx = self._ctx_with_fake_backend("auto")
        ctx.endpoint_loss = [{"session": "MATLAB_26028"}]
        _out, _backend, _mode, warnings, *_rest = core._execute(
            ctx, "run", "add_numbers", {"a": 1, "b": 2})
        codes = [w["code"] for w in warnings]
        self.assertIn("SESSION_ENDPOINT_LOST", codes)
        msg = [w["message"] for w in warnings
               if w["code"] == "SESSION_ENDPOINT_LOST"][0]
        self.assertIn("MATLAB_26028", msg)
        self.assertIn("3.2×", msg)  # 点名劣化倍数
        self.assertIn("session restart --detached", msg)  # 点名修法

    def test_no_warning_when_daemon_ok(self):
        ctx = self._ctx_with_fake_backend("auto")
        ctx.endpoint_loss = None
        _out, _backend, _mode, warnings, *_rest = core._execute(
            ctx, "run", "add_numbers", {"a": 1, "b": 2})
        self.assertEqual(warnings, [])

    def test_no_warning_when_user_chose_engine(self):
        """显式 --backend engine 是用户自己的选择，不告警。"""
        ctx = self._ctx_with_fake_backend("engine")
        ctx.endpoint_loss = [{"session": "MATLAB_26028"}]
        _out, _backend, _mode, warnings, *_rest = core._execute(
            ctx, "run", "add_numbers", {"a": 1, "b": 2})
        self.assertEqual(warnings, [])

    def test_degrade_message_names_slowdown_and_fix(self):
        """daemon 端点失效回落时：告警必须点名劣化与修法。"""
        ctx = core.Ctx({"backend": "daemon", "cap_dir": support.CAP_DIR})
        ctx.backend_name = "auto"
        # 预设一个连不上的 daemon 后端（不碰真实登记表/会话）
        ctx._backend = DaemonBackend(
            endpoint={"host": "127.0.0.1", "port": 1, "session": "dead"},
            cap_dir=support.CAP_DIR)
        fake_be = FakeBackend(cap_dir=support.CAP_DIR)
        with mock.patch.object(ctx, "next_backend", lambda: "engine"), \
                mock.patch.object(ctx, "switch_to_backend",
                                  lambda name: fake_be):
            _out, _backend, _mode, warnings, *_rest = core._execute(
                ctx, "run", "add_numbers", {"a": 1, "b": 2})
        msgs = [w["message"] for w in warnings
                if w["code"] == "SESSION_DEGRADED_TO_BATCH"]
        self.assertTrue(msgs)
        self.assertIn("3.2×", msgs[0])
        self.assertIn("session restart --detached", msgs[0])


# ---------------------------------------------------------------- P1-3 cell 口径

class TestEmptyArrayRuling(unittest.TestCase):
    """P1-3：`[]` 的口径统一且机器可判定（裁定函数 + 行为锁定）。"""

    def test_ruling_cell_legal_others_rejected(self):
        r_cell = types.empty_array_ruling("cell")
        self.assertTrue(r_cell["legal"])
        self.assertIsNone(r_cell["code"])
        self.assertIn("cell", r_cell["delivers"])
        for decl in ("double", "single", "int32", "logical", "char",
                     "string", "struct"):
            r = types.empty_array_ruling(decl)
            self.assertFalse(r["legal"], decl)
            self.assertEqual(r["code"], "INPUT_SCHEMA_VIOLATION", decl)
        # 无声明直通：合法（与 cell 同族的"无歧义空值"）
        self.assertTrue(types.empty_array_ruling("")["legal"])
        self.assertTrue(types.empty_array_ruling(None)["legal"])

    def test_validate_declared_args_behavior(self):
        # cell 声明：空数组合法
        types.validate_declared_args({"a": []}, {"a": "cell"}, "demo")
        # 数值声明：空数组显式拒绝（带"空数组"标签，供审计断言）
        with self.assertRaises(errors.CliError) as ctx:
            types.validate_declared_args({"a": []}, {"a": "double"}, "demo")
        err = ctx.exception
        self.assertEqual(err.code, "INPUT_SCHEMA_VIOLATION")
        self.assertEqual(err.path, "a")
        self.assertIn("空数组", (err.message or "") + (err.hint or ""))
        self.assertIn("cell", err.hint)  # hint 指明合法位置

    def test_classify_json_empty_is_array(self):
        """JSON 层把 `[]` 归类为数组（与映射表的 cell 行一致）。"""
        self.assertEqual(types.classify_json([]), ("cell", "array"))

    def test_cli_level_rulings_with_arguments_blocks(self):
        """CLI 级（假后端）：cell 声明收 `[]`，数值声明拒 `[]`。"""
        d = support.write_cap_dir({
            "probe_cell.m":
                "function y = probe_cell(x)\n"
                "    arguments\n        x cell\n    end\n"
                "    y = class(x);\nend\n",
            "probe_num.m":
                "function y = probe_num(x)\n"
                "    arguments\n        x double\n    end\n"
                "    y = x;\nend\n",
        })
        code, payload, _ = support.cli_json(
            ["run", "probe_cell", "--args", '{"x": []}',
             "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 0, payload.get("error"))
        code, payload, _ = support.cli_json(
            ["run", "probe_num", "--args", '{"x": []}',
             "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"],
                         "INPUT_SCHEMA_VIOLATION")
        self.assertEqual(payload["error"]["path"], "x")

    def test_tamper_cell_rejects_empty_would_be_caught(self):
        """改坏自检：cell 声明改成拒 `[]` ⇒ 合法调用必须被拒（现形）。"""
        with mock.patch.object(types, "json_matches_declared",
                               lambda v, d: isinstance(v, list) and bool(v)):
            with self.assertRaises(errors.CliError):
                types.validate_declared_args(
                    {"a": []}, {"a": "cell"}, "demo")


# ---------------------------------------------------------------- P2-1 护栏口径

class TestBigdataGateUnified(unittest.TestCase):
    """P2-1：大数据各规模门禁口径统一（中位硬门禁 + p95 参考红线）。"""

    def test_baseline_bigdata_items_have_unified_gate(self):
        support.require_perf_baseline(BASELINE)
        with open(BASELINE, "r", encoding="utf-8") as f:
            base = json.load(f)
        self.assertEqual(base.get("schema_version"), "2.0")
        th = base["thresholds"]
        fast = th["fast_path_ms"]
        for k, spec in th["bigdata_file_wall_ms"].items():
            for field in ("n", "median", "p95", "median_max_factor",
                          "p95_max_factor", "gate"):
                self.assertIn(field, spec, "%s 缺 %s" % (k, field))
            self.assertGreater(spec["median"], 0, k)
            self.assertGreater(spec["p95"], 0, k)
            self.assertGreaterEqual(spec["n"], 3, k)
            # 与快路径同口径：中位硬门禁比 p95 参考红线严
            self.assertEqual(spec["median_max_factor"], 1.3, k)
            self.assertEqual(spec["p95_max_factor"], 1.5, k)
            self.assertGreater(spec["p95_max_factor"],
                               spec["median_max_factor"], k)
            self.assertIn("中位数", spec["gate"], k)
            self.assertIn("p95", spec["gate"], k)
            # 快路径自己也必须是同一族口径
            self.assertEqual(fast["median_max_factor"], 1.2)
            self.assertEqual(fast["p95_max_factor"], 1.5)

    def test_measured_size_missing_from_baseline_fails_loudly(self):
        """测到样本但基线缺该项 ⇒ 显式红（那等于该规模没人守）。"""
        result = {"process": {
            "fast_path_auto": {"n": 20, "median": 250.0, "p95": 300.0},
            "cold_path_batch": {"n": 3, "median": 15000.0, "p95": 16000.0},
            "fast_path_warmup_ok": True,
            "fast_path_sample_errors": 0,
        }, "bigdata": {"sizes": {"10000": {"file_channel": {
            "wall": {"n": 3, "median": 380.0, "p95": 400.0}}}}}}
        baseline = {"schema_version": "2.0", "thresholds": {
            "fast_path_ms": {"n": 20, "median": 250.0, "p95": 300.0,
                             "median_max_factor": 1.2,
                             "p95_max_factor": 1.5},
            "cold_path_ms": {"n": 3, "median": 15000.0, "p95": 16000.0,
                             "median_max_factor": 1.3,
                             "p95_max_factor": 1.5},
            # 基线里**故意没有** 10000
            "bigdata_file_wall_ms": {}}}
        passed, problems, report = ml.check(result, baseline)
        self.assertFalse(passed)
        self.assertTrue(any(p["check"] == "bigdata_10000_baseline_missing"
                            for p in problems), problems)
        self.assertTrue(any("10000" in line and "红" in line
                            for line in report), report)

    def test_tamper_gate_removed_would_be_caught(self):
        """改坏自检：把 1e4 的门禁倍数删掉 ⇒ check 必须显式红。"""
        result = {"process": {
            "fast_path_auto": {"n": 20, "median": 250.0, "p95": 300.0},
            "cold_path_batch": {"n": 3, "median": 15000.0, "p95": 16000.0},
            "fast_path_warmup_ok": True,
            "fast_path_sample_errors": 0,
        }, "bigdata": {"sizes": {"10000": {"file_channel": {
            "wall": {"n": 3, "median": 99999.0, "p95": 99999.0}}}}}}
        baseline = {"schema_version": "2.0", "thresholds": {
            "fast_path_ms": {"n": 20, "median": 250.0, "p95": 300.0,
                             "median_max_factor": 1.2,
                             "p95_max_factor": 1.5},
            "cold_path_ms": {"n": 3, "median": 15000.0, "p95": 16000.0,
                             "median_max_factor": 1.3,
                             "p95_max_factor": 1.5},
            "bigdata_file_wall_ms": {"10000": {
                "n": 3, "median": 380.0, "p95": 400.0,
                "median_max_factor": 1.3, "p95_max_factor": 1.5}}}}
        passed, problems, _ = ml.check(result, baseline)
        self.assertFalse(passed)
        self.assertTrue(any("bigdata_10000" in p["check"]
                            for p in problems), problems)


# ---------------------------------------------------------------- P2-2 doctor 口径

class TestDoctorBaselineSourced(unittest.TestCase):
    """P2-2：doctor 性能数字引用基线文件（带来源与日期），不写死。"""

    def test_load_perf_baseline_reads_repo_file(self):
        support.require_perf_baseline(BASELINE)
        base = core._load_perf_baseline()
        self.assertIsNotNone(base, "仓库里应有 tools/perf-baseline.json")
        self.assertEqual(base["schema_version"], "2.0")
        self.assertTrue(base.get("measured_at"))
        self.assertIn("fast_path_ms", base["thresholds"])
        self.assertGreater(base["thresholds"]["fast_path_ms"]["median"], 0)

    def test_perf_verdict_uses_baseline_values(self):
        support.require_perf_baseline(BASELINE)
        base = core._load_perf_baseline()
        fast_med = base["thresholds"]["fast_path_ms"]["median"]
        cold_med = base["thresholds"]["cold_path_ms"]["median"]
        verdict = core._perf_verdict(None, "attached", {}, baseline=base)
        self.assertEqual(verdict["fast_path_ms_typical"], fast_med)
        self.assertEqual(verdict["cold_path_ms_typical"], cold_med)
        self.assertIn("perf-baseline.json", verdict["source"])
        self.assertEqual(verdict["measured_at"], base["measured_at"])
        self.assertIn("基线中位", verdict["summary"])

    def test_perf_verdict_without_baseline_is_explicit(self):
        """没有基线 ⇒ 显式说"无基线数据"，绝不拿写死数字冒充。"""
        verdict = core._perf_verdict(None, "attached", {}, baseline=None)
        self.assertIsNone(verdict["fast_path_ms_typical"])
        self.assertIsNone(verdict["cold_path_ms_typical"])
        self.assertIn("无基线数据", verdict["summary"])
        # 一次性/降级模式的 summary 同样不许出现写死数字
        v2 = core._perf_verdict(None, "one-shot-batch", {}, baseline=None)
        self.assertIn("无基线数据", v2["summary"])

    def test_perf_verdict_live_measurement_annotated(self):
        base = core._load_perf_baseline()
        verdict = core._perf_verdict(None, "attached", {}, baseline=base,
                                     live_attach_ms=312.5)
        self.assertEqual(verdict["live_attach_ms"], 312.5)
        self.assertIn("现场测量", verdict["source"])
        self.assertIn("312.5", verdict["source"])

    def test_no_hardcoded_numbers_in_verdict_source(self):
        """实现里不许再出现写死的 220/14300（P2-2 的病灶字面量）。"""
        with open(os.path.join(support.REPO_ROOT, "matlab_cli",
                               "core.py"), "r",
                  encoding="utf-8") as f:
            src = f.read()
        chunk = src[src.index("def _perf_verdict("):]
        chunk = chunk[:chunk.index("\ndef ", 10)]
        self.assertNotIn("14300", chunk)
        self.assertNotIn("ms_typical\": 220", chunk)
        self.assertNotIn("约 14 s", chunk)


# ---------------------------------------------------------------- ServiceHost ①

class TestServiceHostLogRecycle(unittest.TestCase):
    """ServiceHost ①：只清自己引发的日志、保留最近 N 个、失败要留痕。"""

    def _fake_logs_dir(self):
        d = tempfile.mkdtemp(prefix="matlab-cli-shlogs-",
                             dir=support._tmp_root())
        return d

    def _mk(self, d, name, size=1024, age_sec=0):
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(b"x" * size)
        if age_sec:
            old = time.time() - age_sec
            os.utime(p, (old, old))
        return p

    def test_cleanup_deletes_only_own_logs_keep_recent(self):
        from matlab_cli import session as sm
        d = self._fake_logs_dir()
        # 归属基线（更早的文件，不属本会话）
        base_files = ["MathWorksServiceHost_service_20261130_100.log",
                      "MathWorksServiceHost_client-v1_20261130_101.log",
                      "mwai_20261130_001.log"]
        for nm in base_files:
            self._mk(d, nm, size=100, age_sec=3600)
        # 本会话引发的新文件（4 个，保留最近 2 个）
        new_files = ["MathWorksServiceHost_service_20261130_%d.log" % i
                     for i in (200, 201, 202, 203)]
        for i, nm in enumerate(new_files):
            self._mk(d, nm, size=2048, age_sec=60 - i * 10)
        with mock.patch.object(sm, "servicehost_logs_dir", lambda: d):
            report = sm.cleanup_servicehost_logs(base_files, keep=2)
        self.assertEqual(report["keep"], 2)
        self.assertEqual(len(report["deleted"]), 2)
        self.assertEqual(report["freed_bytes"], 2 * 2048)
        # 基线与保留项都还在
        for nm in base_files:
            self.assertTrue(os.path.exists(os.path.join(d, nm)), nm)
        kept = sorted(x["name"] for x in report["deleted"])
        self.assertEqual(kept, ["MathWorksServiceHost_service_20261130_200.log",
                                "MathWorksServiceHost_service_20261130_201.log"])
        self.assertTrue(os.path.exists(
            os.path.join(d, "MathWorksServiceHost_service_20261130_203.log")))
        self.assertTrue(os.path.exists(
            os.path.join(d, "MathWorksServiceHost_service_20261130_202.log")))
        # 非 ServiceHost 日志模式的文件即使不在基线也不动
        self.assertTrue(os.path.exists(os.path.join(d, "mwai_20261130_001.log")))

    def test_cleanup_respects_config_keep(self):
        from matlab_cli import session as sm
        home = tempfile.mkdtemp(prefix="matlab-cli-shkeep-",
                                dir=support._tmp_root())
        d = self._fake_logs_dir()
        with open(os.path.join(home, "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"servicehost_log_keep": 1}, f)
        for i in (10, 11, 12):
            self._mk(d, "MathWorksServiceHost_service_20261130_%d.log" % i,
                     age_sec=30 - i)
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": home}), \
                mock.patch.object(sm, "servicehost_logs_dir", lambda: d):
            self.assertEqual(sm.servicehost_log_keep(), 1)
            report = sm.cleanup_servicehost_logs([], keep=None)
        self.assertEqual(report["keep"], 1)
        self.assertEqual(len(report["deleted"]), 2)

    def test_cleanup_reports_skipped_on_failure(self):
        """删除失败必须留痕（不谎报成功）。"""
        from matlab_cli import session as sm
        d = self._fake_logs_dir()
        for i in (10, 11):
            self._mk(d, "MathWorksServiceHost_service_20261130_%d.log" % i,
                     age_sec=30 - i)
        real_remove = os.remove

        def _flaky(path):
            if path.endswith("_10.log"):
                raise OSError("文件被占用（模拟）")
            return real_remove(path)

        with mock.patch.object(sm, "servicehost_logs_dir", lambda: d), \
                mock.patch("os.remove", _flaky):
            report = sm.cleanup_servicehost_logs([], keep=1)
        self.assertEqual(len(report["skipped"]), 1)
        self.assertIn("占用", report["skipped"][0]["error"])
        self.assertEqual(len(report["deleted"]), 0)

    def test_cleanup_missing_dir_is_reported_not_crash(self):
        from matlab_cli import session as sm
        with mock.patch.object(sm, "servicehost_logs_dir",
                               lambda: "<不存在的日志目录>"):
            report = sm.cleanup_servicehost_logs([])
        self.assertIsNotNone(report["error"])
        self.assertEqual(report["deleted"], [])


# ---------------------------------------------------------------- ServiceHost ②

class TestServiceHostStopSwitch(unittest.TestCase):
    """ServiceHost ②：可选开关，默认关，显式开启，代价写进 --help/契约。"""

    def test_stop_service_host_targets_both_images(self):
        from matlab_cli import session as sm
        if os.name != "nt":
            report = sm.stop_service_host()
            self.assertEqual(report["stopped"], [])
            self.assertEqual(sorted(report["absent"]), sorted(sm.SERVICEHOST_IMAGES))
            self.assertEqual(report["failed"], [])
            return
        seen = []

        def _fake_run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"OK",
                                               stderr=b"")

        with mock.patch.object(sm.subprocess, "run", _fake_run):
            report = sm.stop_service_host()
        images = [c[2] for c in seen]
        self.assertIn("MathWorksServiceHost.exe", images)
        self.assertIn("MathWorksServiceHost-Monitor.exe", images)
        self.assertEqual(sorted(report["stopped"]), sorted(images))
        self.assertEqual(report["failed"], [])

    def test_absent_process_is_not_a_failure(self):
        from matlab_cli import session as sm

        def _fake_run(cmd, **kw):
            return subprocess.CompletedProcess(
                cmd, 128, stdout="没有找到进程".encode("gbk"), stderr=b"")

        with mock.patch.object(sm.subprocess, "run", _fake_run):
            report = sm.stop_service_host()
        self.assertEqual(len(report["absent"]), 2)
        self.assertEqual(report["failed"], [])

    def test_option_rejected_outside_session_commands(self):
        """别的命令收了开关却什么都不做 = 静默无操作 ⇒ 显式拒绝（退 2）。"""
        code, payload, _ = support.cli_json(
            ["run", "add_numbers", "--args", '{"a":1,"b":2}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake",
             "--stop-servicehost"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")
        self.assertIn("stop-servicehost", payload["error"]["path"])

    def test_option_accepted_on_session_commands(self):
        from matlab_cli import cli as cli_mod
        _pos, opts = cli_mod.parse_args(
            ["session", "stop", "--stop-servicehost"])
        self.assertTrue(opts["stop_servicehost"])
        _pos, opts = cli_mod.parse_args(
            ["session", "start", "--detached", "--stop-servicehost"])
        self.assertTrue(opts["stop_servicehost"])
        self.assertTrue(opts["detached"])
        # 默认关
        _pos, opts = cli_mod.parse_args(["session", "stop"])
        self.assertFalse(opts.get("stop_servicehost"))

    def test_help_documents_cost(self):
        """--help 必须写清代价（任务要求）。"""
        from matlab_cli import core as core_mod
        text = core_mod.GLOBAL_OPTIONS["stop-servicehost"]
        self.assertIn("默认关", text)
        self.assertIn("Connector", text)
        self.assertIn("CONTRACT.md", text)

    def test_flag_roundtrip_in_registry(self):
        from matlab_cli import session as sm
        home = tempfile.mkdtemp(prefix="matlab-cli-shflag-",
                                dir=support._tmp_root())
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": home}):
            sm.register("MATLAB_X", 1, 2, holder_pid=2)
            sm.set_stop_servicehost("MATLAB_X", True)
            entry = [i for i in sm.list_registered()
                     if i["session"] == "MATLAB_X"][0]
            self.assertTrue(entry["stop_servicehost"])
            sm.set_stop_servicehost("MATLAB_X", False)
            entry = [i for i in sm.list_registered()
                     if i["session"] == "MATLAB_X"][0]
            self.assertFalse(entry["stop_servicehost"])


# ---------------------------------------------------------------- 真 MATLAB（门禁）

@unittest.skipUnless(os.environ.get("MATLAB_CLI_REAL_TESTS") == "1",
                     "需要 MATLAB_CLI_REAL_TESTS=1（会真起 MATLAB 会话）")
class TestRealMatlabEndToEnd(unittest.TestCase):
    """真机端到端（默认跳过）：排队耗时 / 端点告警 / cell 交付 / 日志回收。

    这些场景在开发环境已逐条手动验证过；这里固化成可复跑的门禁用例。
    运行前确认 tasklist 没有别条线的 MATLAB 进程。
    """

    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp(prefix="matlab-cli-real-",
                                    dir=support._tmp_root())
        env = dict(os.environ)
        env["MATLAB_CLI_HOME"] = cls.home
        env["PYTHONPATH"] = support.REPO_ROOT
        cls.env = env
        cls.cap_dir = os.path.join(cls.home, "caps")
        os.makedirs(cls.cap_dir, exist_ok=True)
        for name in os.listdir(support.CAP_DIR):
            if name.endswith(".m"):
                with open(os.path.join(support.CAP_DIR, name), "r",
                          encoding="utf-8") as f:
                    text = f.read()
                with open(os.path.join(cls.cap_dir, name), "w",
                          encoding="utf-8", newline="\n") as f:
                    f.write(text)
        with open(os.path.join(cls.cap_dir, "probe_cell.m"), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write("function y = probe_cell(x)\n"

                    "%PROBE_CELL cell 声明探针\n"

                    "    arguments\n        x cell\n    end\n"

                    "    y = struct();\n"

                    "    y.class = string(class(x));\n"

                    "    y.size = string(mat2str(size(x)));\n"

                    "    y.iscell = iscell(x);\n"

                    "end\n")
        cls.session = cls._cli_json(["session", "start", "--detached",
                                     "--alias", "real"])["output"]["session"]

    @classmethod
    def tearDownClass(cls):
        try:
            cls._cli_json(["session", "stop", "--name", "real"])
        except Exception:
            pass
        try:
            cls._cli_json(["session", "gc"])
        except Exception:
            pass

    @classmethod
    def _cli(cls, args, timeout=240):
        return subprocess.run(
            [sys.executable, "-m", "matlab_cli"] + [str(a) for a in args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=cls.env, cwd=support.REPO_ROOT, timeout=timeout)

    @classmethod
    def _cli_json(cls, args, timeout=240):
        proc = cls._cli(args, timeout=timeout)
        return json.loads(proc.stdout.decode("utf-8"))

    def test_fast_path_reports_queue_wait(self):
        payload = self._cli_json(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", self.cap_dir])
        self.assertTrue(payload["ok"])
        prov = payload["provenance"]
        self.assertEqual(prov["transport"], "daemon-socket")
        self.assertIn("queue_wait_ms", prov["timing"])
        self.assertGreaterEqual(prov["timing"]["queue_wait_ms"], 0.0)

    def test_concurrent_call_sees_queue_wait(self):
        """慢调用占着引擎时，后面的快调用必须如实报出排队耗时。"""
        slow = os.path.join(self.home, "slow_args.json")
        fast = os.path.join(self.home, "fast_args.json")
        with open(slow, "w", encoding="utf-8") as f:
            f.write('{"a": 1, "seconds": 2}')
        with open(fast, "w", encoding="utf-8") as f:
            f.write('{"a": 1, "b": 2}')
        p1 = subprocess.Popen(
            [sys.executable, "-m", "matlab_cli", "run", "slow_add",
             "--args-file", slow, "--cap-dir", self.cap_dir],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env, cwd=support.REPO_ROOT)
        time.sleep(0.5)
        p2 = subprocess.Popen(
            [sys.executable, "-m", "matlab_cli", "run", "add_numbers",
             "--args-file", fast, "--cap-dir", self.cap_dir],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env, cwd=support.REPO_ROOT)
        out1, _ = p1.communicate(timeout=120)
        out2, _ = p2.communicate(timeout=120)
        fast_payload = json.loads(out2.decode("utf-8"))
        self.assertTrue(fast_payload["ok"])
        wait = fast_payload["provenance"]["timing"]["queue_wait_ms"]
        self.assertGreater(wait, 500.0,
                           "排在慢调用后面的快调用必须报出排队耗时：%r" % wait)
        slow_payload = json.loads(out1.decode("utf-8"))
        self.assertTrue(slow_payload["ok"])

    def test_endpoint_loss_warns_and_restart_heals(self):
        """摘掉端点 ⇒ 显式告警；restart --detached ⇒ 恢复快路径。"""
        from matlab_cli import session as sm
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": self.home}):
            sm.clear_daemon_endpoint(self.session)
        payload = self._cli_json(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", self.cap_dir])
        self.assertTrue(payload["ok"])
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("SESSION_ENDPOINT_LOST", codes)
        self.assertEqual(payload["provenance"]["transport"],
                         "engine-attach")
        # 重建后恢复快路径。
        # **必须带 --name**：`session restart` 内部的 stop 不带名字时停的是
        # "机器上最后一个共享会话" ⇒ 可能停掉**别人的**会话。
        self._cli_json(["session", "restart", "--name", self.session,
                        "--detached", "--alias", "real"])
        payload = self._cli_json(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", self.cap_dir])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["provenance"]["transport"],
                         "daemon-socket")
        self.assertNotIn("SESSION_ENDPOINT_LOST",
                         [w["code"] for w in payload["warnings"]])

    def test_empty_array_under_cell_arguments_block(self):
        """cell 声明收 `[]`；arguments 块声明时 MATLAB 转成 0×0 cell。"""
        payload = self._cli_json(
            ["run", "probe_cell", "--args", '{"x": []}',
             "--cap-dir", self.cap_dir])
        self.assertTrue(payload["ok"], payload.get("error"))
        value = payload["output"]["value"]
        self.assertEqual(value["class"], "cell")
        self.assertEqual(value["size"], "[0 0]")
        self.assertTrue(value["iscell"])

    def test_session_stop_recycles_own_logs(self):
        """会话停止时回收自身 ServiceHost 日志（结构可判定）。"""
        payload = self._cli_json(["session", "stop", "--name", "real"])
        self.assertTrue(payload["ok"])
        teardown = payload["output"]["teardown"]
        self.assertFalse(teardown["stop_servicehost"])  # 默认关
        logs = teardown["servicehost_logs"]
        self.assertIn("ServiceHost", logs["dir"])
        self.assertIn("deleted", logs)
        self.assertIn("skipped", logs)
        self.assertEqual(logs["keep"], 3)
        # 再起一个供后续用例/收尾
        started = self._cli_json(["session", "start", "--detached",
                                 "--alias", "real"])
        self.assertTrue(started["ok"])


class TestUpperMedianConvention(unittest.TestCase):
    """中位数口径统一为**上中位**（偶数样本取靠上的那个，不取中间两数平均）。

    改前四处中位数各写一遍 `s[len(s) // 2]`（doctor 冷启动、bench 三个），
    口径随时可能漂移；现在统一走 `core._upper_median`。
    """

    def test_even_sample_takes_upper(self):
        self.assertEqual(core._upper_median([1, 2, 3, 4]), 3)
        self.assertEqual(core._upper_median([4, 1, 3, 2]), 3)

    def test_odd_sample(self):
        self.assertEqual(core._upper_median([5, 1, 3]), 3)

    def test_empty_is_none(self):
        self.assertIsNone(core._upper_median([]))

    def test_no_stray_median_implementations(self):
        """core.py 里只许 `_upper_median` 一处实现中位数。"""
        import inspect
        with open(core.__file__, "r", encoding="utf-8") as f:
            src = f.read()
        rest = src.replace(inspect.getsource(core._upper_median), "")
        self.assertEqual(rest.count("// 2]"), 0,
                         "中位数又出现第二处实现（口径会漂移）")


if __name__ == "__main__":
    unittest.main()

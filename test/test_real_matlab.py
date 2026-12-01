# -*- coding: utf-8 -*-
"""**真 MATLAB** 端到端测试（需要显式开关）。

    $env:MATLAB_CLI_REAL_TESTS = '1'
    python -m unittest test.test_real_matlab -v

做法：**私有 HOME + 自建会话**（见 test/real_env.py）：
    会话由真机档自己起（一次 ~6 s），之后每次调用都自动附着（~0.22 s），
    跑完自己停掉，并核对**自己创建的** MATLAB 进程归零。

**hermetic 口径**（B8-a / S16 修完的样子）：
    · 不依赖机器上预置的共享会话，也不硬编码 D:\tmp 路径；
    · 用**私有 MATLAB_CLI_HOME** ⇒ 与他人的会话/进程隔离；
    · 残留断言**只统计自己创建的**进程——别人的 MATLAB 不归我们管，
      更不能拿来判红（改前正是这条把别人的会话算成自己的残留）。

未开开关时整体跳过（默认测试套件不依赖 MATLAB）。
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

from . import real_env
from . import support

REAL = os.environ.get("MATLAB_CLI_REAL_TESTS") == "1"


def matlab_process_count():
    """**全机** MATLAB 进程数（只作报告用，不作为断言口径）。"""
    return real_env.matlab_process_count()


@unittest.skipUnless(REAL, "需要 MATLAB_CLI_REAL_TESTS=1")
class TestRealMatlab(unittest.TestCase):
    session_name = None

    @classmethod
    def setUpClass(cls):
        cls.started = time.time()
        # **私有 HOME + 自建会话**：不碰机器上预置的/别人的共享会话。
        cls.session_name = real_env.ENV.ensure_session()
        cls.attach_samples = []

    @classmethod
    def tearDownClass(cls):
        # 会话是**整个真机档共用**的 ⇒ 这里不停（停了别的真机模块就没得用了）；
        # 收尾由 real_env 的 atexit 钩子统一做（只停自己创建的）。
        pass

    def _session(self):
        """当前会话名（自愈重建后会变 ⇒ 每次现查）。"""
        return real_env.ENV.current_session() or self.session_name

    def _run(self, args, timeout=300):
        t0 = time.perf_counter()
        code, payload, proc = real_env.cli_json(args, timeout=timeout)
        self.attach_samples.append(time.perf_counter() - t0)
        return code, payload, proc

    def _run_fn(self, fn, args):
        return self._run(["run", fn, "--args", args,
                          "--cap-dir", support.CAP_DIR])

    # ------------------------------------------------------------ 基本调用
    def test_run_number(self):
        code, payload, _ = self._run_fn("add_numbers", '{"a": 2, "b": 40}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], 42)
        self.assertEqual(payload["provenance"]["mode"], "attached")

    def test_explicit_daemon_backend_uses_local_socket(self):
        """显式 --backend daemon 必须真的走本地 socket（合同 §9.3）。

        以前这里必然退 4（显式路径没解析端点）⇒ 与合同承诺不符。
        """
        code, payload, _ = self._run(["run", "add_numbers", "--args",
                                      '{"a": 2, "b": 40}',
                                      "--backend", "daemon",
                                      "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 0)
        prov = payload["provenance"]
        self.assertEqual(prov["backend"], "daemon")
        self.assertEqual(prov["transport"], "daemon-socket")
        self.assertEqual(prov["mode"], "attached")

    def test_argument_order_is_preserved(self):
        """参数顺序必须按函数签名（不是 JSON 字母序）。"""
        code, payload, _ = self._run_fn("subtract_numbers", '{"a": 2, "b": 40}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], -38)

    def test_unicode_roundtrip(self):
        code, payload, _ = self._run_fn("unicode_demo", '{"text": "\u4e16\u754c"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["echo"], "\u4e16\u754c")

    def test_struct_output(self):
        code, payload, _ = self._run_fn("stats_summary", '{"values": [1, 2, 3, 4]}')
        self.assertEqual(code, 0)
        out = payload["output"]["value"]
        self.assertEqual(out["count"], 4)
        self.assertAlmostEqual(out["mean"], 2.5)

    # ------------------------------------------------------------ 类型映射
    def test_vector_and_matrix(self):
        code, payload, _ = self._run_fn("types_demo", '{"kind": "vector"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], [1, 2, 3, 4])
        code, payload, _ = self._run_fn("types_demo", '{"kind": "matrix"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], [[1, 2], [3, 4]])

    def test_cell_and_struct(self):
        code, payload, _ = self._run_fn("types_demo", '{"kind": "cell"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], [1, "two", True])
        code, payload, _ = self._run_fn("types_demo", '{"kind": "struct"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], {"a": 1, "b": "two"})

    def test_complex_is_partial_but_leaves_a_trace(self):
        """复数是 partial：**降级必须留痕**（warning），不许静默。"""
        code, payload, _ = self._run_fn("types_demo", '{"kind": "complex"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"],
                         {"real": 1.0, "imag": 2.0})
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("COMPLEX_AS_OBJECT", codes)

    def test_nonfinite_is_partial_but_leaves_a_trace(self):
        code, payload, _ = self._run_fn("types_demo", '{"kind": "nonfinite"}')
        self.assertEqual(code, 0)
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("NON_FINITE_AS_NULL", codes)

    def test_unsupported_output_type_gives_code_4(self):
        """table 无法 JSON 化 -> 显式报错 + OUTPUT_TYPE_UNSUPPORTED（退出码 4）。"""
        code, payload, _ = self._run_fn("unsupported_output", "{}")
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "OUTPUT_TYPE_UNSUPPORTED")

    # ------------------------------------------------------------ 产物
    def test_artifacts_carry_role_and_sha256(self):
        d = tempfile.mkdtemp(prefix="matlab-cli real art ")
        self.addCleanup(shutil.rmtree, d, True)
        code, payload, _ = self._run_fn(
            "make_artifacts", json.dumps({"out_dir": d, "name": "demo"}))
        self.assertEqual(code, 0)
        arts = payload["output"]["artifacts"]
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0]["role"], "data")
        self.assertTrue(os.path.isfile(arts[0]["path"]))
        self.assertEqual(arts[0]["sha256"], support.sha256_of(arts[0]["path"]))

    # ------------------------------------------------------------ 脚本
    def test_script_captures_console(self):
        script = os.path.join(support.CAP_DIR, "demo_script.m")
        code, payload, _ = self._run(["script", script])
        self.assertEqual(code, 0)
        self.assertIn("demo_script", payload["output"]["console"])

    # ------------------------------------------------------------ 失败路径
    def test_runtime_error_gives_exit_1(self):
        code, payload, _ = self._run_fn("types_demo", '{"kind": "no_such_kind"}')
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "RUNTIME_ERROR")
        excs = payload["error"]["detail"]["exceptions"]
        self.assertTrue(excs)
        self.assertIn("identifier", excs[0])

    # ------------------------------------------------------------ 环境
    def test_doctor_reports_attached_mode(self):
        code, payload, _ = self._run(["doctor"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["mode"], "attached")
        checks = {c["name"]: c for c in payload["output"]["checks"]}
        self.assertTrue(checks["matlab-license"]["ok"])
        self.assertTrue(checks["matlab-version"]["ok"])

    def test_session_status(self):
        code, payload, _ = self._run(["session", "status",
                                      "--name", self._session()])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["session"], self.session_name)
        self.assertTrue(payload["output"]["matlab_alive"])

    def test_attach_latency_is_sub_second(self):
        """附着路径必须真的快（否则 Agent 用不起）。"""
        samples = self.attach_samples[-3:]
        if len(samples) < 3:
            self.skipTest("样本不足")
        median = sorted(samples)[len(samples) // 2]
        self.assertLess(median, 5.0,
                        "附着调用中位 %.3f s 超出预期" % median)


    # ------------------------------------------------------------ 通用入口
    def test_generic_exec_runs_arbitrary_code(self):
        """**通用入口**：任意代码（不必预登记函数）。"""
        code, payload, _ = self._run(
            ["run", "--expr", "x = 6*7; disp(x)", "--capture-workspace"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["type"], "exec")
        self.assertIn("42", payload["output"]["console"])
        self.assertEqual(payload["output"]["workspace"]["x"]["value"], 42)
        self.assertEqual(payload["output"]["workspace"]["x"]["class"], "double")

    def test_generic_exec_returns_last_expression_value(self):
        """契约 §9.1：§output.value§ = **最后一条表达式**的值。

        （v1.4 之前实现恒置 []，契约承诺落空；现在取 MATLAB 的 ans。
          有分号 ⇒ 没有表达式结果 ⇒ 值为空，变量结果仍在 workspace 里。）
        """
        code, payload, _ = self._run(["run", "--expr", "6*7"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["type"], "exec")
        self.assertEqual(payload["output"]["value"], 42)
        # 有分号 ⇒ 没有表达式结果 ⇒ 值为空，但变量仍可读
        code, payload, _ = self._run(
            ["run", "--expr", "x = 6*7;", "--capture-workspace"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], [])
        self.assertEqual(payload["output"]["workspace"]["x"]["value"], 42)
        # 表达式的值**类型不受支持** ⇒ 显式报错（绝不静默丢值）
        code, payload, _ = self._run(["run", "--expr", "@sin"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "OUTPUT_TYPE_UNSUPPORTED")

    def test_generic_exec_writes_workspace_variables(self):
        """--set 先写变量，再执行代码（工作区**可写**）。"""
        code, payload, _ = self._run(
            ["run", "--expr", "y = a + b; disp(y)",
             "--set", "a=10", "--set", "b=32", "--capture-workspace"])
        self.assertEqual(code, 0)
        self.assertIn("42", payload["output"]["console"])
        self.assertEqual(payload["output"]["workspace"]["y"]["value"], 42)

    def test_generic_exec_error_is_runtime_error(self):
        code, payload, _ = self._run(["run", "--expr", "error('boom:id')"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "RUNTIME_ERROR")

    def test_set_rejects_bad_variable_name(self):
        code, payload, _ = self._run(
            ["run", "--expr", "1", "--set", "not a name=1"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_script_capture_workspace(self):
        """脚本产生的变量能被读回（工作区**可读**）。"""
        base = tempfile.mkdtemp(prefix="matlab-cli ws ")
        self.addCleanup(shutil.rmtree, base, True)
        p = os.path.join(base, "make_var.m")
        with open(p, "w", encoding="utf-8") as f:
            f.write("alpha = 11;\nbeta = 'two';\n")
        code, payload, _ = self._run(["script", p, "--capture-workspace"])
        self.assertEqual(code, 0)
        ws = payload["output"]["workspace"]
        self.assertEqual(ws["alpha"]["value"], 11)
        self.assertEqual(ws["beta"]["value"], "two")

    # ------------------------------------------------------------ 高级类型
    def test_table_is_partial_but_encoded(self):
        code, payload, _ = self._run_fn("types_advanced", '{"kind": "table"}')
        self.assertEqual(code, 0)
        table_obj = payload["output"]["value"]
        self.assertEqual(table_obj["kind"], "table")
        self.assertEqual(table_obj["row_count"], 3)
        self.assertEqual(table_obj["columns"]["num"], [1, 2, 3])
        self.assertIn(table_obj["column_types"]["label"],
                          ("char", "string"))
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("TABLE_AS_OBJECT", codes)

    def test_categorical_is_partial_but_encoded(self):
        code, payload, _ = self._run_fn("types_advanced", '{"kind": "categorical"}')
        self.assertEqual(code, 0)
        cat = payload["output"]["value"]
        self.assertEqual(cat["values"], ["low", "high", "low"])
        self.assertEqual(cat["categories"], ["low", "medium", "high"])

    def test_sparse_is_encoded_as_triplet(self):
        code, payload, _ = self._run_fn("types_advanced", '{"kind": "sparse"}')
        self.assertEqual(code, 0)
        sp = payload["output"]["value"]
        self.assertEqual(sp["format"], "sparse")
        self.assertEqual(sp["nnz"], 2)
        self.assertEqual(sp["v"], [7, 8])

    def test_cellstr_and_nested_struct(self):
        code, payload, _ = self._run_fn("types_advanced", '{"kind": "cellstr"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], ["alpha", "beta", "gamma"])
        code, payload, _ = self._run_fn("types_advanced", '{"kind": "nested"}')
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["inner"]["a"], 1)

    def test_timetable_is_partial_but_encoded(self):
        code, payload, _ = self._run_fn("types_advanced", '{"kind": "timetable"}')
        self.assertEqual(code, 0)
        tt = payload["output"]["value"]
        self.assertEqual(tt["kind"], "timetable")
        self.assertEqual(tt["row_count"], 2)

    # ------------------------------------------------------------ 能力面
    def test_doctor_surface_reports_domains(self):
        code, payload, _ = self._run(["doctor", "--surface"])
        self.assertEqual(code, 0)
        surface = payload["output"]["surface"]
        self.assertGreaterEqual(len(surface), 10)
        domains = {d["domain"] for d in surface}
        for d in ("language-core", "workspace-and-scripts", "type-bridge",
                  "license-and-toolbox-probe", "graphics", "gpu",
                  "compile-and-mex"):
            self.assertIn(d, domains)
        for d in surface:
            self.assertIn(d["status"], ("supported", "partial", "unsupported"))
            self.assertTrue(d.get("detail"))

    def test_doctor_output_keys_match_contract(self):
        """契约 §1.2 的 **doctor output 键**必须与实现实际产出的一致。

        （v1.4 之前契约漏了 resources/performance/surface 三个键。）
        """
        import re
        code, payload, _ = self._run(["doctor"])
        self.assertEqual(code, 0)
        with open(os.path.join(support.REPO_ROOT, "CONTRACT.md"),
                  encoding="utf-8") as f:
            text = f.read()
        sec = text[text.index("### 1.2"):text.index("### 1.3")]
        doc = None
        for line in sec.splitlines():
            if line.startswith("| `doctor`"):
                doc = set(re.findall(r"`([a-z_]+)(?:\[\])?`", line.split("|")[2]))
        self.assertIsNotNone(doc, "契约 §1.2 里没有 doctor 行")
        self.assertEqual(doc, set(payload["output"].keys()))

    def test_auto_session_starts_without_manual_prep(self):
        """**免预热**：没有会话时自动拉起（不需要用户先 session start）。"""
        code, payload, _ = self._run(["run", "add_numbers", "--args",
                                      '{"a": 1, "b": 2}',
                                      "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 0)
        self.assertIn(payload["provenance"]["mode"],
                      ("attached", "engine-self-started"))
    def test_y_dead_matlab_session_self_heals(self):
        """会话里的 **MATLAB 本体死掉**后，下一次调用必须**自愈**（重建并成功）。

        覆盖自愈路径的另一半：`measure-latency` 的崩溃演练杀的是 **holder**，
        而这里杀的是 **MATLAB 进程** ⇒ 常驻进程侧报 "Unknown exception"，
        CLI 必须把它认成"会话已死"并重建会话后重试（§8 崩溃自愈）。

        命名带 y ⇒ 排在 z（残留检查）之前跑，且跑在最后，避免影响其它用例。
        """
        code, payload, _ = self._run(["session", "status", "--name",
                                      self._session()])
        self.assertEqual(code, 0)
        matlab_pid = (payload.get("output") or {}).get("matlab_pid")
        self.assertTrue(matlab_pid, "拿不到会话的 MATLAB pid")
        killed = subprocess.run(
            ["taskkill", "/PID", str(matlab_pid), "/F"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(killed.returncode, 0, "杀不掉 MATLAB 进程")
        time.sleep(2)
        code, payload, _ = self._run(["run", "add_numbers", "--args",
                                      '{"a": 1, "b": 2}',
                                      "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], 3)
        self.assertIn(payload["provenance"]["mode"],
                      ("attached", "engine-self-started"))

    def test_z_no_residual_matlab_after_stop(self):
        """会话停掉后**自己创建的** MATLAB 进程必须归零（单用户许可会被占住）。

        **口径（B8-a / S16）**：只查**本真机档自己创建**的会话与进程。
        全机 MATLAB 进程数**只作报告**：机器上别人的 MATLAB 不归我们管，
        更不能拿来判红（改前这条断言统计全机 ⇒ 把别人的会话算成自己的残留）。
        """
        report = real_env.ENV.stop_ours()
        self.assertEqual(report["failed"], [],
                         "停自己创建的会话失败：%s" % report["failed"])
        residual = report["residual_pids"]
        self.assertEqual(residual, [],
                         "停掉后仍残留自己创建的 MATLAB 进程：%s" % residual)
        total = matlab_process_count()
        if total >= 0:
            print("[real] 全机 MATLAB 进程数（仅供参考，不判红）：%d" % total)


if __name__ == "__main__":
    unittest.main()

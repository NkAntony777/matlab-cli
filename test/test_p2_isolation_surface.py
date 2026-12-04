# -*- coding: utf-8 -*-
r"""P2 修复线测试：工作区隔离（P2-8）/ 能力面 parallel（P2-4）/ 文档漏项（P2-5）。

覆盖：
  P2-8  默认清空语义、--keep-workspace 开关、信封 output.workspace_cleared
         三态、预清请求不走 ensure_path（性能守卫）、后端持久性判定；
  P2-4  surface 的 parallel 域按探测结果三态报告（有/无/许可不可用/探测失败）；
  P2-5  COVERAGE §1.1 的 21 条发现规则逐条可实测（文档 ↔ 实现双向）。

契约级用例全部走 fake 后端或只跑 list（不起 MATLAB，毫秒级）；
真机用例需 MATLAB_CLI_REAL_TESTS=1，且只用测试自己的隔离 home
（support.cli_env 设 MATLAB_CLI_HOME=临时目录），不碰别人的会话。
"""

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from matlab_cli import core, mcp_server
from matlab_cli.backends.fake import FakeBackend

from . import support


# ---------------------------------------------------------------- P2-8：单元

class _StubBackend(object):
    """记录 execute 调用的桩后端（不起 MATLAB）。"""

    def __init__(self, name, attached=False, cap_dir="CAP-DIR"):
        self.name = name
        self.attached = attached
        self.cap_dir = cap_dir
        self.calls = []

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        code = None
        try:
            with open(target, "r", encoding="utf-8") as f:
                code = f.read()
        except OSError:
            pass
        self.calls.append({"kind": kind, "target": target, "args": args,
                           "cwd": cwd, "capture": capture,
                           "cap_dir_at_call": self.cap_dir, "code": code})
        return {"ok": True, "value": None, "console": "", "diagnostics": [],
                "nargout": 1 if nargout is None else nargout}


class TestWorkspacePersistenceClassifier(unittest.TestCase):
    """哪些后端的基础工作区跨调用存活（才有残留问题）。"""

    def test_daemon_is_persistent(self):
        self.assertTrue(core._workspace_is_persistent(_StubBackend("daemon")))

    def test_attached_engine_is_persistent(self):
        self.assertTrue(core._workspace_is_persistent(
            _StubBackend("engine", attached=True)))

    def test_self_started_engine_is_not_persistent(self):
        self.assertFalse(core._workspace_is_persistent(
            _StubBackend("engine", attached=False)))

    def test_one_shot_backends_are_not_persistent(self):
        for name in ("batch", "runmat", "fake"):
            self.assertFalse(core._workspace_is_persistent(
                _StubBackend(name)), name)


class TestClearBeforeCall(unittest.TestCase):
    """清空决策：何时清、清几个、预清请求长什么样。"""

    def test_exec_and_script_clear_on_persistent_backend(self):
        for kind in ("exec", "script"):
            b = _StubBackend("daemon")
            cleared = core._clear_workspace_before_call(b, False, kind, False)
            self.assertTrue(cleared, kind)
            self.assertEqual(len(b.calls), 1, kind)
            self.assertEqual(b.calls[0]["kind"], "exec", kind)

    def test_run_without_capture_does_not_clear(self):
        """纯函数调用在函数工作区执行 ⇒ 无残留通道（护栏路径零开销）。"""
        b = _StubBackend("daemon")
        cleared = core._clear_workspace_before_call(b, False, "run", False)
        self.assertIsNone(cleared)
        self.assertEqual(b.calls, [])

    def test_run_with_capture_clears(self):
        b = _StubBackend("daemon")
        cleared = core._clear_workspace_before_call(b, False, "run", True)
        self.assertTrue(cleared)
        self.assertEqual(len(b.calls), 1)

    def test_keep_workspace_skips_clear_everywhere(self):
        for name, attached in (("daemon", True), ("engine", True),
                               ("engine", False), ("batch", False)):
            b = _StubBackend(name, attached=attached)
            cleared = core._clear_workspace_before_call(b, True, "exec", True)
            self.assertFalse(cleared, name)
            self.assertEqual(b.calls, [], name)

    def test_one_shot_backends_never_clear(self):
        for name in ("batch", "runmat", "fake"):
            b = _StubBackend(name)
            self.assertIsNone(
                core._clear_workspace_before_call(b, False, "exec", True), name)
            self.assertEqual(b.calls, [], name)

    def test_preclear_request_carries_no_cap_dir(self):
        """性能守卫：预清请求不能让服务端走 ensure_path（addpath+rehash）。

        实测：带 cap_dir 的预清把快路径中位推高 ~160 ms；摘掉后只剩一次
        socket 往返。
        """
        b = _StubBackend("daemon", cap_dir="CAP")
        core._clear_workspace_before_call(b, False, "exec", False)
        self.assertEqual(len(b.calls), 1)
        self.assertIsNone(b.calls[0]["cap_dir_at_call"])
        self.assertEqual(b.cap_dir, "CAP", "调用后必须还原 cap_dir")

    def test_clear_only_clears_variables_not_functions(self):
        """预清代码只含 plain clear（不清函数缓存 ⇒ 不触发重新 JIT）。"""
        b = _StubBackend("daemon")
        core._clear_session_workspace(b)
        self.assertEqual(len(b.calls), 1)
        code = b.calls[0]["code"] or ""
        self.assertIn("clear", code)
        self.assertNotIn("functions", code)


# ---------------------------------------------------------------- P2-8：信封

class TestWorkspaceClearedEnvelope(unittest.TestCase):
    """信封 output.workspace_cleared 的三态（fake 后端，不起 MATLAB）。"""

    def _dispatch(self, command, positionals, options):
        opts = {"backend": "fake", "cap_dir": support.CAP_DIR}
        opts.update(options)
        return core.dispatch(command, positionals, opts)

    def test_run_output_has_workspace_cleared(self):
        payload, code = self._dispatch(
            "run", ["add_numbers"], {"args": '{"a": 1, "b": 2}'})
        self.assertEqual(code, 0)
        self.assertIn("workspace_cleared", payload["output"])

    def test_exec_output_has_workspace_cleared(self):
        payload, code = self._dispatch("run", [], {"expr": "1+1"})
        self.assertEqual(code, 0)
        self.assertIn("workspace_cleared", payload["output"])

    def test_script_output_has_workspace_cleared(self):
        payload, code = self._dispatch(
            "script", [os.path.join(support.CAP_DIR, "demo_script.m")], {})
        self.assertEqual(code, 0)
        self.assertIn("workspace_cleared", payload["output"])

    def test_fake_backend_reports_null(self):
        """一次性后端：进程级隔离 ⇒ 无残留通道 ⇒ null。"""
        payload, code = self._dispatch(
            "run", ["add_numbers"], {"args": '{"a": 1, "b": 2}'})
        self.assertEqual(code, 0)
        self.assertIsNone(payload["output"]["workspace_cleared"])

    def test_keep_workspace_reports_false(self):
        payload, code = self._dispatch(
            "run", ["add_numbers"],
            {"args": '{"a": 1, "b": 2}', "keep_workspace": True})
        self.assertEqual(code, 0)
        self.assertIs(payload["output"]["workspace_cleared"], False)

    def test_cli_accepts_keep_workspace_flag(self):
        code, payload, _ = support.cli_json(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake",
             "--keep-workspace"])
        self.assertEqual(code, 0)
        self.assertIs(payload["output"]["workspace_cleared"], False)

    def test_global_options_documents_the_switch(self):
        self.assertIn("keep-workspace", core.GLOBAL_OPTIONS)
        self.assertIn("keep_workspace", core.DEFAULT_OPTIONS)
        self.assertIs(core.DEFAULT_OPTIONS["keep_workspace"], False)

    def test_mcp_tools_expose_keep_workspace(self):
        tools = asyncio.run(mcp_server.build_server().list_tools())
        schemas = {
            t.name: set((getattr(t, "input_schema", None) or {}).get(
                "properties") or {})
            for t in tools}
        self.assertIn("keep_workspace", schemas["matlab_run"])
        self.assertIn("keep_workspace", schemas["matlab_script"])

    def test_contract_section5_lists_keep_workspace(self):
        with open(os.path.join(support.REPO_ROOT, "CONTRACT.md"),
                  encoding="utf-8") as f:
            text = f.read()
        for tool in ("matlab-cli run", "matlab-cli script"):
            row = next(l for l in text.splitlines()
                       if l.startswith("| `%s`" % tool))
            self.assertIn("keep_workspace", row, tool)


# ---------------------------------------------------------------- P2-4：能力面

def _parallel_domain(toolboxes=None, toolboxes_error=None):
    """用桩 info 跑一次 doctor --surface，取出 parallel 能力域（不起 MATLAB）。"""
    fb = FakeBackend(matlab_exe=None, driver_dir=None, cap_dir=None,
                     timeout=None)
    info = {"version": "fake-1.0", "release": "fake", "license_matlab": 1,
            "root": "fake://", "computer": "PCWIN64"}
    if toolboxes_error:
        info["toolboxes_error"] = toolboxes_error
    else:
        info["toolboxes"] = toolboxes if toolboxes is not None else []
    fb._info = info
    with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": support.test_home()}), \
         mock.patch.object(core, "make_backend", lambda *a, **k: fb), \
         mock.patch.object(core, "_shared_sessions", lambda: []):
        payload, code = core.dispatch(
            "doctor", [], {"surface": True, "backend": "fake"})
    assert code == 0, payload
    for d in payload["output"]["surface"]:
        if d["domain"] == "parallel":
            return d
    raise AssertionError("surface 里没有 parallel 域")


class TestParallelSurfaceProbe(unittest.TestCase):
    """P2-4：parallel 域按实际探测结果报告（有/无/许可不可用/探测失败）。"""

    def test_not_installed(self):
        d = _parallel_domain(toolboxes=[
            {"name": "MATLAB", "version": "26.2", "license_available": True}])
        self.assertEqual(d["status"], "unsupported")
        self.assertEqual(d["error_code"], "CAPABILITY_DEPENDENCY_MISSING")
        self.assertIs(d["probe"]["parallel_toolbox"], False)
        self.assertIn("未装", d["detail"])

    def test_installed_with_license(self):
        d = _parallel_domain(toolboxes=[
            {"name": "MATLAB", "version": "26.2", "license_available": True},
            {"name": "Parallel Computing Toolbox", "version": "24.1",
             "license_available": True}])
        self.assertEqual(d["status"], "supported")
        self.assertIsNone(d["error_code"])
        self.assertIs(d["probe"]["parallel_toolbox"], True)
        self.assertIn("24.1", d["detail"])

    def test_installed_license_unavailable(self):
        d = _parallel_domain(toolboxes=[
            {"name": "Parallel Computing Toolbox", "version": "24.1",
             "license_available": False,
             "license_note": "license(test) 对候选特征名均返回 0"}])
        self.assertEqual(d["status"], "unsupported")
        self.assertEqual(d["error_code"], "CAPABILITY_DEPENDENCY_MISSING")
        self.assertIs(d["probe"]["parallel_toolbox"], True)
        self.assertIn("许可不可用", d["detail"])

    def test_probe_failure_is_not_a_guess(self):
        d = _parallel_domain(toolboxes_error="MATLAB 侧探测失败：boom")
        self.assertEqual(d["error_code"], "CAPABILITY_UNAVAILABLE")
        self.assertIn("boom", d["detail"])
        self.assertIn("toolboxes_error", d["probe"])
        self.assertIsNone(d["probe"]["parallel_toolbox"])
        self.assertNotIn("未装", d["detail"], "探测失败不许说成没装")

    def test_probe_never_marks_supported_without_toolbox(self):
        """没有 Parallel 条目时任何形态都不许 supported（改坏自检）。"""
        d = _parallel_domain(toolboxes=[])
        self.assertNotEqual(d["status"], "supported")
        self.assertIs(d["probe"]["parallel_toolbox"], False)

# ---------------------------------------------------------------- P2-5：文档规则

class TestDiscoveryRulesDocumented(unittest.TestCase):
    """P2-5：COVERAGE §1.1 的 21 条发现规则逐条可实测（不起 MATLAB）。"""

    def _list(self, files, extra=None, cwd=None):
        d = support.write_cap_dir(files)
        args = ["list", "--json"]
        if cwd is None and extra is None:
            args += ["--cap-dir", d]
        elif extra:
            args += extra
        code, payload, _ = support.cli_json(args, cwd=cwd)
        self.assertEqual(code, 0)
        return payload

    def _ids(self, payload):
        return [c["id"] for c in payload["output"]["capabilities"]]

    def _entry(self, payload, cap_id):
        for c in payload["output"]["capabilities"]:
            if c["id"] == cap_id:
                return c
        raise AssertionError("能力 %s 不在列表里：%s"
                             % (cap_id, self._ids(payload)))

    # ---- 3.1 嵌套包 ----
    def test_3_1_nested_package_ids(self):
        p = self._list({"+outer/+inner/inner_fn.m":
                        "function y = inner_fn(v)\ny = v + 1;\nend\n"})
        self.assertIn("outer.inner.inner_fn", self._ids(p))

    # ---- 3.2 / 3.17 脚本与空文件也是能力 ----
    def test_3_2_script_is_a_capability(self):
        p = self._list({"a_script.m": "x = 1;\ndisp(x)\n"})
        e = self._entry(p, "a_script")
        self.assertEqual(e["kind"], "script")
        self.assertIsNone(e["signature"])

    def test_3_17_empty_m_is_a_script_capability(self):
        p = self._list({"empty.m": ""})
        e = self._entry(p, "empty")
        self.assertEqual(e["kind"], "script")

    # ---- 3.4 子函数不产生独立能力 ----
    def test_3_4_local_functions_are_not_capabilities(self):
        p = self._list({"host.m":
                        "function y = host(n)\ny = helper(n);\nend\n"
                        "function z = helper(n)\nz = n + 1;\nend\n"})
        self.assertEqual(self._ids(p), ["host"])

    # ---- 3.5 显式 --cap-dir 递归 ----
    def test_3_5_explicit_cap_dir_recurses(self):
        p = self._list({"nested_fn.m":
                        "function y = nested_fn(a)\ny = a + 1;\nend\n",
                        "sub/deeper_fn.m":
                        "function y = deeper_fn(a)\ny = a + 2;\nend\n"})
        ids = self._ids(p)
        self.assertIn("nested_fn", ids)
        self.assertIn("deeper_fn", ids)

    # ---- 3.6 当前工作目录浅扫，+pkg 照样进 ----
    def test_3_6_cwd_is_scanned_shallow_but_packages_enter(self):
        d = support.write_cap_dir({
            "top_fn.m": "function y = top_fn(a)\ny = a;\nend\n",
            "+pkg/pfn.m": "function y = pfn(a)\ny = a;\nend\n",
            "sub/deep_fn.m": "function y = deep_fn(a)\ny = a;\nend\n"})
        code, payload, _ = support.cli_json(["list", "--json"], cwd=d)
        self.assertEqual(code, 0)
        ids = self._ids(payload)
        self.assertIn("top_fn", ids)
        self.assertIn("pkg.pfn", ids)
        self.assertNotIn("deep_fn", ids, "cwd 只浅扫当前层")

    # ---- 3.7 private/protected/Hidden 方法被排除 ----
    def test_3_7_private_methods_are_excluded(self):
        p = self._list({"PrivCls.m":
                        "classdef PrivCls\n"
                        "  methods\n"
                        "    function obj = PrivCls()\n    end\n"
                        "    function r = pub(obj)\n      r = 1;\n    end\n"
                        "  end\n"
                        "  methods (Access = private)\n"
                        "    function r = priv(obj)\n      r = 2;\n    end\n"
                        "  end\n"
                        "end\n"})
        ids = self._ids(p)
        self.assertIn("PrivCls", ids)
        self.assertIn("PrivCls.pub", ids)
        self.assertNotIn("PrivCls.priv", ids)

    # ---- 3.8 包内 classdef 的 id 带包前缀 ----
    def test_3_8_classdef_in_package_gets_prefixed_id(self):
        p = self._list({"+pkg2/ClsInPkg.m":
                        "classdef ClsInPkg\n"
                        "  methods\n"
                        "    function obj = ClsInPkg()\n    end\n"
                        "  end\n"
                        "  methods (Static)\n"
                        "    function r = stat(v)\n      r = v + 1;\n    end\n"
                        "  end\n"
                        "end\n"})
        ids = self._ids(p)
        self.assertIn("pkg2.ClsInPkg", ids, "构造器 id = 类名（带包前缀）")
        self.assertIn("pkg2.ClsInPkg.stat", ids)

    # ---- 3.9 arguments 块解析进 params_declared ----
    def test_3_9_arguments_block_becomes_params_declared(self):
        p = self._list({"typed.m":
                        "function y = typed(a, b)\n"
                        "arguments\n  a double\n  b (1,1) double = 2\n"
                        "end\ny = a + b;\nend\n"})
        e = self._entry(p, "typed")
        declared = e["params_declared"]
        self.assertEqual(declared["a"]["type"], "double")
        self.assertIn("size", declared["a"])
        self.assertEqual(declared["b"].get("default"), "2")

    # ---- 3.10 params_declared 驱动运行时入参校验 ----
    def test_3_10_declared_type_drives_input_validation(self):
        d = support.write_cap_dir({"typed.m":
                                   "function y = typed(a)\narguments\n"
                                   "  a (1,1) double\nend\ny = a;\nend\n"})
        code, payload, _ = support.cli_json(
            ["run", "typed", "--args", '{"a": "x"}', "--cap-dir", d,
             "--backend", "fake"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_SCHEMA_VIOLATION")

    def test_3_10_unsupported_declared_type_rejected_before_matlab(self):
        d = support.write_cap_dir({"g.m":
                                   "function y = g(a)\narguments\n"
                                   "  a gpuArray\nend\ny = a;\nend\n"})
        code, payload, _ = support.cli_json(
            ["run", "g", "--args", '{"a": [1, 2]}', "--cap-dir", d,
             "--backend", "fake"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_TYPE_UNSUPPORTED")

    # ---- 3.11 toolboxes 字段由声明类型推导 ----
    def test_3_11_toolboxes_derived_from_declared_type(self):
        p = self._list({"tb.m":
                        "function y = tb(p)\narguments\n  p pointcloud\n"
                        "end\ny = 1;\nend\n"})
        self.assertEqual(self._entry(p, "tb")["toolboxes"],
                         ["Lidar Toolbox"])

    # ---- 3.12 重复 id ⇒ 警告 ----
    def test_3_12_duplicate_id_warns(self):
        d = support.write_cap_dir({
            "a/dup_fn.m": "function y = dup_fn()\ny = 1;\nend\n",
            "b/dup_fn.m": "function y = dup_fn()\ny = 2;\nend\n"})
        code, payload, _ = support.cli_json(["list", "--json", "--cap-dir", d])
        self.assertEqual(code, 0)
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("DUPLICATE_CAPABILITY_ID", codes)
        self.assertEqual(self._ids(payload).count("dup_fn"), 2)

    # ---- 3.13 签名解析失败 ⇒ 警告 + signature_unparsable；--strict 退 4 ----
    def test_3_13_signature_unparsable_warns_and_strict_fails(self):
        files = {"函数_测试.m":
                 "function y = 函数_测试(x)\ny = x;\nend\n"}
        p = self._list(files)
        self.assertIn("函数_测试.m", p["output"]["signature_unparsable"])
        e = self._entry(p, "函数_测试")
        self.assertIsNone(e["signature"])
        self.assertEqual(e["signature_error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")
        d = support.write_cap_dir(files)
        code, payload, _ = support.cli_json(
            ["list", "--json", "--strict", "--cap-dir", d])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")
        self.assertIn("函数_测试.m", payload["error"]["detail"]["broken"])

    # ---- 3.14 多行续行函数头 ----
    def test_3_14_multiline_header_parses(self):
        p = self._list({"multi.m":
                        "function y = multi(a, ...\n b)\ny = a + b;\nend\n"})
        e = self._entry(p, "multi")
        self.assertEqual(e["params"], ["a", "b"])
        self.assertIsNone(e["signature_error"])

    # ---- 3.15 文件名≠函数名时 id 取函数名 ----
    def test_3_15_id_is_function_name_not_file_name(self):
        p = self._list({"mismatched_name.m":
                        "function y = actual_fn(x)\ny = x;\nend\n"})
        e = self._entry(p, "actual_fn")
        self.assertTrue(e["relpath"].replace("/", "\\").endswith(
            "mismatched_name.m"), e["relpath"])

    # ---- 3.16 非 ASCII 标识符 ⇒ id 照发、签名留痕；run 退 4 ----
    def test_3_16_non_ascii_identifier(self):
        d = support.write_cap_dir({"函数_测试.m":
                                   "function y = 函数_测试(x)\ny = x;\nend\n"})
        p = self._list({"函数_测试.m":
                        "function y = 函数_测试(x)\ny = x;\nend\n"})
        self.assertIn("函数_测试", self._ids(p))
        code, payload, _ = support.cli_json(
            ["run", "函数_测试", "--args", '{"x": 1}', "--cap-dir", d,
             "--backend", "fake"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")

    # ---- 3.18 默认能力目录集合 ----
    def test_3_18_default_cap_dirs_order(self):
        with tempfile.TemporaryDirectory() as td:
            other = os.path.join(td, "other")
            cwd = os.path.join(td, "cwd")
            os.makedirs(other)
            os.makedirs(cwd)
            home = os.path.join(td, "home")
            os.makedirs(home)
            old = os.getcwd()
            try:
                os.chdir(cwd)
                with mock.patch.dict(os.environ,
                                     {"MATLAB_CLI_HOME": home,
                                      "MATLAB_CLI_CAP_DIR": other}):
                    dirs = core.default_cap_dirs()
            finally:
                os.chdir(old)
            self.assertEqual(dirs[0], other, "环境变量优先")
            self.assertIn(os.path.abspath(cwd), dirs, "当前工作目录其次")
            self.assertIn(core.DEFAULT_CAP_DIR, dirs, "包自带 mfunctions 兜底")

    # ---- 3.19 / 3.20 / 3.21 输出形状 ----
    def test_3_19_capability_list_output_keys(self):
        p = self._list({"fn.m": "function y = fn(a)\ny = a;\nend\n"})
        self.assertEqual(
            sorted(p["output"].keys()),
            ["cap_dir", "cap_dirs", "capabilities", "count", "registry",
             "signature_unparsable", "total"])

    def test_3_20_entry_keys(self):
        p = self._list({"fn.m": "function y = fn(a)\ny = a;\nend\n"})
        keys = set(self._entry(p, "fn").keys())
        for k in ("bytes", "docstring", "file", "id", "kind", "outputs",
                  "params", "params_declared", "relpath", "sha256",
                  "signature", "signature_error", "toolboxes"):
            self.assertIn(k, keys, "条目缺键 %s" % k)

    def test_3_21_entries_have_no_constructor_package_class_markers(self):
        p = self._list({"Cls.m":
                        "classdef Cls\n  methods\n"
                        "    function obj = Cls()\n    end\n"
                        "    function r = m(v)\n      r = v;\n    end\n"
                        "  end\nend\n"})
        ids = self._ids(p)
        self.assertIn("Cls", ids, "构造器 id = 类名")
        self.assertIn("Cls.m", ids, "方法 id = 类名.方法名")
        for cap_id in ids:
            e = self._entry(p, cap_id)
            for k in ("constructor", "package", "class"):
                self.assertNotIn(k, e, "条目 %s 不该带 %s 标记" % (cap_id, k))


# ---------------------------------------------------------------- 真机（门控）

@unittest.skipUnless(os.environ.get("MATLAB_CLI_REAL_TESTS") == "1",
                     "需要 MATLAB_CLI_REAL_TESTS=1（真 MATLAB；只用测试自己的隔离 home）")
class TestRealWorkspaceIsolation(unittest.TestCase):
    """P2-8 真机：残留确实被清掉 / --keep-workspace 确实保留（daemon 快路径）。"""

    @classmethod
    def setUpClass(cls):
        code, payload, _ = support.cli_json(["session", "list"])
        # **只停本隔离 home 登记表里的会话**：`session list` 的
        # `output.sessions` 是**机器级**共享会话列表（含别人的）⇒
        # 拿它去 stop 会**误杀他人的会话**。这里只认 `output.registered`。
        registered = (payload.get("output") or {}).get("registered") or []
        for it in registered:
            n = it.get("session")
            if n:
                support.run_cli(["session", "stop", "--name", n], timeout=300)
        proc = support.run_cli(["session", "start", "--detached"], timeout=300)
        payload = json.loads(proc.stdout.decode("utf-8"))
        if not payload.get("ok"):
            raise unittest.SkipTest("起共享会话失败：%s" % payload)
        cls.session = (payload.get("output") or {}).get("session")

    @classmethod
    def tearDownClass(cls):
        # **按名字停自己起的那个**（不带 --name 会停"机器上最后一个共享会话"
        # ⇒ 可能停掉别人的）
        name = getattr(cls, "session", None)
        if name:
            try:
                support.run_cli(["session", "stop", "--name", name], timeout=300)
            except Exception:
                pass

    def _exec(self, code, keep=False):
        args = ["run", "--expr", code]
        if keep:
            args.append("--keep-workspace")
        return support.cli_json(args, timeout=300)

    def test_residue_is_cleared_by_default(self):
        code, payload, _ = self._exec("leakvar=12345")
        self.assertEqual(code, 0)
        self.assertIs(payload["output"]["workspace_cleared"], True)
        self.assertEqual(payload["provenance"]["transport"], "daemon-socket",
                         "快路径（本地 socket）上验证")
        # 下一次调用（默认）读不到上一次的变量 ⇒ 残留已清。
        # 注意：失败信封的 provenance 恒为 {}（错误不带溯源），只能断言错误码。
        code, payload, _ = self._exec("leakvar+0")
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "RUNTIME_ERROR")

    def test_keep_workspace_preserves_variables(self):
        code, payload, _ = self._exec("leakvar=12345")
        self.assertEqual(code, 0)
        code, payload, _ = self._exec("leakvar+0", keep=True)
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"], 12345)
        self.assertIs(payload["output"]["workspace_cleared"], False)
        # 再回到默认：又清干净
        code, payload, _ = self._exec("leakvar+0")
        self.assertEqual(code, 1)

    def test_3_3_script_capability_is_not_runnable(self):
        """3.3：脚本能力不能用 run 调（MATLAB 报 scriptNotAFunction）。"""
        d = support.write_cap_dir({"a_script.m": "x = 1;\ndisp(x)\n"})
        code, payload, _ = support.cli_json(
            ["run", "a_script", "--args", "{}", "--cap-dir", d], timeout=300)
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "RUNTIME_ERROR")

    def test_capture_path_clears_before_reading(self):
        code, payload, _ = self._exec("leakvar=12345")
        self.assertEqual(code, 0)
        code, payload, _ = support.cli_json(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", support.CAP_DIR, "--capture-workspace"], timeout=300)
        self.assertEqual(code, 0)
        self.assertIs(payload["output"]["workspace_cleared"], True)
        self.assertNotIn("leakvar", payload["output"]["workspace"])

    def test_doctor_surface_parallel_reports_probe(self):
        code, payload, _ = support.cli_json(["doctor", "--surface"], timeout=300)
        self.assertEqual(code, 0)
        dom = next(d for d in payload["output"]["surface"]
                   if d["domain"] == "parallel")
        boxes = payload["output"]["matlab"].get("toolboxes")
        self.assertTrue(boxes, "真机应探到工具箱清单")
        names = [b["name"] for b in boxes]
        if any("parallel" in n.lower() for n in names):
            self.assertIs(dom["probe"]["parallel_toolbox"], True)
        else:
            self.assertEqual(dom["status"], "unsupported")
            self.assertEqual(dom["error_code"],
                             "CAPABILITY_DEPENDENCY_MISSING")
            self.assertIs(dom["probe"]["parallel_toolbox"], False)


if __name__ == "__main__":
    unittest.main()



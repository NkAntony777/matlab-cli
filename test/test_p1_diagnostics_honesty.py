# -*- coding: utf-8 -*-
"""契约与诊断诚实性（P1/P2 第二批）的可执行锁定。

对应任务线 7 条，每条都有"改前复现 -> 改后锁定"的用例：
  P1-4  四个曾"永远发不出"的错误码补上**真实触发点**（码集合未变）：
        INPUT_EMPTY / USAGE_NO_COMMAND / USAGE_UNEXPECTED_ARGUMENT /
        USAGE_CONFLICTING_ARGUMENTS
  P1-5  int64 精度：入参侧超过 2^53 的 JSON 整数**显式报错**（不再静默）
  P1-6  STRUCT_ARRAY_FIELD_MISMATCH：MATLAB 结构体数组天然字段一致，
        并集补空值是 MATLAB 语义兜底；文档明确该诊断为防御分支、正常路径不触发
  P1-7  签名解析：无参数表函数头（`function f` / `function y = f`）不再被
        谎报成"无法解析函数头"（MATLAB 本身解析得了、也跑得了）
  P2-3  doctor 的 registry 检查项如实报"到底加载了没有"
  P2-6  包函数扫描根约束：根目录是 `+pkg` 本身时 `run` 显式报错
  P2-7  工具箱函数口径：能力面不再宣称"与基础函数一样"，写明三类前提

纪律：默认走假后端 / 纯 Python / 文档口径断言，**不启动 MATLAB**；
个别真机用例必须显式打开 MATLAB_CLI_REAL_TESTS=1。
"""

import json
import os
import shutil
import tempfile
import unittest

from matlab_cli import core, discovery, envelope, errors
from matlab_cli.core import CAPABILITY_SURFACE

from . import support

REPO_ROOT = support.REPO_ROOT
COVERAGE_MD = os.path.join(REPO_ROOT, "COVERAGE.md")
CONTRACT_MD = os.path.join(REPO_ROOT, "CONTRACT.md")

#: 2^53：MATLAB double 可精确表示的最大整数（int64|uint64 行的 partial 语义）
INT64_LIMIT = 2 ** 53

#: §3 冻结的错误码集合。**冻结的是"不许静默增删"**：
#:   - 2026-11-30 的本线（P1-4）只补触发点，不新立、不移除码；
#:   - 之后每一批新增都必须是**有意的**：在下面按日期逐条登记理由，且同步
#:     CONTRACT §3 与 schemas/error-codes.json（gen-schemas --check 把关）；
#:   - 移除已有码属于破坏性变更（升 MAJOR），不在这个集合的"维护"范围内。
#: 当前共 **35 个**：16 个沿用既有约定 + 19 个本项目专有（见 CONTRACT §8.1）。
FROZEN_CODES = {
    "ARTIFACT_MISSING", "BACKEND_UNAVAILABLE", "CAPABILITY_DEPENDENCY_MISSING",
    "CAPABILITY_SIGNATURE_UNPARSABLE", "CAPABILITY_UNAVAILABLE",
    "INPUT_EMPTY", "INPUT_INVALID_JSON", "INPUT_INVALID_VALUE",
    "INPUT_MISSING_FIELD", "INPUT_NOT_OBJECT", "INPUT_SCHEMA_VIOLATION",
    "INPUT_TOO_LARGE", "INPUT_TYPE_UNSUPPORTED", "INTERNAL_ERROR",
    # 2026-11-30 P1-8 批次**有意新增**（回包体积上限，退出码 4）：契约已登记
    # （CONTRACT 错误码表 + CONTRACT 9.8），不是静默新增；守门继续有效。
    "OUTPUT_TOO_LARGE",
    # 2026-12-03 安全线**有意新增**（artifact 路径越界，退出码 1）：契约 §1.3
    # 与 §3.4 已登记，schemas/error-codes.json 已重新生成。
    "ARTIFACT_OUTSIDE_ROOT",
    # 2026-12-04 功能拓展**有意新增**（--out-file 落盘失败，退出码 4）：
    # 契约 §3.3 与 §8.1 已登记，schemas/error-codes.json 已重新生成。
    "OUTPUT_WRITE_FAILED",
    # 2026-12-04 功能拓展**有意新增**（job 异步长作业）：
    # 契约 §3.2/§3.3 与 §8.1 已登记，schemas/error-codes.json 已重新生成。
    "JOB_NOT_FOUND",
    "JOB_LIMIT_EXCEEDED",
    "JOB_RESULT_UNAVAILABLE",
    "JOB_CANCEL_FAILED",
    "OUTPUT_TYPE_UNSUPPORTED", "RUNTIME_ERROR", "SESSION_LIMIT_EXCEEDED",
    "SESSION_QUEUE_TIMEOUT", "SESSION_UNAVAILABLE", "TIMEOUT",
    "USAGE_BAD_ARGUMENT", "USAGE_CONFLICTING_ARGUMENTS",
    "USAGE_MISSING_ARGUMENT", "USAGE_NO_COMMAND", "USAGE_UNEXPECTED_ARGUMENT",
    "USAGE_UNKNOWN_CAPABILITY", "USAGE_UNKNOWN_COMMAND", "USAGE_UNKNOWN_OPTION",
}


def _run_fake(positionals, options):
    """进程内跑一次 run（假后端，毫秒级，不起 MATLAB）。"""
    opts = dict(options or {})
    opts.setdefault("backend", "fake")
    opts.setdefault("cap_dir", support.CAP_DIR)
    return core.dispatch("run", positionals, opts)


def _tmpdir(self):
    d = tempfile.mkdtemp(prefix="matlab-cli-p1honest-")
    self.addCleanup(shutil.rmtree, d, True)
    return d


def _write(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


# ---------------------------------------------------------------- P1-4
class TestP14DeadCodesNowReachable(unittest.TestCase):
    """四个曾无任何触发点的错误码：现在都有真实可达路径。"""

    def test_frozen_code_set_unchanged(self):
        """码集合冻结：与实现**逐字一致**，不许静默新立或移除。

        新增只能走"逐批登记"（见 FROZEN_CODES 上方与集合内的批次注释），并同步
        CONTRACT §3 与 schemas/error-codes.json；总数一并锁住 ⇒ 多一个/少一个
        码在任何方向上都会被抓住。
        """
        self.assertEqual(set(errors.ERR_CODES), FROZEN_CODES)
        self.assertEqual(len(FROZEN_CODES), 35)

    def test_bare_invocation_reports_usage_no_command(self):
        code, payload, _ = support.cli_json([])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_NO_COMMAND")

    def test_explicit_help_still_exits_zero(self):
        code, payload, _ = support.cli_json(["--help"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["type"], "help")

    def test_extra_positional_rejected(self):
        for command, positionals in (
                ("run", ["add_numbers", "extra_pos"]),
                ("list", ["x"]),
                ("schema", ["x"]),
                ("doctor", ["x"]),
                ("bench", ["x"]),
                ("session", ["list", "x"])):
            payload, code = core.dispatch(
                command, positionals, {"backend": "fake",
                                       "cap_dir": support.CAP_DIR})
            self.assertEqual(code, 2, "%s %s" % (command, positionals))
            self.assertEqual(payload["error"]["code"],
                             "USAGE_UNEXPECTED_ARGUMENT",
                             "%s %s" % (command, positionals))

    def test_run_with_expr_rejects_positional(self):
        payload, code = _run_fake(["add_numbers"], {"expr": "1+1"})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNEXPECTED_ARGUMENT")

    def test_args_and_args_file_conflict(self):
        d = _tmpdir(self)
        p = os.path.join(d, "args.json")
        _write(p, '{"a": 1, "b": 2}')
        payload, code = _run_fake(
            ["add_numbers"], {"args": '{"a": 1, "b": 2}', "args_file": p})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_CONFLICTING_ARGUMENTS")

    def test_expr_and_args_conflict(self):
        payload, code = _run_fake([], {"expr": "1+1", "args": "{}"})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_CONFLICTING_ARGUMENTS")

    def test_expr_and_args_file_conflict(self):
        d = _tmpdir(self)
        p = os.path.join(d, "args.json")
        _write(p, "{}")
        payload, code = _run_fake([], {"expr": "1+1", "args_file": p})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_CONFLICTING_ARGUMENTS")

    def test_empty_args_string_is_input_empty(self):
        payload, code = _run_fake(["add_numbers"], {"args": ""})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_EMPTY")

    def test_empty_args_file_is_input_empty(self):
        d = _tmpdir(self)
        p = os.path.join(d, "empty.json")
        _write(p, "")
        payload, code = _run_fake(["add_numbers"], {"args_file": p})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_EMPTY")

    def test_whitespace_only_args_file_is_input_empty(self):
        d = _tmpdir(self)
        p = os.path.join(d, "blank.json")
        _write(p, "  \n\t\n")
        payload, code = _run_fake(["add_numbers"], {"args_file": p})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_EMPTY")

    def test_nonempty_args_file_still_works(self):
        """反向自检：非空文件不误报 INPUT_EMPTY。"""
        d = _tmpdir(self)
        p = os.path.join(d, "ok.json")
        _write(p, '{"a": 2, "b": 40}')
        payload, code = _run_fake(["add_numbers"], {"args_file": p})
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["echo"], {"a": 2, "b": 40})

    def test_four_codes_have_expected_exit(self):
        for code, exit_ in (("INPUT_EMPTY", 3), ("USAGE_NO_COMMAND", 2),
                            ("USAGE_UNEXPECTED_ARGUMENT", 2),
                            ("USAGE_CONFLICTING_ARGUMENTS", 2)):
            self.assertEqual(errors.ERR_CODES[code]["exit"], exit_, code)

    def test_every_code_has_emission_site(self):
        """P1-4 永久守门：字典里每个码都必须在 `matlab_cli/` 里有**发射点**
        （errors.py 的定义除外）——防止再出现"躺着发不出"的码。

        本次逐码核对结论：28 个码全部有发射点；其中 4 个（INPUT_EMPTY /
        USAGE_NO_COMMAND / USAGE_UNEXPECTED_ARGUMENT /
        USAGE_CONFLICTING_ARGUMENTS）是本轮补的触发路径。
        """
        import glob
        sites = {}
        for path in glob.glob(os.path.join(REPO_ROOT, "matlab_cli", "**",
                                           "*.py"), recursive=True):
            if os.path.basename(path) == "errors.py":
                continue
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            for code in errors.ERR_CODES:
                if '"%s"' % code in text:
                    sites.setdefault(code, []).append(
                        os.path.relpath(path, REPO_ROOT))
        missing = sorted(set(errors.ERR_CODES) - set(sites))
        self.assertEqual(missing, [],
                         "这些码在 matlab_cli/ 里没有任何发射点（发不出）")


# ---------------------------------------------------------------- P1-5
class TestP15Int64Precision(unittest.TestCase):
    """超过 2^53 的 JSON 整数入参：显式报错，不再静默丢精度。"""

    def test_big_int_in_args_rejected(self):
        payload, code = _run_fake(
            ["add_numbers"], {"args": '{"a": 9007199254740993, "b": 2}'})
        self.assertEqual(code, 3)
        err = payload["error"]
        self.assertEqual(err["code"], "INPUT_INVALID_VALUE")
        self.assertEqual(err["path"], "$.a")
        self.assertIn("2^53", (err["message"] or "") + (err["hint"] or ""))
        self.assertIn("精度", (err["message"] or "") + (err["hint"] or ""))

    def test_big_int_in_args_file_rejected(self):
        d = _tmpdir(self)
        p = os.path.join(d, "big.json")
        _write(p, '{"a": 9007199254740993, "b": 2}')
        payload, code = _run_fake(["add_numbers"], {"args_file": p})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")

    def test_big_int_in_set_rejected(self):
        payload, code = _run_fake(
            [], {"expr": "a + 1", "set": ["a=9007199254740993"]})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")
        self.assertEqual(payload["error"]["path"], "$")

    def test_boundary_2_53_accepted_and_2_53_plus_1_rejected(self):
        payload, code = _run_fake(
            ["add_numbers"], {"args": '{"a": 9007199254740992, "b": 2}'})
        self.assertEqual(code, 0, "2^53 本身可精确表示，必须放行")
        payload, code = _run_fake(
            ["add_numbers"], {"args": '{"a": 9007199254740993, "b": 2}'})
        self.assertEqual(code, 3)

    def test_negative_big_int_rejected(self):
        payload, code = _run_fake(
            ["add_numbers"], {"args": '{"a": -9007199254740993, "b": 2}'})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")

    def test_big_float_accepted(self):
        """float 天然是近似值，没有"精确整数"承诺，不误伤。"""
        payload, code = _run_fake(
            ["add_numbers"], {"args": '{"a": 1e300, "b": 2}'})
        self.assertEqual(code, 0)

    def test_nested_path_reported(self):
        payload, code = _run_fake(
            ["add_numbers"],
            {"args": '{"a": 2, "b": 2, "c": {"d": [9007199254740993]}}'})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["path"], "$.c.d[0]")

    def test_wide_array_index_reported(self):
        """宽而浅快路（C 级 max/min）判出越界后，错误路径仍给精确下标。"""
        payload, code = _run_fake(
            ["sum_array"],
            {"args": '{"values": [1, 2, 9007199254740993]}'})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")
        self.assertEqual(payload["error"]["path"], "$.values[2]")

    def test_wide_clean_array_accepted(self):
        """1e4 个合法整数不误报（快路反向自检）。"""
        payload, code = _run_fake(
            ["sum_array"], {"args": '{"values": %s}' % json.dumps(
                list(range(10000)))})
        self.assertEqual(code, 0)

    def test_envelope_direction_not_affected(self):
        """信封方向（出参）不接入该检查：出参留痕在 MATLAB 侧诊断。"""
        payload = envelope.ok_envelope(
            type_="t", provider="p", input_={},
            output={"v": INT64_LIMIT + 1})
        text = envelope.canonical_json(payload)
        self.assertIn(str(INT64_LIMIT + 1), text)

    def test_scan_functions_agree(self):
        """scan_json_tree 与 scan_json_depth 口径一致（同一越界值都报错）。"""
        bad = {"a": [INT64_LIMIT + 1]}
        for fn in (envelope.scan_json_tree, envelope.scan_json_depth):
            with self.assertRaises(errors.CliError) as ctx:
                fn(bad, where="--args")
            self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
            self.assertEqual(ctx.exception.path, "$.a[0]")

    def test_type_mapping_row_documents_both_sides(self):
        """映射表 int64 行的备注如实写两侧行为（入参报错 / 出参留痕）。"""
        from matlab_cli import types
        rows = [r for r in types._TABLE
                if "int64" in str(r["matlab"]).split("|")]
        self.assertEqual(len(rows), 1)
        notes = rows[0]["notes"]
        self.assertIn("INPUT_INVALID_VALUE", notes)
        self.assertIn("INT64_PRECISION", notes)


# ---------------------------------------------------------------- P1-6
class TestP16StructArrayFieldMismatch(unittest.TestCase):
    """结构体数组字段并集是 MATLAB 语义；诊断分支只作防御。"""

    def test_type_mapping_notes_mark_diagnostic_defensive(self):
        from matlab_cli import types
        rows = [r for r in types._TABLE
                if r["matlab"] == "struct" and r["scope"] == "array"]
        self.assertEqual(len(rows), 1)
        notes = rows[0]["notes"]
        for phrase in ("MATLAB 语义", "防御", "正常路径不触发",
                       "STRUCT_ARRAY_FIELD_MISMATCH"):
            self.assertIn(phrase, notes)

    def test_contract_and_coverage_mark_diagnostic_defensive(self):
        for path in (CONTRACT_MD, COVERAGE_MD):
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            self.assertIn("STRUCT_ARRAY_FIELD_MISMATCH", text, path)
            self.assertIn("正常路径不触发", text, path)

    @unittest.skipUnless(
        os.environ.get("MATLAB_CLI_REAL_TESTS") == "1",
        "需要 MATLAB_CLI_REAL_TESTS=1；使用 batch，不碰共享会话")
    def test_real_matlab_uses_union_semantics_without_warning(self):
        code, payload, _ = support.cli_json(
            ["run", "--expr", "s(1).a=1; s(2).b=2; s",
             "--capture-workspace", "--backend", "batch"], timeout=300)
        self.assertEqual(code, 0, payload)
        value = payload["output"]["workspace"]["s"]["value"]
        self.assertEqual(len(value), 2)
        self.assertTrue(all(set(item) == {"a", "b"} for item in value))
        one = next(item for item in value if item["a"] == 1)
        two = next(item for item in value if item["b"] == 2)
        self.assertEqual(one["b"], [])
        self.assertEqual(two["a"], [])
        self.assertEqual(payload["warnings"], [])


# ---------------------------------------------------------------- P1-7
class TestP17SignatureParsing(unittest.TestCase):
    """无参数表函数头：MATLAB 解析得了，发现面不许谎报"无法解析"。"""

    def test_no_paren_header_parses(self):
        d = support.write_cap_dir({
            "greet.m": "function greet\n% 无参数表函数头（合法 MATLAB）\n"
                       "disp('hi')\nend\n"})
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "greet"][0]
        self.assertEqual(cap["kind"], "function")
        self.assertEqual(cap["signature"]["params"], [])
        self.assertEqual(cap["signature"]["outputs"], [])
        self.assertIsNone(cap["signature_error"])

    def test_no_paren_header_with_output_parses(self):
        d = support.write_cap_dir({
            "dbl.m": "function y = dbl\n% 无参数表带输出\ny = 2;\nend\n"})
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "dbl"][0]
        self.assertEqual(cap["signature"]["params"], [])
        self.assertEqual(cap["signature"]["outputs"], ["y"])
        self.assertIsNone(cap["signature_error"])

    def test_parens_forms_unchanged(self):
        d = support.write_cap_dir({
            "f.m": "function out = f(a, b)\n% 常规一行式\nout = a + b;\nend\n"})
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "f"][0]
        self.assertEqual(cap["signature"]["params"], ["a", "b"])
        self.assertEqual(cap["signature"]["outputs"], ["out"])

    def test_list_reports_no_unparsable_for_no_paren(self):
        d = support.write_cap_dir({
            "greet.m": "function greet\n% 无参数表\ndisp('hi')\nend\n"})
        code, payload, _ = support.cli_json(["list", "--json", "--cap-dir", d])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["signature_unparsable"], [])

    def test_run_no_paren_capability_without_args(self):
        d = support.write_cap_dir({
            "greet.m": "function greet\n% 无参数表\ndisp('hi')\nend\n"})
        code, payload, _ = support.cli_json(
            ["run", "greet", "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["input"], {})

    def test_zero_arg_omitted_and_explicit_empty_object_match(self):
        d = support.write_cap_dir({
            "greet.m": "function greet\ndisp('hi')\nend\n"})
        code_a, payload_a, _ = support.cli_json(
            ["run", "greet", "--cap-dir", d, "--backend", "fake"])
        code_b, payload_b, _ = support.cli_json(
            ["run", "greet", "--args", "{}", "--cap-dir", d,
             "--backend", "fake"])
        self.assertEqual(code_a, 0)
        self.assertEqual(code_b, 0)
        for key in ("ok", "type", "input", "output", "warnings", "error"):
            self.assertEqual(payload_a[key], payload_b[key], key)

    def test_missing_required_arg_still_has_code_and_hint(self):
        payload, code = _run_fake(["add_numbers"], {})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_MISSING_FIELD")
        self.assertEqual(payload["error"]["path"], "a")
        self.assertTrue(payload["error"]["hint"])

    def test_expr_without_args_is_not_a_false_conflict(self):
        payload, code = _run_fake([], {"expr": "1+1"})
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["type"], "exec")

    def test_classdef_static_method_no_paren(self):
        d = support.write_cap_dir({
            "NoParenThing.m":
                "classdef NoParenThing\n"
                "    methods (Static)\n"
                "        function out = twice(x)\n"
                "            out = 2 * x;\n"
                "        end\n"
                "        function greet\n"
                "            disp('hi');\n"
                "        end\n"
                "    end\n"
                "end\n"})
        caps = {c["id"]: c for c in discovery.scan_dir(d)}
        self.assertIn("NoParenThing.greet", caps)
        self.assertEqual(caps["NoParenThing.greet"]["signature"]["params"], [])
        self.assertIsNone(caps["NoParenThing.greet"]["signature_error"])
        self.assertEqual(caps["NoParenThing.twice"]["signature"]["params"], ["x"])

    def test_genuinely_bad_header_still_errors(self):
        """反向自检：真解析不了的仍然显式报错（没有把错误路径删掉）。"""
        d = support.write_cap_dir({
            "bad.m": "function 1bad = f(x)\n% 坏函数头\nend\n"})
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "bad"][0]
        self.assertIsNone(cap["signature"])
        self.assertEqual(cap["signature_error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")


# ---------------------------------------------------------------- P2-3
class TestP23RegistryCheckHonesty(unittest.TestCase):
    """doctor 的 registry 检查项：没加载就说没加载，不许把"没探到"说成"有"。"""

    def _ctx(self, **opts):
        return core.Ctx(dict(opts))

    def test_no_registry_reports_not_loaded(self):
        d = support.write_cap_dir({"f.m": "function f(a)\n% f\na;\nend\n"})
        check = core._registry_check(self._ctx(cap_dir=d))
        self.assertTrue(check["ok"])
        self.assertIn("未发现", check["detail"])
        self.assertNotIn("已加载", check["detail"])

    def test_loaded_registry_reports_loaded(self):
        d = support.write_cap_dir(
            {"f.m": "function f(a)\n% f\na;\nend\n",
             "capabilities.json": json.dumps(
                 {"capabilities": {"f": {"description": "demo"}}})})
        check = core._registry_check(self._ctx(cap_dir=d))
        self.assertTrue(check["ok"])
        self.assertIn("已加载", check["detail"])
        self.assertIn("1 条", check["detail"])

    def test_explicit_missing_registry_reports_not_loaded(self):
        d = support.write_cap_dir({"f.m": "function f(a)\n% f\na;\nend\n"})
        missing = os.path.join(d, "no-such-registry.json")
        check = core._registry_check(
            self._ctx(cap_dir=d, registry=missing))
        self.assertFalse(check["ok"])
        self.assertIn(missing, check["detail"])

    def test_merged_paths_all_listed(self):
        d1 = support.write_cap_dir(
            {"f.m": "function f(a)\n% f\na;\nend\n",
             "capabilities.json": json.dumps({"capabilities": {"f": {}}})})
        d2 = support.write_cap_dir(
            {"g.m": "function g(a)\n% g\na;\nend\n",
             "capabilities.json": json.dumps({"capabilities": {"g": {}}})})
        check = core._registry_check(
            self._ctx(cap_dir="%s%s%s" % (d1, os.pathsep, d2)))
        self.assertTrue(check["ok"])
        self.assertIn(os.path.join(d1, "capabilities.json"), check["detail"])
        self.assertIn(os.path.join(d2, "capabilities.json"), check["detail"])
        self.assertIn("2 条", check["detail"])


# ---------------------------------------------------------------- P2-6
class TestP26PackageRootConstraint(unittest.TestCase):
    """包函数的扫描根不能是 +pkg 目录本身：run 显式报错，不让 MATLAB
    报一个看不懂的"未定义函数 'pkg.fn'"。"""

    def _pkg_cap_dir(self):
        return support.write_cap_dir({
            os.path.join("+demo", "util.m"):
                "function out = util(a, b)\n% util\nout = a + b;\nend\n"})

    def test_run_from_package_root_rejected(self):
        d = self._pkg_cap_dir()
        pkg_root = os.path.join(d, "+demo")
        payload, code = core.dispatch(
            "run", ["demo.util"], {"backend": "fake", "cap_dir": pkg_root,
                                   "args": '{"a": 1, "b": 2}'})
        self.assertEqual(code, 2)
        err = payload["error"]
        self.assertEqual(err["code"], "USAGE_BAD_ARGUMENT")
        self.assertIn("父目录", (err["message"] or "") + (err["hint"] or ""))
        self.assertIn(pkg_root, err["message"] or "")

    def test_run_from_parent_root_ok(self):
        d = self._pkg_cap_dir()
        payload, code = core.dispatch(
            "run", ["demo.util"], {"backend": "fake", "cap_dir": d,
                                   "args": '{"a": 1, "b": 2}'})
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["target"], "demo.util")

    def test_list_from_package_root_still_advertises(self):
        """发现面照常列出（run 才是显式报错的地方）。"""
        d = self._pkg_cap_dir()
        code, payload, _ = support.cli_json(
            ["list", "--json", "--cap-dir", os.path.join(d, "+demo")])
        self.assertEqual(code, 0)
        ids = [c["id"] for c in payload["output"]["capabilities"]]
        self.assertIn("demo.util", ids)


# ---------------------------------------------------------------- P2-7
class TestP27ToolboxWording(unittest.TestCase):
    """工具箱函数口径：与基础函数同一机制，但有三类前提——写清楚。"""

    @staticmethod
    def _surface_entry():
        rows = [d for d in CAPABILITY_SURFACE
                if d["domain"] == "toolbox-functions"]
        assert len(rows) == 1
        return rows[0]

    def test_no_longer_claims_same_as_base(self):
        detail = self._surface_entry()["detail"]
        self.assertNotIn("与基础函数一样", detail)
        self.assertIn("同一套调用机制", detail)

    def test_states_the_three_preconditions(self):
        detail = self._surface_entry()["detail"]
        self.assertIn("CAPABILITY_DEPENDENCY_MISSING", detail)
        self.assertIn("OUTPUT_TYPE_UNSUPPORTED", detail)
        self.assertIn("实例方法", detail)
        self.assertIn("classdef", detail)

    def test_coverage_row_matches_surface(self):
        with open(COVERAGE_MD, "r", encoding="utf-8") as f:
            text = f.read()
        row = [ln for ln in text.splitlines()
               if ln.startswith("| 2 |") and "工具箱函数" in ln]
        self.assertEqual(len(row), 1)
        self.assertIn("同一套调用机制", row[0])
        self.assertIn("实例方法", row[0])
        self.assertNotIn("与基础函数一样可调", row[0])


if __name__ == "__main__":
    unittest.main()

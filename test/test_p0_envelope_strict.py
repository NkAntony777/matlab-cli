# -*- coding: utf-8 -*-
"""P0-2 / P0-5 的冻结测试：深层嵌套不再裸崩溃、信封恒为严格合法 JSON。

背景（全面审核 mvs_44db621d95324fa0ae4655e6f54e32af 判出的两条 P0）：
  - P0-2：嵌套 ≥1000 层的 JSON 让 indent 序列化抛 RecursionError ⇒
    stdout 空、无信封、exit=1（1 是 MATLAB 运行期错误的码位，被误占）；
    5000 层则退 5 INTERNAL_ERROR（用户输入病态被误标成内部错误）。
  - P0-5：入参里的 NaN/Infinity 让信封出现**裸 NaN token** ⇒
    严格 JSON 解析器（jsonschema / JS / jq）直接失败。

纪律：
  - 契约级用例走 `--backend fake`（毫秒级，不起 MATLAB）；
  - 严格 JSON 校验一律 `json.loads(text, parse_constant=raise)`
    （Python 默认解析器容忍 NaN，拿它验证不算数）；
  - 信封形态用 schemas/envelope.schema.json + jsonschema 校验；
  - 不新立错误码：CONTRACT.md §3 错误码表与 errors.ERR_CODES 的集合
    相等性是冻结测试，新码由契约收口方统一补 ⇒ 深度超限与非有限值
    统一报**已登记**的 INPUT_INVALID_VALUE / INPUT_INVALID_JSON（均退 3）。
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from matlab_cli import cli, core, envelope
from matlab_cli.envelope import canonical_json, ok_envelope, scan_json_tree
from matlab_cli.errors import CliError

from . import support


def strict_loads(text):
    """严格解析：parse_constant 一遇裸 NaN/Infinity 立即失败。"""
    def boom(const):
        raise ValueError("信封含裸 JSON 常量 %r（不是严格合法 JSON）" % const)
    return json.loads(text, parse_constant=boom)


def nest_lists(n, innermost=1):
    """n 层嵌套数组：[[[...innermost...]]]（审核 P0-2 原样形态）。"""
    value = innermost
    for _ in range(n):
        value = [value]
    return value


def nest_dicts(n, innermost=1):
    """n 层嵌套对象（叶子用 1：入参方向的 JSON null 会被判死，见 §4）。"""
    value = innermost
    for _ in range(n):
        value = {"x": value}
    return value


class EnvelopeSchemaMixin(unittest.TestCase):
    """信封必须过 schemas/envelope.schema.json（jsonschema，draft 2020-12）。"""

    @classmethod
    def setUpClass(cls):
        import jsonschema
        with open(os.path.join(support.REPO_ROOT, "schemas",
                               "envelope.schema.json"), "r",
                  encoding="utf-8") as f:
            cls.schema = json.load(f)
        cls.validator_cls = jsonschema.validators.validator_for(cls.schema)
        cls.validator_cls.check_schema(cls.schema)
        cls.validator = cls.validator_cls(cls.schema)

    def assert_schema_valid(self, payload):
        found = list(self.validator.iter_errors(payload))
        self.assertEqual(found, [], "信封不符合 schema：%s"
                         % [e.message for e in found])


class TestScanJsonTree(unittest.TestCase):
    """迭代式体检的边界：上限内放行、超限报错、非有限值报错。"""

    def test_at_limit_passes(self):
        self.assertIsNone(
            scan_json_tree(nest_lists(envelope.MAX_JSON_DEPTH)))
        self.assertIsNone(
            scan_json_tree(nest_dicts(envelope.MAX_JSON_DEPTH)))

    def test_over_limit_lists_raises_input_invalid_value(self):
        with self.assertRaises(CliError) as ctx:
            scan_json_tree(nest_lists(envelope.MAX_JSON_DEPTH + 1),
                           where="--args")
        err = ctx.exception
        self.assertEqual(err.code, "INPUT_INVALID_VALUE")
        self.assertEqual(err.exit_code, 3)
        self.assertEqual(err.detail["depth"],
                         envelope.MAX_JSON_DEPTH + 1)
        self.assertTrue(err.path.startswith("$[0]"))

    def test_over_limit_dicts_raises_with_path(self):
        with self.assertRaises(CliError) as ctx:
            scan_json_tree(nest_dicts(envelope.MAX_JSON_DEPTH + 1))
        self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
        self.assertTrue(ctx.exception.path.startswith("$.x"))

    def test_non_finite_raises_with_path(self):
        with self.assertRaises(CliError) as ctx:
            scan_json_tree({"a": [1.0, float("inf")]}, where="--args")
        self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
        self.assertEqual(ctx.exception.path, "$.a[1]")

    def test_finite_false_skips_non_finite(self):
        """信封方向不查非有限值（由 canonical_json 的 allow_nan=False 兜底）。"""
        self.assertIsNone(scan_json_tree({"a": float("nan")}, finite=False))

    def test_limit_is_well_below_the_serializer_crash_point(self):
        """indent 序列化实测 ~1000 层爆栈；上限必须远低于它，
        且高于任何现实的 MATLAB 入参/出参嵌套（struct/cell 现实 ≤ 10 层）。"""
        self.assertGreater(envelope.MAX_JSON_DEPTH, 16)
        self.assertLess(envelope.MAX_JSON_DEPTH, 500)


class TestCanonicalJsonStrictness(EnvelopeSchemaMixin):
    """序列化口径：严格合法 JSON、深层不再裸崩溃。"""

    def test_normal_envelope_is_strict_json_and_schema_valid(self):
        payload = ok_envelope(type_="t", provider="p",
                              input_={"a": 1}, output={"value": 2})
        text = canonical_json(payload)
        self.assertEqual(strict_loads(text), payload)
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        self.assert_schema_valid(payload)

    def test_deep_payload_is_cli_error_not_recursion_error(self):
        """1000 层：indent 编码器爆栈点之上 ⇒ 必须是 INPUT_INVALID_VALUE，
        绝不是 RecursionError 裸崩（P0-2 的改前形态：exit=1、stdout 空）。"""
        payload = ok_envelope(type_="t", provider="p",
                              input_={"deep": nest_lists(1000)},
                              output={})
        with self.assertRaises(CliError) as ctx:
            canonical_json(payload)
        self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_non_finite_never_serializes(self):
        """allow_nan=False：裸 NaN/Infinity 绝不出境（P0-5）。"""
        for bad in (float("nan"), float("inf"), float("-inf")):
            payload = ok_envelope(type_="t", provider="p",
                                  input_={"a": bad}, output={})
            with self.assertRaises(ValueError):
                canonical_json(payload)


class TestCliDeepNesting(EnvelopeSchemaMixin):
    """进程级：深层嵌套入参 ⇒ 显式报错 + 合法信封，绝不裸崩溃。"""

    def _run(self, args):
        proc = support.run_cli(list(args) + ["--backend", "fake"])
        out = proc.stdout.decode("utf-8")
        self.assertNotIn("Traceback",
                         proc.stderr.decode("utf-8", "replace"),
                         "不许裸 traceback（P0-2）")
        payload = strict_loads(out)  # 空 stdout / 裸 NaN 都会在这里失败
        self.assert_schema_valid(payload)
        return proc.returncode, payload

    def test_audit_repro_extra_key_deep_arrays(self):
        """审核原样复现：深层值放【额外键】（a/b 正常、deep 是嵌套数组）
        ⇒ 改前 exit=1 + 空 stdout；改后 exit=3 + INPUT_INVALID_VALUE。"""
        for n in (1000, 1500, 2000):
            arg = '{"a":1,"b":2,"deep":%s}' % ("[" * n + "1" + "]" * n)
            code, payload = self._run(
                ["run", "add_numbers", "--args", arg,
                 "--cap-dir", support.CAP_DIR])
            self.assertEqual(code, 3, "n=%d" % n)
            self.assertEqual(payload["error"]["code"],
                             "INPUT_INVALID_VALUE")

    def test_parse_time_recursion_error_is_input_error(self):
        """5000 层：解析期即爆栈 ⇒ INPUT_INVALID_VALUE（退 3），
        改前是 exit=5 INTERNAL_ERROR（输入病态被误标成内部错误）。"""
        arg = '{"a":1,"b":2,"deep":%s}' % ("[" * 5000 + "1" + "]" * 5000)
        code, payload = self._run(
            ["run", "add_numbers", "--args", arg,
             "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")

    def test_declared_param_deep_rejected_before_validation(self):
        """深层值放【声明参数】也应在校验层之前被体检拦下，
        不依赖 INPUT_SCHEMA_VIOLATION 兜（改前正是靠它才没崩）。"""
        arg = '{"a":%s,"b":2}' % ("[" * 1200 + "1" + "]" * 1200)
        code, payload = self._run(
            ["run", "add_numbers", "--args", arg,
             "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")

    def test_args_file_deep(self):
        """--args-file 形态（大数据通道）同样受护。"""
        tmp = tempfile.mkdtemp(prefix="p0-deep-")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "deep.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write('{"a":1,"b":2,"deep":%s}'
                    % ("[" * 1200 + "1" + "]" * 1200))
        code, payload = self._run(
            ["run", "add_numbers", "--args-file", path,
             "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")

    def test_within_limit_still_succeeds(self):
        """上限内的嵌套（20 层）必须照常成功——不许误伤。"""
        arg = '{"a":1,"b":2,"deep":%s}' % ("[" * 20 + "1" + "]" * 20)
        code, payload = self._run(
            ["run", "add_numbers", "--args", arg,
             "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])


class TestCliNonFinite(EnvelopeSchemaMixin):
    """进程级：非有限值入参 ⇒ 显式报错 + 严格合法信封。"""

    def _run(self, args):
        proc = support.run_cli(list(args) + ["--backend", "fake"])
        out = proc.stdout.decode("utf-8")
        payload = strict_loads(out)
        self.assert_schema_valid(payload)
        return proc.returncode, payload

    def test_non_finite_literals_rejected(self):
        """审核原样复现：--args 里写 NaN/Infinity ⇒ 改前 exit=0 +
        裸 NaN token；改后 exit=3 + INPUT_INVALID_JSON。"""
        for arg in ('{"a":NaN,"b":2}', '{"a":Infinity,"b":2}',
                    '{"a":-Infinity,"b":2}'):
            code, payload = self._run(
                ["run", "add_numbers", "--args", arg,
                 "--cap-dir", support.CAP_DIR])
            self.assertEqual(code, 3, arg)
            self.assertEqual(payload["error"]["code"],
                             "INPUT_INVALID_JSON")

    def test_overflow_literal_rejected_with_path(self):
        """1e999 解析成 inf（parse_constant 不拦数值溢出）⇒ 体检拦，
        并给出出错路径。"""
        code, payload = self._run(
            ["run", "add_numbers", "--args", '{"a":1e999,"b":2}',
             "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")
        self.assertEqual(payload["error"]["path"], "$.a")

    def test_set_values_rejected(self):
        """exec 的 --set name=<json> 同口径（同一 parse 路径）。"""
        for setv in ("a=NaN", "a=Infinity"):
            code, payload = self._run(
                ["run", "--expr", "a+1", "--set", setv])
            self.assertEqual(code, 3, setv)
            self.assertEqual(payload["error"]["code"],
                             "INPUT_INVALID_JSON")

    def test_mcp_run_shares_the_same_parse_path(self):
        """MCP 的 matlab_run 也把 args 当 JSON 字符串传进同一 parse 路径
        ⇒ 三入口一致（这里直接验 dispatch 层）。"""
        old = os.environ.get("MATLAB_CLI_HOME")
        os.environ["MATLAB_CLI_HOME"] = support.test_home()
        try:
            payload, code = core.dispatch(
                "run", ["add_numbers"],
                {"args": '{"a":NaN,"b":2}', "backend": "fake",
                 "cap_dir": support.CAP_DIR})
        finally:
            if old is None:
                os.environ.pop("MATLAB_CLI_HOME", None)
            else:
                os.environ["MATLAB_CLI_HOME"] = old
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_JSON")
        self.assert_schema_valid(strict_loads(canonical_json(payload)))


class TestTopLevelFallback(EnvelopeSchemaMixin):
    """cli.py 顶层兜底：任何异常都必须产出合法信封（P0-2 的落点）。"""

    def _main_capture(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(argv)
        return code, buf.getvalue()

    def test_unexpected_exception_yields_internal_error(self):
        """dispatch 抛未预期异常 ⇒ 退 5 + INTERNAL_ERROR + 合法信封
        （改前：exit=1、stdout 空、裸 traceback）。"""
        def boom(*a, **kw):
            raise RuntimeError("模拟未预期异常")

        with mock.patch.object(core, "dispatch", boom):
            code, text = self._main_capture(
                ["run", "add_numbers", "--args", '{"a":1,"b":2}',
                 "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 5)
        payload = strict_loads(text)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "INTERNAL_ERROR")
        self.assert_schema_valid(payload)

    def test_serialization_clierror_uses_its_registered_code(self):
        """canonical_json 抛 CliError（深度守卫）⇒ 按登记码退 3，
        不升级成 INTERNAL_ERROR。"""
        real = cli.canonical_json
        calls = []

        def flaky(payload):
            calls.append(payload)
            if len(calls) == 1:
                raise CliError("INPUT_INVALID_VALUE",
                               "嵌套超过 64 层上限", path="$.deep")
            return real(payload)

        with mock.patch.object(cli, "canonical_json", flaky):
            code, text = self._main_capture(
                ["run", "add_numbers", "--args", '{"a":1,"b":2}',
                 "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 3)
        payload = strict_loads(text)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")
        self.assert_schema_valid(payload)


if __name__ == "__main__":
    unittest.main()

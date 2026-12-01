# -*- coding: utf-8 -*-
"""P0-1 回归测试：数值声明必须接受数值数组/矩阵，且两条入参通道行为一致。

背景（全面审核判出的 P0-1）：能力参数声明为 double 时，
json_matches_declared 的数值分支只认标量，数组/矩阵入参一律被
INPUT_SCHEMA_VIOLATION（退 3）拒掉，与 schemas/type-mapping.json 的
double 行（scalar/vector/matrix/nd 均 supported）自相矛盾。

本文件锁定修复后的行为：

  1. 数值声明（double/single/各整型）接受形状规整的数值标量/向量/矩阵/nd；
  2. --args 与 --args-file 两条路径对同一份数组入参给出相同结果；
  3. 非数值（字符串/结构体/布尔/混合 cell）、空数组、不规整数组
     （ragged、嵌套深浅不一）仍**显式报错给 code**，不静默接受。

默认不启动 MATLAB：CLI 级用例走 `--backend fake`（毫秒级）。
"""

import json
import os
import shutil
import tempfile
import unittest

from matlab_cli import core, types
from matlab_cli.errors import CliError

from . import support


def _run(args=None, args_file=None, fn="add_numbers"):
    """进程内跑一次 run（fake 后端），返回 (payload, exit_code)。"""
    opts = {"backend": "fake", "cap_dir": support.CAP_DIR}
    if args is not None:
        opts["args"] = args
    if args_file:
        opts["args_file"] = args_file
    return core.dispatch("run", [fn], opts)


class TestNumericDeclarationAcceptsArrays(unittest.TestCase):
    """单元级：数值声明接受规整数值数组（与 type-mapping.json 对齐）。"""

    def test_double_accepts_scalar_vector_matrix_nd(self):
        for value in (3, 3.5, -0.25,
                      [1, 2, 3],
                      [[1, 2], [3, 4]],
                      [[[1, 2], [3, 4]], [[5, 6], [7, 8]]]):
            self.assertTrue(types.json_matches_declared(value, "double"),
                            "%r 应被 double 声明接受" % (value,))

    def test_integer_and_single_declarations_accept_arrays(self):
        for decl in ("single", "int8", "int32", "uint8", "int64"):
            self.assertTrue(types.json_matches_declared(2, decl), decl)
            self.assertTrue(types.json_matches_declared([1, 2], decl), decl)
            self.assertTrue(
                types.json_matches_declared([[1, 2], [3, 4]], decl), decl)

    def test_non_numeric_values_still_rejected(self):
        for value in ("x", {"k": 1}, True, [True, False], [1, "a"],
                      [{"k": 1}], [[1], "a"], None):
            self.assertFalse(types.json_matches_declared(value, "double"),
                             "%r 不应被 double 声明接受" % (value,))

    def test_other_declarations_unchanged(self):
        """修复不许波及其他声明分支。"""
        self.assertTrue(types.json_matches_declared(True, "logical"))
        self.assertTrue(types.json_matches_declared("x", "char"))
        self.assertTrue(types.json_matches_declared([1, "a"], "cell"))
        self.assertTrue(types.json_matches_declared({"k": 1}, "struct"))
        self.assertFalse(types.json_matches_declared("x", "double"))

    def test_empty_array_rejected_not_guessed(self):
        """空数组语义不唯一（空 double 还是空 cell）-> 显式拒绝。"""
        with self.assertRaises(CliError) as ctx:
            types.validate_declared_args({"a": []}, {"a": "double"}, "demo")
        self.assertEqual(ctx.exception.code, "INPUT_SCHEMA_VIOLATION")
        self.assertEqual(ctx.exception.path, "a")
        self.assertIn("空数组", ctx.exception.message)

    def test_ragged_array_rejected_with_hint(self):
        with self.assertRaises(CliError) as ctx:
            types.validate_declared_args({"a": [[1, 2], [3]]},
                                         {"a": "double"}, "demo")
        self.assertEqual(ctx.exception.code, "INPUT_SCHEMA_VIOLATION")
        self.assertIn("矩形", ctx.exception.hint or "")

    def test_mixed_depth_array_rejected(self):
        self.assertFalse(types.json_matches_declared([1, [2]], "double"))
        self.assertFalse(types.json_matches_declared([[1], [2, 3]], "double"))


class TestArrayArgsThroughCli(unittest.TestCase):
    """CLI 级：--args 与 --args-file 对数值数组行为一致（fake 后端）。"""

    ARRAY_PAYLOADS = [
        {"a": [1, 2, 3], "b": 2},
        {"a": [[1, 2], [3, 4]], "b": 2},
        {"a": [[[1, 2], [3, 4]], [[5, 6], [7, 8]]], "b": 2},
    ]

    def _args_file(self, payload):
        d = tempfile.mkdtemp(prefix="matlab-cli-p0-")
        # 用完即删：这些目录在 C 盘
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "args.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return p

    def test_args_accepts_numeric_arrays(self):
        for payload in self.ARRAY_PAYLOADS:
            out, code = _run(args=json.dumps(payload))
            self.assertEqual(code, 0, payload)
            self.assertTrue(out["ok"], payload)
            self.assertEqual(out["output"]["value"]["echo"], payload)

    def test_args_file_accepts_numeric_arrays(self):
        for payload in self.ARRAY_PAYLOADS:
            out, code = _run(args_file=self._args_file(payload))
            self.assertEqual(code, 0, payload)
            self.assertTrue(out["ok"], payload)
            self.assertEqual(out["output"]["value"]["echo"], payload)

    def test_two_channels_give_same_result(self):
        """同一份数组入参，两条路径必须给出相同结果。"""
        payload = {"a": [1, 2, 3], "b": 2}
        out_cli, code_cli = _run(args=json.dumps(payload))
        out_file, code_file = _run(args_file=self._args_file(payload))
        self.assertEqual(code_cli, code_file)
        self.assertEqual(out_cli["output"]["value"],
                         out_file["output"]["value"])

    def test_non_numeric_still_errors_with_code(self):
        for raw in ('{"a":"x","b":2}', '{"a":[1,"a"],"b":2}',
                    '{"a":[true,false],"b":2}', '{"a":[],"b":2}',
                    '{"a":[[1,2],[3]],"b":2}', '{"a":{"k":1},"b":2}'):
            out, code = _run(args=raw)
            self.assertEqual(code, 3, raw)
            self.assertFalse(out["ok"], raw)
            self.assertEqual(out["error"]["code"],
                             "INPUT_SCHEMA_VIOLATION", raw)
            self.assertEqual(out["error"]["path"], "a", raw)

    def test_non_numeric_via_args_file_errors_too(self):
        out, code = _run(args_file=self._args_file({"a": "x", "b": 2}))
        self.assertEqual(code, 3)
        self.assertEqual(out["error"]["code"], "INPUT_SCHEMA_VIOLATION")


class TestRealCliEntry(unittest.TestCase):
    """子进程级：python -m matlab_cli 真实出口（fake 后端，不启动 MATLAB）。"""

    def _args_file(self, payload):
        d = tempfile.mkdtemp(prefix="matlab-cli-p0-")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "args.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return p

    def test_real_cli_args_accepts_array(self):
        code, payload, _ = support.cli_json(
            ["run", "add_numbers", "--args", '{"a":[1,2,3],"b":2}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"]["value"]["echo"],
                         {"a": [1, 2, 3], "b": 2})

    def test_real_cli_args_file_accepts_array(self):
        p = self._args_file({"a": [1, 2, 3], "b": 2})
        code, payload, _ = support.cli_json(
            ["run", "add_numbers", "--args-file", p,
             "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["echo"],
                         {"a": [1, 2, 3], "b": 2})

    def test_real_cli_rejects_non_numeric(self):
        code, payload, _ = support.cli_json(
            ["run", "add_numbers", "--args", '{"a":"x","b":2}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_SCHEMA_VIOLATION")


def _nest_lists(n):
    v = 1
    for _ in range(n):
        v = [v]
    return v


class TestMergedArgsValidation(unittest.TestCase):
    """P1：体检与体积**合并为一次遍历**（envelope.scan_json_depth +
    core._validate_args）。

    背景（P1-D）：改前入参体检是 scan_json_tree（逐元素 Python 循环）
    ＋ json.dumps（算体积）两遍 ⇒ 1e6 标量的传参光体检就多付约 151 ms
    （float 口径实测 153.7 ms）。合并后可观测行为必须**逐字不变**：
    嵌套 ≥65 层 / 非有限值 / 超大规模仍显式报错退 3。
    """

    def test_flat_million_element_array_validates(self):
        """宽而浅的大数组必须秒过（不再逐元素走 Python 循环）。"""
        size = core._validate_args({"values": list(range(1000000))})
        self.assertGreater(size, 7000000)

    def test_depth_over_limit_rejected_with_path(self):
        with self.assertRaises(CliError) as ctx:
            core._validate_args({"a": _nest_lists(65), "b": 2})
        self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
        self.assertTrue(ctx.exception.path.startswith("$.a[0]"),
                        ctx.exception.path)

    def test_depth_at_limit_accepted(self):
        # dict(1) + 63 层 list = 64 层，正好在上限内
        core._validate_args({"a": _nest_lists(63)})

    def test_non_finite_rejected_with_path(self):
        with self.assertRaises(CliError) as ctx:
            core._validate_args({"a": [1.0, float("inf")], "b": 2})
        self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
        self.assertEqual(ctx.exception.path, "$.a[1]")

    def test_overflow_literal_rejected_with_path(self):
        with self.assertRaises(CliError) as ctx:
            core._validate_args({"a": 1e999})
        self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
        self.assertEqual(ctx.exception.path, "$.a")

    def test_too_large_rejected(self):
        with self.assertRaises(CliError) as ctx:
            core._validate_args({"v": list(range(9000000))})
        self.assertEqual(ctx.exception.code, "INPUT_TOO_LARGE")

    def test_scan_json_depth_matches_scan_json_tree(self):
        """两个体检函数对同一批结构的放行/拒绝结论必须一致。"""
        from matlab_cli import envelope
        for value in ({"a": 1}, [1, 2], {"a": {"b": [1, {"c": 2}]}},
                      _nest_lists(64), _nest_lists(65),
                      {"a": _nest_lists(65)}):
            def raises(fn):
                try:
                    fn()
                    return False
                except CliError:
                    return True
            self.assertEqual(
                raises(lambda: envelope.scan_json_tree(value, where="t")),
                raises(lambda: envelope.scan_json_depth(value, where="t")),
                repr(value)[:60])

    def test_cli_level_deep_args_exit_3(self):
        """端到端：65 层入参走 CLI 仍退 3 + INPUT_INVALID_VALUE。"""
        out, code = _run(args=json.dumps({"a": _nest_lists(65), "b": 2}))
        self.assertEqual(code, 3)
        self.assertEqual(out["error"]["code"], "INPUT_INVALID_VALUE")

    def test_cli_level_overflow_literal_exit_3(self):
        out, code = _run(args='{"a": [1e999], "b": 2}')
        self.assertEqual(code, 3)
        self.assertEqual(out["error"]["code"], "INPUT_INVALID_VALUE")


if __name__ == "__main__":
    unittest.main()

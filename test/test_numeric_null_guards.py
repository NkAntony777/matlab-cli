# -*- coding: utf-8 -*-
"""**数值精度与 null 的入参护栏**（#16）。

两处"静默放行"：

  ① **深度扫描器在混合容器里漏检越界大整数**：``scan_json_depth`` 只有
     "宽而浅"（孩子全是标量）的快路才做 2^53 判定；一旦容器里**还嵌着别的
     容器**，逐元素分支对 int 子节点直接 ``continue``，越界整数整个漏检
     （``{"a": [1, [2], 9007199254740993]}`` 会被静默送进 MATLAB）。
     ``scan_json_tree`` 拦得住，而 happy path 用的正是 ``scan_json_depth``
     ⇒ 两个扫描器口径不一，且漏的是生产路径。

  ② **null 静默放行**：类型映射表把 JSON null 标成入参方向 unsupported
     （CONTRACT §4），但实现只在 ``validate_declared_args`` 里对**已声明
     类型**的参数、且只在**顶层**调 ``check_input_supported``。没声明类型的
     参数、以及任何嵌套位置的 null 都会一路走到 MATLAB，被 jsondecode 悄悄
     变成 ``[]``。

**float 不受 2^53 约束**（既定的设计决策，见
test_p1_diagnostics_honesty.TestP15Int64Precision.test_big_float_accepted）：
float 本身就是近似值，写 ``1e300`` 的调用方本就不指望末位精确，拦它只会
把合法的科学计数法传参判死。只有 JSON **整数**字面量才带"精确"的承诺。
"""

import unittest

from matlab_cli import envelope

LIMIT = 2 ** 53
BIG = LIMIT + 1
SCANNERS = (envelope.scan_json_tree, envelope.scan_json_depth)


class TestDepthScannerNoLongerLeaksBigInts(unittest.TestCase):
    """修复前这些形状会被 scan_json_depth 静默放行。"""

    LEAKY = (
        {"a": [1, [2], BIG]},          # list 里嵌 list
        {"a": {"b": 1, "c": {"d": 2}}, "e": BIG},
        [[BIG], 1],
        {"a": [[], BIG]},
        [[], [BIG]],
    )

    def test_mixed_containers_are_scanned(self):
        for payload in self.LEAKY:
            for scan in SCANNERS:
                with self.subTest(payload=payload, scan=scan.__name__):
                    with self.assertRaises(Exception) as caught:
                        scan(payload, where="--args")
                    self.assertEqual(caught.exception.code,
                                     "INPUT_INVALID_VALUE")

    def test_error_path_points_at_the_offender(self):
        with self.assertRaises(Exception) as caught:
            envelope.scan_json_depth({"a": [1, [2], BIG]}, where="--args")
        self.assertEqual(caught.exception.path, "$.a[2]")

    def test_negative_overflow_in_mixed_container(self):
        with self.assertRaises(Exception) as caught:
            envelope.scan_json_depth({"a": [1, [2], -BIG]}, where="--args")
        self.assertEqual(caught.exception.code, "INPUT_INVALID_VALUE")

    def test_bool_is_not_treated_as_a_number(self):
        """bool 是 int 的子类，但 type(True) is bool ⇒ 绝不能被当成越界整数。"""
        for scan in SCANNERS:
            with self.subTest(scan=scan.__name__):
                scan({"a": [True, False, [1]]}, where="--args")

    def test_in_range_ints_in_mixed_containers_pass(self):
        for scan in SCANNERS:
            with self.subTest(scan=scan.__name__):
                scan({"a": [1, [2], LIMIT, -LIMIT]}, where="--args")

    def test_wide_and_shallow_fast_path_still_catches(self):
        big = [1] * 1000 + [BIG]
        with self.assertRaises(Exception) as caught:
            envelope.scan_json_depth({"v": big}, where="--args")
        self.assertEqual(caught.exception.code, "INPUT_INVALID_VALUE")


class TestFloatsStayAllowed(unittest.TestCase):
    """float 是近似值 ⇒ 不受 2^53 约束（别把科学计数法传参判死）。"""

    def test_big_floats_pass(self):
        for value in (1e300, -1e300, 1e18, 9.3e18, float(LIMIT) + 0.5):
            for scan in SCANNERS:
                with self.subTest(value=value, scan=scan.__name__):
                    scan(value, where="--args")

    def test_big_floats_inside_containers_pass(self):
        for payload in ({"a": [1.0, 1e18]},
                        {"a": {"b": 1e300}},
                        [[1e300], 1.0]):
            for scan in SCANNERS:
                with self.subTest(payload=payload, scan=scan.__name__):
                    scan(payload, where="--args")

    def test_non_finite_floats_still_refused(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(Exception) as caught:
                envelope.scan_json_tree(value, where="--args")
            self.assertEqual(caught.exception.code, "INPUT_INVALID_VALUE")


class TestNullIsRejectedOnInput(unittest.TestCase):

    def test_top_level_null(self):
        for scan in SCANNERS:
            with self.subTest(scan=scan.__name__):
                with self.assertRaises(Exception) as caught:
                    scan(None, where="--args")
                self.assertEqual(caught.exception.code,
                                 "INPUT_TYPE_UNSUPPORTED")

    def test_nested_null(self):
        for payload in ({"a": None}, {"a": [1, None]}, {"a": {"b": None}},
                        [None], [[None]], {"a": [1, [None]]}):
            for scan in SCANNERS:
                with self.subTest(payload=payload, scan=scan.__name__):
                    with self.assertRaises(Exception) as caught:
                        scan(payload, where="--args")
                    self.assertEqual(caught.exception.code,
                                     "INPUT_TYPE_UNSUPPORTED")

    def test_null_inside_mixed_container(self):
        """修复前同样漏：含子容器的逐元素分支只判 int，null 直接 continue。"""
        for scan in SCANNERS:
            with self.subTest(scan=scan.__name__):
                with self.assertRaises(Exception) as caught:
                    scan({"a": [1, [2], None]}, where="--args")
                self.assertEqual(caught.exception.code,
                                 "INPUT_TYPE_UNSUPPORTED")

    def test_error_path_is_precise(self):
        with self.assertRaises(Exception) as caught:
            envelope.scan_json_tree({"a": {"b": [1, None]}}, where="--args")
        self.assertEqual(caught.exception.path, "$.a.b[1]")

    def test_envelope_direction_still_allows_null(self):
        """信封方向（finite=False）必须继续放行 null：error/value 本来就是 null。"""
        envelope.scan_json_tree({"error": None, "output": {"value": None}},
                                where="信封", finite=False)

    def test_empty_containers_are_not_null(self):
        for payload in ({}, [], {"a": []}, {"a": {}}):
            for scan in SCANNERS:
                with self.subTest(payload=payload, scan=scan.__name__):
                    scan(payload, where="--args")


class TestScannerParity(unittest.TestCase):
    """两个扫描器口径必须一致。"""

    def test_both_scanners_agree_on_new_rules(self):
        cases = [
            (None, "INPUT_TYPE_UNSUPPORTED"),
            ({"a": None}, "INPUT_TYPE_UNSUPPORTED"),
            ({"a": [1, [2], None]}, "INPUT_TYPE_UNSUPPORTED"),
            (BIG, "INPUT_INVALID_VALUE"),
            ({"a": [BIG]}, "INPUT_INVALID_VALUE"),
            ({"a": [1, [2], BIG]}, "INPUT_INVALID_VALUE"),
        ]
        for value, code in cases:
            for scan in SCANNERS:
                with self.subTest(value=value, scan=scan.__name__):
                    with self.assertRaises(Exception) as caught:
                        scan(value, where="--args")
                    self.assertEqual(caught.exception.code, code)

    def test_both_scanners_agree_on_allowed_values(self):
        for value in ({"a": [1, [2], 3]}, [1e300, [2.0]], {"a": {}}, []):
            for scan in SCANNERS:
                with self.subTest(value=value, scan=scan.__name__):
                    scan(value, where="--args")

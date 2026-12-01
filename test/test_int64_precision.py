# -*- coding: utf-8 -*-
"""int64/uint64 出参按整数原值诊断；默认单测，真机显式开关。"""
import os
import unittest

from matlab_cli import envelope

from . import real_env
from . import support

LIMIT = 2 ** 53


class TestInt64InputBoundary(unittest.TestCase):
    def test_boundaries(self):
        for value in (-LIMIT, LIMIT):
            envelope.scan_json_tree(value, where="--args")
        for value in (-LIMIT - 1, LIMIT + 1):
            with self.assertRaises(Exception) as caught:
                envelope.scan_json_tree(value, where="--args")
            self.assertEqual(caught.exception.code, "INPUT_INVALID_VALUE")


@unittest.skipUnless(os.environ.get("MATLAB_CLI_REAL_TESTS") == "1",
                     "真实 MATLAB 验证需 MATLAB_CLI_REAL_TESTS=1")
class TestInt64RealMatlab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # **私有 HOME + 自建会话**（hermetic）：
        # 改前硬编码 D:\tmp\matlab-cli-diag-home 并要求"机器上已有会话"，
        # 于是干净机器上直接 Skip（等于没测），机器上残留孤儿会话时反而退 4
        # （审计实跑 6 项红：BACKEND_UNAVAILABLE「常驻会话 MATLAB_xxxx
        # 没有请求服务端端点」）。
        cls.session = real_env.ENV.ensure_session()

    def _codes(self, expr):
        code, payload, _ = real_env.cli_json(
            ["run", "--expr", expr, "--backend", "daemon", "--json"])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"], payload)
        return [warning["code"] for warning in payload["warnings"]]

    def test_signed_boundaries(self):
        for value, expected in ((LIMIT, False), (-LIMIT, False),
                                (LIMIT + 1, True), (-LIMIT - 1, True)):
            with self.subTest(value=value):
                codes = self._codes("int64(%d)" % value)
                self.assertEqual("INT64_PRECISION" in codes, expected)

    def test_int64_min(self):
        self.assertIn("INT64_PRECISION", self._codes("int64(-9223372036854775807)-int64(1)"))

    def test_uint64_max(self):
        self.assertIn("INT64_PRECISION", self._codes("uint64(18446744073709551615)"))

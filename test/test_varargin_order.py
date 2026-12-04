# -*- coding: utf-8 -*-
"""**varargin 实参顺序**的锁定测试（#6）。

varargin 的实参是**位置参数**：谁排第几必须由调用方决定。修复前有两处
"静默"缺陷：

  ① ``extra = sorted(set(args) - set(params))`` —— 按**字母序**重排。
     ``{"a":1,"z":2,"b":3}`` 会被排成 ``a, b, z``，值悄悄换到别的位置上，
     返回还是 ok=true，调用方无从发现；
  ② 显式传 ``varargin`` 键会被**静默丢弃**：它既不在 extra 里（因为它在
     params 里），也不进 ordered（循环里 ``continue`` 掉了）—— 函数一个
     vararg 都收不到，同样没有任何提示。
"""

import json
import os
import shutil
import tempfile
import unittest

from matlab_cli import core
from matlab_cli.errors import CliError


class VararginTestBase(unittest.TestCase):
    def setUp(self):
        self.cap_dir = tempfile.mkdtemp(prefix="matlab-cli varargin ")
        self.addCleanup(shutil.rmtree, self.cap_dir, True)
        self._write("va_demo.m",
                    "function out = va_demo(a, varargin)\n"
                    "  out = a;\nend\n")
        self._write("plain_demo.m",
                    "function out = plain_demo(a)\n  out = a;\nend\n")

    def _write(self, name, body):
        with open(os.path.join(self.cap_dir, name), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(body)

    def _ctx(self):
        opts = dict(core.DEFAULT_OPTIONS)
        opts["cap_dir"] = self.cap_dir
        opts["backend"] = "fake"
        return core.Ctx(opts)

    def _ordered(self, fn, args_json):
        # 经 json.loads 还原"文档序"（与真实 --args 路径一致）
        args = json.loads(args_json)
        _cap, ordered, _w, _cwd, _n = core._prepare_run(self._ctx(), fn, args)
        return ordered


class TestExtraArgumentOrder(VararginTestBase):

    def test_extra_args_keep_document_order(self):
        ordered = self._ordered("va_demo", '{"a": 1, "z": 2, "b": 3}')
        self.assertEqual(list(ordered.keys()), ["a", "z", "b"])
        self.assertEqual(ordered["z"], 2)

    def test_reverse_alphabetical_order_is_preserved(self):
        ordered = self._ordered("va_demo", '{"a": 1, "zz": 9, "aa": 8}')
        self.assertEqual(list(ordered.keys()), ["a", "zz", "aa"])

    def test_named_params_come_before_extras(self):
        ordered = self._ordered("va_demo", '{"x": 5, "a": 1}')
        self.assertEqual(list(ordered.keys())[0], "a")

    def test_function_without_varargin_still_ignores_extras(self):
        ctx = self._ctx()
        args = json.loads('{"a": 1, "junk": 2}')
        _cap, ordered, warnings, _cwd, _n = core._prepare_run(
            ctx, "plain_demo", args)
        self.assertEqual(list(ordered.keys()), ["a"])
        self.assertEqual(warnings[0]["code"], "EXTRA_ARGUMENTS_IGNORED")


class TestExplicitVararginKey(VararginTestBase):

    def test_explicit_varargin_array_is_expanded(self):
        ordered = self._ordered("va_demo", '{"a": 1, "varargin": [2, 3, 4]}')
        self.assertEqual(list(ordered.values()), [1, 2, 3, 4])
        self.assertEqual(list(ordered.keys()),
                         ["a", "mc_varargin_1", "mc_varargin_2",
                          "mc_varargin_3"])

    def test_empty_varargin_array_is_allowed(self):
        ordered = self._ordered("va_demo", '{"a": 1, "varargin": []}')
        self.assertEqual(list(ordered.keys()), ["a"])

    def test_non_array_varargin_is_a_decidable_error(self):
        with self.assertRaises(CliError) as ctx:
            self._ordered("va_demo", '{"a": 1, "varargin": 7}')
        self.assertEqual(ctx.exception.code, "INPUT_INVALID_VALUE")
        self.assertEqual(ctx.exception.path, "varargin")

    def test_mixing_both_forms_is_refused(self):
        with self.assertRaises(CliError) as ctx:
            self._ordered("va_demo",
                          '{"a": 1, "varargin": [2], "z": 3}')
        self.assertEqual(ctx.exception.code, "USAGE_CONFLICTING_ARGUMENTS")

    def test_varargin_key_on_function_without_varargin_is_ignored(self):
        ctx = self._ctx()
        args = json.loads('{"a": 1, "varargin": [2]}')
        _cap, ordered, warnings, _cwd, _n = core._prepare_run(
            ctx, "plain_demo", args)
        self.assertEqual(list(ordered.keys()), ["a"])
        self.assertEqual(warnings[0]["code"], "EXTRA_ARGUMENTS_IGNORED")

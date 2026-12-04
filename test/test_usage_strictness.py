# -*- coding: utf-8 -*-
"""**用法侧的静默错结果**（审核 #17-⑧）。

四处"看起来成功、其实没按你说的做"：

  ① `--set` 的变量名用 Python 的 `isidentifier()` 判 ⇒ 放过 `_x`（MATLAB 要求
     以字母开头）、`for` / `class` / `end`（MATLAB 保留字）、以及超长名
     （MATLAB 静默截到 `namelengthmax`，`--capture-workspace` 读回来的名字
     和你写的不是同一个）。现在按 MATLAB 规则判，非法名直接退 2。
  ② `--set x=1 --set x=2` 改前是 dict 覆盖 ⇒ 前一个值**静默丢掉**。现在报错。
  ③ `--batch '[]'` 改前当成功返回（`ok=true`、`results=[]`）⇒ 调用方以为跑完了。
     现在报 `INPUT_EMPTY`（退 3）。
  ④ 同一能力目录用不同大小写（或经 symlink）传两次 ⇒ 改前按裸 `abspath`
     去重，同一能力被列两次并误报 `DUPLICATE_CAPABILITY_ID`。现在去重键折叠
     大小写与符号链接。
"""

import os
import tempfile
import unittest

from matlab_cli import core, discovery
from matlab_cli.errors import CliError

from . import support


class TestMatlabIdentifierRules(unittest.TestCase):

    def test_accepts_matlab_names(self):
        for name in ("a", "x1", "abc_def", "A1_b", "变量", "a" * 63):
            self.assertTrue(core._is_matlab_identifier(name), name)

    def test_rejects_leading_underscore(self):
        """Python 认 `_x`，MATLAB 不认（变量名必须以字母开头）。"""
        self.assertFalse(core._is_matlab_identifier("_x"))
        self.assertFalse(core._is_matlab_identifier("_"))

    def test_rejects_matlab_keywords(self):
        for kw in ("for", "classdef", "end", "while", "function", "global",
                   "switch", "try", "catch", "otherwise", "parfor", "spmd",
                   "break", "case", "continue", "else", "elseif", "if",
                   "return", "persistent"):
            self.assertFalse(core._is_matlab_identifier(kw), kw)

    def test_builtin_function_names_are_allowed(self):
        """`class` / `size` 是**内置函数名**而不是保留字 ⇒ MATLAB 允许同名变量。"""
        for name in ("class", "size", "end_"):
            self.assertTrue(core._is_matlab_identifier(name), name)

    def test_rejects_leading_digit_and_junk(self):
        for bad in ("1x", "not a name", "x-y", "x.y", "", "a b"):
            self.assertFalse(core._is_matlab_identifier(bad), repr(bad))

    def test_rejects_over_namelengthmax(self):
        """超长名会被 MATLAB 静默截断 ⇒ 读回来的变量名不是同一个。"""
        self.assertFalse(core._is_matlab_identifier("a" * 64))


class TestParseSetValues(unittest.TestCase):

    def test_basic(self):
        self.assertEqual(core._parse_set_values(["a=1", "b=[1,2]"]),
                         {"a": 1, "b": [1, 2]})

    def test_duplicate_name_is_explicit_error(self):
        with self.assertRaises(CliError) as ctx:
            core._parse_set_values(["x=1", "x=2"])
        self.assertEqual(ctx.exception.code, "USAGE_BAD_ARGUMENT")
        self.assertIn("x", ctx.exception.message)

    def test_bad_name_is_explicit_error(self):
        for bad in ("_x=1", "for=1", "not a name=1", "a" * 64 + "=1"):
            with self.assertRaises(CliError) as ctx:
                core._parse_set_values([bad])
            self.assertEqual(ctx.exception.code, "USAGE_BAD_ARGUMENT", bad)
            self.assertIn("namelengthmax", ctx.exception.hint)


class TestCliSetAndBatchStrictness(unittest.TestCase):

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="matlab-cli-strict-",
                                    dir=support._tmp_root())

    def _cli(self, args):
        return support.cli_json(args + ["--backend", "fake"],
                                extra_env={"MATLAB_CLI_HOME": self.home})

    def test_set_bad_names_exit_2(self):
        for bad in ("_x=1", "for=1", "a" * 64 + "=1"):
            code, payload, _ = self._cli(
                ["run", "--expr", "1", "--set", bad, "--cap-dir",
                 support.CAP_DIR])
            self.assertEqual(code, 2, payload.get("error"))
            self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_set_duplicate_exits_2(self):
        code, payload, _ = self._cli(
            ["run", "--expr", "1", "--set", "x=1", "--set", "x=2",
             "--cap-dir", support.CAP_DIR])
        self.assertEqual(code, 2, payload.get("error"))
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_empty_batch_is_not_success(self):
        code, payload, _ = self._cli(
            ["run", "add_numbers", "--batch", "[]", "--cap-dir",
             support.CAP_DIR])
        self.assertEqual(code, 3, payload.get("error"))
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "INPUT_EMPTY")

    def test_empty_batch_file_is_not_success(self):
        path = os.path.join(self.home, "empty.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[]")
        code, payload, _ = self._cli(
            ["run", "add_numbers", "--batch-file", path, "--cap-dir",
             support.CAP_DIR])
        self.assertEqual(code, 3, payload.get("error"))
        self.assertEqual(payload["error"]["code"], "INPUT_EMPTY")


class TestScanDirsDedup(unittest.TestCase):

    def setUp(self):
        self.dir = support.write_cap_dir({
            "demo_one.m": "function y = demo_one(x)\n%DEMO_ONE\n    y = x;\nend\n",
        })

    def test_same_dir_twice_yields_one_capability(self):
        caps = discovery.scan_dirs([self.dir, self.dir])
        self.assertEqual([c["id"] for c in caps], ["demo_one"])

    @unittest.skipUnless(os.path.normcase("A") != "A",
                         "只有大小写不敏感的文件系统（Windows）才有这个坑")
    def test_case_variant_dir_yields_one_capability(self):
        caps = discovery.scan_dirs([self.dir, self.dir.upper()])
        self.assertEqual([c["id"] for c in caps], ["demo_one"],
                         "同一目录的不同大小写写法必须去重")

    def test_aliased_dir_yields_one_capability(self):
        """同一目录的别名（符号链接 / Windows junction）只算一个能力。

        没有符号链接权限的 Windows 退回 junction（不需要权限）⇒ 用例不再跳过。
        """
        link = os.path.join(os.path.dirname(self.dir), "link-%s"
                            % os.path.basename(self.dir))
        if not support.make_dir_alias(self.dir, link):
            self.skipTest("本机既建不了符号链接也建不了 junction")
        self.addCleanup(support.remove_dir_alias, link)
        caps = discovery.scan_dirs([self.dir, link])
        self.assertEqual([c["id"] for c in caps], ["demo_one"])

    def test_two_real_duplicates_still_reported(self):
        """真·重名（两个不同文件）仍要能被 list 报出来。"""
        other = support.write_cap_dir({
            "demo_one.m": "function y = demo_one(x)\n%DEMO_ONE\n    y = x;\nend\n",
        })
        caps = discovery.scan_dirs([self.dir, other])
        self.assertEqual([c["id"] for c in caps], ["demo_one", "demo_one"])


if __name__ == "__main__":
    unittest.main()

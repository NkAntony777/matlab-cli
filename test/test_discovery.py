# -*- coding: utf-8 -*-
"""能力发现测试：签名 / docstring / sha256 / 工具箱 / 解析失败不静默跳过。"""

import os
import unittest

from matlab_cli import discovery
from matlab_cli.errors import CliError

from . import support


class TestSignatureParsing(unittest.TestCase):
    def test_simple_output(self):
        sig = discovery.parse_signature("function out = f(a, b)\nend\n")
        self.assertEqual(sig["name"], "f")
        self.assertEqual(sig["outputs"], ["out"])
        self.assertEqual(sig["params"], ["a", "b"])

    def test_no_output(self):
        sig = discovery.parse_signature("function f(a)\nend\n")
        self.assertEqual(sig["outputs"], [])
        self.assertEqual(sig["params"], ["a"])

    def test_multiple_outputs(self):
        sig = discovery.parse_signature("function [a, b] = f(x)\nend\n")
        self.assertEqual(sig["outputs"], ["a", "b"])

    def test_tilde_output_is_supported(self):
        sig = discovery.parse_signature("function ~ = f(a)\nend\n")
        self.assertEqual(sig["outputs"], ["~"])

    def test_varargin(self):
        sig = discovery.parse_signature("function out = f(a, varargin)\nend\n")
        self.assertEqual(sig["params"], ["a", "varargin"])

    def test_continuation_line(self):
        sig = discovery.parse_signature(
            "function out = f(a, ...\n    b)\nend\n")
        self.assertEqual(sig["params"], ["a", "b"])

    def test_no_function_header_is_script(self):
        self.assertIsNone(discovery.parse_signature("% just a script\nx = 1;\n"))

    def test_unparsable_header_raises_with_code(self):
        with self.assertRaises(CliError) as ctx:
            discovery.parse_signature("function out = f(a,\n    b)\nend\n")
        self.assertEqual(ctx.exception.code, "CAPABILITY_SIGNATURE_UNPARSABLE")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_arguments_block_types(self):
        src = ("function out = f(a, b)\n"
               "arguments\n"
               "    a (1,1) double\n"
               "    b string = \"x\"\n"
               "end\n"
               "out = a;\n")
        sig = discovery.parse_signature(src)
        self.assertEqual(sig["params_declared"]["a"]["type"], "double")
        self.assertEqual(sig["params_declared"]["b"]["type"], "string")
        self.assertEqual(sig["params_declared"]["b"]["default"], '"x"')


class TestDocstring(unittest.TestCase):
    def test_first_line_of_comment_block(self):
        src = ("function out = f(a)\n"
               "% 第一行说明\n"
               "% 第二行说明\n"
               "out = a;\n")
        self.assertEqual(discovery.parse_docstring(src, 0), "第一行说明")

    def test_no_docstring(self):
        self.assertIsNone(discovery.parse_docstring("function out = f(a)\nend\n", 0))


class TestScanDir(unittest.TestCase):
    def test_scan_finds_functions_and_scripts(self):
        caps = discovery.scan_dir(support.CAP_DIR)
        ids = [c["id"] for c in caps]
        self.assertIn("add_numbers", ids)
        self.assertIn("demo_script", ids)
        kinds = {c["id"]: c["kind"] for c in caps}
        self.assertEqual(kinds["add_numbers"], "function")
        self.assertEqual(kinds["demo_script"], "script")

    def test_every_capability_has_sha256_and_docstring_field(self):
        for cap in discovery.scan_dir(support.CAP_DIR):
            self.assertRegex(cap["sha256"], r"^[0-9a-f]{64}$", cap["id"])
            self.assertIn("docstring", cap)
            self.assertIn("toolboxes", cap)
            self.assertTrue(os.path.isabs(cap["file"]))

    def test_sha256_matches_file(self):
        caps = discovery.scan_dir(support.CAP_DIR)
        cap = [c for c in caps if c["id"] == "add_numbers"][0]
        self.assertEqual(cap["sha256"], support.sha256_of(cap["file"]))

    def test_registry_merges_declared_types_and_toolboxes(self):
        reg = discovery.load_registry(
            os.path.join(support.CAP_DIR, "capabilities.json"))
        caps = discovery.scan_dir(support.CAP_DIR, reg)
        cap = [c for c in caps if c["id"] == "add_numbers"][0]
        self.assertEqual(cap["params_declared"]["a"]["type"], "double")
        self.assertEqual(cap["toolboxes"], ["MATLAB"])

    def test_unparsable_signature_is_reported_not_skipped(self):
        d = support.write_cap_dir({
            "broken.m": "function out = broken(a,\n    b)\n% 故意跨行\nend\n",
            "fine.m": "function out = fine(x)\n% fine\nout = x;\nend\n",
        })
        caps = discovery.scan_dir(d)
        by_id = {c["id"]: c for c in caps}
        self.assertIn("broken", by_id)
        self.assertIsNotNone(by_id["broken"]["signature_error"])
        self.assertEqual(by_id["broken"]["signature_error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")
        # 好的那个仍在列表里
        self.assertIn("fine", by_id)

    def test_list_reports_unparsable_in_warnings(self):
        d = support.write_cap_dir({
            "broken.m": "function out = broken(a,\n    b)\nend\n",
        })
        code, payload, _ = support.cli_json(["list", "--cap-dir", d])
        self.assertEqual(code, 0)
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("CAPABILITY_SIGNATURE_UNPARSABLE", codes)
        self.assertEqual(payload["output"]["signature_unparsable"],
                         ["broken.m"])

    def test_list_strict_fails_with_exit_4(self):
        d = support.write_cap_dir({
            "broken.m": "function out = broken(a,\n    b)\nend\n",
        })
        code, payload, _ = support.cli_json(["list", "--cap-dir", d, "--strict"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")

    def test_find_capability_unknown_uses_exit_2(self):
        """未知能力 id -> USAGE_UNKNOWN_CAPABILITY（退出码 2，与既有约定一致）。"""
        with self.assertRaises(CliError) as ctx:
            discovery.find_capability(support.CAP_DIR, "nope")
        self.assertEqual(ctx.exception.code, "USAGE_UNKNOWN_CAPABILITY")
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_find_capability_unparsable_uses_exit_4(self):
        d = support.write_cap_dir({
            "broken.m": "function out = broken(a,\n    b)\nend\n",
        })
        with self.assertRaises(CliError) as ctx:
            discovery.find_capability(d, "broken")
        self.assertEqual(ctx.exception.code, "CAPABILITY_SIGNATURE_UNPARSABLE")
        self.assertEqual(ctx.exception.exit_code, 4)


# ---------------------------------------------------------------- 包函数

class TestPackageFunctions(unittest.TestCase):
    """包函数（+pkg 目录）：能力 id = <pkg>.<fn>。"""

    def _cap_dir(self):
        return support.write_cap_dir({
            os.path.join("+demo", "util.m"):
                "function out = util(a, b)\n"
                "% util —— 包函数演示：两个标量相加。\n"
                "out = a + b;\n"
                "end\n",
        })

    def test_package_function_is_discovered(self):
        d = self._cap_dir()
        caps = discovery.scan_dir(d)
        self.assertIn("demo.util", [c["id"] for c in caps])
        cap = [c for c in caps if c["id"] == "demo.util"][0]
        self.assertEqual(cap["kind"], "package_function")
        self.assertEqual(cap["file"], os.path.join(d, "+demo", "util.m"))
        self.assertEqual(cap["relpath"], os.path.join("+demo", "util.m"))
        self.assertEqual(cap["signature"]["name"], "util")
        self.assertEqual(cap["signature"]["params"], ["a", "b"])
        self.assertEqual(cap["params"], ["a", "b"])
        self.assertEqual(cap["outputs"], ["out"])
        self.assertEqual(cap["docstring"], "util —— 包函数演示：两个标量相加。")
        self.assertEqual(cap["sha256"], support.sha256_of(cap["file"]))
        self.assertEqual(cap["bytes"], os.path.getsize(cap["file"]))
        self.assertIsNone(cap["signature_error"])

    def test_find_capability_resolves_package_function(self):
        d = self._cap_dir()
        cap = discovery.find_capability(d, "demo.util")
        self.assertEqual(cap["id"], "demo.util")
        self.assertEqual(cap["file"], os.path.join(d, "+demo", "util.m"))

    def test_package_script_is_legit_not_an_error(self):
        """+pkg 里没有 function 头的文件是脚本（合法），不是签名错误。"""
        d = support.write_cap_dir({
            os.path.join("+demo", "helper.m"):
                "% helper —— 包里的脚本（合法）。\ndisp('hi');\n",
        })
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "demo.helper"][0]
        self.assertEqual(cap["kind"], "script")
        self.assertIsNone(cap["signature_error"])

    def test_plain_directory_behaviour_unchanged(self):
        """普通目录（无包前缀）的老行为不能变。"""
        d = support.write_cap_dir({
            "plain_fn.m": "function out = plain_fn(a)\n% plain_fn\nout = a;\nend\n",
            "plain_script.m": "% plain_script\ndisp('hi');\n",
        })
        caps = discovery.scan_dir(d)
        kinds = {c["id"]: c["kind"] for c in caps}
        self.assertEqual(kinds, {"plain_fn": "function", "plain_script": "script"})

    def test_nested_package_namespace(self):
        d = support.write_cap_dir({
            os.path.join("+a", "+b", "deep.m"):
                "function out = deep(x)\n% deep\nout = x;\nend\n",
        })
        caps = discovery.scan_dir(d)
        self.assertIn("a.b.deep", [c["id"] for c in caps])

    def test_package_visible_in_shallow_scan(self):
        """浅扫（"当前工作目录"模式）也要看得见 +pkg 包目录。"""
        d = support.write_cap_dir({
            os.path.join("+demo", "util.m"):
                "function out = util(a)\n% util\nout = a;\nend\n",
            "plain.m": "function out = plain(a)\n% plain\nout = a;\nend\n",
        })
        ids = [c["id"] for c in discovery.scan_dir(d, recursive=False)]
        self.assertIn("demo.util", ids)
        self.assertIn("plain", ids)

    def test_cli_run_resolves_package_function(self):
        """run <pkg>.<fn> 能解析到那个 .m（走 CLI 真正的调用链）。"""
        d = support.write_cap_dir({
            os.path.join("+demo", "util.m"):
                "function out = util(a, b)\n% util\nout = a + b;\nend\n",
        })
        code, payload, _ = support.cli_json(
            ["run", "demo.util", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["target"], "demo.util")
        self.assertEqual(payload["output"]["value"]["echo"], {"a": 1, "b": 2})


# ---------------------------------------------------------------- 类方法

class TestClassMethods(unittest.TestCase):
    """类方法（classdef + methods 块）：能力 id = <Class>.<method>。"""

    CLASS_SRC = (
        "classdef DemoThing\n"
        "    properties\n"
        "        Value\n"
        "    end\n"
        "    methods\n"
        "        function obj = DemoThing(v)\n"
        "            % DemoThing —— 构造器。\n"
        "            obj.Value = v;\n"
        "        end\n"
        "        function out = scaled(obj, k)\n"
        "            % scaled —— 按倍数放大。\n"
        "            out = obj.Value * k;\n"
        "        end\n"
        "        % 上方注释风格也要认。\n"
        "        function out = aboveStyle(obj)\n"
        "            out = 3;\n"
        "        end\n"
        "    end\n"
        "    methods (Static)\n"
        "        function out = make(v)\n"
        "            % make —— 静态工厂。\n"
        "            out = v;\n"
        "        end\n"
        "    end\n"
        "    methods (Access = private)\n"
        "        function out = secret(obj)\n"
        "            out = 1;\n"
        "        end\n"
        "    end\n"
        "    methods (Hidden)\n"
        "        function out = hiddenOne(obj)\n"
        "            out = 2;\n"
        "        end\n"
        "    end\n"
        "end\n"
    )

    BROKEN_SRC = (
        "classdef BrokenThing\n"
        "    methods\n"
        "        function obj = BrokenThing(v)\n"
        "            obj.Value = v;\n"
        "        end\n"
        "        function out = broken(obj,\n"
        "            out = obj;\n"
        "        end\n"
        "    end\n"
        "end\n"
    )

    def _cap_dir(self):
        return support.write_cap_dir({"DemoThing.m": self.CLASS_SRC})

    def test_class_methods_are_discovered(self):
        d = self._cap_dir()
        caps = discovery.scan_dir(d)
        ids = sorted(c["id"] for c in caps)
        self.assertEqual(ids, sorted([
            "DemoThing", "DemoThing.scaled",
            "DemoThing.aboveStyle", "DemoThing.make",
        ]))
        cap = [c for c in caps if c["id"] == "DemoThing.scaled"][0]
        self.assertEqual(cap["kind"], "method")
        self.assertEqual(cap["file"], os.path.join(d, "DemoThing.m"))
        self.assertEqual(cap["relpath"], "DemoThing.m")
        self.assertEqual(cap["signature"]["name"], "scaled")
        # 参数表保留 MATLAB 原始写法（含对象参数 obj）
        self.assertEqual(cap["signature"]["params"], ["obj", "k"])
        self.assertEqual(cap["params"], ["obj", "k"])
        self.assertEqual(cap["outputs"], ["out"])
        self.assertEqual(cap["docstring"], "scaled —— 按倍数放大。")
        self.assertEqual(cap["sha256"], support.sha256_of(os.path.join(d, "DemoThing.m")))
        self.assertEqual(cap["bytes"], os.path.getsize(os.path.join(d, "DemoThing.m")))

    def test_constructor_uses_class_name_as_id(self):
        """构造器的能力 id 就是**类名**（MATLAB 里是 Class(...) 这样调的）。"""
        d = self._cap_dir()
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "DemoThing"][0]
        self.assertEqual(cap["kind"], "method")
        self.assertTrue(cap.get("constructor"))
        self.assertEqual(cap["params"], ["v"])
        self.assertEqual(cap["docstring"], "DemoThing —— 构造器。")
        # 类名形式**不应**再单独出现一份 Class.Class
        self.assertEqual([c for c in caps if c["id"] == "DemoThing.DemoThing"], [])

    def test_docstring_above_method_is_picked_up(self):
        d = self._cap_dir()
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "DemoThing.aboveStyle"][0]
        self.assertEqual(cap["docstring"], "上方注释风格也要认。")

    def test_static_listed_private_and_hidden_not_listed(self):
        """只列公开方法：Static 列，Access=private / Hidden 不列。"""
        d = self._cap_dir()
        ids = [c["id"] for c in discovery.scan_dir(d)]
        self.assertIn("DemoThing.make", ids)
        self.assertNotIn("DemoThing.secret", ids)
        self.assertNotIn("DemoThing.hiddenOne", ids)

    def test_method_level_access_attribute_not_listed(self):
        d = support.write_cap_dir({
            "LevelAttr.m":
                "classdef LevelAttr\n"
                "    methods\n"
                "        function out = pub(obj)\n"
                "            out = 1;\n"
                "        end\n"
                "        function out = priv(obj) < Access = private\n"
                "            out = 2;\n"
                "        end\n"
                "    end\n"
                "end\n",
        })
        ids = [c["id"] for c in discovery.scan_dir(d)]
        self.assertIn("LevelAttr.pub", ids)
        self.assertNotIn("LevelAttr.priv", ids)

    def test_find_capability_resolves_class_method(self):
        d = self._cap_dir()
        cap = discovery.find_capability(d, "DemoThing.scaled")
        self.assertEqual(cap["id"], "DemoThing.scaled")
        self.assertEqual(cap["kind"], "method")
        self.assertEqual(cap["params"], ["obj", "k"])
        ctor = discovery.find_capability(d, "DemoThing")
        self.assertEqual(ctor["id"], "DemoThing")
        self.assertTrue(ctor.get("constructor"))

    def test_method_arguments_block_is_parsed(self):
        d = support.write_cap_dir({
            "Typed.m":
                "classdef Typed\n"
                "    methods\n"
                "        function out = scaled(obj, k)\n"
                "            % scaled\n"
                "            arguments\n"
                "                k (1,1) double = 2\n"
                "            end\n"
                "            out = obj.Value * k;\n"
                "        end\n"
                "    end\n"
                "end\n",
        })
        cap = [c for c in discovery.scan_dir(d) if c["id"] == "Typed.scaled"][0]
        self.assertEqual(cap["params_declared"]["k"]["type"], "double")
        self.assertEqual(cap["params_declared"]["k"]["default"], "2")

    def test_unparsable_method_is_reported_not_skipped(self):
        d = support.write_cap_dir({"BrokenThing.m": self.BROKEN_SRC})
        caps = discovery.scan_dir(d)
        cap = [c for c in caps if c["id"] == "BrokenThing.broken"][0]
        self.assertIsNotNone(cap["signature_error"])
        self.assertEqual(cap["signature_error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")
        self.assertIsNone(cap["signature"])
        # 同一文件里能解析的方法照样在列表里（不是整个文件被丢掉）
        self.assertIn("BrokenThing", [c["id"] for c in caps])

    def test_unparsable_method_fails_find_and_strict_list(self):
        d = support.write_cap_dir({"BrokenThing.m": self.BROKEN_SRC})
        with self.assertRaises(CliError) as ctx:
            discovery.find_capability(d, "BrokenThing.broken")
        self.assertEqual(ctx.exception.code, "CAPABILITY_SIGNATURE_UNPARSABLE")
        self.assertEqual(ctx.exception.exit_code, 4)

        code, payload, _ = support.cli_json(["list", "--cap-dir", d])
        self.assertEqual(code, 0)
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("CAPABILITY_SIGNATURE_UNPARSABLE", codes)

        code, payload, _ = support.cli_json(["list", "--cap-dir", d, "--strict"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")


# ---------------------------------------------------------------- 随包示例

class TestShippedExamples(unittest.TestCase):
    """mfunctions/ 里随包发布的示例（包 + 类）也要被认出来。"""

    def test_package_example_is_discovered(self):
        ids = [c["id"] for c in discovery.scan_dir(support.CAP_DIR)]
        self.assertIn("demo.demo_util", ids)

    def test_class_example_is_discovered(self):
        ids = [c["id"] for c in discovery.scan_dir(support.CAP_DIR)]
        self.assertIn("demo_thing", ids)   # 构造器的 id 就是类名
        self.assertIn("demo_thing.scaled", ids)
        self.assertIn("demo_thing.make", ids)


if __name__ == "__main__":
    unittest.main()

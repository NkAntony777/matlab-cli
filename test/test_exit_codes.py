# -*- coding: utf-8 -*-
"""退出码全表 + 错误码字典的冻结测试。

退出码语义**逐字**对齐既有 CLI 约定的错误码表：
    0 成功 / 2 用法错 / 3 输入非法 / 4 能力或后端不可用 / 5 内部错
本 CLI 另立 1（MATLAB 运行期错误）与 6（超时），**不与既有码位重号**。
"""

import json
import shutil
import unittest

from matlab_cli import errors

from . import support


class TestExitCodeTableFrozen(unittest.TestCase):
    def test_exit_code_table(self):
        self.assertEqual(errors.EXIT, {
            "OK": 0, "RUNTIME": 1, "USAGE": 2, "INPUT": 3,
            "CAPABILITY": 4, "INTERNAL": 5, "TIMEOUT": 6,
        })

    def test_exit_meaning_table(self):
        self.assertEqual(errors.EXIT_MEANING, support.EXPECTED_EXIT_MEANING)

    def test_every_error_code_has_a_registered_exit(self):
        for code, entry in errors.ERR_CODES.items():
            self.assertIn(entry["exit"], errors.EXIT_MEANING, code)

    def test_error_code_prefix_matches_exit_category(self):
        """码名前缀 -> 退出码的类别映射必须自洽（既有约定的纪律）。"""
        for code, entry in errors.ERR_CODES.items():
            prefix = code.split("_")[0]
            expected = {
                "USAGE": 2, "INPUT": 3, "CAPABILITY": 4,
                "BACKEND": 4, "SESSION": None, "RUNTIME": 1,
                "OUTPUT": 4, "ARTIFACT": 1, "INTERNAL": 5, "TIMEOUT": 6,
            }.get(prefix)
            if expected is None:
                continue
            self.assertEqual(entry["exit"], expected,
                             "%s 的退出码与前缀类别不符" % code)

    def test_unknown_code_maps_to_internal(self):
        self.assertEqual(errors.exit_code_for("NO_SUCH_CODE"), 5)

    def test_no_duplicate_exit_for_unrelated_categories(self):
        """超时必须另立 6，不能占用 4（4 已是"不可用"）。"""
        self.assertEqual(errors.ERR_CODES["TIMEOUT"]["exit"], 6)
        self.assertEqual(errors.ERR_CODES["SESSION_QUEUE_TIMEOUT"]["exit"], 6)
        self.assertEqual(errors.ERR_CODES["BACKEND_UNAVAILABLE"]["exit"], 4)


class TestCliExitCodes(unittest.TestCase):
    """每条失败路径都必须给出**可判定的退出码**（跑真实 CLI 进程）。"""

    def _run(self, args, fake=None, extra_env=None):
        env = dict(extra_env or {})
        if fake is not None:
            env["MATLAB_CLI_FAKE"] = json.dumps(fake)
        return support.cli_json(args, extra_env=env)

    def test_exit_0_success(self):
        code, payload, _ = self._run(
            ["list", "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])

    def test_exit_2_unknown_command(self):
        code, payload, _ = self._run(["no_such_command"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_COMMAND")

    def test_exit_2_unknown_option(self):
        code, payload, _ = self._run(["list", "--no-such-option"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_OPTION")

    def test_exit_2_missing_argument(self):
        code, payload, _ = self._run(["run"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_MISSING_ARGUMENT")

    def test_exit_2_unknown_capability(self):
        """未知能力 id -> 2（与既有约定逐字一致：USAGE_UNKNOWN_CAPABILITY）。"""
        code, payload, _ = self._run(
            ["run", "no_such_capability", "--args", "{}"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_CAPABILITY")

    def test_exit_2_bad_argument(self):
        code, payload, _ = self._run(["schema", "--what", "nope"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_exit_2_unknown_backend(self):
        code, payload, _ = self._run(
            ["list", "--cap-dir", support.CAP_DIR, "--backend", "nope"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_exit_3_invalid_json(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", "{not json"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_JSON")

    def test_exit_3_not_object(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", "[1, 2]"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_NOT_OBJECT")

    def test_exit_3_missing_field(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": 1}'])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_MISSING_FIELD")
        self.assertEqual(payload["error"]["path"], "b")

    def test_exit_3_unsupported_input_type(self):
        """不支持的输入类型必须显式报错并给 code，不静默降级。"""
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": null, "b": 1}',
             "--backend", "fake"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_TYPE_UNSUPPORTED")

    def test_exit_3_schema_violation(self):
        """声明类型不匹配 -> INPUT_SCHEMA_VIOLATION。"""
        code, payload, _ = self._run(
            ["run", "make_artifacts", "--args",
             '{"out_dir": 123, "name": "x"}', "--backend", "fake"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_SCHEMA_VIOLATION")
        self.assertEqual(payload["error"]["path"], "out_dir")

    def test_exit_1_runtime_error(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--backend", "fake"],
            fake={"fail": True, "code": "RUNTIME_ERROR",
                  "message": "boom", "identifier": "M:1"})
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "RUNTIME_ERROR")
        self.assertEqual(payload["error"]["detail"]["exceptions"][0]["identifier"],
                         "M:1")

    def test_exit_4_output_type_unsupported(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--backend", "fake"],
            fake={"fail": True, "code": "OUTPUT_TYPE_UNSUPPORTED",
                  "message": "table 无法编码为 JSON"})
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "OUTPUT_TYPE_UNSUPPORTED")

    def test_exit_4_backend_unavailable(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--backend", "fake"],
            fake={"fail": True, "code": "BACKEND_UNAVAILABLE",
                  "message": "找不到 matlab.exe"})
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "BACKEND_UNAVAILABLE")

    def test_exit_4_signature_unparsable(self):
        """签名解析不出 -> 4 CAPABILITY_SIGNATURE_UNPARSABLE（不静默跳过）。"""
        import os
        import tempfile
        d = tempfile.mkdtemp(prefix="matlab-cli-badsig-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "weird.m"), "w", encoding="utf-8") as f:
            f.write("function out = weird(a,\n"
                    "    b)\n"
                    "% weird —— 故意写成跨行函数头（本解析器只认一行式或 ... 续行）\n"
                    "end\n")
        code, payload, _ = self._run(
            ["run", "weird", "--args", "{}", "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"],
                         "CAPABILITY_SIGNATURE_UNPARSABLE")

    def test_exit_6_timeout(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--backend", "fake"],
            fake={"fail": True, "code": "TIMEOUT", "message": "超时"})
        self.assertEqual(code, 6)
        self.assertEqual(payload["error"]["code"], "TIMEOUT")

    def test_exit_6_session_queue_timeout(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--backend", "fake"],
            fake={"fail": True, "code": "SESSION_QUEUE_TIMEOUT",
                  "message": "排队超时"})
        self.assertEqual(code, 6)
        self.assertEqual(payload["error"]["code"], "SESSION_QUEUE_TIMEOUT")

    def test_exit_5_internal_for_unregistered_code(self):
        code, payload, _ = self._run(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--backend", "fake"],
            fake={"fail": True, "code": "TOTALLY_UNREGISTERED",
                  "message": "x"})
        self.assertEqual(code, 5)
        self.assertEqual(payload["error"]["code"], "INTERNAL_ERROR")


class TestErrorDictionary(unittest.TestCase):
    def test_every_code_has_summary_and_hint(self):
        for code, entry in errors.ERR_CODES.items():
            self.assertTrue(entry["summary"], code)
            self.assertTrue(entry["hint"], code)

    def test_inherited_codes_are_marked(self):
        inherited = [c for c, e in errors.ERR_CODES.items()
                     if e["inherited_from_reference"]]
        for expected in ("USAGE_NO_COMMAND", "USAGE_UNKNOWN_COMMAND",
                         "USAGE_UNKNOWN_CAPABILITY", "USAGE_UNKNOWN_OPTION",
                         "USAGE_MISSING_ARGUMENT", "USAGE_BAD_ARGUMENT",
                         "INPUT_INVALID_JSON", "INPUT_SCHEMA_VIOLATION",
                         "INPUT_MISSING_FIELD", "INPUT_INVALID_VALUE",
                         "CAPABILITY_UNAVAILABLE", "INTERNAL_ERROR"):
            self.assertIn(expected, inherited)

    def test_codes_are_sorted_in_dictionary(self):
        listed = [e["code"] for e in errors.error_dictionary()["error_codes"]]
        self.assertEqual(listed, sorted(listed))


if __name__ == "__main__":
    unittest.main()

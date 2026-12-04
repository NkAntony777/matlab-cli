# -*- coding: utf-8 -*-
"""功能拓展二：结果落盘出口 `--out-file` / `--out-format`。

纪律（全部走 `--backend fake`，毫秒级）：
  - 落盘是**出口**，不是另一个结果源：stdout 的信封逐字不变；
  - 写文件必须**原子**（临时文件 + os.replace）⇒ 目标路径不会留半个文件；
  - 落盘失败**绝不静默**：成功调用转失败信封但 `output` 原样保留（结果不丢）；
    本来就失败的调用保留原错误，只把落盘失败记进 `warnings`；
  - 取值非法（`--out-format` 未知 / 不带 `--out-file`）在**执行之前**判成
    用法错（退 2）。
"""

import asyncio
import json
import os
import shutil
import tempfile
import unittest

from matlab_cli import mcp_server

from . import support


def _cli(args):
    return support.cli_json(list(args) + ["--backend", "fake"])


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="matlab-cli-out-",
                                    dir=os.path.dirname(support.test_home()))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def path(self, name="result.json"):
        return os.path.join(self.dir, name)

    def read(self, path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()


class TestOutFileHappyPath(_Tmp):
    def test_envelope_is_written_and_stdout_unchanged(self):
        target = self.path()
        code, payload, _ = _cli(["schema", "--what", "errors",
                                 "--out-file", target])
        self.assertEqual(code, 0, payload)
        written = json.loads(self.read(target))
        self.assertEqual(written, payload)
        self.assertEqual(self.read(target).rstrip("\n"),
                         json.dumps(payload, ensure_ascii=False, indent=2)
                         if len(json.dumps(payload, ensure_ascii=False)) < 100000
                         else json.dumps(payload, ensure_ascii=False))

    def test_output_format_writes_only_output(self):
        target = self.path()
        code, payload, _ = _cli(["run", "add_numbers", "--args", '{"a":1,"b":2}',
                                 "--cap-dir", support.CAP_DIR,
                                 "--out-file", target, "--out-format", "output"])
        self.assertEqual(code, 0, payload)
        written = json.loads(self.read(target))
        self.assertEqual(written, payload["output"])

    def test_value_format_writes_only_the_value(self):
        target = self.path()
        code, payload, _ = _cli(["run", "add_numbers", "--args", '{"a":1,"b":2}',
                                 "--cap-dir", support.CAP_DIR,
                                 "--out-file", target, "--out-format", "value"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(json.loads(self.read(target)), payload["output"]["value"])

    def test_overwrites_existing_file_atomically(self):
        target = self.path()
        with open(target, "w", encoding="utf-8") as f:
            f.write("旧内容")
        code, payload, _ = _cli(["schema", "--what", "errors", "--out-file", target])
        self.assertEqual(code, 0, payload)
        self.assertEqual(json.loads(self.read(target)), payload)
        # 原子写的临时文件不能留下
        leftovers = [n for n in os.listdir(self.dir) if ".tmp-" in n]
        self.assertEqual(leftovers, [])

    def test_failed_call_still_writes_the_error_envelope(self):
        target = self.path()
        code, payload, _ = _cli(["run", "no_such_capability",
                                 "--cap-dir", support.CAP_DIR,
                                 "--out-file", target])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(self.read(target)), payload)


class TestOutFileUsageErrors(_Tmp):
    def test_unknown_format_is_rejected_before_running(self):
        code, payload, _ = _cli(["run", "add_numbers", "--args", '{"a":1,"b":2}',
                                 "--cap-dir", support.CAP_DIR,
                                 "--out-file", self.path(),
                                 "--out-format", "bogus"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")
        self.assertFalse(os.path.exists(self.path()))

    def test_format_without_out_file_is_rejected(self):
        code, payload, _ = _cli(["schema", "--out-format", "output"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_value_format_on_command_without_value_is_rejected(self):
        code, payload, _ = _cli(["schema", "--out-file", self.path(),
                                 "--out-format", "value"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")


class TestOutFileWriteFailure(_Tmp):
    def test_missing_directory_fails_but_keeps_the_result(self):
        base_code, base, _ = _cli(["run", "add_numbers", "--args", '{"a":1,"b":2}',
                                   "--cap-dir", support.CAP_DIR])
        self.assertEqual(base_code, 0, base)
        target = os.path.join(self.dir, "no-such-dir", "result.json")
        code, payload, _ = _cli(["run", "add_numbers", "--args", '{"a":1,"b":2}',
                                 "--cap-dir", support.CAP_DIR,
                                 "--out-file", target])
        self.assertEqual(code, 4)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "OUTPUT_WRITE_FAILED")
        # 结果不丢：成功调用的 output 原样留在失败信封里
        self.assertEqual(payload["output"], base["output"])

    def test_failure_of_a_failed_call_keeps_the_primary_error(self):
        target = os.path.join(self.dir, "no-such-dir", "result.json")
        code, payload, _ = _cli(["run", "no_such_capability",
                                 "--cap-dir", support.CAP_DIR,
                                 "--out-file", target])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_CAPABILITY")
        codes = [w["code"] for w in payload["warnings"]]
        # 落盘失败在 warnings 里用**与错误码同一个码**（同一件事不出现第二种
        # 拼法，否则按码匹配的调用方要同时认两个字符串）。
        self.assertIn("OUTPUT_WRITE_FAILED", codes)


class TestOutSinkThroughMcp(_Tmp):
    def test_mcp_tool_writes_the_same_file(self):
        target = self.path()
        server = mcp_server.build_server()
        result = asyncio.run(server.call_tool(
            "matlab_schema", {"what": "errors", "out_file": target,
                              "backend": "fake"}))
        texts = [c.text for c in result.content
                 if getattr(c, "type", None) == "text"]
        payload = json.loads(texts[0])
        self.assertTrue(payload["ok"])
        self.assertEqual(json.loads(self.read(target)), payload)


if __name__ == "__main__":
    unittest.main()

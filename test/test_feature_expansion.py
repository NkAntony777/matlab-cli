# -*- coding: utf-8 -*-
"""功能拓展一：`--expr-file` / list 过滤分页 / `describe` / 结构化错误栈。

四个新面各自的**可判定**承诺（全部走 `--backend fake`，毫秒级、不起 MATLAB）：

  1. `--expr-file` —— 长代码走文件（Windows 命令行只有 32K）；
     与 `--expr`、与 `--batch`/`--batch-file` 互斥；文件不存在 / 空文件 /
     非 UTF-8 都显式失败，绝不静默换成"空代码跑一次"。
  2. `list --filter/--limit/--offset` —— 过滤在分页**之前**，
     `output.total` 是过滤后的总条数、`output.count` 只是这一页；
     非法分页参数退 2。
  3. `describe <id>` —— 单个能力的完整说明 + 可照抄的调用模板；
     未知 id 退 2 并给相近候选。
  4. 结构化错误栈 —— `error.detail.stack_frames` 把驱动给的
     `file:line (name)` 字符串还原成结构化帧，原 `stack` 数组保持不变。
"""

import asyncio
import json
import os
import tempfile
import unittest

from matlab_cli import core, mcp_server
from matlab_cli.errors import CliError

from . import support


def _cli(args):
    return support.cli_json(list(args) + ["--backend", "fake"])


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="matlab-cli-fe-",
                                     dir=os.path.dirname(support.test_home()))
        self.addCleanup(_rmtree, self._dir)

    def write(self, name, content, encoding="utf-8"):
        path = os.path.join(self._dir, name)
        with open(path, "w", encoding=encoding, newline="") as f:
            f.write(content)
        return path

    def write_bytes(self, name, blob):
        path = os.path.join(self._dir, name)
        with open(path, "wb") as f:
            f.write(blob)
        return path


def _rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------- --expr-file

class TestExprFile(_Tmp):
    def test_code_comes_from_the_file(self):
        path = self.write("code.m", "y = 1 + 1;")
        code, payload, _ = _cli(["run", "--expr-file", path])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["type"], "exec")
        self.assertEqual(payload["input"]["expr"], "y = 1 + 1;")
        self.assertEqual(payload["input"]["expr_file"], path)

    def test_utf8_bom_is_stripped(self):
        path = self.write_bytes("bom.m", b"\xef\xbb\xbfy = 2;")
        code, payload, _ = _cli(["run", "--expr-file", path])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["input"]["expr"], "y = 2;")

    def test_expr_and_expr_file_conflict(self):
        path = self.write("code.m", "y = 1;")
        code, payload, _ = _cli(["run", "--expr", "y = 2;", "--expr-file", path])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_CONFLICTING_ARGUMENTS")

    def test_batch_and_expr_file_conflict(self):
        path = self.write("code.m", "y = 1;")
        code, payload, _ = _cli(
            ["run", "--batch", '[{"fn": "add_numbers", "args": {"a": 1, "b": 2}}]',
             "--expr-file", path])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_CONFLICTING_ARGUMENTS")

    def test_missing_file_is_a_usage_error(self):
        code, payload, _ = _cli(
            ["run", "--expr-file", os.path.join(self._dir, "nope.m")])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_empty_file_is_a_usage_error(self):
        path = self.write("empty.m", "   \n\t\n")
        code, payload, _ = _cli(["run", "--expr-file", path])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_non_utf8_is_an_input_error(self):
        path = self.write_bytes("gbk.m", "y = '中文';".encode("gbk"))
        code, payload, _ = _cli(["run", "--expr-file", path])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")

    def test_positional_is_rejected_in_expr_file_mode(self):
        path = self.write("code.m", "y = 1;")
        code, payload, _ = _cli(["run", "add_numbers", "--expr-file", path])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNEXPECTED_ARGUMENT")


# ---------------------------------------------------------------- list 过滤/分页

CAPS = {
    "alpha.m": "function y = alpha(a)\ny = a;\nend\n",
    "beta.m": "function y = beta(b)\ny = b;\nend\n",
    "gamma.m": "function y = gamma(c)\ny = c;\nend\n",
}


class TestListFilterAndPaging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cap_dir = support.write_cap_dir(CAPS)

    def _list(self, *extra):
        code, payload, _ = _cli(
            ["list", "--cap-dir", self.cap_dir] + list(extra))
        self.assertEqual(code, 0, payload)
        return payload

    def test_filter_is_case_insensitive_over_id_and_relpath(self):
        payload = self._list("--filter", "AL")
        ids = sorted(c["id"] for c in payload["output"]["capabilities"])
        self.assertEqual(ids, ["alpha"])
        self.assertEqual(payload["input"]["filter"], "AL")

    def test_total_is_matched_count_and_count_is_the_page(self):
        payload = self._list("--limit", "2")
        self.assertEqual(payload["output"]["total"], 3)
        self.assertEqual(payload["output"]["count"], 2)
        self.assertEqual(len(payload["output"]["capabilities"]), 2)
        self.assertEqual(payload["input"]["limit"], 2)

    def test_offset_pages_without_losing_total(self):
        first = self._list("--limit", "2")
        second = self._list("--limit", "2", "--offset", "2")
        self.assertEqual(second["output"]["total"], 3)
        self.assertEqual(second["output"]["count"], 1)
        self.assertEqual(second["input"]["offset"], 2)
        ids = {c["id"] for c in first["output"]["capabilities"]}
        ids |= {c["id"] for c in second["output"]["capabilities"]}
        self.assertEqual(ids, {"alpha", "beta", "gamma"})

    def test_filter_then_page(self):
        payload = self._list("--filter", "a", "--limit", "1")
        self.assertEqual(payload["output"]["total"], 3)
        self.assertEqual(payload["output"]["count"], 1)

    def test_no_filter_keeps_input_clean(self):
        payload = self._list()
        for key in ("filter", "limit", "offset"):
            self.assertNotIn(key, payload["input"])

    def test_negative_limit_is_rejected(self):
        code, payload, _ = _cli(
            ["list", "--cap-dir", self.cap_dir, "--limit", "-1"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_non_integer_offset_is_rejected(self):
        code, payload, _ = _cli(
            ["list", "--cap-dir", self.cap_dir, "--offset", "abc"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_brief_still_works_with_filter(self):
        payload = self._list("--brief", "--filter", "beta")
        self.assertEqual(payload["output"]["capabilities"],
                         [{"id": "beta", "params": ["b"]}])


# ---------------------------------------------------------------- describe

class TestDescribe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cap_dir = support.write_cap_dir({
            "add_numbers.m": ("function y = add_numbers(a, b)\n"
                              "% 两数相加\n"
                              "arguments\n  a double\n  b double\nend\n"
                              "y = a + b;\nend\n"),
        })

    def test_entry_matches_list_shape_and_carries_call_template(self):
        code, payload, _ = _cli(
            ["describe", "add_numbers", "--cap-dir", self.cap_dir])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["type"], "capability-describe")
        out = payload["output"]
        self.assertEqual(out["id"], "add_numbers")
        entry = out["capability"]
        self.assertEqual(entry["params"], ["a", "b"])
        self.assertEqual(entry["docstring"], "两数相加")
        self.assertEqual(sorted(entry), sorted(
            ["bytes", "docstring", "file", "id", "kind", "outputs", "params",
             "params_declared", "relpath", "sha256", "signature",
             "signature_error", "toolboxes"]))
        self.assertEqual(json.loads(out["call"]["mcp"]["arguments"]["args"]),
                         {"a": "<double>", "b": "<double>"})
        self.assertIn("matlab-cli run add_numbers --args", out["call"]["cli"])

    def test_unknown_id_is_a_usage_error_with_candidates(self):
        code, payload, _ = _cli(
            ["describe", "add_number", "--cap-dir", self.cap_dir])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_CAPABILITY")
        self.assertIn("add_numbers", payload["error"]["detail"]["candidates"])

    def test_missing_positional_is_a_usage_error(self):
        code, payload, _ = _cli(["describe", "--cap-dir", self.cap_dir])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_MISSING_ARGUMENT")

    def test_extra_positional_is_rejected(self):
        code, payload, _ = _cli(
            ["describe", "add_numbers", "extra", "--cap-dir", self.cap_dir])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNEXPECTED_ARGUMENT")


# ---------------------------------------------------------------- 结构化错误栈

class TestStructuredStack(unittest.TestCase):
    def test_driver_frame_strings_are_parsed(self):
        frames = core._structured_stack([
            "C:\\proj\\demo.m:12 (demo)",
            "/opt/toolbox/foo.m:7 (foo)",
        ])
        self.assertEqual(frames, [
            {"file": "C:\\proj\\demo.m", "line": 12, "name": "demo"},
            {"file": "/opt/toolbox/foo.m", "line": 7, "name": "foo"},
        ])

    def test_unparsable_and_dict_frames_are_kept(self):
        frames = core._structured_stack(["?? 未知栈帧", {"file": "x.m", "line": 1}])
        self.assertEqual(frames, [{"raw": "?? 未知栈帧"},
                                  {"file": "x.m", "line": 1}])

    def test_empty_stack_is_empty(self):
        self.assertEqual(core._structured_stack(None), [])
        self.assertEqual(core._structured_stack([]), [])

    def test_raise_runtime_attaches_frames_and_keeps_raw_stack(self):
        out = {"ok": False, "identifier": "MATLAB:foo", "message": "boom",
               "error_class": "runtime",
               "stack": ["C:\\proj\\demo.m:12 (demo)"]}
        with self.assertRaises(CliError) as cm:
            core._raise_runtime(out, "demo")
        detail = cm.exception.detail
        self.assertEqual(detail["stack"], ["C:\\proj\\demo.m:12 (demo)"])
        self.assertEqual(detail["stack_frames"],
                         [{"file": "C:\\proj\\demo.m", "line": 12, "name": "demo"}])

    def test_no_stack_means_no_frames_key(self):
        out = {"ok": False, "identifier": "MATLAB:foo", "message": "boom",
               "error_class": "runtime", "stack": []}
        with self.assertRaises(CliError) as cm:
            core._raise_runtime(out, "demo")
        self.assertNotIn("stack_frames", cm.exception.detail)


# ---------------------------------------------------------------- MCP 侧同口径

class TestMcpReachability(unittest.TestCase):
    def _record(self, calls):
        def fake_dispatch(command, positionals=None, options=None):
            calls.append({"command": command,
                          "positionals": list(positionals or []),
                          "options": dict(options or {})})
            return ({"ok": True, "schema_version": "1.0", "type": "stub",
                     "provider": "stub", "input": {}, "output": {},
                     "warnings": [], "error": None,
                     "provenance": {"kind": "stub", "provider": "stub"}}, 0)
        return fake_dispatch

    def _call(self, tool, args):
        calls = []
        old = mcp_server.dispatch
        mcp_server.dispatch = self._record(calls)
        try:
            server = mcp_server.build_server()
            asyncio.run(server.call_tool(tool, args))
        finally:
            mcp_server.dispatch = old
        self.assertEqual(len(calls), 1)
        return calls[0]

    def test_describe_tool_reaches_dispatch(self):
        call = self._call("matlab_describe",
                          {"id": "add_numbers", "cap_dir": support.CAP_DIR})
        self.assertEqual(call["command"], "describe")
        self.assertEqual(call["positionals"], ["add_numbers"])
        self.assertEqual(call["options"]["cap_dir"], support.CAP_DIR)

    def test_list_filter_and_paging_reach_opts(self):
        call = self._call("matlab_list",
                          {"filter": "add", "limit": 2, "offset": 1})
        self.assertEqual(call["options"]["filter"], "add")
        self.assertEqual(call["options"]["limit"], 2)
        self.assertEqual(call["options"]["offset"], 1)

    def test_run_expr_file_reaches_opts(self):
        call = self._call("matlab_run", {"expr_file": "code.m"})
        self.assertEqual(call["options"]["expr_file"], "code.m")

    def test_describe_over_mcp_is_byte_identical_to_cli(self):
        cap_dir = support.write_cap_dir(CAPS)
        cli_code, cli_payload, _ = _cli(["describe", "alpha",
                                         "--cap-dir", cap_dir])
        server = mcp_server.build_server()
        result = asyncio.run(server.call_tool(
            "matlab_describe", {"id": "alpha", "cap_dir": cap_dir,
                                "backend": "fake"}))
        texts = [c.text for c in result.content
                 if getattr(c, "type", None) == "text"]
        mcp_payload = json.loads(texts[0])
        meta = json.loads(texts[1])
        self.assertEqual(cli_code, meta["exit_code"])
        self.assertEqual(cli_payload["output"], mcp_payload["output"])


if __name__ == "__main__":
    unittest.main()

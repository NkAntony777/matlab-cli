# -*- coding: utf-8 -*-
"""**CLI ↔ MCP 交叉一致性测试**（本仓最重要的纪律）。

纪律（照 `conform` 的三入口一致）：
同一次调用，分别走 CLI 与 MCP，两边的**判定结论**必须逐字一致：
    ok / exit_code / error_code / error_message /
    artifacts 的 role+sha256 集 / exceptions

本文件做两层验证：
  1. **进程内**：MCP 服务器对象直接调 `call_tool`（走真实转换路径）；
  2. **真实 stdio 协议**：起一个 MCP 服务器子进程，用官方 client 走
     initialize -> tools/list -> tools/call，与 CLI 子进程输出比对。

对**确定性命令**（list / schema）额外要求：MCP 返回的文本与 CLI stdout
**逐字节相同**。
"""

import asyncio
import json
import os
import subprocess
import sys
import unittest

from matlab_cli import core, envelope
from matlab_cli.mcp_server import TOOL_COMMANDS

from . import support


def _cli_run(args, extra_env=None):
    proc = support.run_cli(args, extra_env=extra_env)
    return proc.returncode, proc.stdout.decode("utf-8")


def _mcp_inprocess(tool, args):
    from matlab_cli.mcp_server import build_server
    server = build_server()
    result = asyncio.run(server.call_tool(tool, args))
    texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    return texts


def _verdict_from_cli(exit_code, stdout):
    payload = json.loads(stdout)
    return envelope.verdict(payload, exit_code)


def _verdict_from_mcp(texts):
    meta = json.loads(texts[1])
    return meta["verdict"]


class TestToolSurfaceMatchesCli(unittest.TestCase):
    """MCP 工具名与 CLI 命令**一一对应**（不多不少）。"""

    def test_tool_map_is_one_to_one(self):
        self.assertEqual(len(TOOL_COMMANDS), len(set(TOOL_COMMANDS.values())))
        self.assertEqual(sorted(TOOL_COMMANDS.values()),
                         sorted(core._HANDLERS.keys()))

    def test_every_cli_command_has_an_mcp_tool(self):
        for command in core._HANDLERS:
            self.assertIn(command, TOOL_COMMANDS.values())

    def test_tools_listed_by_server(self):
        from matlab_cli.mcp_server import build_server
        server = build_server()
        tools = asyncio.run(server.list_tools())
        names = sorted(t.name for t in tools)
        self.assertEqual(names, sorted(TOOL_COMMANDS.keys()))


class TestCrossConsistencyInProcess(unittest.TestCase):
    """进程内：CLI 子进程 vs MCP 服务器对象。"""

    def _compare(self, cli_args, tool, tool_args, fake=None):
        env = {"MATLAB_CLI_FAKE": json.dumps(fake)} if fake else None
        cli_code, cli_stdout = _cli_run(cli_args, extra_env=env)
        # 进程内的 MCP 调用跑在**当前进程**，假后端的开关也要在这里生效
        old = os.environ.get("MATLAB_CLI_FAKE")
        if fake:
            os.environ["MATLAB_CLI_FAKE"] = json.dumps(fake)
        try:
            texts = _mcp_inprocess(tool, tool_args)
        finally:
            if old is None:
                os.environ.pop("MATLAB_CLI_FAKE", None)
            else:
                os.environ["MATLAB_CLI_FAKE"] = old
        mcp_envelope_text = texts[0]
        mcp_meta = json.loads(texts[1])

        cli_verdict = _verdict_from_cli(cli_code, cli_stdout)
        mcp_verdict = _verdict_from_mcp(texts)

        self.assertEqual(
            json.dumps(cli_verdict, ensure_ascii=False, sort_keys=True),
            json.dumps(mcp_verdict, ensure_ascii=False, sort_keys=True),
            "CLI 与 MCP 的判定结论不一致")
        self.assertEqual(cli_code, mcp_meta["exit_code"])
        # 信封本身也必须逐字相同（去掉随调用变化的 provenance 时间字段后）
        cli_payload = json.loads(cli_stdout)
        mcp_payload = json.loads(mcp_envelope_text)
        for p in (cli_payload, mcp_payload):
            prov = p.get("provenance") or {}
            prov.pop("duration_ms", None)
            prov.pop("call_started_at", None)
            p["provenance"] = prov
        self.assertEqual(
            json.dumps(cli_payload, ensure_ascii=False, sort_keys=True),
            json.dumps(mcp_payload, ensure_ascii=False, sort_keys=True))
        return cli_code, cli_stdout, mcp_envelope_text

    def test_list_is_byte_identical(self):
        cli_code, cli_stdout, mcp_text = self._compare(
            ["list", "--cap-dir", support.CAP_DIR, "--backend", "fake"],
            "matlab_list", {"cap_dir": support.CAP_DIR, "backend": "fake"})
        self.assertEqual(cli_code, 0)
        # CLI stdout 带一个行尾换行符；MCP 的文本不带。信封文本本身逐字相同。
        self.assertEqual(cli_stdout, mcp_text + "\n")
        self.assertEqual(json.loads(cli_stdout), json.loads(mcp_text))

    def test_schema_is_byte_identical(self):
        cli_code, cli_stdout, mcp_text = self._compare(
            ["schema", "--what", "all"], "matlab_schema", {"what": "all"})
        self.assertEqual(cli_code, 0)
        self.assertEqual(cli_stdout, mcp_text + "\n")
        self.assertEqual(json.loads(cli_stdout), json.loads(mcp_text))

    def test_run_success_verdict_identical(self):
        cli_code, _out, _mcp = self._compare(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"],
            "matlab_run",
            {"fn": "add_numbers", "args": '{"a": 1, "b": 2}',
             "cap_dir": support.CAP_DIR, "backend": "fake"})
        self.assertEqual(cli_code, 0)

    def test_run_failure_verdict_identical(self):
        cli_code, _out, _mcp = self._compare(
            ["run", "add_numbers", "--args", '{"a": 1}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"],
            "matlab_run",
            {"fn": "add_numbers", "args": '{"a": 1}',
             "cap_dir": support.CAP_DIR})
        self.assertEqual(cli_code, 3)

    def test_runtime_error_verdict_identical(self):
        fake = {"fail": True, "code": "RUNTIME_ERROR", "message": "boom",
                "identifier": "M:1"}
        cli_code, _out, _mcp = self._compare(
            ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"],
            "matlab_run",
            {"fn": "add_numbers", "args": '{"a": 1, "b": 2}',
             "cap_dir": support.CAP_DIR, "backend": "fake"}, fake=fake)
        self.assertEqual(cli_code, 1)

    def test_unknown_capability_verdict_identical(self):
        cli_code, _out, _mcp = self._compare(
            ["run", "no_such_cap", "--args", "{}",
             "--cap-dir", support.CAP_DIR, "--backend", "fake"],
            "matlab_run",
            {"fn": "no_such_cap", "args": "{}",
             "cap_dir": support.CAP_DIR, "backend": "fake"})
        self.assertEqual(cli_code, 2)


class TestCrossConsistencyOverStdio(unittest.TestCase):
    """真实 stdio 协议：起 MCP 服务器子进程，用官方 client 调。"""

    def _call_stdio(self, tool, args, timeout=90):
        # 注意：stdio_client 必须在**函数内部**导入并直接调用——
        # 放进类属性会被当成方法绑定（self 被当成第一个参数）。
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        env = support.cli_env()

        async def run():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "matlab_cli.mcp_server"],
                env=env,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    result = await session.call_tool(tool, args)
                    return listed, result

        return asyncio.run(asyncio.wait_for(run(), timeout))

    def test_stdio_tool_list_matches(self):
        listed, _result = self._call_stdio("matlab_list", {"cap_dir": support.CAP_DIR})
        names = sorted(t.name for t in listed.tools)
        self.assertEqual(names, sorted(TOOL_COMMANDS.keys()))

    def test_stdio_result_matches_cli_byte_for_byte(self):
        listed, result = self._call_stdio(
            "matlab_list", {"cap_dir": support.CAP_DIR, "backend": "fake"})
        texts = [c.text for c in result.content
                 if getattr(c, "type", None) == "text"]
        self.assertGreaterEqual(len(texts), 2)
        cli_code, cli_stdout = _cli_run(
            ["list", "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(cli_code, 0)
        # 逐字节（CLI 多一个行尾换行符）
        self.assertEqual(cli_stdout, texts[0] + "\n")
        self.assertEqual(json.loads(cli_stdout), json.loads(texts[0]))
        meta = json.loads(texts[1])
        self.assertEqual(meta["exit_code"], 0)
        self.assertTrue(meta["verdict"]["ok"])

    def test_stdio_failure_verdict_matches_cli(self):
        _listed, result = self._call_stdio(
            "matlab_run",
            {"fn": "add_numbers", "args": '{"a": 1}',
             "cap_dir": support.CAP_DIR, "backend": "fake"})
        texts = [c.text for c in result.content
                 if getattr(c, "type", None) == "text"]
        meta = json.loads(texts[1])
        cli_code, cli_stdout = _cli_run(
            ["run", "add_numbers", "--args", '{"a": 1}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(cli_code, 3)
        self.assertEqual(meta["exit_code"], 3)
        self.assertEqual(
            json.dumps(_verdict_from_cli(cli_code, cli_stdout),
                       ensure_ascii=False, sort_keys=True),
            json.dumps(meta["verdict"], ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    unittest.main()

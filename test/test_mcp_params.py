# -*- coding: utf-8 -*-
"""**CLI ↔ MCP 参数级对应**的锁定测试（契约级）。

上一轮的两处契约级不一致——
    ① 显式 §--backend daemon§ 必然退 4（合同说它选本地 socket）；
    ② MCP 工具缺 §expr§ / §set§ / §capture_workspace§ / §surface§
       （CONTRACT §5 与 §9 宣称 MCP 与 CLI 参数一一对应）——
都是**文档承诺了、实现没跟上**，而仓内测试只锁了"工具名一一对应"、
没锁"参数一一对应"⇒ 漏了过去。

本文件把三层锁死：
    1. CONTRACT.md §5 的对照表  = 期望参数面（**文档**）；
    2. MCP 工具的 input_schema   = 实现参数面（**实现**）；
    3. 每个选项都必须是 CLI 认识的选项（**CLI↔MCP 桥**）；
再加两条行为锁：
    4. 参数**真的透传**到 dispatch 的 opts；
    5. §run --expr§ 这条通用入口经 MCP 真能跑（假后端，毫秒级）。
"""

import asyncio
import json
import os
import sys
import unittest

from matlab_cli import cli as cli_mod
from matlab_cli import mcp_server

from . import support

#: CONTRACT §5 里各工具的**位置参数**（它们不是 CLI 选项，是位置参数）
CONTRACT_POSITIONALS = {
    "matlab_doctor": [],
    "matlab_list": [],
    "matlab_describe": ["id"],
    "matlab_run": ["fn"],
    "matlab_script": ["path"],
    "matlab_session": ["action"],
    "matlab_bench": [],
    "matlab_job": ["action", "fn", "id"],
    "matlab_schema": [],
}


def _contract_table():
    """解析 CONTRACT.md §5 的对照表：{工具名: {"positional": [...], "options": [...]}}"""
    path = os.path.join(support.REPO_ROOT, "CONTRACT.md")
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    start = text.index("## 5. 命令面")
    end = text.index("## 6.", start)
    section = text[start:end]
    rows = {}
    for line in section.splitlines():
        if not line.startswith("| `matlab-cli "):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        tool = cells[1].strip().strip("`")
        pos_cell, opt_cell = cells[2], cells[3]
        positional = ([] if pos_cell == "—"
                      else [p.split("（")[0].strip().strip("` ")
                            for p in pos_cell.split("、")])
        options = ([] if opt_cell == "—"
                   else [o.split("（")[0].strip().strip("` ")
                         for o in opt_cell.split("、")])
        rows[tool] = {"positional": positional, "options": options}
    return rows


def _tool_schemas():
    from matlab_cli.mcp_server import build_server
    tools = asyncio.run(build_server().list_tools())
    out = {}
    for t in tools:
        sch = getattr(t, "input_schema", None) or {}
        out[t.name] = set(sch.get("properties") or {})
    return out


class TestContractTableIsParseable(unittest.TestCase):
    def test_all_tools_are_listed(self):
        rows = _contract_table()
        self.assertEqual(sorted(rows), sorted(CONTRACT_POSITIONALS))

    def test_positionals_match_expectation(self):
        rows = _contract_table()
        for tool, expected in CONTRACT_POSITIONALS.items():
            self.assertEqual(rows[tool]["positional"], expected, tool)


class TestMcpParamsMatchContract(unittest.TestCase):
    """MCP 工具的实际参数面 = CONTRACT §5 的承诺（**不多不少**）。"""

    def test_schema_properties_equal_contract_table(self):
        rows = _contract_table()
        schemas = _tool_schemas()
        self.assertEqual(sorted(rows), sorted(schemas))
        for tool, spec in rows.items():
            expected = set(spec["options"]) | set(spec["positional"])
            self.assertEqual(
                expected, schemas[tool],
                "%s 的参数面与 CONTRACT §5 不一致（实现多/少参数都会被抓到）" % tool)

    def test_every_option_is_a_real_cli_option(self):
        """MCP 的选项名必须 CLI 也认（否则是"只有 MCP 有"的假参数）。"""
        known = set(cli_mod._ALL_OPTIONS)
        for tool, spec in _contract_table().items():
            for name in spec["options"]:
                self.assertIn(name, known,
                              "%s.%s 不是 CLI 的合法选项" % (tool, name))

    def test_three_general_mechanisms_are_reachable_from_mcp(self):
        """三个通用机制在 MCP 侧真的拿得到（这次翻车的正是这里）。"""
        schemas = _tool_schemas()
        self.assertIn("expr", schemas["matlab_run"])
        self.assertIn("set", schemas["matlab_run"])
        self.assertIn("capture_workspace", schemas["matlab_run"])
        self.assertIn("capture_workspace", schemas["matlab_script"])
        self.assertIn("surface", schemas["matlab_doctor"])


class TestMcpParamsOverRealStdio(unittest.TestCase):
    """**真实 stdio 协议**下的参数面（与独立复核同口径：看 tools/list 的 schema）。"""

    def _tools_over_stdio(self, timeout=90):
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
                    return await session.list_tools()

        return asyncio.run(asyncio.wait_for(run(), timeout))

    def test_stdio_schemas_match_contract(self):
        rows = _contract_table()
        listed = self._tools_over_stdio()
        got = {}
        for t in listed.tools:
            sch = getattr(t, "input_schema", None) or {}
            got[t.name] = set(sch.get("properties") or {})
        self.assertEqual(sorted(rows), sorted(got))
        for tool, spec in rows.items():
            expected = set(spec["options"]) | set(spec["positional"])
            self.assertEqual(expected, got[tool],
                             "%s 的 stdio 参数面与 CONTRACT §5 不一致" % tool)


class TestMcpParamsReachDispatch(unittest.TestCase):
    """参数**真的透传**到 dispatch（光声明不传等于没有）。"""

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

    def test_run_expr_set_and_capture_reach_opts(self):
        calls = []
        old = mcp_server.dispatch
        mcp_server.dispatch = self._record(calls)
        try:
            server = mcp_server.build_server()
            asyncio.run(server.call_tool("matlab_run", {
                "fn": "add_numbers", "args": '{"a": 1}',
                "expr": "y = 1 + 1;", "set": ["a=1", "b=2"],
                "capture_workspace": True}))
        finally:
            mcp_server.dispatch = old
        self.assertEqual(len(calls), 1)
        opts = calls[0]["options"]
        self.assertEqual(opts.get("expr"), "y = 1 + 1;")
        self.assertEqual(opts.get("set"), ["a=1", "b=2"])
        self.assertTrue(opts.get("capture_workspace"))

    def test_doctor_surface_reaches_opts(self):
        calls = []
        old = mcp_server.dispatch
        mcp_server.dispatch = self._record(calls)
        try:
            server = mcp_server.build_server()
            asyncio.run(server.call_tool("matlab_doctor", {"surface": True}))
        finally:
            mcp_server.dispatch = old
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["options"].get("surface"))

    def test_script_capture_workspace_reaches_opts(self):
        calls = []
        old = mcp_server.dispatch
        mcp_server.dispatch = self._record(calls)
        try:
            server = mcp_server.build_server()
            asyncio.run(server.call_tool("matlab_script", {
                "path": "demo_script.m", "capture_workspace": True}))
        finally:
            mcp_server.dispatch = old
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["options"].get("capture_workspace"))


class TestGeneralEntryWorksThroughMcp(unittest.TestCase):
    """§run --expr§ 经 MCP 真的能跑（假后端，毫秒级，不依赖 MATLAB）。"""

    def test_run_expr_end_to_end(self):
        from matlab_cli.mcp_server import build_server
        server = build_server()
        result = asyncio.run(server.call_tool("matlab_run", {
            "expr": "y = 1 + 1;", "set": ["a=1"], "backend": "fake"}))
        texts = [c.text for c in result.content
                 if getattr(c, "type", None) == "text"]
        payload = json.loads(texts[0])
        meta = json.loads(texts[1])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["type"], "exec")
        self.assertEqual(payload["input"]["expr"], "y = 1 + 1;")
        self.assertEqual(payload["input"]["set"], {"a": 1})
        self.assertEqual(meta["exit_code"], 0)

    def test_run_without_fn_or_expr_is_decidable_error(self):
        from matlab_cli.mcp_server import build_server
        server = build_server()
        result = asyncio.run(server.call_tool("matlab_run", {"backend": "fake"}))
        texts = [c.text for c in result.content
                 if getattr(c, "type", None) == "text"]
        payload = json.loads(texts[0])
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"]["code"])


if __name__ == "__main__":
    unittest.main()

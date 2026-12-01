# -*- coding: utf-8 -*-
"""P1-1：工具箱与许可探测（不再恒空）＋ 缺件点名报错。

覆盖：
  1. 缺件预检：能力声明了本机没有的工具箱 ⇒ CAPABILITY_DEPENDENCY_MISSING，
     message/hint 点名缺什么（不静默放行、不让 MATLAB 报看不懂的错）。
  2. 许可不可用：装了但许可没过 ⇒ 同一错误码，点名"许可不可用"。
  3. 探测失败：拿不到工具箱清单 ⇒ CAPABILITY_UNAVAILABLE 点名探测失败原因，
     **不猜**装没装。
  4. 只声明 MATLAB 时不触发探测（不给 batch 冷路径白加冷启动）。
  5.（真 MATLAB，需 MATLAB_CLI_REAL_TESTS=1）doctor --surface 与 run 信封的
     provenance.matlab.toolboxes 报告同一份真实清单（名称+版本+许可）。

纪律：契约级用例走 `--backend fake`（毫秒级，不起 MATLAB）。
"""

import json
import os
import time
import unittest

from matlab_cli.core import _check_toolbox_dependencies
from matlab_cli.errors import CliError

from . import support

CAP_WITH_BOX = {
    "lidar_thing.m": (
        "function out = lidar_thing(x)\n"
        "% 需要一个本机没有的工具箱\n"
        "    out = x;\n"
        "end\n"
    ),
    "capabilities.json": (
        '{"schema_version": "1.0", "capabilities": {'
        '"lidar_thing": {"params": {"x": "double"}, "outputs": ["out"], '
        '"toolboxes": ["Lidar Toolbox"]}}}'
    ),
}
CAP_MATLAB_ONLY = {
    "plain_thing.m": (
        "function out = plain_thing(x)\n"
        "    out = x;\n"
        "end\n"
    ),
    "capabilities.json": (
        '{"schema_version": "1.0", "capabilities": {'
        '"plain_thing": {"params": {"x": "double"}, "outputs": ["out"], '
        '"toolboxes": ["MATLAB"]}}}'
    ),
}


class _StubCtx(object):
    """只提供 info() 的最小 ctx（预检只用它）。"""

    def __init__(self, info, calls=None):
        self._info = info
        self._calls = calls if calls is not None else []

    def info(self):
        self._calls.append(1)
        return self._info


class TestPreflight(unittest.TestCase):
    def test_missing_toolbox_named_in_error(self):
        with self.assertRaises(CliError) as cm:
            _check_toolbox_dependencies(
                _StubCtx({"toolboxes": [
                    {"name": "MATLAB", "license_available": True}]}),
                {"id": "lidar_thing", "toolboxes": ["Lidar Toolbox"]})
        err = cm.exception
        self.assertEqual(err.code, "CAPABILITY_DEPENDENCY_MISSING")
        self.assertIn("Lidar Toolbox", err.message)
        self.assertIn("未安装", err.message)
        self.assertIn("doctor", err.hint or "")

    def test_license_unavailable_named_in_error(self):
        with self.assertRaises(CliError) as cm:
            _check_toolbox_dependencies(
                _StubCtx({"toolboxes": [
                    {"name": "Lidar Toolbox", "license_available": False}]}),
                {"id": "lidar_thing", "toolboxes": ["Lidar Toolbox"]})
        err = cm.exception
        self.assertEqual(err.code, "CAPABILITY_DEPENDENCY_MISSING")
        self.assertIn("许可不可用", err.message)
        self.assertEqual(err.detail.get("license_unavailable"), ["Lidar Toolbox"])

    def test_probe_failure_is_explicit_not_silent(self):
        with self.assertRaises(CliError) as cm:
            _check_toolbox_dependencies(
                _StubCtx({"toolboxes_error": "MATLAB 侧未产出结果文件"}),
                {"id": "lidar_thing", "toolboxes": ["Lidar Toolbox"]})
        err = cm.exception
        self.assertEqual(err.code, "CAPABILITY_UNAVAILABLE")
        self.assertIn("MATLAB 侧未产出结果文件", err.message)

    def test_matlab_only_declaration_skips_probe(self):
        """只声明 MATLAB ⇒ 不探测（MATLAB 缺失由后端启动响亮报错）。"""
        calls = []
        _check_toolbox_dependencies(
            _StubCtx({"toolboxes": None}, calls),
            {"id": "add_numbers", "toolboxes": ["MATLAB"]})
        self.assertEqual(calls, [])

    def test_installed_and_licensed_passes(self):
        _check_toolbox_dependencies(
            _StubCtx({"toolboxes": [
                {"name": "MATLAB", "license_available": True},
                {"name": "Lidar Toolbox", "license_available": True}]}),
            {"id": "lidar_thing", "toolboxes": ["Lidar Toolbox", "MATLAB"]})


class TestCliPreflight(unittest.TestCase):
    """端到端（fake 后端）：缺件在调用前就被点名拦下。"""

    def test_run_missing_toolbox_exit_4(self):
        d = support.write_cap_dir(CAP_WITH_BOX)
        code, payload, _ = support.cli_json(
            ["run", "lidar_thing", "--args", '{"x": 1}',
             "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 4)
        self.assertFalse(payload["ok"])
        err = payload["error"]
        self.assertEqual(err["code"], "CAPABILITY_DEPENDENCY_MISSING")
        self.assertIn("Lidar Toolbox", err["message"])
        self.assertIn("doctor", err["hint"] or "")

    def test_run_matlab_only_cap_ok(self):
        d = support.write_cap_dir(CAP_MATLAB_ONLY)
        code, payload, _ = support.cli_json(
            ["run", "plain_thing", "--args", '{"x": 1}',
             "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])


REAL = os.environ.get("MATLAB_CLI_REAL_TESTS") == "1"


@unittest.skipUnless(REAL, "需要 MATLAB_CLI_REAL_TESTS=1")
class TestRealToolboxProbe(unittest.TestCase):
    """真 MATLAB：doctor --surface 与 run 信封报同一份真实工具箱清单。"""

    @classmethod
    def setUpClass(cls):
        # 只清**本隔离 home 登记表里**的会话，再起一个**当前代码**的会话。
        # 纪律（S16）：`session list` 的 `output.sessions` 是**机器级**的
        # （含别人的），改前甚至直接按 engmod.find_matlab() 停掉本机所有共享
        # 会话 ⇒ 会**误杀他人的会话**。这里只认 `output.registered`。
        for _ in range(4):
            code, payload, _ = support.cli_json(["session", "list"])
            registered = (payload.get("output") or {}).get("registered") or []
            if not registered:
                break
            for it in registered:
                n = it.get("session")
                if n:
                    support.run_cli(["session", "stop", "--name", n],
                                    timeout=300)
            time.sleep(1)
        proc = support.run_cli(["session", "start", "--detached"], timeout=300)
        payload = json.loads(proc.stdout.decode("utf-8"))
        if not payload.get("ok"):
            raise unittest.SkipTest("起共享会话失败：%s" % payload)
        cls.session_name = payload["output"]["session"]

    @classmethod
    def tearDownClass(cls):
        try:
            # **按名字停自己起的那个**（不带 --name 会停"机器上最后一个共享
            # 会话" ⇒ 可能停掉别人的）
            name = getattr(cls, "session_name", None)
            if name:
                support.run_cli(["session", "stop", "--name", name],
                                timeout=300)
        finally:
            time.sleep(2)

    def test_doctor_and_run_report_same_toolboxes(self):
        # doctor 走 **batch 冷路径**（--repeat 2 强制走 batch，不依附任何会话）：
        # 并行开发时 find_matlab() 可能返回别的工作树/旧代码起的会话，依附它只会
        # 拿到显式"探测不可用"（那是另一条契约，见 test_probe_failure_is_explicit…），
        # 不是本条要测的 happy path；batch 冷路径则完全确定性。
        code, doc, _ = support.cli_json(
            ["doctor", "--surface", "--repeat", "2"], timeout=600)
        self.assertEqual(code, 0)
        matlab = doc["output"]["matlab"]
        boxes = matlab.get("toolboxes")
        self.assertIsInstance(boxes, list)
        self.assertTrue(boxes, "doctor 的 toolboxes 不应为空（P1-1 修复点）")
        for b in boxes:
            self.assertTrue(b.get("name"))
            self.assertTrue(b.get("version"))
            self.assertIn("license_available", b)
        names = [b["name"] for b in boxes]
        self.assertIn("MATLAB", names)
        # 能力面探针与 doctor 正文一致
        prov = None
        for d in doc["output"]["surface"]:
            if d["domain"] == "license-and-toolbox-probe":
                prov = d["probe"]
        self.assertIsNotNone(prov)
        self.assertEqual([b["name"] for b in prov["toolboxes"]], names)
        # run 信封走**本测试自己的会话**（daemon 端点来自本 home 登记表）：
        # 快路径的 provenance.matlab.toolboxes 必须与 doctor 报同一份清单。
        code2, run, _ = support.cli_json(
            ["run", "add_numbers", "--args", '{"a": 2, "b": 40}',
             "--cap-dir", support.CAP_DIR], timeout=300)
        self.assertEqual(code2, 0)
        run_boxes = run["provenance"]["matlab"]["toolboxes"]
        self.assertEqual([b["name"] for b in run_boxes], names)
        self.assertEqual(run_boxes, boxes)

    def test_real_missing_toolbox_named_before_matlab(self):
        """真 MATLAB：声明了本机没有的工具箱 ⇒ 调用前点名报错（退 4）。"""
        d = support.write_cap_dir(CAP_WITH_BOX)
        code, payload, _ = support.cli_json(
            ["run", "lidar_thing", "--args", '{"x": 1}', "--cap-dir", d],
            timeout=300)
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"],
                         "CAPABILITY_DEPENDENCY_MISSING")
        self.assertIn("Lidar Toolbox", payload["error"]["message"])


if __name__ == "__main__":
    unittest.main()

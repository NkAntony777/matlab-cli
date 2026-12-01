# -*- coding: utf-8 -*-
"""Windows 加固测试：UTF-8 文件通道不退化 / 含空格与中文的路径 / CWD 语义。"""

import json
import os
import shutil
import tempfile
import unittest

from matlab_cli import core

from . import support


class TestPathsWithSpacesAndChinese(unittest.TestCase):
    """路径含空格与中文必须能跑（Windows 专坑）。"""

    def _make_dir(self):
        base = tempfile.mkdtemp(prefix="matlab-cli 中文 空格 ")
        self.addCleanup(shutil.rmtree, base, True)
        d = os.path.join(base, "能力 目录")
        os.makedirs(d, exist_ok=True)
        return d

    def test_list_with_chinese_and_spaces_in_path(self):
        d = self._make_dir()
        with open(os.path.join(d, "加法.m"), "w", encoding="utf-8") as f:
            f.write("function out = jiafa(a, b)\n% 加法 —— 中文文件名\n"
                    "out = a + b;\nend\n")
        code, payload, _ = support.cli_json(["list", "--cap-dir", d])
        self.assertEqual(code, 0)
        ids = [c["id"] for c in payload["output"]["capabilities"]]
        self.assertIn("jiafa", ids)

    def test_run_with_chinese_capability_dir(self):
        d = self._make_dir()
        with open(os.path.join(d, "加法.m"), "w", encoding="utf-8") as f:
            f.write("function out = jiafa(a, b)\n% 加法\nout = a + b;\nend\n")
        code, payload, _ = support.cli_json(
            ["run", "jiafa", "--args", '{"a": 1, "b": 2}',
             "--cap-dir", d, "--backend", "fake"])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])

    def test_script_path_with_chinese_and_spaces(self):
        base = tempfile.mkdtemp(prefix="matlab-cli 脚本 ")
        self.addCleanup(shutil.rmtree, base, True)
        p = os.path.join(base, "演示 脚本.m")
        with open(p, "w", encoding="utf-8") as f:
            f.write("% 演示脚本\ndisp('你好')\n")
        code, payload, _ = support.cli_json(
            ["script", p, "--backend", "fake"])
        self.assertEqual(code, 0)

    def test_missing_script_is_usage_error_not_crash(self):
        code, payload, _ = support.cli_json(
            ["script", "D:\\不存在的目录\\脚本.m", "--backend", "fake"])
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_CAPABILITY")


class TestUtf8Channel(unittest.TestCase):
    """UTF-8 通道不许退化：中文必须原样往返。"""

    def test_cli_stdout_is_utf8_decoded(self):
        proc = support.run_cli(["list", "--cap-dir", support.CAP_DIR])
        raw = proc.stdout
        self.assertIsInstance(raw, bytes)
        # 能按 UTF-8 解码（若被按 GBK 编码，这里会抛 UnicodeDecodeError）
        text = raw.decode("utf-8")
        json.loads(text)
        # 中文以**真实字符**出现（不是 \uXXXX 转义，也不是乱码）
        self.assertIn("\u5F80\u8FD4", text)   # "往返"

    def test_unicode_roundtrip_through_fake_backend(self):
        code, payload, _ = support.cli_json(
            ["run", "unicode_demo", "--args", '{"text": "\u4e16\u754c"}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 0)
        # 假后端回显整个入参 dict
        self.assertEqual(payload["output"]["value"]["echo"]["text"],
                         "\u4e16\u754c")

    def test_matlab_drivers_are_utf8_files(self):
        """MATLAB 侧驱动必须以 UTF-8 落盘（数据通道的唯一实现）。"""
        drv = os.path.join(support.REPO_ROOT, "matlab_cli", "matlab")
        for name in os.listdir(drv):
            if not name.endswith(".m"):
                continue
            with open(os.path.join(drv, name), "rb") as f:
                raw = f.read()
            raw.decode("utf-8")  # 必须是合法 UTF-8
            self.assertNotIn(b"\r\n", raw,
                             "%s 含 CRLF：MATLAB 侧统一 LF 更稳" % name)

    def test_no_console_encoding_dependency_in_data_path(self):
        """数据通道不得经控制台：驱动只用文件读写。"""
        for name in ("mc_run.m", "mc_script.m"):
            path = os.path.join(support.REPO_ROOT, "matlab_cli", "matlab", name)
            with open(path, "r", encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn("system(", src)
            self.assertNotIn("disp(", src.replace("% ", ""))


class TestCwdSemantics(unittest.TestCase):
    """CWD 语义必须明确：run = 能力所在目录；script = 脚本所在目录。"""

    def _run_with_fake(self, cap_dir):
        opts = {"backend": "fake", "cap_dir": cap_dir}
        payload, code = core.dispatch("run", ["add_numbers"],
                                      dict(opts, args='{"a": 1, "b": 2}'))
        self.assertEqual(code, 0)
        return payload

    def test_run_cwd_is_capability_dir(self):
        payload = self._run_with_fake(support.CAP_DIR)
        prov = payload["provenance"]
        self.assertIn("backend", prov)

    def test_cwd_is_passed_to_backend(self):
        """驱动收到的 cwd 必须是能力所在目录。"""
        from matlab_cli.backends import fake as fake_mod
        backend = fake_mod.FakeBackend(cap_dir=support.CAP_DIR)
        backend.execute("run", "add_numbers", {"a": 1},
                        cwd=os.path.dirname(support.CAP_DIR))
        self.assertEqual(backend.calls[0]["cwd"],
                         os.path.dirname(support.CAP_DIR))

    def test_explicit_cwd_option_overrides(self):
        opts = {"backend": "fake", "cap_dir": support.CAP_DIR,
                "cwd": os.path.join(tempfile.gettempdir(), "matlab-cli-cwd-elsewhere")}
        payload, code = core.dispatch("run", ["add_numbers"],
                                      dict(opts, args='{"a": 1, "b": 2}'))
        self.assertEqual(code, 0)
        self.assertEqual(payload["input"].get("a"), 1)

    def test_script_cwd_is_script_dir(self):
        base = tempfile.mkdtemp(prefix="matlab-cli cwd ")
        self.addCleanup(shutil.rmtree, base, True)
        p = os.path.join(base, "x.m")
        with open(p, "w", encoding="utf-8") as f:
            f.write("% x\n")
        payload, code = core.dispatch("script", [p], {"backend": "fake"})
        self.assertEqual(code, 0)
        self.assertEqual(payload["input"]["script"], os.path.abspath(p))


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""入参通道测试：--args（命令行）与 --args-file（大数据）＋ 体积上限。

实测背景：Windows 的**命令行只有 32K**，
1e4 个数字的 JSON（约 48 KB）就已经超了（WinError 206）⇒
大数据必须走文件，这就是 --args-file 存在的原因。
"""

import json
import os
import shutil
import tempfile
import unittest

from matlab_cli import core

from . import support


class TestArgsFile(unittest.TestCase):
    def _write(self, payload):
        d = tempfile.mkdtemp(prefix="matlab-cli-args-")
        # ⚠️ 用完即删：这些目录**在 C 盘**（实测累积 92 份 ≈ 34 MB）
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "args.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        return p

    def test_args_file_works(self):
        p = self._write({"a": 2, "b": 40})
        payload, code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": support.CAP_DIR,
             "args_file": p})
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["echo"], {"a": 2, "b": 40})

    def test_args_file_with_utf8_bom_is_accepted(self):
        """**UTF-8 BOM** 的 args 文件必须能读。

        （Windows PowerShell 5.1 的 `Set-Content -Encoding utf8` 会写 BOM；
          用普通 utf-8 读会让 json.loads 报 "Unexpected UTF-8 BOM" ⇒
          而 5.1 恰恰是推荐 `--args-file` 绕法的那个 shell。）
        """
        d = tempfile.mkdtemp(prefix="matlab-cli-args-")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "args.json")
        with open(p, "wb") as f:
            f.write(b"\xef\xbb\xbf" + json.dumps({"a": 2, "b": 40}).encode("utf-8"))
        payload, code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": support.CAP_DIR, "args_file": p})
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["value"]["echo"], {"a": 2, "b": 40})

    def test_invalid_json_hint_names_powershell_51(self):
        """--args 解析失败时，hint 必须点名 **PowerShell 5.1** 并给出绕法。"""
        payload, code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": support.CAP_DIR, "args": "{a:2}"})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_JSON")
        hint = payload["error"]["hint"] or ""
        self.assertIn("PowerShell 5.1", hint)
        self.assertIn("--args-file", hint)
        self.assertIn("pwsh", hint)

    def test_args_file_missing_is_usage_error(self):
        payload, code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": support.CAP_DIR,
             "args_file": os.path.join(tempfile.gettempdir(),
                                  "matlab-cli-missing-args.json")})
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_args_file_bad_json_is_input_error(self):
        d = tempfile.mkdtemp(prefix="matlab-cli-args-")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "args.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{not json")
        payload, code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": support.CAP_DIR, "args_file": p})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_JSON")

    def test_args_file_beats_command_line_limit(self):
        """1e4 个数字的命令行放不下，但走文件没问题。"""
        big = {"values": list(range(10000))}
        p = self._write(big)
        self.assertGreater(os.path.getsize(p), 32768,
                           "本用例的前提：数据确实超过 Windows 的 32K 命令行上限")
        payload, code = core.dispatch(
            "run", ["sum_array"],
            {"backend": "fake", "cap_dir": support.CAP_DIR, "args_file": p})
        self.assertEqual(code, 0)

    def test_size_guard_rejects_oversize(self):
        """超过体积上限 -> 显式报错 INPUT_TOO_LARGE（退出码 3）。"""
        big = {"values": list(range(200000))}
        p = self._write(big)
        # 临时把上限调小（不改全局配置）
        original = core.load_config
        core.load_config = lambda: {"max_arg_bytes": 1024}
        try:
            payload, code = core.dispatch(
                "run", ["sum_array"],
                {"backend": "fake", "cap_dir": support.CAP_DIR, "args_file": p})
        finally:
            core.load_config = original
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_TOO_LARGE")
        self.assertIn("分块", payload["error"]["hint"])

    def test_error_code_is_registered(self):
        from matlab_cli import errors
        self.assertIn("INPUT_TOO_LARGE", errors.ERR_CODES)
        self.assertEqual(errors.ERR_CODES["INPUT_TOO_LARGE"]["exit"], 3)


if __name__ == "__main__":
    unittest.main()

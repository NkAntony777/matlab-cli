# -*- coding: utf-8 -*-
"""**config.json 的体积上限必须校验**（审核 #17-⑥）。

改前 `max_arg_bytes` / `max_response_bytes` 的读法是
`int(cfg.get(key) or DEFAULT)`：

  * `-1` / `0` 之后的负数被**当成有效上限** ⇒ 每一次调用都被判成
    `INPUT_TOO_LARGE` / `OUTPUT_TOO_LARGE`（"配置写错"被伪装成"数据太大"）；
  * `1.5` / `true` 被 `int()` **静默截成 1 字节** ⇒ 同样全量失败；
  * 认不出的字符串（如 `"64mb"`）**静默回退默认值** ⇒ 用户以为配置生效了，
    回包上限其实还是默认 16 MB。

现在：合法值＝正整数（字节）或 `<数><b|k|kb|m|mb|g|gb>`；非法值**显式报错**
`USAGE_BAD_ARGUMENT`（退 2），`detail.config_key` 指名是哪一项。
"""

import json
import os
import tempfile
import unittest

from matlab_cli import core, errors
from matlab_cli.errors import CliError

from . import support


def _cfg(**kw):
    """在临时 MATLAB_CLI_HOME 里写一份 config.json，返回 home。"""
    home = tempfile.mkdtemp(prefix="matlab-cli-cfg-", dir=support._tmp_root())
    with open(os.path.join(home, "config.json"), "w", encoding="utf-8") as f:
        json.dump(kw, f)
    return home


class TestParseByteLimit(unittest.TestCase):
    """纯函数层：合法/非法取值。"""

    def test_positive_int(self):
        self.assertEqual(core._parse_byte_limit(1024), 1024)
        self.assertEqual(core._parse_byte_limit(1), 1)

    def test_integral_float(self):
        self.assertEqual(core._parse_byte_limit(1048576.0), 1048576)

    def test_size_strings(self):
        self.assertEqual(core._parse_byte_limit("64mb"), 64 * 1024 * 1024)
        self.assertEqual(core._parse_byte_limit("64 MB"), 64 * 1024 * 1024)
        self.assertEqual(core._parse_byte_limit("512k"), 512 * 1024)
        self.assertEqual(core._parse_byte_limit("1gb"), 1024 ** 3)
        self.assertEqual(core._parse_byte_limit("2b"), 2)
        self.assertEqual(core._parse_byte_limit(" 1024 "), 1024)
        # 带单位的小数只要落在整字节上就是精确的（1.5 MiB = 1572864 B）
        self.assertEqual(core._parse_byte_limit("1.5mb"), 1572864)

    def test_rejects_non_positive(self):
        for bad in (-1, 0, -1024, "0", "0mb", 0.0, -0.5):
            self.assertIsNone(core._parse_byte_limit(bad), repr(bad))

    def test_rejects_bool(self):
        # bool 是 int 子类：true 不该等于 1 字节上限
        self.assertIsNone(core._parse_byte_limit(True))
        self.assertIsNone(core._parse_byte_limit(False))

    def test_rejects_fractional(self):
        """落不到整字节上的小数一律拒（改前 `int(1.5)` 静默截成 1 字节）。"""
        self.assertIsNone(core._parse_byte_limit(1.5))
        self.assertIsNone(core._parse_byte_limit("1.5"))
        self.assertIsNone(core._parse_byte_limit("0.5"))

    def test_rejects_garbage(self):
        for bad in ("64mb!", "abc", "", "mb", "1.2.3", [], {}, None):
            self.assertIsNone(core._parse_byte_limit(bad), repr(bad))


class TestLimitReaders(unittest.TestCase):
    """读配置的两处入口：没配用默认，配错报错。"""

    def setUp(self):
        self._orig = core.load_config

    def tearDown(self):
        core.load_config = self._orig

    def _with(self, **kw):
        core.load_config = lambda: dict(kw)

    def test_unset_uses_defaults(self):
        self._with()
        self.assertEqual(core._arg_limit(), core.DEFAULT_MAX_ARG_BYTES)
        self.assertEqual(core._response_limit(), core.DEFAULT_MAX_RESPONSE_BYTES)

    def test_size_string_takes_effect(self):
        """`"64mb"` 原来被静默忽略；现在真的生效。"""
        self._with(max_response_bytes="64mb")
        self.assertEqual(core._response_limit(), 64 * 1024 * 1024)

    def test_negative_limit_is_explicit_error(self):
        self._with(max_arg_bytes=-1)
        with self.assertRaises(CliError) as ctx:
            core._arg_limit()
        err = ctx.exception
        self.assertEqual(err.code, "USAGE_BAD_ARGUMENT")
        self.assertEqual(err.exit_code, 2)
        self.assertEqual(err.detail["config_key"], "max_arg_bytes")
        self.assertEqual(err.detail["value"], -1)
        self.assertTrue(err.retry_safe)
        self.assertIn("max_arg_bytes", err.hint)

    def test_fractional_and_bool_are_explicit_errors(self):
        for key in ("max_arg_bytes", "max_response_bytes"):
            for bad in (1.5, True, "64mb!", [1]):
                self._with(**{key: bad})
                with self.assertRaises(CliError) as ctx:
                    (core._arg_limit if key == "max_arg_bytes"
                     else core._response_limit)()
                self.assertEqual(ctx.exception.code, "USAGE_BAD_ARGUMENT",
                                 "%s=%r" % (key, bad))


class TestCliSurfacesConfigError(unittest.TestCase):
    """CLI 级：配置写错时报配置错，而不是伪装成"数据太大"。"""

    def _passthrough_cap(self):
        return support.write_cap_dir({
            "fake_passthrough.m":
                "function y = fake_passthrough(x)\n"
                "%FAKE_PASSTHROUGH\n    y = x;\nend\n",
        })

    def test_run_with_negative_limit_reports_usage_error(self):
        home = _cfg(max_arg_bytes=-1)
        cap = self._passthrough_cap()
        code, payload, _ = support.cli_json(
            ["run", "fake_passthrough", "--args", '{"x": 1}',
             "--cap-dir", cap, "--backend", "fake"],
            extra_env={"MATLAB_CLI_HOME": home})
        self.assertEqual(code, 2, payload.get("error"))
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")
        self.assertEqual(payload["error"]["detail"]["config_key"],
                         "max_arg_bytes")
        # 关键：不是 INPUT_TOO_LARGE（那会把配置问题伪装成数据问题）
        self.assertNotEqual(payload["error"]["code"], "INPUT_TOO_LARGE")

    def test_introspection_commands_unaffected(self):
        """只有真正用上限的命令才失败；list 仍可用（配置坏不该全盘瘫痪）。"""
        home = _cfg(max_response_bytes=-1)
        cap = self._passthrough_cap()
        code, payload, _ = support.cli_json(
            ["list", "--cap-dir", cap, "--brief"],
            extra_env={"MATLAB_CLI_HOME": home})
        self.assertEqual(code, 0, payload.get("error"))
        self.assertTrue(payload["ok"])

    def test_valid_size_string_is_honored_end_to_end(self):
        """配置 `"1mb"` ⇒ 2 MB 的回包被 OUTPUT_TOO_LARGE 拒（说明真的生效）。"""
        home = _cfg(max_response_bytes="1mb")
        cap = self._passthrough_cap()
        args_file = os.path.join(home, "args.json")
        with open(args_file, "w", encoding="utf-8") as f:
            json.dump({"x": [0] * (2 * 1024 * 1024 // 2)}, f)
        code, payload, _ = support.cli_json(
            ["run", "fake_passthrough", "--args-file", args_file,
             "--cap-dir", cap, "--backend", "fake"],
            extra_env={"MATLAB_CLI_HOME": home})
        self.assertEqual(code, 4, payload.get("error"))
        self.assertEqual(payload["error"]["code"], "OUTPUT_TOO_LARGE")
        self.assertEqual(payload["error"]["detail"]["limit_bytes"], 1024 * 1024)
        # hint 不再承诺本 CLI 没有的"分块取回"原语
        self.assertIn("artifacts", payload["error"]["hint"])
        self.assertIn("max_response_bytes", payload["error"]["hint"])

    def test_error_code_table_hint_is_honest(self):
        """errors.py 的 OUTPUT_TOO_LARGE hint 不许再承诺回包分页。"""
        hint = errors.ERR_CODES["OUTPUT_TOO_LARGE"]["hint"]
        self.assertNotIn("把结果分块取回", hint)
        self.assertIn("artifacts", hint)


if __name__ == "__main__":
    unittest.main()

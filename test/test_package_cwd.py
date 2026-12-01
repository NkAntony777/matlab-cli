# -*- coding: utf-8 -*-
"""包函数的 cap_dir 扫描根与 MATLAB/进程 CWD 是不同语义。"""
import os
import unittest

from . import real_env
from . import support


def _cap_dir():
    return support.write_cap_dir({
        os.path.join("+demo", "util.m"):
            "function out = util(a, b)\nout = a + b;\nend\n",
    })


def _run(args, cwd=None, backend="fake", real=False):
    extra = real_env.env() if real else None
    return support.cli_json(args + ["--backend", backend, "--json"],
                            cwd=cwd, extra_env=extra)


class TestPackageCwd(unittest.TestCase):
    def test_explicit_matlab_cwd_inside_package_succeeds(self):
        root = _cap_dir()
        code, payload, _ = _run(
            ["run", "demo.util", "--cap-dir", root, "--cwd",
             os.path.join(root, "+demo"), "--args", '{"a":1,"b":2}'])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["value"]["target"], "demo.util")

    def test_process_cwd_inside_package_does_not_override_cap_root(self):
        root = _cap_dir()
        code, payload, _ = _run(
            ["run", "demo.util", "--cap-dir", root, "--args", '{"a":1,"b":2}'],
            cwd=os.path.join(root, "+demo"))
        self.assertEqual(code, 0, payload)

    def test_no_cap_dir_with_env_parent_and_process_cwd_inside_package(self):
        root = _cap_dir()
        code, payload, _ = support.cli_json(
            ["run", "demo.util", "--args", '{"a":1,"b":2}',
             "--backend", "fake", "--json"],
            cwd=os.path.join(root, "+demo"),
            extra_env={"MATLAB_CLI_CAP_DIR": root})
        self.assertEqual(code, 0, payload)

    def test_cap_dir_root_inside_package_is_rejected_before_backend(self):
        root = _cap_dir()
        code, payload, _ = _run(
            ["run", "demo.util", "--cap-dir", os.path.join(root, "+demo"),
             "--args", '{"a":1,"b":2}'])
        self.assertEqual(code, 2, payload)
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")
        self.assertEqual(payload["error"]["path"], "--cap-dir")


@unittest.skipUnless(os.environ.get("MATLAB_CLI_REAL_TESTS") == "1",
                     "真实 MATLAB 验证需 MATLAB_CLI_REAL_TESTS=1")
class TestPackageCwdRealMatlab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # **私有 HOME + 自建会话**（hermetic）：不依赖机器上预置的共享会话。
        cls.session = real_env.ENV.ensure_session()

    def test_process_cwd_inside_package_with_parent_cap_dir_succeeds(self):
        root = _cap_dir()
        code, payload, _ = _run(
            ["run", "demo.util", "--cap-dir", root, "--args", '{"a":1,"b":2}'],
            cwd=os.path.join(root, "+demo"), backend="daemon", real=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["value"], 3)

    def test_explicit_matlab_cwd_inside_package_succeeds(self):
        root = _cap_dir()
        code, payload, _ = _run(
            ["run", "demo.util", "--cap-dir", root, "--cwd",
             os.path.join(root, "+demo"), "--args", '{"a":1,"b":2}'],
            backend="daemon", real=True)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["value"], 3)

    def test_no_cap_dir_with_env_parent_and_process_cwd_inside_package(self):
        root = _cap_dir()
        code, payload, _ = support.cli_json(
            ["run", "demo.util", "--args", '{"a":1,"b":2}',
             "--backend", "daemon", "--json"],
            cwd=os.path.join(root, "+demo"),
            extra_env=dict(real_env.env(),
                           MATLAB_CLI_CAP_DIR=root))
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["value"], 3)

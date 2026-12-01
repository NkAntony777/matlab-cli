# -*- coding: utf-8 -*-
"""RunMat 后端测试：契约级 + 真实执行（走真的 runmat.exe）。

纪律：
  - 默认**不碰真实 MATLAB**；本文件只跑 RunMat（独立的 Rust 运行时）。
  - RunMat 不可用时整组跳过（skipUnless），而不是红。
  - 能力目录里**不能**放有编译期错误的 .m：RunMat 解析一个函数时会把
    它所在目录下的全部 .m 都编译一遍（见 artifacts/runmat/probe-
    directory-eager-compile.txt）。
"""

import inspect
import os
import shutil
import subprocess
import tempfile
import time
import unittest

from matlab_cli.backends.base import Backend
from matlab_cli.backends.runmat import RunMatBackend, DEFAULT_EXE, ENV_VAR
from matlab_cli.errors import CliError


def _runmat_exe():
    """找到可用的 runmat.exe；找不到返回 None。"""
    if os.path.exists(DEFAULT_EXE):
        return DEFAULT_EXE
    found = shutil.which("runmat.exe") or shutil.which("runmat")
    return found


RUNMAT_EXE = _runmat_exe()


#: 能力目录里的 .m —— 全部是"编译期干净"的普通 MATLAB
CAP_FILES = {
    "t_add.m": "function y = t_add(a, b)\n  y = a + b;\nend\n",
    "t_echo.m": "function y = t_echo(s)\n  disp(s);\n  y = s;\nend\n",
    "t_boom.m": "function y = t_boom(a)\n  error('my:boom', 'deliberate failure');\nend\n",
    "t_fh.m": "function y = t_fh(a)\n  y = @sin;\nend\n",
    "t_pwd.m": "function y = t_pwd(a)\n  y = pwd;\nend\n",
    "t_slow.m": "function y = t_slow(a)\n  for k = 1:20000\n    x = k * 2;\n  end\n  y = a;\nend\n",
}

#: 脚本：产生一个工作区变量 + 控制台输出
SCRIPT_BODY = "disp('hello from script');\nsv = 42;\n"


@unittest.skipUnless(RUNMAT_EXE, "本机没有 runmat.exe（跳过 RunMat 后端测试）")
class RunMatBackendTest(unittest.TestCase):
    """真实跑 RunMat 的后端行为。"""

    def setUp(self):
        self.cap_dir = tempfile.mkdtemp(prefix="matlab-cli-runmat-caps-")
        for name, body in CAP_FILES.items():
            with open(os.path.join(self.cap_dir, name), "w",
                      encoding="utf-8", newline="\n") as f:
                f.write(body)
        self.script_path = os.path.join(self.cap_dir, "t_script.m")
        with open(self.script_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(SCRIPT_BODY)
        self.backend = RunMatBackend(cap_dir=self.cap_dir,
                                     runmat_exe=RUNMAT_EXE)

    def tearDown(self):
        shutil.rmtree(self.cap_dir, ignore_errors=True)

    # ------------------------------------------------------------ 可用性
    def test_available_true_when_installed(self):
        self.assertTrue(self.backend.available())

    def test_available_false_when_exe_missing(self):
        b = RunMatBackend(runmat_exe=os.path.join(tempfile.gettempdir(),
                                                "no-such-runmat-xyz.exe"))
        self.assertFalse(b.available())

    def test_available_false_when_env_var_points_nowhere(self):
        old = os.environ.get(ENV_VAR)
        os.environ[ENV_VAR] = os.path.join(tempfile.gettempdir(),
                                           "no-such-runmat-env.exe")
        try:
            b = RunMatBackend()
            self.assertFalse(b.available())
        finally:
            if old is None:
                os.environ.pop(ENV_VAR, None)
            else:
                os.environ[ENV_VAR] = old

    def test_missing_exe_raises_backend_unavailable(self):
        missing = os.path.join(tempfile.gettempdir(), "no-such-runmat-abc.exe")
        b = RunMatBackend(runmat_exe=missing)
        with self.assertRaises(CliError) as ctx:
            b.execute("run", "t_add", {"a": 1, "b": 2})
        self.assertEqual(ctx.exception.code, "BACKEND_UNAVAILABLE")
        self.assertEqual(ctx.exception.exit_code, 4)
        with self.assertRaises(CliError) as ctx2:
            b.matlab_info()
        self.assertEqual(ctx2.exception.code, "BACKEND_UNAVAILABLE")

    def test_matlab_info_shape(self):
        info = self.backend.matlab_info()
        self.assertTrue(info.get("version"))
        self.assertIn("runmat", info["version"])
        self.assertIsNotNone(info.get("release"))
        self.assertEqual(info.get("backend"), "runmat")
        # 缓存：第二次不再起进程
        self.assertIs(self.backend.matlab_info(), info)

    # ---------------------------------------------------------------- 执行
    def test_run_returns_value(self):
        out = self.backend.execute("run", "t_add", {"a": 2, "b": 40})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("value"), 42)
        self.assertIsInstance(out.get("console"), str)
        self.assertIsInstance(out.get("diagnostics"), list)

    def test_run_console_is_process_stdout(self):
        out = self.backend.execute("run", "t_echo", {"s": "console-text"})
        self.assertTrue(out.get("ok"), out)
        self.assertIn("console-text", out.get("console", ""))

    def test_run_passes_arguments_in_order(self):
        """入参按 Python dict 的顺序传，不受 RunMat fieldnames 字母序影响。"""
        out = self.backend.execute("run", "t_add", {"b": 40, "a": 2})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("value"), 42)

    def test_non_ascii_roundtrip(self):
        """数据走 UTF-8 文件通道：中文进中文出。"""
        out = self.backend.execute("run", "t_echo", {"s": "\u4e2d\u6587"})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("value"), "\u4e2d\u6587")

    def test_runtime_failure_returns_failure_dict(self):
        out = self.backend.execute("run", "t_boom", {"a": 1})
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("identifier"), "my:boom")
        self.assertIn("deliberate failure", out.get("message", ""))
        self.assertEqual(out.get("error_class"), "runtime")
        self.assertIsInstance(out.get("stack"), list)

    def test_unsupported_output_type_is_decidable(self):
        """输出类型不受支持 -> mc:unsupported（项目稳定约定）。"""
        out = self.backend.execute("run", "t_fh", {"a": 1})
        self.assertFalse(out.get("ok"))
        self.assertEqual(out.get("identifier"), "mc:unsupported")
        self.assertEqual(out.get("error_class"), "output_type_unsupported")

    def test_script_mode(self):
        out = self.backend.execute("script", self.script_path)
        self.assertTrue(out.get("ok"), out)
        self.assertIn("hello from script", out.get("console", ""))

    def test_script_capture_workspace(self):
        out = self.backend.execute("script", self.script_path, capture=True)
        self.assertTrue(out.get("ok"), out)
        names = [w.get("name") for w in out.get("workspace") or []]
        self.assertIn("sv", names)
        item = [w for w in out["workspace"] if w.get("name") == "sv"][0]
        self.assertEqual(item.get("value"), 42)
        self.assertEqual(item.get("class"), "double")

    def test_exec_mode(self):
        code = os.path.join(self.cap_dir, "t_code.m")
        with open(code, "w", encoding="utf-8", newline="\n") as f:
            f.write("cv = 6 * 7;\ndisp(['exec ran']);\n")
        out = self.backend.execute("exec", code, capture=True)
        self.assertTrue(out.get("ok"), out)
        self.assertIn("exec ran", out.get("console", ""))
        names = [w.get("name") for w in out.get("workspace") or []]
        self.assertIn("cv", names)

    def test_cwd_is_honoured(self):
        other = tempfile.mkdtemp(prefix="matlab-cli-runmat-cwd-")
        try:
            out = self.backend.execute("run", "t_pwd", {"a": 1}, cwd=other)
            self.assertTrue(out.get("ok"), out)
            self.assertEqual(os.path.abspath(str(out.get("value"))).lower(),
                             os.path.abspath(other).lower())
        finally:
            shutil.rmtree(other, ignore_errors=True)

    # ------------------------------------------------------------ 资源回收
    def test_temp_dir_is_cleaned_up(self):
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def spy(*args, **kwargs):
            d = real_mkdtemp(*args, **kwargs)
            created.append(d)
            return d

        tempfile.mkdtemp = spy
        try:
            out = self.backend.execute("run", "t_add", {"a": 1, "b": 2})
        finally:
            tempfile.mkdtemp = real_mkdtemp
        self.assertTrue(out.get("ok"), out)
        self.assertTrue(created, "没有创建临时目录")
        for d in created:
            self.assertFalse(os.path.exists(d),
                             "临时目录没有清理：%s" % d)

    def test_timeout_raises_and_leaves_no_process(self):
        before = _runmat_pids()
        b = RunMatBackend(cap_dir=self.cap_dir, runmat_exe=RUNMAT_EXE,
                          timeout=0.001)
        with self.assertRaises(CliError) as ctx:
            b.execute("run", "t_add", {"a": 1, "b": 2})
        self.assertEqual(ctx.exception.code, "TIMEOUT")
        self.assertEqual(ctx.exception.exit_code, 6)
        self.assertEqual(_new_runmat_pids(before), set(),
                         "超时后残留了 runmat.exe 进程")

    def test_timeout_kills_a_running_target(self):
        """超时必须真的杀掉**正在跑**的 RunMat（不只是启动阶段）。"""
        before = _runmat_pids()
        b = RunMatBackend(cap_dir=self.cap_dir, runmat_exe=RUNMAT_EXE,
                          timeout=1.0)
        with self.assertRaises(CliError) as ctx:
            b.execute("run", "t_slow", {"a": 1})
        self.assertEqual(ctx.exception.code, "TIMEOUT")
        self.assertEqual(_new_runmat_pids(before), set(),
                         "超时后残留了 runmat.exe 进程")

    # ------------------------------------------------------------ 契约一致性
    def test_backend_base_contract(self):
        self.assertTrue(issubclass(RunMatBackend, Backend))
        self.assertEqual(RunMatBackend.name, "runmat")
        self.assertEqual(list(inspect.signature(RunMatBackend.execute).parameters),
                         list(inspect.signature(Backend.execute).parameters))
        self.assertEqual(list(inspect.signature(RunMatBackend.__init__).parameters),
                         ["self", "matlab_exe", "driver_dir", "cap_dir",
                          "timeout", "kwargs"])

    def test_base_accepts_and_ignores_extra_kwargs(self):
        b = RunMatBackend(matlab_exe=None, driver_dir=None, cap_dir=None,
                          timeout=7, runmat_exe=RUNMAT_EXE, auto_session=True,
                          session_alias="default")
        self.assertEqual(b.timeout, 7)
        self.assertEqual(b.options.get("auto_session"), True)
        self.assertEqual(b.options.get("session_alias"), "default")
        self.assertEqual(b.options.get("runmat_exe"), RUNMAT_EXE)


def _runmat_pids():
    """当前存活的 runmat.exe 的 pid 集合（解析不出来就返回空集）。"""
    if os.name != "nt":
        return set()
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq runmat.exe",
                              "/NH", "/FO", "CSV"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=30)
    except Exception:
        return set()
    text = out.stdout.decode("utf-8", errors="replace")
    pids = set()
    for line in text.splitlines():
        parts = line.split('\",\"')
        if len(parts) > 1 and parts[1].strip().isdigit():
            pids.add(int(parts[1].strip()))
    return pids


def _new_runmat_pids(before, timeout=15.0):
    """等本次调用新起的 runmat.exe 全部退出；返回仍然活着的 pid。"""
    deadline = time.time() + timeout
    new = _runmat_pids() - set(before)
    while new and time.time() < deadline:
        time.sleep(0.25)
        new = _runmat_pids() - set(before)
    return new


def _runmat_processes():
    """当前还有多少个 runmat.exe 进程（用于断言"不留残留"）。"""
    if os.name != "nt":
        return []
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq runmat.exe",
                              "/NH", "/FO", "CSV"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=30)
    except Exception:
        return []
    text = out.stdout.decode("utf-8", errors="replace")
    return [line for line in text.splitlines() if "runmat.exe" in line
            and "INFO:" not in line]


if __name__ == "__main__":
    unittest.main()


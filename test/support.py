# -*- coding: utf-8 -*-
"""测试公共设施。

纪律：
  - **默认不启动 MATLAB**：契约级测试一律走 `--backend fake`（毫秒级）。
  - 真 MATLAB 的测试放在 `test_real_matlab.py`，需要显式开关
    （环境变量 `MATLAB_CLI_REAL_TESTS=1`）才跑。
  - 测试用的会话状态目录指向临时目录，**不碰**用户真实状态。
"""

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable
CAP_DIR = os.path.join(REPO_ROOT, "mfunctions")

#: 本进程的临时根目录：进程退出时**整棵删掉**（atexit）。
#: 2026-11-30 P1：以前各用例各自 tempfile.mkdtemp 建了不删 ⇒ 系统 TEMP 里
#: 累积约 100 个 matlab-cli* 残留目录（脚本/art/cwd/ws/caps/badsig/中文 空格…）。
#: 验收口径：跑完全量单测后，系统 TEMP 里 matlab-cli 前缀目录**增量必须为 0**。
_TMP_ROOT = None


def _tmp_root():
    global _TMP_ROOT
    if _TMP_ROOT is None:
        _TMP_ROOT = tempfile.mkdtemp(prefix="matlab-cli-test-")
        atexit.register(shutil.rmtree, _TMP_ROOT, True)
    return _TMP_ROOT

#: 契约冻结的退出码表（**逐字**对齐既有 CLI 约定的语义）
EXPECTED_EXIT_MEANING = {
    0: "成功",
    1: "MATLAB 运行期错误",
    2: "用法错误",
    3: "输入非法",
    4: "能力或后端不可用",
    5: "内部错误",
    6: "超时",
}


def test_home():
    """测试用的 MATLAB_CLI_HOME：落在**本进程临时根**下，退出即删。"""
    home = os.path.join(_tmp_root(), "home")
    os.makedirs(home, exist_ok=True)
    return home


def cli_env(extra=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["MATLAB_CLI_HOME"] = test_home()
    if extra:
        env.update(extra)
    return env


def run_cli(args, timeout=180, extra_env=None, cwd=None):
    """跑一次 CLI，返回 CompletedProcess（stdout/stderr 是 bytes）。"""
    return subprocess.run(
        [PYTHON, "-m", "matlab_cli"] + [str(a) for a in args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=cli_env(extra_env), cwd=cwd, timeout=timeout)


def cli_json(args, **kw):
    """跑一次 CLI 并解析信封。返回 (exit_code, payload, proc)。"""
    proc = run_cli(args, **kw)
    raw = proc.stdout.decode("utf-8")
    try:
        payload = json.loads(raw)
    except ValueError as e:
        raise AssertionError(
            "stdout 不是合法 JSON（%s）：%r\nstderr=%r" % (e, raw[:600],
                                                            proc.stderr[:600]))
    return proc.returncode, payload, proc


def write_cap_dir(files, tmpdir=None):
    """把 {文件名: 内容} 写进一个临时能力目录，返回目录绝对路径。

    自建的目录落在**本进程临时根**下（进程退出统一删）⇒ 不往系统 TEMP 留垃圾。
    """
    d = tmpdir or tempfile.mkdtemp(prefix="matlab-cli-caps-", dir=_tmp_root())
    os.makedirs(d, exist_ok=True)
    for name, content in files.items():
        path = os.path.join(d, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
    return d


def sha256_of(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

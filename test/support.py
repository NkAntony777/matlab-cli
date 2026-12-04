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
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable
CAP_DIR = os.path.join(REPO_ROOT, "mfunctions")

#: 本进程的临时根目录：进程退出时**整棵删掉**（atexit）。
#: 2026-11-30 P1：以前各用例各自 tempfile.mkdtemp 建了不删 ⇒ 系统 TEMP 里
#: 累积约 100 个 matlab-cli* 残留目录（脚本/art/cwd/ws/caps/badsig/中文 空格…）。
#: 验收口径：跑完全量单测后，系统 TEMP 里 matlab-cli 前缀目录**增量必须为 0**。
_TMP_ROOT = None

#: 退出清理的重试参数（Windows 上刚写过的文件常被杀软/索引器短暂占着句柄）
_RMTREE_ATTEMPTS = 10
_RMTREE_DELAY_SEC = 0.2


def _rmtree_with_retry(path):
    """删掉临时根；Windows 上短暂被占的句柄靠重试等过去。

    以前直接 `atexit.register(shutil.rmtree, root, True)`：进程退出时刚写过的
    sessions.json / holder.log 常被杀软或搜索索引器短暂占着，`rmdir` 失败，
    `ignore_errors=True` 把失败**静默跳过** ⇒ TEMP 里留下只剩空 `home/` 的残根
    （2026-12-01 实测一次全量跑完留了 6 个，事后都能删——是瞬时占用不是活句柄）。
    现在重试若干轮，仍删不掉才放弃（退出路径上不能再抛）。
    """
    import time
    for _ in range(_RMTREE_ATTEMPTS):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return
        time.sleep(_RMTREE_DELAY_SEC)


def _tmp_root():
    global _TMP_ROOT
    if _TMP_ROOT is None:
        _TMP_ROOT = tempfile.mkdtemp(prefix="matlab-cli-test-")
        atexit.register(_rmtree_with_retry, _TMP_ROOT)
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


#: 公开快照标记：公开仓按发布约定不含 tools/perf-baseline.json（私有仓仍有）。
PUBLIC_SNAPSHOT_MARKER = os.path.join(REPO_ROOT, ".public-snapshot")


def require_perf_baseline(path=None):
    """基线相关用例的前置门：**只**在公开快照里允许缺基线。

    私有仓没有 .public-snapshot 标记 ⇒ 文件缺失时后续断言照旧失败，守住
    "仓库必须有性能基线"这条护栏；公开快照有标记且按约定不含基线 ⇒ 跳过
    这些只能读本机基线的用例（doctor 的"无基线数据"优雅降级仍由其它用例覆盖）。
    """
    path = path or os.path.join(REPO_ROOT, "tools", "perf-baseline.json")
    if not os.path.exists(path) and os.path.exists(PUBLIC_SNAPSHOT_MARKER):
        raise unittest.SkipTest(
            "公开快照按约定不含性能基线；私有仓的基线守护测试原样运行")


def make_dir_alias(target, link):
    """建一个"路径在 link、内容指向 target"的目录别名；建不了返回 False。

    先试符号链接（POSIX，或开了开发者模式/有权限的 Windows）；没有符号链接
    权限的 Windows 退回 **junction**（不需要任何权限）。两种形态
    `os.path.realpath` 都会解析到 target ⇒ 被测的 realpath 比对口径完全一致，
    相关用例不必因为权限而跳过（跳过 = 那条护栏在本机根本没被验证过）。
    """
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        pass
    if sys.platform == "win32":
        import _winapi
        try:
            # CPython 的参数语义是 CreateJunction(src, dst)：**在 dst 建 junction、
            # 指向 src**（本机 3.12 实测；与 stdlib os_helper 的 docstring 字面相反）。
            _winapi.CreateJunction(target, link)
            return True
        except OSError:
            return False
    return False


def remove_dir_alias(link):
    """只删别名本身：`os.rmdir` 不会进入目标目录（绝不 rmtree 一个别名）。"""
    try:
        os.rmdir(link)
    except OSError:
        pass

# -*- coding: utf-8 -*-
r"""真机档的**私有环境**：自建会话、自清理、只碰自己的资源。

为什么需要这个模块（B8-a / S16）
--------------------------------
审计实跑发现：真机档（`MATLAB_CLI_REAL_TESTS=1`）有 10 项红，根因**不是**
功能回归，而是**非 hermetic 的测试设计**：

  1. 用例依赖**机器上预置**的共享会话，而且**硬编码**了
     `D:\tmp\matlab-cli-diag-home` ⇒ 换个 HOME / 换台机器就找不到，
     找不到就 Skip ⇒ "627 项全绿"里有一批**根本没测**；
  2. 那台机器上残留着"引擎活着、CLI 请求服务端已退出"的**孤儿会话**
     ⇒ 用例附着上去必然退 4（BACKEND_UNAVAILABLE）⇒ 9 项红；
  3. 残留断言统计的是**全机** MATLAB 进程，而清理只做在**本 HOME**
     ⇒ 1 项误红（把别人的会话算成自己的残留）。

改动后的口径
------------
  · 真机档用**自己的私有 HOME**（与他人会话隔离，不碰用户的真实状态）；
  · 会话由真机档**自己起、自己停**（不再依赖任何预置会话）；
  · 残留断言**只统计自己创建的会话与进程**——别人的会话/进程**绝不动**；
  · 收尾把自己创建的会话停掉 ⇒ 自己创建的 MATLAB 进程归零。

私有 HOME 的解析顺序（第一个有值的生效）：
  1. `MATLAB_CLI_TEST_REAL_HOME`  —— 测试专用覆盖（最明确）
  2. `MATLAB_CLI_REAL_HOME`       —— 真机档专用覆盖
  3. `MATLAB_CLI_HOME`            —— 调用方显式给的（验收就是这么跑的：
     `MATLAB_CLI_HOME=D:\tmp\mcli-real\home`）
  4. 兜底：D 盘上的私有目录（按用户名隔离）

**注意**：共享 MATLAB 会话是**机器级**的。若机器上还有**别人**的共享会话，
单用户许可会让"再起一台"失败 ⇒ 真机档会**显式报错**（而不是悄悄附着到
别人的会话上）。
"""

import atexit
import os
import shutil
import tempfile
import time

from . import support

#: 真机档开关（与 test_real_matlab.py 等保持一致）
REAL_FLAG = "MATLAB_CLI_REAL_TESTS"

#: 会话启动/停止的等待上限（秒）
_START_TIMEOUT = 300
_STOP_TIMEOUT = 120


def _default_private_home():
    """兜底的私有 HOME：D 盘优先（纪律：不落 C 盘），按用户名隔离。"""
    user = (os.environ.get("USERNAME") or os.environ.get("USER")
            or "default")
    base = None
    if os.path.isdir("D:\\"):
        base = os.path.join("D:\\", "tmp", "matlab-cli-real-home")
    if base is None:
        base = os.path.join(tempfile.gettempdir(), "matlab-cli-real-home")
    return os.path.join(base, user)


def _resolve_home():
    """按优先级解析私有 HOME（第一个有值的生效）。"""
    for var in ("MATLAB_CLI_TEST_REAL_HOME", "MATLAB_CLI_REAL_HOME"):
        value = os.environ.get(var)
        if value:
            return os.path.abspath(value)
    value = os.environ.get("MATLAB_CLI_HOME")
    if value:
        return os.path.abspath(value)
    return os.path.abspath(_default_private_home())


#: 私有 HOME 在**导入时**定下来：测试进程里别的模块会改
#: os.environ["MATLAB_CLI_HOME"]（有的还不还原），动态解析会让"私有 HOME"
#: 中途变成别的目录 ⇒ 隔离失效、真机档会附着到不该碰的会话上。
_HOME = _resolve_home()


def home():
    """真机档专用 HOME（**私有**，与他人会话隔离）。"""
    return _HOME


def env():
    """子进程环境覆盖：把会话状态放到**私有 HOME**。"""
    return {"MATLAB_CLI_HOME": home()}


def run_cli(args, timeout=_START_TIMEOUT, cwd=None):
    """在私有 HOME 里跑一次 CLI。"""
    return support.run_cli(args, timeout=timeout, extra_env=env(), cwd=cwd)


def cli_json(args, timeout=_START_TIMEOUT, cwd=None):
    """在私有 HOME 里跑一次 CLI 并解析信封。返回 (exit_code, payload, proc)。"""
    return support.cli_json(args, timeout=timeout, extra_env=env(), cwd=cwd)


def registered():
    """**我们自己的**会话登记项（只看私有 HOME 的登记表）。

    `session list` 的 `output.sessions` 是**机器级**的共享会话列表
    （含别人的）⇒ 绝不能拿它来清理；`output.registered` 才是本 HOME 的。
    """
    code, payload, _ = cli_json(["session", "list", "--json"], timeout=120)
    if code != 0 or not isinstance(payload, dict):
        return []
    return (payload.get("output") or {}).get("registered") or []


def _pid_alive(pid):
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    from matlab_cli import session as session_mod
    return session_mod.pid_alive(pid)


def matlab_process_count():
    """**全机** MATLAB 进程数（只用于报告；断言不用它——那是别人的口径）。"""
    if not shutil.which("tasklist"):
        return -1
    import subprocess
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq MATLAB.exe", "/NH"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         timeout=60)
    text = out.stdout.decode("utf-8", errors="replace")
    return sum(1 for line in text.splitlines() if "MATLAB.exe" in line)


class RealEnv(object):
    """真机档的私有会话：**自建、自清理、只碰自己的**。"""

    def __init__(self):
        self._session = None
        self._pids = set()

    # ------------------------------------------------------------ 会话
    def _live_our_session(self):
        """我们自己登记的、还活着的会话名（自愈重建后名字会变）。"""
        alive = []
        for it in registered():
            name = it.get("session")
            if not name:
                continue
            if _pid_alive(it.get("matlab_pid")):
                alive.append(name)
        return alive[-1] if alive else None

    def ensure_session(self):
        """确保有一个**属于我们**的会话（幂等）。返回会话名。

        刻意用 `session start --detached`：它**总是新起一台**，绝不会
        复用机器上别人的共享会话 ⇒ 我们的会话一定是我们的。
        """
        alive = self._live_our_session()
        if alive:
            self._session = alive
            return alive
        target = home()
        os.makedirs(target, exist_ok=True)
        code, payload, _ = cli_json(
            ["session", "start", "--detached", "--json"], timeout=_START_TIMEOUT)
        if code != 0 or not payload.get("ok"):
            raise RuntimeError(
                "真机档起不来私有会话（HOME=%s）：%s"
                % (target, (payload.get("error") or {}).get("message")
                   or payload))
        out = payload.get("output") or {}
        self._session = out.get("session")
        pid = out.get("matlab_pid")
        if pid:
            self._pids.add(int(pid))
        return self._session

    def current_session(self):
        """当前**我们的**会话名（自愈重建后会变 ⇒ 每次现查）。"""
        alive = self._live_our_session()
        if alive:
            self._session = alive
            return alive
        names = [it.get("session") for it in registered()
                 if it.get("session")]
        if names:
            self._session = names[-1]
        return self._session

    def own_pids(self):
        """自己创建过的 MATLAB pid 集合（登记过的 + 启动时拿到的）。"""
        pids = set(self._pids)
        for it in registered():
            try:
                pids.add(int(it.get("matlab_pid")))
            except (TypeError, ValueError):
                pass
        return pids

    # ------------------------------------------------------------ 清理
    def stop_ours(self):
        """停掉**我们自己**的会话（按名字逐个停 ⇒ 绝不误杀别人的）。

        :return: 报告 dict
        """
        report = {"stopped": [], "failed": [], "residual_pids": []}
        for entry in registered():
            name = entry.get("session")
            if not name:
                continue
            try:
                code, payload, _ = cli_json(
                    ["session", "stop", "--name", name, "--json"],
                    timeout=_STOP_TIMEOUT)
            except Exception as exc:            # pragma: no cover - 兜底
                report["failed"].append({"session": name, "error": str(exc)})
                continue
            if code == 0:
                report["stopped"].append(name)
            else:
                report["failed"].append({
                    "session": name,
                    "error": (payload.get("error") or {}).get("message"),
                })
        # 等自己的 MATLAB 进程真正退场
        deadline = time.time() + 60
        while time.time() < deadline:
            alive = [p for p in self.own_pids() if _pid_alive(p)]
            if not alive:
                break
            time.sleep(0.5)
        report["residual_pids"] = sorted(
            p for p in self.own_pids() if _pid_alive(p))
        self._session = None
        return report


#: 全局单例（真机档所有模块共用一个会话 ⇒ 不重复起 MATLAB）
ENV = RealEnv()


@atexit.register
def _cleanup_at_exit():
    """进程退出前把**自己创建的**会话收掉 ⇒ 不给机器留残留。"""
    try:
        ENV.stop_ours()
    except Exception:
        pass

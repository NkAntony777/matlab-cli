"""后端基类：统一 execute() 契约与计时。

契约：execute(kind, target, args) -> dict
  kind   = "run" | "script"
  target = run 时是函数名，script 时是 .m 脚本绝对路径
  args   = run 时的参数字典（JSON 对象）
  返回   = {"ok": bool, "value": ..., "console": str} 或
            {"ok": False, "identifier": str, "message": str, "stack": [...]}
"""

import json
import os
import time

from ..errors import CliError

#: 没给 `--timeout` 时，daemon 客户端等**单次执行**的兜底上限（秒）。
#: 为什么不是 engine 后端的"无限"：客户端 socket 必须有个有限超时，否则
#: 请求服务端死掉时客户端会永远挂着（违背"绝不无限期挂"的纪律）。
#: 为什么不是以前的 60 s：同一个 90 s 的调用，`--backend engine` 成功、
#: 默认快路径却报 SESSION_QUEUE_TIMEOUT——两条路径的默认语义必须一致。
#: 1 小时足够覆盖现实里的长计算，又能兜住"服务端死了"的病态。
DEFAULT_EXEC_TIMEOUT_SEC = 3600.0


def kill_tree(proc, wait_sec=15.0):
    """强杀 proc **及其全部后代**，并确认它真的退出。

    只 `proc.kill()` 是不够的：`matlab.exe` / `matlab` 是启动器，真正的
    MATLAB 进程是它的**子进程** —— 超时后只杀启动器会留下一个占着许可、
    还在往临时目录里写的孤儿（runmat 后端早就为此用了 taskkill /T）。

    POSIX 侧要求子进程用 `start_new_session=True` 起（见 `popen_isolated`）；
    这里**先比对进程组**再 killpg，绝不误杀调用方自己所在的组。
    """
    pid = getattr(proc, "pid", None)
    if pid is None:
        return
    if os.name == "nt":
        import subprocess  # 冷路径：只有真要强杀时才用
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=60)
        except Exception:
            pass
    else:
        import signal
        try:
            pgid = os.getpgid(pid)
            if pgid != os.getpgid(0):
                os.killpg(pgid, signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass
    # kill 只是异步的：必须确认进程真的没了，否则调用方紧接着 rmtree 临时
    # 目录时，那个"还没死透"的 MATLAB 仍在往里写。
    try:
        proc.wait(timeout=wait_sec)
    except Exception:
        pass


def popen_isolated(argv, **kwargs):
    """起一个**独立进程组**的子进程（POSIX 侧便于整棵树强杀）。"""
    import subprocess  # 冷路径：只有真跑一次调用才用
    if os.name != "nt":
        kwargs.setdefault("start_new_session", True)
    return subprocess.Popen(argv, **kwargs)



class Backend(object):
    name = "base"

    def __init__(self, matlab_exe=None, driver_dir=None, cap_dir=None,
                 timeout=None, **kwargs):
        # **kwargs 是后端专属参数（如 auto_session / session_alias），
        # 基类不解释，但必须**吞掉**——编排层对所有后端传同一组参数。
        self.options = dict(kwargs)
        self.matlab_exe = matlab_exe
        self.driver_dir = os.path.abspath(driver_dir) if driver_dir else None
        self.cap_dir = os.path.abspath(cap_dir) if cap_dir else None
        self.timeout = timeout
        self.started_at = None
        self.last_duration_ms = None
        self.session_name = None
        self._info = None

    # ---- 生命周期 ----
    def start(self):
        raise NotImplementedError

    def stop(self):
        pass

    def available(self):
        """后端是否可用（不真正启动）。"""
        return False

    def matlab_info(self):
        """MATLAB 环境信息（version/release/license/root）。"""
        if self._info is not None:
            return self._info
        raise NotImplementedError

    # ---- 执行 ----
    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        """执行一次调用。

        :param kind: "run" | "script" | "exec"
        :param target: run 时是函数名；script 时是 .m 脚本绝对路径；
                       exec 时是**含代码的 .m 文件**绝对路径
        :param args: run 时的参数字典（JSON 对象）
        :param cwd: MATLAB 工作目录（绝对路径）；None = 不切换
        :param capture: 是否捕获 MATLAB 基础工作区的变量
        :param timeout: **本次调用**的超时秒数（软/硬语义见各后端文档）；
                        None = 用后端构造时带的 timeout。daemon 服务端靠
                        这个参数把请求里的 --timeout 透传给后端（P0-4）。
        :param nargout: run 时要取几个返回值（由能力声明的 outputs 推导）；
                        None/1 = 只取第 1 个（历史行为）。驱动会把它回显进
                        结果的 ``nargout`` 字段，编排层据此判断驱动是否过旧。
        """
        raise NotImplementedError

    # ---- 内部工具 ----
    def _paths(self):
        """建临时目录，返回 (tmpdir, args_file, out_file)。"""
        import tempfile  # 冷路径：只有真跑一次调用才用
        td = tempfile.mkdtemp(prefix="matlab-cli-")
        return td, os.path.join(td, "args.json"), os.path.join(td, "out.json")

    @staticmethod
    def _write_args(args_file, args):
        with open(args_file, "w", encoding="utf-8") as f:
            json.dump(args if args is not None else {}, f, ensure_ascii=False)

    @staticmethod
    def _read_out(out_file):
        """读驱动产出的结果文件。

        缺失 / 空 ⇒ None（调用方自己判"没产出结果"）。
        内容**存在但读不出来或不是合法 JSON** ⇒ 显式 RUNTIME_ERROR（退 1）：
        那是 MATLAB 侧写到一半就退出/被杀，绝不能退化成 INTERNAL_ERROR（退 5）
        —— 同一个"MATLAB 没把结果写完整"的情形，文件缺失时是 RUNTIME_ERROR，
        半截时也必须是同一个码，否则 Agent 会把一次 MATLAB 崩溃误判成
        "这个 CLI 自己有 bug"。
        """
        try:
            with open(out_file, "r", encoding="utf-8") as f:
                raw = f.read()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise CliError(
                "RUNTIME_ERROR",
                "MATLAB 侧结果文件读不出来：%s（%s）" % (out_file, e),
                detail={"out_file": out_file, "error": str(e)},
                hint="确认临时目录可读、磁盘没满；确认 MATLAB 侧状态后再重试")
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError as e:
            raise CliError(
                "RUNTIME_ERROR",
                "MATLAB 侧结果文件不完整或不是合法 JSON（%s）：%s" % (out_file, e),
                detail={"out_file": out_file, "bytes": len(raw),
                        "tail": raw[-200:]},
                hint="多半是 MATLAB 中途退出或被杀（结果只写了一半）；"
                     "确认 MATLAB 侧状态后再重试")

    def _timed(self, fn):
        t0 = time.perf_counter()
        try:
            return fn()
        finally:
            self.last_duration_ms = round((time.perf_counter() - t0) * 1000, 2)

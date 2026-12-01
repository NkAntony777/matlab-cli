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
import tempfile
import time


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
                timeout=None):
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
        """
        raise NotImplementedError

    # ---- 内部工具 ----
    def _paths(self):
        """建临时目录，返回 (tmpdir, args_file, out_file)。"""
        td = tempfile.mkdtemp(prefix="matlab-cli-")
        return td, os.path.join(td, "args.json"), os.path.join(td, "out.json")

    @staticmethod
    def _write_args(args_file, args):
        with open(args_file, "w", encoding="utf-8") as f:
            json.dump(args if args is not None else {}, f, ensure_ascii=False)

    @staticmethod
    def _read_out(out_file):
        if not os.path.exists(out_file):
            return None
        with open(out_file, "r", encoding="utf-8") as f:
            raw = f.read()
        if not raw.strip():
            return None
        return json.loads(raw)

    def _timed(self, fn):
        t0 = time.perf_counter()
        try:
            return fn()
        finally:
            self.last_duration_ms = round((time.perf_counter() - t0) * 1000, 2)

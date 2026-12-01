"""-batch 后端（退路 / 对照组）。

实测要点：
  - matlab -batch 的冷启动中位 **13.0–14.9 s**（本机实测 n=3），每次调用都要付一次
  - 出错时 matlab.exe 退出码 = 1（官方 -batch 文档：成功 0 / 失败非 0）
  - **双引号会被 Windows 命令行解析器吃掉**：-batch disp("X") 实际变成
    disp(X)，报"函数或变量 X 无法识别"；必须用单引号
  - stdout/stderr 是系统 ACP（GBK）字节，不能按 UTF-8 解
  - -logfile 只是"复制一份输出到文件"，不会把 stdout 变成空
"""

import os
import shutil
import subprocess
import time

from .base import Backend
from ..errors import CliError
from ..encoding import decode_native


def mq(s):
    """MATLAB 单引号字符串转义（单引号写两遍）。

    只用单引号，因为 Windows 命令行会剥掉双引号。
    """
    return str(s).replace("'", "''")


class BatchBackend(Backend):
    name = "batch"

    def available(self):
        return bool(self.matlab_exe) and os.path.exists(self.matlab_exe)

    def _exe(self):
        exe = self.matlab_exe or shutil.which("matlab")
        if not exe:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "找不到 matlab.exe",
                hint="把 MATLAB 的 bin 目录加进 PATH，或用 --matlab <path> 指定",
            )
        return exe

    def _batch_cmd(self, extra):
        cmd = ""
        if self.driver_dir:
            cmd += "addpath('%s');" % mq(self.driver_dir)
        if self.cap_dir:
            cmd += "addpath('%s');" % mq(self.cap_dir)
        return cmd + extra

    def matlab_info(self):
        if self._info is not None:
            return self._info
        exe = self._exe()
        td, _args, _out = self._paths()
        info_file = os.path.join(td, "info.json")
        try:
            cmd = self._batch_cmd("mc_doctor('%s')" % mq(info_file))
            proc = subprocess.run([exe, "-batch", cmd], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=self.timeout)
            info = self._read_out(info_file) or {}
            if not info:
                info = {"error": decode_native(proc.stderr)[:800], "exit_code": proc.returncode}
            self._info = info
            return info
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None):
        eff_timeout = self.timeout if timeout is None else timeout
        exe = self._exe()
        td, args_file, out_file = self._paths()
        info_file = os.path.join(td, "info.json")
        try:
            self._write_args(args_file, args)
            cmd = self._batch_cmd("mc_doctor('%s');" % mq(info_file))
            if kind == "run":
                cmd += "mc_run('%s','%s','%s','%s',%d)" % (
                    mq(target), mq(args_file), mq(out_file), mq(cwd or ""),
                    1 if capture else 0)
            elif kind == "exec":
                set_file = os.path.join(td, "set.json")
                self._write_args(set_file, args if args else {})
                cmd += "mc_exec('%s','%s','%s','%s',%d)" % (
                    mq(target), mq(out_file), mq(cwd or ""), mq(set_file),
                    1 if capture else 0)
            else:
                cmd += "mc_script('%s','%s','%s',%d)" % (
                    mq(target), mq(out_file), mq(cwd or ""),
                    1 if capture else 0)
            t0 = time.perf_counter()
            try:
                proc = subprocess.run(
                    [exe, "-batch", cmd],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=eff_timeout,
                )
            except subprocess.TimeoutExpired:
                raise CliError(
                    "TIMEOUT",
                    "matlab -batch 执行超时（%s 秒）" % eff_timeout,
                    detail={"target": target},
                )
            self.last_duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            info = self._read_out(info_file)
            if info and info.get("ok"):
                self._info = info
            out = self._read_out(out_file)
            if out is not None:
                out["_exit_code"] = proc.returncode
                return out
            stderr = decode_native(proc.stderr)
            raise CliError(
                "RUNTIME_ERROR",
                "MATLAB 未产出结果（退出码 %s）" % proc.returncode,
                detail={"stderr": stderr[:2000], "stdout": decode_native(proc.stdout)[:800]},
            )
        finally:
            shutil.rmtree(td, ignore_errors=True)

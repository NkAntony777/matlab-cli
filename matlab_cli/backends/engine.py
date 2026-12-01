"""Engine API for Python 后端（主后端）。

实测要点（R2026b / Windows / ACP=936）：
  - start_matlab() 冷启动 5.4~8.9 s；matlab -batch 冷启动中位 13.0–14.9 s（n=3）
  - 进程内热调用中位 1.452 ms；走完整协议（引擎 + UTF-8 文件 + JSON 往返）6.088 ms
  - eng.eval 只接受表达式（赋值语句报 "'=' 运算符的使用不正确"）；一律用 feval
  - eng.feval(..., nargout=0) 才能调用无返回值的 .m 函数
  - **attach 得到的引擎同样被注册进 matlab.engine._engines**，atexit 会对它调 exit()；
    本后端主动摘除，避免误杀别人持有的共享会话
  - 附着模式下我们**不拥有** MATLAB 进程，stop() 绝不能杀它
"""

import json
import os
import shutil
import tempfile
import time

from .base import Backend
from ..errors import CliError


def _cap_fingerprint(session_mod, cap_dir):
    """能力目录指纹：**当前工作目录**用浅扫（与 discovery 的规则一致）。

    "当前工作目录"常常是一个上层工作区（几十个子项目、.git、node_modules…），
    递归走一遍要 ~3.7 s；而这条指纹**每个请求**都要算一遍
    ⇒ 实测快路径被拖成 3.6 s/次。浅扫只损失"深层子目录里的新文件"，
    而 MATLAB 的能力本来就只在当前层与 +包目录里（discovery 同样只浅扫它）。
    """
    if not cap_dir:
        return None
    try:
        shallow = os.path.abspath(cap_dir) == os.path.abspath(os.getcwd())
    except OSError:
        shallow = False
    return session_mod.cap_listing_fingerprint(cap_dir, shallow=shallow)


def probe_toolboxes_via_engine(eng):
    """探测已装产品/工具箱与许可可用性（MATLAB 侧 mc_toolboxes.m）。

    返回 {"toolboxes": [...], "probe_warnings": [...]}；
    每个 toolboxes 元素至少含 name/version/release/license_feature/
    license_available，许可未能确认时带 license_note 说明原因。

    探测失败抛 RuntimeError —— 调用方必须显式标注"探测不可用"，
    **绝不**静默返回空数组（P1-1：恒空数组正是病灶）。
    """
    td = tempfile.mkdtemp(prefix="matlab-cli-tb-")
    try:
        out_file = os.path.join(td, "toolboxes.json")
        eng.feval("mc_toolboxes", out_file, nargout=0)
        if not os.path.exists(out_file):
            raise RuntimeError("MATLAB 侧未产出工具箱探测结果文件")
        with open(out_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not raw.get("ok"):
            raise RuntimeError("MATLAB 侧工具箱探测失败：%s: %s"
                               % (raw.get("identifier") or "?",
                                  raw.get("message") or "?"))
        return {"toolboxes": raw.get("toolboxes") or [],
                "probe_warnings": raw.get("probe_warnings") or []}
    finally:
        shutil.rmtree(td, ignore_errors=True)


class EngineBackend(Backend):
    name = "engine"

    def __init__(self, *args, **kwargs):
        # 这些是**引擎专属**参数，必须在 super() 之前取走
        # （基类 Backend 不认识它们）
        self.auto_session = kwargs.pop("auto_session", True)
        self.session_alias = kwargs.pop("session_alias", None) or "default"
        self.idle_timeout = kwargs.pop("idle_timeout", None)
        self.max_sessions = kwargs.pop("max_sessions", None)
        super(EngineBackend, self).__init__(*args, **kwargs)
        self._engmod = None
        self.eng = None
        self.cold_start_sec = None
        self.matlab_pid = None
        self._own_pids = set()
        self.attached = False
        self.attached_session = None
        # bench 这类要"真冷启动"的调用方把它关掉：宁可自己起，也不要附着
        self.allow_attach = True
        # **免预热**：没有共享会话时自动起一个（而不是让用户先手动准备）
        self.auto_session_how = None
        self.auto_session_error = None
        self.attach_sec = None
        self.call_sec = None

    def available(self):
        try:
            import matlab.engine  # noqa: F401
        except Exception:
            return False
        return True

    # ------------------------------------------------------------------
    def _detach_from_atexit(self):
        """把本引擎从 matlab.engine._engines 摘掉。

        实测依据：官方 `matlab.engine` 包里 launch 与 attach 两条路径都会
        `_engines.append(weakref.ref(eng))`，而 `matlab/engine/__init__.py` 的 atexit 钩子
        会对列表里每个引擎调 exit()。对**附着**来的引擎调 exit() 存在误杀
        共享会话的风险，所以这里主动摘除。
        """
        try:
            import matlab.engine as engmod
            engmod._engines[:] = [r for r in engmod._engines if r() is not self.eng]
        except Exception:
            pass

    def start(self):
        if self.eng is not None:
            return self.eng
        try:
            import matlab.engine as engmod
        except Exception as e:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "matlabengine 未安装或不可导入：%s" % e,
                hint="pip install matlabengine（需要本机已装 MATLAB 并有许可）",
            )
        self._engmod = engmod
        from .. import session as session_mod
        before = session_mod.matlab_pids()
        t0 = time.perf_counter()
        try:
            if self.session_name:
                self.eng = engmod.connect_matlab(self.session_name)
                self.attached = True
                self.attached_session = self.session_name
            else:
                names = list(engmod.find_matlab())
                if names:
                    # 孤儿会话（holder 死了、MATLAB 还活着）连上去会报
                    # "Unknown exception" ⇒ 先自愈回收，再重新枚举。
                    try:
                        from .. import session as session_mod
                        if session_mod.is_orphan(names[0]):
                            session_mod.heal()
                            names = list(engmod.find_matlab())
                    except Exception:
                        pass
                if not names and self.auto_session and self.allow_attach:
                    # **免预热**：第一次调用就自动拉起常驻会话（幂等 + 并发安全）
                    try:
                        from .. import session as session_mod
                        name, how = session_mod.ensure_session(
                            alias=self.session_alias,
                            idle_timeout_sec=session_mod.DEFAULT_IDLE_TIMEOUT_SEC
                            if not self.idle_timeout else self.idle_timeout,
                            max_sessions=self.max_sessions)
                        self.auto_session_how = how
                        names = [name]
                    except Exception as e:
                        # 起不来 -> 记下原因，继续走"自起引擎"（降级但**如实标注**）
                        self.auto_session_error = str(e)
                if names and self.allow_attach:
                    # 自动附着到已存在的共享会话 —— Agent 路径的关键：
                    # 有会话就绝不新起 MATLAB。
                    self.eng = engmod.connect_matlab(names[0])
                    self.attached = True
                    self.attached_session = names[0]
                else:
                    self.eng = engmod.start_matlab()
                    self.attached = False
                    self.attached_session = None
        except Exception as e:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "无法启动/连接 MATLAB 引擎：%s" % e,
                hint="确认 matlab.exe 在 PATH、许可可用、且没有其它 MATLAB 实例占用单用户许可",
            )
        self.cold_start_sec = round(time.perf_counter() - t0, 3)
        self.attach_sec = self.cold_start_sec
        self.started_at = time.time()
        if not self.attached:
            # 附着到**本 CLI 起的**会话时，路径已由 holder 加好（省 2 次 feval）；
            # 附着到别人的会话时仍要自己加。
            for p in (self.driver_dir, self.cap_dir):
                if p and os.path.isdir(p):
                    try:
                        self.eng.addpath(p)
                    except Exception:
                        pass
        try:
            self.matlab_pid = int(self.eng.feval("feature", "getpid", nargout=1))
        except Exception:
            self.matlab_pid = None
        # **常驻会话会缓存 MATLAB 函数定义**：驱动 .m 改过之后必须清缓存，
        # 否则会话里跑的还是旧定义（实测踩过：新增的 mc_exec 找不到）。
        self._refresh_matlab_cache()
        if self.attached:
            # 共享会话不是我们启动的：不登记为自有进程
            self._own_pids = set()
            self._detach_from_atexit()
        else:
            if self.matlab_pid is None:
                new_pids = session_mod.matlab_pids() - before
                self.matlab_pid = sorted(new_pids)[0] if len(new_pids) == 1 else None
            self._own_pids = session_mod.matlab_pids() - before
        return self.eng

    def ensure_path(self, extra_dir=None):
        """把目录加进 MATLAB 路径（必要时 rehash）。

        **必须从 Python 侧调用**：在正在执行的 .m 函数里调 rehash 会让
        MATLAB 清掉**当前函数自身**的缓存（实测会把引擎打到 "Unknown exception"）。
        """
        from .. import session as session_mod
        dirs = []
        for d in (self.driver_dir, self.cap_dir, extra_dir):
            if d and os.path.isdir(d) and d not in dirs:
                dirs.append(d)
        if not dirs:
            return
        for d in dirs:
            try:
                self.eng.addpath(d)
            except Exception:
                pass
        # 新加的 +包目录：显式 addpath 之后还要 rehash 一次 MATLAB 才会认
        try:
            self.eng.feval("eval", "rehash", nargout=0)
        except Exception:
            pass
        try:
            session_mod.set_cap_fingerprint(
                self.attached_session if self.attached else None,
                _cap_fingerprint(session_mod, self.cap_dir))
        except Exception:
            pass

    def _refresh_matlab_cache(self):
        """目录变了就让 MATLAB 重新扫描（必要时清函数缓存）。

        · **驱动 .m 的内容变了** -> clear functions（MATLAB 缓存着旧定义）
        · **能力目录的结构变了**（新增文件 / 新增 +包目录）-> rehash
          （否则 MATLAB 看不见新加的包函数：实测报"未定义函数 'demo.demo_util'"）
        """
        from .. import session as session_mod
        if not self.driver_dir:
            return
        fp = session_mod.driver_fingerprint(self.driver_dir)
        cap_fp = _cap_fingerprint(session_mod, self.cap_dir)
        if not fp:
            return
        name = self.attached_session if self.attached else None
        cached = session_mod.cached_driver_fingerprint(name)
        cap_cached = session_mod.cached_cap_fingerprint(name)
        if cached == fp and cap_cached == cap_fp:
            return
        if cached != fp:
            try:
                # clear / rehash 都是**命令**不是函数：必须走 eval，
                # 而且必须 nargout=0（命令没有返回值，nargout=1 会报
                # "输出参量太多"——踩过：rehash 因此静默失效，
                # 新加的 +包目录就一直"未定义函数"）
                self.eng.feval("eval", "clear functions", nargout=0)
            except Exception:
                pass
        try:
            self.eng.feval("eval", "rehash", nargout=0)
        except Exception:
            pass
        try:
            session_mod.set_driver_fingerprint(name, fp)
            session_mod.set_cap_fingerprint(name, cap_fp)
        except Exception:
            pass

    def stop(self):
        """收尾。

        - 附着模式：只断开，**不** exit（exit 会把共享会话带走），**不**杀进程
        - 自有模式：显式 exit + 等 pid 消失 + 兜底强杀
          （实测：只靠 atexit 的 eng.exit()，宿主进程退出后 MATLAB.exe
           （-layeredTransport）仍会残留并占住单用户许可）
        """
        from .. import session as session_mod
        if self.attached:
            self._detach_from_atexit()
            self.eng = None
            return
        eng = self.eng
        pids = list(getattr(self, "_own_pids", []) or [])
        if self.matlab_pid and self.matlab_pid not in pids:
            pids.append(self.matlab_pid)
        self.eng = None
        if eng is not None:
            try:
                eng.exit()
            except Exception:
                pass
        for pid in pids:
            if not session_mod.pid_alive(pid):
                continue
            if not session_mod.wait_gone(pid, timeout=15.0):
                session_mod.kill_pid(pid)
                session_mod.wait_gone(pid, timeout=5.0)

    def matlab_info(self):
        if self._info is not None:
            return self._info
        self.start()
        if self.attached:
            # 附着路径：版本/许可等信息取**会话登记时的缓存**，
            # 省掉每次 attach 的 5 次 feval 往返（权威实时口径见 doctor）。
            # 缓存里**没有** toolboxes ⇒ 旧版会话登记时没探测工具箱：
            # 现场补探一次，绝不拿缺字段的缓存冒充"没有工具箱"（P1-1）。
            from .. import session as session_mod
            cached = session_mod.cached_matlab_info(self.attached_session)
            if cached and "toolboxes" in cached:
                self._info = cached
                return self._info
        info = {}
        try:
            info["version"] = str(self.eng.feval("version", nargout=1))
            info["release"] = str(self.eng.feval("version", "-release", nargout=1))
            info["license_matlab"] = float(self.eng.feval("license", "test", "MATLAB", nargout=1))
            info["root"] = str(self.eng.feval("matlabroot", nargout=1))
            info["computer"] = str(self.eng.feval("computer", nargout=1))
        except Exception as e:
            info["error"] = str(e)
        try:
            tb = self._probe_toolboxes()
            info["toolboxes"] = tb["toolboxes"]
            if tb.get("probe_warnings"):
                info["toolbox_probe_warnings"] = tb["probe_warnings"]
        except Exception as e:
            # 探测失败：显式留痕、**不设** toolboxes（空数组正是 P1-1 病灶）
            info["toolboxes_error"] = "工具箱/许可探测失败：%s" % e
        self._info = info
        return info

    def _probe_toolboxes(self):
        """探测已装工具箱与许可可用性（MATLAB 侧 mc_toolboxes.m）。"""
        return probe_toolboxes_via_engine(self.eng)

    def _feval(self, fn, *args, **kw):
        """调用 MATLAB 函数；有 timeout 时走异步 future 以便软超时。

        timeout 可显式传值 = **本次调用**覆盖构造时口径
        （daemon 请求里带来的 `--timeout`，P0-4）；None = 用 self.timeout。
        """
        timeout = kw.pop("timeout", None)
        if timeout is None:
            timeout = self.timeout
        if not timeout:
            return self.eng.feval(fn, *args, nargout=0)
        try:
            fut = self.eng.feval(fn, *args, nargout=0, background=True)
        except TypeError:
            return self.eng.feval(fn, *args, nargout=0)
        deadline = time.time() + float(timeout)
        while True:
            try:
                if fut.done():
                    fut.result()
                    return None
            except Exception:
                return None
            if time.time() > deadline:
                try:
                    fut.cancel()
                except Exception:
                    pass
                raise CliError(
                    "TIMEOUT",
                    "MATLAB 调用超时（%s 秒）。注意：引擎无法中断已在执行的 MATLAB 计算，"
                    "该次调用可能仍会在 MATLAB 侧跑完。" % timeout,
                    detail={"target": fn},
                )
            time.sleep(0.02)

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None):
        # per-call 覆盖：daemon 服务端把请求里的 timeout 透传进来（P0-4）
        eff_timeout = self.timeout if timeout is None else timeout
        self.start()
        # 首次调用前做一次路径/缓存刷新（常驻会话里改了 .m 或加了 +包目录时，
        # MATLAB 必须 rehash 才看得见；这里放在**调用前**最保险）
        if not getattr(self, "_cache_refreshed", False):
            self._cache_refreshed = True
            try:
                self._refresh_matlab_cache()
            except Exception:
                pass
        td, args_file, out_file = self._paths()
        t_call = time.perf_counter()
        try:
            self._write_args(args_file, args)
            if kind == "run":
                self._feval("mc_run", target, args_file, out_file, cwd or "",
                           1 if capture else 0, timeout=eff_timeout)
            elif kind == "exec":
                set_file = os.path.join(td, "set.json")
                self._write_args(set_file, args if args else {})
                self._feval("mc_exec", target, out_file, cwd or "", set_file,
                           1 if capture else 0, timeout=eff_timeout)
            else:
                self._feval("mc_script", target, out_file, cwd or "",
                           1 if capture else 0, timeout=eff_timeout)
            self.call_sec = round(time.perf_counter() - t_call, 4)
            out = self._read_out(out_file)
            if out is None:
                raise CliError(
                    "RUNTIME_ERROR",
                    "MATLAB 侧没有产出结果文件（驱动未执行或路径不可写）",
                    detail={"target": target, "tmpdir": td},
                )
            return out
        except CliError:
            raise
        except Exception as e:
            raise CliError(
                "RUNTIME_ERROR",
                "MATLAB 调用失败：%s" % e,
                detail={"target": target, "exception": type(e).__name__},
            )
        finally:
            shutil.rmtree(td, ignore_errors=True)

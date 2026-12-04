"""进程资源统计（内存 / 线程 / 存活）——跨平台的最小实现。

只依赖标准库（Windows 用 ctypes + psapi/kernel32），不引第三方库。
用途：
    · doctor / bench 报告**常驻 MATLAB 会话**占了多少内存、多少线程；
    · 测量工具给出**大数据量路径**的内存峰值；
    · `pid_alive()`：会话登记表的自愈/排队锁/空闲回收都要"这个 pid 还在吗"。
      以前走 `tasklist` 子进程，**每次 ~150 ms**（heal() 一次要调 4 次以上、
      还在持有登记表锁的时候调）；现在 Windows 用 OpenProcess（微秒级），
      POSIX 用 `os.kill(pid, 0)`（以前的 tasklist 路径在 POSIX 上恒返回 False）。
"""

import ctypes
import os
import sys

try:
    from ctypes import wintypes
except ImportError:  # pragma: no cover - 非 Windows
    wintypes = None

_PSAPI = None
_KERNEL32 = None
if sys.platform == "win32":
    try:
        _PSAPI = ctypes.WinDLL("psapi")
        _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # 句柄是指针宽度：不声明 restype 的话 ctypes 默认按 32 位 int 截断
        _KERNEL32.OpenProcess.restype = ctypes.c_void_p
        _KERNEL32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                          ctypes.c_uint32]
        _KERNEL32.CloseHandle.argtypes = [ctypes.c_void_p]
        _KERNEL32.CloseHandle.restype = ctypes.c_int
        _KERNEL32.GetExitCodeProcess.argtypes = [ctypes.c_void_p,
                                                 ctypes.POINTER(ctypes.c_uint32)]
        _KERNEL32.GetExitCodeProcess.restype = ctypes.c_int
    except OSError:  # pragma: no cover
        _PSAPI = None

#: OpenProcess 权限：只查询有限信息（内存计数 / 退出码），够用且对受保护进程也能开
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
#: GetExitCodeProcess 对**仍在运行**的进程返回的这个值（STILL_ACTIVE）
_STATUS_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def _posix_proc_state(pid):
    """Linux 的 /proc 状态；不可用时返回 None（macOS/BSD 走信号 0）。"""
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="ascii") as f:
            raw = f.read()
        end = raw.rfind(")")
        return raw[end + 2] if end >= 0 and len(raw) > end + 2 else None
    except (OSError, UnicodeError, IndexError):
        return None


def _pid_alive_posix(pid):
    """POSIX：信号 0 不做任何事，只做权限/存在性检查。"""
    if _posix_proc_state(pid) == "Z":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # 存在，只是属于别的用户
    except (OSError, OverflowError, ValueError):
        return False
    return True


def pid_alive(pid):
    """进程 ``pid`` 是否还活着。

    判定偏**保守**（拿不准 ⇒ 当它活着）：调用方都是"要不要杀/要不要破锁"，
    误判成死了会杀错进程，误判成活着只是多等一会儿。

    Windows：``OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)`` +
    ``GetExitCodeProcess``（微秒级，不起子进程）。打不开且错误是
    ACCESS_DENIED ⇒ 进程存在只是没权限 ⇒ 活着；INVALID_PARAMETER ⇒ 不存在。
    POSIX：``os.kill(pid, 0)``。

    ⚠️ ``None`` / 0 / 非整数**不是**"已死"，而是"**未知**"——本函数为保持
    调用方语义简单仍返回 False，但**要不要杀**的判断必须走 `pid_state()`
    的三态，否则会把"没登记上 pid"当成"进程已死"而误杀（见 session.heal）。
    """
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name != "nt" or _KERNEL32 is None:
        return _pid_alive_posix(pid)
    handle = _KERNEL32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_uint32()
        if not _KERNEL32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True      # 查不到退出码：保守当活着
        return code.value == _STATUS_STILL_ACTIVE
    finally:
        _KERNEL32.CloseHandle(handle)


def pid_state(pid):
    """三态存活判定：``True`` 活着 / ``False`` 确实已死 / ``None`` **未知**。

    "未知"包含：没登记上（``None``）、不是整数、pid ≤ 0。这些**绝不能**当成
    "已死"——``heal()`` 靠它决定要不要杀进程，把未知当已死会杀掉一个健康的
    holder（实测：拿不到 ``feature('getpid')`` 时 matlab_pid 登记成 None）。
    """
    if not pid:
        return None
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    return bool(pid_alive(pid))


def pid_image(pid):
    """进程的可执行文件名（用于**杀之前**核对这个 pid 还是不是原来那个程序）。

    pid 会被操作系统回收复用：登记表里记的 ``matlab_pid`` 若是几分钟前的，
    现在那个号可能已经属于一个毫不相干的进程。强杀之前核对镜像名，是这里
    能做的最便宜的"防误杀"。

    :return: 镜像名（大小写不保证）；拿不到时返回 ``None``（调用方自行决定
             是保守放弃还是照杀——`session.kill_pid` 选择**放弃**）。
    """
    import subprocess
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid, "/NH", "/FO", "CSV"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            for line in out.stdout.decode("utf-8", errors="replace").splitlines():
                if '"' not in line:
                    continue
                parts = line.split('","')
                if len(parts) > 1 and parts[1].strip().strip('"') == str(pid):
                    return parts[0].strip().strip('"')
            return None
        try:
            with open("/proc/%d/comm" % pid, "r", encoding="utf-8") as f:
                name = f.read().strip()
            if name:
                return name
        except OSError:
            pass
        out = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=30)
        name = out.stdout.decode("utf-8", errors="replace").strip()
        return name or None
    except Exception:
        return None


def _open_process(pid):
    """打开一个进程的句柄（只查内存用）。返回 None 表示失败。"""
    if _PSAPI is None:
        return None
    handle = _KERNEL32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    return handle


class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def process_stats(pid):
    """取进程的内存与线程统计。

    :return: {"pid", "rss_mb", "peak_rss_mb", "private_mb", "threads"}；
             取不到时各值为 None（**不猜**）。
    """
    out = {"pid": int(pid), "rss_mb": None, "peak_rss_mb": None,
           "private_mb": None, "threads": None}
    if _PSAPI is None:
        return out
    handle = _open_process(pid)
    if not handle:
        return out
    try:
        counters = _PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        if _PSAPI.GetProcessMemoryInfo(handle, ctypes.byref(counters),
                                       ctypes.sizeof(counters)):
            out["rss_mb"] = round(counters.WorkingSetSize / (1024.0 * 1024.0), 1)
            out["peak_rss_mb"] = round(
                counters.PeakWorkingSetSize / (1024.0 * 1024.0), 1)
            out["private_mb"] = round(
                counters.PrivateUsage / (1024.0 * 1024.0), 1)
    except Exception:
        pass
    finally:
        try:
            _KERNEL32.CloseHandle(handle)
        except Exception:
            pass
    out["threads"] = thread_count(pid)
    return out


class _THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ThreadID", ctypes.c_uint32),
        ("th32OwnerProcessID", ctypes.c_uint32),
        ("tpBasePri", ctypes.c_long),
        ("tpDeltaPri", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
    ]


if _KERNEL32 is not None:
    # 快照句柄也是指针宽度：不声明 restype 时按 32 位 int 截断，
    # 与 INVALID_HANDLE_VALUE（全 1 的指针）永远比不相等 ⇒ 失败被当成成功。
    _KERNEL32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    _KERNEL32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    for _fn in ("Thread32First", "Thread32Next"):
        getattr(_KERNEL32, _fn).argtypes = [ctypes.c_void_p,
                                            ctypes.POINTER(_THREADENTRY32)]
        getattr(_KERNEL32, _fn).restype = ctypes.c_int


def thread_count(pid):
    """取进程的线程数（Toolhelp 快照；**不起子进程**，不占几百毫秒）。"""
    if _KERNEL32 is None:
        return None
    TH32CS_SNAPTHREAD = 0x00000004
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    try:
        snap = _KERNEL32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return None
        count = 0
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        try:
            if _KERNEL32.Thread32First(snap, ctypes.byref(entry)):
                while True:
                    if entry.th32OwnerProcessID == int(pid):
                        count += 1
                    if not _KERNEL32.Thread32Next(snap, ctypes.byref(entry)):
                        break
        finally:
            _KERNEL32.CloseHandle(snap)
        return count
    except Exception:
        return None


def process_stats_handle(handle):
    """用**已有句柄**取内存统计（子进程刚跑完、句柄还在时用）。"""
    out = {"rss_mb": None, "peak_rss_mb": None, "private_mb": None}
    if _PSAPI is None or not handle:
        return out
    try:
        counters = _PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(counters)
        if _PSAPI.GetProcessMemoryInfo(handle, ctypes.byref(counters),
                                       ctypes.sizeof(counters)):
            out["rss_mb"] = round(counters.WorkingSetSize / (1024.0 * 1024.0), 1)
            out["peak_rss_mb"] = round(
                counters.PeakWorkingSetSize / (1024.0 * 1024.0), 1)
            out["private_mb"] = round(
                counters.PrivateUsage / (1024.0 * 1024.0), 1)
    except Exception:
        pass
    return out


def self_stats():
    """当前进程的资源统计。"""
    return process_stats(os.getpid())

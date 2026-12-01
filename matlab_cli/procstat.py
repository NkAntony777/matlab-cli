"""进程资源统计（内存 / 线程）——跨平台的最小实现。

只依赖 ctypes（Windows 用 psapi），不引第三方库。
用途：
    · doctor / bench 报告**常驻 MATLAB 会话**占了多少内存、多少线程；
    · 测量工具给出**大数据量路径**的内存峰值。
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
    except OSError:  # pragma: no cover
        _PSAPI = None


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


def _open_process(pid):
    """打开一个进程的句柄（只查内存用）。返回 None 表示失败。"""
    if _PSAPI is None:
        return None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = _KERNEL32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    return handle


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

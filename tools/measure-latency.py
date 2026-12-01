"""性能测量 + **可执行**的回归护栏。

维度（对应"性能要覆盖完全"里可在本机实测的部分）：
    ① 端到端墙钟：冷路径 / 快路径，**中位数 + p95**（nearest-rank）
    ② 启动与就绪：解释器启动、import matlab.engine、首次调用（含自动起会话）
    ③ 传输与 attach 拆解：daemon socket vs 官方引擎握手
    ④ 资源占用：常驻会话 RSS/Private/线程、CLI 自身、空闲回收阈值
    ⑤ **大数据量路径**：1e4 / 1e5 / 1e6 元素的耗时、内存峰值、复制次数、
       哪条通道最快、规模上限与超限策略
    ⑥ 稳定性：连跑 N 次的失败率、超时率、崩溃自愈耗时、残留进程数

用法：
    python tools/measure-latency.py                 # 全量测量
    python tools/measure-latency.py --json out.json # 机器可读
    python tools/measure-latency.py --quick         # 快子集（测试用）
    python tools/measure-latency.py --check         # **回归护栏**：超标即非零退出
    python tools/measure-latency.py --keep-session  # 不回收自己起的会话
    python tools/measure-latency.py --json out.json --write-baseline
                                                  # 干净机上重测并**落新基线**
    python tools/measure-latency.py --check --baseline <副本路径>
                                                  # 对照**基线副本**判定
                                                  # （护栏测试用：改副本 ⇒
                                                  #   仓库里的基线文件零改动）

护栏基线：tools/perf-baseline.json（`--baseline <路径>` 可改用别的基线文件）。

**护栏口径（2026-11-30 P1 重定，替代只押 p95 的旧口径）**：
    ① 测量前**预热**（一次不计样本的快路径调用）——`session stop` 后第一次
       调用要付约 8 s 冷启动税，改前这个样本把 n=10 的 nearest-rank p95
       （**等于最大值**）顶到 8000+ ms，直接假红；
    ② 快路径样本量 **n=20**（稳定性连跑本就是 20）——p95 不再等于最大值，
       单个负载尖峰顶不穿门禁；
    ③ **硬门禁看全部成功样本中位数**（超过基线 ×1.2 / ×1.3 一律红 ⇒
       劣化必被抓住）；p95 只是**参考红线**（基线 ×1.5，富余吸收尾部抖动）；
    ④ 测不出来的项（n=0 / 预热失败 / 未解释的样本调用失败）**显式红**，
       绝不静默跳过——改前 1e5 测不出时基线为 null 就被悄悄放过了。
    ⑤ **大数据各规模口径统一**（P2-1）：每一项都是「中位数硬门禁 +
       p95 参考红线」（基线文件逐项带 gate 说明）；测到样本但基线缺该项
       也**显式红**——那等于该规模没人守，不许静默跳过。
    ⑥ **崩溃/自愈可判定**：稳定会话身份变化本身即重启事件；无身份变化的
       “慢 + 恢复证据”记疑似重启，异常慢而无证据记未解释慢样本。成功样本
       均只剔除出 p95，中位硬门禁仍看全部成功样本，原始 stats 保留。
"""

import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

BASELINE_PATH = os.path.join(HERE, "perf-baseline.json")
CAP_DIR = os.path.join(ROOT, "mfunctions")
PYTHON = sys.executable


def percentile(xs, p):
    """nearest-rank 分位数（p ∈ (0,1]）。"""
    if not xs:
        return None
    s = sorted(xs)
    k = max(1, int(math.ceil(p * len(s))))
    return round(s[k - 1], 2)


def stats(xs, unit="ms"):
    if not xs:
        return {"n": 0}
    s = sorted(xs)
    return {
        "n": len(xs),
        "unit": unit,
        "median": round(statistics.median(xs), 2),
        "p95": percentile(xs, 0.95),
        "min": round(s[0], 2),
        "max": round(s[-1], 2),
        "mean": round(statistics.fmean(xs), 2),
    }


def _env(extra=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def _subprocess_time(code, n=5, cwd=ROOT):
    xs = []
    for _ in range(n):
        t0 = time.perf_counter()
        subprocess.run([PYTHON, "-c", code], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, cwd=cwd, env=_env())
        xs.append((time.perf_counter() - t0) * 1000)
    return xs


#: 本次测量**自己起的**会话（收尾时全部回收，别给用户留垃圾）
_STARTED_SESSIONS = []


def _measurement_error(stage, session, exc, explanation):
    """把任意阶段异常转成可 JSON 化、可审计的测量错误。"""
    detail = getattr(exc, "detail", None)
    holder_tail = ""
    if isinstance(detail, dict):
        holder_tail = _decode_text(detail.get("holder_log_tail"))
    if not holder_tail:
        try:
            from matlab_cli import session as session_mod
            get_tail = getattr(session_mod, "holder_log_tail", None)
            if callable(get_tail):
                holder_tail = _decode_text(get_tail())
        except Exception:
            holder_tail = ""
    return {
        "stage": stage,
        "session": session,
        "error": {
            "code": getattr(exc, "code", None) or "INTERNAL_ERROR",
            "message": (getattr(exc, "message", None) or str(exc)
                        or exc.__class__.__name__),
        },
        "holder_log_tail": holder_tail[-4000:],
        "explanation": explanation,
    }


def ensure_session():
    """确保有共享会话。返回 (会话名, 是否是本次起的)。"""
    from matlab_cli import session as session_mod
    names = session_mod.find_shared_sessions()
    if names:
        return names[0], False
    name, _how = session_mod.ensure_session()
    if name not in _STARTED_SESSIONS:
        _STARTED_SESSIONS.append(name)
    return name, True


#: fresh_session 只接受显式私有 HOME；旧会话退场最长等待 120 秒，每 0.2 秒复核。
FRESH_SESSION_TIMEOUT_SEC = 120.0
FRESH_SESSION_POLL_INTERVAL_SEC = 0.2


def _shared_sessions_strict():
    """直接查询共享 MATLAB；引擎异常不能伪装成“没有会话”。"""
    from matlab_cli.errors import CliError
    try:
        import matlab.engine as engmod
        return list(engmod.find_matlab())
    except Exception as exc:
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "读取共享 MATLAB 会话失败：%s" % (str(exc) or exc.__class__.__name__),
            detail={"error": str(exc) or exc.__class__.__name__}) from exc


def _fresh_session_status(session_mod, known_pids):
    """读取当前 HOME 的登记表、共享列表，并复核已知 MATLAB/holder PID。"""
    entries = [it for it in session_mod.list_registered() if isinstance(it, dict)]
    shared = sorted(set(_shared_sessions_strict()))
    pids = set(known_pids)
    for entry in entries:
        for key in ("matlab_pid", "holder_pid"):
            if entry.get(key):
                pids.add(entry[key])
    alive = [pid for pid in sorted(pids, key=str)
             if session_mod.pid_alive(pid)]
    return {
        "registry_entries": entries,
        "registry_sessions": sorted(set(
            it.get("session") for it in entries if it.get("session"))),
        "shared_sessions": shared,
        "alive_pids": alive,
    }


def _fresh_session_error(session_mod, session_names, known_pids, waited_sec,
                         reason, cause=None, stop_seconds=None,
                         status_error_hint=None):
    """把 stop 失败/退场超时转成可审计的 BACKEND_UNAVAILABLE。"""
    from matlab_cli.errors import CliError
    status = {
        "registry_entries": [], "registry_sessions": [],
        "shared_sessions": [], "alive_pids": sorted(set(known_pids), key=str),
    }
    status_error = status_error_hint
    try:
        status = _fresh_session_status(session_mod, known_pids)
    except Exception as exc:
        status_error = status_error_hint or str(exc) or exc.__class__.__name__
    detail = {
        "matlab_cli_home": os.environ.get("MATLAB_CLI_HOME"),
        "sessions": list(session_names),
        "waited_seconds": round(waited_sec, 3),
        "stop_seconds": (round(stop_seconds, 3) if stop_seconds is not None
                         else None),
        "alive_pids": status["alive_pids"],
        "registry_sessions": status["registry_sessions"],
        "registry_entry_count": len(status["registry_entries"]),
        "shared_sessions": status["shared_sessions"],
        "reason": reason,
    }
    if status_error:
        detail["status_error"] = status_error
    message = (
        "%s；会话=%s；已等待 %.3f 秒；仍存活 PID=%s；登记表=%s；共享列表=%s"
        % (reason, ",".join(map(str, session_names)) or "<未知>", waited_sec,
           status["alive_pids"] or "无", status["registry_sessions"] or "空",
           status["shared_sessions"] or "空"))
    if status_error:
        message += "；状态读取失败=%s" % status_error
    return CliError("BACKEND_UNAVAILABLE", message, detail=detail)


def fresh_session():
    """在显式私有 HOME 中停净旧会话并起一个新会话（大数据峰值用）。"""
    from matlab_cli import session as session_mod
    from matlab_cli.errors import CliError

    if not os.environ.get("MATLAB_CLI_HOME"):
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "fresh_session 拒绝运行：必须显式设置私有 MATLAB_CLI_HOME；"
            "不会停止默认 HOME 的会话。",
            detail={"matlab_cli_home": None})
    try:
        entries = [it for it in session_mod.list_registered()
                   if isinstance(it, dict)]
    except Exception as exc:
        raise _fresh_session_error(
            session_mod, [], set(), 0.0,
            "读取初始会话登记表失败：%s" % exc, exc,
            status_error_hint=str(exc) or exc.__class__.__name__) from exc
    names = sorted(set(it.get("session") for it in entries if it.get("session")))
    known_pids = set()
    for entry in entries:
        for key in ("matlab_pid", "holder_pid"):
            if entry.get(key):
                known_pids.add(entry[key])
    try:
        shared = sorted(set(_shared_sessions_strict()))
    except Exception as exc:
        raise _fresh_session_error(
            session_mod, names, known_pids, 0.0,
            "读取初始共享会话列表失败：%s" % exc, exc,
            status_error_hint=str(exc) or exc.__class__.__name__) from exc
    unmanaged = sorted(set(shared) - set(names))
    if unmanaged:
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "fresh_session 拒绝停止未登记共享会话；无法确认它们属于显式私有 "
            "MATLAB_CLI_HOME：%s" % ",".join(unmanaged),
            detail={"matlab_cli_home": os.environ["MATLAB_CLI_HOME"],
                    "sessions": names, "unmanaged_shared_sessions": unmanaged,
                    "waited_seconds": 0.0})
    stop_started = time.monotonic()
    for name in names:
        try:
            proc = subprocess.run(
                [PYTHON, "-m", "matlab_cli", "session", "stop", "--name", name],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=ROOT, env=_env(), timeout=180)
        except Exception as exc:
            raise _fresh_session_error(
                session_mod, names, known_pids, time.monotonic() - stop_started,
                "会话 stop 失败：%s" % exc, exc,
                stop_seconds=time.monotonic() - stop_started) from exc
        if proc.returncode != 0:
            stderr = _decode_text(proc.stderr)[-500:]
            raise _fresh_session_error(
                session_mod, names, known_pids, time.monotonic() - stop_started,
                "会话 stop 失败（退出码 %s）：%s" % (proc.returncode, stderr),
                stop_seconds=time.monotonic() - stop_started)
    wait_started = time.monotonic()
    stop_seconds = wait_started - stop_started
    while True:
        try:
            status = _fresh_session_status(session_mod, known_pids)
        except Exception as exc:
            raise _fresh_session_error(
                session_mod, names, known_pids,
                time.monotonic() - wait_started,
                "读取旧会话退场状态失败：%s" % exc, exc,
                stop_seconds=stop_seconds,
                status_error_hint=str(exc) or exc.__class__.__name__) from exc
        waited = time.monotonic() - wait_started
        if (not status["alive_pids"] and not status["registry_entries"]
                and not status["shared_sessions"]):
            break
        if waited >= FRESH_SESSION_TIMEOUT_SEC:
            raise _fresh_session_error(
                session_mod, names, known_pids, waited,
                "等待旧 MATLAB/holder 退场超时（上限 %.1f 秒）"
                % FRESH_SESSION_TIMEOUT_SEC,
                stop_seconds=stop_seconds)
        time.sleep(FRESH_SESSION_POLL_INTERVAL_SEC)
    name, _how = session_mod.ensure_session()
    if name not in _STARTED_SESSIONS:
        _STARTED_SESSIONS.append(name)
    return name


def pre_existing_sessions():
    """开工前就存在的会话（**不是我们起的**，收尾时不能动）。"""
    from matlab_cli import session as session_mod
    names = set()
    try:
        for it in session_mod.list_registered():
            nm = it.get("session")
            if nm:
                names.add(nm)
    except Exception:
        pass
    try:
        for nm in session_mod.find_shared_sessions():
            names.add(nm)
    except Exception:
        pass
    return names


def recycle_ours(pre_existing):
    """回收**本次测量拉起**的所有会话（返回回收掉的会话名列表）。

    ⚠️ 不能只回收 _STARTED_SESSIONS：崩溃自愈演练里 CLI 会**自己**再拉起
    一个新会话，那个会话不在 _STARTED_SESSIONS 里 ⇒ 以前跑完会留下
    1 个 MATLAB + 1 个 holder（独立复核两次都遇到）。
    现在的判据：**登记表里有、且不是开工前就有的** ⇒ 跑完残留必须为 0。
    """
    from matlab_cli import session as session_mod
    names = []
    try:
        for it in session_mod.list_registered():
            nm = it.get("session")
            if nm and nm not in pre_existing and nm not in names:
                names.append(nm)
    except Exception:
        pass
    for nm in list(_STARTED_SESSIONS):
        if nm not in names:
            names.append(nm)
    for nm in names:
        recycle_session(nm)
    _STARTED_SESSIONS[:] = []
    return names


def recycle_session(name):
    """回收会话（测量脚本**不给自己留垃圾**）。"""
    from matlab_cli import session as session_mod
    try:
        subprocess.run([PYTHON, "-m", "matlab_cli", "session", "stop",
                        "--name", name],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       cwd=ROOT, env=_env(), timeout=120)
    except Exception:
        pass
    try:
        session_mod.clear_daemon_endpoint(name)
    except Exception:
        pass


def matlab_pid():
    from matlab_cli import session as session_mod
    for it in session_mod.list_registered():
        if it.get("matlab_pid"):
            return it["matlab_pid"]
    return None


#: 快路径样本量（2026-11-30 P1）：n≥20 ⇒ nearest-rank p95 不再等于
#: 最大值，单个冷启动/负载尖峰顶不穿门禁；硬门禁同时改看中位数。
FAST_N = 20

#: 快路径测量命令（预热与正式样本共用同一条）
_FAST_ARGS = ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
              "--cap-dir", CAP_DIR]


#: 预热重试次数：预热的职责是吸收一次性成本（冷启动/首次附着/
#: 别的进程刚 recycle 掉会话后的自愈），**重试后仍失败**才判显式红。
WARMUP_ATTEMPTS = 3


def warmup_fast_path():
    """**预热**：跑**不计入样本**的快路径调用（失败重试，最多 3 次）。

    返回 (最后一次耗时 ms, 是否成功, 尝试次数, 最后一次的 stderr 尾巴)。
    为什么必须预热（P1 复现实测）：`session stop` 之后第一次调用要付
    冷启动/首次附着的税（~8 s），改前没有预热 ⇒ 这一个人家样本把 n=10 的
    nearest-rank p95（**等于最大值**）顶到 8000+ ms 直接假红，而中位数
    其实只有 ~258 ms。预热把这一次性成本吸收掉，之后量的才是稳态快路径。

    为什么重试：实测（2026-11-30 基线重测轮）并行线的 measure-latency 恰好
    在预热瞬间 recycle 掉共享会话 ⇒ 单次调用失败；预热本就要吸收这类
    一次性成本，重试即过。**次次都失败**才让 --check 显式红（不静默）。
    """
    last_ms, ok, err = None, False, ""
    for attempt in range(1, WARMUP_ATTEMPTS + 1):
        t0 = time.perf_counter()
        proc = subprocess.run([PYTHON, "-m", "matlab_cli"] + _FAST_ARGS,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              cwd=ROOT, env=_env())
        last_ms = round((time.perf_counter() - t0) * 1000, 2)
        ok = proc.returncode == 0
        if ok:
            return last_ms, True, attempt, ""
        err = proc.stderr.decode("utf-8", "replace")[-300:]
    return last_ms, False, WARMUP_ATTEMPTS, err


def measure_process(cold_n=3, fast_n=FAST_N, session_name=None,
                    measurement_errors=None):
    out = {}
    out["bare_python_startup"] = stats(_subprocess_time("pass", 5), "ms")
    out["import_matlab_engine"] = stats(
        _subprocess_time("import matlab.engine", 5), "ms")
    out["import_matlab_cli_core"] = stats(
        _subprocess_time("import matlab_cli.core", 5), "ms")
    cold, _cold_peaks, cold_samples = _cli_wall(
        ["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
         "--cap-dir", CAP_DIR, "--backend", "batch"], cold_n,
        return_samples=True, measurement_errors=measurement_errors)
    out["cold_path_batch"] = stats(cold, "ms")
    out["cold_path_sample_errors"] = sum(
        1 for sample in cold_samples if sample.get("returncode") != 0)
    out["cold_path_samples_attempted"] = len(cold_samples)
    out["cold_path_samples_not_attempted"] = max(0, cold_n - len(cold_samples))
    warm_ms, warm_ok, warm_attempts, warm_err = warmup_fast_path()
    out["fast_path_warmup_ms"] = warm_ms
    out["fast_path_warmup_ok"] = warm_ok
    out["fast_path_warmup_attempts"] = warm_attempts
    out["fast_path_warmup_failed_attempts"] = (
        warm_attempts if not warm_ok else max(0, warm_attempts - 1))
    if warm_err:
        out["fast_path_warmup_error"] = warm_err
    fast, peaks, samples = _cli_wall(
        _FAST_ARGS, fast_n, with_peak=True, return_samples=True,
        session_name=session_name, measurement_errors=measurement_errors)
    recovery = _crash_recovery(samples)
    filtered = [sample["duration_ms"] for sample in samples
                if sample.get("returncode") == 0
                and not sample.get("excluded_from_p95")]
    out["fast_path_auto"] = stats(fast, "ms")
    out["fast_path_auto_without_crash_recovery"] = stats(filtered, "ms")
    out["fast_path_sample_errors"] = recovery["failed_sample_count"]
    out["fast_path_unexplained_sample_errors"] = (
        recovery["failed_sample_count"] - recovery["proven_recovery_failure_count"])
    out["fast_path_samples_attempted"] = len(samples)
    out["fast_path_samples_not_attempted"] = max(0, fast_n - len(samples))
    out["fast_path_samples"] = samples
    out["crash_recovery"] = recovery
    out["fast_path_cli_peak_rss_mb"] = stats(
        [p for p in peaks if p], "MB")
    return out


#: 只有与会话失效/重建直接相关的信封警告才可作为自愈证据。
_RECOVERY_WARNING_CODES = frozenset({
    "SESSION_RESTARTED", "SESSION_ENDPOINT_LOST", "SESSION_DEGRADED_TO_BATCH",
})
_RECOVERY_ERROR_RE = re.compile(
    r"session is not available|会话不可用|会话已失效|会话.*失效|"
    r"无法启动/连接\s*MATLAB\s*引擎|unknown exception|"
    r"请求服务端端点.*不可用|连不上常驻会话|会话 holder 进程已退出|"
    r"backend_unavailable|session_restarted",
    re.IGNORECASE,
)
_SESSION_IDENTITY_FIELDS = (
    "session", "matlab_pid", "holder_pid", "owner_pid", "registered_at",
    "endpoint",
)

#: 异常慢样本阈值 = max(600ms, 全部成功样本中位数 ×4)；常量可测。
SLOW_SAMPLE_MIN_MS = 600.0
SLOW_SAMPLE_MEDIAN_FACTOR = 4.0


def _decode_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _session_snapshot(session_name=None, errors=None):
    """只读登记表，取可用于跨样本比较的稳定会话身份。

    `last_used_at` 等每次调用都会变的字段故意不取，否则正常调用也会被
    误判成重启。指定会话不存在时回退到当前端点会话，以便观察自动重建。
    读取失败时返回 None，并在提供 errors 列表时保留结构化错误；调用方
    不得把“读不到”当成“没有会话身份”。
    """
    from matlab_cli import session as session_mod
    try:
        entries = session_mod.list_registered()
    except Exception as exc:
        if errors is not None:
            errors.append(_measurement_error(
                "read_registry", session_name, exc,
                "读取会话登记表失败；无法确认稳定会话身份，崩溃判定证据不足。"))
        return None
    entries = [it for it in entries if isinstance(it, dict)]
    chosen = None
    if session_name:
        chosen = next((it for it in entries if it.get("session") == session_name), None)
    if chosen is None:
        chosen = next((it for it in entries
                       if (it.get("daemon_endpoint") or {}).get("port")), None)
    if chosen is None:
        chosen = next((it for it in entries if it.get("ready")), None) or (
            entries[0] if entries else None)
    if chosen is None:
        return None
    ep = chosen.get("daemon_endpoint") or {}
    session = chosen.get("session")
    matlab_pid = chosen.get("matlab_pid") or ep.get("matlab_pid")
    if not session and not matlab_pid:
        return None
    return {
        "session": session,
        "matlab_pid": matlab_pid,
        "holder_pid": chosen.get("holder_pid"),
        "owner_pid": chosen.get("owner_pid"),
        "registered_at": chosen.get("registered_at"),
        "endpoint": ({"host": ep.get("host"), "port": ep.get("port"),
                      "matlab_pid": ep.get("matlab_pid")} if ep else None),
    }


def _identity_from_provenance(sample):
    prov = sample.get("provenance_session") or {}
    if not isinstance(prov, dict) or not (prov.get("name") or prov.get("matlab_pid")):
        return None
    return {
        "session": prov.get("name"), "matlab_pid": prov.get("matlab_pid"),
        "holder_pid": None, "owner_pid": None, "registered_at": None,
        "endpoint": None,
    }


def _observed_after(sample):
    """优先采用能证明切换的 provenance，登记表同身份时保留丰富字段。"""
    snapshot = sample.get("after")
    provenance = _identity_from_provenance(sample)
    if provenance and (
            not snapshot
            or snapshot.get("session") != provenance.get("session")
            or snapshot.get("matlab_pid") != provenance.get("matlab_pid")):
        return provenance
    return snapshot or provenance


def _identity_changes(before, after):
    if not before or not after:
        return []
    return [key for key in _SESSION_IDENTITY_FIELDS
            if before.get(key) != after.get(key)]


def _recovery_evidence(sample):
    """返回会话恢复相关的信封/失败证据；普通 warning 不算。"""
    evidence = []
    for warning in sample.get("warnings") or []:
        if not isinstance(warning, dict):
            continue
        if warning.get("code") in _RECOVERY_WARNING_CODES:
            evidence.append({
                "source": "envelope.warnings",
                "code": warning.get("code"),
                "message": _decode_text(warning.get("message"))[-500:],
            })
    error = sample.get("error")
    if isinstance(error, dict):
        text = "%s %s" % (error.get("code") or "", error.get("message") or "")
        if _RECOVERY_ERROR_RE.search(text):
            evidence.append({
                "source": "envelope.error",
                "code": error.get("code"),
                "message": _decode_text(error.get("message"))[-500:],
            })
    stderr = sample.get("stderr_tail") or ""
    if sample.get("returncode") not in (None, 0) and _RECOVERY_ERROR_RE.search(stderr):
        evidence.append({"source": "stderr", "code": None,
                         "message": _decode_text(stderr)[-500:]})
    return evidence


def _slow_sample_threshold(samples):
    """异常慢阈值：至少 600ms，且不低于成功样本中位数的 4 倍。"""
    durations = [s.get("duration_ms") for s in samples
                 if s.get("returncode") == 0
                 and isinstance(s.get("duration_ms"), (int, float))]
    median = statistics.median(durations) if durations else 0.0
    return round(max(SLOW_SAMPLE_MIN_MS,
                     median * SLOW_SAMPLE_MEDIAN_FACTOR), 2)


def _crash_recovery(samples):
    """逐样本区分身份重启、疑似重启、未解释慢与证据不足。

    身份变化本身即确认重启；无身份变化的“慢 + 恢复证据”记疑似重启，
    无身份变化的异常慢记未解释慢。后两类成功样本与确认重启成功样本一样
    只剔除出 p95；中位硬门禁仍看全部成功样本。
    """
    events = []
    suspected = []
    unexplained_slow = []
    excluded = []
    unconfirmed = []
    threshold = _slow_sample_threshold(samples)
    last_identity = None
    for index, sample in enumerate(samples, 1):
        before = sample.get("before") or last_identity
        after = _observed_after(sample)
        changes = _identity_changes(before, after)
        evidence = _recovery_evidence(sample)
        snapshot_errors = sample.get("snapshot_errors") or []
        identity_incomplete = not before or not after
        success = sample.get("returncode") == 0
        duration = sample.get("duration_ms")
        slow = success and isinstance(duration, (int, float)) and duration >= threshold
        sample["crash_recovery"] = False
        sample["suspected_restart"] = False
        sample["unexplained_slow"] = False
        sample["identity_evidence_incomplete"] = identity_incomplete
        sample["excluded_from_p95"] = False
        sample.pop("exclusion_reason", None)
        if identity_incomplete or snapshot_errors:
            reason = []
            if identity_incomplete:
                reason.append("缺少可比较的旧/新稳定会话身份")
            if snapshot_errors:
                reason.append("会话登记表读取失败，崩溃/自愈判定证据不足")
            unconfirmed.append({
                "sample_index": index,
                "duration_ms": duration,
                "identity_changed_fields": changes,
                "identity_evidence_incomplete": identity_incomplete,
                "snapshot_errors": snapshot_errors,
                "evidence": evidence,
                "reason": "；".join(reason) + "；不剔除、不标为崩溃",
            })
        elif changes:
            event_index = len(events) + 1
            event = {
                "event_index": event_index,
                "sample_index": index,
                "duration_ms": duration,
                "success": success,
                "old_session": before,
                "new_session": after,
                "old_session_name": before.get("session"),
                "new_session_name": after.get("session"),
                "identity_changed_fields": changes,
                "evidence": evidence,
                "basis": ("identity_change+recovery_evidence" if evidence
                          else "identity_change"),
                "explanation": (
                    "样本期间稳定会话身份发生变化，足以判定会话重启/自愈；"
                    "不据此推断具体崩溃原因。"),
            }
            events.append(event)
            sample["crash_recovery"] = True
            sample["crash_recovery_event"] = event_index
            sample["excluded_from_p95"] = success
            if success:
                sample["exclusion_reason"] = "identity_change"
                excluded.append(index)
            else:
                sample["exclusion_note"] = "已证明崩溃导致的失败不单独判红；失败不参与成功 stats"
        elif slow and evidence:
            item = {
                "sample_index": index,
                "duration_ms": duration,
                "session": after,
                "threshold_ms": threshold,
                "evidence": evidence,
                "reason": "异常慢且含会话恢复证据，但身份未变化；标疑似重启，剔除出 p95",
            }
            suspected.append(item)
            sample["suspected_restart"] = True
            sample["excluded_from_p95"] = True
            sample["exclusion_reason"] = "suspected_restart"
            excluded.append(index)
        elif slow:
            item = {
                "sample_index": index,
                "duration_ms": duration,
                "session": after,
                "threshold_ms": threshold,
                "reason": "异常慢且无会话恢复证据；标未解释慢样本，剔除出 p95",
            }
            unexplained_slow.append(item)
            sample["unexplained_slow"] = True
            sample["excluded_from_p95"] = True
            sample["exclusion_reason"] = "unexplained_slow"
            excluded.append(index)
        elif evidence:
            unconfirmed.append({
                "sample_index": index,
                "duration_ms": duration,
                "identity_changed_fields": changes,
                "identity_evidence_incomplete": False,
                "snapshot_errors": snapshot_errors,
                "evidence": evidence,
                "reason": "有恢复信号但身份未变化且未达到异常慢阈值；不剔除、不标为崩溃",
            })
        if after:
            last_identity = after
    return {
        "event_count": len(events),
        "confirmed_count": len(events),
        "events": events,
        "suspected_count": len(suspected),
        "suspected": suspected,
        "unexplained_slow_count": len(unexplained_slow),
        "unexplained_slow": unexplained_slow,
        "excluded_sample_indices": excluded,
        "excluded_indices": excluded,
        "excluded_sample_count": len(excluded),
        "unconfirmed_count": len(unconfirmed),
        "unconfirmed": unconfirmed,
        "slow_sample_threshold_ms": threshold,
        "sample_count": len(samples),
        "successful_sample_count": sum(1 for s in samples if s.get("returncode") == 0),
        "failed_sample_count": sum(1 for s in samples if s.get("returncode") != 0),
        "proven_recovery_failure_count": sum(1 for e in events if not e["success"]),
        "note": ("身份变化本身记确认重启；疑似重启与未解释慢成功样本也只剔除出 p95。"
                 "中位硬门禁仍看全部成功样本；已证明崩溃失败不单独判红，"
                 "未知失败、身份读取不足与登记表错误仍判红。"),
    }


def _cli_wall(args, n, with_peak=False, return_samples=False, session_name=None,
              before_sample=None, measurement_errors=None):
    """跑 CLI 并量端到端墙钟。

    默认返回旧结构，冷路径/传输测量不受影响；xs 只含退出码 0 的成功样本。
    return_samples=True 时额外返回逐样本身份、信封 warning/error 与退出码，
    供快路径崩溃自愈判定。

    登记表只在首样本前和每个样本后读取：后续 before 复用上次
    after/provenance 身份，把 N 个样本的读取次数从 2N 降到 N+1。
    before_sample(index) 供崩溃探针在指定样本前注入，不额外读登记表。
    登记表读取失败写入样本 snapshot_error(s)，并可追加到 measurement_errors；
    读不到身份绝不能伪装成“没有会话”。
    """
    from matlab_cli import procstat
    xs = []
    peaks = []
    samples = []
    snapshot_errors = []
    last_identity = None

    def read_snapshot(index, phase):
        start = len(snapshot_errors)
        identity = _session_snapshot(session_name, snapshot_errors)
        new_errors = snapshot_errors[start:]
        for item in new_errors:
            item["sample_index"] = index
            item["phase"] = phase
            if measurement_errors is not None:
                measurement_errors.append(item)
        return identity, new_errors

    for index in range(1, n + 1):
        if index == 1:
            before, before_errors = read_snapshot(index, "before")
        else:
            before, before_errors = last_identity, []
        if before_sample is not None:
            before_sample(index)
        t0 = time.perf_counter()
        try:
            proc = subprocess.run([PYTHON, "-m", "matlab_cli"] + args,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  cwd=ROOT, env=_env())
        except Exception as exc:
            wall = (time.perf_counter() - t0) * 1000
            after, after_errors = read_snapshot(index, "after")
            sample_errors = before_errors + after_errors
            sample = {
                "sample_index": index, "duration_ms": wall,
                "returncode": None, "before": before, "after": after,
                "warnings": [], "error": {"code": "INTERNAL_ERROR",
                                           "message": str(exc)},
                "provenance_session": {}, "stderr_tail": "",
                "snapshot_error": sample_errors[0] if sample_errors else None,
                "snapshot_errors": sample_errors,
            }
            observed_after = _observed_after(sample)
            if observed_after:
                last_identity = observed_after
            samples.append(sample)
            if with_peak:
                peaks.append(None)
            if _identity_changes(before, observed_after):
                continue
            break
        wall = (time.perf_counter() - t0) * 1000
        payload = None
        try:
            payload = json.loads(_decode_text(proc.stdout))
        except (TypeError, ValueError):
            payload = None
        if not isinstance(payload, dict):
            payload = {}
        warnings = payload.get("warnings") or []
        error = payload.get("error")
        provenance_session = ((payload.get("provenance") or {}).get("session") or {})
        after, after_errors = read_snapshot(index, "after")
        sample_errors = before_errors + after_errors
        sample = {
            "sample_index": index, "duration_ms": wall,
            "returncode": proc.returncode, "before": before, "after": after,
            "warnings": warnings if isinstance(warnings, list) else [],
            "error": error if isinstance(error, dict) else None,
            "provenance_session": provenance_session,
            "stderr_tail": _decode_text(proc.stderr)[-500:],
            "snapshot_error": sample_errors[0] if sample_errors else None,
            "snapshot_errors": sample_errors,
        }
        observed_after = _observed_after(sample)
        if observed_after:
            last_identity = observed_after
        samples.append(sample)
        if proc.returncode == 0:
            xs.append(wall)
        if with_peak:
            try:
                st = procstat.process_stats_handle(getattr(proc, "_handle", None))
                peaks.append(st.get("peak_rss_mb"))
            except Exception:
                peaks.append(None)
        if proc.returncode != 0:
            # 身份变化本身即重启事件：失败后继续采样，让恢复后的成功样本
            # 进入 stats；未知失败仍立即停止并判红。
            if not _identity_changes(before, observed_after):
                break
    if return_samples:
        return xs, peaks, samples
    if with_peak:
        return xs, peaks
    return xs


def measure_transport():
    """拆开"到达 MATLAB"这一步的内部构成。"""
    out = {}
    try:
        import matlab.engine as engmod
    except Exception:
        return {"error": "matlabengine 不可用"}
    t0 = time.perf_counter()
    names = list(engmod.find_matlab())
    out["find_matlab_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    if not names:
        return {"error": "没有共享会话"}
    t0 = time.perf_counter()
    eng = engmod.connect_matlab(names[0])
    out["connect_matlab_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    t0 = time.perf_counter()
    eng.feval("version", nargout=1)
    out["first_feval_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    xs = []
    for _ in range(10):
        t0 = time.perf_counter()
        eng.feval("version", nargout=1)
        xs.append((time.perf_counter() - t0) * 1000)
    out["steady_feval"] = stats(xs, "ms")
    # 工具箱枚举：工具箱是**MATLAB 启动时**加载的（冷路径的一次性成本），
    # 附着路径上只是查一次清单 ⇒ 这里量的是"查清单"的成本。
    t0 = time.perf_counter()
    try:
        eng.feval("ver", nargout=1)
        out["toolbox_enum_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    except Exception as e:
        out["toolbox_enum_error"] = str(e)
    try:
        engmod._engines[:] = [r for r in engmod._engines if r() is not eng]
    except Exception:
        pass
    from matlab_cli import session as session_mod
    ep = session_mod.any_daemon_endpoint()
    if ep:
        out["daemon_endpoint"] = ep
        xs = []
        for _ in range(10):
            t0 = time.perf_counter()
            _cli_wall(["run", "add_numbers", "--args", '{"a": 1, "b": 2}',
                       "--cap-dir", CAP_DIR], 1)
            xs.append((time.perf_counter() - t0) * 1000)
        out["daemon_cli_end_to_end"] = stats(xs, "ms")
    return out


BIG_SIZES = (10000, 100000, 1000000)


def measure_bigdata(sizes=BIG_SIZES, repeats=3, measurement_errors=None):
    """1e4 / 1e5 / 1e6 元素：两条通道的耗时、内存峰值、复制次数。

    ⚠️ 临时目录**用完即删**（1e6 的 args 文件 ~8 MB）：
    以前跑完不删 ⇒ 每跑一次就在 C 盘留一份（实测累积 12 份 ≈ 76 MB）。
    每个规模的新会话启动失败单独记录并继续其它规模；每个规模先做一次
    不计样本预热，再取 repeats 个正式样本。
    """
    own_errors = measurement_errors is None
    if own_errors:
        measurement_errors = []
    tmpdir = tempfile.mkdtemp(prefix="matlab-cli-bigdata-")
    try:
        out = _measure_bigdata_body(tmpdir, sizes, repeats, measurement_errors)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if own_errors and measurement_errors:
        out["measurement_errors"] = measurement_errors
    return out


def _measure_bigdata_size(tmpdir, n, repeats):
    """测量一个规模的完整文件通道；先预热，异常由调用方按规模隔离。"""
    from matlab_cli import procstat
    pid = matlab_pid()
    payload = json.dumps({"values": list(range(n))})
    # 大数据**必须走文件**：Windows 命令行只有 32K
    args_path = os.path.join(tmpdir, "args_%d.json" % n)
    with open(args_path, "w", encoding="utf-8") as f:
        f.write(payload)
    samples = []
    peak_child = None
    peak_matlab = None
    cmd = [PYTHON, "-m", "matlab_cli", "run", "sum_array",
           "--args-file", args_path, "--cap-dir", CAP_DIR]
    from matlab_cli.errors import CliError
    try:
        t0 = time.perf_counter()
        warmup = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT,
            env=_env())
        warmup_ms = round((time.perf_counter() - t0) * 1000, 2)
    except Exception as exc:
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "规模 %d 大数据预热调用失败：%s" % (n, exc),
            detail={"size": n, "warmup_ms": None}) from exc
    if warmup.returncode != 0:
        stderr = _decode_text(warmup.stderr)[-500:]
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "规模 %d 大数据预热失败（退出码 %s）：%s"
            % (n, warmup.returncode, stderr),
            detail={"size": n, "warmup_ms": warmup_ms,
                    "returncode": warmup.returncode,
                    "stderr_tail": stderr})
    for _ in range(repeats):
        before = procstat.process_stats(pid)["peak_rss_mb"] if pid else None
        t0 = time.perf_counter()
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT,
            env=_env())
        wall = (time.perf_counter() - t0) * 1000
        if proc.returncode != 0:
            samples = []
            break
        samples.append(wall)
        try:
            st = procstat.process_stats_handle(getattr(proc, "_handle", None))
            peak_child = st.get("peak_rss_mb")
        except Exception:
            pass
        if pid:
            after = procstat.process_stats(pid)["peak_rss_mb"]
            if after is not None and before is not None:
                peak_matlab = max(peak_matlab or 0, round(after - before, 1))
    peak_abs = (procstat.process_stats(pid)["peak_rss_mb"]
               if pid else None)
    return {
        "file_channel": {
            "wall": stats(samples, "ms"),
            "warmup_ms": warmup_ms,
            "arg_bytes": len(payload.encode("utf-8")),
            "cli_peak_rss_mb": peak_child,
            "matlab_peak_rss_mb": peak_abs,
            "matlab_peak_delta_mb": peak_matlab,
            "peak_semantics": (
                "matlab_peak_rss_mb = 该次测量所在**新会话**的 MATLAB 进程"
                "PeakWorkingSet64 绝对高水位（每次规模都换新会话）⇒ 即本次操作的峰值；"
                "matlab_peak_delta_mb 只是同一会话内的增量，重复测量会低估，勿当峰值用"),
            "copies": 4,
        }
    }, pid


def _measure_bigdata_body(tmpdir, sizes, repeats, measurement_errors):
    from matlab_cli import procstat
    out = {"sizes": {}, "channels": {
        "file": "Python -> JSON 文本 -> 文件 -> MATLAB jsondecode（4 次复制）",
        "in_memory": "Python -> 引擎传输缓冲 -> MATLAB 值（2 次副本）；实测：引擎把 Python list 变成 **cell 数组**（类型变了！）=> 对数值数组这条通道**不可用**（要直传数值数组需要 numpy）；所以数值数组只走文件通道（4 次副本，类型不变）",
    }}
    pid = None
    measured_sizes = []
    for n in sizes:
        # ⚠️ **每个规模都用新会话测**：MATLAB 的 PeakWorkingSet64 是**单调高水位**，
        # 同一会话里第二次跑 1e6 只显示增量（实测 4.4 MB）⇒ 会**低估**峰值。
        # 新会话下的绝对峰值才是这次操作的真实峰值。
        session_name = None
        try:
            session_name = fresh_session()
            size_out, pid = _measure_bigdata_size(tmpdir, n, repeats)
        except Exception as exc:
            error = _measurement_error(
                "measure_bigdata_size", session_name, exc,
                "规模 %s 的完整测量失败；已记录并继续其它规模。" % n)
            error["size"] = n
            measurement_errors.append(error)
            out["sizes"][str(n)] = {"measurement_error": error}
            continue
        out["sizes"][str(n)] = size_out
        measured_sizes.append(n)
    try:
        import matlab.engine as engmod
        names = list(engmod.find_matlab())
        if names:
            eng = engmod.connect_matlab(names[0])
            for n in measured_sizes:
                payload = list(range(n))
                samples = []
                peak = None
                for _ in range(repeats):
                    before = procstat.process_stats(pid)["peak_rss_mb"] if pid else None
                    t0 = time.perf_counter()
                    eng.feval("sum_array", payload, nargout=1)
                    samples.append((time.perf_counter() - t0) * 1000)
                    if pid:
                        after = procstat.process_stats(pid)["peak_rss_mb"]
                        if after is not None and before is not None:
                            peak = max(peak or 0, round(after - before, 1))
                out["sizes"][str(n)]["in_memory_channel"] = {
                    "wall": stats(samples, "ms"),
                    "matlab_peak_delta_mb": peak,
                    "copies": 2,
                }
            try:
                engmod._engines[:] = [r for r in engmod._engines if r() is not eng]
            except Exception:
                pass
        else:
            out["error"] = "没有共享会话，进程内通道未测"
    except Exception as e:
        out["in_memory_error"] = str(e)
    from matlab_cli.core import DEFAULT_MAX_ARG_BYTES
    out["limits"] = {
        "max_arg_bytes_default": DEFAULT_MAX_ARG_BYTES,
        "approx_elements_at_limit": int(DEFAULT_MAX_ARG_BYTES / 9),
        "command_line_limit_bytes": 32768,
        "command_line_note": (
            "Windows 命令行只有 32K：--args 传大数组会直接 WinError 206；"
            "大数据必须用 --args-file <path>（实测 1e4 个数字约 48 KB 就超了）"),
        "strategy": "超限显式报错 INPUT_TOO_LARGE（退出码 3），"
                    "hint 建议分块；不静默截断、不偷偷降级",
    }
    return out


def measure_resources():
    from matlab_cli import procstat, session as session_mod
    pid = matlab_pid()
    out = {"cli": procstat.self_stats()}
    # MATLAB 版本要在会话**回收前**抓到（build_baseline 跑在回收之后，
    # 那时登记表已空 ⇒ 机器块会记成 unknown）
    try:
        for it in session_mod.list_registered():
            info = it.get("matlab_info") or {}
            if info.get("version"):
                out["matlab_version"] = _fmt_matlab_version(info)
                break
    except Exception:
        pass
    if pid:
        out["session_matlab"] = procstat.process_stats(pid)
    entry = None
    for it in session_mod.list_registered():
        entry = it
        break
    if entry:
        out["session_policy"] = {
            "idle_timeout_sec": entry.get("idle_timeout_sec"),
            "idle_remaining_sec": session_mod.idle_remaining(entry),
            "recycle_options": [
                "--idle-timeout <秒>（调短空闲回收阈值）",
                "session start --detached --exit-after-call（用完即回收）",
            ],
        }
    return out


def measure_stability(runs=20):
    from matlab_cli import session as session_mod
    ok = 0
    failed = 0
    timeouts = 0
    for _ in range(runs):
        proc = subprocess.run(
            [PYTHON, "-m", "matlab_cli", "run", "add_numbers", "--args",
             '{"a": 1, "b": 2}', "--cap-dir", CAP_DIR],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT, env=_env())
        if proc.returncode == 0:
            ok += 1
        elif proc.returncode == 6:
            timeouts += 1
        else:
            failed += 1
    procs = _matlab_process_count()
    heal_ms = None
    try:
        for it in session_mod.list_registered():
            hp = it.get("holder_pid")
            if hp:
                session_mod.kill_pid(hp)
                break
        t0 = time.perf_counter()
        proc = subprocess.run(
            [PYTHON, "-m", "matlab_cli", "run", "add_numbers", "--args",
             '{"a": 1, "b": 2}', "--cap-dir", CAP_DIR],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT, env=_env())
        heal_ms = round((time.perf_counter() - t0) * 1000, 2)
    except Exception:
        heal_ms = None
    return {
        "runs": runs,
        "ok": ok,
        "failed": failed,
        "timeouts": timeouts,
        "failure_rate": round((failed + timeouts) / float(runs), 4) if runs else None,
        "matlab_processes_after": procs,
        "crash_self_heal_ms": heal_ms,
    }


def _matlab_process_count():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq MATLAB.exe", "/NH"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=60)
        return sum(1 for line in out.stdout.decode("utf-8", "replace").splitlines()
                   if "MATLAB.exe" in line)
    except Exception:
        return -1


#: 硬门禁倍数：中位数 ≤ 基线 × 该值（超过**一律红**，劣化必被抓住）
FAST_MEDIAN_MAX_FACTOR = 1.2
COLD_MEDIAN_MAX_FACTOR = 1.3
BIGDATA_MEDIAN_MAX_FACTOR = 1.3
#: 参考红线倍数：p95 ≤ 基线 × 该值（富余，吸收单次负载尖峰/尾抖）
P95_MAX_FACTOR = 1.5


def _fmt_matlab_version(info):
    """MATLAB 版本串：version 已含 "Update n" 时别再拼 release（会重复）。"""
    version = str((info or {}).get("version") or "")
    release = (info or {}).get("release")
    if not version:
        return "unknown"
    if not release or "update" in version.lower():
        return version
    return "%s Update %s" % (version, release)


def _machine_block(version_hint=None):
    """基线文件的机器块：换机器比护栏会失真 ⇒ 必须记下在哪儿测的。"""
    import platform
    matlab = version_hint or "unknown"
    if matlab == "unknown":
        try:
            from matlab_cli import session as session_mod
            for it in session_mod.list_registered():
                info = it.get("matlab_info") or {}
                if info.get("version"):
                    matlab = _fmt_matlab_version(info)
                    break
        except Exception:
            pass
    return {
        "python": sys.version.split()[0],
        "os": platform.platform(),
        "matlab": matlab,
        "cpu": platform.processor() or "unknown",
    }


BASELINE_ASSUMPTIONS = [
    "空闲机：跑前 session list 为空、MATLAB/holder 进程数为 0，无其他 MATLAB/RunMat/编译任务",
    "测量前有一次不计样本的预热调用（吸收 session stop 后的冷启动税）",
    "快路径 n=20（预热后）；冷路径 n=3；大数据每规模 n=3，且每规模换新会话并先做 1 次不计样本预热",
    "硬门禁=全部成功样本中位数（FAST x1.2 / COLD x1.3 / BIGDATA x1.3）；p95 为参考红线（x1.5）",
    "快路径 p95 剔除身份变化事件、疑似重启与未解释慢的成功样本；原始 stats 保留，剔除后 n<2 显式红",
    "--check 必须与基线同机同负载量级比较；换机器/大负载请先 --write-baseline 重测",
]


def build_baseline(result):
    """从测量结果生成**可执行阈值**（相对基线的倍数）。

    schema 2.0（2026-11-30 P1）：每项记 n / 中位数 / p95、硬门禁与参考红线
    的倍数、测量日期与机器状态假设——阈值含义可逐字复核，不靠记忆。
    """
    fast = result.get("process", {}).get("fast_path_auto", {})
    fast_filtered = (result.get("process", {}).get(
        "fast_path_auto_without_crash_recovery") or {})
    cold = result.get("process", {}).get("cold_path_batch", {})
    big = result.get("bigdata", {}).get("sizes", {})

    def item(st, med_factor):
        return {
            "n": (st or {}).get("n"),
            "median": (st or {}).get("median"),
            "p95": (st or {}).get("p95"),
            "median_max_factor": med_factor,
            "p95_max_factor": P95_MAX_FACTOR,
            "gate": "中位数为硬门禁（超阈值一律红）；p95 为参考红线",
        }

    # 没测到样本的规模**不进基线**（否则 check 每次都会拿 n=0 假红）；
    # main() 会把它列出来告诉操作者。
    big_items = {}
    for k, v in big.items():
        wall = (v.get("file_channel") or {}).get("wall") or {}
        if not wall.get("n"):
            continue
        big_items[str(k)] = item(wall, BIGDATA_MEDIAN_MAX_FACTOR)

    fast_item = item(fast, FAST_MEDIAN_MAX_FACTOR)
    if (fast_filtered.get("n") or 0) >= 2:
        # 中位基线仍用全部成功样本；p95 基线不能用自愈长尾抬松门禁。
        fast_item["p95"] = fast_filtered.get("p95")
        fast_item["p95_n"] = fast_filtered.get("n")

    return {
        "schema_version": "2.0",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "measured_at": result.get("measured_at"),
        "note": ("性能回归护栏基线：measure-latency.py --check 按这里的数值判定超标。"
                 "口径：硬门禁看中位数（超过 median_max_factor 一律红）；"
                 "p95 是参考红线（超过 p95_max_factor 才红，富余吸收负载尖峰）。"
                 "快路径 p95 剔除身份变化事件、疑似重启与未解释慢样本，原始 stats 保留。"
                 "测量前有预热、快路径 n=20。生成：--json out.json --write-baseline。"),
        "machine": _machine_block(
            (result.get("resources") or {}).get("matlab_version")),
        "assumptions": list(BASELINE_ASSUMPTIONS),
        "thresholds": {
            "fast_path_ms": fast_item,
            "cold_path_ms": item(cold, COLD_MEDIAN_MAX_FACTOR),
            "bigdata_file_wall_ms": big_items,
        },
        "informational": {
            "bigdata_throughput_factor": {
                "baseline": 1.0,
                "note": ("吞吐比 = 基线中位/实际中位，只是中位数门禁的另一种表述"
                         "（1/1.3≈0.77），不再单设硬门禁，避免同一劣化两个口径"),
            },
            "stability": (result.get("stability") or {}).get("failure_rate"),
        },
    }


def _gate(problems, report, name, st, spec, med_factor_default,
          p95_st=None, filtered_st=None, min_p95_n=1):
    """单项判定：原始中位数硬门禁 + 可审计的 p95 参考红线。"""
    if not spec:
        return
    n = (st or {}).get("n") or 0
    base_med = spec.get("median")
    if not base_med:
        problems.append({
            "check": name, "actual": (st or {}).get("median"),
            "baseline": base_med, "limit": None,
            "reason": "基线缺 median（或为 0）⇒ 显式失败，不静默跳过"})
        report.append("%s: **基线缺 median**（显式红）" % name)
        return
    if not n:
        problems.append({
            "check": name, "actual": 0, "baseline": base_med, "limit": None,
            "reason": "没有有效样本（n=0）⇒ 显式失败，不静默跳过"})
        report.append("%s: **无有效样本**（显式红）" % name)
        return
    med = st.get("median")
    if med is None:
        problems.append({
            "check": name, "actual": None, "baseline": base_med, "limit": None,
            "reason": "样本里没有中位数 ⇒ 显式失败，不静默跳过"})
        report.append("%s: **无中位数**（显式红）" % name)
        return
    med_factor = spec.get("median_max_factor") or med_factor_default
    med_limit = round(base_med * med_factor, 2) if base_med else None
    if med_limit is not None and med > med_limit:
        problems.append({
            "check": name + "_median_ms", "actual": med, "baseline": base_med,
            "limit": med_limit,
            "reason": "中位数超过基线 ×%.1f（硬门禁）" % med_factor})
        report.append("%s: n=%d 中位 %s > 红线 %s（基线 %s ×%.1f）**红**"
                      % (name, n, med, med_limit, base_med, med_factor))
    else:
        report.append("%s: n=%d 中位 %s ≤ 红线 %s（基线 %s ×%.1f）✓"
                      % (name, n, med, med_limit, base_med, med_factor))
    if filtered_st is not None:
        report.append("%s: 剔除重启/疑似重启/未解释慢样本后 n=%s 中位 %s（仅报告，硬门禁仍看上面全部成功样本）"
                      % (name, filtered_st.get("n"), filtered_st.get("median")))
    # p95 参考红线：快路径用剔除确认重启、疑似重启与未解释慢后的成功样本；
    # 没有事件元数据时仍用原始 p95，保持旧调用方的判定。
    p95_stats = p95_st if p95_st is not None else st
    p95_n = (p95_stats or {}).get("n") or 0
    if p95_n < min_p95_n:
        problems.append({
            "check": name + "_p95_samples", "actual": p95_n,
            "baseline": min_p95_n, "limit": min_p95_n,
            "reason": "p95 判定可用样本不足 %d（剔除事件样本后）⇒ 显式失败"
                      % min_p95_n})
        report.append("%s: p95 可用样本 n=%d < %d **红**"
                      % (name, p95_n, min_p95_n))
        return
    raw_p95 = st.get("p95")
    p95 = p95_stats.get("p95")
    if p95_st is not None and raw_p95 != p95:
        report.append("%s: 原始 p95 %s（保留供审计；参考判定用剔除后 p95 %s）"
                      % (name, raw_p95, p95))
    base_p95 = spec.get("p95")
    p95_factor = spec.get("p95_max_factor") or P95_MAX_FACTOR
    if p95 is not None and not base_p95:
        report.append("%s: p95 %s（基线缺 p95，参考红线跳过）" % (name, p95))
    elif p95 is not None and base_p95:
        p95_limit = round(base_p95 * p95_factor, 2)
        if p95 > p95_limit:
            problems.append({
                "check": name + "_p95_ms", "actual": p95, "baseline": base_p95,
                "limit": p95_limit,
                "reason": "p95 超过参考红线 ×%.1f（尾部劣化或机器负载）"
                          % p95_factor})
            report.append("%s: p95 %s > 参考红线 %s（基线 %s ×%.1f）**红**"
                          % (name, p95, p95_limit, base_p95, p95_factor))
        else:
            report.append("%s: p95 %s ≤ 参考红线 %s ✓"
                          % (name, p95, p95_limit))


def check(result, baseline):
    """按基线判定是否劣化。返回 (是否通过, problems, report)。

    口径（2026-11-30 P1 重定）：
      - **硬门禁看中位数**：超过基线 ×median_max_factor 一律红（劣化必被抓住）；
      - p95 只是**参考红线**（×1.5 富余）：单个冷启动/负载尖峰不再能顶红门禁
        （改前 n=10 的 nearest-rank p95 等于最大值，一个 8 s 样本就假红）；
      - 测不出来（n=0 / 预热失败 / 未解释的采样失败）**显式红**，绝不静默跳过；
        身份变化本身计重启事件，已证明崩溃导致的失败不单独红；疑似重启与
        未解释慢成功样本只剔除 p95，但必须显著报告（改前 1e5 测不出时基线为 null 被悄悄放过）。
    """
    problems = []
    report = []
    if (baseline or {}).get("schema_version") != "2.0":
        problems.append({
            "check": "baseline_schema",
            "actual": (baseline or {}).get("schema_version"),
            "baseline": "2.0", "limit": None,
            "reason": ("基线文件不是 schema 2.0 ⇒ 显式失败，不静默通过"
                       "（旧口径只押 p95，2026-11-30 P1 已废止）；"
                       "请先 --write-baseline 重测")})
        report.append("baseline: **schema 不是 2.0**（显式红）")
    th = (baseline or {}).get("thresholds", {})
    proc = result.get("process") or {}

    measurement_errors = result.get("measurement_errors") or []
    if measurement_errors:
        report.append("measurement_errors: **%d 个测量阶段失败**（显式红，不当工具故障绕过）"
                      % len(measurement_errors))
        for item in measurement_errors:
            if not isinstance(item, dict):
                item = {"stage": "unknown", "session": None,
                        "error": {"code": "INTERNAL_ERROR",
                                  "message": str(item)},
                        "explanation": "测量错误记录格式无效"}
            error = item.get("error") or {}
            if not isinstance(error, dict):
                error = {"code": "INTERNAL_ERROR", "message": str(error)}
            stage = item.get("stage") or "unknown"
            session = item.get("session") or "<未知>"
            code = error.get("code") or "INTERNAL_ERROR"
            message = error.get("message") or ""
            explanation = item.get("explanation") or ""
            holder_tail = item.get("holder_log_tail") or ""
            size_text = " size=%s" % item["size"] if item.get("size") is not None else ""
            reason = "测量阶段 %s（会话 %s）失败：%s: %s" % (
                stage, session, code, message)
            if explanation:
                reason += "；" + explanation
            problems.append({
                "check": "measurement_error", "stage": stage, "session": session,
                "actual": error, "baseline": None, "limit": None,
                "holder_log_tail": holder_tail, "reason": reason,
            })
            report.append("  - stage=%s session=%s%s error=%s: %s；%s"
                          % (stage, session, size_text, code, message, explanation))
            if holder_tail:
                report.append("    holder.log 原文:\n%s" % holder_tail)

    if proc.get("fast_path_warmup_ok") is False:
        problems.append({
            "check": "fast_path_warmup",
            "actual": proc.get("fast_path_warmup_ms"), "baseline": None,
            "limit": None,
            "reason": "预热调用 %s 次都失败：会话未就绪，后续样本不可信（%s）"
                      % (proc.get("fast_path_warmup_attempts"),
                         (proc.get("fast_path_warmup_error") or "")[:200])})
        report.append("fast_path: **预热调用失败**（显式红）")
    warm_failures = proc.get("fast_path_warmup_failed_attempts") or 0
    if warm_failures:
        report.append("fast_path: 预热失败 %d 次（不计样本、不剔除；%s）"
                      % (warm_failures, "已重试成功" if proc.get("fast_path_warmup_ok")
                         else "全部失败"))
    total_errors = proc.get("fast_path_sample_errors") or 0
    errors = proc.get("fast_path_unexplained_sample_errors")
    if errors is None:
        # 兼容没有逐样本元数据的旧结果/调用方。
        errors = total_errors
    if total_errors:
        report.append("fast_path: 采样失败 %d 次，其中已证明崩溃恢复 %d 次、未解释 %d 次"
                      % (total_errors,
                         (proc.get("crash_recovery") or {}).get(
                             "proven_recovery_failure_count", 0), errors))
    if errors:
        problems.append({
            "check": "fast_path_sample_errors", "actual": errors,
            "baseline": 0, "limit": 0,
            "reason": "采样时有 %d 次未解释调用失败（会话可能已崩）" % errors})
        report.append("fast_path: **%d 次未解释采样调用失败**（显式红）" % errors)
    not_attempted = proc.get("fast_path_samples_not_attempted") or 0
    if not_attempted:
        report.append("fast_path: 失败后停止，%d 个计划样本未尝试（不冒充成功/剔除）"
                      % not_attempted)
    cold_errors = proc.get("cold_path_sample_errors")
    if cold_errors:
        problems.append({
            "check": "cold_path_sample_errors", "actual": cold_errors,
            "baseline": 0, "limit": 0,
            "reason": "冷路径采样有 %d 次调用失败" % cold_errors})
        report.append("cold_path: **%d 次采样调用失败**（显式红）" % cold_errors)

    crash = proc.get("crash_recovery") or {}
    report.append(
        "fast_path: 重启/慢样本分类：确认重启=%d，疑似重启=%d，未解释慢=%d，"
        "证据不足=%d，p95 剔除=%d"
        % (crash.get("event_count", 0), crash.get("suspected_count", 0),
           crash.get("unexplained_slow_count", 0),
           crash.get("unconfirmed_count", 0),
           crash.get("excluded_sample_count", 0)))
    if crash.get("event_count"):
        report.append("fast_path: **发现 %d 次可证明会话重启/自愈事件**"
                      % crash["event_count"])
        for event in crash.get("events") or []:
            old = event.get("old_session") or {}
            new = event.get("new_session") or {}
            codes = [e.get("code") for e in event.get("evidence") or []
                     if e.get("code")]
            report.append(
                "  - 样本 #%d %s ms：%s(MATLAB=%s,holder=%s) -> %s(MATLAB=%s,holder=%s)；"
                "判定依据=%s；证据=%s"
                % (event.get("sample_index"), event.get("duration_ms"),
                   old.get("session"), old.get("matlab_pid"), old.get("holder_pid"),
                   new.get("session"), new.get("matlab_pid"), new.get("holder_pid"),
                   event.get("basis") or "identity_change",
                   ",".join(codes) or "无（身份变化已足够）"))
            if not event.get("success"):
                report.append("    已证明崩溃导致的失败：事件显著报告，但不单独判红")
    if crash.get("suspected_count"):
        report.append("fast_path: **%d 次疑似重启**（异常慢 + 恢复证据、身份未变；成功样本剔除 p95）"
                      % crash["suspected_count"])
        for item in crash.get("suspected") or []:
            codes = [e.get("code") for e in item.get("evidence") or []
                     if e.get("code")]
            session = item.get("session") or {}
            report.append(
                "  - 疑似样本 #%d %s ms（阈值 %s ms）：%s(MATLAB=%s)；证据=%s"
                % (item.get("sample_index"), item.get("duration_ms"),
                   item.get("threshold_ms"), session.get("session"),
                   session.get("matlab_pid"), ",".join(codes) or "失败错误"))
    if crash.get("unexplained_slow_count"):
        report.append("fast_path: **%d 次未解释慢样本**（异常慢、无恢复证据；成功样本剔除 p95，孤立不单独判红）"
                      % crash["unexplained_slow_count"])
        for item in crash.get("unexplained_slow") or []:
            session = item.get("session") or {}
            report.append(
                "  - 未解释慢样本 #%d %s ms（阈值 %s ms）：%s(MATLAB=%s)"
                % (item.get("sample_index"), item.get("duration_ms"),
                   item.get("threshold_ms"), session.get("session"),
                   session.get("matlab_pid")))
    if crash.get("excluded_sample_count"):
        raw = proc.get("fast_path_auto") or {}
        filtered = proc.get("fast_path_auto_without_crash_recovery") or {}
        report.append("  剔除 %d 个成功样本；原始 n=%s/p95=%s，剔除后 n=%s/中位=%s/p95=%s"
                      % (crash.get("excluded_sample_count"), raw.get("n"),
                         raw.get("p95"), filtered.get("n"),
                         filtered.get("median"), filtered.get("p95")))
    if crash.get("unconfirmed_count"):
        report.append("fast_path: %d 个恢复信号证据不足，未标崩溃、未剔除"
                      % crash["unconfirmed_count"])
    incomplete = [item for item in crash.get("unconfirmed") or []
                  if item.get("identity_evidence_incomplete")
                  or item.get("snapshot_errors")]
    if incomplete:
        problems.append({
            "check": "crash_identity_evidence_incomplete",
            "actual": len(incomplete), "baseline": 0, "limit": 0,
            "reason": ("身份读取不足或会话登记表读取失败，%d 个样本无法可靠判定；"
                       "崩溃/自愈判定证据不足，显式失败" % len(incomplete)),
        })
        report.append("fast_path: **%d 个样本因身份/登记表读取失败无法判定崩溃/自愈**（显式红）"
                      % len(incomplete))

    filtered_fast = proc.get("fast_path_auto_without_crash_recovery")
    _gate(problems, report, "fast_path",
          proc.get("fast_path_auto"), th.get("fast_path_ms"),
          FAST_MEDIAN_MAX_FACTOR, p95_st=filtered_fast,
          filtered_st=filtered_fast, min_p95_n=2)
    _gate(problems, report, "cold_path",
          proc.get("cold_path_batch"), th.get("cold_path_ms"),
          COLD_MEDIAN_MAX_FACTOR)

    if result.get("bigdata") is None:
        report.append("bigdata: 未测量（--quick 跳过大数据量门禁）")
    else:
        big = (result.get("bigdata") or {}).get("sizes") or {}
        for k, spec in (th.get("bigdata_file_wall_ms") or {}).items():
            st = ((big.get(k) or {}).get("file_channel") or {}).get("wall")
            _gate(problems, report, "bigdata_%s_file_wall" % k, st, spec,
                  BIGDATA_MEDIAN_MAX_FACTOR)
        # P2-1：测到了样本但基线里**没有**对应项 ⇒ 该规模实际无门禁。
        # 改前这里静默跳过（等于这个规模没人守）⇒ 显式红，逼 --write-baseline。
        for k in sorted(big):
            if k in (th.get("bigdata_file_wall_ms") or {}):
                continue
            problems.append({
                "check": "bigdata_%s_baseline_missing" % k,
                "actual": ((big.get(k) or {}).get("file_channel") or {}).get("wall"),
                "baseline": None, "limit": None,
                "reason": ("规模 %s 测到了样本但基线缺对应项 ⇒ 该规模无门禁，"
                           "显式失败（不静默跳过）；请 --write-baseline 重测" % k)})
            report.append("bigdata_%s: **基线缺该项**（显式红）" % k)

    stab = result.get("stability") or {}
    if stab:
        failed = stab.get("failed") or 0
        if failed:
            problems.append({
                "check": "stability_failed", "actual": failed, "baseline": 0,
                "limit": 0,
                "reason": "连跑 %s 次有 %d 次失败（失败率 %s）"
                          % (stab.get("runs"), failed,
                             stab.get("failure_rate"))})
            report.append("stability: %d/%s 次失败 **红**"
                          % (failed, stab.get("runs")))
        else:
            report.append("stability: %s/%s 成功，0 失败 ✓"
                          % (stab.get("ok"), stab.get("runs")))
    return (not problems), problems, report


def _write_baseline_file(baseline, path=None):
    """原子落盘（先写 .tmp 再 os.replace）——半份基线会让护栏失灵。"""
    path = path or BASELINE_PATH
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, path)


def _baseline_path_from_argv(argv):
    """解析 --baseline <路径>。

    默认仍用仓库里的 tools/perf-baseline.json；给了 --baseline 就用那个
    （护栏测试用它指向**基线副本**，从而**不改仓库文件**——S10）。
    """
    if "--baseline" not in argv:
        return BASELINE_PATH, None
    idx = argv.index("--baseline")
    if idx + 1 >= len(argv) or argv[idx + 1].startswith("--"):
        return None, "--baseline 后必须提供基线文件路径。"
    return os.path.abspath(argv[idx + 1]), None


def main():
    argv = sys.argv[1:]
    quick = "--quick" in argv
    check_only = "--check" in argv
    keep = "--keep-session" in argv
    write_baseline = "--write-baseline" in argv
    out_path = None
    if "--json" in argv:
        json_index = argv.index("--json")
        if json_index + 1 >= len(argv) or argv[json_index + 1].startswith("--"):
            print("用法错误：--json 后必须提供输出文件路径。", file=sys.stderr)
            return 2
        out_path = argv[json_index + 1]
    if check_only and write_baseline:
        print("--check 与 --write-baseline 不能同用：护栏必须对照**上一轮**的基线，"
              "同轮自检无意义。先 --write-baseline 落基线，再单独跑 --check。")
        return 2

    baseline_path, baseline_err = _baseline_path_from_argv(argv)
    if baseline_err:
        print("用法错误：%s" % baseline_err, file=sys.stderr)
        return 2
    started_session = False
    result = {
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": sys.version.split()[0],
        "executable": PYTHON,
        "quick": quick,
        "measurement_errors": [],
    }
    _name = None
    try:
        _pre_existing = pre_existing_sessions()
    except Exception as exc:
        _pre_existing = set()
        result["measurement_errors"].append(_measurement_error(
            "pre_existing_sessions", None, exc,
            "无法记录开工前已存在的会话；本轮结果不完整。"))

    try:
        _name, started_session = ensure_session()
    except Exception as exc:
        result["measurement_errors"].append(_measurement_error(
            "ensure_session", None, exc,
            "无法确保共享会话；启动失败已进入护栏结论。"))

    try:
        result["process"] = measure_process(
            cold_n=2 if quick else 3, fast_n=FAST_N, session_name=_name,
            measurement_errors=result["measurement_errors"])
    except Exception as exc:
        result["process"] = {}
        result["measurement_errors"].append(_measurement_error(
            "measure_process", _name, exc,
            "进程与快路径测量阶段失败；已完成结果不构成有效性能结论。"))

    try:
        result["transport"] = measure_transport()
    except Exception as exc:
        result["transport"] = {}
        result["measurement_errors"].append(_measurement_error(
            "measure_transport", _name, exc,
            "传输拆解阶段失败；本轮结果不完整。"))

    try:
        result["resources"] = measure_resources()
    except Exception as exc:
        result["resources"] = {}
        result["measurement_errors"].append(_measurement_error(
            "measure_resources", _name, exc,
            "资源测量阶段失败；本轮结果不完整。"))

    if not quick:
        try:
            result["bigdata"] = measure_bigdata(
                repeats=3, measurement_errors=result["measurement_errors"])
        except Exception as exc:
            result["bigdata"] = {}
            result["measurement_errors"].append(_measurement_error(
                "measure_bigdata", _name, exc,
                "大数据量测量阶段失败；已完成规模保留，后续阶段继续。"))
        try:
            result["stability"] = measure_stability(runs=20)
        except Exception as exc:
            result["stability"] = {}
            result["measurement_errors"].append(_measurement_error(
                "measure_stability", _name, exc,
                "稳定性测量阶段失败；本轮结果不完整。"))

    # **不给自己留垃圾**：回收本次拉起的所有会话（--keep-session 可保留）
    if not keep:
        try:
            result["recycled_sessions"] = recycle_ours(_pre_existing)
        except Exception as exc:
            result["recycled_sessions"] = []
            result["measurement_errors"].append(_measurement_error(
                "recycle_ours", _name, exc,
                "测量收尾回收失败；可能残留本次拉起的会话。"))
        try:
            result["residual_matlab_processes"] = _matlab_process_count()
        except Exception as exc:
            result["residual_matlab_processes"] = -1
            result["measurement_errors"].append(_measurement_error(
                "residual_process_check", _name, exc,
                "无法核对测量后的残留 MATLAB 进程。"))
    else:
        result["recycled_sessions"] = []

    try:
        result["baseline"] = build_baseline(result)
    except Exception as exc:
        result["baseline"] = {}
        result["measurement_errors"].append(_measurement_error(
            "build_baseline", _name, exc,
            "基线对象生成失败；本轮仍输出 JSON，但拒绝落基线。"))
    try:
        text = json.dumps(result, ensure_ascii=False, indent=2)
    except Exception as exc:
        result["measurement_errors"].append(_measurement_error(
            "serialize_report", _name, exc,
            "报告含不可直接序列化的值；已转为文本并保留完整测量错误。"))
        try:
            text = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        except Exception as fallback_exc:
            result["measurement_errors"].append(_measurement_error(
                "serialize_report", _name, fallback_exc,
                "完整报告序列化失败；输出最小可审计错误报告。"))
            text = json.dumps({
                "measured_at": result.get("measured_at"),
                "quick": result.get("quick"),
                "measurement_errors": result["measurement_errors"],
            }, ensure_ascii=False, indent=2, default=str)
    print(text)
    if out_path:
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(text + "\n")
            print("wrote", out_path)
        except Exception as exc:
            print("写入 JSON 报告失败：%s: %s"
                  % (getattr(exc, "code", None) or "INTERNAL_ERROR",
                     getattr(exc, "message", None) or str(exc)), file=sys.stderr)
            return 2

    if write_baseline:
        # **坏测量不许落基线**：阶段错误或关键项没样本都不写盘，以后每次
        # --check 都会拿坏阈值假红 ⇒ 宁可显式失败（退 2）。
        if result["measurement_errors"]:
            print("**拒绝落基线**：本轮存在 %d 个测量阶段错误（详见 measurement_errors）；"
                  "坏测量不能生成基线。" % len(result["measurement_errors"]))
            return 2
        proc_res = result.get("process") or {}
        for key in ("fast_path_auto", "cold_path_batch"):
            st = proc_res.get(key) or {}
            if not st.get("n") or st.get("median") is None:
                print("**拒绝落基线**：%s 没有有效样本（n=%s）——用坏测量生成的"
                      "基线会让以后每次 --check 都假红。修好测量再重试。"
                      % (key, st.get("n")))
                return 2
        fast_filtered = proc_res.get("fast_path_auto_without_crash_recovery") or {}
        if (fast_filtered.get("n") or 0) < 2:
            print("**拒绝落基线**：快路径剔除恢复事件后不足 2 个样本（n=%s）——"
                  "p95 基线不可信。等机器安静后重测。" % fast_filtered.get("n"))
            return 2
        if proc_res.get("fast_path_warmup_ok") is False:
            print("**拒绝落基线**：预热调用 %s 次都失败（%s）——这一轮被"
                  "一次性成本/并发干扰污染过，拿它当基线会把门禁放松。"
                  "等机器安静后重测。"
                  % (proc_res.get("fast_path_warmup_attempts"),
                     proc_res.get("fast_path_warmup_error", "")[:200]))
            return 2
        wanted = set((result.get("bigdata") or {}).get("sizes") or {})
        got = set(result["baseline"]["thresholds"].get(
            "bigdata_file_wall_ms") or {})
        if wanted - got:
            print("警告：这些规模没测到样本、**未进基线**（check 会跳过它们）：%s"
                  % sorted(wanted - got))
        try:
            _write_baseline_file(result["baseline"], baseline_path)
            print("wrote baseline", baseline_path)
        except Exception as exc:
            print("写入基线失败：%s: %s"
                  % (getattr(exc, "code", None) or "INTERNAL_ERROR",
                     getattr(exc, "message", None) or str(exc)), file=sys.stderr)
            return 2

    if check_only:
        base = None
        if os.path.exists(baseline_path):
            try:
                with open(baseline_path, "r", encoding="utf-8") as f:
                    base = json.load(f)
            except Exception as exc:
                print("读取基线失败：%s: %s"
                      % (getattr(exc, "code", None) or "INTERNAL_ERROR",
                         getattr(exc, "message", None) or str(exc)), file=sys.stderr)
                return 2
        else:
            print("没有基线文件 %s，先跑一次 --write-baseline 生成" % baseline_path)
            return 2
        try:
            passed, problems, report = check(result, base)
        except Exception as exc:
            print("护栏判定失败：%s: %s"
                  % (getattr(exc, "code", None) or "INTERNAL_ERROR",
                     getattr(exc, "message", None) or str(exc)), file=sys.stderr)
            return 2
        for line in report:
            print("  %s" % line)
        if passed:
            unexplained_slow = ((result.get("process") or {}).get(
                "crash_recovery") or {}).get("unexplained_slow_count", 0)
            if unexplained_slow:
                print("性能回归护栏：通过（但有 %d 次未解释慢样本，详见报告）"
                      % unexplained_slow)
            else:
                print("性能回归护栏：通过（硬门禁＝中位数，p95 为参考红线）")
            return 0
        print("性能回归护栏：**不通过**")
        for p in problems:
            if p.get("limit") is None:
                print("  - %s: %s" % (p["check"], p["reason"]))
            else:
                print("  - %s: 实际 %s，基线 %s，阈值 %s（%s）"
                      % (p["check"], p["actual"], p["baseline"], p["limit"],
                         p["reason"]))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())


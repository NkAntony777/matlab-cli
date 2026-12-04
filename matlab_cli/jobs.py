# -*- coding: utf-8 -*-
"""长作业（异步 job）：提交 / 状态 / 取结果 / 取消 / 列表 / 清理。

**为什么需要它**：`run --timeout` 是软超时——MATLAB 侧仍会跑完，长任务
（大数据拟合、长时间仿真）只能被 CLI 进程陪着阻塞。job 把"提交"与"取结果"
拆成两次调用：提交立刻返回 job id，之后随时 `job status` / `job result`。

**实现口径**（三入口一致）：
  - 执行体是**脱离终端的 worker 进程**（`python -m matlab_cli.jobs <id>`），
    它在进程内调 `core.dispatch`——与同步调用走**同一条**实现，
    因此 job 的结果信封与同步调用逐字同形。
  - 状态落盘在 `<状态目录>/jobs/<id>/`：`spec.json`（提交时的请求）、
    `state.json`（状态机）、`result.json`（结果信封）、`worker.log`（worker 的
    stdout/stderr，排查用）。
  - 状态机：`starting` → `running` → `succeeded`｜`failed`｜`cancelled`｜`lost`。
    `lost` = worker 进程没了却没留下结果（崩溃 / 被外部杀掉）——
    **绝不**让一个作业永远停在 `running`（读路径会按 pid 存活做对账）。

**安全口径**：
  - job id 必须匹配 `_SAFE_ID_RE`（无分隔符、无 `..`）⇒ 目录穿越无从谈起；
  - 取消走 `session.kill_pid(expect_image=...)`——杀之前核对进程镜像，
    pid 被系统复用时宁可漏杀也绝不误杀别人的进程；
  - 并发作业数有上限（`max_active_jobs`，默认 8），存储的作业数也有上限
    （`MAX_STORED_JOBS`）⇒ 起不完的作业/磁盘不会被撑爆。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime

from . import session as session_mod
from .errors import CliError

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: job id 只允许字母数字与 `-`/`_`/`.`，且必须以字母数字开头 ⇒
#: 既不可能是 `.`/`..`，也不可能含路径分隔符（目录穿越被挡在语法层）。
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

ACTIVE_STATES = ("starting", "running")
TERMINAL_STATES = ("succeeded", "failed", "cancelled", "lost")

#: 同时在跑的作业上限（防止无限起 worker 把机器/许可拖死）
DEFAULT_MAX_ACTIVE_JOBS = 8
#: 状态目录里最多保留多少个作业（超了只清**已结束**的，最老的先清）
MAX_STORED_JOBS = 200
#: `job status` 里附带的 worker 日志尾部上限（字符）
WORKER_LOG_TAIL_CHARS = 2000
#: `starting` 且始终没登记上 pid 的作业，超过这么久就按 `lost` 收口。
#: 提交进程在"起 worker"与"写 pid"之间死掉时，state.json 会永远停在
#: `starting/pid=None`；pid 未知既不能对账、purge/prune 也只清终态 ⇒ 它会
#: 永久占着一个并发名额，攒够 max_active_jobs 之后所有提交都被拒且不自愈。
STARTING_PID_GRACE_SEC = 120.0


def _now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _age_sec(stamp):
    """ISO 时间戳距今多少秒；解析不了 ⇒ None（绝不猜）。"""
    try:
        return (datetime.now().astimezone()
                - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return None


def jobs_root():
    return os.path.join(session_mod.state_dir(), "jobs")


def validate_job_id(job_id):
    """job id 的语法关（**先于**存在性判定）：非法即用法错，绝不当成路径用。"""
    # fullmatch：正则里的 `$` 会放过结尾换行（`"job-1\n"` 也能 match），
    # 用 match 等于给目录名开了个带控制字符的口子。
    if not isinstance(job_id, str) or not _SAFE_ID_RE.fullmatch(job_id):
        raise CliError(
            "USAGE_BAD_ARGUMENT",
            "非法的作业 id：%r" % (job_id,),
            path="<job-id>",
            hint="作业 id 由 `matlab-cli job submit` 返回，形如 "
                 "job-20261204120000-1a2b3c4d；只含字母数字与 -_. 且以字母数字开头")
    return job_id


def job_dir(job_id):
    return os.path.join(jobs_root(), validate_job_id(job_id))


def new_job_id():
    return "job-%s-%s" % (time.strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:8])


def _state_path(job_id):
    return os.path.join(job_dir(job_id), "state.json")


def _spec_path(job_id):
    return os.path.join(job_dir(job_id), "spec.json")


def _result_path(job_id):
    return os.path.join(job_dir(job_id), "result.json")


def log_path(job_id):
    return os.path.join(job_dir(job_id), "worker.log")


def _atomic_write_json(path, data):
    """临时文件 + os.replace：读路径永远不会看到写了一半的状态/结果。"""
    tmp = "%s.tmp-%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except ValueError as e:
        # 写了一半/被外部改坏的作业文件：明说"坏了"，绝不静默当"没有"。
        raise CliError(
            "INTERNAL_ERROR",
            "作业文件已损坏（不是合法 JSON）：%s（%s）" % (path, e),
            path=path,
            hint="确认没有别的进程在写它；必要时 `matlab-cli job purge` 清理")


def _not_found(job_id):
    return CliError(
        "JOB_NOT_FOUND",
        "没有这个作业：%s" % job_id,
        path="<job-id>",
        hint="跑 `matlab-cli job list` 看已提交的作业",
        detail={"job_id": job_id, "jobs_dir": jobs_root()})


def _load_state(job_id):
    """读状态；作业不存在 ⇒ JOB_NOT_FOUND（退 3）；状态文件坏了 ⇒ 内部错误。"""
    data = _read_json(_state_path(job_id))
    if data is None:
        if not os.path.isdir(job_dir(job_id)):
            raise _not_found(job_id)
        raise CliError(
            "INTERNAL_ERROR",
            "作业状态文件缺失：%s" % _state_path(job_id),
            path=_state_path(job_id),
            hint="该作业目录已不完整；`matlab-cli job purge` 清理后重新提交")
    if not isinstance(data, dict) or not data.get("state"):
        raise CliError(
            "INTERNAL_ERROR",
            "作业状态文件已损坏：%s" % _state_path(job_id),
            path=_state_path(job_id),
            hint="确认没有进程在写它后重试；必要时 `matlab-cli job purge`")
    return data


def _write_state(job_id, state):
    _atomic_write_json(_state_path(job_id), state)
    return state


@contextmanager
def _job_lock(job_id):
    """作业级跨进程互斥（复用 session 的 OS 级文件锁：进程死了自动释放）。

    临界区里只做"读状态 → 判 → 写状态"，**不起子进程**（kill 在锁外做）。
    作业目录不存在时**先**报 JOB_NOT_FOUND——锁文件就落在该目录里，
    不先判存在性的话，"没有这个作业"会被锁文件的 FileNotFoundError
    伪装成内部错误（退 5）。
    """
    if not os.path.isdir(job_dir(job_id)):
        raise _not_found(job_id)
    try:
        with session_mod._file_mutex(os.path.join("jobs", job_id, ".lock"),
                                     "作业 %s 的状态锁" % job_id):
            yield
    except FileNotFoundError:
        # 拿锁前后被 purge 掉了：目标状态就是"没有这个作业"。
        raise _not_found(job_id)


def max_active_jobs():
    """并发作业上限：`<状态目录>/config.json` 的 `max_active_jobs`（正整数）。"""
    path = os.path.join(session_mod.state_dir(), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = (json.load(f) or {}).get("max_active_jobs")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_MAX_ACTIVE_JOBS
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return DEFAULT_MAX_ACTIVE_JOBS
    return value


def _reconcile_locked(job_id, state):
    """worker 没了却没写终态 ⇒ 按"结果文件 > 取消标记 > 丢失"收口。"""
    if state.get("state") not in ACTIVE_STATES:
        return state
    from . import procstat
    # pid 未知（None）时 pid_state 返回 None = **未知**，绝不当成已死。
    if procstat.pid_state(state.get("pid")) is not False:
        if (state.get("state") == "starting" and not state.get("pid")):
            age = _age_sec(state.get("submitted_at"))
            if age is not None and age > STARTING_PID_GRACE_SEC:
                state["state"] = "lost"
                state["finished_at"] = state.get("finished_at") or _now()
                state["note"] = ("worker 从未登记 pid（提交进程可能在写 pid 前退出）；"
                                 "超过 %.0f 秒按 lost 收口" % STARTING_PID_GRACE_SEC)
        return state
    result = _read_json(_result_path(job_id))
    envelope = result.get("envelope") if isinstance(result, dict) else None
    if isinstance(envelope, dict):
        state["state"] = "succeeded" if envelope.get("ok") else "failed"
        state["exit_code"] = result.get("exit_code")
        state["error_code"] = (envelope.get("error") or {}).get("code")
    elif state.get("cancel_requested"):
        state["state"] = "cancelled"
    else:
        state["state"] = "lost"
    state["finished_at"] = state.get("finished_at") or _now()
    return state


def read_state(job_id):
    """读状态并对账（worker 已死 ⇒ 立刻落到终态，不会永远 `running`）。"""
    validate_job_id(job_id)
    with _job_lock(job_id):
        state = _load_state(job_id)
        fixed = _reconcile_locked(job_id, state)
        if fixed is not state:
            _write_state(job_id, fixed)
        return fixed


def read_result(job_id):
    """读结果信封；没有结果文件 ⇒ None。"""
    return _read_json(_result_path(job_id))


def has_result(job_id):
    """结果文件是否已落盘（只看存在性，不读内容）。"""
    return os.path.isfile(_result_path(job_id))


def read_spec(job_id):
    """读提交时的请求（command/positionals/options）；缺失 ⇒ {}。

    spec 只是"提交了什么"的回显：它坏了不该让 `job status` 整个失败
    （状态本身还在，得让人查得到），所以坏掉时如实带一个 unreadable 标记。
    """
    try:
        data = _read_json(_spec_path(job_id))
    except CliError as e:
        return {"unreadable": True, "error_code": e.code,
                "error_message": e.message}
    return data if isinstance(data, dict) else {}


def _iter_job_ids():
    try:
        names = os.listdir(jobs_root())
    except OSError:
        return []
    return sorted(n for n in names if _SAFE_ID_RE.fullmatch(n)
                  and os.path.isdir(os.path.join(jobs_root(), n)))


def list_states():
    """所有作业的状态（已对账）；单个作业读不出来时给出可判定条目而非整体失败。"""
    out = []
    for job_id in _iter_job_ids():
        try:
            out.append(read_state(job_id))
        except CliError as e:
            out.append({"job_id": job_id, "state": "unreadable",
                        "error_code": e.code, "error_message": e.message})
    out.sort(key=lambda s: s.get("submitted_at") or "", reverse=True)
    return out


def ensure_capacity():
    """在跑作业数到顶就显式拒绝（退 4），绝不"先收下再排队"。"""
    states = list_states()
    active = [s for s in states if s.get("state") in ACTIVE_STATES]
    limit = max_active_jobs()
    if len(active) >= limit:
        raise CliError(
            "JOB_LIMIT_EXCEEDED",
            "在跑的作业已达上限 %d 个（%s）" % (limit, ", ".join(
                s.get("job_id") for s in active)),
            hint="先 `matlab-cli job cancel <id>` 或等它们跑完；"
                 "上限可用 <状态目录>/config.json 的 max_active_jobs 调整",
            detail={"active": len(active), "limit": limit,
                    "job_ids": [s.get("job_id") for s in active]})
    return states


def _remove_job_dir(job_id):
    """真删掉才返回 True。

    `rmtree(ignore_errors=True)` 之后无条件记"已清掉"是谎报：Windows 上只要
    别的进程还占着 `<jobdir>/.lock`（`job status` / `job cancel` 的锁）或
    `worker.log`，rmtree 会**部分**失败并留下一个残目录 ⇒ `job list` 永久
    unreadable、purge 再也删不掉，而输出还在说"已清掉"。
    """
    path = job_dir(job_id)
    try:
        shutil.rmtree(path)
    except OSError:
        return False
    return not os.path.exists(path)


def prune(keep=MAX_STORED_JOBS):
    """存储超限时清掉**已结束**作业里最老的一批（正在跑的绝不动）。"""
    states = list_states()
    if len(states) <= keep:
        return []
    finished = [s for s in states if s.get("state") in TERMINAL_STATES]
    finished.sort(key=lambda s: s.get("submitted_at") or "")
    removed = []
    for state in finished[:len(states) - keep]:
        job_id = state.get("job_id")
        if not job_id:
            continue
        if _remove_job_dir(job_id):
            removed.append(job_id)
    return removed


def spawn_worker(job_id):
    """起一个脱离终端的 worker（不继承控制台、不吃调用方的 stdin）。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [p for p in [PROJECT_ROOT, env.get("PYTHONPATH", "")] if p]).strip(os.pathsep)
    cmd = [sys.executable, "-m", "matlab_cli.jobs", job_id]
    os.makedirs(job_dir(job_id), exist_ok=True)
    log = open(log_path(job_id), "ab")
    try:
        if os.name == "nt":
            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：不受调用方 Ctrl+C 影响
            kwargs = {"creationflags": 0x00000008 | 0x00000200, "close_fds": True}
        else:
            kwargs = {"start_new_session": True, "close_fds": True}
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=log, env=env, **kwargs)
    finally:
        log.close()


def submit(command, positionals, options):
    """登记作业并起 worker；返回初始状态（已带 pid）。"""
    job_id = new_job_id()
    directory = job_dir(job_id)
    os.makedirs(directory, exist_ok=True)
    spec = {"job_id": job_id, "command": command,
            "positionals": list(positionals or []),
            "options": dict(options or {}), "submitted_at": _now()}
    _atomic_write_json(_spec_path(job_id), spec)
    state = {"job_id": job_id, "state": "starting", "pid": None,
             "submitted_at": spec["submitted_at"], "started_at": None,
             "finished_at": None, "exit_code": None, "error_code": None,
             "cancel_requested": False, "command": command,
             "positionals": spec["positionals"]}
    _write_state(job_id, state)
    try:
        proc = spawn_worker(job_id)
    except OSError as e:
        state.update(state="failed", finished_at=_now(),
                     error_code="INTERNAL_ERROR",
                     note="worker 启动失败：%s" % e)
        _write_state(job_id, state)
        raise CliError(
            "INTERNAL_ERROR",
            "作业 worker 启动失败：%s" % e,
            path="<job-id>",
            detail={"job_id": job_id, "error": str(e)},
            hint="确认 python 可执行、状态目录可写、进程数没到系统上限")
    state["pid"] = proc.pid
    # worker 可能已经抢先写过 running/终态，并发的 `job cancel` 也可能已经落了
    # cancel_requested —— 拿自己内存里的旧 dict 整份盖回去就是 lost update
    # （取消被静默抹掉、started_at 丢失）。锁内重读，只补 pid。
    with _job_lock(job_id):
        current = _load_state(job_id)
        current["pid"] = proc.pid
        return _write_state(job_id, current)


def cancel(job_id):
    """取消作业。返回 (终态, 是否真的杀掉了 worker)。

    已经结束 ⇒ 原样返回终态（调用方据此给 warning，而不是假装取消成功）。
    """
    validate_job_id(job_id)
    with _job_lock(job_id):
        state = _load_state(job_id)
        if state.get("state") in TERMINAL_STATES:
            return state, None
        state["cancel_requested"] = True
        _write_state(job_id, state)
        pid = state.get("pid")
    killed = False
    if pid:
        from . import procstat
        if procstat.pid_state(pid) is False:
            killed = True          # 已经没了：目标状态已达成
        else:
            # 杀之前核对镜像名：pid 被系统复用时宁可漏杀也不误杀别人的进程。
            killed = session_mod.kill_pid(pid, expect_image=("python", "matlab-cli"))
        if killed:
            # taskkill 返回时进程可能还没从系统进程表里消失；等它真死，
            # 否则紧接着的对账会把"刚杀掉"误判成"还在跑"⇒ 谎报取消失败。
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if procstat.pid_state(pid) is False:
                    break
                time.sleep(0.05)
    with _job_lock(job_id):
        state = _load_state(job_id)
        if state.get("state") in ACTIVE_STATES:
            _write_state(job_id, _reconcile_locked(job_id, state))
        return state, killed


def purge():
    """清掉所有**已结束**作业（正在跑的保留）。返回 (removed, kept)。"""
    removed, kept = [], []
    for state in list_states():
        job_id = state.get("job_id")
        if not job_id or state.get("state") not in TERMINAL_STATES:
            kept.append(job_id)
            continue
        if _remove_job_dir(job_id):
            removed.append(job_id)
        else:
            kept.append(job_id)
    return removed, [k for k in kept if k]


def worker_log_tail(job_id, max_chars=WORKER_LOG_TAIL_CHARS):
    path = log_path(job_id)
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max(0, int(max_chars)) * 4))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:] if max_chars else ""


def _run_spec(spec):
    """worker 的执行体：进程内调 dispatch（与同步调用同一条实现）。"""
    from . import core
    from .envelope import err_envelope
    try:
        return core.dispatch(spec.get("command") or "run",
                             spec.get("positionals") or [],
                             spec.get("options") or {})
    except BaseException as e:  # 含 SystemExit/KeyboardInterrupt：必须留下可判定终态
        return err_envelope(CliError("INTERNAL_ERROR", "作业执行器异常：%s" % e)), 5


def worker_main(argv=None):
    """`python -m matlab_cli.jobs <job-id>`：跑完一个作业并写下结果与终态。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        sys.stderr.write("用法：python -m matlab_cli.jobs <job-id>\n")
        return 2
    job_id = validate_job_id(argv[0])
    spec = _read_json(_spec_path(job_id)) or {}
    with _job_lock(job_id):
        state = _load_state(job_id)
        if state.get("cancel_requested"):
            # 提交后立刻被取消：一次都不跑，如实标成 cancelled。
            state.update(state="cancelled", finished_at=_now())
            _write_state(job_id, state)
            return 0
        state.update(state="running", pid=os.getpid(),
                     started_at=state.get("started_at") or _now())
        _write_state(job_id, state)
    payload, exit_code = _run_spec(spec)
    with _job_lock(job_id):
        _atomic_write_json(_result_path(job_id),
                           {"envelope": payload, "exit_code": int(exit_code),
                            "finished_at": _now()})
        state = _load_state(job_id)
        if state.get("state") in ACTIVE_STATES:
            state.update(
                state="succeeded" if payload.get("ok") else "failed",
                exit_code=int(exit_code),
                error_code=(payload.get("error") or {}).get("code"),
                finished_at=_now())
            _write_state(job_id, state)
    return 0


if __name__ == "__main__":  # pragma: no cover - 由 spawn_worker 起
    sys.exit(worker_main())

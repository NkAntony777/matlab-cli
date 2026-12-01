# -*- coding: utf-8 -*-
r"""共享会话登记表 + 许可排队锁 + 孤儿 MATLAB 进程回收。

为什么需要（均为本机实测）：
  1. 引擎宿主进程退出后，MATLAB.exe（-layeredTransport）**仍会残留**并占住单用户许可。
     修法：backend.stop() 显式退出 + 等 pid 消失 + 兜底强杀。
  2. `matlab -r` 在 Windows 上是"发射后不管"，会留下后台 MATLAB（本工具不使用 -r）。
  3. 共享会话的**持有进程**退出时，atexit 的 eng.exit() 会把 MATLAB 一起带走
     ⇒ 持有者必须常驻；`session start --detached` 就是为此提供的。

v1 固化的五件事：
  A. **命名**：会话名 = MATLAB 官方 shareEngine 名（`MATLAB_<pid>`），
     本 CLI 另外登记一个稳定别名（`alias`，默认 `default`）方便 Agent 记。
  B. **超时**：单次调用 `--timeout`（软超时）+ 会话空闲回收 `--idle-timeout`。
  C. **空闲自动回收**：holder 进程盯着 `last_used_at`，空闲超过阈值就自杀
     （会话寿命 = holder 寿命，这是设计，不是 bug）。
  D. **并发上限**：本机单用户许可只允许有限个并发会话；超限报
     SESSION_LIMIT_EXCEEDED（退出码 4），**不静默排队或抢占**。
  E. **崩溃后自愈**：holder 崩了 / MATLAB 崩了 / 锁文件留下孤儿
     —— 各自有确定的检测与恢复路径（见 `heal` 与 `gc`）。

纪律：登记表**只记录我们自己启动的会话**，`gc` 绝不碰用户自己开的 MATLAB Desktop。
"""

import errno
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .errors import CliError

#: 会话空闲回收的默认阈值（秒）
DEFAULT_IDLE_TIMEOUT_SEC = 1800
#: 本机默认并发会话上限（单用户许可）
DEFAULT_MAX_SESSIONS = 1
#: 默认排队超时（秒）——许可并发排队超时要给可判定错误
DEFAULT_QUEUE_TIMEOUT_SEC = 30.0

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def state_dir():
    r"""会话状态目录（登记表 + 锁文件）。

    解析顺序：
      1. `MATLAB_CLI_HOME` 环境变量
      2. D 盘可用时：D 盘根下的 `dev\state\matlab-cli`（本机有"不得落 C 盘"的纪律）
      3. `~\.matlab-cli`（跨平台兜底）
    """
    env = os.environ.get("MATLAB_CLI_HOME")
    if env:
        return os.path.abspath(env)
    d = os.path.join("D:", os.sep, "dev", "state", "matlab-cli")
    try:
        if os.path.isdir("D:\\") or os.path.exists("D:" + os.sep):
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".probe")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return d
    except OSError:
        pass
    home = os.path.join(os.path.expanduser("~"), ".matlab-cli")
    os.makedirs(home, exist_ok=True)
    return home


def registry_path():
    return os.path.join(state_dir(), "sessions.json")


def lock_path(session_name):
    safe = str(session_name).replace(os.sep, "_").replace(":", "_")
    return os.path.join(state_dir(), "lock-%s.lock" % safe)


# ---------------------------------------------------------------- 登记表

def _load_unlocked():
    """读取登记表；调用方必须持有 _registry_lock。"""
    path = registry_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise CliError(
            "INTERNAL_ERROR",
            "读取会话登记表失败：%s" % exc,
            path=path,
            detail={"path": path, "last_error": str(exc)},
            hint="检查状态目录与 sessions.json 的访问权限；"
                 "外部进程占用文件时请先释放句柄再重试") from exc
    except ValueError:
        return []


@contextmanager
def _registry_lock():
    """登记表跨进程排他锁（Windows msvcrt / POSIX fcntl）。

    锁文件常驻、只锁 1 字节；进程崩溃时由操作系统自动释放。登记表的每次
    读-改-写都必须在锁内完成，否则并行进程会互相覆盖更新。
    """
    d = state_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "sessions.registry.lock")
    with open(path, "a+b") as f:
        if os.name == "nt":
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"\0")
                f.flush()
            f.seek(0)
            # LK_LOCK 在 Windows 上只重试约 10 秒，高压竞争会抛
            # EDEADLK；这里用非阻塞锁短轮询，临界区仅一次 JSON 读写。
            deadline = time.monotonic() + 30.0
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN,
                                         errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise CliError(
                            "INTERNAL_ERROR",
                            "等待会话登记表锁超时（30 秒）",
                            hint="检查是否有进程卡在登记表写入；锁会在进程退出后自动释放")
                    time.sleep(0.005)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


REGISTRY_REPLACE_RETRY_SEC = 3.0


def _load():
    """读取登记表；与写路径共用跨进程锁，避免读到替换中的文件。"""
    with _registry_lock():
        return _load_unlocked()


def _save_unlocked(items):
    d = state_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "sessions.json")
    tmp = None
    try:
        # 唯一临时名避免两个写入者的临时文件互相覆盖；同目录保证 replace 原子性。
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=d,
                prefix="sessions.json.%d." % os.getpid(),
                suffix=".tmp", delete=False) as f:
            tmp = f.name
            json.dump(items, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        deadline = time.monotonic() + REGISTRY_REPLACE_RETRY_SEC
        attempts = 0
        while True:
            attempts += 1
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                # 外部读者未合作持句柄时，Windows 会拒绝 replace；只重试此类错误。
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CliError(
                        "INTERNAL_ERROR",
                        "写入会话登记表被占用，重试 %.1f 秒后仍失败"
                        % REGISTRY_REPLACE_RETRY_SEC,
                        path=path,
                        detail={"path": path, "attempts": attempts,
                                "last_error": str(exc)},
                        hint="可能有外部进程持有 sessions.json 的读句柄；"
                             "关闭占用该文件的程序后重试") from exc
                time.sleep(min(0.01 * attempts, remaining))
    finally:
        if tmp is not None:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _save(items):
    """直接替换登记表（测试/维护入口）；同样受跨进程锁保护。"""
    with _registry_lock():
        _save_unlocked(items)


def _update(mutator):
    """原子读-改-写。mutator 返回 (changed, result)。"""
    with _registry_lock():
        items = _load_unlocked()
        changed, result = mutator(items)
        if changed:
            _save_unlocked(items)
        return result


def _update_session(session_name, values=None, remove=()):
    values = values or {}

    def mutate(items):
        changed = False
        for it in items:
            if it.get("session") != session_name:
                continue
            for key, value in values.items():
                it[key] = value
                changed = True
            for key in remove:
                if key in it:
                    it.pop(key, None)
                    changed = True
        return changed, None

    return _update(mutate)


def upsert_entry(entry):
    """原子插入/替换一个登记项（holder 启动路径共用）。"""
    entry = dict(entry)

    def mutate(items):
        items[:] = [i for i in items if i.get("session") != entry.get("session")]
        items.append(entry)
        return True, items[-1]

    return _update(mutate)


def register(session_name, matlab_pid=None, owner_pid=None, holder_pid=None,
             detached=False, alias=None, idle_timeout_sec=None, ready=False,
             exit_after_call=False):
    """登记一个会话。同名会话会被替换。

    `exit_after_call` = "用完即回收"：服务完一次调用就退出（holder 主循环
    里判定）。登记时就写死，`session list` 因此能如实显示它。
    """
    now = time.time()
    entry = {
        "session": session_name,
        "alias": alias or "default",
        "matlab_pid": matlab_pid,
        "owner_pid": owner_pid if owner_pid is not None else os.getpid(),
        "holder_pid": holder_pid if holder_pid is not None else (
            owner_pid if owner_pid is not None else os.getpid()),
        "detached": bool(detached),
        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "last_used_at": now,
        # "用完即回收"：服务完一次调用就退出（holder 主循环判定）
        "exit_after_call": bool(exit_after_call),
        "idle_timeout_sec": idle_timeout_sec if idle_timeout_sec is not None
                            else DEFAULT_IDLE_TIMEOUT_SEC,
        "state": "running",
        # **就绪信号**：holder 把所有准备做完（加路径、起请求服务端、清缓存）
        # 之后才置 true；客户端只等 ready 的会话 ⇒ 不会撞上 holder 的初始化。
        "ready": bool(ready),
    }
    return upsert_entry(entry)


def is_orphan(session_name):
    """会话是不是**孤儿**（holder 进程已死，MATLAB 还活着）？

    孤儿会话连上去会得到莫名其妙的引擎错误
    （实测：报 "MATLAB 调用失败：Unknown exception"）——
    因为它已经被本 CLI 的稳定性测试/崩溃演练杀掉了 holder。
    """
    for it in _load():
        if it.get("session") == session_name:
            hp = it.get("holder_pid")
            if hp and not pid_alive(hp):
                return True
    return False


def set_ready(session_name):
    """标记会话**已就绪**（holder 的准备工作全部做完）。"""
    _update_session(session_name, {"ready": True})


def unregister(session_name):
    def mutate(items):
        kept = [i for i in items if i.get("session") != session_name]
        changed = len(kept) != len(items)
        items[:] = kept
        return changed, None

    _update(mutate)


def list_registered():
    return _load()


def touch(session_name):
    """刷新会话的 `last_used_at`（空闲回收判定用它，**不是** registered_at）。

    调用口径（P1-2 修复后由 core._execute 落实）：
      - **每次调用结束都刷新**——成功与失败都算"最近使用"。
        失败调用同样说明会话在被使用（甚至可能正卡在一次长计算里）；
        口径是"距最近一次调用结束"，不是"距最近一次成功调用"。
      - 会话不存在时是**空操作**（不报错）：自起引擎 / batch / runmat /
        fake 后端没有登记会话，本就无需刷新。
      - 刷新失败（如状态目录不可写）时调用方按 best-effort 处理：
        宁可时间戳旧一点，也绝不让一次成功的 MATLAB 调用因此失败。
    """
    _update_session(session_name, {"last_used_at": time.time()})


def idle_seconds(entry):
    last = entry.get("last_used_at") or entry.get("registered_at_epoch") or 0
    if not last:
        return 0.0
    return max(0.0, time.time() - float(last))


def idle_remaining(entry):
    limit = entry.get("idle_timeout_sec")
    if not limit:
        return None
    return max(0.0, float(limit) - idle_seconds(entry))


def session_count():
    return len(_load())


def check_session_limit(max_sessions=None):
    """并发会话数上限检查。超限 -> SESSION_LIMIT_EXCEEDED（退出码 4）。"""
    limit = max_sessions if max_sessions is not None else DEFAULT_MAX_SESSIONS
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise CliError("USAGE_BAD_ARGUMENT", "会话上限必须是整数：%s" % max_sessions)
    current = session_count()
    if current >= limit:
        raise CliError(
            "SESSION_LIMIT_EXCEEDED",
            "已有 %d 个会话在跑，本机上限是 %d（单用户许可不允许更多）"
            % (current, limit),
            detail={"current": current, "limit": limit,
                    "sessions": [i.get("session") for i in _load()]},
            hint="先 `matlab-cli session stop` 掉闲置会话，或用 `--max-sessions` 调高上限",
        )


# ---------------------------------------------------------------- 共享会话

def driver_fingerprint(driver_dir):
    """驱动目录（MATLAB 侧 .m）的指纹。

    常驻会话会**缓存** MATLAB 函数定义；开发者改了驱动 .m 之后，
    缓存里的旧定义还在跑 ⇒ 必须能检测到并让 MATLAB 清缓存。
    """
    import hashlib
    h = hashlib.sha256()
    try:
        names = sorted(n for n in os.listdir(driver_dir) if n.endswith(".m"))
    except OSError:
        return None
    for n in names:
        p = os.path.join(driver_dir, n)
        try:
            hh = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    hh.update(chunk)
            h.update(n.encode("utf-8"))
            h.update(hh.digest())
        except OSError:
            continue
    return h.hexdigest()


def find_shared_sessions():
    """本机所有共享 MATLAB 会话名（官方 shareEngine 名）。

    没有装 matlabengine 时返回空列表（不是错误）。
    """
    try:
        import matlab.engine as engmod
        return list(engmod.find_matlab())
    except Exception:
        return []


def cached_matlab_info(session_name):
    """取会话登记时缓存的 MATLAB 环境信息（避免每次 attach 都做 5 次 feval）。

    只在**附着**时用；doctor 走实时检查。缓存可能过期——这是明确的取舍：
    版本/许可的权威口径是 `doctor`。
    """
    for it in _load():
        if it.get("session") == session_name:
            info = it.get("matlab_info")
            if isinstance(info, dict) and info:
                return dict(info)
    return None


def any_daemon_endpoint():
    """取任意一个**活着的**常驻会话的请求服务端端点。

    刻意**不做**进程存活检查（那要起 tasklist 子进程，~200 ms，
    会直接吃掉快路径的收益）：端点失效时客户端连不上会立刻降级，
    比在这里探活便宜得多。
    """
    for it in _load():
        ep = it.get("daemon_endpoint")
        if ep and ep.get("port"):
            out = dict(ep)
            out["session"] = it.get("session")
            return out
    return None


def daemon_endpoint(session_name):
    for it in _load():
        if it.get("session") == session_name:
            ep = it.get("daemon_endpoint")
            if ep and ep.get("port"):
                out = dict(ep)
                out["session"] = session_name
                return out
    return None


def set_daemon_endpoint(session_name, endpoint):
    _update_session(session_name, {"daemon_endpoint": dict(endpoint or {})})


def clear_daemon_endpoint(session_name):
    _update_session(session_name, remove=("daemon_endpoint",))


def sessions_missing_endpoint():
    # 登记表里**没有**请求服务端端点的会话（P1-11）。
    # 这些会话让 auto 路径拿不到快路径：回落到引擎附着（实测 712 ms/次
    # vs 快路径 220 ms，劣化 3.23×）。core._execute 据此发显式告警
    # （SESSION_ENDPOINT_LOST），不再无提示永久降速。
    # 只读 + 轻量探活（只对丢端点的会话查 pid，通常 0-1 个）。
    out = []
    for it in _load():
        ep = it.get("daemon_endpoint")
        if ep and ep.get("port"):
            continue
        out.append({
            "session": it.get("session"),
            "alias": it.get("alias"),
            "ready": bool(it.get("ready")),
            "holder_alive": pid_alive(it.get("holder_pid")),
            "matlab_alive": pid_alive(it.get("matlab_pid")),
        })
    return out


def set_stop_servicehost(session_name, flag=True):
    # 「会话结束即停 MathWorks Service Host」开关（默认关，显式开启）。
    # 记在登记表里：holder 空闲回收/exit-after-call 时也读同一口径。
    _update_session(session_name, {"stop_servicehost": bool(flag)})

def cap_listing_fingerprint(cap_dir, shallow=False):
    """能力目录的**结构**指纹（文件相对路径 + 包目录）。

    只看结构不看内容：内容变了不需要 rehash（函数缓存由驱动指纹管），
    但**新增了文件或 +包目录**必须 rehash，否则 MATLAB 看不见它们。

    :param shallow: True = 只扫**当前层**（但照样进 +包目录），
        与 discovery.scan_dir 对"当前工作目录"的规则一致。
        **必须**用它处理当前工作目录：否则一个上层工作区目录会被
        **递归**走一遍——实测每次请求多花 ~3.7 s，快路径直接废掉。
    """
    import hashlib
    h = hashlib.sha256()
    try:
        for dirpath, dirnames, filenames in os.walk(cap_dir):
            if shallow:
                # 与 discovery.scan_dir 一致：浅扫时只进 +包目录
                dirnames[:] = sorted(d for d in dirnames if d.startswith("+"))
            dirnames.sort()
            rel_dir = os.path.relpath(dirpath, cap_dir)
            for nm in sorted(filenames):
                if nm.endswith(".m"):
                    h.update(os.path.join(rel_dir, nm).encode("utf-8"))
                    h.update(b"\x00")
            for nm in sorted(dirnames):
                if nm.startswith("+"):
                    h.update(os.path.join(rel_dir, nm).encode("utf-8"))
                    h.update(b"\x00")
    except OSError:
        return None
    return h.hexdigest()


def cached_cap_fingerprint(session_name):
    for it in _load():
        if it.get("session") == session_name:
            return it.get("cap_fingerprint")
    return None


def set_cap_fingerprint(session_name, fingerprint):
    _update_session(session_name, {"cap_fingerprint": fingerprint})


def cached_driver_fingerprint(session_name):
    for it in _load():
        if it.get("session") == session_name:
            return it.get("driver_fingerprint")
    return None


def set_driver_fingerprint(session_name, fingerprint):
    _update_session(session_name, {"driver_fingerprint": fingerprint})


def set_cached_matlab_info(session_name, info):
    _update_session(session_name, {"matlab_info": info})


def set_exit_after_call(session_name, flag=True):
    _update_session(session_name, {"exit_after_call": bool(flag)})


def spawn_holder(alias="default", idle_timeout_sec=DEFAULT_IDLE_TIMEOUT_SEC,
                 exit_after_call=False):
    """拉起一个脱离终端的 holder 进程（会话的"房东"）。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [p for p in [PROJECT_ROOT, env.get("PYTHONPATH", "")] if p]).strip(os.pathsep)
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    cmd = [sys.executable, "-m", "matlab_cli", "session", "start", "--hold",
           "--alias", str(alias), "--idle-timeout", str(idle_timeout_sec)]
    if exit_after_call:
        cmd.append("--exit-after-call")
    # holder 的 stdout/stderr 落到日志文件：**失败要能查**（DEVNULL 会把
    # MATLAB 的报错吃掉，排查问题时什么线索都没有）
    log_dir = state_dir()
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "holder.log")
    log = open(log_path, "a", encoding="utf-8")
    return subprocess.Popen(cmd, stdout=log, stderr=log,
                            env=env, creationflags=flags, close_fds=True)


def holder_log_tail(max_chars=4000):
    """只读当前 HOME 的 holder.log 尾部，供启动失败诊断。"""
    path = os.path.join(state_dir(), "holder.log")
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            # UTF-8 最多 4 字节/字符；从足够远的尾部读取，再按字符截断。
            f.seek(max(0, size - max(0, int(max_chars)) * 4))
            limit = max(0, int(max_chars))
            text = f.read().decode("utf-8", errors="replace")
            return text[-limit:] if limit else ""
    except OSError:
        return ""


def wait_for_new_session(before, proc, timeout_sec=180):
    """等 holder 就绪（会话出现在登记表里）。失败 -> 可判定错误。"""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        for it in list_registered():
            if it.get("session") not in before and it.get("ready"):
                return dict(it)
        if proc.poll() is not None:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "会话 holder 进程已退出（返回码 %s）" % proc.returncode,
                detail={"holder_log_tail": holder_log_tail()},
                hint="先用 `matlab-cli doctor` 看 MATLAB 与许可状态")
        time.sleep(0.2)
    raise CliError(
        "BACKEND_UNAVAILABLE",
        "共享会话启动超时（%d 秒）" % timeout_sec,
        hint="先用 `matlab-cli doctor` 看 MATLAB 与许可状态")


def ensure_session(alias="default", idle_timeout_sec=DEFAULT_IDLE_TIMEOUT_SEC,
                   max_sessions=None, timeout_sec=180):
    """**确保有一个可用的共享会话**（没有就自动起一个）。

    这是"免预热"的关键：用户第一次跑 `matlab-cli run ...` 也不该付 16 秒。

    - **幂等**：已有会话直接复用；
    - **并发安全**：用启动锁串行化——多个进程同时来，只有一个真的起，
      其余等锁后复用同一个会话；
    - **失败可判定**：起不来抛 BACKEND_UNAVAILABLE（带原因），
      调用方可以据此降级并**如实标注** mode。

    :return: (session_name, how) —— how ∈ {"existing", "started"}
    """
    names = find_shared_sessions()
    if names:
        return names[0], "existing"
    lock = SessionLock("__session_start__", timeout_sec=timeout_sec)
    lock.acquire()
    try:
        names = find_shared_sessions()          # 拿到锁后再查一次（双检）
        if names:
            return names[0], "existing"
        # **先自愈**：登记里可能留着已经死掉的会话（holder 崩了 / 被 stop 过）。
        # 不清掉的话 check_session_limit 会误判"会话数超限"，
        # 于是自动拉起失败、每次调用都退回 15 s 的自起引擎 —— 必须避免。
        try:
            heal()
        except Exception:
            pass
        check_session_limit(max_sessions)
        before = set(i.get("session") for i in list_registered())
        proc = spawn_holder(alias, idle_timeout_sec)
        entry = wait_for_new_session(before, proc, timeout_sec)
        entry["holder_pid"] = proc.pid
        entry["detached"] = True
        upsert_entry(entry)
        return entry.get("session"), "started"
    finally:
        lock.release()


# ---------------------------------------------------------------- 进程工具

def matlab_pids():
    """当前所有 MATLAB.exe 进程号集合（用来做"启动前后差分"）。"""
    pids = set()
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq MATLAB.exe", "/NH", "/FO", "CSV"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        for line in out.stdout.decode("utf-8", errors="replace").splitlines():
            if "MATLAB.exe" in line and '"' in line:
                parts = line.split('","')
                if len(parts) > 1 and parts[1].strip().isdigit():
                    pids.add(int(parts[1].strip()))
    except Exception:
        pass
    return pids


def pid_alive(pid):
    """任意进程是否存在（不限镜像名）。"""
    if not pid:
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % int(pid), "/NH", "/FO", "CSV"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        text = out.stdout.decode("utf-8", errors="replace")
        return str(pid) in text and "INFO: No tasks" not in text
    except Exception:
        return False


def wait_gone(pid, timeout=15.0, interval=0.25):
    """等 pid 消失；返回是否已消失。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(interval)
    return not pid_alive(pid)


def kill_pid(pid):
    """强杀 pid 及其子进程（只用于我们自己启动的 MATLAB / holder）。"""
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 许可排队锁

class SessionLock(object):
    """同机多实例抢同一个 MATLAB 会话时的**排队锁**。

    共享 MATLAB 是**串行执行**的：多个调用同时打进去不会并行加速，
    但也不会互相破坏。锁的作用是让它们**有序**排队，并且：
      - 排到 -> 正常执行；
      - 排队超时 -> **可判定错误** SESSION_QUEUE_TIMEOUT（退出码 6），
        绝不无限期挂着，也绝不假装"已经拿到"。
    """

    def __init__(self, session_name, timeout_sec=DEFAULT_QUEUE_TIMEOUT_SEC):
        self.session_name = session_name
        self.timeout_sec = float(timeout_sec)
        self.path = lock_path(session_name)
        self.acquired = False

    def _try_acquire(self):
        os.makedirs(state_dir(), exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        except OSError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(), "at": time.time()}))
        self.acquired = True
        return True

    def _break_if_stale(self):
        """锁的持有者已死 -> 崩锁自愈（否则死进程会永久占住会话）。"""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            holder = data.get("pid")
        except (OSError, ValueError):
            holder = None
        if holder and pid_alive(holder):
            return False
        try:
            os.remove(self.path)
        except OSError:
            pass
        return True

    def acquire(self):
        deadline = time.time() + self.timeout_sec
        waited = 0.0
        while True:
            if self._try_acquire():
                self.waited = waited
                return self
            self._break_if_stale()
            if time.time() >= deadline:
                raise CliError(
                    "SESSION_QUEUE_TIMEOUT",
                    "等待共享会话 %s 的许可排队超时（%.1f 秒）"
                    % (self.session_name, self.timeout_sec),
                    path=self.session_name,
                    detail={"session": self.session_name,
                            "timeout_sec": self.timeout_sec,
                            "waited_sec": round(waited, 3)},
                    hint="同一时刻只有一个调用能占用共享会话；"
                         "调大 `--queue-timeout` 或改用独立进程后端（`--backend batch`）",
                )
            time.sleep(0.05)
            waited = time.time() - (deadline - self.timeout_sec)

    def release(self):
        if self.acquired:
            try:
                os.remove(self.path)
            except OSError:
                pass
            self.acquired = False

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()
        return False


def lock_holders():
    """当前所有锁的持有者 pid（诊断用）。"""
    out = {}
    try:
        names = os.listdir(state_dir())
    except OSError:
        return out
    for nm in names:
        if not nm.startswith("lock-") or not nm.endswith(".lock"):
            continue
        p = os.path.join(state_dir(), nm)
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            out[nm] = data.get("pid")
        except (OSError, ValueError):
            out[nm] = None
    return out


# ---------------------------------------------------------------- 自愈与回收

def heal():
    """崩溃后自愈：把**状态与现实不符**的登记项修正掉。

    两种典型崩溃：
      - holder 进程没了，但 MATLAB 还活着 -> MATLAB 成了孤儿，必须回收
        （否则它占着单用户许可，下一次 start 会失败）。
      - MATLAB 没了，但 holder 还活着 -> 会话已死，注销它并让 holder 退出。

    :return: 报告 dict
    """
    report = {"checked": [], "reaped": [], "stale_removed": [], "locks_broken": []}
    self_pid = os.getpid()
    for item in _load():
        report["checked"].append(item.get("session"))
        mp = item.get("matlab_pid")
        hp = item.get("holder_pid")
        # 安全阀：**绝不杀自己**（登记表里的 pid 理论上只会是 MATLAB/holder，
        # 但一旦被误登记成当前进程，自愈就变成自杀）
        if mp == self_pid or hp == self_pid:
            continue
        matlab_alive = pid_alive(mp)
        holder_alive = pid_alive(hp)
        if not matlab_alive and holder_alive:
            # MATLAB 死了 -> 会话死 -> 通知 holder（它会自杀并注销）
            kill_pid(hp)
            report["stale_removed"].append(item.get("session"))
        elif matlab_alive and not holder_alive:
            # holder 死了 -> MATLAB 成孤儿 -> 回收它
            kill_pid(mp)
            report["reaped"].append(mp)
        if not matlab_alive and not holder_alive:
            report["stale_removed"].append(item.get("session"))
    # 死进程留下的锁 -> 打断
    for nm, pid in lock_holders().items():
        if pid is None or not pid_alive(pid):
            try:
                os.remove(os.path.join(state_dir(), nm))
                report["locks_broken"].append(nm)
            except OSError:
                pass
    # 清掉已经不在的登记项（锁内重读，避免删掉并行进程刚写入的新项）
    with _registry_lock():
        alive = [i for i in _load_unlocked()
                 if pid_alive(i.get("matlab_pid")) or pid_alive(i.get("holder_pid"))]
        _save_unlocked(alive)
    return report

# ---------------------------------------------------------------- 端点自愈
#
# 「会话在、请求服务端端点没了」是**自愈**要处理的场景（B8-b）：
#   · 端点没了 ⇒ 走不了快路径（daemon-socket）；
#   · 重建会话能拿回端点 ⇒ 恢复 ~220 ms 的快路径；
#   · 重建不起来 ⇒ 必须给**可判定错误**（退出码 4），绝不静默挂住。
#
# **归属纪律（本节所有动作的前提）**：
#   共享会话是**机器级**的：别处 HOME 起的、用户自己 shareEngine 起的，
#   都可能是**别人正在用**的。所以：
#     · 只有**本 HOME 登记表里**的会话才算是"我们的"，才可以被重建/终止；
#     · 别人的会话**绝不动**（哪怕它正好挡在前面）；
#     · 机器上别人占着单用户许可时，重建会失败 —— 那是**可判定失败**，
#       不是我们去抢别人的许可。


def pid_from_session_name(session_name):
    """从共享会话名 MATLAB_<pid> 里解析出 MATLAB 进程 pid。"""
    try:
        tail = str(session_name).rsplit("_", 1)[-1]
        return int(tail) if tail.isdigit() else None
    except (ValueError, IndexError):
        return None


def entry_of(session_name):
    """本 HOME 登记表里的某个会话登记项（没有则 None）。"""
    for it in _load():
        if it.get("session") == session_name:
            return it
    return None


def owned_sessions():
    """**我们自己的**会话（本 HOME 登记过的那些）。

    别人的会话不在这里 ⇒ 任何"重建/终止"都以本表为准 ⇒ **绝不误杀他人会话**。
    """
    return list(_load())


def sessions_without_endpoint():
    """本 HOME 里"会话在、请求服务端端点没了"的会话登记项。"""
    out = []
    for it in _load():
        ep = it.get("daemon_endpoint") or {}
        if ep.get("port"):
            continue
        out.append(it)
    return out


def wait_for_ready(session_name, timeout_sec=30.0, interval=0.2):
    """等某个会话 ready（holder 把准备工作做完）。返回登记项或 None。

    holder 进程没了 ⇒ 永远不会 ready ⇒ 立刻返回 None（不空等）。
    """
    deadline = time.monotonic() + float(timeout_sec)
    while time.monotonic() < deadline:
        entry = entry_of(session_name)
        if entry is None:
            return None
        if entry.get("ready"):
            return entry
        hp = entry.get("holder_pid")
        if hp and not pid_alive(hp):
            return None
        time.sleep(interval)
    return None


def terminate_our_session(session_name, graceful=True):
    """**只**终止**我们自己的**会话。

    不在本 HOME 登记表里的会话 ⇒ **直接拒绝**：共享会话是机器级的，
    别人可能正在用，误杀等于毁掉别人的工作。

    :return: {"session": ..., "killed_pids": [...]}
    """
    entry = entry_of(session_name)
    if entry is None:
        raise CliError(
            "SESSION_UNAVAILABLE",
            "会话 %s 不在本 HOME 的登记表里，拒绝终止（不碰别人的会话）"
            % session_name,
            detail={"session": session_name})
    killed = []
    if graceful:
        # 先尝试优雅退场（共享会话上 eng.exit() 通常不生效，只是尽力）
        try:
            import matlab.engine as engmod
            eng = engmod.connect_matlab(session_name)
            eng.exit()
        except Exception:
            pass
    mp = entry.get("matlab_pid") or pid_from_session_name(session_name)
    if mp and pid_alive(mp):
        if not wait_gone(mp, timeout=15.0):
            kill_pid(mp)
            killed.append(mp)
    hp = entry.get("holder_pid")
    if hp and pid_alive(hp):
        kill_pid(hp)
        killed.append(hp)
    unregister(session_name)
    return {"session": session_name, "killed_pids": killed}


def rebuild_our_session(alias="default",
                         idle_timeout_sec=DEFAULT_IDLE_TIMEOUT_SEC,
                         max_sessions=None, timeout_sec=180,
                         ready_grace_sec=30.0, force=False):
    """**自愈**：会话在、端点没了 ⇒ 重建会话并拿回请求服务端端点。

    纪律：
      · **只重建我们自己的会话**（本 HOME 登记表里的）；别人的会话绝不碰；
      · **有界**：最多重建一次；起不来 ⇒ 抛 BACKEND_UNAVAILABLE（退出码 4），
        绝不无限重试、绝不静默挂住；
      · 重建后必须真的拿到**新的端点**，否则按失败处理，并把刚起的会话收掉
        （不留残留在机器上）。

    :param force: True = "端点登记还在、但连不上"（端点失效已确认）⇒ 连同
        我们登记的会话一起重建；False = 只是没有端点，先等等正在初始化的会话。
    :return: (session_name, endpoint, how)
             how ∈ {"existing"（本来就可用）, "rebuilt"（重建过）}
    """
    lock = SessionLock("__session_start__", timeout_sec=timeout_sec)
    lock.acquire()
    try:
        # 双检：拿到锁后再看一眼（别的进程可能已经修好了）
        ep = any_daemon_endpoint()
        if ep and not force:
            return ep.get("session"), ep, "existing"
        # ① 我们自己登记的会话：能等的先等
        #    （别打断正在初始化的那个 ⇒ 并发调用不会互相踩）
        #    force=True 时端点已确认失效 ⇒ 登记里的会话都当作坏会话收掉。
        targets = (owned_sessions() if force
                   else sessions_without_endpoint())
        for it in targets:
            name = it.get("session")
            if not name:
                continue
            entry = wait_for_ready(name, timeout_sec=ready_grace_sec)
            if entry:
                ep = daemon_endpoint(name)
                if ep:
                    return name, ep, "existing"
            # ready 了却还是没有端点 ⇒ 这个会话**坏了** ⇒ 收掉重建
            try:
                terminate_our_session(name)
            except Exception:
                pass
        # ② 起一个新的会话（自己的 alias ⇒ 自己的登记表 ⇒ 自己的端点）
        check_session_limit(max_sessions)
        before = set(i.get("session") for i in list_registered())
        proc = spawn_holder(alias, idle_timeout_sec)
        try:
            entry = wait_for_new_session(before, proc, timeout_sec)
        except CliError as e:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "重建常驻会话失败：%s" % e.message,
                hint=e.hint or (
                    "跑 matlab-cli doctor 看 MATLAB 与许可状态；"
                    "机器上若有别的共享会话占着单用户许可，重建会失败——"
                    "那种会话不是我们的，不会去动它"),
                detail={"phase": "rebuild", "cause": e.message,
                        "holder_log_tail": holder_log_tail()})
        entry["holder_pid"] = proc.pid
        entry["detached"] = True
        upsert_entry(entry)
        ep = daemon_endpoint(entry.get("session"))
        if not ep:
            # 起来了却没有请求服务端 ⇒ 收掉，别在机器上留残留
            try:
                terminate_our_session(entry.get("session"))
            except Exception:
                pass
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "重建后的会话 %s 仍没有请求服务端端点"
                % entry.get("session"),
                hint="跑 matlab-cli doctor 看请求服务端为什么没起来",
                detail={"phase": "rebuild", "session": entry.get("session")})
        return entry.get("session"), ep, "rebuilt"
    finally:
        lock.release()


# ---------------------------------------------------------------- ServiceHost 治理

#: 默认保留的 ServiceHost 日志个数（配置 servicehost_log_keep 可调）
DEFAULT_SERVICEHOST_LOG_KEEP = 3

#: 「会话结束即停 MathWorks Service Host」要结束的镜像名。
#: Monitor 一并停：否则它会以 lifetime-token 机制秒级重启服务。
SERVICEHOST_IMAGES = ("MathWorksServiceHost.exe",
                     "MathWorksServiceHost-Monitor.exe")


def servicehost_logs_dir():
    # MathWorks Service Host 日志目录（本机实测：
    # %LOCALAPPDATA%\MathWorks\ServiceHost\logs，每会话约 2.5-8 MB、
    # 无轮换，重度使用一天约 100 MB）。
    local = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(local, "MathWorks", "ServiceHost", "logs")


def _state_config_value(key, default):
    # 读 <状态目录>/config.json 的单个键（不依赖 core，避免循环 import）。
    try:
        with open(os.path.join(state_dir(), "config.json"), "r",
                  encoding="utf-8") as f:
            data = json.load(f)
        value = data.get(key) if isinstance(data, dict) else None
        return default if value is None else value
    except (OSError, ValueError):
        return default


def _mask_local_path(text):
    """把本机用户目录替换成环境变量占位（**输出面脱敏**，不改真实路径）。"""
    if not text:
        return text
    masked = str(text)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        masked = masked.replace(local, "%LOCALAPPDATA%")
    home = os.path.expanduser("~")
    if home and home != os.path.sep:
        masked = masked.replace(home, "%USERPROFILE%")
    return masked


def servicehost_log_keep():
    # 保留最近 N 个 ServiceHost 日志（默认 3，配置可调）。
    try:
        return max(0, int(_state_config_value(
            "servicehost_log_keep", DEFAULT_SERVICEHOST_LOG_KEEP)))
    except (TypeError, ValueError):
        return DEFAULT_SERVICEHOST_LOG_KEEP


def set_servicehost_baseline(session_name, names):
    # 记录会话启动时**已存在**的 ServiceHost 日志文件名（归属基线）：
    # 回收时只删基线之后新建的文件 ⇒ 只清自己引发的，不碰别人的。
    _update_session(session_name, {"servicehost_baseline": sorted(set(names or []))})


def servicehost_baseline(session_name):
    for it in _load():
        if it.get("session") == session_name:
            return list(it.get("servicehost_baseline") or [])
    return None


def cleanup_servicehost_logs(baseline_names=None, keep=None):
    # 会话结束回收**本会话引发**的 ServiceHost 日志（保留最近 N 个）。
    #
    # 归属口径（只清自己的，可判定）：
    #   · 候选 = logs 目录里 **不在归属基线里** 的 MathWorksServiceHost_*.log
    #     （基线 = 本会话 MATLAB 启动时已存在的文件名快照）；
    #   · 基线之外的文件才可能是本会话引发的；基线内的（含长命
    #     companion 服务日志）**一律不碰**；
    #   · 候选按修改时间排序，保留最近 keep 个（配置
    #     servicehost_log_keep，默认 3），删除其余；
    #   · 删除失败（文件仍被服务占用等）记进 skipped，不谎报成功。
    #
    # **删了会怎样**：这些是纯诊断日志（service/client 的 debug 输出），
    # 删除只丢历史记录，不影响 MATLAB/会话/许可/连接器任何功能；
    # 下次会话会写新文件。
    import re as _re
    d = servicehost_logs_dir()
    report = {"dir": _mask_local_path(d), "deleted": [],
              "skipped": [], "freed_bytes": 0, "error": None}
    if keep is None:
        keep = servicehost_log_keep()
    report["keep"] = keep
    try:
        names = sorted(os.listdir(d))
    except OSError as e:
        report["error"] = _mask_local_path(str(e))
        return report
    baseline = set(baseline_names or [])
    pat = _re.compile(r"^MathWorksServiceHost_.*\.log$")
    candidates = []
    for nm in names:
        if not pat.match(nm) or nm in baseline:
            continue
        p = os.path.join(d, nm)
        try:
            st = os.stat(p)
        except OSError:
            continue
        candidates.append((st.st_mtime, nm, p))
    candidates.sort(key=lambda x: x[0], reverse=True)
    for _mtime, nm, p in candidates[keep:]:
        try:
            size = os.path.getsize(p)
            os.remove(p)
            report["deleted"].append({"name": nm, "bytes": size})
            report["freed_bytes"] += size
        except OSError as e:
            report["skipped"].append({"name": nm,
                                  "error": _mask_local_path(str(e))})
    return report


def stop_service_host():
    # 结束 MathWorks Service Host 进程族（可选开关，**默认关**）。
    #
    # 代价（--help 与 CONTRACT.md 9.8 同款）：会影响 MATLAB Connector／
    # 在线许可（onlinelicensing）／包管理（mpm）／OAuth／Copilot／
    # 桌面搜索／DDUX 遥测等由 ServiceHost 承载的能力，直到下次 MATLAB
    # 启动把它们拉起来；按镜像名结束会影响本机**所有** MATLAB 客户端
    # 的 ServiceHost ⇒ 确认没有别的会话要用时再显式开启。
    stopped, failed, absent = [], [], []
    for image in SERVICEHOST_IMAGES:
        try:
            proc = subprocess.run(
                ["taskkill", "/IM", image, "/T", "/F"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            # taskkill 的输出按系统 ANSI 代码页（中文 Windows = GBK）编码，
            # 只按 UTF-8 解会把"没有找到进程"解成乱码 ⇒ 误判成失败。
            # 两种编码都试；另外 returncode 128 就是"没有找到进程"。
            text = _taskkill_text(proc)
            if proc.returncode == 0:
                stopped.append(image)
            elif proc.returncode == 128 or _looks_absent(text):
                absent.append(image)
            else:
                failed.append({"image": image, "detail": text.strip()[-200:]})
        except Exception as e:
            failed.append({"image": image, "detail": str(e)})
    return {"stopped": stopped, "absent": absent, "failed": failed}


def _taskkill_text(proc):
    # taskkill 输出按 UTF-8 / ANSI(mbcs) 两种编码各解一次，取能识别的。
    raw = (proc.stdout or b"") + (proc.stderr or b"")
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _looks_absent(text):
    low = (text or "").lower()
    return ("没有找到进程" in text or "not found" in low
            or "no tasks" in low)


def gc():
    """回收登记表里的孤儿会话 / MATLAB 进程。返回报告 dict。

    **绝不**动未登记的进程：它们只出现在 `alive_orphans_not_ours` 里报告。
    """
    report = heal()
    report["checked"] = [i.get("session") for i in _load()]
    known = set(str(i.get("matlab_pid")) for i in _load())
    report["alive_orphans_not_ours"] = sorted(
        pid for pid in matlab_pids() if str(pid) not in known)
    return report

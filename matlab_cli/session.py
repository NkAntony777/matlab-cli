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
import re
import subprocess
import sys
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


def default_state_dir():
    """平台默认的会话状态目录（**不读** `MATLAB_CLI_HOME`，**不创建**目录）。

    以前这里写死了作者本机 D 盘上的一个固定目录——那是"不得落 C 盘"的个人
    纪律，不该跟着公开发布的包走：任何有 D 盘的用户都会被在盘根下凭空多出
    这个目录。现在按平台惯例落：
      Windows   `%LOCALAPPDATA%\\matlab-cli`
      Linux     `$XDG_STATE_HOME/matlab-cli`，没设则 `~/.local/state/matlab-cli`
      macOS     `~/Library/Application Support/matlab-cli`
    要把状态放到别处（比如仍在 D 盘）：设 `MATLAB_CLI_HOME=<目录>`。
    """
    home = os.path.expanduser("~")
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(
            home, "AppData", "Local")
        return os.path.join(base, "matlab-cli")
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return os.path.join(xdg, "matlab-cli")
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", "matlab-cli")
    return os.path.join(home, ".local", "state", "matlab-cli")


#: `state_dir()` 的解析缓存：{MATLAB_CLI_HOME 的值（未设=None）: 目录}。
#: 同一进程里它会被告十几次（config.json / 登记表 / 锁路径 / 日志各要一次），
#: 以前每次都 makedirs + 写探针 + 删探针。相对路径的 HOME 不缓存（随 cwd 变）。
_STATE_DIR_CACHE = {}


def state_dir():
    r"""会话状态目录（登记表 + 锁文件 + config.json + holder.log）。

    解析顺序：
      1. `MATLAB_CLI_HOME` 环境变量（显式覆盖，排障/自定义位置用）
      2. 平台默认目录（见 `default_state_dir`）

    目录**按需创建**：只有真正要写它的入口（登记表锁、登记表保存、排队锁、
    holder 日志）才 makedirs；只读入口（读 config.json / 登记表 / 日志尾部）
    对不存在的目录按"没有"处理——以前 `state_dir()` 自己 makedirs，于是一个
    不可写的 `MATLAB_CLI_HOME` 会让纯读操作也直接炸成内部错误。

    **没有探针文件**：以前每次调用都写/删同一个 `.probe` 来"试探可写"。
    两个进程并发时慢的一方 `os.remove` 抛 FileNotFoundError、被 `except OSError`
    吞掉后**静默回落到另一个目录** ⇒ 两个 CLI 进程用不同的登记表（一方起的
    会话另一方看不见）。可写与否由真正写它的那一步报错就够了。
    """
    env = os.environ.get("MATLAB_CLI_HOME")
    env = env.strip() if env else ""
    cacheable = not env or os.path.isabs(env)
    key = env or None
    d = _STATE_DIR_CACHE.get(key) if cacheable else None
    if d is None:
        d = os.path.abspath(env) if env else default_state_dir()
        if cacheable:
            _STATE_DIR_CACHE[key] = d
    return d


def registry_path():
    return os.path.join(state_dir(), "sessions.json")


def lock_path(session_name):
    safe = str(session_name).replace(os.sep, "_").replace(":", "_")
    return os.path.join(state_dir(), "lock-%s.lock" % safe)


# ---------------------------------------------------------------- 登记表

def _corrupt_marker_path():
    return registry_path() + ".corrupt"


def _read_corrupt_marker():
    """登记表被搬走留证后留下的哨兵（没有 ⇒ None）。"""
    try:
        with open(_corrupt_marker_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # 哨兵在但读不出来：仍然算"待人工处理"，绝不能退回空表。
        return {}
    return data if isinstance(data, dict) else {}


def _quarantine_corrupt_registry(path):
    """把损坏的登记表改名留证（**绝不**让下一次写入把它静默清空）。"""
    backup = "%s.corrupt-%d" % (path, int(time.time()))
    try:
        os.replace(path, backup)
    except OSError:
        return None
    # 搬走之后必须留**哨兵**：否则下一次读会走 FileNotFoundError 分支返回空表
    # ⇒ 活着的会话当场变成无登记孤儿（占着单用户许可、gc/heal 再也不追踪），
    # 而调用方只看到"没有会话"、连诊断都没有。留着哨兵 ⇒ 后续读继续报同一个
    # 可判定错误，直到人把备份改回去或删掉哨兵。
    try:
        with open(_corrupt_marker_path(), "w", encoding="utf-8") as f:
            json.dump({"backup": backup, "at": time.time()}, f)
    except OSError:
        pass
    return backup


def _corrupt_registry_error(path, reason, backup, cause=None):
    err = CliError(
        "INTERNAL_ERROR",
        "会话登记表已损坏：%s（%s）" % (path, reason),
        path=path,
        detail={"path": path, "backup": backup, "last_error": reason},
        hint="损坏文件已备份为 %s；确认没有存活会话后删除 %s 让本 CLI 重建，"
             "或把备份改回 sessions.json 后重试"
             % (backup or "（备份失败，请手动复制一份）", _corrupt_marker_path()))
    if cause is not None:
        err.__cause__ = cause
    return err


def _load_unlocked():
    """读取登记表；调用方必须持有 _registry_lock。"""
    path = registry_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        marker = _read_corrupt_marker()
        if marker is not None:
            # 登记表不是"从来没有"，而是被判损坏后搬走了 ⇒ 继续报错。
            raise _corrupt_registry_error(
                path, "上次判定为损坏，已搬走留证（待人工处理）",
                marker.get("backup"))
        return []
    except OSError as exc:
        raise CliError(
            "INTERNAL_ERROR",
            "读取会话登记表失败：%s" % exc,
            path=path,
            detail={"path": path, "last_error": str(exc)},
            hint="检查状态目录与 sessions.json 的访问权限；"
                 "外部进程占用文件时请先释放句柄再重试") from exc
    except ValueError as exc:
        # 改前这里 `return []`：随后第一次写入就把登记表清空 ⇒ 活着的会话变
        # 孤儿、永久占着 MATLAB 许可，而且**没有任何诊断**。现在留证 + 显式报错。
        raise _corrupt_registry_error(
            path, "不是合法 JSON：%s" % exc,
            _quarantine_corrupt_registry(path), exc)
    if not isinstance(data, list):
        raise _corrupt_registry_error(
            path, "顶层不是数组（%s）" % type(data).__name__,
            _quarantine_corrupt_registry(path))
    return data


#: 文件互斥锁的等待上限（秒）。**绝不无限期挂**：超时给可判定的 INTERNAL_ERROR。
FILE_MUTEX_TIMEOUT_SEC = 30.0


@contextmanager
def _file_mutex(name, what):
    """跨进程排他锁（Windows msvcrt / POSIX fcntl）。

    锁文件常驻、只锁 1 字节；进程崩溃时由操作系统自动释放。临界区必须**短**
    且**只做文件动作**：锁内不许 sleep 等别的锁、不许起子进程，否则会把
    「30 秒超时」变成互相拖死。
    """
    d = state_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    with open(path, "a+b") as f:
        if os.name == "nt":
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"\0")
                f.flush()
            f.seek(0)
            # LK_LOCK 在 Windows 上只重试约 10 秒，高压竞争会抛
            # EDEADLK；这里用非阻塞锁短轮询，临界区仅一次 JSON 读写。
            deadline = time.monotonic() + FILE_MUTEX_TIMEOUT_SEC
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
                            "等待%s超时（%d 秒）" % (what,
                                                    FILE_MUTEX_TIMEOUT_SEC),
                            hint="检查是否有进程卡在临界区里；"
                                 "锁会在进程退出后自动释放")
                    time.sleep(0.005)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            # POSIX 分支改前是**永久阻塞**的 flock(LOCK_EX)：某个进程卡在临界区
            # 里，本进程就无限期挂着（Windows 分支早就有期限）。这里用非阻塞锁
            # 短轮询，口径与 Windows 分支一致 —— 绝不无限期挂。
            deadline = time.monotonic() + FILE_MUTEX_TIMEOUT_SEC
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN,
                                         errno.EWOULDBLOCK):
                        raise
                    if time.monotonic() >= deadline:
                        raise CliError(
                            "INTERNAL_ERROR",
                            "等待%s超时（%d 秒）" % (what,
                                                    FILE_MUTEX_TIMEOUT_SEC),
                            hint="检查是否有进程卡在临界区里；"
                                 "锁会在进程退出后自动释放")
                    time.sleep(0.005)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def _registry_lock():
    """登记表跨进程排他锁；登记表的每次读-改-写都必须在锁内完成。"""
    with _file_mutex("sessions.registry.lock", "会话登记表锁"):
        yield


@contextmanager
def _lockfile_guard():
    """排队锁**文件**的变更互斥：建锁 / 破锁 / GC 清锁都必须持它。

    没有它，「读 pid → 判活 → os.remove」三步之间别的进程能 O_EXCL 重建同一
    个锁文件 ⇒ 我们删掉的是别人**刚拿到**的活锁，于是双方都认为自己持锁
    （同一个 MATLAB 会话被两个调用同时写）。判定与删除因此必须原子。
    """
    with _file_mutex("sessions.lockfiles.lock", "排队锁文件锁"):
        yield


REGISTRY_REPLACE_RETRY_SEC = 3.0


def _load():
    """读取登记表；与写路径共用跨进程锁，避免读到替换中的文件。"""
    with _registry_lock():
        return _load_unlocked()


def _save_unlocked(items, durable=True):
    d = state_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "sessions.json")
    tmp = None
    try:
        # 唯一临时名避免两个写入者的临时文件互相覆盖；同目录保证 replace 原子性。
        # tempfile 就地导入：只有真要写登记表才用（省掉每次启动约 12 ms）。
        import tempfile
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=d,
                prefix="sessions.json.%d." % os.getpid(),
                suffix=".tmp", delete=False) as f:
            tmp = f.name
            json.dump(items, f, ensure_ascii=False, indent=2)
            f.flush()
            # fsync 只买"掉电后登记表不撕裂"，而原子性已由 os.replace 保证。
            # 实测 Windows 上它要 6.9 ms/次，而 touch() 是**每次调用都走**的热路径
            # ⇒ 只有纯心跳刷新（durable=False）跳过它，结构性变更（登记/注销）
            # 仍然落盘。
            if durable:
                os.fsync(f.fileno())
        deadline = time.monotonic() + REGISTRY_REPLACE_RETRY_SEC
        attempts = 0
        while True:
            attempts += 1
            try:
                os.replace(tmp, path)
                # 写下一份合法登记表 ⇒ 损坏事件已了结，哨兵必须清掉，否则以后
                # 正常删除 sessions.json 会被误判成"损坏待人工处理"。
                try:
                    os.remove(_corrupt_marker_path())
                except OSError:
                    pass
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


def _update(mutator, durable=True):
    """原子读-改-写。mutator 返回 (changed, result)。"""
    with _registry_lock():
        items = _load_unlocked()
        changed, result = mutator(items)
        if changed:
            _save_unlocked(items, durable=durable)
        return result


def _update_session(session_name, values=None, remove=(), durable=True):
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

    return _update(mutate, durable=durable)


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

    不落盘（durable=False）：这里只改一个心跳时间戳，掉电后旧几秒没有任何
    语义后果，而 fsync 实测 6.9 ms/次、每次调用都要付。
    """
    _update_session(session_name, {"last_used_at": time.time()},
                    durable=False)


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

#: 结构指纹缓存：{(绝对目录, shallow): ([目录路径...], [mtime_ns...], 指纹)}。
#: 指纹只看"每个目录里有哪些 .m / +包目录"，而在目录里**增删任何条目**都会顶掉
#: 该目录的 mtime ⇒ 已知目录的 mtime 全都没变 ⇒ 条目集合没变 ⇒ 指纹必不变。
#: 实测 3000 个 .m 的递归扫 4.9 ms/次（每个请求都要算一遍），只 stat 目录 0.11 ms。
_CAP_FP_CACHE = {}

#: 只有 mtime 早于这个窗口的目录才敢进缓存（racy-timestamp 问题，与 git 同理）。
#: 时间戳粒度是有限且各平台不同的（FAT 2 s、Windows 系统时钟 15.6 ms），改动若
#: 落在与记录值**同一个粒度**里，mtime 不会变 ⇒ 永久漏检新文件。目录"最近刚被
#: 改过"时一律不缓存，只缓存早就稳定的目录：此后任何改动都必然把 mtime 顶成
#: 严格更大的值，校验一定看得见。
_CAP_FP_RACY_SEC = 2.0


def _scan_cap_tree(top, shallow):
    """遍历能力目录，产出 ([(目录路径, mtime_ns)...], [相对路径片段...])。

    顺序与 `os.walk(topdown=True)` 完全一致（目录名排序、符号链接目录只记名不递归），
    保证同一结构的指纹跨进程稳定。

    每个目录**先取 mtime 再列条目**：若在两者之间新增了文件，列表已含新文件而
    mtime 还是旧的 ⇒ 下次校验必然发现 mtime 变了并重算。反过来（先列后取）会把
    "漏了新文件的指纹"配上"已更新的 mtime"，造成**永久**漏检。
    """
    seen = []
    parts = []
    stack = [(top, ".")]
    while stack:
        d, rel = stack.pop()
        try:
            mtime = os.stat(d).st_mtime_ns
            dirs, files = [], []
            with os.scandir(d) as it:
                for entry in it:
                    try:
                        is_dir = entry.is_dir()
                    except OSError:
                        is_dir = False
                    (dirs if is_dir else files).append(entry.name)
        except OSError:
            continue
        dirs.sort()
        files.sort()
        if shallow:
            dirs = [n for n in dirs if n.startswith("+")]
        seen.append((d, mtime))
        for nm in files:
            if nm.endswith(".m"):
                parts.append(os.path.join(rel, nm))
                parts.append("\0")
        for nm in dirs:
            if nm.startswith("+"):
                parts.append(os.path.join(rel, nm))
                parts.append("\0")
        # LIFO + 逆序入栈 = 与 os.walk 一致的前序深度优先（子目录按名字排序）。
        for nm in reversed(dirs):
            child = os.path.join(d, nm)
            if os.path.islink(child):
                continue
            stack.append((child, nm if rel == "." else os.path.join(rel, nm)))
    return seen, parts


def cap_listing_fingerprint(cap_dir, shallow=False):
    """能力目录的**结构**指纹（文件相对路径 + 包目录）。

    只看结构不看内容：内容变了不需要 rehash（函数缓存由驱动指纹管），
    但**新增了文件或 +包目录**必须 rehash，否则 MATLAB 看不见它们。

    :param shallow: True = 只扫**当前层**（但照样进 +包目录），
        与 discovery.scan_dir 对"当前工作目录"的规则一致。
        **必须**用它处理当前工作目录：否则一个上层工作区目录会被
        **递归**走一遍——实测每次请求多花 ~3.7 s，快路径直接废掉。

    同一进程内按目录 mtime 缓存（见 `_CAP_FP_CACHE`）：快路径每个请求都要算它，
    而绝大多数请求之间目录结构根本没变。
    """
    if not cap_dir:
        return None
    import hashlib
    try:
        root = os.path.abspath(cap_dir)
    except OSError:
        return None
    key = (root, bool(shallow))
    cached = _CAP_FP_CACHE.get(key)
    if cached is not None:
        paths, mtimes, fp = cached
        try:
            for path, mtime in zip(paths, mtimes):
                if os.stat(path).st_mtime_ns != mtime:
                    break
            else:
                return fp
        except OSError:
            pass
    try:
        seen, parts = _scan_cap_tree(root, bool(shallow))
    except OSError:
        return None
    fp = hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()
    now = time.time()
    if all(now - mtime / 1e9 > _CAP_FP_RACY_SEC for _, mtime in seen):
        _CAP_FP_CACHE[key] = ([p for p, _ in seen], [m for _, m in seen], fp)
    return fp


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


#: holder.log 超过这个大小就轮换成 holder.log.1（只留一代）。
#: 它以追加模式写、每个会话都写几行；不轮换的话重度使用几个月就是一个无底洞
#: （ServiceHost 日志都有回收，自己的日志反而没有）。
HOLDER_LOG_MAX_BYTES = 5 * 1024 * 1024


def holder_log_path():
    return os.path.join(state_dir(), "holder.log")


def _rotate_log(path):
    """超过 HOLDER_LOG_MAX_BYTES 就把 path 挪成 path.1（失败不碍事）。"""
    try:
        if os.path.getsize(path) >= HOLDER_LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def spawn_holder(alias="default", idle_timeout_sec=DEFAULT_IDLE_TIMEOUT_SEC,
                 exit_after_call=False):
    """拉起一个脱离终端的 holder 进程（会话的"房东"）。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [p for p in [PROJECT_ROOT, env.get("PYTHONPATH", "")] if p]).strip(os.pathsep)
    cmd = [sys.executable, "-m", "matlab_cli", "session", "start", "--hold",
           "--alias", str(alias), "--idle-timeout", str(idle_timeout_sec)]
    if exit_after_call:
        cmd.append("--exit-after-call")
    # holder 的 stdout/stderr 落到日志文件：**失败要能查**（DEVNULL 会把
    # MATLAB 的报错吃掉，排查问题时什么线索都没有）
    log_dir = state_dir()
    os.makedirs(log_dir, exist_ok=True)
    log_path = holder_log_path()
    _rotate_log(log_path)
    log = open(log_path, "a", encoding="utf-8")
    try:
        if os.name == "nt":
            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：不继承控制台、
            # 不随调用方的 Ctrl+C 一起被杀
            popen_kwargs = {"creationflags": 0x00000008 | 0x00000200,
                            "close_fds": True}
        else:
            # POSIX 等价物：自成会话（新进程组、脱离控制终端）。
            # 以前这里无条件传 creationflags ⇒ POSIX 上 ValueError，自动会话根本起不来
            popen_kwargs = {"start_new_session": True, "close_fds": True}
        return subprocess.Popen(cmd, stdout=log, stderr=log,
                                env=env, **popen_kwargs)
    finally:
        # 子进程已经拿到自己的句柄；父进程这份必须关掉，否则每次起 holder
        # 泄漏一个文件句柄（Windows 上长期占着 holder.log，别人还删不掉）。
        log.close()


#: holder.log 是**所有会话共用**的追加日志 ⇒ 它的尾部可能来自**别人的**会话，
#: 而我们会把尾部塞进 error.detail。机器级标识（会话名就是 MATLAB_<pid>、
#: 以及裸 pid）必须脱敏，否则一次启动失败会把别人会话的 pid 泄露给当前调用方。
_HOLDER_LOG_REDACTIONS = (
    (re.compile(r"MATLAB_\d+"), "MATLAB_<pid>"),
    (re.compile(r"(?i)\b(pid|process id|进程)\s*[=:：]?\s*\d+"), r"\1=<pid>"),
)


def _redact_holder_log(text):
    for pattern, repl in _HOLDER_LOG_REDACTIONS:
        text = pattern.sub(repl, text)
    return text


def holder_log_tail(max_chars=4000):
    """只读当前 HOME 的 holder.log 尾部（**已脱敏**），供启动失败诊断。"""
    path = holder_log_path()
    text = _file_tail(path, max_chars)
    # 刚轮换过（当前日志还是空的）⇒ 真正的线索在上一代里
    if not text.strip():
        text = _file_tail(path + ".1", max_chars)
    return _redact_holder_log(text)


def _file_tail(path, max_chars):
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
    """当前所有 MATLAB.exe 进程号集合（用来做"启动前后差分"）。

    Windows 走 `tasklist`；POSIX 走 `ps -eo pid=,comm=`（以前只有 tasklist 一条路，
    在 Linux/macOS 上子进程根本不存在 ⇒ 恒返回空集）。两边都拿不到就返回空集
    （只是差分用的辅助信号，不该让它把调用炸掉）。
    """
    pids = set()
    try:
        if os.name == "nt":
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq MATLAB.exe",
                                  "/NH", "/FO", "CSV"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 timeout=30)
            for line in out.stdout.decode("utf-8", errors="replace").splitlines():
                if "MATLAB.exe" in line and '"' in line:
                    parts = line.split('","')
                    if len(parts) > 1 and parts[1].strip().isdigit():
                        pids.add(int(parts[1].strip()))
        else:
            out = subprocess.run(["ps", "-eo", "pid=,comm="],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 timeout=30)
            for line in out.stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2 and parts[0].isdigit() and \
                        parts[1].lower().startswith("matlab"):
                    pids.add(int(parts[0]))
    except Exception:
        pass
    return pids


def pid_alive(pid):
    """任意进程是否存在（不限镜像名）。

    实现见 `procstat.pid_alive`：Windows 用 OpenProcess（~3 µs），POSIX 用
    `os.kill(pid, 0)`。以前走 `tasklist` 子进程：**每次 ~150 ms**，`heal()`
    一次 4 次以上、还在持有登记表锁的时候调；且 POSIX 上恒返回 False。
    （procstat 在函数内导入：它拉起 ctypes，~8 ms，纯读命令用不着。）
    """
    from . import procstat
    return procstat.pid_alive(pid)


def wait_gone(pid, timeout=15.0, interval=0.25):
    """等 pid 消失；返回是否已消失。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(interval)
    return not pid_alive(pid)


def kill_pid(pid, expect_image=None):
    """强杀 pid 及其子进程（只用于我们自己启动的 MATLAB / holder）。

    Windows：`taskkill /T /F`（连子进程树一起）。
    POSIX：先对子进程发 KILL（pkill -P），再对本身发 SIGKILL。

    :param expect_image: 期望的镜像名（小写子串，如 ``"matlab"`` /
        ``"python"``），可传元组表示"任一命中即可"（holder 可能是
        ``python.exe``，也可能是打包后的 ``matlab-cli.exe``）。给了就
        **杀之前先核对**——pid 会被系统回收复用，登记表里的号现在可能属于
        一个毫不相干的进程。核对不上（或查不到镜像名）⇒ **拒绝杀**并返回
        False：宁可漏杀一个残留，也绝不误杀别人的进程。

    :return: True = 已杀掉（或目标本就不存在）；False = **没杀成**。
        修复前这里无条件 `return True`（丢掉了 taskkill / os.kill 的失败），
        调用方据此把"没杀掉"当成"已回收"，残留的 MATLAB 继续占着单用户许可。
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if expect_image:
        from . import procstat
        image = procstat.pid_image(pid)
        wanted = ((expect_image,) if isinstance(expect_image, str)
                  else tuple(expect_image))
        if not image or not any(w.lower() in image.lower() for w in wanted):
            return False
    try:
        if os.name == "nt":
            proc = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=60)
            # 128 = "找不到该进程"（已经没了）⇒ 目标状态已达成，算成功
            return proc.returncode in (0, 128)
        try:
            subprocess.run(["pkill", "-KILL", "-P", str(pid)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            return True          # 已经没了
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 许可排队锁

#: 锁文件存在但解析不出 pid 时，至少要"这么老"才当崩溃遗留（见 _break_stale_lock_file）
STALE_LOCK_GRACE_SEC = 2.0


def _break_stale_lock_file(path):
    """判定并删除一把**孤儿**排队锁；判定与删除在锁文件变更互斥内原子完成。

    :return: ``"removed"`` 本函数删掉了它；``"gone"`` 它已经不在了（没人占着）；
        ``"held"`` 它看起来是**活锁**，一个字节都不许动。

    竞态修补（两处）：
      1. 锁文件是 O_EXCL 建好之后才写 pid 的，两者之间有个窗口。等待方在这个
         窗口里读到**空文件**、`json.load` 失败 ⇒ holder=None ⇒ 直接 `os.remove`
         ⇒ 把活进程刚拿到的锁删掉，于是双方都认为自己持锁。现在解析不出 pid 的
         文件只有在**存在了 STALE_LOCK_GRACE_SEC 以上**（真的崩在写入前）才算
         孤儿；刚建的一律当活的。
      2. 「读 pid → 判活 → os.remove」三步**全程不持锁**：别的进程可以在判活
         之后、删除之前 O_EXCL 重建同一个文件，于是我们删掉的是别人刚拿到的活
         锁。现在三步都在 `_lockfile_guard()` 里，并且删除前再核对一次内容与
         inode/mtime —— 内容变了就不是"那把死锁"了，绝不删。
    """
    with _lockfile_guard():
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
            before = os.stat(path)
        except FileNotFoundError:
            return "gone"
        except OSError:
            return "held"          # 读不到 ⇒ 判定不了 ⇒ 绝不删
        holder = None
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                holder = data.get("pid")
        except ValueError:
            holder = None
        if holder is not None:
            if pid_alive(holder):
                return "held"
        elif time.time() - before.st_mtime < STALE_LOCK_GRACE_SEC:
            return "held"
        try:
            with open(path, "r", encoding="utf-8") as f:
                if f.read() != raw:
                    return "held"
            now = os.stat(path)
        except FileNotFoundError:
            return "gone"
        except OSError:
            return "held"
        if (now.st_ino != before.st_ino
                or now.st_mtime_ns != before.st_mtime_ns):
            return "held"
        try:
            os.remove(path)
        except OSError:
            return "held"
        return "removed"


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
        with _lockfile_guard():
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
        """锁的持有者已死 -> 崩锁自愈（否则死进程会永久占住会话）。

        判定与删除都委托给 `_break_stale_lock_file`（原子，且与 `heal()` 的
        回收路径共用同一份实现，避免两处口径漂移）。
        """
        return _break_stale_lock_file(self.path) != "held"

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
        if not self.acquired:
            return
        self.acquired = False
        # 只删**我们自己的**那把锁：万一它已被判成孤儿破掉、别人又重建了同名
        # 锁，无条件 os.remove 就是把别人的活锁删掉（与破锁 TOCTOU 同一个坑）。
        # 解析不出 pid 时**同样不删**：别人刚 O_EXCL 建好、还没来得及写 pid 的
        # 文件正是这个形态，删掉它等于删掉别人刚拿到的锁；真崩在写入前的孤儿
        # 锁由 `_break_stale_lock_file` 的宽限期收口。
        with _lockfile_guard():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                holder = data.get("pid") if isinstance(data, dict) else None
            except (OSError, ValueError):
                return
            if holder != os.getpid():
                return
            try:
                os.remove(self.path)
            except OSError:
                pass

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

    **纪律：pid 未知（None / 非整数 / ≤0）时绝不杀任何进程。**
    修复前用 ``pid_alive(mp)`` 判存活，而它对 None 返回 False ⇒ "没登记上
    matlab_pid" 被当成 "MATLAB 已死" ⇒ 把一个**健康的 holder** 杀掉（实测：
    holder 拿不到 ``feature('getpid')`` 时 matlab_pid 就是 None）。判定一律
    走 `procstat.pid_state` 的三态；杀之前还要用 `kill_pid(expect_image=)`
    核对镜像名，防 pid 复用误杀。

    :return: 报告 dict
    """
    from . import procstat
    report = {"checked": [], "reaped": [], "stale_removed": [],
              "locks_broken": [], "unknown": []}
    self_pid = os.getpid()
    for item in _load():
        name = item.get("session")
        report["checked"].append(name)
        mp = item.get("matlab_pid")
        hp = item.get("holder_pid")
        # 安全阀：**绝不杀自己**（登记表里的 pid 理论上只会是 MATLAB/holder，
        # 但一旦被误登记成当前进程，自愈就变成自杀）
        if mp == self_pid or hp == self_pid:
            continue
        matlab_state = procstat.pid_state(mp)
        holder_state = procstat.pid_state(hp)
        if matlab_state is None or holder_state is None:
            # 有一边**未知** ⇒ 无法判定谁死了 ⇒ 一个进程都不杀。
            if matlab_state is None:
                report["unknown"].append(name)
            # 只有"确实已死"的那一边参与判定（与下面的清表口径**逐字一致**，
            # 否则报告说"已清"而条目还在）：holder 确实死了 ⇒ 登记项已无用；
            # MATLAB 确实死了且 holder 不是"确实活着" ⇒ 会话已死。
            if holder_state is False or (matlab_state is False
                                         and holder_state is not True):
                report["stale_removed"].append(name)
            continue
        if not matlab_state and holder_state:
            # MATLAB 死了 -> 会话死 -> 通知 holder（它会自杀并注销）
            if kill_pid(hp, expect_image=("python", "matlab")):
                report["stale_removed"].append(name)
        elif matlab_state and not holder_state:
            # holder 死了 -> MATLAB 成孤儿 -> 回收它
            if kill_pid(mp, expect_image="matlab"):
                report["reaped"].append(mp)
        if not matlab_state and not holder_state:
            report["stale_removed"].append(name)
    # 死进程留下的锁 -> 打断。判定与删除都走 `_break_stale_lock_file`：
    # 改前这里先 `lock_holders()` 读一遍 pid、再过一会儿才 `os.remove`，中间
    # 别的进程可能已经 O_EXCL 重建了同名锁 ⇒ 删掉别人的活锁。
    try:
        lock_names = [nm for nm in os.listdir(state_dir())
                      if nm.startswith("lock-") and nm.endswith(".lock")]
    except OSError:
        lock_names = []
    for nm in lock_names:
        if _break_stale_lock_file(os.path.join(state_dir(), nm)) == "removed":
            report["locks_broken"].append(nm)
    # 清掉已经不在的登记项（锁内重读，避免删掉并行进程刚写入的新项）
    # 未知 pid 的项**保留**：删掉它等于放弃对那个会话的一切追踪，而"未知"
    # 恰恰可能是它还活着。但"确实已死"的那一边必须能收口，否则一条
    # MATLAB 已死、holder pid 未知的登记项会**永久**留着 ⇒ check_session_limit
    # 从此永久 SESSION_LIMIT_EXCEEDED，会话再也起不来。
    with _registry_lock():
        alive = []
        for i in _load_unlocked():
            ms = procstat.pid_state(i.get("matlab_pid"))
            hs = procstat.pid_state(i.get("holder_pid"))
            if hs is False:
                continue                      # holder 确死 ⇒ 登记项已无用
            if ms is False and hs is not True:
                continue                      # MATLAB 确死 ⇒ 会话已死
            alive.append(i)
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
            # 杀之前核对镜像名：pid 可能已被系统回收给别的程序
            if kill_pid(mp, expect_image="matlab"):
                killed.append(mp)
    hp = entry.get("holder_pid")
    if hp and pid_alive(hp):
        if kill_pid(hp, expect_image=("python", "matlab")):
            killed.append(hp)
    unregister(session_name)
    return {"session": session_name, "killed_pids": killed}


def _terminate_quietly(session_name):
    """收掉自己的会话；已经不在登记表里（被别处注销）不算失败。"""
    try:
        terminate_our_session(session_name)
    except Exception:
        pass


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
            # 超时与 ready 可能**刚好撞在一起**（等超时之后它才 ready）⇒ 必须再
            # 读一次：否则下面会把一个刚 ready 的好会话当坏会话收掉（holder 白
            # 起、许可白占，别的调用还可能因此失败）。
            latest = entry or entry_of(name)
            if latest is None:
                continue                      # 已被别处注销 ⇒ 没什么可收的
            if latest.get("ready"):
                # force=True 的前提就是"登记的端点已经连不上"⇒ 那条记录不能再
                # 当可用端点原样吐回去（否则自愈永远不重建，只把死端点还回去）。
                ep = None if force else daemon_endpoint(name)
                if ep:
                    return name, ep, "existing"
                # ready 了却还是没有端点 ⇒ 这个会话**坏了** ⇒ 收掉重建
                _terminate_quietly(name)
                continue
            # 没 ready：必须分清"还在初始化"与"holder 已死"。
            # 改前这里一律 terminate ⇒ force=True 时会把**别的进程刚拉起、
            # 还没 ready** 的自家会话杀掉（它只是慢，不是坏），holder 白起、
            # 许可白占，还可能把别人正在等的那次调用变成失败。
            hp = latest.get("holder_pid")
            if hp and pid_alive(hp):
                raise CliError(
                    "BACKEND_UNAVAILABLE",
                    "会话 %s 仍在初始化中（holder %s 存活），不打断它"
                    % (name, hp),
                    detail={"phase": "rebuild", "session": name,
                            "holder_pid": hp,
                            "ready_grace_sec": ready_grace_sec},
                    hint="可能是另一个进程正在起这个会话：稍等后重试；"
                         "确认它卡死后先 `matlab-cli session stop --name %s` "
                         "再重建" % name,
                    retry_safe=True)
            _terminate_quietly(name)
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
    if os.name != "nt":
        # MathWorks Service Host 是 Windows 组件；别的平台没有可停的东西
        return {"stopped": [], "absent": list(SERVICEHOST_IMAGES), "failed": []}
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
        if enc == "mbcs" and os.name != "nt":
            continue          # mbcs 编解码器只在 Windows 上存在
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

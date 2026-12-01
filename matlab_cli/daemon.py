"""常驻会话兼当**请求服务端**（性能的关键）。

为什么要有它：
    CLI 进程每次都要付 "import matlab.engine"（~95–167 ms）＋
    "connect_matlab 握手"（~260 ms）—— 两项合计占快路径的 ~73%，
    而真正的 MATLAB 计算只要 ~5 ms。
    ⇒ 让**已经持有 MATLAB 连接的常驻进程**顺便收请求：
      CLI 进程只发一条极短消息（本地 socket），完全不碰 matlab.engine。

协议（极简，**一行一个 JSON**）：
    请求  {"op": "run"|"script"|"exec", "target": str, "args": obj|null,
           "cwd": str|null, "capture": bool, "timeout": float|null}
    响应  {"ok": true,  "result": {...}, "queue_wait_ms": float}
          {"ok": false, "error": {"code": str, "message": str, "detail": {...}}}

设计纪律：
    · **一个本地 socket ＋ 一条极简协议**，不搞花活（不引框架、不做鉴权、
      不做多路复用）；
    · 只监听 **127.0.0.1**（本机回环），不暴露到网络；
    · 并发请求**串行**执行（MATLAB 引擎本来就是单实例串行）——
      每连接一个线程、排队显式发生在执行锁上，**排队等待时间随响应
      一起回给客户端**（P1-10：客户端能判定"慢"还是"排队"）；
    · 数据仍然走 **UTF-8 文件通道**（与 engine 后端同一套驱动），
      不经控制台（控制台是 GBK，会毁掉非 ASCII）；
    · 请求里的 timeout **原样透传**给后端（engine 侧是软超时）——
      CLI 的 `--timeout` 因此在快路径与 `--backend engine` 语义一致。
"""

import json
import os
import shutil
import socket
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

#: 单条请求的最大字节数（防御：别让一个畸形客户端把内存吃光）
MAX_REQUEST_BYTES = 64 * 1024 * 1024


def _batch_now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="milliseconds")


def _batch_error(e):
    from .errors import ERR_CODES
    code = getattr(e, "code", None) or "INTERNAL_ERROR"
    if code not in ERR_CODES:
        code = "INTERNAL_ERROR"
    return {"code": code, "message": str(e), "path": getattr(e, "path", None),
            "hint": getattr(e, "hint", None),
            "detail": getattr(e, "detail", None)}


def _batch_workspace_cleared(backend, keep_workspace, capture, timeout):
    if keep_workspace:
        return False
    persistent = backend.name == "daemon" or (
        backend.name == "engine" and getattr(backend, "attached", False))
    if not persistent or not capture:
        return None
    td = tempfile.mkdtemp(prefix="matlab-cli-batch-clear-")
    try:
        code_file = os.path.join(td, "clear.m")
        with open(code_file, "w", encoding="utf-8", newline="\n") as f:
            f.write("clear\n")
        backend.execute("exec", code_file, {}, cwd=None, capture=False,
                        timeout=timeout)
        return True
    finally:
        shutil.rmtree(td, ignore_errors=True)


class RequestServer(object):
    """本地 socket 请求服务端，持有 engine 后端并转发 execute() 调用。"""

    def __init__(self, backend, host="127.0.0.1", port=0):
        self.backend = backend
        self.host = host
        self.port = port
        self._sock = None
        self._thread = None
        self._stop = threading.Event()
        self._lock = threading.Lock()      # MATLAB 引擎单实例：串行执行
        self.stats = {"requests": 0, "errors": 0, "max_queue_wait_ms": 0.0}

    # ---- 生命周期 ----
    def start(self):
        """开始监听。返回 (host, port)（port 为 0 时由系统分配）。"""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.host, self.port))
        self._sock.listen(16)
        self._sock.settimeout(0.5)
        self.host, self.port = self._sock.getsockname()
        self._thread = threading.Thread(target=self._serve, name="mc-daemon",
                                        daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self):
        self._stop.set()
        try:
            if self._sock is not None:
                self._sock.close()
        except OSError:
            pass

    def endpoint(self):
        return {"host": self.host, "port": self.port}

    # ---- 服务循环 ----
    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            # **每连接一个线程**（P1-10）：改前 accept 循环是单线程的——
            # 它把一个连接**完整处理完**（含整个 MATLAB 调用）才 accept
            # 下一个 ⇒ 并发请求全部积压在 socket backlog 里，锁根本
            # 不争用，queue_wait_ms 永远≈0（实测：排在 2 s 慢调用后面的
            # 快调用等了 2.2 s 却报 0.003 ms——排队耗时对客户端不可见）。
            # 现在：连接被立即接手，排队显式发生在 self._lock 上，
            # 等待时间随响应如实回给客户端。线程是 daemon 线程，
            # 进程退出不阻塞；连接处理自带 120 s 超时，不会泄漏。
            threading.Thread(target=self._safe_handle, args=(conn,),
                             name="mc-daemon-conn", daemon=True).start()

    def _safe_handle(self, conn):
        try:
            self._handle_conn(conn)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle_conn(self, conn):
        conn.settimeout(120.0)
        buf = b""
        try:
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_REQUEST_BYTES:
                    self._send(conn, {"ok": False, "error": {
                        "code": "INPUT_INVALID_VALUE",
                        "message": "请求体过大"}})
                    return
            line, _rest = buf.split(b"\n", 1)
            req = json.loads(line.decode("utf-8"))
        except (socket.timeout, OSError):
            return
        except (ValueError, UnicodeDecodeError) as e:
            self._send(conn, {"ok": False, "error": {
                "code": "INPUT_INVALID_JSON", "message": str(e)}})
            return

        t_wait = time.perf_counter()
        with self._lock:                      # 串行：MATLAB 引擎只有一个实例
            queue_wait_ms = round((time.perf_counter() - t_wait) * 1000, 3)
            self.stats["requests"] += 1
            self.stats["max_queue_wait_ms"] = max(
                self.stats["max_queue_wait_ms"], queue_wait_ms)
            try:
                if (req.get("op") or "run") == "batch":
                    results = self._execute_batch(req)
                    self._send(conn, {"ok": True, "results": results,
                                      "queue_wait_ms": queue_wait_ms})
                    return
                cap_dir = req.get("cap_dir")
                if cap_dir:
                    ensure = getattr(self.backend, "ensure_path", None)
                    if ensure is not None:
                        ensure(cap_dir)
                # timeout **必须透传**给后端（P0-4）：此前在这里被
                # 丢掉，--timeout 在默认快路径完全失效（6 s 的任务配
                # --timeout 2 仍跑满并退 0）。
                result = self.backend.execute(
                    req.get("op") or "run",
                    req.get("target"),
                    req.get("args"),
                    cwd=req.get("cwd"),
                    capture=bool(req.get("capture")),
                    timeout=req.get("timeout"))
            except Exception as e:
                from .errors import CliError
                code = getattr(e, "code", None) or "INTERNAL_ERROR"
                self.stats["errors"] += 1
                self._send(conn, {"ok": False, "error": {
                    "code": code, "message": str(e),
                    "detail": getattr(e, "detail", None)}})
                return
        self._send(conn, {"ok": True, "result": result,
                          "queue_wait_ms": queue_wait_ms})

    def _execute_batch(self, req):
        """在同一把执行锁内串行执行整批；单项失败不阻断后续项。"""
        calls = req.get("calls")
        if not isinstance(calls, list):
            from .errors import CliError
            raise CliError("USAGE_BAD_ARGUMENT", "op=batch 的 calls 必须是数组",
                           path="calls")
        saved_cap_dir = getattr(self.backend, "cap_dir", None)
        results = []
        try:
            for call in calls:
                started = _batch_now()
                t0 = time.perf_counter()
                try:
                    from .errors import CliError
                    if not isinstance(call, dict):
                        raise CliError("USAGE_BAD_ARGUMENT", "batch 调用项必须是对象")
                    if (call.get("op") or "run") != "run":
                        raise CliError("USAGE_BAD_ARGUMENT",
                                       "daemon op=batch 当前只支持 run 调用项")
                    target = call.get("target")
                    if not isinstance(target, str) or not target.strip():
                        raise CliError("USAGE_MISSING_ARGUMENT",
                                       "batch 调用项缺少 target", path="target")
                    cap_dir = call.get("cap_dir")
                    self.backend.cap_dir = cap_dir
                    if cap_dir:
                        ensure = getattr(self.backend, "ensure_path", None)
                        if ensure is not None:
                            ensure(cap_dir)
                    cleared = _batch_workspace_cleared(
                        self.backend, bool(call.get("keep_workspace")),
                        bool(call.get("capture")), call.get("timeout"))
                    result = self.backend.execute(
                        "run", target, call.get("args") or {},
                        cwd=call.get("cwd"), capture=bool(call.get("capture")),
                        timeout=call.get("timeout"))
                    results.append({
                        "ok": True, "result": result,
                        "workspace_cleared": cleared,
                        "started_at": started,
                        "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
                    })
                except Exception as e:
                    self.stats["errors"] += 1
                    results.append({
                        "ok": False, "error": _batch_error(e),
                        "started_at": started,
                        "duration_ms": round((time.perf_counter() - t0) * 1000, 2),
                    })
                finally:
                    self.backend.cap_dir = saved_cap_dir
        finally:
            self.backend.cap_dir = saved_cap_dir
        return results

    @staticmethod
    def _send(conn, payload):
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            conn.sendall(data)
        except OSError:
            pass

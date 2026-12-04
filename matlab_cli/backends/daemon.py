"""**daemon 后端**：通过本地 socket 把请求交给常驻会话。

这是快路径的**默认传输方式**：
    CLI 进程不需要 import matlab.engine，也不需要 connect_matlab 握手，
    只发一条极短的消息 ⇒ 把 ~430 ms 的固定开销降到 ~2 ms。

任何异常（没有端点、连接失败、超时、协议错）都**降级**到别的后端，
绝不假装成功。
"""

import json
import socket

from .base import DEFAULT_EXEC_TIMEOUT_SEC, Backend
from ..errors import CliError

#: 排队期限 <=0 时**连接**仍要给的最小正期限（秒）。
#: create_connection(timeout=0) 会把 socket 设成非阻塞并立刻抛 BlockingIOError，
#: 那是"还没连上"而不是"端点没了"；负数更糟（settimeout 直接 ValueError）。
MIN_CONNECT_TIMEOUT_SEC = 1.0


def _recv_line(sock):
    """读到第一个换行为止，返回它之前的那一段字节（含大回包，O(n)）。

    以前是 `buf += chunk` + `while b"\\n" not in buf`：bytes 不可变，每次追加都
    把整个缓冲区复制一遍、每轮再把它整个扫一遍 ⇒ O(n²)。实测 18 MB 回包
    568 ms、60 MB 6.5 s（纯 memcpy 与重扫）；改成 chunk 列表 + 只在新 chunk
    里找换行后分别是 22 ms / 77 ms。
    """
    chunks = []
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            raise OSError("常驻会话提前关闭了连接")
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    return b"".join(chunks).split(b"\n", 1)[0]


class DaemonBackend(Backend):
    name = "daemon"

    def __init__(self, endpoint=None, timeout=None, queue_timeout=30.0, **kwargs):
        super(DaemonBackend, self).__init__(timeout=timeout, **kwargs)
        self.endpoint = endpoint or None
        # `queue_timeout or 30.0` 会把显式给的 0（"一秒都不等"）悄悄变成 30 秒
        # ⇒ 用户以为没排队，实际等了半分钟。None 才回落到默认。
        self.queue_timeout = (30.0 if queue_timeout is None
                              else float(queue_timeout))
        self.last_queue_wait_ms = None
        self.last_transport = "daemon-socket"
        # 它**就是**附着在常驻会话上的（只是走 socket，不是直接握手）
        self.attached = True
        self.attached_session = (self.endpoint or {}).get("session")
        self.matlab_pid = (self.endpoint or {}).get("matlab_pid")

    def available(self):
        return bool(self.endpoint and self.endpoint.get("port"))

    def matlab_info(self):
        from .. import session as session_mod
        name = self.endpoint.get("session") if self.endpoint else None
        cached = session_mod.cached_matlab_info(name) if name else None
        if cached:
            if "toolboxes" not in cached:
                # 旧版会话登记的缓存没有工具箱探测结果：显式标注原因，
                # 不静默返回 null（P1-1）；重建会话即可获得。
                cached = dict(cached)
                cached["toolboxes_error"] = (
                    "共享会话缓存缺少工具箱探测结果（旧版登记的会话）；"
                    "跑 `matlab-cli session restart` 重建会话后可获得")
            return cached
        # 没有缓存 ⇒ 工具箱/许可也报不出来：显式标注，不静默 null（P1-1）
        return {"version": "unknown", "release": "unknown",
                "transport": "daemon-socket",
                "toolboxes_error": "共享会话未缓存 MATLAB 环境信息"
                                   "（无法报告工具箱与许可状态）"}

    def execute_batch(self, calls):
        """一次 socket 往返提交整批；服务端返回与 calls 同序的逐项记录。

        只有**尚未发送**的失败才标记 batch_retry_safe，允许调用方顺序重试；
        发送后的超时/断连/响应不完整意味着执行结果不确定，绝不自动重放。
        """
        def failure(message, hint, retry_safe=False, code="BACKEND_UNAVAILABLE",
                    detail=None):
            err = CliError(code, message, hint=hint, detail=detail,
                           retry_safe=retry_safe)
            err.batch_retry_safe = retry_safe
            return err

        if not self.available():
            raise failure(
                "常驻会话没有可用的请求服务端端点",
                "跑 matlab-cli session restart 重建会话", retry_safe=True)
        host = self.endpoint.get("host") or "127.0.0.1"
        port = int(self.endpoint["port"])
        payload = {"op": "batch", "calls": calls}
        deadline = self.queue_timeout + sum(
            float(call.get("timeout") or self.timeout or DEFAULT_EXEC_TIMEOUT_SEC)
            for call in calls)
        try:
            sock = socket.create_connection((host, port), timeout=self.queue_timeout)
        except OSError as e:
            raise failure(
                "连不上常驻会话的请求服务端（%s:%s）：%s" % (host, port, e),
                "跑 matlab-cli session restart 重建会话", retry_safe=True,
                detail={"endpoint": {"host": host, "port": port}})
        try:
            sock.settimeout(deadline)
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            sock.sendall(data)
            line = _recv_line(sock)
            resp = json.loads(line.decode("utf-8"))
        except socket.timeout:
            raise failure(
                "等待常驻会话处理批量请求超时（排队 %.0f s + 执行 %.0f s）"
                % (self.queue_timeout, deadline - self.queue_timeout),
                "结果不确定，未自动重放；确认会话状态后再由调用方显式重试",
                code="SESSION_QUEUE_TIMEOUT")
        except (OSError, ValueError, UnicodeDecodeError) as e:
            raise failure(
                "常驻会话批量请求失败：%s" % e,
                "结果不确定，未自动重放；确认会话状态后再由调用方显式重试")
        finally:
            try:
                sock.close()
            except OSError:
                pass
        if not isinstance(resp, dict) or "ok" not in resp:
            raise failure(
                "daemon batch 响应缺少 ok 字段（结构不完整）",
                "结果不确定，未自动重放；确认会话状态后再由调用方显式重试")
        self.last_queue_wait_ms = resp.get("queue_wait_ms")
        if not resp.get("ok"):
            err = resp.get("error")
            if not isinstance(err, dict):
                raise failure(
                    "daemon batch 失败响应缺少 error 对象（结构不完整）",
                    "结果不确定，未自动重放；确认会话状态后再由调用方显式重试")
            raise failure(
                err.get("message") or "常驻会话返回批量失败",
                err.get("hint") or "确认会话状态后再由调用方显式重试；未自动重放",
                code=err.get("code") or "BACKEND_UNAVAILABLE",
                detail=err.get("detail"),
                retry_safe=bool(err.get("retry_safe")))
        results = resp.get("results")
        if not isinstance(results, list):
            raise failure(
                "daemon batch 响应缺少 results 数组",
                "结果不确定，未自动重放；确认会话状态后再由调用方显式重试")
        return results

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        if not self.available():
            # 端点没了 ⇒ 请求**尚未发送** ⇒ 重放安全（自愈可重建端点后重试）
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "常驻会话没有可用的请求服务端端点",
                hint="跑 `matlab-cli session restart` 重建会话",
                detail={"phase": "connect"},
                retry_safe=True)
        # per-call 覆盖构造时口径；请求体里的 timeout 由常驻服务端透传给
        # 引擎后端（P0-4：此前服务端把它丢掉，--timeout 在快路径失效）
        eff_timeout = self.timeout if timeout is None else timeout
        host = self.endpoint.get("host") or "127.0.0.1"
        port = int(self.endpoint["port"])
        payload = {
            "op": kind,
            "target": target,
            "args": args if args is not None else {},
            "cwd": cwd,
            "capture": bool(capture),
            "timeout": eff_timeout,
            # 要取几个返回值：服务端透传给驱动；驱动会回显 nargout，
            # 编排层据此识别"常驻会话里的驱动还是旧版"
            "nargout": 1 if nargout is None else int(nargout),
            # 能力目录：让常驻进程把目录显式加进 MATLAB 路径
            # （否则新加的 +包目录在常驻会话里"未定义函数"）
            "cap_dir": self.cap_dir,
        }
        # 连接 + 排队 + 执行的总时限：排队超时给**可判定**错误。
        # 没给 --timeout 时按 DEFAULT_EXEC_TIMEOUT_SEC 兜底（以前是 60 s：
        # 一个 90 s 的调用在 engine 后端能过、在默认快路径却报超时——两条路径
        # 的默认语义必须一致）。
        queue_budget = max(0.0, self.queue_timeout)
        deadline = queue_budget + (eff_timeout or DEFAULT_EXEC_TIMEOUT_SEC)
        # 连接期限必须是**正数**：`timeout=0` 会让 create_connection 走非阻塞
        # 路径并立刻抛 BlockingIOError、负数直接 ValueError；而 BlockingIOError
        # 落进下面的 `except OSError` 会被判成"连不上端点"+retry_safe ⇒ 编排层
        # 触发**破坏性自愈**（把我们自己的会话收掉重建）。排队期限归零只该让
        # 调用方"不等就失败"，不该拆掉一个活着的会话。
        connect_timeout = max(queue_budget, MIN_CONNECT_TIMEOUT_SEC)
        try:
            sock = socket.create_connection((host, port), timeout=connect_timeout)
        except socket.timeout as e:
            # 连都连不上（accept 队列满/服务端卡住）⇒ 这是**排队**问题，不是
            # "端点没了" ⇒ 绝不能 retry_safe（那会触发自愈重建）。
            raise CliError(
                "SESSION_QUEUE_TIMEOUT",
                "连接常驻会话的请求服务端超时（排队期限 %.1f s）：%s"
                % (queue_budget, e),
                detail={"endpoint": {"host": host, "port": port},
                        "phase": "connect", "queue_timeout_sec": queue_budget},
                hint="同一时刻只有一个调用能占用 MATLAB 引擎；错开并发，"
                     "或调大 `--queue-timeout`")
        except OSError as e:
            # **连接阶段**失败（请求还没发出去）⇒ 重放安全：
            # 自愈会重建会话/端点，然后重试一次（B8-b，有界）。
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "连不上常驻会话的请求服务端（%s:%s）：%s" % (host, port, e),
                hint="跑 `matlab-cli session restart` 重建会话",
                detail={"endpoint": {"host": host, "port": port},
                        "phase": "connect"},
                retry_safe=True)
        try:
            sock.settimeout(deadline)
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            sock.sendall(data)
            line = _recv_line(sock)
            resp = json.loads(line.decode("utf-8"))
        except socket.timeout:
            # 请求已发出 ⇒ 结果不确定 ⇒ retry_safe 保持默认 False，绝不自动重放
            raise CliError(
                "SESSION_QUEUE_TIMEOUT",
                "等待常驻会话处理请求超时（排队 %.0f s + 执行 %.0f s）"
                % (queue_budget, eff_timeout or DEFAULT_EXEC_TIMEOUT_SEC),
                hint="同一时刻只有一个调用能占用 MATLAB 引擎；"
                     "错开并发，或调大 `--queue-timeout`。"
                     "结果不确定，未自动重放——确认 MATLAB 侧是否已跑完再决定是否重试")
        except (OSError, ValueError, UnicodeDecodeError) as e:
            # 请求已发出（sendall 之后）⇒ MATLAB 可能已经跑过 ⇒ 绝不自动重放。
            # 以前这里只报 BACKEND_UNAVAILABLE 且不带 retry_safe，编排层的降级链
            # 会把它当成"后端不可用"换后端**再跑一遍** ⇒ 文件写入等副作用翻倍。
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "常驻会话请求失败：%s" % e,
                hint="结果不确定，未自动重放；确认会话与副作用状态后再由调用方显式重试")
        finally:
            try:
                sock.close()
            except OSError:
                pass
        self.last_queue_wait_ms = resp.get("queue_wait_ms")
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise CliError(
                err.get("code") or "INTERNAL_ERROR",
                err.get("message") or "常驻会话返回失败",
                # 服务端给的 hint 更贴具体场景（如连接数已满），没有才回落到字典
                hint=err.get("hint"),
                detail=err.get("detail"),
                # 服务端知道请求有没有送达能力（握手失败=True，已进 MATLAB=False）
                retry_safe=bool(err.get("retry_safe")))
        return resp.get("result") or {}

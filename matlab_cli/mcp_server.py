# -*- coding: utf-8 -*-
"""MCP（stdio）出口：与 CLI **一一对应**的命令面。

工具名与 CLI 命令的对应关系（**一一对应，不多不少**）：

    CLI 命令        MCP 工具            参数对应
    ------------   ----------------   ------------------------------
    doctor         matlab_doctor       --repeat / --backend / --cap-dir / --surface
    list           matlab_list         --cap-dir / --registry / --brief / --strict / --filter / --limit / --offset
    describe       matlab_describe     <id> / --cap-dir / --registry
    run            matlab_run          <fn> / --args / --expr / --expr-file / --set / --capture-workspace / ...
    script         matlab_script       <file.m> / --capture-workspace / ...
    session        matlab_session      list|start|stop|status|gc / --name / ...
    bench          matlab_bench        --calls / --repeat / ...
    job            matlab_job          submit|status|result|cancel|list|purge / --wait
    schema         matlab_schema       --what

**参数面与 CLI 一一对应（不少不漏，由 test/test_mcp_params.py 强制）**：
    MCP 工具的参数名 = CLI 选项名（规范化后的下划线形式），
    参数清单以 CONTRACT.md §5 的对照表为准。
    三个**通用机制**在 MCP 侧同样可用：
        通用执行入口  run --expr        -> matlab_run(expr=...)
        工作区读写    --set / --capture-workspace -> matlab_run(set=[...], capture_workspace=True)
        能力面        doctor --surface  -> matlab_doctor(surface=True)

返回值：**与 CLI stdout 逐字相同的信封 JSON**（content[0].text），
外加一段机器可读的判定元信息（content[1].text）：
    {"exit_code": N, "verdict": {...}, "ok": true/false}

`verdict` 就是"三入口一致"纪律要比对的东西：
    ok / exit_code / error_code / error_message /
    artifacts 的 role+sha256 集 / exceptions
它**刻意不含** duration_ms、call_started_at 这类随调用变化的字段，
所以同一次语义调用走 CLI 还是走 MCP，判定结论必然逐字一致。

实现纪律：本文件是**薄壳**，所有业务逻辑在 `matlab_cli/core.py`。
"""

import json
from typing import Optional

from .core import dispatch
from .envelope import canonical_json, verdict

SERVER_NAME = "matlab-cli"

#: 工具名 -> CLI 命令（一一对应）
TOOL_COMMANDS = {
    "matlab_doctor": "doctor",
    "matlab_list": "list",
    "matlab_describe": "describe",
    "matlab_run": "run",
    "matlab_script": "script",
    "matlab_session": "session",
    "matlab_bench": "bench",
    "matlab_job": "job",
    "matlab_schema": "schema",
}


def _result(payload, exit_code):
    """统一返回：(信封 JSON 文本, 判定元信息 JSON 文本)。"""
    meta = {
        "ok": bool(payload.get("ok")),
        "exit_code": int(exit_code),
        "verdict": verdict(payload, exit_code),
    }
    return (canonical_json(payload),
            json.dumps(meta, ensure_ascii=False, indent=2))


def build_server():
    """构造 MCP 服务器（返回 MCPServer 实例）。"""
    try:
        from mcp.server.mcpserver import MCPServer
    except Exception as e:  # pragma: no cover
        raise RuntimeError(
            "MCP SDK 不可用：%s（pip install 'mcp>=2,<3'）" % e)

    from . import __version__

    server = MCPServer(
        name=SERVER_NAME,
        version=__version__,
        instructions=(
            "matlab-cli 的 MCP 出口。所有工具返回值的第一段文本是**统一信封 JSON**"
            "（与 CLI stdout 逐字相同）：ok=false 表示失败，error.code 是稳定错误码，"
            "退出码 = error-codes.json 里该码的 exit。第二段文本是判定元信息"
            "（exit_code + verdict）。"
        ),
    )

    def _opts(backend: Optional[str] = None,
              timeout: Optional[float] = None,
              queue_timeout: Optional[float] = None,
              cap_dir: Optional[str] = None,
              registry: Optional[str] = None,
              matlab: Optional[str] = None,
              session: Optional[str] = None,
              cwd: Optional[str] = None,
              artifact_dir: Optional[str] = None,
              max_sessions: Optional[int] = None,
              idle_timeout: Optional[int] = None,
              name: Optional[str] = None,
              alias: Optional[str] = None,
              calls: Optional[int] = None,
              repeat: Optional[int] = None,
              what: Optional[str] = None,
              brief: Optional[bool] = None,
              strict: Optional[bool] = None,
              detached: Optional[bool] = None,
              hold: Optional[bool] = None,
              expr: Optional[str] = None,
              expr_file: Optional[str] = None,
              set_values: Optional[list] = None,
              capture_workspace: Optional[bool] = None,
              surface: Optional[bool] = None,
              auto_session: Optional[bool] = None,
              keep_workspace: Optional[bool] = None,
              artifact_allow_outside: Optional[bool] = None,
              filter: Optional[str] = None,
              limit: Optional[int] = None,
              offset: Optional[int] = None,
              out_file: Optional[str] = None,
              out_format: Optional[str] = None,
              wait: Optional[float] = None,
              batch: Optional[str] = None,
              batch_file: Optional[str] = None):
        o: dict = {}
        for k, v in (("backend", backend), ("timeout", timeout),
                     ("queue_timeout", queue_timeout), ("cap_dir", cap_dir),
                     ("registry", registry), ("matlab", matlab),
                     ("session", session), ("cwd", cwd),
                     ("artifact_dir", artifact_dir),
                     ("max_sessions", max_sessions),
                     ("idle_timeout", idle_timeout), ("name", name),
                     ("alias", alias), ("calls", calls), ("repeat", repeat),
                     ("what", what), ("batch", batch),
                     ("batch_file", batch_file),
                     ("filter", filter), ("limit", limit),
                     ("offset", offset), ("out_file", out_file),
                     ("out_format", out_format), ("wait", wait)):
            if v is not None:
                o[k] = v
        for k, v in (("brief", brief), ("strict", strict),
                     ("detached", detached), ("hold", hold),
                     ("capture_workspace", capture_workspace),
                     ("surface", surface), ("auto_session", auto_session),
                     ("keep_workspace", keep_workspace),
                     ("artifact_allow_outside", artifact_allow_outside)):
            if v is not None:
                o[k] = bool(v)
        if set_values:
            o["set"] = list(set_values)
        if expr is not None:
            o["expr"] = expr
        if expr_file is not None:
            o["expr_file"] = expr_file
        return o

    @server.tool(
        name="matlab_doctor",
        description=("环境自检：MATLAB 路径/版本/许可/冷启动耗时/后端可用性/会话状态。"
                     "surface=True 时额外给出**能力面**（按能力域报告支持状态 + 工具箱/许可探测）。"
                     "strict=True 时任一检查项 FAIL 即以退出码 4 失败"
                     "（默认只报 output.healthy / output.failed_checks）。"
                     "对应 CLI：matlab-cli doctor [--surface] [--strict]。"
                     "返回统一信封 JSON。"),
    )
    def matlab_doctor(repeat: int = 1, backend: str = "auto", cap_dir: str = "",
                      registry: str = "", matlab: str = "", session: str = "",
                      timeout: float = 0, queue_timeout: float = 0,
                      surface: bool = False, strict: bool = False,
                      out_file: str = "", out_format: str = "") -> tuple:
        payload, code = dispatch("doctor", [], _opts(
            repeat=repeat, backend=backend, cap_dir=cap_dir or None,
            registry=registry or None, matlab=matlab or None,
            session=session or None, timeout=timeout or None,
            queue_timeout=queue_timeout or None, surface=surface,
            strict=strict or None,
            out_file=out_file or None, out_format=out_format or None))
        return _result(payload, code)

    @server.tool(
        name="matlab_list",
        description=("能力发现：列出可调用的 .m 函数/脚本，含来源路径、函数签名、"
                     "docstring 首行、文件 sha256、所需工具箱。"
                     "filter 按 id/relpath 子串过滤（大小写不敏感）；"
                     "limit/offset 分页（output.total 是过滤后、分页前的总条数）。"
                     "对应 CLI：matlab-cli list。返回统一信封 JSON。"),
    )
    def matlab_list(cap_dir: str = "", registry: str = "",
                    brief: bool = False, strict: bool = False,
                    filter: str = "", limit: int = 0,
                    offset: int = 0, out_file: str = "",
                    out_format: str = "") -> tuple:
        payload, code = dispatch("list", [], _opts(
            cap_dir=cap_dir or None, registry=registry or None,
            brief=brief, strict=strict, filter=filter or None,
            limit=limit or None, offset=offset or None,
            out_file=out_file or None, out_format=out_format or None))
        return _result(payload, code)

    @server.tool(
        name="matlab_describe",
        description=("单个能力的完整说明：签名/参数类型/输出/docstring/来源与 sha256，"
                     "外加可直接照抄的调用模板（output.call）。"
                     "id 不存在时以 USAGE_UNKNOWN_CAPABILITY（退 2）失败并给出相近候选。"
                     "对应 CLI：matlab-cli describe <id>。返回统一信封 JSON。"),
    )
    def matlab_describe(id: str = "", cap_dir: str = "",
                        registry: str = "", out_file: str = "",
                        out_format: str = "") -> tuple:
        payload, code = dispatch("describe", [id] if id else [], _opts(
            cap_dir=cap_dir or None, registry=registry or None,
            out_file=out_file or None, out_format=out_format or None))
        return _result(payload, code)

    @server.tool(
        name="matlab_run",
        description=("调用一个 .m 函数。args 是 JSON 对象字面量（按函数签名取参）。"
                     "**通用执行入口**：expr 给了任意 MATLAB 代码（此时 fn 可省）；"
                     "长代码用 expr_file 从文件读（与 expr 互斥）；"
                     "set 是 ['name=<json>', ...]，先写工作区变量再执行；"
                     "capture_workspace=True 读回工作区变量；"
                     "keep_workspace=True 保留上一次调用留下的工作区变量"
                     "（默认每次调用开始清空，见 CONTRACT §9.7）。"
                     "batch/batch_file 传 JSON 数组可一次提交多个 run；"
                     "与 expr/args/args_file 互斥。"
                     "对应 CLI：matlab-cli run <fn> --args '<json>' / --expr '<code>' "
                     "--expr-file <path> "
                     "--set name=<json> / --capture-workspace / --keep-workspace / "
                     "--batch '<json>' / --batch-file <path>。"
                     "返回统一信封 JSON。"),
    )
    # ---- args / expr / batch / batch_file 的运行时标注必须**恰好**是 str ----
    #
    # MCP SDK 2.3.0 的 FuncMetadata.pre_parse_json 用
    #     field_info.annotation is not str
    # 判断“这是不是个 JSON 字符串参数”，是就把字符串先 json.loads 成 dict。
    # 这四个参数**正是** JSON 字符串（--args 是 JSON 对象字面量）⇒
    # 一旦标成 Optional[str]，SDK 会把 '{"a": 1}' 预解析成 dict，
    # 随后的 schema 校验直接失败（工具整个不可用，实测 8 个 MCP 用例红）。
    # ⇒ 运行时标注保持 str；mypy 的隐式 Optional 报错就地豁免并写明理由。
    #    （set 是**数组**参数，标 Optional 安全：SDK 的预解析对它正是想要的。）
    def matlab_run(fn: str = "",
                   args: str = None,  # type: ignore[assignment]
                   backend: str = "auto",
                   cap_dir: str = "", registry: str = "", matlab: str = "",
                   session: str = "", timeout: float = 0, queue_timeout: float = 0,
                   cwd: str = "", artifact_dir: str = "",
                   expr: str = None,  # type: ignore[assignment]
                   expr_file: str = "",
                   set: Optional[list[str]] = None,
                   capture_workspace: bool = False,
                   keep_workspace: bool = False,
                   artifact_allow_outside: bool = False,
                   batch: str = None,  # type: ignore[assignment]
                   batch_file: str = None,  # type: ignore[assignment]
                   out_file: str = "", out_format: str = "",
                   ) -> tuple:
        o = _opts(backend=backend, cap_dir=cap_dir or None,
                  registry=registry or None, matlab=matlab or None,
                  session=session or None, timeout=timeout or None,
                  queue_timeout=queue_timeout or None, cwd=cwd or None,
                  artifact_dir=artifact_dir or None, expr=expr,
                  expr_file=expr_file or None,
                  set_values=set, capture_workspace=capture_workspace,
                  keep_workspace=keep_workspace,
                  artifact_allow_outside=artifact_allow_outside,
                  batch=batch, batch_file=batch_file,
                  out_file=out_file or None, out_format=out_format or None)
        # None=未提供；显式空串/"{}" 必须原样转发，不能与缺省混淆。
        # 否则 MCP 会把 --batch '' 静默改成单条调用，或吞掉 batch 与 args 冲突。
        if args is not None:
            o["args"] = args
        payload, code = dispatch("run", [fn] if fn else [], o)
        return _result(payload, code)

    @server.tool(
        name="matlab_script",
        description=("运行一个 .m 脚本，返回捕获的控制台输出。"
                     "capture_workspace=True 时读回脚本留下的工作区变量；"
                     "keep_workspace=True 保留上一次调用留下的工作区变量"
                     "（默认每次调用开始清空，见 CONTRACT §9.7）。"
                     "对应 CLI：matlab-cli script <file.m> [--capture-workspace] "
                     "[--keep-workspace]。返回统一信封 JSON。"),
    )
    def matlab_script(path: str, backend: str = "auto", cap_dir: str = "",
                      registry: str = "", matlab: str = "", session: str = "",
                      timeout: float = 0, queue_timeout: float = 0,
                      cwd: str = "", capture_workspace: bool = False,
                      keep_workspace: bool = False,
                      artifact_allow_outside: bool = False,
                      out_file: str = "", out_format: str = "") -> tuple:
        payload, code = dispatch("script", [path], _opts(
            backend=backend, cap_dir=cap_dir or None, registry=registry or None,
            matlab=matlab or None, session=session or None,
            timeout=timeout or None, queue_timeout=queue_timeout or None,
            cwd=cwd or None, capture_workspace=capture_workspace,
            keep_workspace=keep_workspace,
            artifact_allow_outside=artifact_allow_outside,
            out_file=out_file or None, out_format=out_format or None))
        return _result(payload, code)

    @server.tool(
        name="matlab_session",
        description=("共享 MATLAB 会话管理：list|start|stop|status|gc。"
                     "start 用 detached=true 起常驻会话，之后的 run/script 自动附着。"
                     "对应 CLI：matlab-cli session <action>。返回统一信封 JSON。"),
    )
    def matlab_session(action: str = "list", name: str = "", alias: str = "default",
                       detached: bool = False, hold: bool = False,
                       max_sessions: int = 0, idle_timeout: int = 0,
                       backend: str = "auto", matlab: str = "",
                       out_file: str = "", out_format: str = "") -> tuple:
        payload, code = dispatch("session", [action], _opts(
            name=name or None, alias=alias, detached=detached, hold=hold,
            max_sessions=max_sessions or None, idle_timeout=idle_timeout or None,
            backend=backend, matlab=matlab or None,
            out_file=out_file or None, out_format=out_format or None))
        return _result(payload, code)

    @server.tool(
        name="matlab_bench",
        description=("实测冷启动 vs 热调用延迟（batch 冷启动 / 引擎热调用 / 完整协议）。"
                     "对应 CLI：matlab-cli bench。返回统一信封 JSON。"),
    )
    def matlab_bench(calls: int = 30, repeat: int = 3, backend: str = "auto",
                     cap_dir: str = "", matlab: str = "",
                     timeout: float = 0, out_file: str = "",
                     out_format: str = "") -> tuple:
        payload, code = dispatch("bench", [], _opts(
            calls=calls, repeat=repeat, backend=backend,
            cap_dir=cap_dir or None, matlab=matlab or None,
            timeout=timeout or None,
            out_file=out_file or None, out_format=out_format or None))
        return _result(payload, code)

    @server.tool(
        name="matlab_job",
        description=("异步长作业：action=submit 立刻返回 job id（后台 worker 跑一次 run），"
                     "之后用 status/result/cancel 跟进，list 看全部、purge 清已结束的。"
                     "submit 的参数面与 matlab_run 相同（fn/args/expr/expr_file/set/batch/"
                     "batch_file/capture_workspace/…）；"
                     "result 回放那次调用的**原信封**（ok/error/exit_code 与同步调用一致），"
                     "wait>0 时最多等这么多秒让作业跑完。"
                     "对应 CLI：matlab-cli job <action>。返回统一信封 JSON。"),
    )
    # args / expr / batch / batch_file 的标注必须**恰好**是 str（见 matlab_run 的说明）：
    # 标成 Optional[str] 会被 SDK 预解析成 dict，schema 校验直接失败。
    def matlab_job(action: str = "list", fn: str = "", id: str = "",
                   args: str = None,  # type: ignore[assignment]
                   expr: str = None,  # type: ignore[assignment]
                   expr_file: str = "",
                   set: Optional[list[str]] = None,
                   batch: str = None,  # type: ignore[assignment]
                   batch_file: str = None,  # type: ignore[assignment]
                   capture_workspace: bool = False,
                   keep_workspace: bool = False,
                   artifact_allow_outside: bool = False,
                   backend: str = "auto", cap_dir: str = "", registry: str = "",
                   matlab: str = "", session: str = "", timeout: float = 0,
                   queue_timeout: float = 0, cwd: str = "",
                   artifact_dir: str = "", wait: float = 0,
                   out_file: str = "", out_format: str = "") -> tuple:
        o = _opts(backend=backend, cap_dir=cap_dir or None,
                  registry=registry or None, matlab=matlab or None,
                  session=session or None, timeout=timeout or None,
                  queue_timeout=queue_timeout or None, cwd=cwd or None,
                  artifact_dir=artifact_dir or None, expr=expr,
                  expr_file=expr_file or None, set_values=set,
                  capture_workspace=capture_workspace,
                  keep_workspace=keep_workspace,
                  artifact_allow_outside=artifact_allow_outside,
                  batch=batch, batch_file=batch_file, wait=wait or None,
                  out_file=out_file or None, out_format=out_format or None)
        if args is not None:
            o["args"] = args
        # fn / id 都给 ⇒ 两个位置参数 ⇒ core 按 arity 显式拒绝（绝不静默忽略）
        positionals = [action] + [v for v in (fn, id) if v]
        payload, code = dispatch("job", positionals, o)
        return _result(payload, code)

    @server.tool(
        name="matlab_schema",
        description=("导出机器可读契约：what = envelope|errors|type-mapping|all。"
                     "envelope = 信封 JSON Schema；errors = 退出码与错误码字典；"
                     "type-mapping = JSON↔MATLAB 类型映射表。"
                     "对应 CLI：matlab-cli schema --what <what>。返回统一信封 JSON。"),
    )
    def matlab_schema(what: str = "all", out_file: str = "",
                      out_format: str = "") -> tuple:
        payload, code = dispatch("schema", [], _opts(
            what=what, out_file=out_file or None,
            out_format=out_format or None))
        return _result(payload, code)

    return server


def main(argv=None):
    """以 stdio 传输启动 MCP 服务器。"""
    from .cli import force_utf8
    force_utf8()
    server = build_server()
    server.run("stdio")


if __name__ == "__main__":
    main()

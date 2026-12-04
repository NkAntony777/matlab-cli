# -*- coding: utf-8 -*-
"""matlab-cli 命令行入口（薄壳）。

本文件**只做三件事**：参数解析 -> 调 `core.dispatch` -> 渲染。
业务逻辑全在 `matlab_cli/core.py`（CLI / MCP / 库三入口共用的唯一实现），
这样同一次调用走 CLI 还是走 MCP，判定结论必然逐字一致。

对齐同期 CLI 项目的约定：
  - 信封 { ok, schema_version, type, provider, input, output, warnings, error, provenance }
  - 退出码可判定：0 成功 / 1 运行错 / 2 用法错 / 3 输入非法 / 4 能力或后端不可用
                 / 5 内部错 / 6 超时
  - 非 --debug 不打印堆栈（堆栈只走 stderr）
"""

import json
import sys

from . import core
from .core import COMMANDS, GLOBAL_OPTIONS
from .envelope import canonical_json, ok_envelope
from .errors import ERR_CODES, EXIT, EXIT_MEANING, CliError

#: 布尔开关（不带值）
BOOLEAN_OPTIONS = (
    "json", "text", "human", "debug", "strict", "brief", "detached", "hold",
    "help", "version", "auto_session", "no_auto_session", "capture_workspace",
    "surface", "exit_after_call", "keep_workspace", "stop_servicehost",
    "artifact_allow_outside",
)

#: 取值选项（键名用下划线；命令行上写 `--cap-dir` 会被规范化成 cap_dir）
VALUE_OPTIONS = (
    "backend", "timeout", "queue_timeout", "cap_dir", "registry", "matlab",
    "session", "cwd", "artifact_dir", "max_sessions", "idle_timeout",
    "args", "args_file", "name", "alias", "calls", "repeat", "what",
    "expr", "expr_file", "set", "batch", "batch_file",
    "filter", "limit", "offset", "out_file", "out_format", "wait",
)

#: 可**重复**的选项（收集成列表）
REPEATABLE_OPTIONS = ("set",)

_ALL_OPTIONS = tuple(BOOLEAN_OPTIONS) + tuple(VALUE_OPTIONS)


def _norm(name):
    return name.replace("-", "_")


def parse_args(argv):
    """解析 argv -> (位置参数, 规范化选项)。"""
    opts = {}
    positionals = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            name = a[2:]
            value = None
            if "=" in name:
                name, value = name.split("=", 1)
            key = _norm(name)
            if key not in _ALL_OPTIONS:
                raise CliError(
                    "USAGE_UNKNOWN_OPTION",
                    "未知选项：--%s" % name,
                    path="--%s" % name,
                    hint="跑 `matlab-cli --help` 看全局选项",
                )
            if key in BOOLEAN_OPTIONS:
                opts[key] = True if value is None else value.lower() in ("1", "true", "yes")
            elif key in REPEATABLE_OPTIONS:
                if value is None:
                    i += 1
                    if i >= len(argv):
                        raise CliError(
                            "USAGE_MISSING_ARGUMENT",
                            "选项 --%s 缺值" % name,
                            path="--%s" % name,
                        )
                    value = argv[i]
                opts.setdefault(key, []).append(value)
            else:
                if value is None:
                    i += 1
                    if i >= len(argv):
                        raise CliError(
                            "USAGE_MISSING_ARGUMENT",
                            "选项 --%s 缺值" % name,
                            path="--%s" % name,
                        )
                    value = argv[i]
                opts[key] = value
        else:
            positionals.append(a)
        i += 1
    return positionals, opts


def _help_payload():
    return ok_envelope(
        type_="help",
        provider="matlab-cli",
        input_={},
        output={
            "commands": COMMANDS,
            "globalOptions": GLOBAL_OPTIONS,
            "exitCodes": [
                {"exit": c, "meaning": EXIT_MEANING[c]} for c in sorted(EXIT_MEANING)
            ],
            "errorCodes": sorted(ERR_CODES),
            "schema_version": core.SCHEMA_VERSION,
        },
        provenance={"kind": "help", "provider": "matlab-cli", "evidence": [],
                    "residual": None},
    )


def _wants_text(opts):
    """人读渲染：--human（推荐）或 --text（别名）。"""
    return bool(opts.get("human") or opts.get("text"))


def render_text(payload):
    """人读渲染（--text）。**不是**契约的一部分，契约永远是 JSON 信封。"""
    if not payload.get("ok"):
        e = payload.get("error") or {}
        lines = ["[错误] %s: %s" % (e.get("code"), e.get("message"))]
        if e.get("path"):
            lines.append("  位置: %s" % e["path"])
        if e.get("hint"):
            lines.append("  提示: %s" % e["hint"])
        return "\n".join(lines)
    t = payload.get("type")
    out = payload.get("output") or {}
    lines = ["[ok] %s" % t]
    if t == "doctor":
        for c in out.get("checks", []):
            lines.append("  %-22s %s  %s" % (c["name"], "OK  " if c["ok"] else "FAIL",
                                             c["detail"]))
        lines.append("  mode = %s" % out.get("mode"))
    elif t == "capability-list":
        for c in out.get("capabilities", []):
            if isinstance(c, dict) and c.get("signature_error"):
                lines.append("  %-24s (签名解析失败) %s"
                             % (c.get("id"), c.get("relpath", "")))
            elif isinstance(c, dict):
                lines.append("  %-24s (%s)  %s"
                             % (c.get("id"), ", ".join(c.get("params") or []),
                                c.get("relpath", "")))
    elif t == "bench":
        for k in sorted(out.keys()):
            lines.append("  %-28s %s" % (k, out[k]))
    elif t == "schema":
        for k in sorted(out.keys()):
            lines.append("  %s: <%d 字节>" % (k, len(str(out[k]))))
    else:
        lines.append(canonical_json(out))
    for w in payload.get("warnings") or []:
        lines.append("  [警告] %s: %s" % (w.get("code"), w.get("message")))
    prov = payload.get("provenance") or {}
    if prov.get("duration_ms") is not None:
        lines.append("  [耗时] %s ms  后端=%s  模式=%s  MATLAB=%s"
                     % (prov.get("duration_ms"), prov.get("backend"),
                        prov.get("mode"),
                        (prov.get("matlab") or {}).get("version")))
    return "\n".join(lines)


def force_utf8():
    """机器通道（管道/文件/重定向）强制 UTF-8。

    交互式终端沿用系统代码页（中文 Windows 上人读得舒服）；
    一旦 stdout 不是终端（Agent 管道、文件重定向、MCP stdio），
    立刻切到 UTF-8 —— 否则中文会被按 GBK 解成乱码。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            if not stream.isatty():
                # newline="\n"：Windows 默认会把 \n 翻成 \r\n，
                # 那会让 CLI stdout 与 MCP 的返回文本**不再逐字节相同**。
                stream.reconfigure(encoding="utf-8", errors="replace",
                                   newline="\n")
        except Exception:
            pass


def _write(stream, text):
    """写一行到指定流；**任何**失败都只是返回 False，绝不抛。"""
    try:
        stream.write(text + "\n")
        stream.flush()
        return True
    except Exception:
        return False


def _emit(payload):
    """信封的**唯一**出口：写不出去时逐级兜底，但绝不吞掉可判定的失败。

    `canonical_json` 的 CliError（深度守卫 / 非有限值）**照旧上抛**：那是一次
    可判定的失败（退 3），绝不能在这里被吞成"换个编码再写一遍"——信封本身
    不合法时，写出去也是错的。

    写不出去的三级兜底（每级先 stdout 再 stderr，**绝不抛**）：
      1. canonical JSON（正常路径，字节级与 MCP 一致）；
      2. 纯 ASCII 的等价 JSON —— 终端代码页（如 cp936）装不下中文时
         UnicodeEncodeError 会把**真实信封**整个吞掉，换成 \\uXXXX 转义后
         内容一字不少；
      3. 都写不进去（管道已断）就只剩"尽力而为"，返回 False。
    """
    bodies = [canonical_json(payload)]
    try:
        bodies.append(json.dumps(payload, ensure_ascii=True,
                                 allow_nan=False, default=str))
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        for body in bodies:
            if _write(stream, body):
                return True
    return False


def _emit_fallback(payload):
    """兜底出口：连序列化都可能再炸 ⇒ 任何异常都退到手写的最小合法信封。"""
    try:
        return _emit(payload)
    except Exception:
        pass
    minimal = ('{"ok":false,"schema_version":"%s","type":"error",'
               '"provider":"matlab-cli","input":{},"output":{},"warnings":[],'
               '"error":{"code":"INTERNAL_ERROR","message":"信封序列化失败",'
               '"path":null,"hint":"加 --debug 重跑，堆栈会写到 stderr",'
               '"detail":null},"provenance":{}}' % core.SCHEMA_VERSION)
    for stream in (sys.stdout, sys.stderr):
        if _write(stream, minimal):
            return True
    return False


def _emit_text(payload, text):
    """人读渲染写不出去（终端编码装不下 / 管道已断）⇒ 退回合法的 JSON 信封。

    `--text` 本来就**不是**契约的一部分；契约永远是 JSON 信封，所以人读通道
    坏掉时回落到信封比丢掉整次调用要好。
    """
    if _write(sys.stdout, text):
        return True
    return _emit(payload)


def main(argv=None):
    """CLI 入口。返回退出码（**唯一**的错误出口）。

    兜底纪律（P0-2 的落点）：**任何**异常都必须产出合法信封——
      - `CliError`（如 canonical_json 的深度守卫）⇒ 按登记码给退出码；
      - `KeyboardInterrupt` ⇒ 中断也是一次**没跑完的调用**，结果不确定，
        复用已登记的 `TIMEOUT`（退 6：不自动重放、先确认 MATLAB 侧状态），
        不新立错误码（§3 的码集合是冻结的）；
      - 其它异常 ⇒ 退 5 + `INTERNAL_ERROR`（`--debug` 时堆栈写 stderr）。
    绝不允许 stdout 为空或裸 traceback：退出码 1 只属于 MATLAB 运行期错误，
    解析/序列化阶段的崩溃绝不配占用它。
    """
    force_utf8()
    if argv is None:
        argv = sys.argv[1:]
    try:
        return _main(argv)
    except CliError as e:
        _emit_fallback(core.err_envelope(e))
        return e.exit_code
    except KeyboardInterrupt:
        if "--debug" in argv:
            import traceback
            traceback.print_exc(file=sys.stderr)
        _emit_fallback(core.err_envelope(CliError(
            "TIMEOUT",
            "调用被中断（SIGINT / Ctrl+C）",
            detail={"interrupted": True, "signal": "SIGINT"},
            hint="MATLAB 侧可能仍在执行，结果不确定——确认状态后再决定是否重试")))
        return EXIT["TIMEOUT"]
    except Exception as e:  # 兜底：绝不裸 traceback、绝不出空 stdout
        if "--debug" in argv:
            import traceback
            traceback.print_exc(file=sys.stderr)
        _emit_fallback(core.err_envelope(
            CliError("INTERNAL_ERROR", "内部错误：%s" % e)))
        return EXIT["INTERNAL"]


def _main(argv):
    """main 的主体（拆出来，让顶层兜底 except 能包住整个流程）。"""
    positionals, opts = parse_args(argv)

    if opts.get("version"):
        from . import __version__
        _emit(ok_envelope(
            type_="version", provider="matlab-cli", input_={},
            output={"version": __version__},
            provenance={"kind": "help", "provider": "matlab-cli", "evidence": [],
                        "residual": None}))
        return EXIT["OK"]

    if opts.get("help"):
        payload = _help_payload()
        if _wants_text(opts):
            _emit_text(payload, render_text(payload))
        else:
            _emit(payload)
        return EXIT["OK"]

    if not positionals:
        # P1-4：USAGE_NO_COMMAND 的**真实触发点**。改前裸调用退 0 打 help——
        # 错误码字典里"未指定命令"永远发不出，Agent 漏传命令也得不到
        # 可判定失败。显式 --help 仍然退 0 打帮助（求助与漏传是两回事）。
        raise CliError(
            "USAGE_NO_COMMAND",
            "未指定命令（可用：%s）" % ", ".join(sorted(COMMANDS)),
            hint="运行 `matlab-cli --help` 看命令面")

    command = positionals[0]
    payload, code = core.dispatch(command, positionals[1:], opts)
    if _wants_text(opts):
        _emit_text(payload, render_text(payload))
    else:
        _emit(payload)
    return code


def main_entry():
    """console_scripts 入口。"""
    sys.exit(main(sys.argv[1:]))

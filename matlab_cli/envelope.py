# -*- coding: utf-8 -*-
"""统一输出信封：**所有**命令（含 MCP）的输出都从这里出去。

冻结形态（`schemas/envelope.schema.json` 与本模块必须逐字一致）：

    成功
    {
      "ok": true,
      "schema_version": "1.0",
      "type": "<能力 id | 命令类型>",
      "provider": "matlab:<version> | matlab-cli",
      "input": {...},
      "output": {...},
      "warnings": [ {"code": "...", "message": "..."} ],
      "error": null,
      "provenance": {...}
    }

    失败
    {
      "ok": false,
      "schema_version": "1.0",
      "type": "error",
      "provider": "matlab-cli",
      "input": {...},
      "output": {},
      "warnings": [],
      "error": {"code": "...", "message": "...", "path": ..., "hint": "...", "detail": {...}},
      "provenance": {...}
    }

与同期 CLI 约定的关系（**超集，不是第四套**）：
  - 成功信封 = 既有约定的 8 键（ok/schema_version/type/provider/input/output/warnings/provenance）
    **加上** `error: null`；
  - 失败信封 = 既有约定的 4 键（ok/error）**加上**其余键的零值；
  - ⇒ 任何按 `payload.ok` / `payload.error.code` 读旧信封的消费者**不受影响**。

纪律：
  - 失败**也输出 JSON**；默认**不打印堆栈**（`--debug` 才写 stderr）。
  - `output` 保持确定性（同样输入 → 同样输出）；随调用变化的信息只放 `provenance`。
  - 键顺序固定 ⇒ CLI 的 stdout 与 MCP 的返回值可以**逐字比对**。
"""

from .errors import ERR_CODES, CliError

SCHEMA_VERSION = "1.0"

#: 信封的固定键顺序（写死 ⇒ 序列化逐字可比）
ENVELOPE_KEYS = (
    "ok",
    "schema_version",
    "type",
    "provider",
    "input",
    "output",
    "warnings",
    "error",
    "provenance",
)

PROVIDENCE_KINDS = (
    "matlab-execution",
    "matlab-script",
    "source-scan",
    "environment-probe",
    "measurement",
    "session-state",
    "schema",
    "help",
    "mcp",
)


def _ordered(payload):
    """按固定键顺序重排信封；未知键追加在后面（不丢信息）。"""
    out = {}
    for key in ENVELOPE_KEYS:
        if key in payload:
            out[key] = payload[key]
    for key in payload:
        if key not in out:
            out[key] = payload[key]
    return out


def ok_envelope(type_, provider, input_=None, output=None, warnings=None,
                provenance=None, error=None):
    """成功信封。error 恒为 null（键存在，便于机器判别）。"""
    return _ordered({
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "type": type_,
        "provider": provider,
        "input": input_ if input_ is not None else {},
        "output": output if output is not None else {},
        "warnings": warnings if warnings is not None else [],
        "error": error,
        "provenance": provenance or {},
    })


def err_envelope(err, type_="error", provider="matlab-cli", input_=None,
                 warnings=None, provenance=None):
    """失败信封：code 一定是已登记的错误码，绝不只给人类文本。"""
    code = getattr(err, "code", None)
    if code not in ERR_CODES:
        code = "INTERNAL_ERROR"
    entry = ERR_CODES[code]
    detail = getattr(err, "detail", None)
    error = {
        "code": code,
        "message": getattr(err, "message", None) or entry["summary"],
        "path": getattr(err, "path", None),
        "hint": getattr(err, "hint", None) if getattr(err, "hint", None) is not None else entry["hint"],
        "detail": detail,
    }
    return _ordered({
        "ok": False,
        "schema_version": SCHEMA_VERSION,
        "type": type_,
        "provider": provider,
        "input": input_ if input_ is not None else {},
        "output": {},
        "warnings": warnings if warnings is not None else [],
        "error": error,
        "provenance": provenance or {},
    })


#: JSON 树的嵌套层级上限（P0-2 的落点）。选值依据：
#:  ① MATLAB 入参/出参的 struct/cell 现实嵌套 ≤ 10 层，64 已有数倍富余；
#:  ② `json.dumps(..., indent=2)` 走**纯 Python 编码器**（每层约一个栈帧），
#:     约 1000 层爆 RecursionError（本机实测：990 层仍正常、1000 层爆栈）——
#:     64 与爆栈点有 15 倍安全边际，且判定**不依赖调用栈深度**；
#:  ③ 超过即显式报错给 code + path，绝不静默放行、绝不裸崩溃。
MAX_JSON_DEPTH = 64


def _extend_path(path, key):
    """路径拼接：dict 键走 `.key`，list 下标走 `[i]`（只给容器子节点用）。"""
    return "%s.%s" % (path, key) if isinstance(key, str) \
        else "%s[%d]" % (path, key)


#: 标量类型集合（深度体检的"宽而浅"快路用）
_SCALAR_TYPES = frozenset((int, float, str, bool, type(None)))

#: JSON 整数可被 MATLAB double **精确**表示的上限（2^53 = 9007199254740992）。
#: 超过它的 JSON 整数一旦进 MATLAB 就静默丢精度（类型映射表 int64|uint64 行
#: 的 partial 语义）⇒ 入参侧**显式报错**，绝不静默降级（P1-5）。
#: 出参侧由 MATLAB 的 mc_encode.m 留痕（diagnostics INT64_PRECISION）。
INT64_EXACT_LIMIT = 2 ** 53


def _int64_overflow(value):
    """这个 JSON 整数是否超出 double 的**精确**范围（bool 不算数值）。

    只判 ``int``：只有 JSON **整数**字面量才带"精确"的承诺，越界必须报错
    （P1-5）。float 一律放行 —— 它本身就是近似值，调用方写 ``1e300`` 时
    早就不指望末位精确，拦它只会把合法的科学计数法传参判死。
    """
    return (type(value) is int
            and not (-INT64_EXACT_LIMIT <= value <= INT64_EXACT_LIMIT))


def _int64_precision_error(where, path, value):
    """入参里的 JSON 整数超出 2^53 精确范围（P1-5）：显式报错 + hint。"""
    return CliError(
        "INPUT_INVALID_VALUE",
        "%s 含超出 2^53 精确整数范围的 JSON 整数：%s（值 %r；"
        "MATLAB double 只能精确表示 ±2^53 内的整数，传进去会静默丢精度）"
        % (where, path, value),
        path=path,
        hint="超过 2^53 的整数无法经 JSON number 无损传给 MATLAB；"
             "确需精度的整数请改成字符串传入，让 MATLAB 侧自行解析",
        detail={"where": where, "json_type": "integer",
                "exact_limit": INT64_EXACT_LIMIT, "path": path})


def _null_error(where, path):
    """入参里的 JSON null：类型映射表标的是 unsupported（CONTRACT §4）。"""
    return CliError(
        "INPUT_TYPE_UNSUPPORTED",
        "%s 含 JSON null：%s（MATLAB 没有 null，入参方向不支持）"
        % (where, path),
        path=path,
        hint="要传空值就显式传 []（空数组）或 \"\"；需要缺省就整个省略该参数",
        detail={"where": where, "json_type": "null",
                "matlab_type": "null", "path": path})


def _check_int64_scalars(node, path, where, types):
    """宽而浅容器里的 JSON 数值精度检查（P1-5，scan_json_depth 快路内调用）。

    性能口径（**不许回归** bigdata 路径）：
      - 纯整数/纯浮点容器（1e6 元素传参的常见形态）走 **C 级** max/min 判定，
        零 Python 逐元素开销；
      - 混合标量容器才逐元素筛（这类容器本来就小）；
      - 只有真越界时才做精确定位（错误路径，成本无关）。
    """
    values = node.values() if isinstance(node, dict) else node
    if types == {int}:
        # 纯整数容器：只要极值都在 ±2^53 内，就不可能有越界整数。
        if max(values) <= INT64_EXACT_LIMIT and min(values) >= -INT64_EXACT_LIMIT:
            return
    elif not any(_int64_overflow(x) for x in values):
        return
    # 错误路径：找第一个越界数值，给出精确 error.path
    items = node.items() if isinstance(node, dict) else enumerate(node)
    for key, child in items:
        if _int64_overflow(child):
            raise _int64_precision_error(where, _extend_path(path, key), child)


def _too_deep_error(where, limit, path, depth):
    """嵌套超限的统一错误（scan_json_tree / scan_json_depth 共用）。"""
    return CliError(
        "INPUT_INVALID_VALUE",
        "%s 的 JSON 嵌套超过 %d 层上限（%s 处已 %d 层）"
        % (where, limit, path, depth),
        path=path,
        hint="把嵌套结构拆平或分块传参；%d 层是本 CLI 的 JSON 嵌套上限"
             "（envelope.MAX_JSON_DEPTH）" % limit,
        detail={"where": where, "limit": limit, "depth": depth,
                "path": path})


def scan_json_tree(value, limit=MAX_JSON_DEPTH, where="payload", finite=True):
    """**迭代式** JSON 树体检：显式栈遍历，**自身绝不递归**（不会再爆栈）。

    三种违规都显式报 `INPUT_INVALID_VALUE`（退 3）并给 `error.path`：
      - 嵌套超过 `limit` 层（P0-2：深层嵌套不再裸崩溃、不再误占退出码 1）；
      - 含 NaN/±Infinity（P0-5：非有限值没有合法 JSON 表示）；
      - 含超出 2^53 精确整数范围的 JSON 整数（P1-5：进 MATLAB 会静默丢精度，
        入参侧显式报错；出参侧的留痕在 MATLAB mc_encode.m 的 INT64_PRECISION）。
        float 不受检：它本身就是近似值，写 `1e300` 的调用方本就不指望末位精确。
      - 含 JSON null（类型映射表：入参方向 unsupported）⇒ INPUT_TYPE_UNSUPPORTED。
        `finite=False` 时跳过这三项——信封方向的非有限值由
        `canonical_json` 的 `allow_nan=False` 兜底成内部错误，大整数由
        MATLAB 侧诊断负责，都绝不静默出境。

    :param value: 待体检的 JSON 树（dict / list / 标量）
    :param limit: 嵌套层级上限（容器计层；标量不计）
    :param where: 人类可读的来源标签（错误信息里用，如 "--args"）
    :param finite: 是否把 NaN/Infinity 判为非法（入参方向开、信封方向关）
    :raise CliError: INPUT_INVALID_VALUE，detail 带 where/limit/depth/path
    """
    from math import isfinite

    def _too_deep(path, depth):
        return _too_deep_error(where, limit, path, depth)

    def _non_finite(path):
        return CliError(
            "INPUT_INVALID_VALUE",
            "%s 含非有限数值（NaN/±Infinity 没有合法 JSON 表示）：%s"
            % (where, path),
            path=path,
            hint="NaN/Infinity 不是合法 JSON；需要非有限值时改用字符串占位，"
                 "或分次计算",
            detail={"where": where, "json_type": "number", "path": path})

    # 只压**容器**子节点 ⇒ 平坦大数组（1e6 个标量）零压栈，热点开销可忽略。
    stack = [(value, 1, "$")]
    while stack:
        node, depth, path = stack.pop()
        if isinstance(node, dict):
            items = node.items()
        elif isinstance(node, (list, tuple)):
            items = enumerate(node)
        else:
            if finite and node is None:
                raise _null_error(where, path)
            if finite and isinstance(node, float) and not isfinite(node):
                raise _non_finite(path)
            if finite and _int64_overflow(node):
                raise _int64_precision_error(where, path, node)
            continue
        if depth > limit:
            raise _too_deep(path, depth)
        for key, child in items:
            t = type(child)
            if t is dict or t is list or t is tuple:
                stack.append((child, depth + 1, _extend_path(path, key)))
            elif t is int or t is str or t is bool or child is None:
                if finite and child is None:
                    raise _null_error(where, _extend_path(path, key))
                if t is int and finite and _int64_overflow(child):
                    raise _int64_precision_error(
                        where, _extend_path(path, key), child)
                continue
            elif isinstance(child, (dict, list, tuple)):
                stack.append((child, depth + 1, _extend_path(path, key)))
            elif finite and isinstance(child, float):
                if not isfinite(child):
                    raise _non_finite(_extend_path(path, key))


def scan_json_depth(value, limit=MAX_JSON_DEPTH, where="payload"):
    """**只查嵌套深度**的迭代式体检（显式栈，自身绝不递归）。

    与 scan_json_tree 的分工：本函数**不查非有限值**——入参方向的非有限值
    由 core._validate_args 在**同一次 C 序列化**（json.dumps 的
    allow_nan=False）里兜底，真要报错时才跑一遍 scan_json_tree 取精确
    path（错误路径，成本无关）。2^53 整数精度检查（P1-5）与 **null 判死**
    则在本函数里同步做：宽而浅的容器走 C 级 max/min 快路，含子容器的
    逐元素分支同样逐个判（口径与 scan_json_tree 逐字一致）。

    为什么多这个入口（2026-11-30 P1）：改前入参体检是
    scan_json_tree（逐元素 Python 循环）＋ json.dumps（算体积）**两遍**
    ⇒ 1e6 标量的传参光体检就多付约 151 ms（float 口径实测 153.7 ms），
    bigdata 余量被白吃一角。现在深度判定只压**容器**，且宽而浅的容器
    走一次 C 级 `set(map(type, children))` 快路整批判定。

    判定口径与 scan_json_tree **逐字一致**：超过 limit 层显式报
    INPUT_INVALID_VALUE（退 3，detail 带 where/limit/depth/path），
    绝不静默放行、绝不裸崩溃。

    :param value: 待体检的 JSON 树（dict / list / 标量）
    :param limit: 嵌套层级上限（容器计层；标量不计）
    :param where: 人类可读的来源标签（错误信息里用，如 "--args"）
    :raise CliError: INPUT_INVALID_VALUE，detail 带 where/limit/depth/path
    """
    stack = [(value, 1, "$")]
    while stack:
        node, depth, path = stack.pop()
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, (list, tuple)):
            children = node
        else:
            # 标量：与 scan_json_tree 同口径（null 判死 + 2^53 精度）
            if node is None:
                raise _null_error(where, path)
            if _int64_overflow(node):
                raise _int64_precision_error(where, path, node)
            continue
        if depth > limit:
            raise _too_deep_error(where, limit, path, depth)
        # **宽而浅快路**：孩子们全是标量 ⇒ 不可能有更深的容器，整批跳过
        # 逐元素 Python 循环（1e6 标量 = 一次 C 级迭代；体检净开销
        # 实测 5.0 ms（int）/ 15.0 ms（float），改前 51.6 / 151.6 ms）。
        types = set(map(type, children))
        if types <= _SCALAR_TYPES:
            # null 判死（类型映射表：入参方向 unsupported）搭同一条 C 级快路。
            # types 是**类型**集合 ⇒ 比的是 type(None)，不是 None 本身。
            if type(None) in types:
                raise _null_error(where, path)
            # P1-5：整数精度检查搭同一条 C 级快路——纯整数容器用 max/min
            # 判定（零逐元素开销），混合容器才逐元素筛；bigdata 路径不回归。
            if int in types:
                _check_int64_scalars(node, path, where, types)
            continue
        # 有容器（或可疑类型）：逐个子节点压栈。深层/病态结构本来就小，
        # 逐元素成本无关；分支语义与 scan_json_tree 完全一致。
        if isinstance(node, dict):
            items = node.items()
        else:
            items = enumerate(node)
        for key, child in items:
            t = type(child)
            if t is dict or t is list or t is tuple:
                stack.append((child, depth + 1, _extend_path(path, key)))
            elif t is int or t is str or t is bool or child is None:
                if child is None:
                    raise _null_error(where, _extend_path(path, key))
                # 修复前这里直接 `continue` —— 只要容器里**还嵌着别的容器**
                # （走不到上面的宽而浅快路），越界大整数就整个漏检：
                # {"a": [1, [2], 9007199254740993]} 会被静默放行进 MATLAB。
                # 而 scan_json_tree 拦得住 ⇒ 两个扫描器口径不一，
                # 偏偏 happy path 用的正是本函数。
                if t is int and _int64_overflow(child):
                    raise _int64_precision_error(
                        where, _extend_path(path, key), child)
                continue
            elif isinstance(child, (dict, list, tuple)):
                stack.append((child, depth + 1, _extend_path(path, key)))


#: 信封紧凑序列化超过这个长度（字符数）就不再缩进打印。
#: 为什么：`indent=2` 走 json 的**纯 Python 编码器**——1e6 个数值的回包实测
#: 450 ms（紧凑 176 ms，2.6×），体积还大 1.4×；而 1e6 行缩进没有人读。
#: 小信封（Agent 日常看到的）照旧缩进；大信封仍是同一份合法 JSON，只是不缩进。
#: CLI stdout 与 MCP content[0].text 都走这里 ⇒ 两出口仍逐字相同。
PRETTY_LIMIT_CHARS = 256 * 1024


def canonical_json(payload):
    """**唯一的**序列化口径：CLI stdout 与 MCP 返回值都用它 ⇒ 可逐字比对。

    P0-2 / P0-5 的落点：
      - `allow_nan=False`：NaN/Infinity **绝不**以裸 token 出境 ⇒ 信封恒为
        **严格合法 JSON**（jsonschema / JS / jq 都能解析；Python 默认解析器
        容忍 NaN，拿它验证不算数）；
      - `indent=2` 走纯 Python 编码器（每层约一个栈帧，约 1000 层爆栈）——
        接住 RecursionError 并改走**迭代式**体检 ⇒ 超限显式报
        INPUT_INVALID_VALUE（退 3 + path），绝不裸崩溃、绝不出空 stdout。

    大信封（紧凑形态超过 `PRETTY_LIMIT_CHARS`）直接输出紧凑 JSON：先用 C 编码器
    序列化一次定长度，小信封再补一次缩进版（小信封两次都在微秒级）。
    """
    import json
    try:
        compact = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    except RecursionError:
        # 能到这里只可能是嵌套超限：迭代式体检给出确切的 code/path/depth
        # （自身不递归，不会再爆栈）。若体检竟然未报错（理论不可能），
        # 原样重抛 ⇒ cli.py 顶层兜底成 INTERNAL_ERROR（退 5）。
        scan_json_tree(payload, where="信封", finite=False)
        raise
    if len(compact) > PRETTY_LIMIT_CHARS:
        return compact
    try:
        return json.dumps(payload, ensure_ascii=False, indent=2,
                          allow_nan=False)
    except RecursionError:
        scan_json_tree(payload, where="信封", finite=False)
        raise


def verdict(payload, exit_code):
    """从信封里抽出**判定结论**（CLI / MCP / 库三入口必须逐字一致的部分）。

    刻意**不含** duration_ms / call_started_at 这类随调用变化的字段——
    否则同一次语义调用在 CLI 与 MCP 里必然不等，逐字比对无从谈起。

    :param payload: 信封 dict
    :param exit_code: 该次调用的退出码
    :return: {ok, exit_code, error_code, error_message, artifacts, exceptions}
    """
    ok = bool(payload.get("ok"))
    err = payload.get("error") or {}
    output = payload.get("output") or {}
    artifacts = []
    for item in output.get("artifacts") or []:
        if isinstance(item, dict):
            artifacts.append({
                "role": item.get("role"),
                "sha256": item.get("sha256"),
            })
        else:
            artifacts.append({"role": None, "sha256": None})
    exceptions = []
    detail = err.get("detail") or {}
    for item in detail.get("exceptions") or []:
        if isinstance(item, dict):
            exceptions.append({
                "identifier": item.get("identifier"),
                "message": item.get("message"),
            })
    return {
        "ok": ok,
        "exit_code": int(exit_code),
        "error_code": err.get("code") if not ok else None,
        "error_message": err.get("message") if not ok else None,
        "artifacts": artifacts,
        "exceptions": exceptions,
    }

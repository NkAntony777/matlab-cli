# -*- coding: utf-8 -*-
"""能力发现：扫 .m 文件 + 可选注册表文件，产出机器可读的能力目录。

生成方式（两路合并）：
  1. **扫目录**（权威来源）：递归扫 `--cap-dir` 下所有 `.m` 文件，
     解析函数头、docstring 首行、算文件 sha256；
  2. **可选注册表文件**（`capabilities.json` 或 `--registry <path>`）：
     补充扫不出来的东西——参数**声明类型**、所需**工具箱**、描述。

每个能力固定给出：
    id            能力 id（规则见下）
    file          来源 .m 的绝对路径
    relpath       相对 cap-dir 的路径
    kind          function | script | package_function | method
    signature     {name, outputs, params, params_declared} 或 null
    docstring     docstring 首行（或 null）
    sha256        文件内容 sha256
    bytes         文件字节数
    toolboxes     所需工具箱（可判定时）；不可判定 -> null
    signature_error 解析不出签名时的 {code, message}（**不静默跳过**）

**能力 id 规则**（唯一事实源，见 `_capabilities_from_source`）：
  - 顶层函数 / 脚本：`<函数名>`（如 `add_numbers`）
  - 包函数（`+pkg` 目录里的 .m）：`<包名>.<函数名>`（如 `demo.util`）
  - 类方法（classdef 的 methods 块）：`<类名>.<方法名>`（如 `DemoThing.scaled`）
      * 构造器（方法名 == 类名）同样用 `类名.方法名`：`DemoThing.DemoThing`
      * 只列**公开**方法：`methods (Static)` 与普通公开方法列；
        `Access = private` / `Access = protected` / `Hidden` 的方法不列
        （外部调不到，或本就不属于公开 API）
      * `signature.params` 保留 MATLAB 原始参数表（**含对象参数 obj**）
  - 类在 `+pkg` 里时类全名带包前缀：`pkg.Class.method`

纪律：**解析不出签名不许静默跳过**。
  - 该 .m 里有 `function` 头但我们解析不出来 -> signature=null +
    signature_error={code: CAPABILITY_SIGNATURE_UNPARSABLE, ...}，
    并且 `list` 的 warnings 里出现一条；`list --strict` 直接以退出码 4 失败；
  - 该 .m **根本没有** function 头 -> 它是**脚本**（kind=script），不是错误；
  - `run` 命中这种能力 -> 退出码 4 + CAPABILITY_SIGNATURE_UNPARSABLE。
"""

import copy
import hashlib
import json
import os
import re
import time

from .errors import CliError

#: 已知由特定工具箱提供的类型（保守：只列高置信度的；其余一律"不可判定"）
TOOLBOX_TYPE_HINTS = {
    "lidar": "Lidar Toolbox",
    "pointcloud": "Lidar Toolbox",
    "geotranslator": "Mapping Toolbox",
    "images.geotranslator": "Mapping Toolbox",
}

#: 函数头正则。参数表 **可省略**（P1-7）：MATLAB 允许
#: `function greet` / `function y = dbl` 这种**无参数表**的写法——
#: 改前正则强制要求 `(...)`，于是这类合法头被判
#: CAPABILITY_SIGNATURE_UNPARSABLE「无法解析函数头」——而 MATLAB 本身
#: 解析得了、也跑得了。发现面宣称「MATLAB 解析不了」是谎报，
#: 现在让它真能解析（无参数表 ⇒ params=[]）。
#: 纪律：名字后面只能是**完整参数表**或**行尾**——`function f(a,`
#: （跨行且无 `...` 续行）在 MATLAB 里非法，仍须判
#: CAPABILITY_SIGNATURE_UNPARSABLE。行尾预查（而非简单可选组）是必须的：
#: 可选组会因回溯把名字缩短来绕过"未闭合括号"（实测 "broken(a," 被解析成
#: "broke"）；`(?=\s*$)` 要求名字后只剩空白，回溯无空可钻。
_FUNC_RE = re.compile(
    r"^\s*function\s+"
    r"(?:(?:\[(?P<outs>[^\]]*)\]|(?P<out>[A-Za-z_]\w*|~))\s*=\s*)?"
    r"(?P<name>[A-Za-z_]\w*)"
    r"(?:\s*\((?P<args>[^)]*)\)|(?=\s*$))",
    re.MULTILINE,
)

_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
_ARG_RE = re.compile(r"^([A-Za-z_]\w*)\s*(?:\(([^)]*)\))?\s*(.*)$")

#: 能力 kind 取值（机器可读；`list` 的 capabilities[].kind 就是它）
KIND_FUNCTION = "function"
KIND_SCRIPT = "script"
KIND_PACKAGE_FUNCTION = "package_function"
KIND_METHOD = "method"

_CLASSDEF_RE = re.compile(r"^classdef\s+(?P<name>[A-Za-z_]\w*)")

#: classdef 里会开作用域的块关键字
_BLOCK_KEYWORDS = ("methods", "properties", "events", "enumeration")
#: 会开作用域的控制流关键字
_CONTROL_KEYWORDS = ("if", "for", "while", "switch", "try", "parfor", "spmd")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_source(path):
    """一次读出 .m 的全部字节 -> (文本, sha256, 字节数)。

    以前是"文本读一遍 + sha256_file 再整读一遍 + getsize 再 stat 一次"，
    `list` 扫 3000 个文件就多出 3000 次整读与 3000 次 stat。
    换行按文本模式的通用换行口径归一（`\\r\\n` / `\\r` -> `\\n`）。
    """
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8", errors="replace")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, hashlib.sha256(raw).hexdigest(), len(raw)


def _join_continuations(source):
    """把 `...` 续行接成一行，MATLAB 的函数头允许跨行。

    ⚠️ 只有**代码里**的 `...` 才是续行符。MATLAB 把 `% comment...` 整行当注释、
    **不续行**。以前这里先判"行尾是不是 `...`"再考虑注释 ⇒ 方法体末尾一行以
    `...` 结尾的注释会把下一行（常常正是 `end`）吞进注释 ⇒
    `parse_class_methods` 的作用域栈不弹，该类后面的方法**全部静默丢失**
    （实测 `['f','g']` 变成 `['f']`）。

    续行符**之后**的文字（`x = 1 + ... 说明`）按 MATLAB 语义一并丢掉；
    续行段只拼去注释后的代码。非续行的行**原样保留**（docstring 靠它们）。
    """
    out = []
    buf = None        # 正在拼接的续行段（None = 当前不在续行里）
    for raw in source.splitlines():
        code = _strip_comment(raw)
        cut = _find_continuation(code)
        if buf is None:
            # 续行段的首行：只留续行符之前的部分（它后面只可能是说明文字）
            buf = (code[:cut].rstrip() if cut >= 0 else raw.rstrip())
        else:
            buf += " " + (code[:cut].rstrip() if cut >= 0 else code.rstrip()).strip()
        if cut >= 0:
            continue
        out.append(buf)
        buf = None
    if buf is not None:
        out.append(buf)
    return out


def _find_continuation(code):
    """代码里第一个不在字符串里的 `...` 的下标；没有续行符 -> -1。"""
    i, n = 0, len(code)
    prev = ""
    while i < n:
        ch = code[i]
        if ch == "." and code.startswith("...", i) and prev != ".":
            return i
        if ch == "'" and not (prev and (prev.isalnum() or prev in "_)]}.'")):
            i += 1
            while i < n:
                if code[i] == "'":
                    if i + 1 < n and code[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            prev = "'"
            continue
        if ch == '"':
            i += 1
            while i < n:
                if code[i] == '"':
                    if i + 1 < n and code[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            prev = '"'
            continue
        if not ch.isspace():
            prev = ch
        i += 1
    return -1


def _strip_comment(line):
    """去掉行尾 `%` 注释（不在引号里的才算）。

    `'` 在 MATLAB 里有双重身份：紧跟标识符 / `)` `]` `}` `.` `'` 之后的是
    **转置运算符**，其余位置才是字符向量的开头。以前一律当成引号开关 ⇒
    `y = x'; % 注释` 里的 `%` 被当成"在字符串里"而不被剥掉，注释文本混进
    代码视图（续行判定、`end` 判定都会被带偏）。现在：判定为开引号才扫到
    闭合引号（`''` 是转义），是转置就当普通符号过去。
    """
    i, n = 0, len(line)
    prev = ""
    while i < n:
        ch = line[i]
        if ch == "%":
            return line[:i]
        if ch == "'" and not (prev and (prev.isalnum() or prev in "_)]}.'")):
            i += 1
            while i < n:
                if line[i] == "'":
                    if i + 1 < n and line[i + 1] == "'":
                        i += 2          # ''：字符串里的转义引号
                        continue
                    i += 1
                    break
                i += 1
            prev = "'"
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            prev = '"'
            continue
        if not ch.isspace():
            prev = ch
        i += 1
    return line


def _find_function_header(lines):
    """找第一行函数头（顶层函数或类方法）；没有 -> None。"""
    for idx, raw in enumerate(lines):
        code = _strip_comment(raw).strip()
        if code.startswith("function"):
            return idx
    return None


def _parse_func_match(m):
    """从 _FUNC_RE 的匹配结果里取 outputs/params；参数名不合法 -> 抛错。"""
    outs = m.group("outs")
    if outs is not None:
        outputs = [o.strip() for o in outs.split(",") if o.strip()]
    else:
        one = m.group("out")
        outputs = [one] if one else []

    params = []
    raw_args = m.group("args") or ""
    depth = 0
    cur = ""
    chunks = []
    for ch in raw_args:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            chunks.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        chunks.append(cur)
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        name = chunk.split("=")[0].strip()
        name = name.split()[0] if name.split() else name
        if not _IDENT_RE.match(name):
            raise CliError(
                "CAPABILITY_SIGNATURE_UNPARSABLE",
                "无法解析参数名：%s" % chunk,
                hint="参数名必须是合法 MATLAB 标识符",
            )
        params.append(name)
    return outputs, params


def _signature_from_header(header):
    """解析一行函数头 -> {name, outputs, params}。

    解析不出 -> 抛 CAPABILITY_SIGNATURE_UNPARSABLE（**不静默跳过**）。
    """
    m = _FUNC_RE.match(header)
    if not m:
        raise CliError(
            "CAPABILITY_SIGNATURE_UNPARSABLE",
            "无法解析函数头：%s" % header.strip(),
            path=None,
            hint="把函数头改成一行式 `function out = name(a, b)`，"
                 "或用能力注册表显式声明签名",
        )
    outputs, params = _parse_func_match(m)
    return {"name": m.group("name"), "outputs": outputs, "params": params}


def parse_signature(source, lines=None):
    """解析 .m 文件的函数头。

    :param lines: 已算好的 `_join_continuations(source)`；None = 现算。
    :return: 成功 -> dict{name, outputs, params, params_declared}；
             文件里没有 function 头 -> None；
             有 function 头但解析不出 -> 抛 CAPABILITY_SIGNATURE_UNPARSABLE。
    """
    if lines is None:
        lines = _join_continuations(source)
    func_idx = _find_function_header(lines)
    if func_idx is None:
        return None  # 没有 function 头 -> 这是脚本，不是错误

    header = _strip_comment(lines[func_idx]).strip()
    sig = _signature_from_header(header)
    sig["params_declared"] = _parse_arguments_block(lines, func_idx)
    return sig


def _parse_arguments_block(lines, func_idx):
    """解析 `arguments` 块 -> {参数名: {type, size, default}}。

    MATLAB 的 arguments 块是官方声明参数类型/默认值的地方，
    是**唯一权威**的类型来源（函数头本身没有类型标注）。

    支持的写法：
        a                  -> 只有名字
        a double           -> 带类型
        a (1,1) double     -> 带尺寸与类型
        a double = 0       -> 带类型与默认值
        a (1,:) char       -> 重复参数
    """
    declared = {}
    i = func_idx + 1
    while i < len(lines):
        code = _strip_comment(lines[i]).strip()
        if code.startswith("arguments"):
            i += 1
            break
        if code == "":
            i += 1
            continue
        return declared  # arguments 块之前有别的语句 -> 没有块
    while i < len(lines):
        code = _strip_comment(lines[i]).strip()
        if code == "end":
            break
        if code:
            m = _ARG_RE.match(code)
            if m:
                name = m.group(1)
                size = (m.group(2) or "").strip() or None
                rest = (m.group(3) or "").strip()
                dtype = None
                default = None
                if rest.startswith("="):
                    default = rest[1:].strip() or None
                else:
                    head, sep, tail = rest.partition("=")
                    dtype = head.strip() or None
                    if dtype:
                        # 去掉校验函数 {mustBePositive, ...}
                        brace = dtype.find("{")
                        if brace >= 0:
                            dtype = dtype[:brace].strip() or None
                    if sep:
                        default = tail.strip() or None
                declared[name] = {
                    "type": dtype,
                    "size": size,
                    "default": default,
                }
        i += 1
    return declared


def parse_docstring(source, func_idx, lines=None):
    """取 docstring 首行：紧跟函数头之后的连续 `%` 注释块的第一行。"""
    if lines is None:
        lines = _join_continuations(source)
    start = 0
    for idx, raw in enumerate(lines):
        code = _strip_comment(raw).strip()
        if code.startswith("function"):
            start = idx + 1
            break
    for raw in lines[start:]:
        stripped = raw.strip()
        if stripped.startswith("%"):
            text = stripped.lstrip("%").strip()
            if text:
                return text
            continue
        if stripped == "":
            continue
        break
    return None


# ---------------------------------------------------------------- classdef

def _code_tokens(line):
    """把一行代码拆成顶层词元：[(token, prev_char)]。

    跳过行尾注释、字符串字面量与括号内的内容；`prev_char` 是词元前最后一个
    非空白字符，用来区分 `1:end` 的下标 end 与语句级的 end。
    """
    out = []
    i = 0
    n = len(line)
    depth = 0
    prev = ""
    while i < n:
        ch = line[i]
        if ch == "%":
            break
        if ch.isspace():
            i += 1
            continue
        if ch == "'":
            if prev and (prev.isalnum() or prev in "_)]}.'"):
                prev = "'"          # 转置运算，不是字符串
                i += 1
                continue
            i += 1                  # 字符串字面量
            while i < n:
                if line[i] == "'":
                    if i + 1 < n and line[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            prev = "'"
            continue
        if ch == '"':
            i += 1
            while i < n:
                if line[i] == '"':
                    if i + 1 < n and line[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            prev = '"'
            continue
        if ch in "([{":
            depth += 1
            prev = ch
            i += 1
            continue
        if ch in ")]}":
            depth -= 1
            prev = ch
            i += 1
            continue
        if depth == 0 and (ch.isalpha() or ch == "_"):
            j = i
            while j < n and (line[j].isalnum() or line[j] == "_"):
                j += 1
            out.append((line[i:j], prev))
            prev = line[j - 1]
            i = j
            continue
        prev = ch
        i += 1
    return out


def _parse_attr_body(body):
    """解析属性表：`Static` / `Access = private` / `Hidden` -> dict。"""
    attrs = {}
    for part in body.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
            key = key.strip().lower()
            value = value.strip().lower()
            if key in ("hidden", "static"):
                attrs[key] = value not in ("false", "0", "off")
            elif key == "access":
                attrs["access"] = value
            else:
                attrs.setdefault(key, value)
        else:
            key = part.lower()
            if key in ("hidden", "static"):
                attrs[key] = True
            else:
                attrs.setdefault(key, True)
    return attrs


def _parse_block_attrs(code):
    """块级属性：`methods (Static)` / `methods (Access = private)`。"""
    m = re.search(r"\(([^)]*)\)", code)
    if not m:
        return {}
    return _parse_attr_body(m.group(1))


def _parse_method_attrs(header):
    """方法级属性：`function out = f(obj) < Access = private` / `< Static`。"""
    idx = header.find("<")
    if idx < 0:
        return {}
    return _parse_attr_body(header[idx + 1:])


def _lenient_func_name(header):
    """宽松取函数名（头解析不出来时用；取不到 -> None）。"""
    m = re.match(r"^\s*function\b(.*)$", header)
    if not m:
        return None
    rest = m.group(1)
    if "=" in rest:
        rest = rest.split("=", 1)[1]
    m2 = re.match(r"\s*([A-Za-z_]\w*)\s*\(", rest)
    if m2:
        return m2.group(1)
    m3 = re.match(r"\s*([A-Za-z_]\w*)", rest)
    return m3.group(1) if m3 else None


def _comment_block(lines, start, step):
    """收集从 start 开始的连续 % 注释块（允许中间空行），取块里第一行非空文本。"""
    collected = []
    i = start
    n = len(lines)
    while 0 <= i < n:
        s = lines[i].strip()
        if s == "":
            i += step
            continue
        if s.startswith("%"):
            collected.append(s)
            i += step
            continue
        break
    if step < 0:
        collected.reverse()
    for s in collected:
        text = s.lstrip("%").strip()
        if text:
            return text
    return None


def _method_docstring(lines, idx):
    """方法的 docstring：优先取方法头上方的注释块，其次取方法头下方的。"""
    return _comment_block(lines, idx - 1, -1) or _comment_block(lines, idx + 1, 1)


def _method_is_public(rec):
    """方法是不是公开可调用的（决定要不要进能力目录）。"""
    attrs = rec.get("attrs") or {}
    access = str(attrs.get("access") or "").lower()
    if access in ("private", "protected"):
        return False
    if attrs.get("hidden"):
        return False
    return True


def parse_class_methods(source, lines=None):
    """解析 classdef 文件里的方法。

    :return: {"class_name": 类名或 None,
              "methods": [{"name", "signature", "signature_error", "params",
                           "outputs", "params_declared", "docstring",
                           "attrs", "line_idx"}]}
             方法头解析不出来 -> 该方法 signature=None + signature_error
             （**不静默跳过**）。
    """
    if lines is None:
        lines = _join_continuations(source)
    class_name = None
    methods = []
    stack = []
    for idx, raw in enumerate(lines):
        code = _strip_comment(raw).strip()
        if not code:
            continue
        tokens = _code_tokens(raw)
        if not tokens:
            continue
        for t_idx, (tok, prev) in enumerate(tokens):
            if tok == "classdef" and t_idx == 0 and class_name is None:
                m = _CLASSDEF_RE.match(code)
                if m:
                    class_name = m.group("name")
                stack.append({"type": "classdef"})
                continue
            if tok in _BLOCK_KEYWORDS:
                stack.append({"type": tok, "attrs": _parse_block_attrs(code)})
                continue
            if tok == "arguments":
                stack.append({"type": "arguments"})
                continue
            if tok == "function":
                scope = stack[-1] if stack else None
                rec = _method_record(code, lines, idx, scope)
                stack.append({"type": "function", "method": rec})
                if scope and scope.get("type") == "methods":
                    methods.append(rec)
                continue
            if tok in _CONTROL_KEYWORDS:
                stack.append({"type": tok})
                continue
            if tok == "end":
                if prev == ":":
                    continue      # `1:end` 的下标，不是语句级的 end
                if stack:
                    scope = stack.pop()
                    rec = scope.get("method")
                    if rec is not None:
                        rec["end_idx"] = idx
                continue
    return {"class_name": class_name, "methods": methods}


def _method_record(header, lines, idx, scope):
    """解析一个方法头 -> 方法记录（签名/属性/docstring）。"""
    rec = {"line_idx": idx, "end_idx": None}
    attrs = dict((scope or {}).get("attrs") or {})
    attrs.update(_parse_method_attrs(header))
    rec["attrs"] = attrs
    rec["docstring"] = _method_docstring(lines, idx)
    m = _FUNC_RE.match(header)
    if m is None:
        rec["name"] = _lenient_func_name(header)
        rec["signature"] = None
        rec["signature_error"] = {
            "code": "CAPABILITY_SIGNATURE_UNPARSABLE",
            "message": "无法解析方法头：%s" % header,
            "hint": "把方法头改成一行式 `function out = name(obj, a)`",
        }
        rec["params"] = []
        rec["outputs"] = []
        rec["params_declared"] = {}
        return rec
    rec["name"] = m.group("name")
    try:
        outputs, params = _parse_func_match(m)
    except CliError as e:
        rec["signature"] = None
        rec["signature_error"] = {
            "code": e.code, "message": e.message, "hint": e.hint,
        }
        rec["params"] = []
        rec["outputs"] = []
        rec["params_declared"] = {}
        return rec
    rec["signature"] = {"name": rec["name"], "outputs": outputs, "params": params}
    rec["params"] = list(params)
    rec["outputs"] = list(outputs)
    rec["params_declared"] = _parse_arguments_block(lines, idx)
    rec["signature_error"] = None
    return rec


def _toolboxes_from_declared(declared):
    """从 arguments 块声明的类型里推工具箱；推不出来返回 None。"""
    found = []
    for info in (declared or {}).values():
        dtype = (info or {}).get("type")
        if not dtype:
            continue
        key = str(dtype).strip().lower()
        box = TOOLBOX_TYPE_HINTS.get(key)
        if box and box not in found:
            found.append(box)
    return found or None


def load_registry(path):
    """读可选注册表文件。文件不存在 -> 返回 None（不是错误）。"""
    if not path or not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise CliError("INPUT_INVALID_VALUE", "注册表文件顶层必须是 JSON 对象", path=path)
    caps = data.get("capabilities")
    if caps is None:
        caps = {}
    if not isinstance(caps, dict):
        raise CliError("INPUT_INVALID_VALUE", "注册表的 capabilities 必须是对象", path=path)
    return {"path": os.path.abspath(path), "capabilities": caps}


def default_registry_path(cap_dir):
    return os.path.join(cap_dir, "capabilities.json")


#: `scan_dir` 结果缓存（落在状态目录，跨进程复用）。
#: 键 = (绝对 root, recursive)，值 = {"signature": [[path, mtime_ns, size]...],
#: "entries": [...]}。签名全等才复用 ⇒ 增删改任何一个 .m 都必然失效。
#: 实测 3000 个 .m 全量扫 ~375 ms，只 stat 签名 ~40 ms。
_SCAN_CACHE_VERSION = 1
_SCAN_CACHE_FILE = "cap-scan-cache.json"
#: 只有 mtime 早于这个窗口的文件才敢进签名（同 `_CAP_FP_RACY_SEC` 的理由）：
#: 时间戳粒度有限（Windows 系统时钟 15.6 ms、FAT 2 s），"刚写完的文件"若进缓存，
#: 同尺寸的改写可能落在同一粒度里 ⇒ 永久漏检。有任何文件"太新"就整根目录不缓存。
_SCAN_CACHE_RACY_SEC = 2.0
_SCAN_CACHE = None


def _scan_cache_path():
    try:
        from . import session
        return os.path.join(session.state_dir(), _SCAN_CACHE_FILE)
    except Exception:
        return None


def _load_scan_cache():
    """读缓存；缺失/损坏/版本不符一律当空（**绝不报错**），由调用方重算。"""
    global _SCAN_CACHE
    if _SCAN_CACHE is not None:
        return _SCAN_CACHE
    roots = {}
    path = _scan_cache_path()
    if path:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if (isinstance(data, dict)
                    and data.get("version") == _SCAN_CACHE_VERSION
                    and isinstance(data.get("roots"), dict)):
                roots = data["roots"]
        except (OSError, ValueError):
            roots = {}
    _SCAN_CACHE = roots
    return roots


def _save_scan_cache():
    path = _scan_cache_path()
    if not path or _SCAN_CACHE is None:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": _SCAN_CACHE_VERSION, "roots": _SCAN_CACHE},
                      f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _cap_file_stats(root, recursive):
    """按 scan_dir 的同一遍历口径产出 [(path, mtime_ns, size)]。"""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        if not recursive:
            dirnames[:] = [d for d in dirnames if d.startswith("+")]
        for fn in sorted(filenames):
            if not fn.endswith(".m"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                st = os.stat(path)
            except OSError:
                continue
            out.append((path, st.st_mtime_ns, st.st_size))
    return out


def _scan_dir_raw(root, recursive):
    """扫目录产出**未合并注册表**的能力条目（带签名缓存）。"""
    stats = _cap_file_stats(root, recursive)
    signature = [[p, m, s] for p, m, s in stats]
    now = time.time()
    stable = all(now - m / 1e9 > _SCAN_CACHE_RACY_SEC for _, m, _ in stats)
    key = "%s|%d" % (os.path.normcase(os.path.abspath(root)),
                     1 if recursive else 0)
    if stable:
        hit = _load_scan_cache().get(key)
        if isinstance(hit, dict) and hit.get("signature") == signature:
            entries = hit.get("entries")
            if isinstance(entries, list):
                return copy.deepcopy(entries)
    caps = []
    for path, _, _ in stats:
        try:
            source, digest, size = _read_source(path)
        except OSError:
            continue
        caps.extend(_capabilities_from_source(path, root, source, digest, size))
    if stable:
        # 缓存里必须存**副本**：调用方（scan_dir 的 `_merge_registry`）会原地
        # 改写返回的条目，存同一批对象等于把本次的注册表内容焊进缓存 ——
        # 之后不带注册表（或换了注册表）的调用会拿到上一轮的 docstring /
        # outputs / toolboxes，且会被下一次 `_save_scan_cache` 落盘扩散。
        _load_scan_cache()[key] = {"signature": signature,
                                   "entries": copy.deepcopy(caps)}
        _save_scan_cache()
    return caps


def scan_dirs(roots, registry=None, shallow=()):
    # 扫描**多个**能力目录（结果按 id + 路径排序；同一文件只留一份）
    if isinstance(roots, str):
        roots = [roots]
    out = []
    seen = set()
    for root in roots:
        # shallow 集合里的目录**只扫当前层**（"当前工作目录"用）；
        # 其余目录**递归扫**（显式 --cap-dir 与注册目录都该递归）
        rec = root not in (shallow or ())
        for cap in scan_dir(root, registry, recursive=rec):
            # 去重键必须**折叠大小写与符号链接**：Windows 上 `C:\caps` 与
            # `c:\caps`（或经 junction/symlink 到达的同一目录）是同一个文件，
            # 改前用裸 abspath ⇒ 同一能力被列两次，还会被误报成
            # DUPLICATE_CAPABILITY_ID（"出现在多个文件"）。
            key = (cap.get("id"),
                   os.path.normcase(os.path.realpath(cap.get("file") or "")))
            if key in seen:
                continue
            seen.add(key)
            out.append(cap)
    out.sort(key=lambda c: (c["id"] or "", c["relpath"]))
    return out


def scan_dir(root, registry=None, recursive=True):
    """扫描目录下的 .m 文件，返回能力目录（按 id 排序）。

    :param root: 能力目录
    :param registry: load_registry() 的结果，或 None
    :param recursive: False = 只扫**当前层**（用于"当前工作目录"这种默认目录，
                      避免把子目录重复扫一遍）；
                      **例外**：`+pkg` 包目录照样进 —— 包是命名空间机制，
                      能力 id 依赖它，浅扫也必须看得见。
    """
    caps = []
    if not root or not os.path.isdir(root):
        return caps
    reg_caps = (registry or {}).get("capabilities") or {}
    for entry in _scan_dir_raw(root, recursive):
        reg = reg_caps.get(entry["id"]) if entry["id"] else None
        caps.append(_merge_registry(entry, reg) if reg else entry)
    caps.sort(key=lambda c: (c["id"] or "", c["relpath"]))
    return caps


# ---------------------------------------------------------------- 能力条目

def _package_namespace(path, root):
    """文件所在的包命名空间：`+pkg` 目录链 -> "pkg"（嵌套 -> "a.b"）；不在包里 -> ""。"""
    root_abs = os.path.abspath(root)
    file_dir = os.path.dirname(os.path.abspath(path))
    rel = os.path.relpath(file_dir, root_abs)
    if rel.startswith(".."):
        return ""
    parts = []
    for comp in [c for c in rel.split(os.sep) if c and c != "."]:
        if not comp.startswith("+"):
            break           # 只认连续的 + 目录链（MATLAB 的包就是连续的 + 目录）
        parts.append(comp[1:])
    root_base = os.path.basename(root_abs)
    if root_base.startswith("+"):
        parts.insert(0, root_base[1:])
    return ".".join(parts) if parts else ""


def _qualified(ns, name):
    """把能力名放进命名空间：包函数 -> pkg.fn。"""
    if not name:
        return None
    return "%s.%s" % (ns, name) if ns else name


def _base_entry(path, root, digest=None, size=None):
    return {
        "id": None,
        "file": os.path.abspath(path),
        "relpath": os.path.relpath(path, root),
        "root": os.path.abspath(root),
        "kind": "unknown",
        "signature": None,
        "signature_error": None,
        "docstring": None,
        "sha256": sha256_file(path) if digest is None else digest,
        "bytes": os.path.getsize(path) if size is None else size,
        "toolboxes": None,
        "params": [],
        "outputs": [],
        "params_declared": {},
        "package": None,
        "class": None,
    }


def _is_classdef(lines):
    """文件是不是 classdef（第一段有效代码是 classdef）。"""
    for raw in lines:
        code = _strip_comment(raw).strip()
        if not code:
            continue
        return code.startswith("classdef")
    return False


def _plain_capability(path, root, source, lines, ns, digest=None, size=None):
    """普通 .m 文件 -> 一个能力条目（function / script / package_function）。"""
    entry = _base_entry(path, root, digest, size)
    entry["package"] = ns or None
    base = os.path.splitext(os.path.basename(path))[0]
    func_idx = _find_function_header(lines)
    if func_idx is None:
        entry["kind"] = KIND_SCRIPT
        entry["id"] = _qualified(ns, base)
        entry["docstring"] = parse_docstring(source, None, lines)
        return entry
    try:
        sig = parse_signature(source, lines)
    except CliError as e:
        entry["kind"] = KIND_PACKAGE_FUNCTION if ns else KIND_FUNCTION
        entry["id"] = _qualified(ns, base)
        entry["signature_error"] = {"code": e.code, "message": e.message, "hint": e.hint}
        entry["docstring"] = parse_docstring(source, func_idx, lines)
        return entry
    entry["kind"] = KIND_PACKAGE_FUNCTION if ns else KIND_FUNCTION
    entry["id"] = _qualified(ns, sig["name"])
    entry["signature"] = {
        "name": sig["name"],
        "outputs": sig["outputs"],
        "params": sig["params"],
    }
    entry["params"] = list(sig["params"])
    entry["outputs"] = list(sig["outputs"])
    entry["params_declared"] = sig["params_declared"]
    entry["docstring"] = parse_docstring(source, func_idx, lines)
    box = _toolboxes_from_declared(sig["params_declared"])
    if box:
        entry["toolboxes"] = box
    return entry


def _class_capabilities(path, root, source, lines, ns, digest=None, size=None):
    """classdef 文件 -> 每个公开方法一个能力条目。"""
    parsed = parse_class_methods(source, lines)
    class_name = parsed["class_name"]
    entries = []
    if not class_name:
        entry = _base_entry(path, root, digest, size)
        entry["kind"] = KIND_METHOD
        entry["package"] = ns or None
        entry["id"] = _qualified(ns, os.path.splitext(os.path.basename(path))[0])
        entry["signature_error"] = {
            "code": "CAPABILITY_SIGNATURE_UNPARSABLE",
            "message": "无法解析 classdef 类名：%s" % os.path.basename(path),
            "hint": "classdef 后必须跟类名，且类名要与文件名一致",
        }
        entries.append(entry)
        return entries
    full_class = _qualified(ns, class_name)
    for rec in parsed["methods"]:
        if not _method_is_public(rec):
            continue
        entry = _base_entry(path, root, digest, size)
        entry["kind"] = KIND_METHOD
        entry["package"] = ns or None
        entry["class"] = full_class
        name = rec.get("name")
        # 构造器在 MATLAB 里是 `Class(...)` 调的（不是 `Class.Class(...)`），
        # 所以它的能力 id 就是**类名**本身——这样 `run <类名>` 才真的能调。
        if name and name == parsed["class_name"]:
            entry["id"] = full_class
            entry["constructor"] = True
        else:
            entry["id"] = (full_class + "." + name) if name else full_class
        entry["docstring"] = rec.get("docstring")
        if rec.get("signature_error"):
            entry["signature_error"] = rec["signature_error"]
            entries.append(entry)
            continue
        sig = rec["signature"]
        entry["signature"] = {
            "name": sig["name"],
            "outputs": sig["outputs"],
            "params": sig["params"],
        }
        entry["params"] = list(sig["params"])
        entry["outputs"] = list(sig["outputs"])
        entry["params_declared"] = rec["params_declared"]
        box = _toolboxes_from_declared(rec["params_declared"])
        if box:
            entry["toolboxes"] = box
        entries.append(entry)
    return entries


def _capabilities_from_source(path, root, source, digest=None, size=None):
    """一个 .m 文件 -> 能力条目列表。

    - classdef 文件 -> 每个公开方法一条（kind=method）；
    - 普通文件 -> 一条（function / script / package_function）。
    """
    lines = _join_continuations(source)
    ns = _package_namespace(path, root)
    if _is_classdef(lines):
        return _class_capabilities(path, root, source, lines, ns, digest, size)
    return [_plain_capability(path, root, source, lines, ns, digest, size)]


def _merge_registry(entry, reg):
    if not isinstance(reg, dict):
        return entry
    if reg.get("docstring"):
        entry["docstring"] = reg["docstring"]
    if reg.get("description"):
        entry["description"] = reg["description"]
    if reg.get("toolboxes"):
        entry["toolboxes"] = list(reg["toolboxes"])
    decl = reg.get("params")
    if isinstance(decl, dict):
        merged = dict(entry.get("params_declared") or {})
        for name, dtype in decl.items():
            info = merged.get(name) or {}
            info = dict(info)
            info["type"] = dtype
            merged[name] = info
        entry["params_declared"] = merged
    if reg.get("outputs"):
        entry["outputs"] = list(reg["outputs"])
    return entry


def signature_errors(caps):
    """挑出签名解析不出来的能力（供 `list` 报错 / `list --strict` 失败）。"""
    return [c for c in caps if c.get("signature_error")]


def _entries_for_file(path, root, source, reg_caps, digest=None, size=None):
    """一个 .m 文件 -> 能力条目列表（classdef 会有多条：每个公开方法一条）。"""
    out = []
    for entry in _capabilities_from_source(path, root, source, digest, size):
        reg = reg_caps.get(entry["id"]) if entry.get("id") else None
        if reg:
            entry = _merge_registry(entry, reg)
        out.append(entry)
    return out


def _fast_path_files(root, name):
    """快路径候选文件（按优先级）。

    - `fn`      -> <root>/fn.m（顶层函数/脚本）
    - `pkg.fn`  -> <root>/+pkg/fn.m（包函数）、<root>/pkg.m（类 pkg 的方法 fn）
    - `a.b.c`   -> <root>/+a/+b/c.m（嵌套包函数）、
                     <root>/+a/b.m（包 a 里类 b 的方法 c）
    """
    out = [os.path.join(root, name + ".m")]
    parts = name.split(".")
    if len(parts) < 2:
        return out
    pkg = parts[:-1]
    out.append(os.path.join(root, *["+" + p for p in pkg], parts[-1] + ".m"))
    if len(parts) == 2:
        out.append(os.path.join(root, parts[0] + ".m"))
    else:
        cls = parts[:-1]
        out.append(os.path.join(root, *["+" + p for p in cls[:-1]], cls[-1] + ".m"))
    return out


def find_capability(roots, name, registry=None, shallow=()):
    """按 id 找能力。

    - 找不到 -> CliError(USAGE_UNKNOWN_CAPABILITY)（退出码 2，与既有约定逐字一致）
    - 找到了但签名解析不出 -> CliError(CAPABILITY_SIGNATURE_UNPARSABLE)（退出码 4）

    **快路径**：MATLAB 要求顶层函数名与文件同名 ⇒ 先直接试 `<root>/<name>.m`，
    命中就不必扫全目录（省掉对每个文件算 sha256 —— 能力目录大时这是主要开销）。
    慢路径（文件不存在或函数名与文件名不一致）才做全目录扫描。
    """
    reg_caps = ((registry or {}).get("capabilities") or {})
    if isinstance(roots, str):
        roots = [roots]
    # **快路径**：MATLAB 要求顶层函数名与文件同名 ⇒ 先直接试 <root>/<name>.m，
    # 命中就不必扫全目录（省掉对每个文件算 sha256 —— 能力目录大时这是主要开销）。
    for root in roots:
        for direct in _fast_path_files(root, name):
            if not os.path.isfile(direct):
                continue
            try:
                source, digest, size = _read_source(direct)
            except OSError:
                continue
            try:
                entries = _entries_for_file(direct, root, source, reg_caps,
                                            digest, size)
            except CliError:
                entries = []
            for entry in entries:
                if entry.get("id") != name:
                    continue
                if entry.get("signature_error"):
                    raise CliError(
                        "CAPABILITY_SIGNATURE_UNPARSABLE",
                        entry["signature_error"]["message"],
                        path=entry.get("file"),
                        hint=entry["signature_error"].get("hint"),
                    )
                return entry
    caps = scan_dirs(roots, registry, shallow=shallow)
    hit = None
    for cap in caps:
        if cap["id"] == name:
            hit = cap
            break
    if hit is None:
        raise CliError(
            "USAGE_UNKNOWN_CAPABILITY",
            "未知能力 id：%s" % name,
            path=name,
            hint="先跑 `matlab-cli list --json` 看已登记能力", detail=None,
        )
    if hit.get("signature_error"):
        raise CliError(
            "CAPABILITY_SIGNATURE_UNPARSABLE",
            hit["signature_error"]["message"],
            path=hit.get("file"),
            hint=hit["signature_error"].get("hint"),
        )
    return hit

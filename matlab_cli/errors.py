# -*- coding: utf-8 -*-
r"""错误码表 <-> 退出码（**唯一事实源**）。

退出码语义与同期 CLI 项目的错误码表 **逐字对齐**：

    0  成功
    2  用法错误（调用方式不对）
    3  输入非法（数据本身不对）
    4  能力不可用或不存在 / 后端不可用
    5  内部错误

本 CLI 新增两个码位，**均不与既有码位重号**：

    1  MATLAB 运行期错误（同期 CLI 项目没有这一类，把运行错并进了 5）
    6  超时（既有 4 已被"能力/后端不可用"占用；重号会让 Agent 把两种
       完全不同的处置方式——"重试/换后端" 与 "放弃"——误判成同一种）

错误码命名纪律：凡与同期 CLI 项目语义相同的，**逐字沿用同期 CLI 项目的码名**；
本 CLI 专有的另立，并在 `inherited_from_reference` 字段标注是否沿用既有约定。
未登记的码一律按内部错误（5）处理——绝不静默降级成别的码。

冻结格式（`schemas/error-codes.json` 由本模块生成，二者必须逐字一致）：
    code -> {exit, summary, hint, inherited_from_reference}
"""

EXIT = {
    "OK": 0,
    "RUNTIME": 1,
    "USAGE": 2,
    "INPUT": 3,
    "CAPABILITY": 4,
    "INTERNAL": 5,
    "TIMEOUT": 6,
}

# 退出码 -> 中文语义（写进 CONTRACT.md 与 --help）
EXIT_MEANING = {
    0: "成功",
    1: "MATLAB 运行期错误",
    2: "用法错误",
    3: "输入非法",
    4: "能力或后端不可用",
    5: "内部错误",
    6: "超时",
}

# ---------------------------------------------------------------- 错误码字典
# (exit, summary, hint, inherited_from_reference)
_ERR_TABLE = {
    # ---- 2 用法错误：调用方式不对 ----
    "USAGE_NO_COMMAND": (2, "未指定命令", "运行 `matlab-cli --help` 看命令面", True),
    "USAGE_UNKNOWN_COMMAND": (2, "未知命令", "运行 `matlab-cli --help` 看可用命令", True),
    "USAGE_UNKNOWN_CAPABILITY": (
        2, "未知能力 id",
        "先跑 `matlab-cli list --json` 看已登记能力；能力 id 是 .m 文件的函数名", True),
    "USAGE_UNKNOWN_OPTION": (2, "未知选项", "运行 `matlab-cli --help` 看全局选项", True),
    "USAGE_MISSING_ARGUMENT": (2, "缺少必需参数", "按 `--help` 的用法补齐参数", True),
    "USAGE_CONFLICTING_ARGUMENTS": (2, "参数互斥冲突", "去掉其中一个冲突参数", True),
    "USAGE_BAD_ARGUMENT": (2, "参数值格式错误", "按 `--help` 修正该选项的取值格式", True),
    "USAGE_UNEXPECTED_ARGUMENT": (2, "多余的位置参数", "去掉多余的位置参数", True),

    # ---- 3 输入非法：数据本身不对 ----
    "INPUT_INVALID_JSON": (3, "输入不是合法 JSON", "检查引号、逗号与转义", True),
    "INPUT_NOT_OBJECT": (3, "输入必须是 JSON 对象", "`--args` 的顶层必须是 `{...}`", False),
    "INPUT_SCHEMA_VIOLATION": (3, "输入不符合 schema", "对照 `matlab-cli schema` 与能力声明校验", True),
    "INPUT_MISSING_FIELD": (3, "缺少必填字段", "按函数签名补齐该参数", True),
    "INPUT_INVALID_VALUE": (3, "字段值非法", "按 `error.path` 指出的位置修正取值", True),
    "INPUT_EMPTY": (3, "输入为空（没有读到内容）", "确认输入源里有内容", True),
    "INPUT_TOO_LARGE": (
        3, "入参超过大小上限",
        "把数据分块传（每块单独调用），或调大配置里的 max_arg_bytes；"
        "上限与实测的规模边界见 CONTRACT.md `4.3", False),
    "INPUT_TYPE_UNSUPPORTED": (
        3, "输入类型不在 JSON↔MATLAB 映射表的支持范围内",
        "查 `matlab-cli schema --type-mapping` 看该类型的支持级别；"
        "不支持的类型必须显式改造，不能静默降级", False),

    # ---- 4 能力或后端不可用 ----
    "CAPABILITY_UNAVAILABLE": (
        4, "能力已声明但当前不可用",
        "跑 `matlab-cli doctor` 看环境；能力可能依赖缺失的工具箱或后端", True),
    "CAPABILITY_DEPENDENCY_MISSING": (
        4, "能力依赖缺失", "安装缺失的工具箱或依赖后重试", True),
    "OUTPUT_TOO_LARGE": (
        4, "回包超过大小上限",
        "把结果分块取回（每次取一段），或让能力把大数据写成文件、"
        "使用 artifacts 契约取回（role+sha256 可判定）；"
        "确需更大回包可调大配置里的 max_response_bytes；"
        "上限口径见 CONTRACT.md 9.8", False),
    "OUTPUT_TYPE_UNSUPPORTED": (
        4, "输出类型不在 JSON↔MATLAB 映射表的支持范围内",
        "查 `matlab-cli schema --what type-mapping` 看该类型的支持级别；"
        "不支持的类型必须显式改造，不能静默降级", False),
    "CAPABILITY_SIGNATURE_UNPARSABLE": (
        4, "无法解析 .m 函数签名",
        "把函数头改成一行式 `function out = name(a, b)`，或用能力注册表显式声明签名", False),
    "BACKEND_UNAVAILABLE": (
        4, "执行后端不可用",
        "跑 `matlab-cli doctor` 看后端状态；可用 `--backend batch` 退回官方 -batch", False),
    "SESSION_UNAVAILABLE": (
        4, "共享会话不可用", "跑 `matlab-cli session list` 看现存会话；必要时 `session start --detached`", False),
    "SESSION_LIMIT_EXCEEDED": (
        4, "会话数超过上限", "本机单用户许可只允许有限个并发会话；先 `session stop` 掉闲置会话", False),

    # ---- 1 MATLAB 运行期错误 ----
    "RUNTIME_ERROR": (
        1, "MATLAB 运行期错误", "看 `error.detail.exceptions` 里的 MATLAB 标识符与调用栈", False),
    "ARTIFACT_MISSING": (
        1, "能力声明的 artifact 文件不存在",
        "确认能力函数真的写出了该文件；`error.path` 是声明的路径", False),

    # ---- 5 内部错误 ----
    "INTERNAL_ERROR": (5, "内部错误", "加 `--debug` 重跑，堆栈会写到 stderr", True),

    # ---- 6 超时 ----
    "TIMEOUT": (
        6, "执行超时",
        "调大 `--timeout`；注意引擎后端是软超时，MATLAB 侧计算仍会跑完", False),
    "SESSION_QUEUE_TIMEOUT": (
        6, "等待共享会话的许可排队超时",
        "同一时刻只有一个调用能占用共享会话；调大 `--queue-timeout` 或换用独立进程后端", False),
}

# 机器可读形态：code -> {exit, summary, hint, inherited_from_reference}
ERR_CODES = {
    code: {
        "exit": row[0],
        "summary": row[1],
        "hint": row[2],
        "inherited_from_reference": row[3],
    }
    for code, row in _ERR_TABLE.items()
}


class CliError(Exception):
    """业务错误：code 必须在 ERR_CODES 里登记，exit 由表推导。"""

    def __init__(self, code, message=None, path=None, hint=None, detail=None):
        entry = ERR_CODES.get(code)
        summary = entry["summary"] if entry else "内部错误"
        super().__init__(message or summary)
        self.code = code if entry else "INTERNAL_ERROR"
        self.message = message or summary
        self.path = path
        self.hint = hint if hint is not None else (entry["hint"] if entry else None)
        self.detail = detail

    @property
    def exit_code(self):
        return exit_code_for(self.code)


def exit_code_for(code):
    """取错误码对应的退出码；未登记的错误码一律按内部错误（5）处理。"""
    entry = ERR_CODES.get(code)
    return entry["exit"] if entry else EXIT["INTERNAL"]


def error_dictionary():
    """错误码字典的机器可读形态（写进 `schemas/error-codes.json`）。"""
    return {
        "schema_version": "1.0",
        "exit_codes": [
            {"exit": code, "meaning": EXIT_MEANING[code]}
            for code in sorted(EXIT_MEANING)
        ],
        "error_codes": [
            {
                "code": code,
                "exit": ERR_CODES[code]["exit"],
                "summary": ERR_CODES[code]["summary"],
                "hint": ERR_CODES[code]["hint"],
                "inherited_from_reference": ERR_CODES[code]["inherited_from_reference"],
            }
            for code in sorted(ERR_CODES)
        ],
    }

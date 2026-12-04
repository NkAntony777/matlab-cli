# -*- coding: utf-8 -*-
"""生成机器可读的契约文件（schemas/*.json）。

**唯一来源是 Python 源码**：
    schemas/error-codes.json   <- matlab_cli/errors.py
    schemas/type-mapping.json  <- matlab_cli/types.py
    schemas/envelope.schema.json <- 本文件（信封的 JSON Schema 手写在此）

用法：
    python tools/gen-schemas.py            # 生成
    python tools/gen-schemas.py --check    # 只校验是否已是最新（CI 用）

测试 `test_contract.py` 会跑 --check，保证契约文件与源码不会漂移。
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from matlab_cli import errors, types  # noqa: E402
from matlab_cli.backends import BACKENDS  # noqa: E402
from matlab_cli.core import BATCH_TRANSPORT_VALUES, MODES, TRANSPORT_VALUES  # noqa: E402

SCHEMA_DIR = os.path.join(ROOT, "schemas")

ENVELOPE_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://matlab-cli.local/schemas/envelope.schema.json",
    "title": "matlab-cli 输出信封",
    "description": (
        "matlab-cli 所有命令（含 MCP 出口）的统一输出信封。"
        "成功与失败共用同一组键；失败时 ok=false 且 error 非空。"
        "退出码 = error-codes.json 里 error.code 对应的 exit（ok=true 时为 0）。"
        "type=batch 时 output 始终保留 results/summary，整体退出码取各项最大值。"
    ),
    "type": "object",
    "additionalProperties": False,
    "required": [
        "ok", "schema_version", "type", "provider",
        "input", "output", "warnings", "error", "provenance",
    ],
    "properties": {
        "ok": {"type": "boolean",
               "description": "true=成功；false=失败（error 必非空）"},
        "schema_version": {"type": "string", "pattern": r"^[0-9]+\.[0-9]+$",
                           "description": "信封契约版本"},
        "type": {"type": "string",
                 "description": "命令类型或能力 id（失败时为 error）"},
        "provider": {"type": "string",
                     "description": "执行提供方，如 matlab:<version> 或 matlab-cli"},
        "input": {"type": "object", "description": "本次调用的入参回显"},
        "output": {"type": "object", "description": "结果数据（普通失败时为空对象；batch 失败时仍保留 results/summary）"},
        "warnings": {
            "type": "array",
            "description": "非致命问题；降级/忽略/部分支持都会在这里留痕",
            "items": {"$ref": "#/$defs/warning"},
        },
        "error": {
            "description": "失败详情；成功时为 null",
            "oneOf": [{"type": "null"}, {"$ref": "#/$defs/error"}],
        },
        "provenance": {
            "type": "object",
            "description": "溯源信息（MATLAB 版本/后端/耗时/源码 sha256 等）",
            "properties": {
                "kind": {"type": "string",
                         "description": "溯源类别（matlab-execution/session-state/…）"},
                "provider": {"type": "string"},
                "backend": {
                    "type": "string",
                    "enum": sorted(BACKENDS),
                    "description": "执行后端（--backend 的取值域；auto 会被解析成实际后端）",
                },
                "transport": {
                    "type": "string",
                    "enum": list(TRANSPORT_VALUES),
                    "description": (
                        "请求送达 MATLAB 的方式。"
                        "daemon-socket=常驻会话+本地 socket（默认快路径，"
                        "CLI 进程不 import matlab.engine）；"
                        "engine-attach=CLI 直接 connect_matlab 握手附着"
                        "（mode 同为 attached，靠本字段区分）；"
                        "batch=官方 matlab -batch；runmat=RunMat 运行时；fake=假后端"),
                },
                "mode": {
                    "type": "string",
                    "description": "执行模式（%s）" % "/".join(MODES),
                },
                "duration_ms": {"type": ["number", "null"]},
                "call_started_at": {"type": ["string", "null"]},
                "batch_transport": {
                    "type": "string",
                    "enum": list(BATCH_TRANSPORT_VALUES),
                    "description": "批量传输：daemon-batch=一次 socket 往返且服务端单锁；sequential=逐项执行",
                },
            },
        },
    },
    "allOf": [
        {
            "if": {"properties": {"type": {"const": "batch"}}, "required": ["type"]},
            "then": {
                "properties": {
                    "output": {
                        "type": "object",
                        "required": ["results", "summary"],
                        "properties": {
                            "results": {"type": "array", "items": {"$ref": "#/$defs/batchResult"}},
                            "summary": {"$ref": "#/$defs/batchSummary"},
                        },
                    },
                    "provenance": {
                        "type": "object",
                        "required": ["batch_transport"],
                        "properties": {
                            "batch_transport": {"enum": list(BATCH_TRANSPORT_VALUES)},
                        },
                    },
                },
                "allOf": [
                    {
                        "if": {"properties": {"ok": {"const": True}}, "required": ["ok"]},
                        "then": {"properties": {
                            "error": {"type": "null"},
                            "output": {"properties": {
                                "results": {"items": {"allOf": [
                                    {"$ref": "#/$defs/batchResult"},
                                    {"properties": {"ok": {"const": True}}},
                                ]}},
                                "summary": {"properties": {"failed": {"const": 0}}},
                            }},
                        }},
                    },
                    {
                        "if": {"properties": {"ok": {"const": False}}, "required": ["ok"]},
                        "then": {"properties": {
                            "error": {"$ref": "#/$defs/error"},
                            "output": {"properties": {
                                "results": {"contains": {
                                    "properties": {"ok": {"const": False}},
                                    "required": ["ok"],
                                }},
                                "summary": {"properties": {"failed": {"minimum": 1}}},
                            }},
                        }},
                    },
                ],
            },
        },
    ],
    "$defs": {
        "batchResult": {
            "$comment": (
                "code 必须等于 error.code（成功时二者都为 null）；summary 计数必须与 results 一致。"
                "JSON Schema 2020-12 不能动态比较两个字段或计数数组，这些不变量由"
                "test/test_batch.py 的语义断言锁定；schema 约束可表达的状态组合。"),
            "type": "object",
            "additionalProperties": False,
            "required": [
                "index", "ok", "code", "exit_code", "schema_version",
                "type", "provider", "input", "output", "warnings",
                "error", "provenance",
            ],
            "properties": {
                "index": {"type": "integer", "minimum": 0},
                "ok": {"type": "boolean"},
                "code": {"type": ["string", "null"]},
                "exit_code": {"type": "integer", "minimum": 0, "maximum": 6},
                "schema_version": {"type": "string", "pattern": r"^[0-9]+\.[0-9]+$"},
                "type": {"type": "string"},
                "provider": {"type": "string"},
                "input": {"type": "object"},
                "output": {"type": "object"},
                "warnings": {"type": "array", "items": {"$ref": "#/$defs/warning"}},
                "error": {"oneOf": [{"type": "null"}, {"$ref": "#/$defs/error"}]},
                "provenance": {"type": "object"},
            },
            "allOf": [
                {
                    "if": {"properties": {"ok": {"const": True}}, "required": ["ok"]},
                    "then": {"properties": {
                        "code": {"type": "null"}, "exit_code": {"const": 0},
                        "error": {"type": "null"},
                    }},
                },
                {
                    "if": {"properties": {"ok": {"const": False}}, "required": ["ok"]},
                    "then": {"properties": {
                        "code": {"type": "string"}, "exit_code": {"minimum": 1},
                        "error": {"$ref": "#/$defs/error"},
                    }},
                },
            ],
        },
        "batchSummary": {
            "type": "object",
            "additionalProperties": False,
            "required": ["total", "succeeded", "failed"],
            "properties": {
                "total": {"type": "integer", "minimum": 0},
                "succeeded": {"type": "integer", "minimum": 0},
                "failed": {"type": "integer", "minimum": 0},
            },
        },
        "warning": {
            "type": "object",
            "additionalProperties": False,
            "required": ["code", "message"],
            "properties": {
                "code": {"type": "string"},
                "message": {"type": "string"},
            },
        },
        "error": {
            "type": "object",
            "additionalProperties": False,
            "required": ["code", "message", "path", "hint", "detail"],
            "properties": {
                "code": {"type": "string",
                         "description": "稳定错误码，见 schemas/error-codes.json"},
                "message": {"type": "string", "description": "人读消息"},
                "path": {"type": ["string", "null"],
                         "description": "出错位置（参数名/文件路径/JSON Pointer）"},
                "hint": {"type": ["string", "null"], "description": "下一步动作"},
                "detail": {"type": ["object", "null"],
                           "description": "结构化补充信息"},
            },
        },
    },
}


def build():
    return {
        "envelope.schema.json": ENVELOPE_SCHEMA,
        "error-codes.json": errors.error_dictionary(),
        "type-mapping.json": types.type_mapping_table(),
    }


def write_all():
    os.makedirs(SCHEMA_DIR, exist_ok=True)
    for name, data in build().items():
        path = os.path.join(SCHEMA_DIR, name)
        # newline="\n"：三份契约**恒 LF**（与 .gitattributes 的 eol=lf 一致）。
        # 改前用平台默认换行 ⇒ Windows 上生成出 CRLF，git diff --check 会把
        # 每一行新增都判成"尾随空白"（cr-at-eol），发布前的门禁永远红。
        # --check 走文本模式读（通用换行），对已有文件的行尾不敏感。
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print("wrote", path)


def check():
    ok = True
    for name, data in build().items():
        path = os.path.join(SCHEMA_DIR, name)
        want = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        try:
            with open(path, "r", encoding="utf-8") as f:
                have = f.read()
        except OSError:
            print("MISSING", path)
            ok = False
            continue
        if have != want:
            print("STALE", path)
            ok = False
        else:
            print("OK", path)
    return 0 if ok else 1


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(check())
    write_all()

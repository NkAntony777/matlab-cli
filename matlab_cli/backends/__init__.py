# -*- coding: utf-8 -*-
"""执行后端注册表。

契约：所有后端都实现 `Backend.execute(kind, target, args)`：

    kind   = "run" | "script"
    target = run 时是函数名，script 时是 .m 脚本绝对路径
    args   = run 时的参数字典（JSON 对象）
    返回   = {"ok": True,  "value": ..., "console": str, "diagnostics": [...]}
             {"ok": False, "identifier": str, "message": str, "stack": [...]}

后端清单：
    engine  官方 MATLAB Engine API for Python（主后端；可附着共享会话）
    batch   官方 `matlab -batch`（退路；每次付 ~13–15 s 启动税）
    fake    假后端（契约级测试 + 多后端接口预留位；不启动 MATLAB）

v2 预留：RunMat / Octave 后端接进同一契约即可，编排层无需改动。
"""

from .base import Backend as Backend
from .batch import BatchBackend
from .daemon import DaemonBackend
from .engine import EngineBackend
from .fake import FakeBackend

BACKENDS = {
    "daemon": DaemonBackend,
    "engine": EngineBackend,
    "batch": BatchBackend,
    "fake": FakeBackend,
}

# RunMat 后端（v1.1）：文件存在才注册（它依赖本机是否装了 RunMat）
try:
    from .runmat import RunMatBackend
    BACKENDS["runmat"] = RunMatBackend
except ImportError:  # pragma: no cover
    pass

#: 后端能力说明（doctor 用）
BACKEND_INFO = {
    "engine": {"starts_matlab": True, "can_attach": True, "stateful": True,
               "note": "官方 Engine API；可附着共享会话，单次调用亚秒级"},
    "batch": {"starts_matlab": True, "can_attach": False, "stateful": False,
              "note": "官方 matlab -batch；每次调用付一次冷启动税"},
    "fake": {"starts_matlab": False, "can_attach": False, "stateful": False,
             "note": "假后端；契约级测试与多后端接口预留位"},
    "runmat": {"starts_matlab": False, "can_attach": False, "stateful": False,
               "note": "RunMat（Rust，BSL-1.1，非 OSI）；数据走 UTF-8 JSON 文件通道；"
                       "每次调用付一次 ~2 s 进程启动税"},
}


def make_backend(name, **kwargs):
    if name not in BACKENDS:
        raise KeyError(name)
    return BACKENDS[name](**kwargs)

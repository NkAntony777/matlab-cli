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

**按需导入**：改前这里把五个后端模块全导一遍，于是每个命令（哪怕
`--version` / `schema` / `list`）启动都要付 socket / subprocess 的导入钱
（实测约 15 ms），而一次调用真正用到的后端只有**一个**。现在只登记名字，
模块在第一次取用时才 import；`in` / `sorted()` / `len()` 只看键，不触发导入。
"""

import importlib

from .base import Backend as Backend

#: 后端名 -> (相对模块, 类名)
_BACKEND_SPECS = {
    "daemon": (".daemon", "DaemonBackend"),
    "engine": (".engine", "EngineBackend"),
    "batch": (".batch", "BatchBackend"),
    "fake": (".fake", "FakeBackend"),
    "runmat": (".runmat", "RunMatBackend"),
}

#: 类名 -> 后端名（给 `from .backends import BatchBackend` 这类旧写法兜底）
_CLASS_TO_NAME = {attr: name for name, (_, attr) in _BACKEND_SPECS.items()}


class _LazyBackends(dict):
    """名字固定、类按需加载的注册表（见模块文档）。"""

    def _load(self, name):
        cls = dict.get(self, name)
        if cls is not None:
            return cls
        spec = _BACKEND_SPECS.get(name)
        if spec is None:
            return None
        module, attr = spec
        try:
            cls = getattr(importlib.import_module(module, __name__), attr)
        except ImportError:
            # 后端模块本身导不起来（如依赖缺席）⇒ 视同未注册，
            # 让上层照旧拿到"未知后端"的可判定错误。
            dict.pop(self, name, None)
            return None
        dict.__setitem__(self, name, cls)
        return cls

    def __getitem__(self, name):
        cls = self._load(name)
        if cls is None:
            raise KeyError(name)
        return cls

    def get(self, name, default=None):
        cls = self._load(name)
        return default if cls is None else cls

    def values(self):
        return [self[name] for name in list(self.keys())]

    def items(self):
        return [(name, self[name]) for name in list(self.keys())]


BACKENDS = _LazyBackends()
for _name in _BACKEND_SPECS:
    dict.__setitem__(BACKENDS, _name, None)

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


def __getattr__(name):
    """PEP 562：保留 `from .backends import BatchBackend` 这类直接取类的写法。"""
    backend = _CLASS_TO_NAME.get(name)
    if backend is None:
        raise AttributeError(name)
    cls = BACKENDS._load(backend)
    if cls is None:
        raise AttributeError(name)
    return cls

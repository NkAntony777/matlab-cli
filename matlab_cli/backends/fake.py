# -*- coding: utf-8 -*-
"""假后端：**不启动 MATLAB** 的确定性后端。

两个用途：
  1. **契约级测试**：CLI/MCP/类型映射/退出码这些逻辑不需要真的起 MATLAB
     （一次冷启动 ~13–15 s，测试跑不动）。假后端让这些测试在毫秒级跑完。
  2. **多后端接口的预留位**（v2）：RunMat / Octave 等后端接进同一套
     `Backend.execute(kind, target, args)` 契约即可，编排层不用改。

行为（完全确定，无随机、无时钟依赖）：
  - 默认回显：value = {"echo": args, "kind": kind, "target": target}
  - 环境变量 `MATLAB_CLI_FAKE`（JSON 文本）可指定本次返回：
      {"fail": true, "code": "RUNTIME_ERROR", "message": "...", "identifier": "..."}
      {"value": {...}, "console": "...", "diagnostics": [{...}]}
      {"artifacts": [{"role": "data", "path": "..."}]}
  - 也支持在 --args 里带 `__fake__` / `__artifact__` 字段（便于单次覆盖）
"""

import json
import os

from .base import Backend
from ..errors import CliError


class FakeBackend(Backend):
    name = "fake"

    def __init__(self, *args, **kwargs):
        super(FakeBackend, self).__init__(*args, **kwargs)
        self.calls = []

    def available(self):
        return True

    def matlab_info(self):
        if self._info is None:
            self._info = {
                "version": "fake-0.0.0",
                "release": "fake",
                "license_matlab": 1,
                "root": "fake://",
                "computer": "PCWIN64",
                "arch": "win64",
                # 与真实后端同一结构（P1-1）：名称+版本+许可可用性
                "toolboxes": [{
                    "name": "MATLAB (fake)",
                    "version": "0.0",
                    "release": "(fake)",
                    "license_feature": "MATLAB",
                    "license_available": True,
                    "license_note": "",
                }],
            }
        return self._info

    def _spec(self, args):
        spec = {}
        raw = os.environ.get("MATLAB_CLI_FAKE")
        if raw:
            try:
                loaded = json.loads(raw)
            except ValueError:
                loaded = None
            if isinstance(loaded, dict):
                spec.update(loaded)
        if isinstance(args, dict):
            inline = args.get("__fake__")
            if isinstance(inline, dict):
                spec.update(inline)
        return spec

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        nargout = 1 if nargout is None else int(nargout)
        self.calls.append({"kind": kind, "target": target, "args": args,
                           "cwd": cwd, "timeout": timeout,
                           "nargout": nargout})
        spec = self._spec(args)
        if spec.get("fail"):
            code = spec.get("code") or "RUNTIME_ERROR"
            message = spec.get("message") or "假后端按要求失败"
            identifier = spec.get("identifier")
            detail = {"exceptions": []}
            if identifier:
                detail["exceptions"] = [{
                    "identifier": identifier,
                    "message": message,
                    "stack": [],
                }]
            raise CliError(code, message, path=target, detail=detail)

        value = spec.get("value")
        if value is None:
            value = {"echo": args if args is not None else {},
                     "kind": kind, "target": target}
        artifacts = spec.get("artifacts")
        if artifacts is None and isinstance(args, dict):
            artifacts = args.get("__artifact__")
        if artifacts is not None:
            items = artifacts if isinstance(artifacts, list) else [artifacts]
            value = dict(value) if isinstance(value, dict) else {"value": value}
            value["artifacts"] = items
        console = spec.get("console", "")
        diagnostics = spec.get("diagnostics", []) or []
        # 与真实驱动同形：回显 nargout（编排层靠它识别"驱动是旧版"）
        return {
            "ok": True,
            "value": None if nargout == 0 else value,
            "values": [] if nargout == 0 else [value],
            "nargout": nargout,
            "console": console,
            "diagnostics": diagnostics,
        }

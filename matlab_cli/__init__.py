# -*- coding: utf-8 -*-
"""matlab-cli —— 让 Agent 与脚本以命令行方式可靠调用 MATLAB。

产品形态（v1）：
  - 命令面：doctor / list / run / script / session / bench / schema
  - 契约：冻结信封 + 退出码表 + 错误码字典 + JSON↔MATLAB 类型映射表
  - 出口：CLI（`matlab-cli` / `mcli`）与 MCP（stdio，工具名与 CLI 一一对应）
  - 后端：官方 Engine API（主）+ 官方 -batch（退路）+ 假后端（契约测试/预留位）

版本号语义：`MAJOR.MINOR.PATCH`。
  MAJOR 变 = 信封/退出码/错误码**不兼容**变更（必须同步升 CONTRACT.md 版本）
  MINOR 变 = 新增命令/选项，向后兼容
  PATCH 变 = 修 bug
"""

__version__ = "1.6.0"
__all__ = ["__version__"]

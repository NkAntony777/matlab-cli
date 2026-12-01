# -*- coding: utf-8 -*-
"""MATLAB 侧驱动目录（打包成子包，.m 文件随包分发）。

这里只有 MATLAB 源码（`mc_*.m`），Python 侧不 import 它——它由
`matlab_cli/backends/*.py` 按**路径**传给 MATLAB 执行。

之所以要 `__init__.py`：`matlab_cli.matlab` 必须在
`pyproject.toml` 的 `packages` 里显式列出，否则 setuptools 不会把
`matlab_cli/matlab/*.m` 打进 wheel ⇒ 装完 `run` 找不到驱动。
"""

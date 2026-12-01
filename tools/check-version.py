# -*- coding: utf-8 -*-
"""版本一致性自检：package.json == matlab_cli.__version__ == pyproject.version。

三个地方各写各的版本号是发布事故的经典来源（npm 上架的号不可撤回）。
本脚本把三处锁在一起，并可在 CI / 发版前直接跑：

    python tools/check-version.py            # 不一致则退 1 并打印三处实际值
    python tools/check-version.py --quiet    # 只在不一致时输出

只读，不改任何文件。
"""

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _pyproject_version():
    """从 pyproject.toml 里取 [project].version（不引第三方 TOML 依赖）。"""
    path = os.path.join(ROOT, "pyproject.toml")
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    # 只认 [project] 段里的 version（避免误取 build-system 的版本号）
    m = re.search(r"^\[project\]\s*$(.*?)(?=^\[|\Z)", text,
                  re.MULTILINE | re.DOTALL)
    if not m:
        raise SystemExit("pyproject.toml 里没有 [project] 段")
    vm = re.search(r'^version\s*=\s*"([^"]+)"', m.group(1), re.MULTILINE)
    if not vm:
        raise SystemExit("pyproject.toml 的 [project] 段里没有 version")
    return vm.group(1)


def _package_version():
    path = os.path.join(ROOT, "package.json")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)["version"]


def _module_version():
    """取 matlab_cli.__version__（不 import 整个包，避免依赖缺失时炸掉）。"""
    path = os.path.join(ROOT, "matlab_cli", "__init__.py")
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not m:
        raise SystemExit("matlab_cli/__init__.py 里没有 __version__")
    return m.group(1)


def main(argv=None):
    ap = argparse.ArgumentParser(description="校验三处版本号相等")
    ap.add_argument("--quiet", action="store_true",
                    help="只在不一致时输出")
    args = ap.parse_args(argv)

    pkg = _package_version()
    mod = _module_version()
    pyp = _pyproject_version()

    if pkg == mod == pyp:
        if not args.quiet:
            print("版本一致：%s" % pkg)
        return 0

    print("版本不一致：")
    print("  package.json            = %s" % pkg)
    print("  matlab_cli.__version__  = %s" % mod)
    print("  pyproject [project]     = %s" % pyp)
    print("请把三处改成同一个版本号再发布。")
    return 1


if __name__ == "__main__":
    sys.exit(main())

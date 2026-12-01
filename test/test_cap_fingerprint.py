# -*- coding: utf-8 -*-
"""能力目录指纹的**浅扫**规则（v1.2 回归锁）。

为什么要有这条：
    当前工作目录默认就是一个能力目录，而 holder 继承调用方的 cwd。
    指纹函数若**递归**扫描，每来一个请求就把整个工作区扫一遍——
    实测在大工作区根目录下，快路径从 ~220 ms 掉到 **~3.6 s/次**。
    ⇒ 指纹必须与 `discovery` 的规则一致：
        当前工作目录 = **浅扫**（只当前层，但照样进 +包目录）；
        显式 --cap-dir / 登记目录 = 递归扫。
"""

import os
import shutil
import tempfile
import unittest

from matlab_cli import session as session_mod
from matlab_cli.backends.engine import _cap_fingerprint


class TestCapFingerprintShallow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="matlab-cli-fp-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.top = os.path.join(self.tmp, "cap")
        self.pkg = os.path.join(self.top, "+demo")
        self.sub = os.path.join(self.top, "sub")
        os.makedirs(self.pkg)
        os.makedirs(self.sub)
        self._write(os.path.join(self.top, "a.m"), "function a()\nend\n")
        self._write(os.path.join(self.pkg, "b.m"), "function b()\nend\n")
        self._write(os.path.join(self.sub, "c.m"), "function c()\nend\n")

    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_shallow_differs_from_recursive(self):
        """普通子目录里的 .m 文件：递归看得到、浅扫看不到。"""
        deep = session_mod.cap_listing_fingerprint(self.top, shallow=False)
        shallow = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        self.assertNotEqual(deep, shallow)

    def test_shallow_still_sees_package_files(self):
        """+包目录里新增函数，浅扫**必须**看得见（否则 MATLAB 看不见新包函数）。"""
        before = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        self._write(os.path.join(self.pkg, "d.m"), "function d()\nend\n")
        after = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        self.assertNotEqual(before, after)

    def test_shallow_ignores_plain_subdir_files(self):
        """普通子目录里新增 .m 文件，浅扫指纹**不变**（那不是能力）。"""
        before = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        self._write(os.path.join(self.sub, "e.m"), "function e()\nend\n")
        after = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        self.assertEqual(before, after)

    def test_helper_uses_shallow_for_cwd(self):
        """当前工作目录 ⇒ 浅扫。"""
        cwd = os.getcwd()
        os.chdir(self.top)
        try:
            fp = _cap_fingerprint(session_mod, self.top)
        finally:
            os.chdir(cwd)
        self.assertEqual(
            fp, session_mod.cap_listing_fingerprint(self.top, shallow=True))

    def test_helper_keeps_recursive_for_explicit_dir(self):
        """非当前目录（显式 --cap-dir / 登记目录）⇒ 递归，语义不变。"""
        fp = _cap_fingerprint(session_mod, self.top)
        self.assertEqual(
            fp, session_mod.cap_listing_fingerprint(self.top, shallow=False))


if __name__ == "__main__":
    unittest.main()

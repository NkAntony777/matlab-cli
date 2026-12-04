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
import time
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


class TestCapFingerprintCache(unittest.TestCase):
    """同进程内的 mtime 缓存：快路径每个请求都要算指纹，实测 4.9 ms/次。

    缓存只在**目录早就稳定**时生效（`_CAP_FP_RACY_SEC`）：时间戳粒度有限
    （Windows 系统时钟 15.6 ms、FAT 2 s），"刚改过的目录"若缓存，改动可能落在
    同一个粒度里 ⇒ mtime 不变 ⇒ 永久漏检新文件。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="matlab-cli-fpc-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.top = os.path.join(self.tmp, "cap")
        self.pkg = os.path.join(self.top, "+demo")
        self.sub = os.path.join(self.top, "sub")
        os.makedirs(self.pkg)
        os.makedirs(self.sub)
        for path in (os.path.join(self.top, "a.m"),
                     os.path.join(self.pkg, "b.m"),
                     os.path.join(self.sub, "c.m")):
            with open(path, "w", encoding="utf-8") as f:
                f.write("function f()\nend\n")
        session_mod._CAP_FP_CACHE.clear()
        self.addCleanup(session_mod._CAP_FP_CACHE.clear)

    def _age(self, seconds=3600):
        for dirpath, _, _ in os.walk(self.top):
            old = time.time() - seconds
            os.utime(dirpath, (old, old))

    def test_freshly_changed_dir_is_not_cached(self):
        session_mod.cap_listing_fingerprint(self.top, shallow=False)
        self.assertEqual(session_mod._CAP_FP_CACHE, {})

    def test_stable_dir_is_cached_and_reused(self):
        self._age()
        first = session_mod.cap_listing_fingerprint(self.top, shallow=False)
        self.assertIn((os.path.abspath(self.top), False),
                      session_mod._CAP_FP_CACHE)
        self.assertEqual(
            first, session_mod.cap_listing_fingerprint(self.top, shallow=False))

    def test_cached_dir_still_sees_new_package_file(self):
        self._age()
        before = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        with open(os.path.join(self.pkg, "d.m"), "w", encoding="utf-8") as f:
            f.write("function d()\nend\n")
        self.assertNotEqual(
            before, session_mod.cap_listing_fingerprint(self.top, shallow=True))

    def test_cached_dir_still_sees_new_deep_file(self):
        self._age()
        before = session_mod.cap_listing_fingerprint(self.top, shallow=False)
        with open(os.path.join(self.sub, "e.m"), "w", encoding="utf-8") as f:
            f.write("function e()\nend\n")
        self.assertNotEqual(
            before, session_mod.cap_listing_fingerprint(self.top, shallow=False))

    def test_cached_dir_still_sees_removed_dir(self):
        self._age()
        before = session_mod.cap_listing_fingerprint(self.top, shallow=False)
        shutil.rmtree(self.sub)
        self.assertNotEqual(
            before, session_mod.cap_listing_fingerprint(self.top, shallow=False))

    def test_immediate_change_after_fresh_scan_is_seen(self):
        """刚改过的目录不入缓存 ⇒ 紧接着的改动必须被发现。"""
        before = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        with open(os.path.join(self.pkg, "d.m"), "w", encoding="utf-8") as f:
            f.write("function d()\nend\n")
        self.assertNotEqual(
            before, session_mod.cap_listing_fingerprint(self.top, shallow=True))

    def test_deep_and_shallow_do_not_share_a_cache_entry(self):
        self._age()
        deep = session_mod.cap_listing_fingerprint(self.top, shallow=False)
        shallow = session_mod.cap_listing_fingerprint(self.top, shallow=True)
        self.assertNotEqual(deep, shallow)
        self.assertEqual(
            deep, session_mod.cap_listing_fingerprint(self.top, shallow=False))
        self.assertEqual(
            shallow, session_mod.cap_listing_fingerprint(self.top, shallow=True))


if __name__ == "__main__":
    unittest.main()

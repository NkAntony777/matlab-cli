# -*- coding: utf-8 -*-
"""`scan_dir` 的 (path, mtime_ns, size) 签名缓存（v1.7 性能）。

为什么要有这条：
    `list` 每次都把能力目录里的每个 .m 整读一遍、解析一遍、算一遍 sha256。
    实测 3000 个 .m 约 375 ms，而绝大多数调用之间目录根本没变。
    签名缓存让"目录没变"时只做 stat。

红线：
  - 输出必须与现算**逐字一致**；
  - 缓存损坏/版本不符**显式重算**，绝不报错；
  - 刚写过的文件不进缓存（时间戳粒度有限，同尺寸改写可能落在同一粒度里）。
"""

import json
import os
import shutil
import tempfile
import time
import unittest

from matlab_cli import discovery

SOURCES = {
    "a.m": "function out = a(x, varargin)\n% doc a\narguments\n  x double\nend\nend\n",
    "b.m": "% 脚本\nx = 1;\n",
    "c.m": ("classdef C\n  methods\n    function obj = C(v)\n      % ctor\n"
            "      obj.v = v;\n    end\n    function r = m1(obj, a)\n"
            "      % m1 doc\n      r = a + 1;\n    end\n  end\nend\n"),
    "+pkg/p.m": "function r = p(a)\n% pkg doc\nr = a;\nend\n",
    "sub/d.m": "function r = d(a)\n% 普通子目录\nend\n",
}


class ScanCacheTestBase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="matlab-cli-scanhome-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self._old_home = os.environ.get("MATLAB_CLI_HOME")
        os.environ["MATLAB_CLI_HOME"] = self.home
        self.addCleanup(self._restore_home)

        self.tmp = tempfile.mkdtemp(prefix="matlab-cli-scancache-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "cap")
        for rel, text in SOURCES.items():
            self._write(rel, text)
        self._reset_cache()

    def _restore_home(self):
        if self._old_home is None:
            os.environ.pop("MATLAB_CLI_HOME", None)
        else:
            os.environ["MATLAB_CLI_HOME"] = self._old_home

    def _path(self, rel):
        return os.path.join(self.root, rel.replace("/", os.sep))

    def _write(self, rel, text, age=None):
        path = self._path(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if age is not None:
            self._age(path, age)

    def _age(self, path, seconds=3600):
        old = time.time() - seconds
        os.utime(path, (old, old))

    def _age_all(self, seconds=3600):
        for dirpath, _, filenames in os.walk(self.root):
            self._age(dirpath, seconds)
            for fn in filenames:
                self._age(os.path.join(dirpath, fn), seconds)

    def _reset_cache(self):
        discovery._SCAN_CACHE = None
        self.addCleanup(setattr, discovery, "_SCAN_CACHE", None)

    @property
    def cache_file(self):
        return os.path.join(self.home, "cap-scan-cache.json")

    def _dump(self, caps):
        return json.dumps(caps, sort_keys=True, ensure_ascii=False)


class TestScanCache(ScanCacheTestBase):
    def test_freshly_written_dir_is_not_cached(self):
        caps = discovery.scan_dir(self.root)
        self.assertTrue(caps)
        self.assertFalse(os.path.exists(self.cache_file))

    def test_registry_merge_never_leaks_into_cache(self):
        """缓存必须存**未合并**的条目。

        `scan_dir` 拿到条目后会用 `_merge_registry` **原地改写**；缓存若与返回
        的对象是同一批，注册表内容就被焊进缓存（并随下一次 `_save_scan_cache`
        落盘）⇒ 之后不带注册表、或换了注册表的调用会拿到上一轮的
        description / docstring / outputs / toolboxes。
        """
        self._age_all()
        reg = {"capabilities": {"a": {"description": "FROM-REGISTRY",
                                      "outputs": ["out"]}}}
        first = discovery.scan_dir(self.root, reg)
        self.assertEqual([c.get("description") for c in first if c["id"] == "a"],
                         ["FROM-REGISTRY"])
        second = discovery.scan_dir(self.root, None)
        self.assertEqual([c.get("description") for c in second if c["id"] == "a"],
                         [None])
        with open(self.cache_file, encoding="utf-8") as f:
            data = json.load(f)
        for hit in data["roots"].values():
            for entry in hit["entries"]:
                self.assertIsNone(entry.get("description"))

    def test_stable_dir_is_cached_and_reused(self):
        self._age_all()
        fresh = discovery.scan_dir(self.root)
        self.assertTrue(os.path.exists(self.cache_file))
        discovery._SCAN_CACHE = None          # 模拟新进程
        self.assertEqual(self._dump(discovery.scan_dir(self.root)),
                         self._dump(fresh))

    def test_changed_content_invalidates(self):
        self._age_all()
        before = discovery.scan_dir(self.root)
        self._write("a.m", "function out = a(x)\n% doc a CHANGED\nend\n", age=3600)
        discovery._SCAN_CACHE = None
        after = discovery.scan_dir(self.root)
        self.assertNotEqual(self._dump(before), self._dump(after))
        self.assertEqual([c["docstring"] for c in after if c["id"] == "a"],
                         ["doc a CHANGED"])

    def test_new_file_invalidates(self):
        self._age_all()
        discovery.scan_dir(self.root)
        self._write("new.m", "function r = new()\nend\n", age=3600)
        discovery._SCAN_CACHE = None
        ids = [c["id"] for c in discovery.scan_dir(self.root)]
        self.assertIn("new", ids)

    def test_removed_file_invalidates(self):
        self._age_all()
        discovery.scan_dir(self.root)
        os.remove(self._path("a.m"))
        discovery._SCAN_CACHE = None
        ids = [c["id"] for c in discovery.scan_dir(self.root)]
        self.assertNotIn("a", ids)

    def test_just_written_file_is_not_cached(self):
        """刚写的文件必须现算——同尺寸改写可能落在同一个时间戳粒度里。"""
        self._age_all()
        discovery.scan_dir(self.root)
        self._write("a.m", "function out = a(x)\n% doc a HOT\nend\n")  # 不 backdate
        hot_mtime = os.stat(self._path("a.m")).st_mtime_ns
        discovery._SCAN_CACHE = None
        after = discovery.scan_dir(self.root)
        self.assertEqual([c["docstring"] for c in after if c["id"] == "a"],
                         ["doc a HOT"])
        with open(self.cache_file, encoding="utf-8") as f:
            data = json.load(f)
        for entry in data["roots"].values():
            rows = [tuple(row) for row in entry["signature"]]
            self.assertNotIn((self._path("a.m"), hot_mtime), rows)

    def test_corrupt_cache_is_recomputed_not_raised(self):
        self._age_all()
        fresh = discovery.scan_dir(self.root)
        with open(self.cache_file, "w", encoding="utf-8") as f:
            f.write("{not json")
        discovery._SCAN_CACHE = None
        self.assertEqual(self._dump(discovery.scan_dir(self.root)),
                         self._dump(fresh))

    def test_version_mismatch_is_recomputed(self):
        self._age_all()
        fresh = discovery.scan_dir(self.root)
        with open(self.cache_file, "w", encoding="utf-8") as f:
            json.dump({"version": discovery._SCAN_CACHE_VERSION + 1,
                       "roots": {}}, f)
        discovery._SCAN_CACHE = None
        self.assertEqual(self._dump(discovery.scan_dir(self.root)),
                         self._dump(fresh))

    def test_registry_merge_does_not_pollute_cache(self):
        self._age_all()
        plain = discovery.scan_dir(self.root)
        registry = {"capabilities": {
            "a": {"docstring": "注册表说的", "toolboxes": ["Statistics Toolbox"]}}}
        merged = discovery.scan_dir(self.root, registry)
        self.assertEqual([c["docstring"] for c in merged if c["id"] == "a"],
                         ["注册表说的"])
        discovery._SCAN_CACHE = None
        self.assertEqual(self._dump(discovery.scan_dir(self.root)),
                         self._dump(plain))

    def test_recursive_and_shallow_do_not_share_an_entry(self):
        self._age_all()
        deep = discovery.scan_dir(self.root, recursive=True)
        shallow = discovery.scan_dir(self.root, recursive=False)
        self.assertNotEqual(self._dump(deep), self._dump(shallow))
        discovery._SCAN_CACHE = None
        self.assertEqual(self._dump(discovery.scan_dir(self.root, recursive=False)),
                         self._dump(shallow))


if __name__ == "__main__":
    unittest.main()

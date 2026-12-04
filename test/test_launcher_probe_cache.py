# -*- coding: utf-8 -*-
"""**Node 启动器的 Python 探测缓存**（#11）。

探测实测约 107–187 ms/次（一次子进程拿版本号 + 依赖装没装），比快路径本身
还贵，而结果在两次调用之间几乎不变 ⇒ 缓存到临时目录。

这里锁的是缓存的**正确性边界**，不是"变快了"（计时断言在 CI 上必然 flaky）：
    - 命中缓存时**一次 spawn 都不做**（用假命令证明：命中就返回缓存内容，
      没命中就探测失败返回 null）；
    - 解释器换了（mtime/size 变）⇒ 作废；
    - TTL 过期 ⇒ 作废（依赖装没装会变）；
    - 缓存文件损坏 / 不可信 ⇒ 静默回落真探测，绝不崩；
    - 探测**失败**的结果不进缓存（PATH 修好、依赖装上后必须立刻恢复）；
    - `MATLAB_CLI_NO_PROBE_CACHE=1` 完全旁路。
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROBE_JS = os.path.join(REPO, "bin", "python-probe.js").replace("\\", "/")
BOGUS = "definitely-not-a-real-python-xyz"
MODS = ["mcp"]

DRIVER = """\
'use strict';
const fs = require('fs');
const mod = require(process.argv[2]);
const op = process.argv[3];
if (op === 'probe') {
  const req = JSON.parse(process.argv[4]);
  process.stdout.write(JSON.stringify(mod.probePython(req.argv, req.mods)));
} else {
  process.stdout.write(fs.readFileSync(process.argv[4], 'utf8'));
}
"""


@unittest.skipUnless(shutil.which("node"), "需要 node")
class TestProbeCache(unittest.TestCase):

    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="mc-probe-cache-")
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        self.driver = os.path.join(self.td, "driver.js")
        with open(self.driver, "w", encoding="utf-8") as f:
            f.write(DRIVER)
        # 让 node 的 os.tmpdir() 落到私有目录：既隔离用户真实缓存，
        # 也让缓存文件路径可预测（只会有一个 matlab-cli-probe-*.json）。
        self.env = dict(os.environ)
        for k in ("TEMP", "TMP", "TMPDIR"):
            self.env[k] = self.td
        self.env.pop("MATLAB_CLI_NO_PROBE_CACHE", None)

    # ---- 工具 ----
    def _node(self, *args, env=None):
        r = subprocess.run(
            [shutil.which("node"), self.driver, PROBE_JS] + list(args),
            capture_output=True, text=True, timeout=120,
            env=env or self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def _probe(self, argv, mods=MODS, env=None):
        out = self._node("probe", json.dumps({"argv": argv, "mods": mods}),
                         env=env)
        return json.loads(out) if out else None

    def _cache_path(self):
        hits = glob.glob(os.path.join(self.td, "matlab-cli-probe-*.json"))
        self.assertEqual(len(hits), 1, "应当只有一个缓存文件：%s" % hits)
        return hits[0]

    def _entries(self):
        """缓存条目；一个探测都没成功过时**根本没有缓存文件**（=空）。"""
        hits = glob.glob(os.path.join(self.td, "matlab-cli-probe-*.json"))
        if not hits:
            return {}
        return json.loads(self._node("read", hits[0])).get("entries") or {}

    def _read_cache(self):
        return json.loads(self._node("read", self._cache_path()))

    def _write_cache(self, data):
        with open(self._cache_path(), "w", encoding="utf-8") as f:
            json.dump(data, f)

    def _real_entry(self):
        """真探测一次 python，拿到 JS 自己写下的 exe/mtimeMs/size。"""
        info = self._probe(["python"], MODS)
        self.assertIsNotNone(info, "本机必须有可用的 python")
        entries = self._read_cache()["entries"]
        key = json.dumps([["python"], MODS], separators=(",", ":"))
        self.assertIn(key, entries)
        return entries[key]

    def _seed_bogus(self, **mutate):
        """按假命令的 key 造一条**新鲜**条目（复用真条目的 exe 身份）。"""
        entry = dict(self._real_entry())
        entry["info"] = {"v": [9, 9], "deps": {"mcp": False}}
        entry["at"] = 2 ** 62  # 远未过期
        # 假命令在 PATH 上解析不到 ⇒ 写缓存时 resolveCommand 也是 null。不对齐
        # 这一项，条目会被「argv[0] 现在解析到别处」的闸门判成失效（那是
        # test_path_resolution_change_invalidates 的用例，不是本组用例的前提）。
        entry["resolved"] = None
        entry.update(mutate)
        key = json.dumps([[BOGUS], MODS], separators=(",", ":"))
        self._write_cache({"entries": {key: entry}})

    # ---- 命中即不 spawn ----
    def test_cache_hit_does_not_spawn(self):
        self._seed_bogus()
        info = self._probe([BOGUS], MODS)
        self.assertIsNotNone(info, "命中缓存就不该去 spawn 假命令")
        self.assertEqual(info["v"], [9, 9])
        self.assertFalse(info["deps"]["mcp"])

    def test_expired_entry_is_reprobed(self):
        self._seed_bogus(at=0)
        self.assertIsNone(self._probe([BOGUS], MODS),
                          "TTL 过期必须重新探测（假命令探测不到 ⇒ null）")

    def test_changed_interpreter_invalidates(self):
        self._seed_bogus(mtimeMs=1.0)
        self.assertIsNone(self._probe([BOGUS], MODS),
                          "解释器 mtime 变了必须重新探测")

    def test_missing_interpreter_invalidates(self):
        self._seed_bogus(exe=os.path.join(self.td, "gone-python.exe"))
        self.assertIsNone(self._probe([BOGUS], MODS))

    def test_path_resolution_change_invalidates(self):
        """argv[0] 现在解析到别处（激活 venv / 改 PATH 顺序）⇒ 旧结论作废。

        缓存键只有 argv 的字面量，不核对解析结果就会拿**旧解释器**的版本与
        依赖结论去放行**新解释器**（版本门、依赖门都判错了对象）。
        """
        self._seed_bogus(resolved=os.path.join(self.td, "moved-python.exe"))
        self.assertIsNone(self._probe([BOGUS], MODS),
                          "PATH 解析结果与缓存不一致时必须重新探测")

    def test_probe_without_dependencies_is_not_cached(self):
        """依赖缺席的结果不进缓存：装好之后必须立刻能恢复，不能被 TTL 拖住。"""
        missing = "definitely-not-installed-xyz"
        info = self._probe(["python"], [missing])
        self.assertIsNotNone(info)
        self.assertFalse(info["deps"][missing])
        key = json.dumps([["python"], [missing]], separators=(",", ":"))
        self.assertNotIn(key, self._entries(),
                         "缺依赖的探测结果绝不能进缓存")

    def test_corrupt_cache_falls_back(self):
        self._seed_bogus()
        with open(self._cache_path(), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertIsNone(self._probe([BOGUS], MODS))

    def test_cache_can_be_disabled(self):
        self._seed_bogus()
        env = dict(self.env, MATLAB_CLI_NO_PROBE_CACHE="1")
        self.assertIsNone(self._probe([BOGUS], MODS, env=env))

    def test_failed_probe_is_not_cached(self):
        self.assertIsNone(self._probe([BOGUS], MODS))
        key = json.dumps([[BOGUS], MODS], separators=(",", ":"))
        self.assertNotIn(key, self._entries(),
                         "探测失败的结果绝不能进缓存")

    def test_successful_probe_is_cached_with_exe_identity(self):
        self._real_entry()
        entry = self._read_cache()["entries"][
            json.dumps([["python"], MODS], separators=(",", ":"))]
        self.assertTrue(os.path.isfile(entry["exe"]))
        self.assertGreater(entry["size"], 0)
        self.assertGreater(entry["mtimeMs"], 0)
        self.assertEqual(entry["info"]["v"][0], sys.version_info[0])

    def test_distinct_argv_do_not_share_an_entry(self):
        self._seed_bogus()
        # 同一条目不能被别的 argv/mods 命中（key 含 argv 与 mods）
        self.assertIsNone(self._probe([BOGUS], ["jsonschema"]))
        info = self._probe(["python"], MODS)
        self.assertIsNotNone(info)
        self.assertNotEqual(info["v"], [9, 9], "真命令必须真探测，不能吃假条目")

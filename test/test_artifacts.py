# -*- coding: utf-8 -*-
"""artifact 契约测试：role + sha256 集必须可判定。

artifact 由**能力函数自己在返回值里声明**（{role, path}），
CLI 负责补 sha256 与字节数。
假后端通过环境变量 `MATLAB_CLI_FAKE` 注入 artifact 声明
（不放进 --args —— 多余的 --args 键会被按签名拒收/忽略，不进函数）。
"""

import json
import os
import shutil
import tempfile
import unittest

from matlab_cli import core, envelope

from . import support


class ArtifactTestBase(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("MATLAB_CLI_FAKE")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop("MATLAB_CLI_FAKE", None)
        else:
            os.environ["MATLAB_CLI_FAKE"] = self._old

    def _spec(self, spec):
        os.environ["MATLAB_CLI_FAKE"] = json.dumps(spec)

    def _write(self, name, content):
        d = tempfile.mkdtemp(prefix="matlab-cli art ")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return d, p


class TestArtifacts(ArtifactTestBase):
    def _run(self, opts=None):
        options = {"backend": "fake", "cap_dir": support.CAP_DIR,
                   "args": json.dumps({"a": 1, "b": 2})}
        options.update(opts or {})
        return core.dispatch("run", ["add_numbers"], options)

    def test_artifact_is_collected_with_role_and_sha256(self):
        d, p = self._write("a.txt", "hello\n")
        self._spec({"artifacts": [{"role": "data", "path": p}]})
        payload, code = self._run()
        self.assertEqual(code, 0)
        arts = payload["output"]["artifacts"]
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0]["role"], "data")
        self.assertEqual(arts[0]["sha256"], support.sha256_of(p))
        self.assertEqual(arts[0]["path"], os.path.abspath(p))
        self.assertEqual(arts[0]["bytes"], 6)

    def test_artifact_relative_path_resolves_against_artifact_dir(self):
        d, p = self._write("b.txt", "x")
        self._spec({"artifacts": [{"role": "log", "path": "b.txt"}]})
        payload, code = self._run({"artifact_dir": d})
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["artifacts"][0]["path"],
                         os.path.abspath(p))

    def test_missing_artifact_is_a_decidable_error(self):
        self._spec({"artifacts": [{"role": "data",
                                    "path": "no_such_file.txt"}]})
        payload, code = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "ARTIFACT_MISSING")

    def test_unknown_role_is_warned_not_silent(self):
        d, p = self._write("c.txt", "x")
        self._spec({"artifacts": [{"role": "weird", "path": p}]})
        payload, code = self._run()
        self.assertEqual(code, 0)
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("ARTIFACT_ROLE_UNKNOWN", codes)
        self.assertEqual(payload["output"]["artifacts"][0]["role"], "weird")

    def test_artifacts_are_sorted_and_stable(self):
        d1, p1 = self._write("z.txt", "z")
        d2, p2 = self._write("a.txt", "a")
        self._spec({"artifacts": [{"role": "data", "path": p1},
                                  {"role": "data", "path": p2}]})
        payload, code = self._run()
        self.assertEqual(code, 0)
        arts = payload["output"]["artifacts"]
        self.assertEqual([a["path"] for a in arts],
                         sorted(a["path"] for a in arts))

    def test_verdict_carries_role_and_sha256_only(self):
        d, p = self._write("d.txt", "d")
        self._spec({"artifacts": [{"role": "data", "path": p}]})
        payload, code = self._run()
        v = envelope.verdict(payload, code)
        self.assertEqual(v["artifacts"],
                         [{"role": "data", "sha256": support.sha256_of(p)}])

    def test_no_artifacts_gives_empty_list(self):
        payload, code = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["artifacts"], [])


if __name__ == "__main__":
    unittest.main()

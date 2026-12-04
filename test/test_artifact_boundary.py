# -*- coding: utf-8 -*-
"""**注入面与产物边界**的锁定测试（#7 脚本路径转义 / #8 artifact 根目录约束）。

两条都是"能力/文件名能把 CLI 变成别的工具"的缺陷：

  #7 RunMat 驱动把脚本路径**直接拼进** ``run('...')`` 再 ``evalin``——路径里
     带一个单引号就能从字符串字面量里逃逸出去执行任意语句（MATLAB 侧的
     mc_script.m 一直用 ``strrep(..., '''', '''''')`` 转义，RunMat 侧漏了）。

  #8 ``collect_artifacts`` **完全不校验路径**：能力只要在返回值里写一个绝对
     路径或 ``../../..``，CLI 就去读并哈希本机任意文件，把"存在性 + 字节数
     + sha256"泄漏进信封 —— 只能调用能力的 Agent 借此就能探测宿主机文件。
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from matlab_cli import core, errors
from matlab_cli.backends.fake import FakeBackend
from matlab_cli.backends.runmat import RunMatBackend, _DRIVER_M

from . import support


# --------------------------------------------------------------------- #7

class TestRunMatScriptPathIsEscaped(unittest.TestCase):
    """脚本路径里的单引号必须写两遍，否则会逃逸出字符串字面量变成代码。"""

    def _params_for(self, path, kind="script"):
        be = RunMatBackend(cap_dir=None)
        seen = {}

        def fake_run(exe, td, timeout=None):
            with open(os.path.join(td, "params.json"), encoding="utf-8") as f:
                seen.update(json.load(f))
            return {"stdout": b"", "stderr": b"", "returncode": 0}

        with mock.patch.object(be, "_exe", return_value="runmat.exe"), \
                mock.patch.object(be, "_run", side_effect=fake_run), \
                mock.patch.object(RunMatBackend, "_read_out",
                                  staticmethod(lambda p: {"ok": True,
                                                          "value": None})):
            be.execute(kind, path)
        return seen

    def test_quote_in_path_cannot_escape_the_literal(self):
        evil = "a'); system('calc'); run('b.m"
        params = self._params_for(evil)
        lit = params["target_literal"]
        # 每一个单引号都被写成两个 ⇒ 拼出来的 run('...') 里不可能提前闭合
        self.assertNotIn("'", lit.replace("''", ""))
        self.assertEqual(lit, os.path.abspath(evil).replace("'", "''"))

    def test_plain_path_is_untouched(self):
        params = self._params_for(os.path.join("C:\\tmp", "plain.m"))
        self.assertEqual(params["target_literal"],
                         os.path.abspath(os.path.join("C:\\tmp", "plain.m")))

    def test_driver_reads_the_escaped_field_not_the_raw_target(self):
        """驱动源码层面锁死：绝不能再把未转义的 target 拼进 run(...)。"""
        self.assertIn("rmq_params.target_literal", _DRIVER_M)
        self.assertNotIn("rmq_q rmq_target rmq_q", _DRIVER_M)

    def test_run_and_exec_modes_do_not_carry_a_literal(self):
        for kind in ("run", "exec"):
            params = self._params_for("whatever", kind=kind)
            self.assertEqual(params.get("target_literal", ""), "",
                             "%s 模式不该带 target_literal" % kind)


# --------------------------------------------------------------------- #8

class ArtifactBoundaryTestBase(unittest.TestCase):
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

    def _run(self, opts=None):
        options = {"backend": "fake", "cap_dir": support.CAP_DIR,
                   "args": json.dumps({"a": 1, "b": 2})}
        options.update(opts or {})
        return core.dispatch("run", ["add_numbers"], options)

    def _outside_file(self, content="secret\n"):
        """.tmp/ 在仓库根下：既不是系统临时目录，也不是能力目录/工作目录。"""
        base = os.path.join(support.REPO_ROOT, ".tmp")
        os.makedirs(base, exist_ok=True)
        d = tempfile.mkdtemp(prefix="art-boundary-", dir=base)
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "outside.txt")
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return d, p


class TestArtifactRootConfinement(ArtifactBoundaryTestBase):

    def test_absolute_path_outside_roots_is_refused(self):
        _d, p = self._outside_file()
        self._spec({"artifacts": [{"role": "data", "path": p}]})
        payload, code = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "ARTIFACT_OUTSIDE_ROOT")
        self.assertNotIn("artifacts", payload.get("output") or {})

    def test_dotdot_escape_is_refused(self):
        d, _p = self._outside_file()
        self._spec({"artifacts": [{"role": "data",
                                   "path": os.path.join("..", "..", "..",
                                                        "etc", "passwd")}]})
        payload, code = self._run({"artifact_dir": d})
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "ARTIFACT_OUTSIDE_ROOT")

    def test_allow_outside_opt_in_still_works(self):
        _d, p = self._outside_file("hello\n")
        self._spec({"artifacts": [{"role": "data", "path": p}]})
        payload, code = self._run({"artifact_allow_outside": True})
        self.assertEqual(code, 0)
        arts = payload["output"]["artifacts"]
        self.assertEqual(arts[0]["sha256"], support.sha256_of(p))

    def test_inside_roots_is_still_collected(self):
        d = tempfile.mkdtemp(prefix="matlab-cli art ")
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "ok.txt")
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("hello\n")
        self._spec({"artifacts": [{"role": "data", "path": p}]})
        payload, code = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["artifacts"][0]["sha256"],
                         support.sha256_of(p))

    def test_error_detail_names_the_allowed_roots(self):
        _d, p = self._outside_file()
        self._spec({"artifacts": [{"role": "data", "path": p}]})
        payload, _code = self._run()
        detail = payload["error"]["detail"]
        self.assertTrue(detail.get("allowed_roots"))
        self.assertEqual(detail.get("declared_path"), p)

    def test_link_out_of_root_is_refused(self):
        """别名（符号链接 / junction）落在允许根内、目标在根外 ⇒ 一样算越界。

        比的是 realpath：否则一个指向根外目录的链接就能把文件的存在性/字节数/
        sha256 泄漏出去。没有符号链接权限的 Windows 用 junction（不需要权限），
        用例不再因为权限而跳过。
        """
        d, _p = self._outside_file()
        link_dir = tempfile.mkdtemp(prefix="matlab-cli art ")
        self.addCleanup(shutil.rmtree, link_dir, True)
        alias = os.path.join(link_dir, "alias")
        if not support.make_dir_alias(d, alias):
            self.skipTest("本机既建不了符号链接也建不了 junction")
        # 清理是 LIFO：别名先删，rmtree 才不会撞上它
        self.addCleanup(support.remove_dir_alias, alias)
        linked = os.path.join(alias, "outside.txt")
        self.assertTrue(os.path.isfile(linked), "别名没有指向目标目录")
        self._spec({"artifacts": [{"role": "data", "path": linked}]})
        payload, code = self._run()
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "ARTIFACT_OUTSIDE_ROOT")


class TestArtifactErrorCodeContract(unittest.TestCase):

    def test_code_is_registered_with_exit_1(self):
        self.assertIn("ARTIFACT_OUTSIDE_ROOT", errors.ERR_CODES)
        row = errors.ERR_CODES["ARTIFACT_OUTSIDE_ROOT"]
        self.assertEqual(row["exit"], 1)
        self.assertTrue(row["hint"])
        self.assertFalse(row["inherited_from_reference"])

    def test_code_is_documented_in_contract(self):
        with open(os.path.join(support.REPO_ROOT, "CONTRACT.md"),
                  encoding="utf-8") as f:
            self.assertIn("`ARTIFACT_OUTSIDE_ROOT`", f.read())

    def test_option_is_a_known_cli_flag(self):
        from matlab_cli import cli as cli_mod
        self.assertIn("artifact_allow_outside", cli_mod.BOOLEAN_OPTIONS)
        self.assertIn("artifact-allow-outside", core.GLOBAL_OPTIONS)
        self.assertIn("artifact_allow_outside", core.DEFAULT_OPTIONS)


class TestArtifactsFromEveryOutput(ArtifactBoundaryTestBase):
    """多返回值时**每个**返回值的 artifacts 都要收集。

    改前只扫第 1 个返回值 ⇒ 第 2..N 个里声明的产物**静默消失**（与 §1.5
    「绝不静默丢返回值」同一个坑：调用方以为拿全了，其实只拿到一部分）。
    """

    TWO_OUT = ("function [x, y] = two_art(a)\n"
               "x = a + 1;\ny = a * 100;\nend\n")

    class _Backend(FakeBackend):
        def __init__(self, *args, **kwargs):
            super(TestArtifactsFromEveryOutput._Backend, self).__init__(
                *args, **kwargs)
            self.first = {"n": 1}
            self.second = None

        def execute(self, kind, target, args=None, cwd=None, capture=False,
                    timeout=None, nargout=None):
            n = 1 if nargout is None else int(nargout)
            values = [self.first, self.second]
            return {"ok": True, "value": values[0], "values": values[:n],
                    "nargout": n, "console": "", "diagnostics": []}

    def _run_two_out(self, first, second, artifact_dir):
        cap_dir = support.write_cap_dir({"two_art.m": self.TWO_OUT})
        backend = self._Backend()
        backend.first = first
        backend.second = second
        real = core.make_backend
        core.make_backend = lambda *a, **k: backend
        self.addCleanup(setattr, core, "make_backend", real)
        opts = {"backend": "fake", "cap_dir": cap_dir,
                "args": json.dumps({"a": 1}), "artifact_dir": artifact_dir}
        return core.dispatch("run", ["two_art"], opts)

    def _artifact_dir(self):
        d = tempfile.mkdtemp(prefix="art-multi-")
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def _write(self, d, name="out.txt", content="payload\n"):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        return p

    def test_artifact_declared_in_the_second_output_is_collected(self):
        d = self._artifact_dir()
        p = self._write(d)
        payload, code = self._run_two_out(
            {"n": 1}, {"artifacts": [{"role": "data", "path": "out.txt"}]}, d)
        self.assertEqual(code, 0, payload.get("error"))
        arts = payload["output"]["artifacts"]
        self.assertEqual([a["role"] for a in arts], ["data"])
        self.assertEqual(arts[0]["path"], os.path.abspath(p))
        self.assertEqual(arts[0]["bytes"], len("payload\n"))

    def test_artifacts_of_all_outputs_are_merged_and_sorted(self):
        d = self._artifact_dir()
        self._write(d, "b.txt")
        self._write(d, "a.txt")
        payload, code = self._run_two_out(
            {"artifacts": [{"role": "log", "path": "b.txt"}]},
            {"artifacts": [{"role": "data", "path": "a.txt"}]}, d)
        self.assertEqual(code, 0, payload.get("error"))
        self.assertEqual([(a["role"], os.path.basename(a["path"]))
                          for a in payload["output"]["artifacts"]],
                         [("data", "a.txt"), ("log", "b.txt")])

    def test_same_role_and_path_in_two_outputs_is_reported_once(self):
        d = self._artifact_dir()
        self._write(d)
        item = {"artifacts": [{"role": "data", "path": "out.txt"}]}
        payload, code = self._run_two_out(item, dict(item), d)
        self.assertEqual(code, 0, payload.get("error"))
        self.assertEqual(len(payload["output"]["artifacts"]), 1)

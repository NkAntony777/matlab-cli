# -*- coding: utf-8 -*-
"""多返回值（nargout）契约的回归。

修复前驱动写死 ``out = feval(...)``（永远 nargout=1），于是：
  · 零输出函数**必然**报 ``MATLAB:TooManyOutputs``（驱动的问题甩锅给用户函数）；
  · 多输出函数的第 2..N 个返回值**静默消失**且 ok=true —— 调用方以为拿全了。

这里全部走 fake 后端 / 源码级断言，毫秒级、不启动 MATLAB；真机路径由
``test_real_matlab.py`` 的开关覆盖。
"""

import json
import os
import re
import unittest

from matlab_cli import core, daemon as daemon_mod
from matlab_cli.backends.daemon import DaemonBackend
from matlab_cli.backends.fake import FakeBackend
from matlab_cli.errors import CliError

from . import support


ZERO_OUT = "function no_out(a)\ndisp(a);\nend\n"
ONE_OUT = "function x = one_out(a)\nx = a + 1;\nend\n"
TWO_OUT = "function [x, y] = two_out(a)\nx = a + 1;\ny = a * 100;\nend\n"
VARARGOUT = "function varargout = vout(a)\nfor k = 1:nargout\nvarargout{k} = a * k;\nend\nend\n"


class _NargoutFake(FakeBackend):
    """按能力声明的 outputs 模拟驱动的 nargout 行为（含编码失败）。"""

    def __init__(self, *args, **kwargs):
        super(_NargoutFake, self).__init__(*args, **kwargs)
        self.bad_output_index = None

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        n = 1 if nargout is None else int(nargout)
        self.calls.append({"target": target, "nargout": n})
        if self.bad_output_index is not None:
            raise CliError(
                "OUTPUT_TYPE_UNSUPPORTED",
                "MATLAB 报错：第 %d 个返回值（共 %d 个）无法编码为 JSON"
                % (self.bad_output_index, n),
                path=target,
                detail={"exceptions": [], "identifier": "mc:unsupported",
                        "error_class": "output_type_unsupported",
                        "output_index": self.bad_output_index})
        return {"ok": True,
                "value": None if n == 0 else "v1",
                "values": ["v%d" % (k + 1) for k in range(n)],
                "nargout": n,
                "console": "", "diagnostics": []}


class _StaleDriverBackend(_NargoutFake):
    """模拟**旧驱动**：不认 nargout，永远只给第 1 个返回值，也不回显。"""

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        self.calls.append({"target": target, "nargout": nargout})
        return {"ok": True, "value": "v1", "console": "", "diagnostics": []}


def _dispatch(fn, cap_dir, backend="fake"):
    opts = {"backend": backend, "cap_dir": cap_dir,
            "args": json.dumps({"a": 5})}
    return core.dispatch("run", [fn], opts)


class TestNargoutDrivenByDeclaredOutputs(unittest.TestCase):
    def setUp(self):
        self.cap_dir = support.write_cap_dir({
            "no_out.m": ZERO_OUT, "one_out.m": ONE_OUT,
            "two_out.m": TWO_OUT, "vout.m": VARARGOUT,
        })

    def _with_backend(self, backend):
        real = core.make_backend
        core.make_backend = lambda *a, **k: backend
        self.addCleanup(setattr, core, "make_backend", real)

    def test_zero_output_function_no_longer_fails(self):
        backend = _NargoutFake()
        self._with_backend(backend)
        payload, code = _dispatch("no_out", self.cap_dir)
        self.assertEqual(code, 0, payload.get("error"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"]["nargout"], 0)
        self.assertIsNone(payload["output"]["value"])
        self.assertEqual(payload["output"]["values"], [])
        self.assertEqual(backend.calls, [{"target": "no_out", "nargout": 0}])

    def test_multi_output_returns_every_value(self):
        backend = _NargoutFake()
        self._with_backend(backend)
        payload, code = _dispatch("two_out", self.cap_dir)
        self.assertEqual(code, 0, payload.get("error"))
        self.assertEqual(payload["output"]["nargout"], 2)
        # value 仍是第 1 个（不破坏既有消费方），values 带全部
        self.assertEqual(payload["output"]["value"], "v1")
        self.assertEqual(payload["output"]["values"], ["v1", "v2"])
        self.assertEqual(backend.calls, [{"target": "two_out", "nargout": 2}])

    def test_single_output_omits_values_to_avoid_doubling_payload(self):
        backend = _NargoutFake()
        self._with_backend(backend)
        payload, code = _dispatch("one_out", self.cap_dir)
        self.assertEqual(code, 0, payload.get("error"))
        self.assertEqual(payload["output"]["nargout"], 1)
        self.assertEqual(payload["output"]["value"], "v1")
        # 单返回值能力不带 values（与 value 重复，只会白翻倍回包体积）
        self.assertNotIn("values", payload["output"])

    def test_varargout_warns_instead_of_pretending(self):
        backend = _NargoutFake()
        self._with_backend(backend)
        payload, code = _dispatch("vout", self.cap_dir)
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["nargout"], 1)
        codes = [w["code"] for w in payload["warnings"]]
        self.assertIn("VARARGOUT_NARGOUT_ASSUMED", codes)

    def test_encode_failure_names_the_output_index(self):
        backend = _NargoutFake()
        backend.bad_output_index = 2
        self._with_backend(backend)
        payload, code = _dispatch("two_out", self.cap_dir)
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "OUTPUT_TYPE_UNSUPPORTED")
        self.assertEqual(payload["error"]["detail"]["output_index"], 2)

    def test_stale_driver_is_rejected_not_silently_accepted(self):
        """旧驱动只会给第 1 个返回值 ⇒ 必须显式报错，不能当成功交出去。"""
        self._with_backend(_StaleDriverBackend())
        payload, code = _dispatch("two_out", self.cap_dir)
        self.assertEqual(code, 4)
        self.assertEqual(payload["error"]["code"], "BACKEND_UNAVAILABLE")
        self.assertEqual(payload["error"]["detail"]["requested_nargout"], 2)
        self.assertIsNone(payload["error"]["detail"]["reported_nargout"])

    def test_stale_driver_does_not_trip_single_output_calls(self):
        """nargout=1 时旧驱动完全兼容 ⇒ 不该误报（向后兼容）。"""
        self._with_backend(_StaleDriverBackend())
        payload, code = _dispatch("vout", self.cap_dir)
        self.assertEqual(code, 0, payload.get("error"))


class TestWantedNargout(unittest.TestCase):
    def test_counts_declared_outputs(self):
        fn = {"kind": "function"}
        self.assertEqual(core._wanted_nargout(dict(fn, outputs=[])), (0, []))
        self.assertEqual(core._wanted_nargout(dict(fn, outputs=["x"])), (1, []))
        self.assertEqual(
            core._wanted_nargout(dict(fn, outputs=["x", "y", "z"])), (3, []))

    def test_package_function_is_authoritative_too(self):
        self.assertEqual(
            core._wanted_nargout({"kind": "package_function", "outputs": []}),
            (0, []))

    def test_unknown_signature_count_falls_back_to_one(self):
        """outputs 缺失 / 非函数条目 ⇒ "未知"，绝不能当成"零输出"（会静默丢值）。"""
        for cap in ({}, {"outputs": None}, {"outputs": []},
                    {"kind": "script", "outputs": []},
                    {"kind": "method", "outputs": []},
                    {"kind": "unknown", "outputs": []}):
            self.assertEqual(core._wanted_nargout(cap), (1, []), cap)

    def test_varargout_falls_back_to_one_with_warning(self):
        n, warnings = core._wanted_nargout(
            {"id": "f", "kind": "function", "outputs": ["varargout"]})
        self.assertEqual(n, 1)
        self.assertEqual([w["code"] for w in warnings],
                         ["VARARGOUT_NARGOUT_ASSUMED"])


class TestBackendsThreadNargout(unittest.TestCase):
    """nargout 必须一路透传到驱动；任何一环丢掉都会静默退回"只给第 1 个"。"""

    def test_engine_passes_nargout_to_mc_run(self):
        src = _read("matlab_cli", "backends", "engine.py")
        self.assertIn('self._feval("mc_run", target, args_file, out_file, cwd or "",',
                      src)
        self.assertIn("1 if nargout is None else int(nargout),", src)

    def test_batch_passes_nargout_to_mc_run(self):
        src = _read("matlab_cli", "backends", "batch.py")
        self.assertIn('mc_run(\'%s\',\'%s\',\'%s\',\'%s\',%d,%d)', src)
        self.assertIn("1 if nargout is None else int(nargout)", src)

    def test_runmat_driver_branches_on_nargout(self):
        src = _read("matlab_cli", "backends", "runmat.py")
        self.assertIn("rmq_nout = rmq_params.nargout;", src)
        # RunMat 不支持展开式左值，多返回值必须按固定元数分支
        self.assertNotIn("[rmq_outs{:}]", src)

    def test_daemon_server_forwards_nargout(self):
        src = _read("matlab_cli", "daemon.py")
        self.assertEqual(src.count("nargout=req.get(\"nargout\")"), 1)
        self.assertEqual(src.count("nargout=call.get(\"nargout\")"), 1)

    def test_daemon_socket_round_trip_carries_nargout(self):
        class Rec(object):
            name = "engine"
            attached = True

            def __init__(self):
                self.calls = []

            def ensure_path(self, cap_dir=None):
                pass

            def execute(self, kind, target, args=None, cwd=None, capture=False,
                        timeout=None, nargout=None):
                self.calls.append((target, nargout))
                return {"ok": True, "value": 1, "values": [1, 2],
                        "nargout": nargout, "console": "", "diagnostics": []}

        rec = Rec()
        srv = daemon_mod.RequestServer(rec, host="127.0.0.1", port=0)
        host, port = srv.start()
        client = DaemonBackend(
            endpoint={"host": host, "port": port, "session": "X"},
            queue_timeout=5.0)
        try:
            out = client.execute("run", "two_out", {"a": 5}, nargout=2)
            self.assertEqual(out["nargout"], 2)
            results = client.execute_batch([
                {"op": "run", "target": "two_out", "args": {"a": 5},
                 "nargout": 2},
                {"op": "run", "target": "no_out", "args": {"a": 5},
                 "nargout": 0},
            ])
            self.assertEqual([r["result"]["nargout"] for r in results], [2, 0])
            self.assertEqual(rec.calls,
                             [("two_out", 2), ("two_out", 2), ("no_out", 0)])
        finally:
            srv.stop()


class TestMcRunSourceContract(unittest.TestCase):
    """驱动源码级守门：防止有人把 nargout 又写死回 1。"""

    def setUp(self):
        self.src = _read("matlab_cli", "matlab", "mc_run.m")

    def test_nout_parameter_exists(self):
        self.assertIn("function mc_run(fnName, argsFile, outFile, cwd, capture, nOut)",
                      self.src)
        self.assertIn("if nargin < 6, nOut = 1; end", self.src)

    def test_zero_output_path_does_not_request_a_value(self):
        self.assertIn("consoleOut = evalc('feval(fnName, vals{:});');", self.src)

    def test_multi_output_path_collects_every_value(self):
        self.assertIn("[outs{:}] = feval(fnName, vals{:});", self.src)

    def test_encode_failure_is_never_swallowed(self):
        self.assertIn("mc_rethrow_output_encode(encErr, k, nOut);", self.src)
        self.assertIn("failedOutput = k;", self.src)

    def test_result_echoes_nargout(self):
        self.assertIn("res.nargout = nOut;", self.src)
        self.assertIn("res.values = values;", self.src)

    def test_output_index_reaches_the_error_payload(self):
        self.assertIn("mc_error_payload(err, extra)", self.src)
        payload_src = _read("matlab_cli", "matlab", "mc_error_payload.m")
        self.assertIn("function p = mc_error_payload(err, extra)", payload_src)

    def test_no_hardcoded_single_output_remains(self):
        # `out = feval` 只允许出现在 nOut == 1 分支；多输出分支必须走 outs{:}
        code = "\n".join(l for l in self.src.splitlines()
                         if not l.lstrip().startswith("%"))
        self.assertEqual(len(re.findall(r"\bout\s*=\s*feval\(", code)), 1)
        self.assertEqual(
            len(re.findall(r"\[outs\{:\}\]\s*=\s*feval\(", code)), 1)


def _read(*parts):
    with open(os.path.join(support.REPO_ROOT, *parts), "r",
              encoding="utf-8") as f:
        return f.read()


if __name__ == "__main__":
    unittest.main()

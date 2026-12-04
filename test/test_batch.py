# -*- coding: utf-8 -*-
"""批量 run 的契约级回归：只用 fake backend / 本地 daemon，不启动 MATLAB。"""

import asyncio
import json
import os
import time
import unittest
from unittest import mock

from matlab_cli import cli, core, daemon as daemon_mod, errors, mcp_server
from matlab_cli.backends.daemon import DaemonBackend
from matlab_cli.backends.fake import FakeBackend
from matlab_cli.envelope import ok_envelope
from matlab_cli.errors import CliError

from . import support


class _BatchFakeBackend(FakeBackend):
    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        if isinstance(args, dict) and args.get("a") == 13:
            self.calls.append({"kind": kind, "target": target, "args": args,
                               "cwd": cwd, "capture": capture,
                               "timeout": timeout, "cap_dir": self.cap_dir})
            raise CliError("RUNTIME_ERROR", "fake runtime boom", path=target,
                           detail={"exceptions": [{
                               "identifier": "MATLAB:fakeRuntime",
                               "message": "fake runtime boom", "stack": []}]})
        out = super(_BatchFakeBackend, self).execute(
            kind, target, args, cwd=cwd, capture=capture, timeout=timeout,
            nargout=nargout)
        self.calls[-1]["capture"] = capture
        self.calls[-1]["cap_dir"] = self.cap_dir
        return out


class _ServerBackend(object):
    name = "engine"
    attached = True

    def __init__(self):
        self.cap_dir = "original-cap-dir"
        self.calls = []
        self.ensured = []

    def ensure_path(self, cap_dir=None):
        self.ensured.append(cap_dir)

    def execute(self, kind, target, args=None, cwd=None, capture=False,
                timeout=None, nargout=None):
        self.calls.append({"kind": kind, "target": target, "args": args,
                           "cwd": cwd, "capture": capture,
                           "timeout": timeout, "cap_dir": self.cap_dir,
                           "nargout": nargout})
        if isinstance(args, dict) and args.get("a") == 13:
            raise CliError("RUNTIME_ERROR", "daemon fake boom", path=target,
                           detail={"exceptions": [{
                               "identifier": "MATLAB:daemonFake",
                               "message": "daemon fake boom", "stack": []}]})
        return {"ok": True, "value": {"echo": args, "kind": kind,
                                      "target": target},
                "values": [{"echo": args, "kind": kind, "target": target}],
                "nargout": 1 if nargout is None else nargout,
                "console": "", "diagnostics": []}


class _CountingLock(object):
    def __init__(self):
        self.entries = 0
        self.exits = 0

    def __enter__(self):
        self.entries += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exits += 1
        return False


class TestBatchCore(unittest.TestCase):
    def _dispatch(self, items, positionals=None, backend=None, **extra):
        backend = backend or _BatchFakeBackend()
        opts = {"backend": "fake", "cap_dir": support.CAP_DIR,
                "batch": json.dumps(items, ensure_ascii=False)}
        opts.update(extra)
        with mock.patch.object(core, "make_backend", lambda *a, **kw: backend):
            payload, code = core.dispatch("run", positionals or [], opts)
        return payload, code, backend

    def test_single_envelope_and_success_shape_matches_single_run(self):
        payload, code, _backend = self._dispatch([
            {"name": "add_numbers", "args": {"a": 1, "b": 2}},
            {"fn": "add_numbers", "args": {"a": 3, "b": 4}},
        ])
        self.assertEqual(code, 0)
        self.assertEqual(payload["type"], "batch")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["output"]["summary"],
                         {"total": 2, "succeeded": 2, "failed": 0})
        required = {"index", "ok", "code", "exit_code", "schema_version",
                    "type", "provider", "input", "output", "warnings",
                    "error", "provenance"}
        for index, result in enumerate(payload["output"]["results"]):
            self.assertEqual(set(result), required)
            self.assertEqual(result["index"], index)
            self.assertTrue(result["ok"])
            self.assertIsNone(result["code"])
            self.assertEqual(result["exit_code"], 0)
            self.assertIsNone(result["error"])
        single, single_code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": support.CAP_DIR,
             "args": '{"a": 1, "b": 2}'})
        self.assertEqual(single_code, 0)
        first = payload["output"]["results"][0]
        self.assertEqual(first["type"], single["type"])
        self.assertEqual(first["input"], single["input"])
        self.assertEqual(first["output"], single["output"])
        self.assertEqual(first["warnings"], single["warnings"])

    def test_error_isolation_order_and_overall_exit_is_max(self):
        payload, code, backend = self._dispatch([
            {"name": "add_numbers", "args": {"a": 1, "b": 2}},
            {"name": "add_numbers", "args": {"a": 13, "b": 2}},
            {"name": "add_numbers", "args": {"a": 2}},
            {"name": "add_numbers", "args": {"a": 3, "b": 4}},
        ])
        results = payload["output"]["results"]
        self.assertEqual([r["index"] for r in results], [0, 1, 2, 3])
        self.assertEqual([r["code"] for r in results],
                         [None, "RUNTIME_ERROR", "INPUT_MISSING_FIELD", None])
        self.assertEqual([r["exit_code"] for r in results], [0, 1, 3, 0])
        self.assertEqual(code, 3)
        self.assertFalse(payload["ok"])
        # §2.2：顶层 error 必须是**产出 max 退出码的那一项**（退 3 的缺参项），
        # 否则会出现"退 3 但 error 是退 1 的 RUNTIME_ERROR"。各项自己的错误
        # 仍在 output.results[] 里，一个都不丢。
        self.assertEqual(payload["error"]["code"], "INPUT_MISSING_FIELD")
        self.assertEqual(errors.exit_code_for(payload["error"]["code"]), code)
        self.assertEqual(results[1]["error"]["code"], "RUNTIME_ERROR")
        self.assertEqual(payload["output"]["summary"],
                         {"total": 4, "succeeded": 2, "failed": 2})
        self.assertEqual([c["args"]["a"] for c in backend.calls], [1, 13, 3])
        self.assertEqual(results[1]["error"]["detail"]["exceptions"][0]["identifier"],
                         "MATLAB:fakeRuntime")

    def test_auto_batch_cold_start_resolves_daemon_before_backend(self):
        backend = _BatchFakeBackend()
        backend.name = "daemon"
        names = []

        def make_backend(name, **kwargs):
            names.append(name)
            return backend

        opts = {"backend": "auto", "cap_dir": support.CAP_DIR,
                "batch": json.dumps([
                    {"name": "add_numbers", "args": {"a": 1, "b": 2}}])}
        endpoint = {"host": "127.0.0.1", "port": 1, "session": "MATLAB_test"}
        with mock.patch.object(core.Ctx, "_resolve_daemon_endpoint",
                               return_value=endpoint) as resolve, \
                mock.patch.object(core.session_mod, "any_daemon_endpoint",
                                  return_value=endpoint), \
                mock.patch.object(core, "make_backend", side_effect=make_backend):
            payload, code = core.dispatch("run", [], opts)
        self.assertEqual(code, 0, payload)
        resolve.assert_called_once_with()
        self.assertEqual(names, ["daemon"])
        self.assertEqual(payload["provenance"]["batch_transport"], "sequential")
        self.assertIn("BATCH_SEQUENTIAL_FALLBACK",
                      [w["code"] for w in payload["warnings"]])

    def test_pairwise_batch_conflicts_have_code_and_hint(self):
        values = {"batch": "[]", "batch_file": "unused.json",
                  "expr": "1+1", "args": "{}", "args_file": "unused-args.json"}
        keys = list(values)
        for i, left in enumerate(keys):
            for right in keys[i + 1:]:
                if "batch" not in (left, right) and "batch_file" not in (left, right):
                    continue
                with self.subTest(left=left, right=right):
                    opts = {"backend": "fake", "cap_dir": support.CAP_DIR,
                            left: values[left], right: values[right]}
                    payload, code = core.dispatch("run", [], opts)
                    self.assertEqual(code, 2)
                    self.assertEqual(payload["type"], "batch")
                    self.assertEqual(payload["error"]["code"],
                                     "USAGE_CONFLICTING_ARGUMENTS")
                    self.assertTrue(payload["error"]["hint"])
                    self.assertEqual(payload["output"]["results"][0]["code"],
                                     "USAGE_CONFLICTING_ARGUMENTS")

    def test_batch_file_accepts_utf8_bom(self):
        cap_dir = support.write_cap_dir({"batch.json": ""})
        path = os.path.join(cap_dir, "batch.json")
        raw = json.dumps([{"name": "add_numbers", "args": {"a": 5, "b": 6}}])
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + raw.encode("utf-8"))
        payload, code, _backend = self._dispatch(
            [], backend=_BatchFakeBackend(), batch=None, batch_file=path)
        self.assertEqual(code, 0)
        self.assertEqual(payload["output"]["results"][0]["output"]["value"]["echo"],
                         {"a": 5, "b": 6})

    def test_missing_name_is_isolated_without_positional(self):
        payload, code, backend = self._dispatch([
            {"args": {"a": 1, "b": 2}},
            {"name": "add_numbers", "args": {"a": 3, "b": 4}},
        ])
        results = payload["output"]["results"]
        self.assertEqual(results[0]["code"], "USAGE_MISSING_ARGUMENT")
        self.assertEqual(results[0]["exit_code"], 2)
        self.assertTrue(results[0]["error"]["hint"])
        self.assertIsNone(results[1]["code"])
        self.assertEqual(code, 2)
        self.assertEqual(len(backend.calls), 1)

    def test_positional_default_name_and_target_alias(self):
        payload, code, backend = self._dispatch([
            {"args": {"a": 1, "b": 2}},
            {"args": {"a": 3, "b": 4}},
        ], positionals=["add_numbers"])
        self.assertEqual(code, 0)
        self.assertEqual([r["type"] for r in payload["output"]["results"]],
                         ["add_numbers", "add_numbers"])
        self.assertEqual([c["args"]["a"] for c in backend.calls], [1, 3])
        payload2, code2, _backend2 = self._dispatch([
            {"target": "add_numbers", "args": {"a": 7, "b": 8}},
        ])
        self.assertEqual(code2, 0)
        self.assertEqual(payload2["output"]["results"][0]["type"], "add_numbers")

    def test_per_item_cwd_and_capture_are_forwarded(self):
        payload, code, backend = self._dispatch([
            {"name": "add_numbers", "args": {"a": 1, "b": 2},
             "cwd": support.CAP_DIR, "capture": True,
             "keep_workspace": True},
            {"name": "add_numbers", "args": {"a": 3, "b": 4}},
        ])
        self.assertEqual(code, 0)
        self.assertEqual(backend.calls[0]["cwd"], support.CAP_DIR)
        self.assertTrue(backend.calls[0]["capture"])
        self.assertFalse(backend.calls[1]["capture"])
        self.assertEqual(payload["output"]["results"][0]["output"]["workspace_cleared"],
                         False)

    def test_invalid_batch_json_is_one_failed_result(self):
        payload, code = core.dispatch(
            "run", [], {"backend": "fake", "cap_dir": support.CAP_DIR,
                        "batch": "{bad"})
        self.assertEqual(code, 3)
        self.assertEqual(payload["type"], "batch")
        self.assertEqual(payload["output"]["summary"],
                         {"total": 1, "succeeded": 0, "failed": 1})
        self.assertEqual(payload["output"]["results"][0]["code"],
                         "INPUT_INVALID_JSON")

    def test_cli_parses_batch_options(self):
        positionals, opts = cli.parse_args(
            ["run", "add_numbers", "--batch", "[]", "--batch-file", "x.json"])
        self.assertEqual(positionals, ["run", "add_numbers"])
        self.assertEqual(opts["batch"], "[]")
        self.assertEqual(opts["batch_file"], "x.json")


class TestBatchDaemonProtocol(unittest.TestCase):
    def _serve(self, backend):
        server = daemon_mod.RequestServer(backend, host="127.0.0.1", port=0)
        host, port = server.start()
        self.addCleanup(server.stop)
        return server, {"host": host, "port": port, "session": "MATLAB_batch_fake"}

    def _dispatch_daemon(self, items, client, endpoint, **extra):
        opts = {"backend": "daemon", "cap_dir": support.CAP_DIR,
                "batch": json.dumps(items)}
        opts.update(extra)
        with mock.patch.object(core.Ctx, "_resolve_daemon_endpoint",
                               return_value=endpoint), \
                mock.patch.object(core, "make_backend",
                                  lambda *a, **kw: client):
            return core.dispatch("run", [], opts)

    def test_daemon_batch_one_execute_batch_one_lock_and_order(self):
        server_backend = _ServerBackend()
        server, endpoint = self._serve(server_backend)
        lock = _CountingLock()
        server._lock = lock
        client = DaemonBackend(endpoint=endpoint, queue_timeout=10.0)
        with mock.patch.object(client, "execute_batch",
                               wraps=client.execute_batch) as execute_batch:
            payload, code = self._dispatch_daemon([
                {"name": "add_numbers", "args": {"a": 1, "b": 2}},
                {"name": "add_numbers", "args": {"a": 3, "b": 4}},
            ], client, endpoint)
        self.assertEqual(code, 0)
        self.assertEqual(execute_batch.call_count, 1)
        self.assertEqual(lock.entries, 1)
        # 响应是在 with self._lock 内发送的：客户端收到时，服务端线程可能
        # 还没执行 __exit__。等它真正退出，避免 Windows 调度下的竞态假红。
        deadline = time.time() + 5
        while lock.exits != 1 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(lock.exits, 1)
        self.assertEqual(payload["provenance"]["batch_transport"], "daemon-batch")
        self.assertEqual([r["output"]["value"]["echo"]["a"]
                          for r in payload["output"]["results"]], [1, 3])
        self.assertEqual([c["args"]["a"] for c in server_backend.calls], [1, 3])

    def test_daemon_capture_clear_stays_inside_batch_and_cap_dir_restores(self):
        server_backend = _ServerBackend()
        server, endpoint = self._serve(server_backend)
        lock = _CountingLock()
        server._lock = lock
        client = DaemonBackend(endpoint=endpoint, queue_timeout=10.0)
        payload, code = self._dispatch_daemon([
            {"name": "add_numbers", "args": {"a": 1, "b": 2}, "capture": True},
            {"name": "add_numbers", "args": {"a": 3, "b": 4}, "capture": True,
             "keep_workspace": True},
        ], client, endpoint)
        self.assertEqual(code, 0)
        self.assertEqual(lock.entries, 1)
        self.assertEqual([c["kind"] for c in server_backend.calls],
                         ["exec", "run", "run"])
        self.assertEqual([r["output"]["workspace_cleared"]
                          for r in payload["output"]["results"]], [True, False])
        self.assertEqual(server_backend.cap_dir, "original-cap-dir")
        self.assertTrue(all(c["cap_dir"] == support.CAP_DIR
                            for c in server_backend.calls))

    def test_daemon_item_error_is_isolated(self):
        server_backend = _ServerBackend()
        _server, endpoint = self._serve(server_backend)
        client = DaemonBackend(endpoint=endpoint, queue_timeout=10.0)
        payload, code = self._dispatch_daemon([
            {"name": "add_numbers", "args": {"a": 13, "b": 2}},
            {"name": "add_numbers", "args": {"a": 2, "b": 3}},
        ], client, endpoint)
        results = payload["output"]["results"]
        self.assertEqual(code, 1)
        self.assertEqual([r["code"] for r in results],
                         ["RUNTIME_ERROR", None])
        self.assertEqual(payload["provenance"]["batch_transport"], "daemon-batch")
        self.assertEqual(len(server_backend.calls), 2)

    def test_daemon_without_execute_batch_falls_back_to_sequential(self):
        class NoBatchDaemon(_BatchFakeBackend):
            name = "daemon"
            attached = True

        backend = NoBatchDaemon(cap_dir=support.CAP_DIR)
        payload, code = self._dispatch_daemon([
            {"name": "add_numbers", "args": {"a": 1, "b": 2}},
            {"name": "add_numbers", "args": {"a": 3, "b": 4}},
        ], backend, {"host": "127.0.0.1", "port": 1})
        self.assertEqual(code, 0)
        self.assertEqual(payload["provenance"]["batch_transport"], "sequential")
        self.assertEqual(len(backend.calls), 2)
        self.assertIn("BATCH_SEQUENTIAL_FALLBACK",
                      [w["code"] for w in payload["warnings"]])

    def test_daemon_preflight_error_falls_back_to_sequential(self):
        class FailingBatchDaemon(_BatchFakeBackend):
            name = "daemon"
            attached = True

            def execute_batch(self, calls):
                err = CliError("BACKEND_UNAVAILABLE", "not sent")
                err.batch_retry_safe = True
                raise err

        backend = FailingBatchDaemon(cap_dir=support.CAP_DIR)
        payload, code = self._dispatch_daemon([
            {"name": "add_numbers", "args": {"a": 1, "b": 2}},
        ], backend, {"host": "127.0.0.1", "port": 1})
        self.assertEqual(code, 0)
        self.assertEqual(payload["provenance"]["batch_transport"], "sequential")
        self.assertEqual(len(backend.calls), 1)
        self.assertIn("BATCH_SEQUENTIAL_FALLBACK",
                      [w["code"] for w in payload["warnings"]])

    def test_daemon_lost_response_never_replays_executed_batch(self):
        server_backend = _ServerBackend()
        _server, endpoint = self._serve(server_backend)
        client = DaemonBackend(endpoint=endpoint, queue_timeout=10.0)
        real_execute = client.execute_batch

        def response_lost(calls):
            real_execute(calls)  # 服务端已执行，随后模拟响应丢失
            raise CliError("BACKEND_UNAVAILABLE", "response lost")

        with mock.patch.object(client, "execute_batch", side_effect=response_lost):
            payload, code = self._dispatch_daemon([
                {"name": "add_numbers", "args": {"a": 1, "b": 2}},
                {"name": "add_numbers", "args": {"a": 3, "b": 4}},
            ], client, endpoint)
        self.assertEqual(code, 4)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["provenance"]["batch_transport"], "daemon-batch")
        self.assertEqual([r["code"] for r in payload["output"]["results"]],
                         ["BACKEND_UNAVAILABLE", "BACKEND_UNAVAILABLE"])
        self.assertTrue(all("未自动重放" in r["error"]["message"]
                            for r in payload["output"]["results"]))
        self.assertEqual([c["args"]["a"] for c in server_backend.calls], [1, 3])

    def test_malformed_daemon_response_is_unavailable_not_internal(self):
        client = DaemonBackend(endpoint={"host": "127.0.0.1", "port": 1,
                                         "session": "MATLAB_bad"})
        sock = mock.Mock()
        sock.recv.return_value = b"{}\n"
        with mock.patch("matlab_cli.backends.daemon.socket.create_connection",
                        return_value=sock):
            with self.assertRaises(CliError) as caught:
                client.execute_batch([{"op": "run", "target": "add_numbers"}])
        self.assertEqual(caught.exception.code, "BACKEND_UNAVAILABLE")
        self.assertFalse(getattr(caught.exception, "batch_retry_safe", False))
        sock.sendall.assert_called_once()

    def test_batch_file_decode_error_stays_in_batch_envelope(self):
        root = support.write_cap_dir({"bad.json": ""})
        path = os.path.join(root, "bad.json")
        with open(path, "wb") as f:
            f.write(b"\xff\xfe")
        backend = _BatchFakeBackend()
        with mock.patch.object(core, "make_backend", lambda *a, **kw: backend):
            payload, code = core.dispatch(
                "run", [], {"backend": "fake", "cap_dir": support.CAP_DIR,
                            "batch_file": path})
        self.assertEqual(code, 3)
        self.assertEqual(payload["type"], "batch")
        self.assertEqual(payload["output"]["results"][0]["code"],
                         "INPUT_INVALID_JSON")


class TestBatchSchemaAndMcp(unittest.TestCase):
    def test_batch_success_and_failure_validate(self):
        import jsonschema
        with open(os.path.join(support.REPO_ROOT, "schemas",
                               "envelope.schema.json"), "r", encoding="utf-8") as f:
            schema = json.load(f)
        validator_cls = jsonschema.validators.validator_for(schema)
        validator_cls.check_schema(schema)
        validator = validator_cls(schema)
        backend = _BatchFakeBackend()
        with mock.patch.object(core, "make_backend", lambda *a, **kw: backend):
            for items in (
                    [{"name": "add_numbers", "args": {"a": 1, "b": 2}}],
                    [{"name": "add_numbers", "args": {"a": 13, "b": 2}}]):
                payload, _code = core.dispatch(
                    "run", [], {"backend": "fake", "cap_dir": support.CAP_DIR,
                                "batch": json.dumps(items)})
                errors_found = list(validator.iter_errors(payload))
                self.assertEqual(errors_found, [],
                                 [e.message for e in errors_found])

    def test_mcp_batch_file_reaches_dispatch(self):
        calls = []

        def fake_dispatch(command, positionals=None, options=None):
            calls.append({"command": command,
                          "positionals": list(positionals or []),
                          "options": dict(options or {})})
            return ok_envelope(
                type_="batch", provider="matlab-cli",
                output={"results": [], "summary": {
                    "total": 0, "succeeded": 0, "failed": 0}},
                provenance={"batch_transport": "sequential"}), 0

        with mock.patch.object(mcp_server, "dispatch", side_effect=fake_dispatch):
            server = mcp_server.build_server()
            asyncio.run(server.call_tool("matlab_run", {
                "batch_file": "calls.json", "backend": "fake"}))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["options"]["batch_file"], "calls.json")
        self.assertNotIn("args", calls[0]["options"])

    def test_mcp_explicit_empty_batch_is_not_single_call(self):
        server = mcp_server.build_server()
        result = asyncio.run(server.call_tool("matlab_run", {
            "fn": "unsupported_output", "batch": "", "backend": "fake"}))
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["type"], "batch")
        self.assertEqual(payload["output"]["results"][0]["code"], "INPUT_EMPTY")

    def test_mcp_explicit_args_conflicts_with_batch(self):
        server = mcp_server.build_server()
        result = asyncio.run(server.call_tool("matlab_run", {
            "fn": "add_numbers", "args": "{}", "backend": "fake",
            "batch": json.dumps([
                {"name": "add_numbers", "args": {"a": 1, "b": 2}}])}))
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["output"]["results"][0]["code"],
                         "USAGE_CONFLICTING_ARGUMENTS")

    def test_batch_semantic_invariants(self):
        import copy
        backend = _BatchFakeBackend()
        items = [{"name": "add_numbers", "args": {"a": 13, "b": 2}},
                 {"name": "add_numbers", "args": {"a": 1, "b": 2}}]
        with mock.patch.object(core, "make_backend", lambda *a, **kw: backend):
            payload, code = core.dispatch(
                "run", [], {"backend": "fake", "cap_dir": support.CAP_DIR,
                            "batch": json.dumps(items)})
        results = payload["output"]["results"]
        self.assertEqual(code, 1)
        for result in results:
            self.assertEqual(result["code"],
                             (result["error"] or {}).get("code"))
        self.assertEqual(payload["output"]["summary"],
                         {"total": 2, "succeeded": 1, "failed": 1})
        self.assertEqual(payload["error"], results[0]["error"])
        # schema 能表达的组合约束：整体 ok=true 不得包含失败项。
        import jsonschema
        with open(os.path.join(support.REPO_ROOT, "schemas",
                               "envelope.schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        validator = jsonschema.validators.validator_for(schema)(schema)
        contradictory = copy.deepcopy(payload)
        contradictory["ok"] = True
        contradictory["error"] = None
        contradictory["output"]["summary"] = {
            "total": 2, "succeeded": 2, "failed": 0}
        self.assertTrue(list(validator.iter_errors(contradictory)))

    def test_mcp_schema_and_fake_batch_end_to_end(self):
        server = mcp_server.build_server()
        tools = asyncio.run(server.list_tools())
        run_tool = next(t for t in tools if t.name == "matlab_run")
        self.assertIn("batch", run_tool.input_schema["properties"])
        self.assertIn("batch_file", run_tool.input_schema["properties"])
        result = asyncio.run(server.call_tool("matlab_run", {
            "backend": "fake", "cap_dir": support.CAP_DIR,
            "batch": json.dumps([
                {"name": "add_numbers", "args": {"a": 10, "b": 20}},
                {"name": "add_numbers", "args": {"a": 30, "b": 40}},
            ])}))
        texts = [c.text for c in result.content
                 if getattr(c, "type", None) == "text"]
        payload = json.loads(texts[0])
        meta = json.loads(texts[1])
        self.assertEqual(payload["type"], "batch")
        self.assertEqual(payload["output"]["summary"],
                         {"total": 2, "succeeded": 2, "failed": 0})
        self.assertEqual(meta["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()

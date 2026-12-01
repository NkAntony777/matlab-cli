# -*- coding: utf-8 -*-
"""契约测试：信封 schema 快照 + 机器可读契约文件不漂移。"""

import json
import os
import unittest

from matlab_cli import core, envelope, errors, types

from . import support

SCHEMA_DIR = os.path.join(support.REPO_ROOT, "schemas")


def load_schema(name):
    with open(os.path.join(SCHEMA_DIR, name), "r", encoding="utf-8") as f:
        return json.load(f)


class TestEnvelopeShape(unittest.TestCase):
    """信封的**固定**形态：9 个键、固定顺序、成功失败共用。"""

    def test_envelope_keys_and_order(self):
        payload = envelope.ok_envelope(type_="x", provider="matlab-cli")
        self.assertEqual(list(payload.keys()), list(envelope.ENVELOPE_KEYS))
        err = envelope.err_envelope(errors.CliError("USAGE_NO_COMMAND"))
        self.assertEqual(list(err.keys()), list(envelope.ENVELOPE_KEYS))

    def test_success_has_null_error(self):
        payload = envelope.ok_envelope(type_="x", provider="p")
        self.assertIsNone(payload["error"])
        self.assertTrue(payload["ok"])

    def test_failure_has_stable_code(self):
        payload = envelope.err_envelope(errors.CliError("INPUT_INVALID_JSON"))
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_JSON")
        self.assertIsNotNone(payload["error"]["message"])
        self.assertIsNotNone(payload["error"]["hint"])

    def test_unregistered_code_becomes_internal(self):
        payload = envelope.err_envelope(errors.CliError("NOT_A_REAL_CODE"))
        self.assertEqual(payload["error"]["code"], "INTERNAL_ERROR")


class TestSchemaValidation(unittest.TestCase):
    """每条命令吐出的信封都必须过 JSON Schema。"""

    @classmethod
    def setUpClass(cls):
        import jsonschema
        cls.schema = load_schema("envelope.schema.json")
        cls.validator_cls = jsonschema.validators.validator_for(cls.schema)
        cls.validator_cls.check_schema(cls.schema)
        cls.validator = cls.validator_cls(cls.schema)

    def _assert_valid(self, payload):
        errors_found = list(self.validator.iter_errors(payload))
        self.assertEqual(errors_found, [], "信封不符合 schema：%s"
                         % [e.message for e in errors_found])

    def test_schema_file_is_valid_json_schema(self):
        self.assertEqual(self.schema["$schema"],
                         "https://json-schema.org/draft/2020-12/schema")

    def test_ok_envelope_validates(self):
        self._assert_valid(envelope.ok_envelope(type_="t", provider="p"))

    def test_err_envelope_validates(self):
        self._assert_valid(envelope.err_envelope(
            errors.CliError("RUNTIME_ERROR", "boom")))

    def test_cli_list_envelope_validates(self):
        code, payload, _proc = support.cli_json(
            ["list", "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 0)
        self._assert_valid(payload)

    def test_cli_schema_envelope_validates(self):
        code, payload, _proc = support.cli_json(["schema", "--what", "all"])
        self.assertEqual(code, 0)
        self._assert_valid(payload)

    def test_cli_error_envelope_validates(self):
        code, payload, _proc = support.cli_json(["run", "no_such_cap"])
        self.assertNotEqual(code, 0)
        self._assert_valid(payload)


class TestContractFilesUpToDate(unittest.TestCase):
    """schemas/*.json 必须与 Python 源码**逐字一致**（不许漂移）。"""

    def test_error_codes_json_matches_source(self):
        on_disk = load_schema("error-codes.json")
        self.assertEqual(on_disk, errors.error_dictionary())

    def test_type_mapping_json_matches_source(self):
        on_disk = load_schema("type-mapping.json")
        self.assertEqual(on_disk, types.type_mapping_table())

    def test_generator_check_passes(self):
        proc = support.run_cli(["--help"])
        self.assertEqual(proc.returncode, 0)
        import subprocess
        gen = os.path.join(support.REPO_ROOT, "tools", "gen-schemas.py")
        r = subprocess.run([support.PYTHON, gen, "--check"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=support.cli_env())
        self.assertEqual(r.returncode, 0, r.stdout.decode("utf-8", "replace"))


class TestTransportVocabulary(unittest.TestCase):
    """transport 取值：**契约 / 机器可读 schema / 实现信封**三者必须一致。

    且必须能区分「本地 socket 的常驻会话」与「CLI 直连握手附着」
    （这两种的 provenance.mode 同为 attached）。
    """

    def test_schema_enum_matches_implementation(self):
        from matlab_cli.core import TRANSPORT_VALUES
        schema = load_schema("envelope.schema.json")
        enum = schema["properties"]["provenance"]["properties"]["transport"]["enum"]
        self.assertEqual(sorted(enum), sorted(TRANSPORT_VALUES))

    def test_daemon_and_engine_transports_are_distinct(self):
        from matlab_cli.core import TRANSPORT_BY_BACKEND
        self.assertEqual(TRANSPORT_BY_BACKEND["daemon"], "daemon-socket")
        self.assertEqual(TRANSPORT_BY_BACKEND["engine"], "engine-attach")
        self.assertNotEqual(TRANSPORT_BY_BACKEND["daemon"],
                            TRANSPORT_BY_BACKEND["engine"])

    def test_backend_names_are_not_changed_by_the_transport_label(self):
        """--backend 的取值域不受 transport 标签改名影响。"""
        from matlab_cli.backends import BACKENDS
        for name in ("engine", "batch", "fake"):
            self.assertIn(name, BACKENDS)

    def test_envelope_reports_a_documented_transport(self):
        payload, code = core.dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "cap_dir": support.CAP_DIR,
             "args": '{"a": 1, "b": 2}'})
        self.assertEqual(code, 0)
        from matlab_cli.core import TRANSPORT_VALUES
        self.assertIn(payload["provenance"]["transport"], TRANSPORT_VALUES)

    def test_transport_is_not_in_the_verdict(self):
        """transport 属于 provenance（稳定字段），不进 verdict（只放判定结论）。"""
        from matlab_cli import envelope
        payload = {"ok": True, "provenance": {"transport": "daemon-socket"}}
        self.assertNotIn("transport", envelope.verdict(payload, 0))


class TestVerdict(unittest.TestCase):
    """判定结论（CLI/MCP/库三入口要比对的东西）。"""

    def test_verdict_has_fixed_shape(self):
        payload = envelope.ok_envelope(type_="t", provider="p")
        v = envelope.verdict(payload, 0)
        self.assertEqual(sorted(v.keys()),
                         ["artifacts", "error_code", "error_message",
                          "exceptions", "exit_code", "ok"])

    def test_verdict_excludes_timing(self):
        payload = envelope.ok_envelope(type_="t", provider="p",
                                       provenance={"duration_ms": 12.3,
                                                   "call_started_at": "now"})
        v = envelope.verdict(payload, 0)
        self.assertNotIn("duration_ms", v)
        self.assertNotIn("call_started_at", v)

    def test_verdict_extracts_artifacts_and_exceptions(self):
        payload = envelope.ok_envelope(
            type_="t", provider="p",
            output={"artifacts": [{"role": "data", "sha256": "abc"}]})
        v = envelope.verdict(payload, 0)
        self.assertEqual(v["artifacts"], [{"role": "data", "sha256": "abc"}])

        payload = envelope.err_envelope(errors.CliError(
            "RUNTIME_ERROR", "boom",
            detail={"exceptions": [{"identifier": "M:1", "message": "boom"}]}))
        v = envelope.verdict(payload, 1)
        self.assertEqual(v["exceptions"],
                         [{"identifier": "M:1", "message": "boom"}])
        self.assertEqual(v["error_code"], "RUNTIME_ERROR")


if __name__ == "__main__":
    unittest.main()

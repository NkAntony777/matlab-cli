# -*- coding: utf-8 -*-
"""崩溃注入探针不能绕过生产护栏的预热失败与慢样本报告判定。"""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from . import support

PROBE = os.path.join(support.REPO_ROOT, "tools", "probe-guard-recovery.py")
_spec = importlib.util.spec_from_file_location("guard_recovery_probe", PROBE)
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)


class TestGuardProbe(unittest.TestCase):
    def test_warmup_failure_is_failure_even_with_fast_samples(self):
        fake_ml = mock.Mock()
        fake_ml.warmup_fast_path.return_value = (1.0, False, 3, "warmup boom")
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-test")}), \
                mock.patch.object(probe, "_load_measure", return_value=fake_ml), \
                mock.patch("matlab_cli.session.ensure_session",
                           return_value=("MATLAB_probe", True)), \
                mock.patch("matlab_cli.session.list_registered", return_value=[{
                    "session": "MATLAB_probe", "holder_pid": 123}]), \
                mock.patch("sys.argv", [PROBE, "--inject-crash", "--n", "2"]), \
                contextlib.redirect_stdout(output):
            code = probe.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["injected"])
        self.assertEqual(payload["problems"][0]["check"], "fast_path_warmup")
        fake_ml._cli_wall.assert_not_called()

    def test_ensure_session_failure_returns_json(self):
        from matlab_cli.errors import CliError

        fake_ml = mock.Mock()
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-test")}), \
                mock.patch.object(probe, "_load_measure", return_value=fake_ml), \
                mock.patch("matlab_cli.session.ensure_session",
                           side_effect=CliError("BACKEND_UNAVAILABLE", "holder exited")), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch("sys.argv", [PROBE, "--inject-crash", "--n", "2"]), \
                contextlib.redirect_stdout(output):
            code = probe.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["stage"], "ensure_session")
        self.assertEqual(payload["problems"][0]["holder_log_tail"], "holder raw")

    def test_sampling_failure_returns_json(self):
        fake_ml = mock.Mock()
        fake_ml.warmup_fast_path.return_value = (1.0, True, 1, "")
        fake_ml._cli_wall.side_effect = RuntimeError("sample boom")
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-test")}), \
                mock.patch.object(probe, "_load_measure", return_value=fake_ml), \
                mock.patch("matlab_cli.session.ensure_session",
                           return_value=("MATLAB_probe", True)), \
                mock.patch("matlab_cli.session.list_registered", return_value=[{
                    "session": "MATLAB_probe", "holder_pid": 123}]), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch("sys.argv", [PROBE, "--inject-crash", "--n", "2"]), \
                contextlib.redirect_stdout(output):
            code = probe.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["stage"], "sampling")
        self.assertEqual(payload["session"], "MATLAB_probe")
        self.assertIn("sample boom", payload["problems"][0]["error"]["message"])
        self.assertEqual(payload["problems"][0]["error"]["code"], "INTERNAL_ERROR")

    def test_baseline_read_failure_returns_json(self):
        fake_ml = mock.Mock()
        fake_ml.warmup_fast_path.return_value = (1.0, True, 1, "")
        fake_ml._cli_wall.return_value = ([], [], [])
        fake_ml._crash_recovery.return_value = {
            "failed_sample_count": 0, "proven_recovery_failure_count": 0}
        fake_ml.stats.return_value = {"n": 0}
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-test")}), \
                mock.patch.object(probe, "_load_measure", return_value=fake_ml), \
                mock.patch("matlab_cli.session.ensure_session",
                           return_value=("MATLAB_probe", True)), \
                mock.patch("matlab_cli.session.list_registered", return_value=[{
                    "session": "MATLAB_probe", "holder_pid": 123}]), \
                mock.patch("builtins.open", side_effect=OSError("baseline boom")), \
                mock.patch("sys.argv", [PROBE, "--inject-crash", "--n", "2"]), \
                contextlib.redirect_stdout(output):
            code = probe.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["stage"], "read_baseline")
        self.assertIn("baseline boom",
                      payload["problems"][0]["error"]["message"])

    def test_kill_pid_failure_is_not_reported_as_injected(self):
        fake_ml = mock.Mock()
        fake_ml.warmup_fast_path.return_value = (1.0, True, 1, "")

        def fake_cli(_args, n, **kwargs):
            kwargs["before_sample"](n // 2)
            return [], [], []

        fake_ml._cli_wall.side_effect = fake_cli
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-test")}), \
                mock.patch.object(probe, "_load_measure", return_value=fake_ml), \
                mock.patch("matlab_cli.session.ensure_session",
                           return_value=("MATLAB_probe", True)), \
                mock.patch("matlab_cli.session.list_registered", return_value=[{
                    "session": "MATLAB_probe", "holder_pid": 123}]), \
                mock.patch("matlab_cli.session.kill_pid", return_value=False), \
                mock.patch("matlab_cli.session.holder_log_tail",
                           return_value="holder raw"), \
                mock.patch("sys.argv", [PROBE, "--inject-crash", "--n", "4"]), \
                contextlib.redirect_stdout(output):
            code = probe.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["passed"])
        self.assertFalse(payload["injected"])
        self.assertEqual(payload["stage"], "sampling")
        self.assertEqual(payload["problems"][0]["error"]["code"],
                         "BACKEND_UNAVAILABLE")
        self.assertIn("kill_pid", payload["problems"][0]["error"]["message"])

    def test_injected_without_recovery_event_cannot_pass(self):
        support.require_perf_baseline()
        fake_ml = mock.Mock()
        fake_ml.warmup_fast_path.return_value = (1.0, True, 1, "")
        fake_ml._crash_recovery.return_value = {
            "event_count": 0, "failed_sample_count": 0,
            "proven_recovery_failure_count": 0}
        fake_ml.stats.return_value = {"n": 4}
        fake_ml.check.return_value = (True, [], [])

        def fake_cli(_args, n, **kwargs):
            kwargs["before_sample"](n // 2)
            return [], [], []

        fake_ml._cli_wall.side_effect = fake_cli
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-test")}), \
                mock.patch.object(probe, "_load_measure", return_value=fake_ml), \
                mock.patch("matlab_cli.session.ensure_session",
                           return_value=("MATLAB_probe", True)), \
                mock.patch("matlab_cli.session.list_registered", return_value=[{
                    "session": "MATLAB_probe", "holder_pid": 123}]), \
                mock.patch("matlab_cli.session.kill_pid", return_value=True), \
                mock.patch("sys.argv", [PROBE, "--inject-crash", "--n", "4"]), \
                contextlib.redirect_stdout(output):
            code = probe.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["passed"])
        self.assertTrue(payload["injected"])
        self.assertTrue(any(p["check"] == "crash_injection_not_observed"
                            for p in payload["problems"]), payload["problems"])

    def test_successful_injection_uses_one_cli_wall_batch(self):
        support.require_perf_baseline()
        fake_ml = mock.Mock()
        fake_ml.warmup_fast_path.return_value = (1.0, True, 1, "")
        fake_ml._crash_recovery.return_value = {
            "event_count": 1, "failed_sample_count": 0,
            "proven_recovery_failure_count": 0,
            "suspected_count": 1, "unexplained_slow_count": 1,
            "excluded_sample_indices": [2]}
        fake_ml.stats.return_value = {"n": 4}
        fake_ml.check.return_value = (True, [], [])

        def fake_cli(_args, n, **kwargs):
            kwargs["before_sample"](n // 2)
            return [], [], []

        fake_ml._cli_wall.side_effect = fake_cli
        output = io.StringIO()
        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-test")}), \
                mock.patch.object(probe, "_load_measure", return_value=fake_ml), \
                mock.patch("matlab_cli.session.ensure_session",
                           return_value=("MATLAB_probe", True)), \
                mock.patch("matlab_cli.session.list_registered", return_value=[{
                    "session": "MATLAB_probe", "holder_pid": 123}]), \
                mock.patch("matlab_cli.session.kill_pid", return_value=True) as kill_pid, \
                mock.patch("sys.argv", [PROBE, "--inject-crash", "--n", "4"]), \
                contextlib.redirect_stdout(output):
            code = probe.main()
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(payload["passed"])
        self.assertTrue(payload["injected"])
        self.assertEqual(fake_ml._cli_wall.call_count, 1)
        self.assertEqual(fake_ml._cli_wall.call_args.args[1], 4)
        self.assertEqual(payload["suspected_restart_count"], 1)
        self.assertEqual(payload["unexplained_slow_count"], 1)
        self.assertEqual(payload["crash_recovery"]["excluded_sample_indices"], [2])
        kill_pid.assert_called_once_with(123)


if __name__ == "__main__":
    unittest.main()

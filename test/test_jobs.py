# -*- coding: utf-8 -*-
"""功能拓展三：长作业异步 `job submit/status/result/cancel/list/purge`。

纪律（执行体一律 `--backend fake`，毫秒级；**不起真 MATLAB**）：
  - job 的结果信封是**原样回放**那次 `run` 的信封：除 `input.job_id` 与
    `provenance`（kind=job-result）外逐字不变，退出码与同步调用一致；
  - 结果**拿不到就明说**（JOB_RESULT_UNAVAILABLE），绝不编一个空结果；
  - worker 没了却没留结果 ⇒ `lost`，**绝不让作业永远停在 running**；
  - job id 先过语法关（无分隔符、无 `..`）⇒ 目录穿越无从谈起；
  - 取消要**核对进程镜像**再杀；杀不掉就报 JOB_CANCEL_FAILED，不假装成功；
  - 用法错必须在**起 worker 之前**判掉（不留下"提交了却注定失败"的作业）。
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from matlab_cli import jobs, mcp_server, procstat

from . import support

JOB_ID_RE = re.compile(r"^job-\d{14}-[0-9a-f]{8}$")


class _JobCase(unittest.TestCase):
    """每个用例一个独立的 MATLAB_CLI_HOME（作业互不串台）。"""

    def setUp(self):
        self.home = tempfile.mkdtemp(
            prefix="matlab-cli-jobs-",
            dir=os.path.dirname(support.test_home()))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = {"MATLAB_CLI_HOME": self.home}

    # ---- CLI / 目录 ----
    def cli(self, *args, **kw):
        kw.setdefault("extra_env", self.env)
        return support.cli_json(list(args), **kw)

    @property
    def jobs_root(self):
        return os.path.join(self.home, "jobs")

    def job_dirs(self):
        try:
            return sorted(os.listdir(self.jobs_root))
        except OSError:
            return []

    def fabricate(self, job_id, state="running", pid=None, **extra):
        """直接落一个作业目录（不起 worker）——用来构造"在跑/已死/损坏"等态。"""
        d = os.path.join(self.jobs_root, job_id)
        os.makedirs(d, exist_ok=True)
        data = {"job_id": job_id, "state": state, "pid": pid,
                "submitted_at": "2026-12-04T00:00:00.000+08:00",
                "started_at": None, "finished_at": None,
                "exit_code": None, "error_code": None,
                "cancel_requested": False, "command": "run",
                "positionals": ["add_numbers"]}
        data.update(extra)
        with open(os.path.join(d, "state.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)
        return d

    def write_result(self, job_id, envelope, exit_code=0):
        d = os.path.join(self.jobs_root, job_id)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "result.json"), "w", encoding="utf-8") as f:
            json.dump({"envelope": envelope, "exit_code": exit_code,
                       "finished_at": "2026-12-04T00:01:00.000+08:00"}, f)

    def submit(self, *args):
        code, payload, _ = self.cli(
            "job", "submit", *args,
            "--cap-dir", support.CAP_DIR, "--backend", "fake")
        self.assertEqual(code, 0, payload)
        return payload["output"]["job_id"]

    def dead_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        pid = proc.pid
        if procstat.pid_state(pid) is not False:      # 极小概率被复用
            pid = 2 ** 22 + 4242
        return pid

    def sleeper(self):
        """一个活的 python 子进程（当"在跑的 worker"用），用例结束兜底杀掉。"""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(self._reap, proc)
        return proc

    @staticmethod
    def _reap(proc):
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass


class TestSubmitResultRoundtrip(_JobCase):
    def test_submit_returns_id_and_result_replays_the_run_envelope(self):
        code, payload, _ = self.cli(
            "job", "submit", "add_numbers", "--args", '{"a":1,"b":2}',
            "--cap-dir", support.CAP_DIR, "--backend", "fake")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["type"], "job-submit")
        out = payload["output"]
        job_id = out["job_id"]
        self.assertRegex(job_id, JOB_ID_RE)
        self.assertIn(out["state"], ("starting", "running"))
        self.assertIsInstance(out["pid"], int)
        self.assertIn(job_id, out["next"])

        # 同步调用做基线：job 的结果必须与它同形
        sync_code, sync_payload, _ = self.cli(
            "run", "add_numbers", "--args", '{"a":1,"b":2}',
            "--cap-dir", support.CAP_DIR, "--backend", "fake")
        self.assertEqual(sync_code, 0, sync_payload)

        code, result, _ = self.cli("job", "result", job_id, "--wait", "60")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["type"], sync_payload["type"])
        self.assertEqual(result["output"]["value"],
                         sync_payload["output"]["value"])
        # 顶层键冻结 ⇒ 作业信息只进 input / provenance
        self.assertEqual(result["input"]["job_id"], job_id)
        self.assertEqual(result["provenance"]["kind"], "job-result")
        self.assertEqual(result["provenance"]["job_id"], job_id)
        self.assertEqual(result["provenance"]["job_state"], "succeeded")

    def test_status_after_finish_reports_terminal_state_and_result(self):
        job_id = self.submit("add_numbers", "--args", '{"a":1,"b":2}')
        code, payload, _ = self.cli("job", "result", job_id, "--wait", "60")
        self.assertEqual(code, 0, payload)

        code, status, _ = self.cli("job", "status", job_id)
        self.assertEqual(code, 0, status)
        out = status["output"]
        self.assertEqual(out["state"], "succeeded")
        self.assertTrue(out["has_result"])
        self.assertEqual(out["exit_code"], 0)
        self.assertIsNone(out["error_code"])
        self.assertEqual(out["request"]["command"], "run")
        self.assertEqual(out["request"]["positionals"], ["add_numbers"])
        # 原子写的临时文件不能留下
        leftovers = [n for n in os.listdir(os.path.join(self.jobs_root, job_id))
                     if ".tmp-" in n]
        self.assertEqual(leftovers, [])

    def test_failed_job_keeps_the_original_error_and_exit_code(self):
        job_id = self.submit("no_such_capability")
        code, payload, _ = self.cli("job", "result", job_id, "--wait", "60")
        self.assertEqual(code, 2, payload)          # USAGE_UNKNOWN_CAPABILITY
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "USAGE_UNKNOWN_CAPABILITY")

        code, status, _ = self.cli("job", "status", job_id)
        self.assertEqual(code, 0, status)
        self.assertEqual(status["output"]["state"], "failed")
        self.assertEqual(status["output"]["exit_code"], 2)
        self.assertEqual(status["output"]["error_code"],
                         "USAGE_UNKNOWN_CAPABILITY")
        self.assertIn("log_tail", status["output"])

    def test_expr_job_runs_without_a_function_name(self):
        job_id = self.submit("--expr", "1+1")
        code, payload, _ = self.cli("job", "result", job_id, "--wait", "60")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["type"], "exec")

    def test_expr_file_is_snapshotted_at_submit_time(self):
        path = os.path.join(self.home, "code.m")
        with open(path, "w", encoding="utf-8") as f:
            f.write("disp('提交时的代码')")
        job_id = self.submit("--expr-file", path)
        with open(path, "w", encoding="utf-8") as f:
            f.write("disp('提交后被改掉的代码')")

        code, status, _ = self.cli("job", "status", job_id)
        self.assertEqual(code, 0, status)
        options = status["output"]["request"]["options"]
        self.assertEqual(options["expr"], "disp('提交时的代码')")
        self.assertNotIn("expr_file", options)


class TestJobIdSafety(_JobCase):
    def test_unknown_job_is_not_found(self):
        for action in ("status", "result", "cancel"):
            code, payload, _ = self.cli("job", action, "job-19700101000000-deadbeef")
            self.assertEqual(code, 3, (action, payload))
            self.assertEqual(payload["error"]["code"], "JOB_NOT_FOUND")

    def test_traversal_and_malformed_ids_are_rejected_as_usage_errors(self):
        evil = ["..", "../evil", "..\\evil", "a/b", "a\\b", ".hidden",
                "x" * 65, "", " ", "job id"]
        for job_id in evil:
            for action in ("status", "result", "cancel"):
                code, payload, _ = self.cli("job", action, job_id)
                self.assertEqual(code, 2, (action, job_id, payload))
                self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")
                self.assertEqual(payload["error"]["path"], "<job-id>")
        # 语法关在**碰文件系统之前** ⇒ 越界目录一个都不许出现
        self.assertFalse(os.path.exists(os.path.join(self.home, "evil")))
        self.assertEqual(self.job_dirs(), [])

    def test_ids_are_validated_before_existence(self):
        """非法 id 绝不因为"目录不存在"而降级成 JOB_NOT_FOUND（那是另一种处置）。"""
        code, payload, _ = self.cli("job", "status", "../..")
        self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")


class TestResultAvailability(_JobCase):
    def test_result_of_a_running_job_is_unavailable_not_empty(self):
        self.fabricate("job-20261204000000-aaaaaaaa", state="running",
                       pid=os.getpid())
        code, payload, _ = self.cli("job", "result", "job-20261204000000-aaaaaaaa")
        self.assertEqual(code, 4, payload)
        self.assertEqual(payload["error"]["code"], "JOB_RESULT_UNAVAILABLE")
        self.assertEqual(payload["error"]["detail"]["state"], "running")

    def test_wait_gives_the_job_time_then_still_fails_honestly(self):
        self.fabricate("job-20261204000000-bbbbbbbb", state="running",
                       pid=os.getpid())
        started = time.monotonic()
        code, payload, _ = self.cli("job", "result", "job-20261204000000-bbbbbbbb",
                                    "--wait", "0.6")
        self.assertEqual(code, 4, payload)
        self.assertEqual(payload["error"]["code"], "JOB_RESULT_UNAVAILABLE")
        self.assertGreaterEqual(time.monotonic() - started, 0.5)

    def test_negative_and_non_numeric_wait_are_usage_errors(self):
        self.fabricate("job-20261204000000-cccccccc", state="running",
                       pid=os.getpid())
        for bad in ("-1", "abc"):
            code, payload, _ = self.cli("job", "result",
                                        "job-20261204000000-cccccccc",
                                        "--wait", bad)
            self.assertEqual(code, 2, (bad, payload))
            self.assertEqual(payload["error"]["code"], "USAGE_BAD_ARGUMENT")

    def test_dead_worker_without_result_becomes_lost(self):
        self.fabricate("job-20261204000000-dddddddd", state="running",
                       pid=self.dead_pid())
        code, status, _ = self.cli("job", "status", "job-20261204000000-dddddddd")
        self.assertEqual(code, 0, status)
        self.assertEqual(status["output"]["state"], "lost")
        self.assertIn("log_tail", status["output"])

        code, payload, _ = self.cli("job", "result", "job-20261204000000-dddddddd")
        self.assertEqual(code, 4, payload)
        self.assertEqual(payload["error"]["code"], "JOB_RESULT_UNAVAILABLE")
        self.assertEqual(payload["error"]["detail"]["state"], "lost")

    def test_dead_worker_with_a_result_is_not_lost(self):
        self.fabricate("job-20261204000000-eeeeeeee", state="running",
                       pid=self.dead_pid())
        self.write_result("job-20261204000000-eeeeeeee",
                          {"ok": True, "type": "run", "provider": "matlab-cli",
                           "input": {}, "output": {"value": 42}, "warnings": [],
                           "error": None, "provenance": {"kind": "fake"}},
                          exit_code=0)
        code, status, _ = self.cli("job", "status", "job-20261204000000-eeeeeeee")
        self.assertEqual(status["output"]["state"], "succeeded")
        code, payload, _ = self.cli("job", "result", "job-20261204000000-eeeeeeee")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["value"], 42)


class TestCancel(_JobCase):
    def test_cancel_kills_the_worker_and_marks_cancelled(self):
        proc = self.sleeper()
        job_id = "job-20261204000000-ffffffff"
        self.fabricate(job_id, state="running", pid=proc.pid)

        code, payload, _ = self.cli("job", "cancel", job_id)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["type"], "job-cancel")
        self.assertEqual(payload["output"]["state"], "cancelled")
        self.assertTrue(payload["output"]["worker_killed"])
        self.assertEqual(payload["warnings"], [])
        self.assertIs(procstat.pid_alive(proc.pid), False)

        code, result, _ = self.cli("job", "result", job_id)
        self.assertEqual(code, 4, result)
        self.assertEqual(result["error"]["code"], "JOB_RESULT_UNAVAILABLE")

    def test_cancel_of_a_finished_job_warns_instead_of_pretending(self):
        job_id = "job-20261204000000-11111111"
        self.fabricate(job_id, state="succeeded", pid=self.dead_pid(),
                       exit_code=0, finished_at="2026-12-04T00:01:00.000+08:00")
        code, payload, _ = self.cli("job", "cancel", job_id)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["state"], "succeeded")
        self.assertIsNone(payload["output"]["worker_killed"])
        self.assertEqual([w["code"] for w in payload["warnings"]],
                         ["JOB_ALREADY_FINISHED"])

    def test_cancel_refuses_to_kill_a_recycled_pid(self):
        """pid 被别的程序复用了 ⇒ 核对镜像失败 ⇒ 明说没杀掉，绝不误杀。"""
        from matlab_cli import core

        proc = self.sleeper()
        job_id = "job-20261204000000-22222222"
        self.fabricate(job_id, state="running", pid=proc.pid)
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": self.home}), \
                mock.patch.object(jobs.session_mod, "kill_pid",
                                  return_value=False) as killer:
            payload, code = core.dispatch("job", ["cancel", job_id], {})
        self.assertEqual(code, 4, payload)
        self.assertEqual(payload["error"]["code"], "JOB_CANCEL_FAILED")
        self.assertTrue(killer.called)
        self.assertIs(procstat.pid_alive(proc.pid), True)

    def test_cancel_without_a_pid_is_not_reported_as_finished(self):
        job_id = "job-20261204000000-33333333"
        self.fabricate(job_id, state="running", pid=None)
        code, payload, _ = self.cli("job", "cancel", job_id)
        self.assertEqual(code, 4, payload)
        self.assertEqual(payload["error"]["code"], "JOB_CANCEL_FAILED")


class TestListPurgeAndLimits(_JobCase):
    def test_list_reports_jobs_newest_first(self):
        self.fabricate("job-20261204000000-44444444", state="succeeded",
                       pid=self.dead_pid(), submitted_at="2026-12-04T00:00:00.000+08:00")
        self.fabricate("job-20261204000000-55555555", state="running",
                       pid=os.getpid(), submitted_at="2026-12-04T01:00:00.000+08:00")
        code, payload, _ = self.cli("job", "list")
        self.assertEqual(code, 0, payload)
        out = payload["output"]
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["active"], 1)
        self.assertEqual(out["jobs_dir"], self.jobs_root)
        self.assertEqual([j["job_id"] for j in out["jobs"]],
                         ["job-20261204000000-55555555",
                          "job-20261204000000-44444444"])

    def test_unreadable_job_is_listed_with_a_warning_not_swallowed(self):
        self.fabricate("job-20261204000000-66666666", state="succeeded",
                       pid=self.dead_pid())
        broken = os.path.join(self.jobs_root, "job-20261204000000-77777777")
        os.makedirs(broken, exist_ok=True)
        with open(os.path.join(broken, "state.json"), "w", encoding="utf-8") as f:
            f.write("{ 不是 JSON")

        code, payload, _ = self.cli("job", "list")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["count"], 2)
        self.assertEqual([w["code"] for w in payload["warnings"]],
                         ["JOB_STATE_UNREADABLE"])
        states = {j["job_id"]: j["state"] for j in payload["output"]["jobs"]}
        self.assertEqual(states["job-20261204000000-77777777"], "unreadable")

        code, payload, _ = self.cli("job", "status", "job-20261204000000-77777777")
        self.assertEqual(code, 5, payload)
        self.assertEqual(payload["error"]["code"], "INTERNAL_ERROR")

    def test_purge_removes_finished_jobs_and_keeps_running_ones(self):
        self.fabricate("job-20261204000000-88888888", state="succeeded",
                       pid=self.dead_pid())
        self.fabricate("job-20261204000000-99999999", state="running",
                       pid=os.getpid())
        code, payload, _ = self.cli("job", "purge")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["removed"],
                         ["job-20261204000000-88888888"])
        self.assertEqual(payload["output"]["kept"],
                         ["job-20261204000000-99999999"])
        self.assertEqual(self.job_dirs(), ["job-20261204000000-99999999"])

    def test_active_job_limit_is_enforced_before_a_worker_is_spawned(self):
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"max_active_jobs": 1}, f)
        self.fabricate("job-20261204000000-aaaaaaab", state="running",
                       pid=os.getpid())
        code, payload, _ = self.cli(
            "job", "submit", "add_numbers", "--args", '{"a":1,"b":2}',
            "--cap-dir", support.CAP_DIR, "--backend", "fake")
        self.assertEqual(code, 4, payload)
        self.assertEqual(payload["error"]["code"], "JOB_LIMIT_EXCEEDED")
        self.assertEqual(payload["error"]["detail"]["limit"], 1)
        self.assertEqual(self.job_dirs(), ["job-20261204000000-aaaaaaab"])

    def test_invalid_limit_falls_back_to_the_default(self):
        with open(os.path.join(self.home, "config.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"max_active_jobs": "很多"}, f)
        code, payload, _ = self.cli("job", "list")
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["output"]["max_active_jobs"],
                         jobs.DEFAULT_MAX_ACTIVE_JOBS)


class TestUsageStrictness(_JobCase):
    def test_bad_invocations_are_rejected_without_spawning_a_worker(self):
        cases = [
            (["job"], "USAGE_BAD_ARGUMENT"),
            (["job", "frobnicate"], "USAGE_BAD_ARGUMENT"),
            (["job", "list", "job-20261204000000-aaaaaaaa"],
             "USAGE_UNEXPECTED_ARGUMENT"),
            (["job", "purge", "job-20261204000000-aaaaaaaa"],
             "USAGE_UNEXPECTED_ARGUMENT"),
            (["job", "status"], "USAGE_MISSING_ARGUMENT"),
            (["job", "result"], "USAGE_MISSING_ARGUMENT"),
            (["job", "cancel"], "USAGE_MISSING_ARGUMENT"),
            (["job", "submit"], "USAGE_MISSING_ARGUMENT"),
            (["job", "submit", "add_numbers", "extra", "more"],
             "USAGE_UNEXPECTED_ARGUMENT"),
            (["job", "submit", "add_numbers", "--expr", "1+1"],
             "USAGE_UNEXPECTED_ARGUMENT"),
            (["job", "submit", "--expr", "1+1", "--args", "{}"],
             "USAGE_CONFLICTING_ARGUMENTS"),
            (["job", "submit", "--expr", "1+1", "--expr-file", "x.m"],
             "USAGE_CONFLICTING_ARGUMENTS"),
            (["job", "submit", "--expr-file",
              os.path.join(self.home, "不存在.m")], "USAGE_BAD_ARGUMENT"),
            (["job", "submit", "add_numbers", "--args", "{不是 JSON"],
             "INPUT_INVALID_JSON"),
        ]
        for args, expected in cases:
            code, payload, _ = self.cli(*args, "--cap-dir", support.CAP_DIR,
                                        "--backend", "fake")
            self.assertFalse(payload["ok"], (args, payload))
            self.assertEqual(payload["error"]["code"], expected, (args, payload))
            self.assertEqual(code, 2 if expected.startswith("USAGE") else 3)
        self.assertEqual(self.job_dirs(), [])


class TestJobThroughMcp(_JobCase):
    def test_tool_is_registered_and_shares_the_same_implementation(self):
        self.assertEqual(mcp_server.TOOL_COMMANDS.get("matlab_job"), "job")
        with mock.patch.dict(os.environ, {"MATLAB_CLI_HOME": self.home}):
            server = mcp_server.build_server()
            result = asyncio.run(server.call_tool("matlab_job", {
                "action": "submit", "fn": "add_numbers",
                "args": '{"a":1,"b":2}', "cap_dir": support.CAP_DIR,
                "backend": "fake"}))
            texts = [c.text for c in result.content
                     if getattr(c, "type", None) == "text"]
            payload = json.loads(texts[0])
            self.assertTrue(payload["ok"], payload)
            job_id = payload["output"]["job_id"]

            result = asyncio.run(server.call_tool("matlab_job", {
                "action": "result", "id": job_id, "wait": 60,
                "backend": "fake"}))
            texts = [c.text for c in result.content
                     if getattr(c, "type", None) == "text"]
            payload = json.loads(texts[0])
            self.assertTrue(payload["ok"], payload)
            self.assertEqual(payload["provenance"]["kind"], "job-result")


if __name__ == "__main__":
    unittest.main()

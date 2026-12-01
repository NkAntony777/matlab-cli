"""测量口径可控复现：不启动 MATLAB，只 mock 会话与 CLI 子进程。

modes:
  fresh-session  旧会话 stop 后是否真的等待退场
  single-restart 单次身份变化样本是否被识别并剔除 p95
  bigdata-warmup 大数据每规模是否先预热再取 n=3
  sustained-slow 持续真实变慢是否仍判红
"""

import argparse
import importlib.util
import json
import os
import subprocess
import tempfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEASURE = os.path.join(ROOT, "tools", "measure-latency.py")
_spec = importlib.util.spec_from_file_location("measure_guard_probe", MEASURE)
ml = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ml)


def _identity(name, pid):
    return {"session": name, "matlab_pid": pid, "holder_pid": pid + 1000,
            "owner_pid": pid + 2000, "registered_at": "2026-11-30T00:00:00",
            "endpoint": {"host": "127.0.0.1", "port": pid, "matlab_pid": pid}}


def _sample(index, duration, before, after, warnings=None):
    return {"sample_index": index, "duration_ms": duration, "returncode": 0,
            "before": before, "after": after,
            "provenance_session": {"name": after["session"],
                                    "matlab_pid": after["matlab_pid"]},
            "warnings": warnings or [], "error": None, "stderr_tail": "",
            "snapshot_errors": []}


def _evaluate(samples):
    recovery = ml._crash_recovery(samples)
    successes = [s["duration_ms"] for s in samples if s.get("returncode") == 0]
    filtered = [s["duration_ms"] for s in samples
                if s.get("returncode") == 0 and not s.get("excluded_from_p95")]
    result = {"process": {
        "fast_path_warmup_ok": True, "fast_path_auto": ml.stats(successes, "ms"),
        "fast_path_auto_without_crash_recovery": ml.stats(filtered, "ms"),
        "fast_path_sample_errors": 0, "fast_path_unexplained_sample_errors": 0,
        "fast_path_samples_not_attempted": 0, "crash_recovery": recovery,
    }}
    baseline = {"schema_version": "2.0", "thresholds": {"fast_path_ms": {
        "n": 20, "median": 240.0, "p95": 300.0,
        "median_max_factor": 1.2, "p95_max_factor": 1.5}}}
    passed, problems, report = ml.check(result, baseline)
    return {"passed": passed, "problems": problems, "report": report,
            "event_count": recovery["event_count"],
            "suspected_count": recovery["suspected_count"],
            "unexplained_slow_count": recovery["unexplained_slow_count"],
            "unconfirmed_count": recovery["unconfirmed_count"],
            "excluded_sample_indices": recovery["excluded_sample_indices"],
            "raw_stats": result["process"]["fast_path_auto"],
            "filtered_stats": result["process"][
                "fast_path_auto_without_crash_recovery"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fresh-session", "single-restart",
                                         "bigdata-warmup", "sustained-slow"))
    opts = parser.parse_args()
    if opts.mode == "fresh-session":
        from matlab_cli import session as session_mod
        sleeps = []
        pid_checks = []
        old = _identity("MATLAB_OLD", 100)
        state = {"alive": True, "ensure_called_after_exit": None}

        def sleep(seconds):
            sleeps.append(seconds)
            state["alive"] = False

        def alive(pid):
            pid_checks.append(pid)
            return state["alive"]

        def ensure():
            state["ensure_called_after_exit"] = not state["alive"]
            return "MATLAB_NEW", "started"

        with mock.patch.dict(os.environ, {
                "MATLAB_CLI_HOME": os.path.join(tempfile.gettempdir(), "matlab-cli-probe-fresh")}), \
                mock.patch.object(ml, "_shared_sessions_strict",
                                  side_effect=lambda: (["MATLAB_OLD"]
                                                       if state["alive"] else [])), \
                mock.patch.object(session_mod, "pid_alive", side_effect=alive), \
                mock.patch.object(session_mod, "list_registered",
                                  side_effect=lambda: ([{
                                      "session": old["session"],
                                      "matlab_pid": old["matlab_pid"],
                                      "holder_pid": old["holder_pid"]}]
                                      if state["alive"] else [])), \
                mock.patch.object(session_mod, "ensure_session",
                                  side_effect=ensure), \
                mock.patch.object(ml.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0)), \
                mock.patch.object(ml.time, "sleep", side_effect=sleep):
            name = ml.fresh_session()
        out = {"mode": opts.mode, "new_session": name,
               "sleep_calls": sleeps, "old_pid_checks": pid_checks,
               "waited_for_old_exit": bool(pid_checks),
               "ensure_called_after_exit": state["ensure_called_after_exit"]}
    elif opts.mode == "single-restart":
        old = _identity("MATLAB_OLD", 100)
        new = _identity("MATLAB_NEW", 200)
        samples = [_sample(1, 240.0, old, old), _sample(2, 242.0, old, old),
                   _sample(3, 8394.48, old, new)]
        out = dict(_evaluate(samples), mode=opts.mode)
    elif opts.mode == "sustained-slow":
        same = _identity("MATLAB_SAME", 100)
        samples = [_sample(i, 1000.0, same, same) for i in range(1, 21)]
        out = dict(_evaluate(samples), mode=opts.mode)
    else:
        calls = []

        def run(*args, **kwargs):
            calls.append(args[0])
            return subprocess.CompletedProcess(args[0], 0, b"{}", b"")

        with mock.patch.object(ml, "fresh_session", return_value="MATLAB_BIG"), \
                mock.patch.object(ml, "matlab_pid", return_value=None), \
                mock.patch.object(ml.subprocess, "run", side_effect=run):
            size_out, _pid = ml._measure_bigdata_size("/tmp", 10, 3)
        out = {"mode": opts.mode, "cli_calls": len(calls),
               "sample_n": size_out["file_channel"]["wall"]["n"],
               "warmup_ms": size_out["file_channel"]["warmup_ms"]}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# -*- coding: utf-8 -*-
"""真实 holder 崩溃注入：验证身份变化本身可识别单次重启而非误判性能劣化。

只操作显式 MATLAB_CLI_HOME 下已登记的会话；必须同时传 --inject-crash。
不会运行 measure-latency.py --check，也不会停止其他 home 的会话。
"""

import argparse
import importlib.util
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable


def _load_measure():
    path = os.path.join(ROOT, "tools", "measure-latency.py")
    spec = importlib.util.spec_from_file_location("measure_latency_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _holder_log_tail(exc):
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("holder_log_tail"):
        return str(detail["holder_log_tail"])[-4000:]
    try:
        from matlab_cli import session as session_mod
        get_tail = getattr(session_mod, "holder_log_tail", None)
        if callable(get_tail):
            return str(get_tail() or "")[-4000:]
    except Exception:
        pass
    return ""


def _fail(home, session, stage, exc, injected=False):
    error = {
        "code": getattr(exc, "code", None) or "INTERNAL_ERROR",
        "message": (getattr(exc, "message", None) or str(exc)
                    or exc.__class__.__name__),
    }
    problem = {
        "check": "probe_" + stage,
        "stage": stage,
        "session": session,
        "error": error,
        "holder_log_tail": _holder_log_tail(exc),
        "reason": "探针阶段 %s（会话 %s）失败：%s: %s"
                  % (stage, session or "<未知>", error["code"], error["message"]),
    }
    out = {
        "matlab_cli_home": home,
        "session": session,
        "injected": injected,
        "stage": stage,
        "passed": False,
        "problems": [problem],
        "measurement_errors": [problem],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inject-crash", action="store_true", required=True,
                        help="确认终止本 HOME 已登记会话的 holder 以注入崩溃")
    parser.add_argument("--n", type=int, default=20)
    opts = parser.parse_args()
    home = os.environ.get("MATLAB_CLI_HOME")
    if not home or "matlab-cli" not in os.path.basename(home).lower():
        parser.error("必须设置名称含 matlab-cli 的私有 MATLAB_CLI_HOME")
    os.environ["MATLAB_CLI_HOME"] = home

    try:
        from matlab_cli import session as session_mod
    except Exception as exc:
        return _fail(home, None, "import_session", exc)
    try:
        ml = _load_measure()
    except Exception as exc:
        return _fail(home, None, "load_measure", exc)

    name = None
    try:
        name, _how = session_mod.ensure_session()
    except Exception as exc:
        return _fail(home, None, "ensure_session", exc)

    try:
        entry = next((it for it in session_mod.list_registered()
                      if it.get("session") == name), None)
        holder_pid = (entry or {}).get("holder_pid")
    except Exception as exc:
        return _fail(home, name, "read_registry", exc)
    if not holder_pid:
        return _fail(home, name, "read_registry",
                     RuntimeError("本 HOME 会话未登记 holder_pid；拒绝注入"))

    try:
        warm_ms, warm_ok, warm_attempts, warm_err = ml.warmup_fast_path()
    except Exception as exc:
        return _fail(home, name, "warmup", exc)
    if not warm_ok:
        out = {"matlab_cli_home": home, "session": name, "injected": False,
               "warmup": {"ms": warm_ms, "ok": False,
                          "attempts": warm_attempts, "error": warm_err},
               "passed": False, "problems": [{"check": "fast_path_warmup",
                                                "reason": warm_err}]}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1

    samples = []
    injected = False
    measurement_errors = []

    def inject_before_sample(index):
        nonlocal injected
        if index == opts.n // 2 and not injected:
            from matlab_cli.errors import CliError
            if not session_mod.kill_pid(holder_pid):
                raise CliError(
                    "BACKEND_UNAVAILABLE",
                    "崩溃注入失败：kill_pid 返回 False（holder_pid=%s）"
                    % holder_pid,
                    detail={"holder_pid": holder_pid})
            injected = True

    try:
        _xs, _peaks, samples = ml._cli_wall(
            ml._FAST_ARGS, opts.n, return_samples=True, session_name=name,
            before_sample=inject_before_sample,
            measurement_errors=measurement_errors)
    except Exception as exc:
        return _fail(home, name, "sampling", exc, injected=injected)

    try:
        recovery = ml._crash_recovery(samples)
        successes = [s["duration_ms"] for s in samples
                     if s.get("returncode") == 0]
        stats = ml.stats(successes, "ms")
        filtered = [s["duration_ms"] for s in samples
                    if s.get("returncode") == 0
                    and not s.get("excluded_from_p95")]
        unexplained = (recovery["failed_sample_count"]
                       - recovery["proven_recovery_failure_count"])
    except Exception as exc:
        return _fail(home, name, "sampling", exc, injected=injected)

    try:
        with open(os.path.join(ROOT, "tools", "perf-baseline.json"),
                  encoding="utf-8") as f:
            baseline = json.load(f)
        fast_baseline = {"schema_version": "2.0", "thresholds": {
            "fast_path_ms": baseline["thresholds"]["fast_path_ms"]}}
    except Exception as exc:
        return _fail(home, name, "read_baseline", exc, injected=injected)

    result = {"process": {
        "fast_path_warmup_ok": True, "fast_path_warmup_ms": warm_ms,
        "fast_path_warmup_attempts": warm_attempts,
        "fast_path_auto": stats,
        "fast_path_auto_without_crash_recovery": ml.stats(filtered, "ms"),
        "fast_path_sample_errors": recovery["failed_sample_count"],
        "fast_path_unexplained_sample_errors": unexplained,
        "fast_path_samples_not_attempted": opts.n - len(samples),
        "crash_recovery": recovery,
    }}
    if measurement_errors:
        result["measurement_errors"] = measurement_errors
    try:
        passed, problems, report = ml.check(result, fast_baseline)
    except Exception as exc:
        return _fail(home, name, "check", exc, injected=injected)

    if injected and not recovery.get("event_count"):
        passed = False
        problems.append({
            "check": "crash_injection_not_observed",
            "actual": recovery.get("event_count", 0),
            "baseline": 1, "limit": 1,
            "reason": ("已执行 holder 崩溃注入，但 crash_recovery.event_count=0；"
                       "未观测到注入事件，不能判定探针通过。"),
        })
        report.append("crash_injection: **已注入但未观测到重启/自愈事件**（显式红）")

    out = {
        "matlab_cli_home": home, "session": name, "injected": injected,
        "warmup": {"ms": warm_ms, "ok": True, "attempts": warm_attempts},
        "raw_stats": stats, "filtered_stats": result["process"][
            "fast_path_auto_without_crash_recovery"],
        "crash_recovery": recovery,
        "suspected_restart_count": recovery.get("suspected_count", 0),
        "unexplained_slow_count": recovery.get("unexplained_slow_count", 0),
        "unexplained_failures": unexplained, "passed": passed,
        "problems": problems, "report": report,
    }
    if measurement_errors:
        out["measurement_errors"] = measurement_errors
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())

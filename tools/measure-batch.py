"""N=10 批量 vs 逐条 CLI 墙钟对比（只测量，不创建/停止会话）。

先用私有 MATLAB_CLI_HOME 完成一次普通 run 预热，再比较 10 次独立 CLI 与
一次 10 项批量；每项都校验 ok/code，失败即非零退出。不会调用 --check，
也不会停止或清理任何会话。
"""

import argparse
import json
import os
import statistics
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable


def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    home = env.get("MATLAB_CLI_HOME")
    if not home:
        raise SystemExit("必须显式设置私有 MATLAB_CLI_HOME；此脚本不使用默认 home")
    return env


def _run(args, env):
    started = time.perf_counter()
    proc = subprocess.run([PYTHON, "-m", "matlab_cli"] + args,
                          cwd=ROOT, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=300)
    elapsed = round((time.perf_counter() - started) * 1000, 2)
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except ValueError as exc:
        raise SystemExit("非 JSON 输出：%s; stderr=%s" %
                         (exc, proc.stderr.decode("utf-8", "replace")[-500:]))
    return elapsed, proc.returncode, payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n", type=int, default=10)
    parser.add_argument("--cap-dir", default=os.path.join(ROOT, "mfunctions"))
    opts = parser.parse_args()
    if opts.n < 2:
        parser.error("--n 必须 >= 2")
    env = _env()
    single_args = ["run", "add_numbers", "--args", '{"a":1,"b":2}',
                   "--cap-dir", opts.cap_dir]
    _ms, code, warm = _run(single_args, env)
    if code != 0 or not warm.get("ok"):
        raise SystemExit("预热失败：exit=%s error=%s" % (code, warm.get("error")))
    calls = [{"name": "add_numbers", "args": {"a": i, "b": 2}}
             for i in range(opts.n)]
    batch_args = ["run", "--batch", json.dumps(calls),
                  "--cap-dir", opts.cap_dir]
    # 两种顺序各先跑一次不计样本，吸收首次路径差异。
    _run(batch_args, env)
    single_ms, batch_ms = [], []
    for call in calls:
        args = json.dumps(call["args"], separators=(",", ":"))
        elapsed, code, payload = _run(
            ["run", call["name"], "--args", args,
             "--cap-dir", opts.cap_dir], env)
        single_ms.append(elapsed)
        if code != 0 or not payload.get("ok"):
            raise SystemExit("逐条调用失败：exit=%s payload=%s" % (code, payload))
    elapsed, code, payload = _run(batch_args, env)
    batch_ms.append(elapsed)
    results = (payload.get("output") or {}).get("results") or []
    if code != 0 or not payload.get("ok") or len(results) != opts.n:
        raise SystemExit("批量调用失败：exit=%s payload=%s" % (code, payload))
    for i, item in enumerate(results):
        if (item.get("index") != i or not item.get("ok")
                or item.get("code") is not None or item.get("exit_code") != 0):
            raise SystemExit("批量第 %d 项失败：%s" % (i, item))
        value = (item.get("output") or {}).get("value")
        if value != i + 2:
            raise SystemExit("批量第 %d 项结果不正确：%s" % (i, item))
    total = round(sum(single_ms), 2)
    out = {
        "n": opts.n, "python": PYTHON, "matlab_cli_home": env["MATLAB_CLI_HOME"],
        "sequential_wall_ms": {"total": total, "samples": single_ms,
                                "median": round(statistics.median(single_ms), 2)},
        "batch_wall_ms": {"total": batch_ms[0], "samples": batch_ms,
                           "median": round(statistics.median(batch_ms), 2)},
        "speedup": round(total / batch_ms[0], 2),
        "batch_results_ok": len(results),
        "batch_transport": (payload.get("provenance") or {}).get("batch_transport"),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

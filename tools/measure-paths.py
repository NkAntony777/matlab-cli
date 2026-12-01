# -*- coding: utf-8 -*-
"""Agent 真实调用路径的三条口径 + 会话生命周期端到端实测。

口径：
  A 独立进程·冷启动  —— 每个 CLI 进程自己起一份 MATLAB（无共享会话），Agent 的默认冷路径
  B 进程内·热调用    —— 同一进程内，附着到引擎后的第 2..N 次协议调用
  C 跨进程·附着      —— 新 CLI 进程附着到已在运行的共享会话（Agent 的快路径）
"""
import json, os, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
ENV = dict(os.environ)
ENV["PYTHONPATH"] = ROOT
OUT = {}


def med(xs):
    s = sorted(xs)
    return s[len(s) // 2] if s else None


def matlab_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq MATLAB.exe", "/NH", "/FO", "CSV"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    pids = []
    for line in out.stdout.decode("utf-8", "replace").splitlines():
        if "MATLAB.exe" in line and chr(34) in line:
            parts = line.split(chr(34) + "," + chr(34))
            if len(parts) > 1 and parts[1].strip().isdigit():
                pids.append(int(parts[1].strip()))
    return pids


def cli(args, timeout=300):
    t0 = time.perf_counter()
    p = subprocess.run([PY, "-m", "matlab_cli"] + args, env=ENV,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    wall = (time.perf_counter() - t0) * 1000.0
    return {"args": args, "exit": p.returncode, "wall_ms": round(wall, 1),
            "stdout": p.stdout.decode("utf-8", "replace"),
            "stderr": p.stderr.decode("utf-8", "replace")[:400]}


def summarize(name, samples):
    walls = [s["wall_ms"] for s in samples]
    d = {"n": len(samples), "median_ms": med(walls), "min_ms": min(walls),
         "max_ms": max(walls), "exits": sorted(set(s["exit"] for s in samples)),
         "samples_ms": walls}
    OUT[name] = d
    print("[%s] n=%d median=%.1f ms  min=%.1f max=%.1f exits=%s" %
          (name, d["n"], d["median_ms"], d["min_ms"], d["max_ms"], d["exits"]), flush=True)
    return d


print("=== 0. 基线 ===", flush=True)
base_pids = matlab_pids()
OUT["baseline_matlab_pids"] = base_pids
print("baseline MATLAB pids:", base_pids, flush=True)

print("=== A. 独立进程·冷启动（无共享会话，每次自起 MATLAB）===", flush=True)
A = []
for i in range(5):
    r = cli(["run", "add_numbers", "--args", '{"a":1,"b":2}'])
    A.append(r)
    OUT.setdefault("A_residual_after_each", []).append(matlab_pids())
    print("  A#%d exit=%d wall=%.0f ms residual=%s" % (i+1, r["exit"], r["wall_ms"], matlab_pids()), flush=True)
summarize("A_independent_process_cold", A)

print("=== 启动 detached 共享会话 ===", flush=True)
sr = cli(["session", "start", "--detached"], timeout=240)
print("  session start exit=%d wall=%.0f ms" % (sr["exit"], sr["wall_ms"]), flush=True)
OUT["session_start"] = {"exit": sr["exit"], "wall_ms": sr["wall_ms"], "stdout": sr["stdout"][:800]}
sname = None
try:
    sname = json.loads(sr["stdout"]).get("output", {}).get("session")
except Exception:
    pass
OUT["session_name"] = sname
pids_with_session = matlab_pids()
OUT["matlab_pids_with_session"] = pids_with_session
print("  session=%s  MATLAB pids=%s" % (sname, pids_with_session), flush=True)

print("=== B. 进程内·热调用（附着已有引擎，第 2..N 次）===", flush=True)
sys.path.insert(0, ROOT)
from matlab_cli.backends import make_backend
b = make_backend("engine", matlab_exe=None, driver_dir=os.path.join(ROOT, "matlab_cli", "matlab"),
                 cap_dir=os.path.join(ROOT, "mfunctions"), timeout=None)
t0 = time.perf_counter()
b.start()
OUT["B_attach_sec"] = round(time.perf_counter() - t0, 3)
OUT["B_attached_to"] = getattr(b, "attached_session", None)
t0 = time.perf_counter()
b.execute("run", "add_numbers", {"a": 1, "b": 2})
OUT["B_first_call_ms"] = round((time.perf_counter() - t0) * 1000, 3)
warm = []
for _ in range(30):
    t0 = time.perf_counter()
    b.execute("run", "add_numbers", {"a": 1, "b": 2})
    warm.append(round((time.perf_counter() - t0) * 1000, 3))
b.stop()
OUT["B_inprocess_warm_ms"] = {"n": len(warm), "median": med(warm), "min": min(warm), "max": max(warm),
                               "samples": warm}
print("  attach=%.3f s  first_call=%.1f ms  warm_median=%.3f ms" %
      (OUT["B_attach_sec"], OUT["B_first_call_ms"], med(warm)), flush=True)

print("=== C. 跨进程·附着（Agent 的快路径）===", flush=True)
C = []
for i in range(5):
    r = cli(["run", "add_numbers", "--args", '{"a":1,"b":2}'])
    C.append(r)
    OUT.setdefault("C_residual_after_each", []).append(matlab_pids())
    print("  C#%d exit=%d wall=%.0f ms residual=%s" % (i+1, r["exit"], r["wall_ms"], matlab_pids()), flush=True)
summarize("C_cross_process_attached", C)

print("=== D. 并发两个 CLI 调用打同一个共享会话 ===", flush=True)
t0 = time.perf_counter()
p1 = subprocess.Popen([PY, "-m", "matlab_cli", "run", "add_numbers", "--args", '{"a":1,"b":2}'],
                      env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
p2 = subprocess.Popen([PY, "-m", "matlab_cli", "run", "stats_summary", "--args", '{"values":[1,2,3]}'],
                      env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
o1, e1 = p1.communicate(timeout=300)
o2, e2 = p2.communicate(timeout=300)
OUT["D_concurrent"] = {"wall_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "exit1": p1.returncode, "exit2": p2.returncode,
                        "out1_ok": ('"ok": true' in o1.decode('utf-8', 'replace')),
                        "out2_ok": ('"ok": true' in o2.decode('utf-8', 'replace')),
                        "err1": e1.decode('utf-8', 'replace')[:300],
                        "err2": e2.decode('utf-8', 'replace')[:300]}
print("  concurrent wall=%.0f ms exits=(%s,%s) ok=(%s,%s)" %
      (OUT["D_concurrent"]["wall_ms"], p1.returncode, p2.returncode,
       OUT["D_concurrent"]["out1_ok"], OUT["D_concurrent"]["out2_ok"]), flush=True)
OUT["residual_after_concurrent"] = matlab_pids()

print("=== E. 停止会话并核对残留 ===", flush=True)
st = cli(["session", "stop", "--name", str(sname)], timeout=120)
OUT["session_stop"] = {"exit": st["exit"], "wall_ms": st["wall_ms"], "stdout": st["stdout"][:600]}
time.sleep(3)
OUT["residual_after_stop"] = matlab_pids()
print("  stop exit=%d  residual=%s" % (st["exit"], OUT["residual_after_stop"]), flush=True)

print("=== F. 会话清单与登记 ===", flush=True)
sl = cli(["session", "list"], timeout=60)
OUT["session_list_after_stop"] = sl["stdout"][:600]
gc = cli(["session", "gc"], timeout=120)
OUT["session_gc"] = gc["stdout"][:800]
OUT["residual_final"] = matlab_pids()
print("  final residual:", OUT["residual_final"], flush=True)

with open(os.path.join(ROOT, "artifacts", "paths_measurement.json"), "w", encoding="utf-8") as f:
    json.dump(OUT, f, ensure_ascii=False, indent=2, default=str)
print("=== PATHS MEASUREMENT DONE ===", flush=True)
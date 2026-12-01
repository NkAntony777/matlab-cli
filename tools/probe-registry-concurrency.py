"""Windows 登记表并发读/写探针（只操作显式私有 HOME 的子目录）。

replace：原始读句柄持有 sessions.json 时写方替换，复现 WinError 5。
stress ：N 个不协作原始读者持续读，M 个进程经 session.register 并发写。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable


def _worker(code, env, gate=None, ready=None):
    prefix = ["import os", "import time"]
    if ready:
        prefix.append("open(%r, 'w').close()" % ready)
    if gate:
        prefix.append("while not os.path.exists(%r): time.sleep(0.005)" % gate)
    body = "\n".join(prefix + [code])
    return subprocess.Popen([PYTHON, "-c", body], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _finish(proc):
    out, err = proc.communicate(timeout=60)
    return {"returncode": proc.returncode,
            "stdout": out.decode("utf-8", "replace"),
            "stderr": err.decode("utf-8", "replace")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("replace", "stress"), default="replace")
    parser.add_argument("--readers", type=int, default=4)
    parser.add_argument("--writers", type=int, default=4)
    parser.add_argument("--writes-per-writer", type=int, default=25)
    parser.add_argument("--hold-ms", type=int, default=600)
    opts = parser.parse_args()
    home = os.environ.get("MATLAB_CLI_HOME")
    if not home or "matlab-cli" not in os.path.basename(home).lower():
        parser.error("必须显式设置名称含 matlab-cli 的私有 MATLAB_CLI_HOME")
    os.makedirs(home, exist_ok=True)
    work = tempfile.mkdtemp(prefix="registry-probe-", dir=home)
    env = dict(os.environ)
    env["MATLAB_CLI_HOME"] = work
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    procs = []
    try:
        init = _worker("from matlab_cli import session; session._save([])", env)
        procs.append(init)
        init_result = _finish(init)
        if init_result["returncode"]:
            raise SystemExit("初始化失败：%s" % init_result)
        gate = os.path.join(work, "gate")
        started = time.perf_counter()
        if opts.mode == "replace":
            reader_code = (
                "import time\n"
                "from matlab_cli import session\n"
                "f=open(session.registry_path(),'r',encoding='utf-8')\n"
                "f.read()\n"
                "time.sleep(%f)\n"
                "f.close()" % (opts.hold_ms / 1000.0)
            )
            writer_code = (
                "import json\n"
                "from matlab_cli import session\n"
                "session._save([{'session':'MATLAB_PROBE','ready':True}])\n"
                "print(json.dumps({'ok':True}))"
            )
            reader = _worker(reader_code, env, gate)
            writer = _worker(writer_code, env, gate)
            procs.extend([reader, writer])
            open(gate, "w").close()
            results = [_finish(reader), _finish(writer)]
            elapsed = round((time.perf_counter() - started) * 1000, 2)
            out = {"mode": opts.mode, "elapsed_ms": elapsed,
                  "reader": results[0], "writer": results[1]}
            ok = results[1]["returncode"] == 0
        else:
            ready_paths = []
            for i in range(opts.readers):
                ready = os.path.join(work, "reader-ready-%d" % i)
                ready_paths.append(ready)
                reader_code = (
                    "import time\n"
                    "from matlab_cli import session\n"
                    "end=time.time()+2.0\n"
                    "count=0\n"
                    "while time.time()<end:\n"
                    " try:\n"
                    "  f=open(session.registry_path(),'r',encoding='utf-8')\n"
                    "  f.read()\n"
                    "  f.close()\n"
                    "  count+=1\n"
                    " except PermissionError:\n"
                    "  time.sleep(0.001)\n"
                    "  continue\n"
                    " time.sleep(0.001)\n"
                    "print(count)"
                )
                procs.append(_worker(reader_code, env, gate, ready))
            for i in range(opts.writers):
                ready = os.path.join(work, "writer-ready-%d" % i)
                ready_paths.append(ready)
                writer_code = (
                    "from matlab_cli import session\n"
                    "for j in range(%d): session.register('W-%d-%%d' %% j)"
                    % (opts.writes_per_writer, i)
                )
                procs.append(_worker(writer_code, env, gate, ready))
            deadline = time.time() + 20
            while not all(os.path.exists(p) for p in ready_paths):
                if time.time() >= deadline:
                    raise SystemExit("worker 就绪超时")
                time.sleep(0.01)
            open(gate, "w").close()
            results = [_finish(p) for p in procs[1:]]
            elapsed = round((time.perf_counter() - started) * 1000, 2)
            verify_code = (
                "import json\n"
                "from matlab_cli import session\n"
                "items=session.list_registered()\n"
                "print(json.dumps({'count':len(items),"
                "'unique':len({i['session'] for i in items})}))"
            )
            final = _finish(_worker(verify_code, env))
            failed = sum(r["returncode"] != 0 for r in results)
            out = {"mode": opts.mode, "elapsed_ms": elapsed,
                  "workers": results, "failed_workers": failed, "final": final}
            ok = failed == 0 and final["returncode"] == 0
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
import io, json, os, statistics, sys, time, traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ART = os.path.join(os.path.dirname(HERE), 'artifacts')
CASES = json.load(open(os.path.join(HERE, 'probe_cases.json'), encoding='utf-8'))
OUT = {}

def rec(k, v):
    OUT[k] = v
    print('[' + k + '] ' + json.dumps(v, ensure_ascii=False, default=str)[:600], flush=True)

def dump():
    with open(os.path.join(ART, 'engine_probe.json'), 'w', encoding='utf-8') as f:
        json.dump(OUT, f, ensure_ascii=False, indent=2, default=str)

import matlab.engine as engmod
rec('import_ok', True)
rec('find_matlab_before', list(engmod.find_matlab()))

t0 = time.perf_counter()
try:
    eng = engmod.start_matlab()
    rec('cold_start_sec', round(time.perf_counter() - t0, 3))
except Exception as e:
    rec('cold_start_error', {'type': type(e).__name__, 'msg': str(e)[:800]})
    print(traceback.format_exc()[-1500:], flush=True)
    dump()
    sys.exit(2)

lat = []
for i in range(30):
    a = time.perf_counter()
    eng.sqrt(42.0)
    lat.append((time.perf_counter() - a) * 1000)
rec('warm_sqrt_ms', {'n': len(lat), 'min': round(min(lat),2), 'median': round(statistics.median(lat),2), 'mean': round(statistics.mean(lat),2), 'max': round(max(lat),2), 'all':[round(x,2) for x in lat]})

lat2 = []
for i in range(20):
    a = time.perf_counter()
    eng.eval('magic(4)')
    lat2.append((time.perf_counter() - a) * 1000)
rec('warm_eval_magic_ms', {'n': len(lat2), 'median': round(statistics.median(lat2),2), 'min': round(min(lat2),2), 'max': round(max(lat2),2)})

rows = []
for c in CASES['types']:
    row = {'case': c['case'], 'code': c['code']}
    try:
        val = eng.eval(c['code'])
        row['py_type'] = type(val).__name__
        row['module'] = type(val).__module__
        try:
            row['repr'] = repr(val)[:200]
        except Exception:
            row['repr'] = '<repr failed>'
        try:
            row['json_default'] = json.dumps(val, default=lambda o: '<' + type(o).__name__ + '>')[:220]
        except Exception as e:
            row['json_default'] = 'FAIL ' + str(e)[:160]
    except Exception as e:
        row['py_type'] = 'RAISED'
        row['exc_type'] = type(e).__name__
        row['exc_msg'] = str(e)[:300]
    rows.append(row)
rec('type_matrix', rows)

je = []
for c in CASES['types']:
    row = {'case': c['case']}
    try:
        row['jsonencode'] = str(eng.eval('jsonencode(' + c['code'] + ')'))[:240]
    except Exception as e:
        row['jsonencode'] = 'RAISED ' + type(e).__name__ + ': ' + str(e)[:200]
    je.append(row)
rec('matlab_jsonencode_matrix', je)

erows = []
for c in CASES['errors']:
    row = {'case': c['case'], 'code': c['code']}
    try:
        eng.eval(c['code'])
        row['raised'] = False
    except Exception as e:
        row['raised'] = True
        row['exc_type'] = type(e).__name__
        row['exc_module'] = type(e).__module__
        row['exc_str'] = str(e)[:500]
        row['exc_args'] = [str(a)[:250] for a in getattr(e, 'args', [])]
        row['dict_keys'] = sorted(list(e.__dict__.keys())) if hasattr(e, '__dict__') else []
        for attr in ('identifier', 'message', 'stack', 'detail'):
            if hasattr(e, attr):
                row['attr_' + attr] = str(getattr(e, attr))[:260]
    erows.append(row)
rec('exception_matrix', erows)

crows = []
for c in CASES['console']:
    row = {'case': c['case']}
    buf = io.StringIO()
    try:
        eng.eval(c['code'], stdout=buf)
        cap = buf.getvalue()
        row['captured_repr'] = repr(cap)[:240]
        row['has_cjk'] = any('\u4e00' <= ch <= '\u9fff' for ch in cap)
        row['has_replacement'] = '\ufffd' in cap
    except Exception as e:
        row['error'] = type(e).__name__ + ': ' + str(e)[:220]
    crows.append(row)
rec('console_capture', crows)

arows = {}
try:
    fut = eng.eval('magic(6)', background=True)
    arows['future_type'] = type(fut).__name__
    arows['future_dir'] = [d for d in dir(fut) if not d.startswith('_')]
    arows['result_type'] = type(fut.result()).__name__
except Exception as e:
    arows['error'] = type(e).__name__ + ': ' + str(e)[:300]
rec('async_api', arows)

try:
    eng.workspace['probeVar'] = 123.5
    rec('workspace_roundtrip', repr(eng.workspace['probeVar'])[:120])
except Exception as e:
    rec('workspace_error', str(e)[:220])

try:
    rec('shareEngine_return', str(eng.shareEngine())[:200])
    rec('find_after_share', list(engmod.find_matlab()))
except Exception as e:
    rec('share_error', type(e).__name__ + ': ' + str(e)[:400])

rec('matlab_version', str(eng.eval('version'))[:80])
rec('matlab_release', str(eng.eval('version(''-release'')'))[:80])
rec('license_test', str(eng.eval('license(''test'',''MATLAB'')'))[:80])

dump()
print('=== ENGINE PROBE DONE ===', flush=True)
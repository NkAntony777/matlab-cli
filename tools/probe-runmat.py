#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""RunMat 能力探针：逐条实测 RunMat v0.7.2 支持什么、**不支持**什么。

用法：
    python tools/probe-runmat.py [--exe PATH] [--outdir artifacts/runmat]

每个探针是一个独立的小 .m 脚本，跑在**自己的临时目录**里（互不污染），
stdout / stderr / 退出码原样落到 artifacts/runmat/probe-<name>.txt。
探针源文本也一并写进证据文件，方便复核。

这个工具的结论直接决定了后端的数据通道设计（见
matlab_cli/backends/runmat.py 的模块 docstring）。
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_OUT = os.path.join(ROOT, "artifacts", "runmat")
#: 默认安装位置：优先取环境变量，其次用后端模块里的默认常量
ENV_VAR = "MATLAB_CLI_RUNMAT"
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
try:
    from matlab_cli.backends.runmat import DEFAULT_EXE
except Exception:  # pragma: no cover - 仅在脱离仓库单独运行时兜底
    DEFAULT_EXE = "runmat.exe"


# ---------------------------------------------------------------------------
# 探针目录：(name, 结论, .m 源)
# ---------------------------------------------------------------------------
PROBES = [
    ("basics", "基础执行：disp / 算术 / 变量", """
disp('hello');
x = 1 + 2;
disp(x);
"""),

    ("json-encode-decode", "jsonencode / jsondecode 是否可用（决定数据通道）", """
try
  j = jsonencode(struct('a', 1, 'b', 'x'));
  disp(['JSONENCODE_OK: ', j]);
catch e
  disp(['JSONENCODE_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  d = jsondecode('{"a":1,"b":[1,2,3],"c":"hi","t":true,"n":null}');
  disp(['JSONDECODE_OK: ', class(d), ' a=', mat2str(d.a), ' b=', mat2str(d.b), ...
        ' c=', d.c, ' t=', class(d.t), ' n_empty=', num2str(isempty(d.n))]);
catch e
  disp(['JSONDECODE_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("file-io", "fopen/fwrite/fread + native2unicode/unicode2native（UTF-8 文件通道）", """
try
  fid = fopen('io_test.txt', 'w');
  fwrite(fid, unicode2native('hello UTF-8', 'UTF-8'), 'uint8');
  fclose(fid);
  fid = fopen('io_test.txt', 'r');
  b = fread(fid, Inf, '*uint8');
  fclose(fid);
  disp(['FILEIO_OK: n=', num2str(numel(b)), ' ', native2unicode(reshape(b, 1, numel(b)), 'UTF-8')]);
catch e
  disp(['FILEIO_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  disp(['NATIVE2UNICODE_OK: ', native2unicode(uint8([104 105]), 'UTF-8')]);
catch e
  disp(['NATIVE2UNICODE_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("evalc-evalin-assignin", "evalc / evalin / assignin（控制台捕获与工作区）", """
try
  o = evalc('disp(7)');
  disp(['EVALC_OK: <', char(o), '>']);
catch e
  disp(['EVALC_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  assignin('base', 'bv', 11);
  disp(['ASSIGNIN_OK: ', num2str(evalin('base', 'bv'))]);
catch e
  disp(['ASSIGNIN_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  o = evalc('evalin(\'\'base\'\', \'\'disp(3);\'\');');
  disp(['EVALC_EVALIN_OK: <', char(o), '>']);
catch e
  disp(['EVALC_EVALIN_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  o = evalc('evalin(\'\'base\'\', \'\'x = 5;\'\');');
  disp(['EVALC_EVALIN_ASSIGN_OK: <', char(o), '>']);
catch e
  disp(['EVALC_EVALIN_ASSIGN_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("evalc-scope", "evalc 内赋值到**当前作用域**是否可用", """
try
  o = evalc('q = 41 + 1; disp(q);');
  disp(['EVALC_LOCAL_ASSIGN_OK: <', char(o), '> q=', num2str(q)]);
catch e
  disp(['EVALC_LOCAL_ASSIGN_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("types-basic", "isa/isnumeric/islogical/ischar/iscell/isstruct/strcmp 等基础判定", """
try
  disp(['ISA_STRING: ', num2str(isa(string('a'), 'string'))]);
  disp(['ISA_TABLE: ', num2str(isa(1, 'table'))]);
  disp(['ISNUMERIC: ', num2str(isnumeric(1))]);
  disp(['ISLOGICAL: ', num2str(islogical(true))]);
  disp(['ISCHAR: ', num2str(ischar('a'))]);
  disp(['ISCELL: ', num2str(iscell({1}))]);
  disp(['ISSTRUCT: ', num2str(isstruct(struct('a', 1)))]);
  disp(['ISREAL: ', num2str(isreal(1))]);
  disp(['STRCMP: ', num2str(strcmp('a', 'a'))]);
  disp(['ISVARNAME: ', num2str(isvarname('abc'))]);
  disp(['ISOBJECT: ', num2str(isobject(struct('a', 1)))]);
  disp(['ISSPARSE: ', num2str(issparse(sparse([1 2; 3 4])))]);
catch e
  disp(['TYPES_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("missing-functions", "**缺失**的关键函数（MATLAB 有、RunMat 没有）", """
try
  v = struct2cell(struct('a', 1));
  disp(['STRUCT2CELL_OK: ', num2str(numel(v))]);
catch e
  disp(['STRUCT2CELL_MISSING: ', e.identifier, ' | ', e.message]);
end
try
  v = isprop(struct('a', 1), 'a');
  disp(['ISPROP_OK: ', num2str(v)]);
catch e
  disp(['ISPROP_MISSING: ', e.identifier, ' | ', e.message]);
end
try
  v = categories(categorical({'a'}));
  disp(['CATEGORIES_OK: ', num2str(numel(v))]);
catch e
  disp(['CATEGORIES_MISSING: ', e.identifier, ' | ', e.message]);
end
try
  v = char(datetime(2024, 1, 2), 'yyyy-mm-dd');
  disp(['DATETIME_CHAR_OK: ', v]);
catch e
  disp(['DATETIME_CHAR_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("whos-who", "whos vs who（工作区捕获能力）", """
assignin('base', 'wv', [1 2 3]);
assignin('base', 'ws', 'txt');
try
  vars = evalin('base', 'whos');
  disp(['WHOS_CLASS: ', class(vars), ' size=', mat2str(size(vars))]);
  disp(vars);
catch e
  disp(['WHOS_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  w = who;
  disp(['WHO_CLASS: ', class(w), ' n=', num2str(numel(w))]);
  for k = 1:numel(w)
    disp(['   ', char(w{k})]);
  end
catch e
  disp(['WHO_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("error-model", "try/catch、err.identifier、err.stack", """
try
  error('mc:unsupported', 'custom id');
catch e
  disp(['ERR_ID: ', e.identifier, ' msg=', e.message]);
  if isfield(e, 'stack')
    disp(['ERR_HAS_STACK: ', num2str(numel(e.stack))]);
  else
    disp('ERR_NO_STACK_FIELD');
  end
end
try
  error('plain message');
catch e
  disp(['ERR_DEFAULT_ID: ', e.identifier]);
end
try
  nosuchfunc(1);
catch e
  disp(['ERR_UNDEF_FN_CAUGHT: ', e.identifier]);
end
"""),

    ("undefined-variable-fatal", "未定义**变量**（不是函数）是否致命", """
disp('BEFORE');
try
  v = computer;
catch e
  disp(['CAUGHT: ', e.identifier]);
end
disp('AFTER');
"""),

    ("function-handles", "函数句柄", """
try
  fh = @sin;
  disp(['FUNHANDLE_OK: ', num2str(fh(0))]);
catch e
  disp(['FUNHANDLE_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("subfunctions", "脚本内的局部函数（subfunction）", """
disp('script body');
rv = mylocal(3);
disp(['SUBFUNC_OK: ', num2str(rv)]);
function y = mylocal(x)
  y = x + 10;
end
"""),

    ("cross-file", "addpath 后调用另一个 .m 文件里的函数", """
try
  v = probe_helper(21);
  disp(['CROSSFILE_OK: ', num2str(v)]);
catch e
  disp(['CROSSFILE_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("nonascii", "非 ASCII 路径 / 源码 / 文件内容", """
try
  addpath('中文目录');
  v = cn_helper(5);
  disp(['CN_FUNC_OK: ', num2str(v)]);
catch e
  disp(['CN_FUNC_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  o = evalc('run(\'\'中文目录/cn_script.m\'\');');
  disp(['CN_SCRIPT_OK: <', char(o), '>']);
catch e
  disp(['CN_SCRIPT_FAIL: ', e.identifier, ' | ', e.message]);
end
try
  fid = fopen('中文数据.txt', 'w');
  fwrite(fid, unicode2native('中文内容', 'UTF-8'), 'uint8');
  fclose(fid);
  fid = fopen('中文数据.txt', 'r');
  b = fread(fid, Inf, '*uint8');
  fclose(fid);
  disp(['CN_FILE_OK: ', native2unicode(reshape(b, 1, numel(b)), 'UTF-8')]);
catch e
  disp(['CN_FILE_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("encoder-semantics", "编码语义：NaN/Inf、cell、struct 数组、string 数组", """
try
  disp(['NAN: ', jsonencode(struct('x', NaN))]);
  disp(['INF: ', jsonencode(struct('x', Inf))]);
catch e
  disp(['NONFINITE_FAIL: ', e.identifier]);
end
try
  s = struct(); s.f = {1, 2}; s.g = 'x';
  disp(['FIELDCELL: ', jsonencode(s)]);
catch e
  disp(['FIELDCELL_FAIL: ', e.identifier]);
end
try
  arr = struct('f', {1, 2});
  disp(['STRUCT_ARRAY_NESTED: ', jsonencode(arr)]);
  c = {arr(1), arr(2)};
  disp(['STRUCT_ARRAY_AS_CELL: ', jsonencode(c)]);
catch e
  disp(['SARRAY_FAIL: ', e.identifier]);
end
try
  disp(['STRING_ARRAY: ', jsonencode(string({'a', 'b'}))]);
catch e
  disp(['STRING_ARRAY_FAIL: ', e.identifier]);
end
try
  disp(['EMPTY_CELL: ', jsonencode(cell(0, 0))]);
catch e
  disp(['EMPTY_CELL_FAIL: ', e.identifier]);
end
"""),

    ("decode-shape", "jsondecode 的形状与**字段顺序**（MATLAB 对照点）", """
d = jsondecode('{"b":2,"a":1,"c":3}');
fn = fieldnames(d);
for k = 1:numel(fn)
  disp(['FIELD ', fn{k}]);
end
d2 = jsondecode('{"arr":[1,2,3]}');
disp(['ARR_SIZE: ', mat2str(size(d2.arr))]);
d3 = jsondecode('{"m":[[1,2],[3,4]]}');
disp(['MAT_SIZE: ', mat2str(size(d3.m))]);
"""),

    ("version", "version / version('-release') / matlabroot", """
try
  disp(['VERSION: ', char(version)]);
catch e
  disp(['VERSION_FAIL: ', e.identifier]);
end
try
  disp(['RELEASE: ', char(version('-release'))]);
catch e
  disp(['RELEASE_FAIL: ', e.identifier]);
end
try
  disp(['ROOT: ', char(matlabroot)]);
catch e
  disp(['ROOT_FAIL: ', e.identifier]);
end
"""),

    ("loop-continue-in-catch", "**已知 RunMat 缺陷**：catch 块里的 continue 会吞掉循环体余下部分", """
names = {'aa', 'bb'};
for k = 1:numel(names)
  disp(['--BODY--', names{k}]);
  try
    x = evalin('base', [names{k} ';']);
  catch
    continue;
  end
  disp(['--AFTER--', names{k}]);
end
disp('--END--');
"""),

    ("directory-eager-compile", "解析一个函数会编译它所在目录下的**全部** .m 文件", """
addpath('.');
try
  y = good_fn(2, 40);
  disp(['DIR_COMPILE_OK: ', num2str(y)]);
catch e
  disp(['DIR_COMPILE_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),

    ("evalin-echo", "evalin/eval 对**表达式**求值会把 ans = ... 打到 stdout（末尾加 ; 可抑制）", """
assignin('base', 'evv', 42);
v1 = evalin('base', 'evv');
disp(['--NO-SEMI-- v=', num2str(v1)]);
v2 = evalin('base', 'evv;');
disp(['--SEMI-- v=', num2str(v2)]);
"""),

    ("feval-dynamic", "feval 配动态函数名 + cell 展开（后端实际用的调用形态）", """
addpath('.');
vals = {2, 3};
target = 'good_fn';
try
  y = feval(target, vals{:});
  disp(['FEVAL_DYNAMIC_OK: ', num2str(y)]);
catch e
  disp(['FEVAL_DYNAMIC_FAIL: ', e.identifier, ' | ', e.message]);
end
"""),
]

# 跨文件探针需要的伴随文件
HELPERS = {
    "probe_helper.m": "function y = probe_helper(x)\n  y = x * 2;\nend\n",
    "good_fn.m": "function y = good_fn(a, b)\n  y = a + b;\nend\n",
    "broken_sibling.m": "function y = broken_sibling(a)\n  y = never_assigned_xyz;\nend\n",
    "\u4e2d\u6587\u76ee\u5f55/cn_helper.m": "function y = cn_helper(x)\n  y = x + 100;\nend\n",
    "\u4e2d\u6587\u76ee\u5f55/cn_script.m": "disp('script ran with \u4e2d\u6587');\nsv = 7;\n",
}


def find_exe(explicit):
    if explicit:
        return explicit
    env = os.environ.get(ENV_VAR)
    if env:
        return env
    if os.path.exists(DEFAULT_EXE):
        return DEFAULT_EXE
    return shutil.which("runmat.exe") or shutil.which("runmat")


def run_one(exe, name, verdict, source, workdir):
    d = os.path.join(workdir, name)
    os.makedirs(d, exist_ok=True)
    for rel, body in HELPERS.items():
        p = os.path.join(d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
    script = os.path.join(d, "probe.m")
    with open(script, "w", encoding="utf-8", newline="\n") as f:
        f.write(source.lstrip("\n"))
    try:
        proc = subprocess.run([exe, script], cwd=d, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=120)
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:  # pragma: no cover - 诊断用
        rc, out, err = -1, b"", str(exc).encode("utf-8", "replace")
    body = []
    body.append("=" * 78)
    body.append("PROBE   : %s" % name)
    body.append("VERDICT : %s" % verdict)
    body.append("EXE     : %s" % exe)
    body.append("EXIT    : %s" % rc)
    body.append("=" * 78)
    body.append("--- source ---")
    body.append(source.lstrip("\n").rstrip())
    body.append("--- stdout ---")
    body.append(out.decode("utf-8", "replace").rstrip() or "(empty)")
    body.append("--- stderr ---")
    body.append(err.decode("utf-8", "replace").rstrip() or "(empty)")
    body.append("")
    return "\n".join(body)


def main(argv=None):
    ap = argparse.ArgumentParser(description="RunMat \u80fd\u529b\u63a2\u9488")
    ap.add_argument("--exe", default=None)
    ap.add_argument("--outdir", default=DEFAULT_OUT)
    args = ap.parse_args(argv)
    exe = find_exe(args.exe)
    if not exe or not os.path.exists(exe):
        sys.stderr.write("\u627e\u4e0d\u5230 runmat.exe\uff08\u7528 --exe \u6307\u5b9a\uff0c\u6216\u8bbe %s\uff09\n" % ENV_VAR)
        return 2
    os.makedirs(args.outdir, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="runmat-probe-")
    written = []
    try:
        for name, verdict, source in PROBES:
            text = run_one(exe, name, verdict, source, workdir)
            path = os.path.join(args.outdir, "probe-%s.txt" % name)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            written.append(path)
            print("[probe] %-26s -> %s" % (name, os.path.relpath(path, ROOT)))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print("\n%d \u4e2a\u63a2\u9488\u8bc1\u636e\u5df2\u5199\u5165 %s" % (len(written), args.outdir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

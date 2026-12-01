#!/usr/bin/env node
/**
 * matlab-cli npm 启动器（纯 Node 内置模块，无第三方依赖）。
 *
 * 职责边界（刻意收窄）：
 *   - 只做两件事：找一个可用的 Python、把它跑起来。
 *   - MATLAB 装没装、有没有许可、后端可不可用，一律由 matlab-cli doctor
 *     报（它已有 matlab-exe / matlab-license / engine-backend 三态降级）。
 *     这里不再另造一套 MATLAB 检测口径，避免与 doctor 分叉。
 *
 * Python 查找顺序：MATLAB_CLI_PYTHON -> python3 -> python -> py -3
 * 找不到就报「缺 Python」并给出安装指引；绝不自动安装。
 */

'use strict';

const { spawnSync } = require('child_process');
const path = require('path');

const PKG_ROOT = path.resolve(__dirname, '..');

// 与 pyproject.toml 的 requires-python 保持一致（>=3.9）。
const MIN_PYTHON = [3, 9];

// Python 依赖（与 pyproject.toml [project].dependencies 一致）。
// 逐条给可复制的 pip 命令，不自动安装。
const REQUIRED_DEPS = [
  { module: 'mcp', spec: 'mcp>=2.3.0,<3', why: 'MCP（stdio）出口需要' },
  { module: 'jsonschema', spec: 'jsonschema>=4.26.0,<5', why: '契约自校验需要' },
];

function fail(title, lines, code) {
  process.stderr.write('\n[matlab-cli] ' + title + '\n');
  for (const line of lines) {
    process.stderr.write('  ' + line + '\n');
  }
  process.stderr.write('\n');
  process.exit(code);
}

function warn(title, lines) {
  process.stderr.write('\n[matlab-cli] ' + title + '\n');
  for (const line of lines) {
    process.stderr.write('  ' + line + '\n');
  }
  process.stderr.write('\n');
}

/** 跑一条命令看它能不能用（不打印它的输出）。 */
function probePython(argv) {
  try {
    const r = spawnSync(argv[0], argv.slice(1), {
      encoding: 'utf8',
      windowsHide: true,
      timeout: 20000,
    });
    return r.status === 0 || (r.status === null && !r.error);
  } catch (e) {
    return false;
  }
}

/** 取 Python 版本号 [major, minor]；拿不到返回 null。 */
function pythonVersion(python) {
  const code =
    'import sys;print(str(sys.version_info[0]) + "." + str(sys.version_info[1]))';
  try {
    const r = spawnSync(python.cmd, python.prefix.concat(['-c', code]), {
      encoding: 'utf8',
      windowsHide: true,
      timeout: 20000,
    });
    if (r.status !== 0 || !r.stdout) return null;
    const m = /(\d+)\.(\d+)/.exec(r.stdout);
    if (!m) return null;
    return [parseInt(m[1], 10), parseInt(m[2], 10)];
  } catch (e) {
    return null;
  }
}

function versionTooOld(v) {
  if (v[0] !== MIN_PYTHON[0]) return v[0] < MIN_PYTHON[0];
  return v[1] < MIN_PYTHON[1];
}

/** 查找可用的 Python；返回 {cmd, prefix} 或 null。 */
function whichPython() {
  const explicit = process.env.MATLAB_CLI_PYTHON;
  if (explicit && explicit.trim()) {
    const cmd = explicit.trim();
    if (!probePython([cmd, '--version'])) {
      fail('MATLAB_CLI_PYTHON 指向的 Python 不可用：' + cmd, [
        '该环境变量应当指向一个可执行的 Python 解释器。',
        '检查路径拼写，或先单独跑一次 ' + cmd + ' --version 看它是否可用。',
      ], 4);
    }
    return { cmd: cmd, prefix: [] };
  }
  for (const cmd of ['python3', 'python']) {
    if (probePython([cmd, '--version'])) return { cmd: cmd, prefix: [] };
  }
  if (process.platform === 'win32' && probePython(['py', '-3', '--version'])) {
    return { cmd: 'py', prefix: ['-3'] };
  }
  return null;
}

/** 检查 Python 依赖；返回缺失项列表。 */
function missingDeps(python) {
  const mods = REQUIRED_DEPS.map((d) => d.module);
  const code =
    'import importlib.util as u,sys,json;' +
    'print(json.dumps({m: (u.find_spec(m) is not None) for m in sys.argv[1:]}))';
  try {
    const r = spawnSync(python.cmd, python.prefix.concat(['-c', code, ...mods]), {
      encoding: 'utf8',
      windowsHide: true,
      timeout: 30000,
    });
    if (r.status !== 0 || !r.stdout) return [];
    const found = JSON.parse(r.stdout.trim());
    return REQUIRED_DEPS.filter((d) => !found[d.module]);
  } catch (e) {
    return [];
  }
}

function main() {
  const python = whichPython();
  if (!python) {
    fail('没有找到可用的 Python。', [
      '本工具需要 Python ' + MIN_PYTHON.join('.') + ' 或更高版本。',
      '',
      'Windows：',
      '  1) 从 https://www.python.org/downloads/ 安装（勾选 Add python.exe to PATH）',
      '  2) 或用 winget： winget install Python.Python.3.12',
      '  3) 已装但不在 PATH：把 MATLAB_CLI_PYTHON 指向它，例如',
      '     set MATLAB_CLI_PYTHON=C:\\path\\to\\python.exe',
      '     （PowerShell：$env:MATLAB_CLI_PYTHON="C:\\path\\to\\python.exe"）',
      '',
      'macOS / Linux：',
      '  - macOS：brew install python3，或 https://www.python.org/downloads/',
      '  - Debian/Ubuntu：sudo apt install python3 python3-venv',
      '  - Fedora/RHEL：sudo dnf install python3',
      '',
      '本工具不会自动安装 Python。',
    ], 4);
  }

  const version = pythonVersion(python);
  if (version && versionTooOld(version)) {
    fail('Python 版本过低：' + version.join('.') + '（需要 >= ' + MIN_PYTHON.join('.') + '）', [
      '请升级 Python，或用 MATLAB_CLI_PYTHON 指向一个更高版本的解释器。',
    ], 4);
  }

  // 依赖缺失**不阻断**核心命令（doctor / list / run / script / session / bench / schema
  // 只用标准库），但要给出可复制的下一步命令；只有 MCP 出口才真的需要 mcp。
  const missing = missingDeps(python);
  if (missing.length) {
    const lines = ['以下 Python 依赖未安装（未自动安装）。按需执行：', ''];
    for (const dep of missing) {
      lines.push('  # ' + dep.why + ' ' + dep.module);
      lines.push('  python -m pip install "' + dep.spec + '"');
      lines.push('');
    }
    lines.push('核心命令不受影响；只有 MCP 出口与契约自校验需要上面这些依赖。');
    warn('部分 Python 依赖缺失', lines);
  }

  // 运行随包源码：把包根放进 PYTHONPATH，Python 从 tarball 根的 matlab_cli/ 导入。
  const env = Object.assign({}, process.env);
  const sep = process.platform === 'win32' ? ';' : ':';
  env.PYTHONPATH = env.PYTHONPATH ? PKG_ROOT + sep + env.PYTHONPATH : PKG_ROOT;
  // 抑制 SyntaxWarning：随包源码里的模块文档字符串含反斜杠路径，首次编译时
  // CPython 会往 stderr 打一行告警（内容是源码里的路径），对 npm 用户是噪音。
  // 只影响本包自己的模块编译，不影响 MATLAB 侧行为与退出码。
  env.PYTHONWARNINGS = env.PYTHONWARNINGS
    ? env.PYTHONWARNINGS + ',ignore::SyntaxWarning'
    : 'ignore::SyntaxWarning';

  const args = python.prefix.concat(['-m', 'matlab_cli', ...process.argv.slice(2)]);
  const r = spawnSync(python.cmd, args, {
    stdio: 'inherit',
    env: env,
    windowsHide: true,
  });

  if (r.error) {
    fail('无法启动 Python：' + r.error.message, [
      '请确认 ' + python.cmd + ' 可执行。',
    ], 4);
  }
  if (r.signal) {
    process.exit(1);
  }
  process.exit(r.status === null ? 1 : r.status);
}

main();

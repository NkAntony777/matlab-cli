#!/usr/bin/env node
/**
 * matlab-cli 的 MCP（stdio）出口启动器。
 *
 * 与 bin/matlab-cli.js 用同一套 Python 发现逻辑，区别只在启动的模块：
 * 这里是 matlab_cli.mcp_server（stdio 传输），它**确实需要** mcp 包，
 * 所以这里把 mcp 缺失当作硬失败（其余命令不受影响）。
 */

'use strict';

const { spawnSync } = require('child_process');
const path = require('path');

const PKG_ROOT = path.resolve(__dirname, '..');
const MIN_PYTHON = [3, 9];
const MCP_SPEC = 'mcp>=2.3.0,<3';

function fail(title, lines, code) {
  process.stderr.write('\n[matlab-cli-mcp] ' + title + '\n');
  for (const line of lines) {
    process.stderr.write('  ' + line + '\n');
  }
  process.stderr.write('\n');
  process.exit(code);
}

function probePython(argv) {
  try {
    const r = spawnSync(argv[0], argv.slice(1), {
      encoding: 'utf8', windowsHide: true, timeout: 20000,
    });
    return r.status === 0 || (r.status === null && !r.error);
  } catch (e) {
    return false;
  }
}

function pythonVersion(python) {
  const code =
    'import sys;print(str(sys.version_info[0]) + "." + str(sys.version_info[1]))';
  try {
    const r = spawnSync(python.cmd, python.prefix.concat(['-c', code]), {
      encoding: 'utf8', windowsHide: true, timeout: 20000,
    });
    if (r.status !== 0 || !r.stdout) return null;
    const m = /(\d+)\.(\d+)/.exec(r.stdout);
    return m ? [parseInt(m[1], 10), parseInt(m[2], 10)] : null;
  } catch (e) {
    return null;
  }
}

function whichPython() {
  const explicit = process.env.MATLAB_CLI_PYTHON;
  if (explicit && explicit.trim()) {
    const cmd = explicit.trim();
    if (!probePython([cmd, '--version'])) {
      fail('MATLAB_CLI_PYTHON 指向的 Python 不可用：' + cmd, [
        '该环境变量应当指向一个可执行的 Python 解释器。',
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

function hasMcp(python) {
  const code = 'import importlib.util as u;print(u.find_spec("mcp") is not None)';
  try {
    const r = spawnSync(python.cmd, python.prefix.concat(['-c', code]), {
      encoding: 'utf8', windowsHide: true, timeout: 30000,
    });
    return r.status === 0 && String(r.stdout).trim() === 'True';
  } catch (e) {
    return false;
  }
}

function main() {
  const python = whichPython();
  if (!python) {
    fail('没有找到可用的 Python。', [
      '本工具需要 Python ' + MIN_PYTHON.join('.') + ' 或更高版本。',
      'Windows：装 Python 时勾选 Add python.exe to PATH，',
      '  或把 MATLAB_CLI_PYTHON 指向已装的解释器。',
      'macOS / Linux：brew install python3 或用系统包管理器安装 python3。',
      '本工具不会自动安装 Python。',
    ], 4);
  }

  const version = pythonVersion(python);
  if (version && (version[0] !== MIN_PYTHON[0] ? version[0] < MIN_PYTHON[0]
                                       : version[1] < MIN_PYTHON[1])) {
    fail('Python 版本过低：' + version.join('.'), [
      '需要 >= ' + MIN_PYTHON.join('.') + '，或用 MATLAB_CLI_PYTHON 指向更高版本。',
    ], 4);
  }

  // MCP 出口真的需要 mcp，缺失即硬失败，并给可复制的 pip 命令。
  if (!hasMcp(python)) {
    fail('MCP 出口缺少 Python 依赖 mcp（未自动安装）。', [
      '请执行：',
      '  python -m pip install "' + MCP_SPEC + '"',
      '',
      '（其余命令不需要 mcp，用 matlab-cli 即可。）',
    ], 4);
  }

  const env = Object.assign({}, process.env);
  const sep = process.platform === 'win32' ? ';' : ':';
  env.PYTHONPATH = env.PYTHONPATH ? PKG_ROOT + sep + env.PYTHONPATH : PKG_ROOT;
  // 抑制 SyntaxWarning：见 bin/matlab-cli.js 里的同一处说明。
  env.PYTHONWARNINGS = env.PYTHONWARNINGS
    ? env.PYTHONWARNINGS + ',ignore::SyntaxWarning'
    : 'ignore::SyntaxWarning';

  const args = python.prefix.concat(['-m', 'matlab_cli.mcp_server']);
  const r = spawnSync(python.cmd, args, {
    stdio: 'inherit', env: env, windowsHide: true,
  });
  if (r.error) {
    fail('无法启动 Python：' + r.error.message, [
      '若提示缺少 mcp 包，请先执行：',
      '  python -m pip install "' + MCP_SPEC + '"',
    ], 4);
  }
  if (r.signal) process.exit(1);
  process.exit(r.status === null ? 1 : r.status);
}

main();

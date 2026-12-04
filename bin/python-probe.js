/**
 * Python 探测（两个启动器共用）：一次子进程同时拿到
 *   {"v": [major, minor], "deps": {...}, "exe": sys.executable}
 * 并把成功结果缓存到临时目录 —— 探测实测约 187 ms/次，比快路径本身还贵，
 * 而它的结果（哪个解释器、什么版本、依赖装没装）在两次调用之间几乎不变。
 *
 * 缓存失效的三道闸（任一不满足就重新探测）：
 *   ① **解释器身份**：`sys.executable` 的 mtime/size 变了（升级/重装）⇒ 作废；
 *   ② **TTL**：依赖装没装会变（`pip install mcp` 之后），所以 30 分钟后重探；
 *   ③ **所有权**：POSIX 上缓存文件不属于当前 uid、或可被同组/他人写 ⇒ 整个忽略
 *      （临时目录是全局可写的，不能让别的用户伪造"版本够新/依赖已装"）。
 * 缓存只是省一次 spawn：读不到、写不了、格式坏了，一律静默回落到真探测。
 * `MATLAB_CLI_NO_PROBE_CACHE=1` 可完全旁路。
 */

'use strict';

const { spawnSync } = require('child_process');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const TTL_MS = 30 * 60 * 1000;

const PROBE_SCRIPT =
  'import importlib.util as _u, json, sys\n' +
  'print(json.dumps({"v": [sys.version_info[0], sys.version_info[1]],' +
  ' "exe": sys.executable,' +
  ' "deps": {m: (_u.find_spec(m) is not None) for m in sys.argv[1:]}}))\n';

function cacheFile() {
  const id = crypto.createHash('sha1')
    .update(__dirname + '\0' + process.platform)
    .digest('hex').slice(0, 12);
  return path.join(os.tmpdir(), 'matlab-cli-probe-' + id + '.json');
}

function cacheDisabled() {
  const v = process.env.MATLAB_CLI_NO_PROBE_CACHE;
  return Boolean(v && v.trim() && v.trim() !== '0');
}

/** 读缓存；任何异常/不可信都返回 {}（当作没有缓存）。 */
function readCache(file) {
  let st;
  try {
    st = fs.statSync(file);
    if (process.platform !== 'win32') {
      if (typeof process.getuid === 'function' && st.uid !== process.getuid()) {
        return {};
      }
      if (st.mode & 0o022) return {};
    }
    const data = JSON.parse(fs.readFileSync(file, 'utf8'));
    const entries = data && data.entries;
    return entries && typeof entries === 'object' ? entries : {};
  } catch (e) {
    return {};
  }
}

function writeCache(file, entries) {
  const tmp = file + '.' + process.pid + '.tmp';
  try {
    fs.writeFileSync(tmp, JSON.stringify({ entries: entries }),
                     { encoding: 'utf8', mode: 0o600 });
    fs.renameSync(tmp, file);
  } catch (e) {
    try {
      fs.unlinkSync(tmp);
    } catch (e2) {
      /* 缓存写不了就算了：探测照常做 */
    }
  }
}

function entryKey(argv, mods) {
  return JSON.stringify([argv, mods]);
}

/**
 * argv[0] 当前按 PATH 解析到哪个可执行文件（**不 spawn**）。
 * 缓存键只有 argv 的字面量，所以激活 venv / 改 PATH 顺序 / 新装一个 python
 * 之后，同一个 `python3` 会指向另一个解释器 —— 不核对这一项就会拿旧解释器的
 * 版本与依赖结论去放行新解释器（版本门、依赖门都判错了对象）。
 */
function resolveCommand(cmd) {
  if (cmd.indexOf('/') >= 0 || cmd.indexOf('\\') >= 0) return path.resolve(cmd);
  const dirs = String(process.env.PATH || '').split(path.delimiter).filter(Boolean);
  const exts = process.platform === 'win32'
    ? String(process.env.PATHEXT || '.EXE;.CMD;.BAT;.COM').split(';').filter(Boolean)
    : [''];
  for (const dir of dirs) {
    for (const ext of exts) {
      const candidate = path.join(dir, cmd + ext);
      try {
        fs.accessSync(candidate, fs.constants.X_OK);
        return candidate;
      } catch (e) {
        /* 下一个候选 */
      }
    }
  }
  return null;
}

function cachedInfo(entries, key, argv) {
  const entry = entries[key];
  if (!entry || typeof entry !== 'object') return null;
  if (Date.now() - Number(entry.at || 0) >= TTL_MS) return null;
  const info = entry.info;
  if (!info || !Array.isArray(info.v) || info.v.length < 2) return null;
  if (typeof entry.exe !== 'string' || !entry.exe) return null;
  if (entry.resolved !== undefined
      && resolveCommand(argv[0]) !== entry.resolved) return null;
  try {
    const st = fs.statSync(entry.exe);
    if (st.mtimeMs !== entry.mtimeMs || st.size !== entry.size) return null;
  } catch (e) {
    return null;
  }
  info.deps = info.deps || {};
  return info;
}

function spawnProbe(argv, mods) {
  try {
    const r = spawnSync(argv[0], argv.slice(1).concat(['-c', PROBE_SCRIPT, ...mods]), {
      encoding: 'utf8',
      windowsHide: true,
      timeout: 30000,
    });
    if (r.status !== 0 || !r.stdout) return null;
    // sitecustomize / 启动横幅可能先往 stdout 写东西 ⇒ 只认最后一行
    const lines = String(r.stdout).split(/\r?\n/).filter((l) => l.trim() !== '');
    const last = lines.length ? lines[lines.length - 1] : '';
    if (last[0] !== '{') return null;
    const info = JSON.parse(last);
    if (!Array.isArray(info.v) || info.v.length < 2) return null;
    if (typeof info.exe !== 'string' || !info.exe) return null;
    info.deps = info.deps || {};
    return info;
  } catch (e) {
    return null;
  }
}

/**
 * 探测一个 Python 候选：argv = [cmd, ...prefix]，mods = 要查的模块名。
 * 返回 {v, deps, exe}；不可用（起不来 / 退出码非 0 / 输出解析不出）返回 null。
 *
 * 为什么合并：以前每次调用要先 spawn 三次 Python（`--version` 探测、取版本号、
 * 查依赖）再跑真命令，实测 74 + 122 + 125 ms ≈ 320 ms——比快路径本身还贵。
 * 现在一次探测拿齐版本与依赖，整个启动器只剩 1 次探测 + 1 次真命令；
 * 探测结果再缓存起来，命中时**一次 spawn 都不做**。
 *
 * 失败（null）**不缓存**：PATH 修好、依赖装上之后必须立刻能恢复。
 */
function probePython(argv, mods) {
  const file = cacheFile();
  const key = entryKey(argv, mods);
  const disabled = cacheDisabled();
  const entries = disabled ? {} : readCache(file);
  if (!disabled) {
    const hit = cachedInfo(entries, key, argv);
    if (hit) return hit;
  }
  const info = spawnProbe(argv, mods);
  if (!info) return null;
  // 有依赖缺席时**不写缓存**：否则用户照提示 `pip install mcp` 装好之后，
  // 30 分钟内每次调用仍被判成"缺依赖"硬失败（与本文件"依赖装上之后必须
  // 立刻能恢复"的纪律相反）。
  const depsOk = mods.every((m) => info.deps && info.deps[m] === true);
  if (!disabled && depsOk) {
    let st = null;
    try {
      st = fs.statSync(info.exe);
    } catch (e) {
      st = null;
    }
    if (st) {
      entries[key] = { info: info, exe: info.exe, mtimeMs: st.mtimeMs,
                       size: st.size, at: Date.now(),
                       resolved: resolveCommand(argv[0]) };
      writeCache(file, entries);
    }
  }
  return info;
}

module.exports = { probePython: probePython };

# -*- coding: utf-8 -*-
"""**命令内核**：CLI、MCP、库三个入口共用的唯一实现。

这是"三入口一致"纪律的落点：
  - `matlab_cli/cli.py`      —— 薄壳：解析 argv -> 调 dispatch -> 渲染
  - `matlab_cli/mcp_server.py` —— 薄壳：MCP 工具 -> 调 dispatch -> 同一个信封
  - `matlab_cli.core.dispatch` —— **唯一**的业务实现

因此同一次语义调用走 CLI 还是走 MCP，判定结论（ok / exit_code /
artifacts 的 role+sha256 集 / exceptions）**必然逐字一致**——
因为它们取自同一段代码、同一份信封。
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

from . import discovery
from . import session as session_mod
from . import types as type_mod
from .backends import make_backend
from .encoding import system_acp
# SCHEMA_VERSION / canonical_json / verdict 是**故意再导出**的：库入口
# （from matlab_cli.core import ...）与 cli.py（core.SCHEMA_VERSION）都在用，
# 删掉就是破坏公开 API ⇒ 标 noqa，不是死代码。
from .envelope import (MAX_JSON_DEPTH, SCHEMA_VERSION,  # noqa: F401
                       canonical_json,  # noqa: F401
                       err_envelope, ok_envelope, scan_json_depth,
                       scan_json_tree, verdict)  # noqa: F401
from .errors import ERR_CODES, EXIT, EXIT_MEANING, CliError

# ---------------------------------------------------------------- 路径解析
#
# **同一份代码必须在三种布局下都能定位随包数据**（`schemas/` 与 `mfunctions/`）：
#
#   L1 源码仓布局   <repo>/matlab_cli/  +  <repo>/schemas/  +  <repo>/mfunctions/
#   L2 安装布局     site-packages/matlab_cli/{schemas,mfunctions}/   （随包数据）
#   L3 npm tarball  <tarball>/matlab_cli/ + <tarball>/schemas/ + <tarball>/mfunctions/
#
# 定位优先级（**先命中先用**）：
#
#   P0 环境变量覆盖   MATLAB_CLI_SCHEMAS_DIR / MATLAB_CLI_MFUNCTIONS_DIR
#                     （绝对路径；指向不存在的目录则**忽略该覆盖**，继续往下找）
#   P1 包内随包数据   <包目录>/schemas、<包目录>/mfunctions
#                     —— 装完即用（pip install 后的 site-packages 布局）
#   P2 源码树同级     <包目录的父目录>/schemas、.../mfunctions
#                     —— 手上有源码、还没装：源码仓 / npm tarball 自带源码
#
# 为什么是这三层：
#   - P1 是"装完"场景的**唯一可靠**来源：数据必须随包分发（wheel 里的
#     site-packages/matlab_cli/schemas/…）。没有它，装完即坏——
#     `schema` 退 5、`list` count=0。
#   - P2 覆盖"手里有源码"的场景：pip install 之前、或 npm 包自带源码
#     （tarball 根目录与包目录同级 ⇒ 父目录找得到）。
#   - P0 是显式覆盖，优先级最高，只为排障与自定义契约文件存在。
#
# 三层都没命中 ⇒ `resolve_data_dir` 返回 None；调用方**必须显式报错**，
# 绝不把"没找到"静默降级成"空目录"（那会让 schema/list 悄悄退成空结果）。

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)

#: 随包数据目录名 -> 覆盖用环境变量名
DATA_DIR_ENV = {
    "schemas": "MATLAB_CLI_SCHEMAS_DIR",
    "mfunctions": "MATLAB_CLI_MFUNCTIONS_DIR",
}


def _env_override(name):
    """P0：环境变量覆盖。指向不存在的目录 ⇒ None（忽略该覆盖，继续往下找）。"""
    var = DATA_DIR_ENV.get(name)
    raw = os.environ.get(var) if var else None
    if not raw or not raw.strip():
        return None
    path = os.path.abspath(os.path.expanduser(raw.strip()))
    return path if os.path.isdir(path) else None


def resolve_data_dir(name, package_dir=None, repo_root=None):
    """定位随包数据目录（`schemas/` 与 `mfunctions/`）。

    返回**绝对路径**；三层都没命中时返回 **None**（调用方须显式处理）。
    `package_dir` / `repo_root` 只为**可测**：测试用假布局复现三种情形。
    """
    package_dir = package_dir or HERE
    repo_root = repo_root or PROJECT_ROOT
    override = _env_override(name)
    if override:
        return override
    for candidate in (os.path.join(package_dir, name),
                      os.path.join(repo_root, name)):
        if os.path.isdir(candidate):
            return os.path.abspath(candidate)
    return None


#: 随包契约目录（`schemas/`）—— `schema` 命令的数据源
SCHEMA_DIR = resolve_data_dir("schemas") or os.path.join(PROJECT_ROOT, "schemas")

#: 随包示例能力目录（`mfunctions/`）—— `list`/`run` 的兜底能力来源
DEFAULT_CAP_DIR = (resolve_data_dir("mfunctions")
                   or os.path.join(PROJECT_ROOT, "mfunctions"))

#: MATLAB 侧驱动目录（`matlab_cli/matlab/*.m`）—— 随包分发（package-data）
DEFAULT_DRIVER_DIR = os.path.join(HERE, "matlab")


#: 入参体积上限（默认 64 MB）。超了显式报错并给 code，不静默截断。
DEFAULT_MAX_ARG_BYTES = 64 * 1024 * 1024

#: **回包**体积上限（默认 16 MB，P1-8）。超了显式报错 OUTPUT_TOO_LARGE
#: （退 3 + hint），**绝不静默截断**。
#: 选值依据：实测 26 MB 的回包就能把调用方（Agent/MCP 消费者）撑爆；
#: 16 MB 对正常结果（含 1e5 级数值结果）有富余，又能把大病回包拦在
#: 信封之外；更大的数据按 artifacts 契约走文件（role+sha256 可判定）。
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024

#: 性能基线文件（doctor 引用它，**不写死**性能数字，P2-2）
PERF_BASELINE_PATH = os.path.join(PROJECT_ROOT, "tools", "perf-baseline.json")

#: 共享会话许可的**排队超时**默认值（秒）。`--queue-timeout` 没给时用它。
#: （原先这里是 `DEFAULT_QUEUE_TIMEOUT_SEC if False else 30.0`：常量名没定义，
#:   ruff 报 F821；分支恒为 False，运行时靠短路侥幸没炸。）
DEFAULT_QUEUE_TIMEOUT_SEC = 30.0


class _NonFiniteJSONLiteral(ValueError):
    """JSON 文本里的 `NaN` / `Infinity` / `-Infinity` 字面量。

    RFC 8259 没有这三个 token；Python 的 json 默认容忍（parse_constant），
    但严格解析器（jsonschema / JS / jq）会崩 ⇒ 入参方向显式拒绝（P0-5）。
    """


def _reject_non_finite_literal(token):
    """parse_constant 钩子：见到 NaN/Infinity/-Infinity 字面量即抛。"""
    raise _NonFiniteJSONLiteral(
        "JSON 不支持 %s 字面量（RFC 8259 没有 NaN/Infinity）" % token)


def load_config():
    """读配置（<状态目录>/config.json）。

    配置项：{"cap_dirs": ["<能力目录>", ...]} —— 追加到默认能力目录。
    """
    path = os.path.join(session_mod.state_dir(), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def default_cap_dirs():
    """**零参数**也能列出能力：当前目录 ＋ 配置登记的目录 ＋ 包自带示例。

    顺序即优先级（先命中先用）。
    """
    dirs = []
    env = os.environ.get("MATLAB_CLI_CAP_DIR")
    if env:
        dirs.extend([p for p in env.split(os.pathsep) if p.strip()])
    cfg = load_config()
    for p in (cfg.get("cap_dirs") or []):
        if isinstance(p, str) and p.strip():
            dirs.append(p)
    try:
        dirs.append(os.getcwd())
    except OSError:
        pass
    if os.path.isdir(DEFAULT_CAP_DIR):
        dirs.append(DEFAULT_CAP_DIR)
    out = []
    for d in dirs:
        try:
            d = os.path.abspath(d)
        except (OSError, ValueError):
            continue
        if d not in out:
            out.append(d)
    return out


COMMANDS = {
    "doctor": "环境自检：MATLAB 路径/版本/许可/冷启动耗时/后端可用性/会话状态",
    "list": "能力发现：列出可调用的 .m 函数与脚本（含签名/docstring/sha256/工具箱）",
    "run": "调用一个 .m 函数：run <fn> --args '<json>'；批量：run [fn] --batch '<json>'",
    "script": "运行一个 .m 脚本：script <file.m>",
    "session": "常驻共享 MATLAB 会话：session list|start|stop|gc|status",
    "bench": "实测冷启动 vs 热调用延迟",
    "schema": "导出机器可读契约：schema [--what envelope|errors|type-mapping|all]",
}

GLOBAL_OPTIONS = {
    "json": "完整 JSON 信封（默认）",
    "text": "人读文本",
    "debug": "失败时把堆栈写到 stderr",
    "backend": "执行后端：auto|engine|batch|runmat|fake（默认 auto）",
    "timeout": "单次执行超时秒数（软超时）",
    "queue-timeout": "共享会话许可排队超时秒数（默认 30）",
    "cap-dir": "能力目录（.m 文件所在目录）",
    "registry": "能力注册表文件（默认 <cap-dir>/capabilities.json）",
    "matlab": "matlab.exe 路径",
    "session": "指定共享 MATLAB 会话名",
    "cwd": "MATLAB 工作目录（默认=脚本/能力所在目录）",
    "keep-workspace": "保留常驻会话基础工作区（默认：每次调用开始清空，见 CONTRACT §9.7）",
    "artifact-dir": "artifact 相对路径的基准目录",
    "max-sessions": "并发会话上限（默认 1）",
    "stop-servicehost": "会话结束时顺手停掉 MathWorks Service Host（默认关；"
                        "会影响 Connector/在线许可/包管理/Copilot/遥测，详见 CONTRACT.md 9.8）",
    "idle-timeout": "会话空闲自动回收阈值秒数（默认 1800）",
    "strict": "list 用：任一能力签名解析不出即以退出码 4 失败",
    "brief": "list 用：只输出能力 id 与参数",
    "what": "schema 用：导出哪一份契约",
    "args": "run 用：JSON 对象字面量",
    "batch": "run 用：批量调用 JSON 数组（与 expr/args/args-file/batch-file 互斥）",
    "batch-file": "run 用：批量调用 JSON 数组文件",
    "name": "session stop 用：会话名",
    "alias": "session start 用：稳定别名",
    "calls": "bench 用：热调用样本数",
    "repeat": "bench/doctor 用：重复次数",
    "help": "帮助",
}

#: 规范化后的全局选项默认值
DEFAULT_OPTIONS = {
    "json": False,
    "text": False,
    "debug": False,
    "strict": False,
    "brief": False,
    "backend": "auto",
    "timeout": None,
    "queue_timeout": DEFAULT_QUEUE_TIMEOUT_SEC,
    "cap_dir": None,
    "registry": None,
    "matlab": None,
    "session": None,
    "cwd": None,
    "keep_workspace": False,
    "artifact_dir": None,
    "max_sessions": None,
    "idle_timeout": None,
    "stop_servicehost": False,
    "args": None,
    "batch": None,
    "batch_file": None,
    "name": None,
    "alias": "default",
    "calls": 30,
    "repeat": 1,
    "what": "all",
}

#: **能力面**：按 MATLAB 能力域逐项列出支持状态（doctor --surface 输出，
#: COVERAGE.md 是它的文档形态）。
#: status ∈ supported / partial / unsupported
CAPABILITY_SURFACE = [
    {
        "domain": "language-core",
        "status": "supported",
        "mechanism": "run <fn> / run --expr <code>",
        "detail": "任意 MATLAB 函数与语句都能调用（不必预登记）",
        "evidence": "test/test_real_matlab.py::test_run_number",
        "error_code": None,
    },
    {
        "domain": "toolbox-functions",
        "status": "supported",
        "mechanism": "run <fn> / run --expr",
        "detail": "工具箱函数与基础函数走**同一套调用机制**（run/--expr 不区分"
                  "函数来源），但有三类前提：① 登记表**声明了**工具箱依赖的能力"
                  "在调用 MATLAB 之前预检，缺件/许可不可用 ⇒ "
                  "CAPABILITY_DEPENDENCY_MISSING 点名缺什么，探不到清单 ⇒ "
                  "CAPABILITY_UNAVAILABLE；② 返回 classdef 对象 / 函数句柄 / "
                  "gpuArray 的工具箱函数**走不了**（OUTPUT_TYPE_UNSUPPORTED——"
                  "JSON 通道给不出对象身份，需能力自己转成 struct 再返回）；"
                  "③ 类的**实例方法**不可调（同②，静态方法可调）。"
                  "未声明依赖的调用由 MATLAB 运行期自行报错（RUNTIME_ERROR）",
        "evidence": "test/test_p1_toolbox_probe.py、COVERAGE.md `toolbox-functions`",
        "error_code": None,
    },
    {
        "domain": "workspace-and-scripts",
        "status": "supported",
        "mechanism": "script <file.m> [--capture-workspace] / run --set name=<json>",
        "detail": "脚本产出的工作区变量可读回；可先写变量再执行代码",
        "evidence": "test/test_real_matlab.py::test_script_captures_console",
        "error_code": None,
    },
    {
        "domain": "classes-and-oop",
        "status": "partial",
        "mechanism": "run <fn> / run --expr",
        "detail": "类方法**可调用**；但 classdef 实例作为**返回值**不受支持"
                  "（内部状态不可通用序列化）",
        "evidence": "schemas/type-mapping.json 的 classdef 行",
        "error_code": "OUTPUT_TYPE_UNSUPPORTED",
    },
    {
        "domain": "graphics",
        "status": "partial",
        "mechanism": "script / run --expr（自行 savefig/print 到文件）",
        "detail": "CLI **不渲染图形**；无头环境下 figure 可能失败。"
                  "可让脚本把图存成文件，再用 artifact 契约取回",
        "evidence": "COVERAGE.md `graphics",
        "error_code": "RUNTIME_ERROR",
    },
    {
        "domain": "parallel",
        "status": "partial",
        "mechanism": "run --expr（parfor 等）",
        "detail": "按本机**实时探测**结果报告（P2-4，不写死）：已装且许可可用"
                  "⇒ supported；未装或许可不可用 ⇒ unsupported；探测失败 ⇒ "
                  "CAPABILITY_UNAVAILABLE 并点名原因（不猜装没装）",
        "evidence": "doctor --surface 的 toolboxes 探测",
        "error_code": "RUNTIME_ERROR",
    },
    {
        "domain": "gpu",
        "status": "unsupported",
        "mechanism": "—",
        "detail": "gpuArray 需专用传输通道，本 CLI 不提供；本机无 GPU 时该类型不会出现",
        "evidence": "schemas/type-mapping.json 的 gpuArray 行",
        "error_code": "OUTPUT_TYPE_UNSUPPORTED",
    },
    {
        "domain": "compile-and-mex",
        "status": "unsupported",
        "mechanism": "—",
        "detail": "属 MATLAB Compiler 路线（本机未装 mcc.exe）；"
                  "MEX 编译产物不由本 CLI 负责",
        "evidence": "COVERAGE.md `compile-mex",
        "error_code": "CAPABILITY_UNAVAILABLE",
    },
    {
        "domain": "engine-interop",
        "status": "supported",
        "mechanism": "官方 Engine API for Python",
        "detail": "Python↔MATLAB 双向：函数入参/出参、工作区变量、共享会话附着",
        "evidence": "test/test_real_matlab.py（整套走真实引擎）",
        "error_code": None,
    },
    {
        "domain": "license-and-toolbox-probe",
        "status": "supported",
        "mechanism": "doctor / doctor --surface",
        "detail": "许可状态、已装工具箱（名称＋版本＋许可可用性，附许可特征名）；"
                  "doctor --surface 与每次 run 的 provenance.matlab.toolboxes "
                  "报告同一份探测结果；**绝不代用户申请或购买**",
        "evidence": "test/test_real_matlab.py::test_doctor_reports_attached_mode",
        "error_code": None,
    },
    {
        "domain": "path-semantics",
        "status": "supported",
        "mechanism": "run/script 的 cwd ＋ run --expr（addpath/cd/path/userpath）",
        "detail": "CWD 语义明确：run=能力目录、script=脚本目录、--cwd 可覆盖",
        "evidence": "test/test_windows.py::TestCwdSemantics",
        "error_code": None,
    },
    {
        "domain": "encoding-and-io",
        "status": "supported",
        "mechanism": "UTF-8 文件通道（mc_read_utf8 / mc_write_utf8）",
        "detail": "非 ASCII 数据不经控制台；路径含空格与中文可跑",
        "evidence": "test/test_windows.py::TestUtf8Channel",
        "error_code": None,
    },
    {
        "domain": "type-bridge",
        "status": "partial",
        "mechanism": "schemas/type-mapping.json",
        "detail": "覆盖 30 条类型映射：supported 15 / partial 11 / unsupported 4；"
                  "partial 的降级一律留痕（warnings），unsupported 显式报错并给 code",
        "evidence": "test/test_types.py",
        "error_code": "OUTPUT_TYPE_UNSUPPORTED",
    },
]

def now_iso():
    tz = timezone(timedelta(hours=8))
    return datetime.now(tz).isoformat(timespec="milliseconds")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 上下文

class Ctx(object):
    """一次调用的上下文：选项 -> 后端 / 能力目录 / 注册表。"""

    def __init__(self, opts):
        self.opts = opts
        self.cap_dirs = self._resolve_cap_dirs(opts)
        self.cap_dir = self.cap_dirs[0] if self.cap_dirs else DEFAULT_CAP_DIR
        self.registry_path = (os.path.abspath(opts["registry"])
                              if opts.get("registry")
                              else discovery.default_registry_path(self.cap_dir))
        self.driver_dir = DEFAULT_DRIVER_DIR
        self.matlab_exe = opts.get("matlab") or shutil.which("matlab")
        self.backend_name = opts.get("backend") or "auto"
        # 可选后端 = 已注册的后端（runmat 只有装了 RunMat 才有）
        from .backends import BACKENDS
        allowed = ("auto",) + tuple(sorted(BACKENDS))
        if self.backend_name not in allowed:
            raise CliError(
                "USAGE_BAD_ARGUMENT",
                "未知后端：%s（可用：%s）"
                % (self.backend_name, "|".join(allowed)),
                path="--backend")
        self.timeout = _as_float(opts.get("timeout"), "--timeout")
        self.queue_timeout = _as_float(opts.get("queue_timeout"), "--queue-timeout")
        # 免预热：默认自动拉起常驻会话（可用 --no-auto-session 关掉）
        self.auto_session = bool(opts.get("auto_session", True)) \
            and not bool(opts.get("no_auto_session", False))
        self.session_alias = opts.get("alias") or "default"
        self.idle_timeout = _as_int(opts.get("idle_timeout"), "--idle-timeout")
        self.max_sessions = _as_int(opts.get("max_sessions"), "--max-sessions")
        self.session_name = opts.get("session")
        self.cwd = opts.get("cwd")
        self.artifact_dir = opts.get("artifact_dir")
        self.mode = None
        self.daemon_endpoint = None
        # P1-11：auto 路径拿不到 daemon 端点时的**端点丢失记录**
        # （_execute 据此发显式告警，不再无提示永久降速 3.23×）
        self.endpoint_loss = None
        # B8-b：**端点自愈**的闸门——一个 CLI 进程里最多自愈/重建一次
        # （有界：绝不无限重试；重建失败走原有降级链并给可判定错误）
        self.self_healed = False
        self._backend = None
        self._info = None
        self._registry = None
        self._lock = None

    def _resolve_cap_dirs(self, opts):
        """能力目录列表：显式指定优先（可多个，用 ; 或 , 分隔），否则用默认集合。"""
        self.shallow_dirs = set()
        raw = opts.get("cap_dir")
        if not raw:
            dirs = default_cap_dirs()
            # "当前工作目录"只扫**当前层**：否则会把它的子目录再扫一遍，
            # 同一个 .m 文件出现两次（能力列表里出现重名）。
            try:
                self.shallow_dirs.add(os.path.abspath(os.getcwd()))
            except OSError:
                pass
        else:
            sep = os.pathsep if os.pathsep in str(raw) else ","
            parts = [p.strip() for p in str(raw).split(sep) if p.strip()]
            dirs = [os.path.abspath(p) for p in parts]
            missing = [d for d in dirs if not os.path.isdir(d)]
            if missing:
                raise CliError(
                    "USAGE_BAD_ARGUMENT",
                    "能力目录不存在：%s" % ", ".join(missing),
                    path="--cap-dir")
        out = []
        for d in dirs:
            if os.path.isdir(d) and d not in out:
                out.append(d)
        return out

    def registry(self):
        """合并所有能力目录下的注册表（后出现的覆盖先出现的）。"""
        if self._registry is None:
            if opts_explicit_registry(self.opts):
                self._registry = discovery.load_registry(self.registry_path)
                return self._registry
            merged = {"path": None, "paths": [], "capabilities": {}}
            for d in self.cap_dirs:
                reg = discovery.load_registry(discovery.default_registry_path(d))
                if not reg:
                    continue
                merged["capabilities"].update(reg["capabilities"])
                merged["paths"].append(reg["path"])
                if merged["path"] is None:
                    merged["path"] = reg["path"]
            self._registry = merged
        return self._registry

    def backend(self):
        if self._backend is not None:
            return self._backend
        name = self.backend_name
        if name == "auto":
            name = self._auto_first()
        elif name == "daemon" and not self.daemon_endpoint:
            # **显式 --backend daemon**：合同承诺它选本地 socket 传输
            # （CONTRACT §9.3）⇒ 必须自己把端点解析出来。
            # （以前这里直接传 endpoint=None ⇒ DaemonBackend.available()
            #   为 False ⇒ 必然退 4「常驻会话没有可用的请求服务端端点」。）
            self.daemon_endpoint = self._resolve_daemon_endpoint()
        self._backend = self._make_backend(name)
        return self._backend

    def _resolve_daemon_endpoint(self):
        """**显式 --backend daemon** 时解析请求服务端端点。

        顺序：
          1. 登记表里已有常驻会话的端点 → 直接用；
          2. 没有 → **按需起一个 holder**（它起 MATLAB 并兼当请求服务端）；
          3. 起不来 → **可判定错误码 + hint**（绝不静默换后端）。
        """
        ep = session_mod.any_daemon_endpoint()
        if ep:
            return ep
        if not self.auto_session:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "没有可用的常驻会话（请求服务端端点），"
                "而 --no-auto-session 禁用了自动拉起",
                hint="先跑 `matlab-cli session start --detached`，"
                     "或去掉 --no-auto-session")
        # B8-b：**自愈**——会话在、端点没了 ⇒ 重建**我们自己的**会话并拿回端点。
        #   旧实现走 ensure_session()：它会复用**机器上任意**的共享会话，
        #   而外来会话没有我们的请求服务端 ⇒ 必然退 4
        #   （"常驻会话 MATLAB_xxxx 没有请求服务端端点"）。
        #   现在只重建**本 HOME 登记表里**的会话，别人的会话绝不动。
        try:
            name, ep, _how = session_mod.rebuild_our_session(
                alias=self.session_alias,
                idle_timeout_sec=(self.idle_timeout
                                  or session_mod.DEFAULT_IDLE_TIMEOUT_SEC),
                max_sessions=self.max_sessions)
        except CliError as e:
            # 保留具体码位（如 SESSION_LIMIT_EXCEEDED）⇒ 调用方可判定
            code = e.code if e.code in ERR_CODES else "BACKEND_UNAVAILABLE"
            raise CliError(
                code,
                "常驻会话自愈失败：%s" % e.message,
                hint=e.hint or "跑 `matlab-cli session restart` 重建会话",
                detail=e.detail)
        except Exception as e:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "常驻会话拉起失败：%s" % e,
                hint="跑 `matlab-cli doctor` 看 MATLAB 与许可状态")
        if not ep:
            raise CliError(
                "BACKEND_UNAVAILABLE",
                "常驻会话 %s 没有请求服务端端点" % name,
                hint="跑 `matlab-cli session restart` 重建会话")
        self.self_healed = True
        return ep

    def _auto_first(self):
        """auto 的优先级：daemon（最快）> engine > batch。

        daemon = 常驻会话兼当请求服务端：CLI 进程**不碰 matlab.engine**，
        也就省掉了 import（~95–167 ms）＋ connect 握手（~260 ms）。
        """
        ep = session_mod.any_daemon_endpoint()
        if ep:
            self.daemon_endpoint = ep
            return "daemon"
        # P1-11：没有端点 ⇒ 记录**为什么**没有（登记表里有会话但没端点，
        # 或本机有共享 MATLAB 却不在我们登记表里）。_execute 会把它变成
        # 信封里的显式告警：调用方必须能判定"这是慢还是排队/端点失效"。
        lost = session_mod.sessions_missing_endpoint()
        if lost:
            self.endpoint_loss = lost
        else:
            foreign = session_mod.find_shared_sessions()
            if foreign:
                self.endpoint_loss = [
                    {"session": nm, "registered": False} for nm in foreign]
        return "engine" if _engine_importable() else "batch"

    def _make_backend(self, name):
        kwargs = dict(
            matlab_exe=self.matlab_exe,
            driver_dir=self.driver_dir,
            cap_dir=self.cap_dir,
            timeout=self.timeout,
            auto_session=self.auto_session,
            session_alias=self.session_alias,
            idle_timeout=self.idle_timeout,
            max_sessions=self.max_sessions,
        )
        if name == "daemon":
            kwargs["endpoint"] = self.daemon_endpoint
            kwargs["queue_timeout"] = self.queue_timeout
        try:
            backend = make_backend(name, **kwargs)
        except KeyError:
            raise CliError("USAGE_BAD_ARGUMENT", "未知后端：%s" % name)
        backend.session_name = self.session_name
        return backend

    def heal_daemon_endpoint(self):
        """**自愈**：重建**我们自己的**会话并拿回请求服务端端点。

        返回端点 dict（成功）或 None（重建失败 ⇒ 调用方按原有降级链走，
        并给出可判定错误）。**绝不**碰别人的会话：只重建本 HOME 登记表里的。

        **只在"我们自己的会话端点失效"时才自愈**：机器上根本没有我们的
        会话时，这里不该擅自去抢一台 MATLAB（那是 ensure_session 的职责），
        按原有降级链走即可。

        更严一点：**失效的端点必须属于我们登记表里的会话**——
        别人的端点（或根本不属于任何登记会话的端点）我们不认，也不重建。
        """
        ep = self.daemon_endpoint or {}
        name = ep.get("session")
        if not name or not session_mod.entry_of(name):
            return None
        try:
            _name, ep, _how = session_mod.rebuild_our_session(
                alias=self.session_alias,
                idle_timeout_sec=(self.idle_timeout
                                  or session_mod.DEFAULT_IDLE_TIMEOUT_SEC),
                max_sessions=self.max_sessions,
                force=True)
        except Exception:
            return None
        if not ep:
            return None
        self.daemon_endpoint = ep
        return ep

    def next_backend(self):
        """auto 降级链的下一个后端（daemon -> engine -> batch）。"""
        current = getattr(self._backend, "name", None)
        chain = ("daemon", "engine", "batch")
        if current not in chain:
            return None
        idx = chain.index(current)
        for nxt in chain[idx + 1:]:
            if nxt == "engine" and not _engine_importable():
                continue
            return nxt
        return None

    def info(self):
        if self._info is None:
            self._info = self.backend().matlab_info()
        return self._info

    def close(self):
        if self._backend is not None:
            try:
                self._backend.stop()
            except Exception:
                pass
        if self._lock is not None:
            try:
                self._lock.release()
            except Exception:
                pass

    def switch_to_batch(self):
        """降级：把当前后端换成 batch（引擎/会话不可用时用）。"""
        return self.switch_to_backend("batch")

    def switch_to_backend(self, name):
        """降级：换一个后端（daemon -> engine -> batch 逐级退）。"""
        if self._backend is not None:
            try:
                self._backend.stop()
            except Exception:
                pass
        self._backend = self._make_backend(name)
        return self._backend

    def acquire_session_lock(self, name):
        """占用共享会话的许可排队锁。排队超时 -> SESSION_QUEUE_TIMEOUT。"""
        if self._lock is None:
            self._lock = session_mod.SessionLock(name, self.queue_timeout)
            self._lock.acquire()
        return self._lock


#: provenance.mode / doctor.output.mode 的**取值域**（CONTRACT §1.4）。
#: 单一事实源：契约文档、schema 描述与测试都从这里取
#: ⇒ 实现新增 mode 而忘了写进契约，会被 test_contract_audit.py 抓住。
MODE_ATTACHED = "attached"
MODE_ENGINE_SELF_STARTED = "engine-self-started"
MODE_ONE_SHOT_BATCH = "one-shot-batch"
MODE_DEGRADED_BATCH = "degraded-batch"
MODE_ONE_SHOT_RUNMAT = "one-shot-runmat"
MODE_FAKE_BACKEND = "fake-backend"
MODE_BATCH_COLD_START_BENCHMARK = "batch-cold-start-benchmark"
MODES = (
    MODE_ATTACHED,
    MODE_ENGINE_SELF_STARTED,
    MODE_ONE_SHOT_BATCH,
    MODE_DEGRADED_BATCH,
    MODE_ONE_SHOT_RUNMAT,
    MODE_FAKE_BACKEND,
    MODE_BATCH_COLD_START_BENCHMARK,
)


def opts_explicit_registry(opts):
    return bool(opts.get("registry"))


def _as_float(value, what):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise CliError("USAGE_BAD_ARGUMENT", "%s 必须是数字：%s" % (what, value))


def _as_int(value, what):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise CliError("USAGE_BAD_ARGUMENT", "%s 必须是整数：%s" % (what, value))


def _engine_importable():
    try:
        import matlab.engine  # noqa: F401
    except Exception:
        return False
    return True


# ---------------------------------------------------------------- provenance

#: **后端名 → 信封里的传输方式标签**（两者解耦）。
#:
#: `--backend 的取值（用户可见的后端选择）保持不变：auto|engine|batch|runmat|fake|daemon。
#: 而 `provenance.transport` 说的是**请求怎么送达 MATLAB**：
#:   daemon-socket  请求发给**常驻会话**（本地 socket，一行 JSON）——默认快路径；
#:                   CLI 进程不 import matlab.engine，也不做引擎握手。
#:   engine-attach  CLI 进程**直接 connect_matlab 握手**附着共享会话
#:                   （会话不是本 CLI 起的，没有请求服务端）。
#:   batch          官方 `matlab -batch`（每次新起 MATLAB）。
#:   runmat         RunMat 运行时（独立产品，不经过 MATLAB）。
#:   fake           假后端（契约级测试）。
#:
#: 注意：`daemon-socket` 与 `engine-attach` 的 `provenance.mode` **同为
#: `attached`**（都附着在共享会话上）——要区分"是不是快路径"必须看 transport。
TRANSPORT_BY_BACKEND = {
    "daemon": "daemon-socket",
    "engine": "engine-attach",
    "batch": "batch",
    "runmat": "runmat",
    "fake": "fake",
}

#: 合法的 transport 取值（契约与机器可读 schema 共用这一份）
TRANSPORT_VALUES = tuple(sorted(set(TRANSPORT_BY_BACKEND.values())))

#: 批量传输语义：daemon-batch=一次 socket 往返；sequential=逐项执行。
BATCH_TRANSPORT_VALUES = ("daemon-batch", "sequential")


def build_provenance(ctx, kind, backend_name, target=None, cap=None, args=None,
                     started_at=None, duration_ms=None):
    try:
        info = ctx.info()
    except Exception:
        info = {}
    prov = {
        "kind": kind,
        "provider": "matlab:%s" % (info.get("version") or "unknown"),
        "matlab": {
            "version": info.get("version"),
            "release": info.get("release"),
            "root": info.get("root"),
            "license_matlab": info.get("license_matlab"),
            "toolboxes": info.get("toolboxes"),
        },
        "backend": backend_name,
        "mode": ctx.mode,
        "call_started_at": started_at,
        "duration_ms": duration_ms,
        "arguments": args if args is not None else {},
        "evidence": [],
        "residual": None,
    }
    if info.get("toolboxes_error"):
        # 探测失败时 provenance 也要点名原因（P1-1：不让 toolboxes 静默成 null）
        prov["matlab"]["toolboxes_error"] = info["toolboxes_error"]
    if cap:
        prov["function"] = {
            "name": cap.get("id"),
            "file": cap.get("file"),
            "sha256": cap.get("sha256"),
        }
        prov["evidence"] = [cap.get("file")]
    if target:
        prov["target"] = target
    b = ctx._backend
    if b is not None:
        prov["session"] = {
            "attached": bool(getattr(b, "attached", False)),
            "name": getattr(b, "attached_session", None),
            "matlab_pid": getattr(b, "matlab_pid", None),
        }
        timing = {}
        if getattr(b, "attach_sec", None) is not None:
            timing["attach_ms"] = round(float(b.attach_sec) * 1000, 2)
        if getattr(b, "call_sec", None) is not None:
            timing["call_ms"] = round(float(b.call_sec) * 1000, 2)
        if getattr(b, "auto_session_how", None):
            timing["auto_session"] = b.auto_session_how
        if getattr(b, "auto_session_error", None):
            timing["auto_session_error"] = b.auto_session_error
        if getattr(b, "last_queue_wait_ms", None) is not None:
            timing["queue_wait_ms"] = b.last_queue_wait_ms
        if timing:
            prov["timing"] = timing
        prov["transport"] = TRANSPORT_BY_BACKEND.get(
            getattr(b, "name", None), getattr(b, "name", None))
    return prov


# ---------------------------------------------------------------- artifacts

#: artifact 的规范 role 取值
CANONICAL_ROLES = ("figure", "data", "log", "report", "other")


def collect_artifacts(value, ctx, cap=None, cwd=None):
    """从函数返回值里收集 artifact。

    约定：函数返回值是结构体且含 `artifacts` 字段时，
    `artifacts` 是 {role, path} 的数组（路径相对 --artifact-dir 解析）。
    CLI 负责补上 sha256 与字节数 ⇒ **role+sha256 集**可判定。

    :return: (artifacts, warnings)
    """
    warnings = []
    items = None
    if isinstance(value, dict):
        raw = value.get("artifacts")
        if raw is not None:
            items = raw
    if not items:
        return [], warnings
    if isinstance(items, dict):
        items = [items]
    base = ctx.artifact_dir or (cwd if cwd is not None else (ctx.cwd or ctx.cap_dir))
    out = []
    for item in items:
        if not isinstance(item, dict):
            warnings.append({"code": "ARTIFACT_MALFORMED",
                             "message": "artifact 条目不是对象，已忽略：%r" % (item,)})
            continue
        role = item.get("role") or "other"
        path = item.get("path")
        if not path:
            warnings.append({"code": "ARTIFACT_MALFORMED",
                             "message": "artifact 缺少 path，已忽略"})
            continue
        full = path if os.path.isabs(path) else os.path.abspath(os.path.join(base, path))
        if role not in CANONICAL_ROLES:
            warnings.append({
                "code": "ARTIFACT_ROLE_UNKNOWN",
                "message": "artifact role %r 不在规范集合 %s 里，已原样保留"
                           % (role, ", ".join(CANONICAL_ROLES)),
            })
        if not os.path.isfile(full):
            raise CliError(
                "ARTIFACT_MISSING",
                "能力声明的 artifact 文件不存在：%s" % full,
                path=full,
                detail={"role": role, "declared_path": path, "resolved_path": full},
            )
        out.append({
            "role": role,
            "path": full,
            "sha256": _sha256_file(full),
            "bytes": os.path.getsize(full),
        })
    out.sort(key=lambda a: (a["role"], a["path"]))
    return out, warnings


# ---------------------------------------------------------------- 命令：list

def cmd_list(ctx, positionals, opts):
    reg = ctx.registry()
    caps = discovery.scan_dirs(ctx.cap_dirs, reg, shallow=ctx.shallow_dirs)
    warnings = []
    broken = []
    seen = {}
    for cap in caps:
        if cap.get("signature_error"):
            broken.append(cap)
            warnings.append({
                "code": "CAPABILITY_SIGNATURE_UNPARSABLE",
                "message": "%s：%s" % (cap.get("relpath"), cap["signature_error"]["message"]),
            })
        if cap.get("id"):
            seen.setdefault(cap["id"], []).append(cap["relpath"])
    for cap_id, paths in sorted(seen.items()):
        if len(paths) > 1:
            warnings.append({
                "code": "DUPLICATE_CAPABILITY_ID",
                "message": "能力 id %s 出现在多个文件：%s（取第一个）"
                           % (cap_id, ", ".join(paths)),
            })
    if broken and opts.get("strict"):
        first = broken[0]
        raise CliError(
            "CAPABILITY_SIGNATURE_UNPARSABLE",
            "%s：%s" % (first.get("relpath"), first["signature_error"]["message"]),
            path=first.get("file"),
            detail={"broken": [c.get("relpath") for c in broken]},
        )
    payload_caps = []
    for cap in caps:
        item = {
            "id": cap.get("id"),
            "kind": cap.get("kind"),
            "file": cap.get("file"),
            "relpath": cap.get("relpath"),
            "signature": cap.get("signature"),
            "signature_error": cap.get("signature_error"),
            "docstring": cap.get("docstring"),
            "sha256": cap.get("sha256"),
            "bytes": cap.get("bytes"),
            "toolboxes": cap.get("toolboxes"),
            "params": cap.get("params") or [],
            "outputs": cap.get("outputs") or [],
            "params_declared": cap.get("params_declared") or {},
        }
        if cap.get("description"):
            item["description"] = cap["description"]
        payload_caps.append(item)
    if opts.get("brief"):
        payload_caps = [{"id": c["id"], "params": c["params"]} for c in payload_caps]
    return ok_envelope(
        type_="capability-list",
        provider="matlab-cli",
        input_={"cap_dir": ctx.cap_dir, "cap_dirs": ctx.cap_dirs,
                "registry": (reg or {}).get("path"),
                "brief": bool(opts.get("brief")), "strict": bool(opts.get("strict"))},
        output={"capabilities": payload_caps, "count": len(payload_caps),
                "cap_dir": ctx.cap_dir, "cap_dirs": ctx.cap_dirs,
                "registry": (reg or {}).get("path"),
                "signature_unparsable": [c.get("relpath") for c in broken]},
        warnings=warnings,
        provenance={"kind": "source-scan", "provider": "matlab-cli",
                    "evidence": [ctx.cap_dir], "residual": None,
                    "registry": (reg or {}).get("path")},
    )


# ---------------------------------------------------------------- 命令：schema

def cmd_schema(ctx, positionals, opts):
    what = (opts.get("what") or "all").lower()
    if what not in ("envelope", "errors", "type-mapping", "all"):
        raise CliError("USAGE_BAD_ARGUMENT",
                       "--what 取值：envelope|errors|type-mapping|all")
    out = {}
    if what in ("envelope", "all"):
        out["envelope"] = _load_json(os.path.join(SCHEMA_DIR, "envelope.schema.json"))
    if what in ("errors", "all"):
        out["errors"] = ERR_CODES and {
            "schema_version": "1.0",
            "exit_codes": [{"exit": c, "meaning": EXIT_MEANING[c]}
                           for c in sorted(EXIT_MEANING)],
            "error_codes": [
                {"code": code, "exit": ERR_CODES[code]["exit"],
                 "summary": ERR_CODES[code]["summary"],
                 "hint": ERR_CODES[code]["hint"],
                 "inherited_from_reference": ERR_CODES[code]["inherited_from_reference"]}
                for code in sorted(ERR_CODES)],
        }
    if what in ("type-mapping", "all"):
        out["type_mapping"] = type_mod.type_mapping_table()
    return ok_envelope(
        type_="schema",
        provider="matlab-cli",
        input_={"what": what},
        output=out,
        warnings=[],
        provenance={"kind": "schema", "provider": "matlab-cli",
                    "evidence": [SCHEMA_DIR], "residual": None},
    )


def _load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- 执行

def _shared_sessions():
    """本机所有共享 MATLAB 会话名（官方 shareEngine 名）。"""
    try:
        import matlab.engine as engmod
        return list(engmod.find_matlab())
    except Exception:
        return []


def _is_dead_session_error(err):
    """是不是"会话/引擎连接已经死了"（可自愈重试的错误）？"""
    msg = (getattr(err, "message", "") or "")
    return ("Unknown exception" in msg
            or "无法启动/连接 MATLAB 引擎" in msg
            or "Session is not available" in msg
            or "会话不可用" in msg)


def _touch_used_session(backend):
    """刷新本次调用所用共享会话的 last_used_at（P1-2）。

    只刷**附着在共享会话上**的调用：
      - daemon 快路径：DaemonBackend.attached_session（端点里带的会话名）；
      - engine 附着路径：EngineBackend.attached_session。
    自起引擎 / batch / runmat / fake 没有登记会话 ⇒ 空操作。

    口径：**成功与失败都刷新**（session.touch 有完整说明）——失败调用同样
    说明会话在被使用（超时意味着 MATLAB 还在算，更不能回收）；宁可多留
    一会儿，也不把正在用的会话回收掉。刷新本身 best-effort：状态目录
    不可写时绝不让一次已完成的调用失败。
    """
    name = getattr(backend, "attached_session", None)
    if not name:
        return
    try:
        session_mod.touch(name)
    except Exception:
        pass
# ---------------------------------------------------------------- 工作区隔离（P2-8）
#
# 病灶：常驻会话的基础工作区**跨调用存活**——上一次调用（run --expr /
# script）留在 base 里的变量，下一次调用仍读得到（实测复现：
# `run --expr 'leakvar=12345'` 之后 `run --expr 'leakvar+0'` 返回 12345）。
# Agent 多轮复用同一会话时会拿到"上一轮的中间状态"，极易误判。
#
# 语义（CONTRACT §9.7 冻结）：
#   - **默认清空**：凡本次调用经过基础工作区（run --expr / script /
#     run --capture-workspace）⇒ 调用开始前先清；纯 run <fn> 在函数
#     工作区执行，无残留通道，不清（快路径零新增开销）；
#   - 显式开关 `--keep-workspace`（MCP：keep_workspace）选择保留；
#   - 清空动作**可观测**：信封 output.workspace_cleared
#     （true=已清空 / false=显式保留 / null=无残留通道）；
#   - 只对**跨进程存活**的后端清：daemon（本地 socket 的共享会话）与
#     **附着状态**的 engine；batch / runmat / fake 每次调用都是新进程
#     ⇒ 进程级隔离，无跨调用残留，也不需要清（清了也是白付一次冷启动）。


def _workspace_is_persistent(backend):
    """该后端的基础工作区是否**跨调用存活**（才有残留问题）。"""
    if backend.name == "daemon":
        return True
    if backend.name == "engine" and getattr(backend, "attached", False):
        return True
    return False


def _clear_session_workspace(backend):
    """在基础工作区里跑一次 `clear`，清掉上一次调用留下的变量。

    走与正式调用**同一条** execute() 通道（engine=feval mc_exec；
    daemon=同一条本地 socket 协议）⇒ 不引入新协议、不改 daemon.py。
    刻意只清**变量**（plain clear）：不清函数缓存——`clear functions`
    会让 MATLAB 重新 JIT，快路径立刻劣化（性能纪律：不许回归）。

    daemon 路径**临时摘掉 cap_dir**：服务端对带 cap_dir 的请求会
    ensure_path（addpath + rehash + 目录指纹）——预清根本不需要路径
    （`clear` 与路径无关），白付一次 rehash 实测把快路径中位推高
    ~160 ms（284→447 ms）⇒ 性能回归，不许。摘掉后服务端跳过
    ensure_path，预清只剩一次 socket 往返 + 一次 feval。
    """
    td = tempfile.mkdtemp(prefix="matlab-cli-clear-")
    saved_cap_dir = getattr(backend, "cap_dir", None)
    try:
        code_file = os.path.join(td, "clear.m")
        with open(code_file, "w", encoding="utf-8", newline="\n") as f:
            f.write("clear\n")
        if backend.name == "daemon":
            backend.cap_dir = None
        try:
            backend.execute("exec", code_file, {}, cwd=None, capture=False)
        finally:
            if backend.name == "daemon":
                backend.cap_dir = saved_cap_dir
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _needs_workspace_clear(kind, capture):
    """本次调用是否**经过基础工作区**（才会被上一次调用的残留影响）。

    - `exec` / `script`：代码与脚本本就在基础工作区里跑 ⇒ 必须清；
    - `run --capture-workspace`：要**读回**基础工作区 ⇒ 先清再跑，
      读到的才是本次调用自己的变量；
    - 纯 `run <fn>`：MATLAB 函数在**自己的函数工作区**里执行，看不到
      也写不到基础工作区（要 evalin/assignin 是函数作者的显式选择，
      与 MATLAB 语义一致）⇒ 没有残留通道，不清——护栏测量的正是这条
      路径，零新增开销（实测：无条件预清会把快路径中位推高 ~39 ms）。
    """
    if kind in ("exec", "script"):
        return True
    return kind == "run" and bool(capture)


def _clear_workspace_before_call(backend, keep_workspace, kind="run",
                                 capture=False):
    """本次调用的工作区处置。返回 True=已清空 / False=显式保留 /
    None=本次调用与基础工作区之间没有残留通道（不经基础工作区，或
    batch/runmat/fake 进程级隔离）。

    清失败（后端错误）**向上抛**：让 _execute 的降级/自愈逻辑照常处理——
    脏工作区跑用户代码正是要防的事，绝不静默跳过。
    """
    if keep_workspace:
        return False
    if not _workspace_is_persistent(backend):
        return None
    if not _needs_workspace_clear(kind, capture):
        return None
    _clear_session_workspace(backend)
    return True


def _execute(ctx, kind, target, args, cwd=None, capture=False,
              cap_dir=None, keep_workspace=False):
    """跑一次 MATLAB，返回 (out, backend, mode, warnings, cleared)。

    `cleared`（P2-8）：True=调用前已清空基础工作区；False=--keep-workspace
    显式保留；None=后端进程级隔离。调用方把它写进信封 output.workspace_cleared。

    降级纪律：会话/引擎不可用时**自动退回 batch**，并把 mode 如实标成
    `degraded-batch` + 给出 warning——**绝不假装自己附着在会话上**。
    """
    warnings = []
    degraded = False
    cleared = None
    backend = ctx.backend()
    lock_name = None
    if backend.name == "engine":
        names = _shared_sessions()
        if ctx.session_name and ctx.session_name not in names:
            # 明确点名的会话不存在 -> 降级
            warnings.append({
                "code": "SESSION_DEGRADED_TO_BATCH",
                "message": "会话 %s 不存在，已降级到 batch 后端" % ctx.session_name,
            })
            degraded = True
            backend = ctx.switch_to_batch()
        else:
            lock_name = ctx.session_name or (names[0] if names else None)
    # P1-11：daemon 端点丢失 ⇒ **显式告警**（改前无提示，实测每次调用
    # 永久劣化 3.23×：引擎附着 712 ms vs 快路径 220 ms）。只在 auto 路径
    # 发（显式 --backend engine 是用户自己的选择，不告警）。
    if (ctx.backend_name == "auto" and ctx.endpoint_loss
            and backend.name != "daemon"):
        lost_names = ", ".join(
            str(x.get("session")) for x in ctx.endpoint_loss if x.get("session"))
        warnings.append({
            "code": "SESSION_ENDPOINT_LOST",
            "message": "常驻会话 %s 的请求服务端端点不可用，已回落到 %s 路径"
                       "（引擎附着实测约 712 ms/次，比快路径约 220 ms 慢约 3.2×；"
                       "不修复的话每次调用都走慢路径）。"
                       "修复：跑 `matlab-cli session restart --detached` 重建会话"
                       "（一次性约 15 s，之后恢复快路径）"
                       % (lost_names or "（未登记）", backend.name),
        })
    attempt = 0
    while True:
        attempt += 1
        try:
            if lock_name:
                lock = ctx.acquire_session_lock(lock_name)
                # P1-10：排队等待时间**如实进信封**（provenance.timing.
                # queue_wait_ms）——服务端知道的事客户端也必须知道，
                # 否则调用方无法判断"这次是慢还是排队"。
                try:
                    backend.last_queue_wait_ms = round(
                        float(getattr(lock, "waited", 0.0) or 0.0) * 1000, 2)
                except Exception:
                    pass
            if cap_dir:
                # 能力所在目录（包函数要加的是 +包目录的**父目录**）：
                # 让常驻进程把它显式加进 MATLAB 路径，否则新加的 +包目录不可见
                try:
                    backend.cap_dir = cap_dir
                except Exception:
                    pass
            # P2-8：调用开始前按语义处置基础工作区（默认清空）。
            # 放在 execute 之前 ⇒ 清与跑之间没有别的调用能插队
            # （daemon：服务端串行；engine 附着：还在同一把客户端锁内）。
            cleared = _clear_workspace_before_call(
                backend, keep_workspace, kind, capture)
            out = backend.execute(kind, target, args, cwd=cwd, capture=capture)
            # P1-2：调用结束后刷新 last_used_at（成功/失败都算"最近使用"，
            # 口径见 session.touch 与 CONTRACT §9.2）——空闲回收按"距最近
            # 一次使用"判定；修复前 touch() 无任何调用点 ⇒ 实际按注册时间计，
            # 长挂着不调的会话占着那 ~885 MB 不被回收。
            _touch_used_session(backend)
            break
        except CliError as e:
            # ⓪ **端点失效自愈**（B8-b，兑现 PERFORMANCE §8 的"崩溃自愈"）：
            #    连接阶段失败 ⇒ 请求**尚未送达** ⇒ 重放安全 ⇒ 重建会话/端点
            #    并**重试一次**。有界：每个进程最多自愈一次（ctx.self_healed），
            #    重建失败 ⇒ 落到下面的降级链（可判定错误），绝不无限重试。
            if (attempt == 1 and e.code == "BACKEND_UNAVAILABLE"
                    and getattr(e, "retry_safe", False)
                    and ctx.backend_name in ("auto", "daemon")
                    and not ctx.self_healed):
                ctx.self_healed = True
                healed = ctx.heal_daemon_endpoint()
                if healed:
                    warnings.append({
                        "code": "SESSION_RESTARTED",
                        "message": "常驻会话的请求服务端端点已失效，已重建会话并重试一次"
                                   "（新会话 %s）" % (healed.get("session") or "?"),
                    })
                    backend = ctx.switch_to_backend("daemon")
                    continue
            # ① 后端不可用 -> 降级到链上的下一个（daemon -> engine -> batch）
            nxt = None
            if e.code == "BACKEND_UNAVAILABLE" and ctx.backend_name == "auto":
                nxt = ctx.next_backend()
            if nxt is not None:
                degraded = True
                msg = "%s 后端不可用（%s），已降级到 %s 后端" % (
                    backend.name, e.message, nxt)
                if backend.name == "daemon":
                    # P1-11：端点失效回落要**点名劣化与修法**
                    if nxt == "engine":
                        msg += ("（请求服务端端点已失效；引擎附着实测约 712 ms/次，"
                                "比快路径约 220 ms 慢约 3.2×。跑 "
                                "`matlab-cli session restart --detached` 重建会话可恢复快路径）")
                    else:
                        msg += ("（请求服务端端点已失效；已退到 %s 路径。跑 "
                                "`matlab-cli session restart --detached` 重建会话可恢复快路径）"
                                % nxt)
                warnings.append({
                    "code": "SESSION_DEGRADED_TO_BATCH",
                    "message": msg,
                })
                if backend.name == "daemon":
                    # 端点失效：从登记表里摘掉，免得**每次**调用都白试一次
                    try:
                        ep = ctx.daemon_endpoint or {}
                        if ep.get("session"):
                            session_mod.clear_daemon_endpoint(ep["session"])
                    except Exception:
                        pass
                    # 也顺手回收**孤儿会话**（holder 死了、MATLAB 还活着）
                    try:
                        session_mod.heal()
                    except Exception:
                        pass
                backend = ctx.switch_to_backend(nxt)
                continue
            # ② 会话/引擎连接已经死了 -> **自愈并重试一次**
            #    （实测：会话被 stop 掉、或成了孤儿时，引擎会报
            #     "MATLAB 调用失败：Unknown exception" —— 重建会话即可）
            if (attempt == 1 and ctx.backend_name == "auto"
                    and _is_dead_session_error(e)):
                try:
                    session_mod.heal()
                except Exception:
                    pass
                warnings.append({
                    "code": "SESSION_RESTARTED",
                    "message": "会话已失效（%s），已重建会话并重试" % e.message,
                })
                backend = ctx.switch_to_backend("engine")
                continue
            # P1-2：失败也刷新 last_used_at——失败调用同样说明会话在被使用
            # （TIMEOUT 意味着 MATLAB 还在算，回收它等于杀掉在跑的计算）；
            # 口径见 session.touch 与 CONTRACT §9.2。
            _touch_used_session(backend)
            raise
    if backend.name == "fake":
        mode = MODE_FAKE_BACKEND
    elif getattr(backend, "attached", False):
        mode = MODE_ATTACHED
    elif backend.name == "batch":
        mode = MODE_DEGRADED_BATCH if degraded else MODE_ONE_SHOT_BATCH
    elif backend.name == "runmat":
        mode = MODE_ONE_SHOT_RUNMAT
    else:
        mode = MODE_ENGINE_SELF_STARTED
    ctx.mode = mode
    return out, backend, mode, warnings, cleared


#: MATLAB 异常分类 -> 稳定错误码
_ERROR_CLASS_CODES = {
    "output_type_unsupported": "OUTPUT_TYPE_UNSUPPORTED",
    "input_type_unsupported": "INPUT_TYPE_UNSUPPORTED",
    "runtime": "RUNTIME_ERROR",
}


def _raise_runtime(out, target):
    """把 MATLAB 侧的失败翻译成**稳定错误码**（绝不只给人类文本）。"""
    if out.get("ok"):
        return
    exceptions = []
    exc = out.get("identifier")
    msg = out.get("message") or "未知错误"
    if exc:
        exceptions.append({
            "identifier": exc,
            "message": msg,
            "stack": out.get("stack") or [],
        })
    code = _ERROR_CLASS_CODES.get(out.get("error_class") or "runtime", "RUNTIME_ERROR")
    raise CliError(
        code,
        "MATLAB 报错：%s" % msg,
        path=target,
        detail={"exceptions": exceptions,
                "identifier": exc,
                "error_class": out.get("error_class"),
                "stack": out.get("stack") or []},
    )


def _declared_types(cap):
    out = {}
    for name, info in (cap.get("params_declared") or {}).items():
        if isinstance(info, dict) and info.get("type"):
            out[name] = info["type"]
    return out


def _validate_args(args, where="--args"):
    """入参体检 + 体积：**一次**完成嵌套深度（P0-2）、非有限值（P0-5）、
    规模上限（§9.4）三项；三项都显式报错给 code，不静默截断/降级。

    为什么合并（2026-11-30 P1 护栏/基线线）：改前是
    scan_json_tree（逐元素 Python 循环）＋ json.dumps（算体积）**两遍**
    ⇒ 1e6 标量的传参光体检就多付约 151 ms（float 口径实测 153.7 ms），
    bigdata 余量被白吃一角。现在：
      - 深度：scan_json_depth 只压容器，宽而浅的结构走 C 级 type 集合快路；
      - 非有限值 + 体积：**同一次** C 序列化（allow_nan=False）拿到——
        非有限值会炸 ValueError，此时才跑一遍 scan_json_tree 取精确 path
        （错误路径，成本无关）。

    可观测行为与改前**逐字一致**：嵌套 ≥65 层 / 含 NaN·±Infinity /
    超过 max_arg_bytes，分别报 INPUT_INVALID_VALUE（带 path）、
    INPUT_INVALID_VALUE（带 path）、INPUT_TOO_LARGE，都退 3。
    """
    # 深度判定排在序列化之前：超深层报的必须是 INPUT_INVALID_VALUE
    scan_json_depth(args, where=where)
    try:
        blob = json.dumps(args, ensure_ascii=False, allow_nan=False)
    except ValueError:
        # NaN/±Infinity（如 1e999 解析成 inf）：交给迭代式体检给精确 path
        scan_json_tree(args, where=where, finite=True)
        # 理论不可达：体检没报错 ⇒ 显式报错，绝不静默放行
        raise CliError(
            "INPUT_INVALID_VALUE",
            "%s 含无法序列化的数值" % where,
            path="$",
            hint="把非法数值改成字符串占位或分次计算")
    except RecursionError:
        raise CliError(
            "INPUT_INVALID_VALUE",
            "%s 的 JSON 嵌套超过 %d 层上限（序列化时即超出）"
            % (where, MAX_JSON_DEPTH),
            hint="把嵌套结构拆平或分块传参（数据大可改用 --args-file）")
    limit = int(load_config().get("max_arg_bytes") or DEFAULT_MAX_ARG_BYTES)
    size = len(blob.encode("utf-8"))
    if size > limit:
        raise CliError(
            "INPUT_TOO_LARGE",
            "入参 %.1f MB 超过上限 %.1f MB" % (size / 1048576.0,
                                             limit / 1048576.0),
            detail={"bytes": size, "limit_bytes": limit},
            hint="把数据分块传（每块单独调用），"
                 "或调大配置 <状态目录>/config.json 里的 max_arg_bytes")
    return size


def _response_limit():
    # 回包体积上限（配置 max_response_bytes 可调，默认 DEFAULT_MAX_RESPONSE_BYTES）。
    try:
        return int(load_config().get("max_response_bytes")
                   or DEFAULT_MAX_RESPONSE_BYTES)
    except (TypeError, ValueError):
        return DEFAULT_MAX_RESPONSE_BYTES


def _enforce_response_cap(output, where):
    # **回包体积上限**（P1-8）：超限显式报错，绝不静默截断。
    # 口径与入参侧 INPUT_TOO_LARGE 对称：按 json.dumps(output) 的
    # UTF-8 字节数计量（同 canonical_json 的 ensure_ascii=False 口径），
    # 超过上限抛 OUTPUT_TOO_LARGE（退 3），detail 带 bytes/limit_bytes，
    # hint 指引分块或改走 artifacts。
    try:
        blob = json.dumps(output, ensure_ascii=False, allow_nan=False)
    except ValueError:
        # 非有限值：信封方向由 canonical_json 兜底（§1.6），此处不重复判定。
        raise
    size = len(blob.encode("utf-8"))
    limit = _response_limit()
    if size > limit:
        raise CliError(
            "OUTPUT_TOO_LARGE",
            "%s 的回包 %.1f MB 超过上限 %.1f MB"
            % (where, size / 1048576.0, limit / 1048576.0),
            detail={"bytes": size, "limit_bytes": limit, "scope": "output"},
            hint="把结果分块取回（每次取一段），或让能力把大数据写成文件、"
                 "用 artifacts 契约取回（role+sha256 可判定）；"
                 "确需更大回包可调大 <状态目录>/config.json 里的 "
                 "max_response_bytes（默认 %d MB）"
                 % (DEFAULT_MAX_RESPONSE_BYTES // (1024 * 1024)))
    return size


def _load_perf_baseline():
    # 读性能基线文件（tools/perf-baseline.json，schema 2.0）。
    # doctor 的性能数字**引用**这里（P2-2：不写死）；文件缺失/损坏时
    # 返回 None —— 调用方必须显式标注"无基线"，绝不拿写死数字冒充实测。
    try:
        with open(PERF_BASELINE_PATH, "r", encoding="utf-8") as f:
            base = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(base, dict) or base.get("schema_version") != "2.0":
        return None
    th = base.get("thresholds")
    if not isinstance(th, dict) or "fast_path_ms" not in th:
        return None
    return base

def _parse_set_values(values):
    """--set name=<json> -> {变量名: 值}"""
    out = {}
    for item in (values or []):
        if "=" not in item:
            raise CliError(
                "USAGE_BAD_ARGUMENT",
                "--set 必须是 name=<json>：%s" % item,
                path="--set")
        name, raw = item.split("=", 1)
        name = name.strip()
        if not name.isidentifier():
            raise CliError(
                "USAGE_BAD_ARGUMENT",
                "--set 的变量名必须是合法 MATLAB 标识符：%s" % name,
                path="--set")
        try:
            # 与 cmd_run 同口径：拒绝 NaN/Infinity 字面量（P0-5）、
            # 接住解析期 RecursionError（P0-2）。
            out[name] = json.loads(
                raw, parse_constant=_reject_non_finite_literal)
        except _NonFiniteJSONLiteral as e:
            raise CliError(
                "INPUT_INVALID_JSON",
                "--set %s 的值不是合法 JSON：%s" % (name, e),
                path=name,
                hint=('NaN/Infinity/-Infinity **不是合法 JSON 字面量**'
                      '（RFC 8259）；需要非有限值时改用字符串占位，或分次计算。'))
        except RecursionError:
            raise CliError(
                "INPUT_INVALID_VALUE",
                "--set %s 的值嵌套超过 %d 层上限（解析时即超出）"
                % (name, MAX_JSON_DEPTH),
                path=name,
                hint="把嵌套结构拆平或分块传参")
        except ValueError as e:
            raise CliError(
                "INPUT_INVALID_JSON",
                "--set %s 的值不是合法 JSON：%s" % (name, e),
                path=name)
        # 迭代式体检：嵌套超限 / 非有限值都显式报错（P0-2 / P0-5）。
        scan_json_tree(out[name], where="--set %s" % name)
    return out


def _normalize_workspace(items):
    """MATLAB 工作区变量列表 -> {变量名: {class, size, value}}"""
    out = {}
    for it in (items or []):
        if isinstance(it, dict) and it.get("name"):
            out[it["name"]] = {
                "class": it.get("class"),
                "size": it.get("size"),
                "value": it.get("value"),
            }
    return out


def _cmd_exec(ctx, opts):
    """**通用入口**：在 MATLAB 基础工作区里跑任意代码，可读写工作区变量。

    这是"覆盖 MATLAB 全部能力"的关键机制之一：
    不为每个函数加命令，而是给一个**通用入口**。
    """
    code = opts.get("expr")
    sets = _parse_set_values(opts.get("set"))
    td = tempfile.mkdtemp(prefix="matlab-cli-exec-")
    try:
        code_file = os.path.join(td, "code.m")
        with open(code_file, "w", encoding="utf-8", newline="\n") as f:
            f.write(code)
            f.write("\n")
        started = now_iso()
        t0 = time.perf_counter()
        out, backend, mode, warnings, cleared, *_rest = _execute(
            ctx, "exec", code_file, sets,
            cwd=ctx.cwd or os.getcwd(), capture=True,
            keep_workspace=bool(opts.get("keep_workspace")))
        duration_ms = round((time.perf_counter() - t0) * 1000, 2)
        if not out.get("ok"):
            _raise_runtime(out, "exec")
        code_error = out.get("code_error")
        if code_error:
            excs = code_error if isinstance(code_error, list) else [code_error]
            first = excs[0] if excs else {}
            raise CliError(
                "RUNTIME_ERROR",
                "MATLAB 报错：%s" % (first.get("message") or "未知错误"),
                path="--expr",
                detail={"exceptions": excs})
        ws = _normalize_workspace(out.get("workspace"))
        for d in out.get("diagnostics") or []:
            warnings.append({"code": d.get("code"), "message": d.get("message")})
        payload_output = {"value": out.get("value"),
                          "console": out.get("console", ""),
                          "workspace": ws, "artifacts": []}
        _enforce_response_cap(payload_output, "run --expr")
        return ok_envelope(
            type_="exec",
            provider="matlab:%s" % ((ctx.info() or {}).get("version") or "unknown"),
            input_={"expr": code, "set": sets},
            output=dict(payload_output, workspace_cleared=cleared),
            warnings=warnings,
            provenance=build_provenance(ctx, "matlab-execution", backend.name,
                                        "expr", args=sets, started_at=started,
                                        duration_ms=duration_ms))
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _check_toolbox_dependencies(ctx, cap):
    """能力声明了工具箱依赖时的**调用前预检**（P1-1）。

    语义（绝不静默降级）：
      - 只声明 MATLAB（基础产品）⇒ 不触发探测：MATLAB 缺失时后端启动本身
        就会响亮报错，预检只会给 batch 冷路径白加一次 MATLAB 冷启动。
      - 声明了别的工具箱但**探不到清单**（探测失败）⇒ CAPABILITY_UNAVAILABLE，
        点名探测失败原因，不猜"装没装"。
      - 缺件 / 许可不可用 ⇒ CAPABILITY_DEPENDENCY_MISSING，点名缺什么。
    """
    declared = [str(b).strip() for b in (cap.get("toolboxes") or [])
                if str(b).strip()]
    needed = [b for b in declared if b.lower() != "matlab"]
    if not needed:
        return
    cap_name = cap.get("id") or cap.get("name") or "?"
    info = ctx.info() or {}
    boxes = info.get("toolboxes")
    if boxes is None:
        raise CliError(
            "CAPABILITY_UNAVAILABLE",
            "无法确认能力 %s 的工具箱依赖：MATLAB 侧工具箱探测失败（%s）"
            % (cap_name, info.get("toolboxes_error") or "探测结果缺失"),
            hint="先跑 `matlab-cli doctor` 看探测失败的原因，修复后重试")
    installed = {}
    for b in boxes:
        installed[str(b.get("name") or "").strip().lower()] = b
    missing, unlicensed = [], []
    for want in needed:
        got = installed.get(want.lower())
        if got is None:
            missing.append(want)
        elif not got.get("license_available"):
            unlicensed.append(want)
    if missing or unlicensed:
        parts = []
        if missing:
            parts.append("未安装：%s" % ", ".join(missing))
        if unlicensed:
            parts.append("许可不可用：%s" % ", ".join(unlicensed))
        raise CliError(
            "CAPABILITY_DEPENDENCY_MISSING",
            "能力 %s 需要 %s，但本机%s"
            % (cap_name, "、".join(needed), "；".join(parts)),
            hint="安装/启用缺失的工具箱并确认许可后重试；"
                 "`matlab-cli doctor --surface` 可看当前已装工具箱与许可状态",
            detail={"declared": declared, "missing": missing,
                    "license_unavailable": unlicensed,
                    "installed": [b.get("name") for b in boxes]})


def _parse_run_args(opts):
    raw = opts.get("args")
    args_file = opts.get("args_file")
    if raw is not None and args_file:
        # 两个入参通道同时指定 = 互斥冲突（P1-4）。改前 --args-file 静默
        # 覆盖 --args，调用方看不到自己传的东西被换了。
        raise CliError(
            "USAGE_CONFLICTING_ARGUMENTS",
            "--args 与 --args-file 同时指定（二者都是入参通道，只能选一个）",
            path="--args",
            hint="小数据用 --args '<json>'；大数据（Windows 命令行 32K 上限）"
                 "用 --args-file <path>")
    if args_file:
        # **大数据走文件**：Windows 的命令行只有 32K，
        # 实测 1e4 个数字（约 48 KB）就已经超了（WinError 206）。
        path = os.path.abspath(args_file)
        if not os.path.isfile(path):
            raise CliError("USAGE_BAD_ARGUMENT",
                           "--args-file 指向的文件不存在：%s" % path,
                           path="--args-file")
        try:
            # ⚠️ **utf-8-sig**：Windows PowerShell 5.1 的
            # `Set-Content -Encoding utf8` 会写 **UTF-8 BOM**，
            # 用普通 utf-8 读会让 json.loads 报 "Unexpected UTF-8 BOM"。
            # utf-8-sig 对**无 BOM** 的文件完全等价 ⇒ 两种都能读。
            with open(path, "r", encoding="utf-8-sig") as f:
                raw = f.read()
        except OSError as e:
            raise CliError("USAGE_BAD_ARGUMENT",
                           "读不到 --args-file：%s" % e, path="--args-file")
    if raw is None:
        # 零参能力可直接 run <fn>：省略 --args 等价于显式 {}。
        # 只改局部 raw，不改 opts；--expr 的互斥判定发生在上面，
        # 不会把这个缺省值误当成显式传入的 --args。
        raw = "{}"
    if not raw or raw.isspace():
        # P1-4：INPUT_EMPTY 的**真实触发点**——输入源确实没有内容。
        # 改前空文件/空串报 INPUT_INVALID_JSON（"Expecting value"），
        # 把"没有内容"说成"内容不合法"；字典里白躺一个 INPUT_EMPTY。
        # 用 isspace() 而非 raw.strip()：大数据（MB 级）不白复制一份。
        raise CliError(
            "INPUT_EMPTY",
            "%s 的输入为空（没有读到内容）"
            % ("--args-file：%s" % os.path.abspath(args_file)
               if args_file else "--args"),
            path="--args-file" if args_file else "--args",
            hint="确认输入源里有内容：--args 传 JSON 对象字面量，"
                 "--args-file 指向非空的 JSON 文件")
    try:
        # parse_constant：NaN/Infinity/-Infinity 字面量显式拒绝（P0-5）——
        # 它们不是合法 JSON，混进信封就是裸 token，严格解析器会崩。
        args = json.loads(raw, parse_constant=_reject_non_finite_literal)
    except _NonFiniteJSONLiteral as e:
        raise CliError(
            "INPUT_INVALID_JSON", "--args 不是合法 JSON：%s" % e,
            hint=('NaN/Infinity/-Infinity **不是合法 JSON 字面量**'
                  '（RFC 8259）；需要非有限值时改用字符串占位，或分次计算。'))
    except RecursionError:
        # 纯 Python 扫描器在数千层处爆栈：输入病态 ⇒ 输入非法（退 3），
        # 不是内部错误（P0-2：改前这里是 exit=5 INTERNAL_ERROR）。
        raise CliError(
            "INPUT_INVALID_VALUE",
            "--args 的 JSON 嵌套超过 %d 层上限（解析时即超出）"
            % MAX_JSON_DEPTH,
            hint="把嵌套结构拆平或分块传参（数据大可改用 --args-file）")
    except ValueError as e:
        raise CliError(
            "INPUT_INVALID_JSON", "--args 不是合法 JSON：%s" % e,
            hint=('检查 JSON 写法。**若是 Windows PowerShell 5.1**：'
                  '它会**剥掉内层双引号**（`{"a":2}` 被传成 `{a:2}`）⇒ '
                  '命令行里**没有**可靠的 JSON 写法（单引号 / 反斜杠转义 / '
                  '反引号转义实测都会被吃掉）。'
                  '绕法：① 改用 `--args-file <path>`（JSON 写文件；UTF-8 带不带 BOM 都能读）；'
                  '② 换 **pwsh 7+**（PowerShell 7 的原生参数传递不剥引号）；'
                  '③ 换 cmd/bash 时用双引号包单引号。'))
    if not isinstance(args, dict):
        raise CliError("INPUT_NOT_OBJECT", "--args 必须是 JSON 对象")
    # 体检 + 体积一次完成：嵌套超限（P0-2）/ 非有限值（P0-5）/
    # 超大规模（§9.4）都显式报错。深度判定排在序列化之前，保证超深层
    # 报 INPUT_INVALID_VALUE 而不是体积/序列化错误。
    _validate_args(args, where="--args")

    return args


def _prepare_run(ctx, fn, args):
    cap = discovery.find_capability(ctx.cap_dirs, fn, ctx.registry(),
                                 shallow=ctx.shallow_dirs)
    # P2-6：扫描根目录本身是 +pkg 包目录时，包函数名在 MATLAB 侧**无法解析**
    # （包解析要求 +pkg 的**父目录**在路径上，而 run 的 CWD = 能力根目录）。
    # 发现面会照常列出 pkg.fn（COVERAGE.md 能力发现 15 行的约束说的就是
    # 这件事），但调用必然失败——在这里显式报错，不让它变成一个看不懂的
    # MATLAB 运行期错误（"未定义函数 'pkg.fn'"）。
    if (cap.get("package")
            and os.path.basename(cap.get("root") or "").startswith("+")):
        raise CliError(
            "USAGE_BAD_ARGUMENT",
            "能力 %s 的根目录是包目录本身（%s）：MATLAB 的包解析要求 "
            "+pkg 的父目录在路径上，从包目录内调 pkg.fn 必然失败"
            % (fn, cap.get("root")),
            path="--cap-dir",
            hint="让能力根目录成为 +pkg 的父目录：cd 到 %s 的上层目录"
                 "（零参数发现），或用 --cap-dir 显式指向上层目录"
                 % (cap.get("root") or ""))
    # 工具箱依赖预检（P1-1）：缺件/许可不可用在这里就点名报错，
    # 不让调用进到 MATLAB 里报一堆看不懂的错。
    _check_toolbox_dependencies(ctx, cap)
    warnings = []
    ordered = {}
    params = list(cap.get("params") or [])
    has_varargin = "varargin" in params
    for p in params:
        if p == "varargin":
            continue
        if p in args:
            ordered[p] = args[p]
        else:
            raise CliError(
                "INPUT_MISSING_FIELD",
                "缺少参数 %s（函数签名：%s）" % (p, ", ".join(params)),
                path=p,
                hint="按 `matlab-cli list --json` 里的 params 补齐",
            )
    extra = sorted(set(args.keys()) - set(params))
    if extra and not has_varargin:
        warnings.append({
            "code": "EXTRA_ARGUMENTS_IGNORED",
            "message": "函数 %s 不接受这些参数，已忽略：%s" % (fn, ", ".join(extra)),
        })
    elif extra and has_varargin:
        for k in extra:
            ordered[k] = args[k]

    type_mod.validate_declared_args(ordered, _declared_types(cap), fn)

    # CWD = 能力的**根目录**（不是 .m 所在目录）：
    # 包函数的 .m 在 <root>/+pkg/ 下，若 CWD 落在 +pkg 里，
    # MATLAB 的包解析会失效（实测"未定义函数 'demo.demo_util'"）。
    run_cwd = (ctx.cwd or cap.get("root")
               or os.path.dirname(cap.get("file") or ctx.cap_dir))
    return cap, ordered, warnings, run_cwd


def _finish_run(ctx, fn, args, cap, ordered, warnings, exec_warnings, out,
                 backend, mode, cleared, started, duration_ms, cwd_override=None,
                 batch_transport=None):
    warnings.extend(exec_warnings)

    if not out.get("ok"):
        _raise_runtime(out, fn)
    value = out.get("value")
    artifacts, art_warnings = collect_artifacts(value, ctx, cap, cwd=cwd_override)
    warnings.extend(art_warnings)
    for d in out.get("diagnostics") or []:
        warnings.append({"code": d.get("code"), "message": d.get("message")})

    payload_output = {"value": value, "console": out.get("console", ""),
                      "artifacts": artifacts,
                      "workspace": _normalize_workspace(out.get("workspace"))}
    _enforce_response_cap(payload_output, "run %s" % fn)

    payload = ok_envelope(
        type_=fn,
        provider="matlab:%s" % ((ctx.info() or {}).get("version") or "unknown"),
        input_=args,
        output=dict(payload_output, workspace_cleared=cleared),
        warnings=warnings,
        provenance=build_provenance(ctx, "matlab-execution", backend.name, fn,
                                    cap=cap, args=ordered, started_at=started,
                                    duration_ms=duration_ms),
    )
    if batch_transport:
        payload["provenance"]["batch_transport"] = batch_transport
    return payload


def _batch_input(opts):
    if opts.get("batch") is not None:
        return {"batch": opts.get("batch")}
    path = opts.get("batch_file")
    return {"batch_file": os.path.abspath(path) if path else path}


def _batch_item(payload, index, exit_code):
    item = dict(payload)
    item["index"] = index
    item["ok"] = bool(payload.get("ok"))
    err = payload.get("error")
    item["code"] = err.get("code") if err else None
    item["exit_code"] = int(exit_code)
    return item


def _batch_error_result(index, err, input_=None, batch_transport="sequential"):
    provenance = {"batch_transport": batch_transport}
    payload = err_envelope(err, input_=input_, provenance=provenance)
    return _batch_item(payload, index, err.exit_code)


def _batch_failure_envelope(err, input_, started, duration_ms):
    result = _batch_error_result(0, err, input_=input_)
    provenance = {
        "kind": "matlab-execution",
        "provider": "matlab-cli",
        "call_started_at": started,
        "duration_ms": duration_ms,
        "batch_transport": "sequential",
        "evidence": [],
        "residual": None,
    }
    payload = ok_envelope(
        type_="batch", provider="matlab-cli", input_=input_,
        output={"results": [result],
                "summary": {"total": 1, "succeeded": 0, "failed": 1}},
        warnings=list(result.get("warnings") or []),
        provenance=provenance, error=result.get("error"))
    payload["ok"] = False
    return payload


def _check_batch_conflicts(opts):
    keys = [key for key in ("batch", "batch_file", "expr", "args", "args_file")
            if opts.get(key) is not None]
    if len(keys) > 1:
        labels = ["--" + key.replace("_", "-") for key in keys]
        raise CliError(
            "USAGE_CONFLICTING_ARGUMENTS",
            "%s 互斥，只能指定一个" % "、".join(labels),
            path=labels[1],
            hint="批量调用只用 --batch 或 --batch-file；单条调用用 --args/--args-file，表达式用 --expr")


def _load_batch(opts):
    if opts.get("batch") is not None:
        raw = opts.get("batch")
        source = "--batch"
    else:
        source = "--batch-file"
        path = os.path.abspath(opts.get("batch_file") or "")
        if not os.path.isfile(path):
            raise CliError("USAGE_BAD_ARGUMENT",
                           "--batch-file 指向的文件不存在：%s" % path,
                           path="--batch-file")
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                raw = f.read()
        except OSError as e:
            raise CliError("USAGE_BAD_ARGUMENT",
                           "读不到 --batch-file：%s" % e,
                           path="--batch-file")
        except UnicodeDecodeError as e:
            raise CliError("INPUT_INVALID_JSON",
                           "--batch-file 不是合法 UTF-8：%s" % e,
                           path="--batch-file",
                           hint="把批量 JSON 文件保存为 UTF-8（可带 BOM）后重试")
    if not isinstance(raw, str):
        raise CliError("USAGE_BAD_ARGUMENT", "%s 必须是 JSON 文本" % source,
                       path=source)
    if not raw or raw.isspace():
        raise CliError(
            "INPUT_EMPTY", "%s 的输入为空（没有读到内容）" % source,
            path=source,
            hint="确认输入源里有内容：--batch 传 JSON 数组，--batch-file 指向非空 JSON 文件")
    try:
        items = json.loads(raw, parse_constant=_reject_non_finite_literal)
    except _NonFiniteJSONLiteral as e:
        raise CliError(
            "INPUT_INVALID_JSON", "%s 不是合法 JSON：%s" % (source, e),
            hint="NaN/Infinity/-Infinity 不是合法 JSON 字面量（RFC 8259）")
    except RecursionError:
        raise CliError(
            "INPUT_INVALID_VALUE",
            "%s 的 JSON 嵌套超过 %d 层上限（解析时即超出）"
            % (source, MAX_JSON_DEPTH),
            hint="把嵌套结构拆平或分块传参")
    except ValueError as e:
        raise CliError(
            "INPUT_INVALID_JSON", "%s 不是合法 JSON：%s" % (source, e),
            hint="检查 JSON 数组写法；Windows PowerShell 5.1 可改用 --batch-file 避免引号被剥掉")
    if not isinstance(items, list):
        raise CliError(
            "INPUT_SCHEMA_VIOLATION", "%s 的顶层必须是 JSON 数组" % source,
            path=source,
            hint="使用 [{\"name\": \"fn\", \"args\": {...}}, ...]；每项是一个调用")
    return items


def _prepare_batch_item(ctx, item, index, default_fn, opts):
    where = "--batch[%d]" % index
    if not isinstance(item, dict):
        raise CliError("USAGE_BAD_ARGUMENT", "%s 必须是 JSON 对象" % where,
                       path=where)
    fn = item.get("fn")
    if fn is None:
        fn = item.get("target")
    if fn is None:
        fn = item.get("name")
    if fn is None:
        fn = default_fn
    if fn is None:
        raise CliError(
            "USAGE_MISSING_ARGUMENT",
            "%s 缺少函数名（name/fn/target）" % where,
            path=where + ".name",
            hint="给每项写 name（或 fn/target）；也可在 run 后给一个位置参数作为所有项的函数名")
    if not isinstance(fn, str) or not fn.strip():
        raise CliError("USAGE_BAD_ARGUMENT",
                       "%s 的函数名必须是非空字符串" % where,
                       path=where + ".name")
    args = item.get("args", {})
    if not isinstance(args, dict):
        raise CliError("INPUT_NOT_OBJECT",
                       "%s.args 必须是 JSON 对象" % where,
                       path=where + ".args")
    _validate_args(args, where=where + ".args")
    cwd_override = item.get("cwd")
    if cwd_override is not None and (not isinstance(cwd_override, str)
                                     or not cwd_override.strip()):
        raise CliError("USAGE_BAD_ARGUMENT",
                       "%s.cwd 必须是非空字符串或 null" % where,
                       path=where + ".cwd")
    capture = item.get("capture", bool(opts.get("capture_workspace")))
    keep_workspace = item.get("keep_workspace",
                              bool(opts.get("keep_workspace")))
    if not isinstance(capture, bool):
        raise CliError("USAGE_BAD_ARGUMENT", "%s.capture 必须是布尔值" % where,
                       path=where + ".capture")
    if not isinstance(keep_workspace, bool):
        raise CliError("USAGE_BAD_ARGUMENT",
                       "%s.keep_workspace 必须是布尔值" % where,
                       path=where + ".keep_workspace")
    cap, ordered, warnings, run_cwd = _prepare_run(ctx, fn, args)
    return {
        "fn": fn, "args": args, "cap": cap, "ordered": ordered,
        "warnings": warnings, "cwd": cwd_override or run_cwd,
        "cwd_override": cwd_override, "capture": capture,
        "keep_workspace": keep_workspace,
    }


def _run_batch_sequential(ctx, prep):
    started = now_iso()
    t0 = time.perf_counter()
    out, backend, mode, exec_warnings, cleared, *_rest = _execute(
        ctx, "run", prep["fn"], prep["ordered"], cwd=prep["cwd"],
        capture=prep["capture"], keep_workspace=prep["keep_workspace"],
        cap_dir=prep["cap"].get("root"))
    duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    return _finish_run(
        ctx, prep["fn"], prep["args"], prep["cap"], prep["ordered"],
        prep["warnings"], exec_warnings, out, backend, mode, cleared, started,
        duration_ms, cwd_override=prep["cwd_override"],
        batch_transport="sequential")


def _run_batch_daemon_result(ctx, prep, record, backend):
    ctx.mode = MODE_ATTACHED
    if not record.get("ok"):
        err = record.get("error") or {}
        raise CliError(
            err.get("code") or "INTERNAL_ERROR",
            err.get("message") or "常驻会话返回失败",
            path=err.get("path"), hint=err.get("hint"),
            detail=err.get("detail"))
    return _finish_run(
        ctx, prep["fn"], prep["args"], prep["cap"], prep["ordered"],
        prep["warnings"], [], record.get("result") or {}, backend, MODE_ATTACHED,
        record.get("workspace_cleared"), record.get("started_at"),
        record.get("duration_ms"), cwd_override=prep["cwd_override"],
        batch_transport="daemon-batch")


def cmd_run_batch(ctx, positionals, opts):
    started = now_iso()
    t0 = time.perf_counter()
    try:
        _check_batch_conflicts(opts)
        items = _load_batch(opts)
    except CliError as e:
        return _batch_failure_envelope(
            e, _batch_input(opts), started,
            round((time.perf_counter() - t0) * 1000, 2))

    default_fn = positionals[0] if positionals else None
    results = [None] * len(items)
    prepared = []
    for index, item in enumerate(items):
        try:
            prep = _prepare_batch_item(ctx, item, index, default_fn, opts)
            prepared.append((index, prep))
        except CliError as e:
            results[index] = _batch_error_result(
                index, e, input_=item if isinstance(item, dict) else {"item": item})
        except Exception as e:
            err = CliError("INTERNAL_ERROR", "批量项预检失败：%s" % e)
            results[index] = _batch_error_result(
                index, err, input_=item if isinstance(item, dict) else {"item": item})

    batch_transport = "sequential"
    fallback_warnings = []
    records = None
    backend = None
    backend_error = None
    if prepared:
        try:
            # auto 的冷启动也必须先尝试默认 daemon：否则首批 N 项会落成
            # engine 逐项往返（只有后续进程才复用到 daemon），违背批量合并
            # 往返的默认路径。显式后端与 --no-auto-session 的选择不变。
            if ctx.backend_name == "auto" and ctx.auto_session:
                try:
                    ctx.daemon_endpoint = ctx._resolve_daemon_endpoint()
                except CliError as e:
                    fallback_warnings.append({
                        "code": "BATCH_SEQUENTIAL_FALLBACK",
                        "message": "auto 批量未能预起常驻会话（%s），显式降级为 sequential" % e,
                    })
            backend = ctx.backend()
            execute_batch = getattr(backend, "execute_batch", None)
            if backend.name == "daemon" and execute_batch is not None:
                calls = [{
                    "op": "run", "target": prep["fn"], "args": prep["ordered"],
                    "cwd": prep["cwd"], "capture": prep["capture"],
                    "keep_workspace": prep["keep_workspace"],
                    "cap_dir": prep["cap"].get("root"),
                    "timeout": ctx.timeout,
                } for _index, prep in prepared]
                try:
                    candidate = execute_batch(calls)
                    if not isinstance(candidate, list) or len(candidate) != len(calls):
                        raise CliError(
                            "BACKEND_UNAVAILABLE",
                            "daemon batch 响应条数不符（期望 %d，实际 %s）"
                            % (len(calls), len(candidate) if isinstance(candidate, list) else "非数组"),
                            hint="已降级为 sequential；可跑 matlab-cli doctor 检查请求服务端")
                    records = candidate
                    batch_transport = "daemon-batch"
                    _touch_used_session(backend)
                except Exception as e:
                    if getattr(e, "batch_retry_safe", False):
                        fallback_warnings.append({
                            "code": "BATCH_SEQUENTIAL_FALLBACK",
                            "message": "批量请求尚未发送（%s），已显式降级为 sequential；本次不是一次 socket 往返" % e,
                        })
                    else:
                        # 请求可能已被服务端部分/全部执行：绝不自动重放，
                        # 否则会重复文件写入等副作用并掩盖首次不确定结果。
                        batch_transport = "daemon-batch"
                        backend_error = CliError(
                            getattr(e, "code", None) or "BACKEND_UNAVAILABLE",
                            "批量执行结果不确定，未自动重放：%s" % e,
                            hint="先确认会话与副作用状态，再由调用方显式重试；"
                                 "不要盲目重发整批",
                            detail=getattr(e, "detail", None))
            elif backend.name == "daemon":
                fallback_warnings.append({
                    "code": "BATCH_SEQUENTIAL_FALLBACK",
                    "message": "daemon 后端没有 execute_batch，已显式降级为 sequential；本次不是一次 socket 往返",
                })
        except Exception as e:
            backend_error = e

    if records is not None:
        ctx.mode = MODE_ATTACHED
        for (index, prep), record in zip(prepared, records):
            try:
                if not isinstance(record, dict):
                    raise CliError("INTERNAL_ERROR", "daemon batch 结果项不是对象")
                payload = _run_batch_daemon_result(ctx, prep, record, backend)
                results[index] = _batch_item(payload, index, 0)
            except CliError as e:
                results[index] = _batch_error_result(
                    index, e, input_=prep["args"], batch_transport="daemon-batch")
            except Exception as e:
                err = CliError("INTERNAL_ERROR", "批量项结果封装失败：%s" % e)
                results[index] = _batch_error_result(
                    index, err, input_=prep["args"], batch_transport="daemon-batch")
    else:
        for index, prep in prepared:
            if backend_error is not None:
                err = backend_error if isinstance(backend_error, CliError) else CliError(
                    "INTERNAL_ERROR", "批量后端不可用：%s" % backend_error)
                results[index] = _batch_error_result(
                    index, err, input_=prep["args"], batch_transport=batch_transport)
                continue
            try:
                payload = _run_batch_sequential(ctx, prep)
                results[index] = _batch_item(payload, index, 0)
            except CliError as e:
                results[index] = _batch_error_result(
                    index, e, input_=prep["args"], batch_transport="sequential")
            except Exception as e:
                err = CliError("INTERNAL_ERROR", "批量项执行失败：%s" % e)
                results[index] = _batch_error_result(
                    index, err, input_=prep["args"], batch_transport="sequential")
            if fallback_warnings:
                results[index]["warnings"] = list(fallback_warnings) + list(
                    results[index].get("warnings") or [])

    warnings = []
    for result in results:
        warnings.extend(result.get("warnings") or [])
    if fallback_warnings and not any(
            w.get("code") == "BATCH_SEQUENTIAL_FALLBACK" for w in warnings):
        warnings.extend(fallback_warnings)
    failed = sum(1 for result in results if not result.get("ok"))
    succeeded = len(results) - failed
    duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    if ctx._backend is not None:
        provenance = build_provenance(
            ctx, "matlab-execution", ctx._backend.name,
            started_at=started, duration_ms=duration_ms)
    else:
        provenance = {
            "kind": "matlab-execution", "provider": "matlab-cli",
            "call_started_at": started, "duration_ms": duration_ms,
            "evidence": [], "residual": None,
        }
    if provenance.get("mode") is None:
        provenance.pop("mode", None)
    provenance["batch_transport"] = batch_transport
    first_error = next((r.get("error") for r in results if r.get("error")), None)
    payload = ok_envelope(
        type_="batch", provider=provenance.get("provider") or "matlab-cli",
        input_={"batch": items},
        output={"results": results,
                "summary": {"total": len(results), "succeeded": succeeded,
                            "failed": failed}},
        warnings=warnings, provenance=provenance, error=first_error)
    payload["ok"] = failed == 0
    return payload


def cmd_run(ctx, positionals, opts):
    if opts.get("batch") is not None or opts.get("batch_file") is not None:
        return cmd_run_batch(ctx, positionals, opts)
    if opts.get("expr"):
        # --expr 与函数名 / --args / --args-file 互斥（P1-4：
        # USAGE_CONFLICTING_ARGUMENTS 与 USAGE_UNEXPECTED_ARGUMENT 的触发点）。
        # 改前这些组合被**静默忽略**——表达式赢了，调用方传的别的什么都没发生。
        if positionals:
            raise CliError(
                "USAGE_UNEXPECTED_ARGUMENT",
                "--expr 模式不接受位置参数（函数名）：%s" % positionals[0],
                hint="--expr 跑任意代码；要调函数请去掉 --expr")
        if opts.get("args") is not None or opts.get("args_file"):
            raise CliError(
                "USAGE_CONFLICTING_ARGUMENTS",
                "--expr 与 --args/--args-file 互斥",
                path="--expr",
                hint="表达式模式用 --set name=<json> 传工作区变量；"
                     "要按函数签名传参请去掉 --expr")
        return _cmd_exec(ctx, opts)
    if not positionals:
        raise CliError("USAGE_MISSING_ARGUMENT", "用法：run <fn> --args '<json>'")
    fn = positionals[0]
    args = _parse_run_args(opts)
    cap, ordered, warnings, run_cwd = _prepare_run(ctx, fn, args)
    started = now_iso()
    t0 = time.perf_counter()
    out, backend, mode, exec_warnings, cleared, *_rest = _execute(
        ctx, "run", fn, ordered, cwd=run_cwd,
        capture=bool(opts.get("capture_workspace")),
        keep_workspace=bool(opts.get("keep_workspace")),
        cap_dir=cap.get("root"))
    duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    return _finish_run(ctx, fn, args, cap, ordered, warnings, exec_warnings,
                       out, backend, mode, cleared, started, duration_ms)



def cmd_script(ctx, positionals, opts):
    if not positionals:
        raise CliError("USAGE_MISSING_ARGUMENT", "用法：script <file.m>")
    path = os.path.abspath(positionals[0])
    if not os.path.exists(path):
        raise CliError("USAGE_UNKNOWN_CAPABILITY", "脚本不存在：%s" % path,
                       path=path, hint="检查路径；含空格或中文的路径请加引号")
    cap = {"id": os.path.splitext(os.path.basename(path))[0],
           "file": path,
           "relpath": path,
           "sha256": discovery.sha256_file(path)}
    script_cwd = ctx.cwd or os.path.dirname(path)
    started = now_iso()
    t0 = time.perf_counter()
    out, backend, mode, exec_warnings, cleared, *_rest = _execute(
        ctx, "script", path, None, cwd=script_cwd,
        capture=bool(opts.get("capture_workspace")),
        keep_workspace=bool(opts.get("keep_workspace")))
    duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    warnings = list(exec_warnings)
    if not out.get("ok"):
        _raise_runtime(out, path)
    for d in out.get("diagnostics") or []:
        warnings.append({"code": d.get("code"), "message": d.get("message")})
    payload_output = {"value": None, "console": out.get("console", ""),
                      "artifacts": [],
                      "workspace": _normalize_workspace(out.get("workspace"))}
    _enforce_response_cap(payload_output, "script %s" % path)
    return ok_envelope(
        type_="script",
        provider="matlab:%s" % ((ctx.info() or {}).get("version") or "unknown"),
        input_={"script": path, "cwd": ctx.cwd},
        output=dict(payload_output, workspace_cleared=cleared),
        warnings=warnings,
        provenance=build_provenance(ctx, "matlab-script", backend.name, path,
                                    cap=cap, started_at=started,
                                    duration_ms=duration_ms),
    )


# ---------------------------------------------------------------- 命令：doctor

def _collect_resources(sessions, ctx):
    """收集资源占用：常驻 MATLAB 会话 + CLI 自身。"""
    from . import procstat
    out = {"session": None, "cli": procstat.self_stats(), "sessions": [],
           "summary": "无共享会话"}
    entry = None
    for it in session_mod.list_registered():
        if it.get("session") in (sessions or []) or not sessions:
            entry = it
            break
    if entry:
        pid = entry.get("matlab_pid")
        stats = procstat.process_stats(pid) if pid else {}
        out["session"] = {
            "session": entry.get("session"),
            "pid": pid,
            "rss_mb": stats.get("rss_mb"),
            "peak_rss_mb": stats.get("peak_rss_mb"),
            "private_mb": stats.get("private_mb"),
            "threads": stats.get("threads"),
            "idle_timeout_sec": entry.get("idle_timeout_sec"),
            "idle_remaining_sec": session_mod.idle_remaining(entry),
            "idle_reclaimed": entry.get("idle_timeout_sec") is not None,
        }
        out["sessions"] = [out["session"]]
        out["summary"] = (
            "常驻 MATLAB：RSS %s MB / Private %s MB / 线程 %s；"
            "空闲回收阈值 %s s（剩余 %s s）"
            % (stats.get("rss_mb"), stats.get("private_mb"), stats.get("threads"),
               entry.get("idle_timeout_sec"),
               round(session_mod.idle_remaining(entry) or 0)))
    return out


def _perf_verdict(ctx, mode, resources, baseline=None, live_attach_ms=None):
    # 性能体检结论：当前处于哪条路径、大概多快、该怎么更快。
    # P2-2：性能数字**不写死**。取值优先级：
    #   ① 本次 doctor 的现场测量（live_attach_ms，attached 模式才有）；
    #   ② tools/perf-baseline.json 的中位数（schema 2.0），并**标注来源
    #      与测量日期**（source / measured_at）；
    #   ③ 都没有 ⇒ 显式写"无基线数据"——绝不拿历史写死数字冒充实测。
    sess = resources.get("session") or {}
    rss = sess.get("rss_mb")
    idle = sess.get("idle_remaining_sec")
    fast_ms, cold_ms = None, None
    source, measured_at, machine = None, None, {}
    if baseline:
        th = baseline.get("thresholds") or {}
        fast_ms = (th.get("fast_path_ms") or {}).get("median")
        cold_ms = (th.get("cold_path_ms") or {}).get("median")
        measured_at = baseline.get("measured_at")
        machine = baseline.get("machine") or {}
        source = ("tools/perf-baseline.json（schema 2.0；measured_at=%s；"
                  "os=%s；matlab=%s）"
                  % (measured_at, machine.get("os"), machine.get("matlab")))
    if live_attach_ms is not None:
        source = ((source + "；") if source else "") + (
            "本次 doctor 现场测量：附着 %.1f ms" % live_attach_ms)

    def _ms_text(ms):
        if ms is None:
            return ("无基线数据（跑 tools/measure-latency.py "
                    "--write-baseline 生成）")
        return "%.2f s（基线中位 %s ms）" % (ms / 1000.0, ms)

    if mode == "attached":
        summary = ("当前附着在常驻会话上：单次调用%s；"
                   "会话常驻内存 %s MB，空闲 %s s 后自动回收"
                   % (_ms_text(fast_ms), rss, round(idle or 0)))
        advice = "已经是最快路径；批量任务建议合并成一次调用。"
    elif mode == "degraded-batch":
        summary = "会话不可用，已降级到 batch：单次调用%s" % _ms_text(cold_ms)
        advice = "跑 `matlab-cli session start --detached` 建常驻会话，或检查许可。"
    else:
        summary = "一次性 batch：单次调用%s" % _ms_text(cold_ms)
        advice = ("先跑 `matlab-cli session start --detached` 建常驻会话"
                  "（一次性成本），之后每次 %s；"
                  "用完即回收可加 `--exit-after-call`" % _ms_text(fast_ms))
    return {
        "mode": mode,
        "summary": summary,
        "advice": advice,
        "session_rss_mb": rss,
        "idle_remaining_sec": idle,
        "idle_timeout_sec": sess.get("idle_timeout_sec"),
        # 数字引用基线文件（无基线时为 None + 显式说明），不写死（P2-2）
        "fast_path_ms_typical": fast_ms,
        "cold_path_ms_typical": cold_ms,
        "source": source,
        "measured_at": measured_at,
        "live_attach_ms": live_attach_ms,
        "cli_peak_rss_mb": (resources.get("cli") or {}).get("peak_rss_mb"),
    }


def _registry_check(ctx):
    """doctor 的 registry 检查项：**如实**报"到底加载了没有"（P2-3）。

    改前用 `ctx.registry()` 的真值性判"已加载"——合并模式下它**恒**为
    非空 dict（哪怕一个注册表文件都没读到：path=None 也 truthy）⇒
    "（已加载）"是谎报，"没探到"被写成了"有"。现在按实际加载结果说话：
      - 显式 `--registry` 指定了却读不到 ⇒ ok=False，点名那个路径；
      - 一个都没加载（默认情况）       ⇒ ok=True，"未发现…用扫描结果"；
      - 真加载了                     ⇒ ok=True，给出路径与声明条数。
    """
    explicit = opts_explicit_registry(ctx.opts)
    reg = ctx.registry() or {}
    paths = reg.get("paths") or ([reg["path"]] if reg.get("path") else [])
    if explicit and not paths:
        return {"name": "registry", "ok": False,
                "detail": "指定的注册表文件不存在或读不到：%s"
                          "（本次退回扫描结果）" % ctx.registry_path}
    if not paths:
        return {"name": "registry", "ok": True,
                "detail": "未发现注册表文件（capabilities.json），用扫描结果"}
    return {"name": "registry", "ok": True,
            "detail": "%s（已加载，%d 条能力声明）"
                      % ("、".join(paths), len(reg.get("capabilities") or {}))}


def cmd_doctor(ctx, positionals, opts):
    repeat = _as_int(opts.get("repeat"), "--repeat") or 1
    checks = []
    checks.append({"name": "matlab-exe", "ok": bool(ctx.matlab_exe),
                   "detail": ctx.matlab_exe or "未在 PATH 找到 matlab.exe"})
    import sys as _sys
    checks.append({"name": "python", "ok": True,
                   "detail": "%s (%s)" % (_sys.version.split()[0], _sys.executable)})
    checks.append({"name": "windows-acp", "ok": True,
                   "detail": "ACP=%s（MATLAB 控制台输出按此代码页编码；"
                             "本 CLI 的数据通道走 UTF-8 文件）" % system_acp()})
    engine_ok = _engine_importable()
    checks.append({"name": "engine-backend", "ok": engine_ok,
                   "detail": "matlabengine 可导入" if engine_ok
                             else "matlabengine 不可用（已自动退回 batch 后端）"})
    checks.append({"name": "cap-dir", "ok": os.path.isdir(ctx.cap_dir),
                   "detail": ctx.cap_dir})
    checks.append({"name": "state-dir", "ok": True, "detail": session_mod.state_dir()})
    checks.append(_registry_check(ctx))
    sessions = _shared_sessions()
    _baseline = _load_perf_baseline()
    _cold_typical = ((_baseline or {}).get("thresholds", {})
                     .get("cold_path_ms", {}).get("median"))
    _cold_text = ("约 %.1f s（基线中位，见 performance 检查项的来源标注）"
                  % (_cold_typical / 1000.0) if _cold_typical
                  else "十几秒（无基线数据，跑 tools/measure-latency.py "
                       "--write-baseline 生成）")
    checks.append({
        "name": "shared-session", "ok": bool(sessions),
        "detail": ("已发现共享会话 %s（run/script/doctor 会自动附着，不再新起 MATLAB）"
                   % ", ".join(sessions)) if sessions else
                  ("无共享会话（每次调用都要新起 MATLAB，%s）。"
                   "先跑 `matlab-cli session start --detached` 可把单次调用降到亚秒级"
                   % _cold_text),
    })

    cold_samples = []
    info = {}
    attach_sec = None
    mode = MODE_ONE_SHOT_BATCH
    if repeat > 1:
        mode = MODE_BATCH_COLD_START_BENCHMARK
        for _ in range(repeat):
            backend = make_backend("batch", matlab_exe=ctx.matlab_exe,
                                   driver_dir=ctx.driver_dir, cap_dir=ctx.cap_dir,
                                   timeout=ctx.timeout)
            t0 = time.perf_counter()
            info = backend.matlab_info()
            cold_samples.append(round(time.perf_counter() - t0, 3))
    elif sessions:
        mode = MODE_ATTACHED
        backend = make_backend("engine", matlab_exe=ctx.matlab_exe,
                               driver_dir=ctx.driver_dir, cap_dir=ctx.cap_dir,
                               timeout=ctx.timeout)
        backend.session_name = sessions[0]
        ctx._backend = backend
        t0 = time.perf_counter()
        info = backend.matlab_info()
        attach_sec = round(time.perf_counter() - t0, 3)
    else:
        mode = "one-shot-batch"
        backend = make_backend("batch", matlab_exe=ctx.matlab_exe,
                               driver_dir=ctx.driver_dir, cap_dir=ctx.cap_dir,
                               timeout=ctx.timeout)
        t0 = time.perf_counter()
        info = backend.matlab_info()
        cold_samples.append(round(time.perf_counter() - t0, 3))
    ctx._info = info
    ctx.mode = mode
    if cold_samples:
        ordered = sorted(cold_samples)
        cold = ordered[len(ordered) // 2]
        checks.append({
            "name": "matlab-cold-start", "ok": True,
            "detail": "matlab -batch 冷启动中位 %.3f s（样本 %s）"
                      % (cold, cold_samples),
        })
    else:
        checks.append({
            "name": "matlab-attach", "ok": True,
            "detail": "附着到共享会话 %s 用时 %.3f s（未新起 MATLAB）"
                      % (sessions[0], attach_sec),
        })
    checks.append({"name": "matlab-version", "ok": bool(info.get("version")),
                   "detail": "%s / %s" % (info.get("version"), info.get("release"))})
    checks.append({"name": "matlab-license", "ok": info.get("license_matlab") == 1,
                   "detail": "license('test','MATLAB') = %s" % info.get("license_matlab")})
    boxes = info.get("toolboxes")
    if boxes is None:
        # 探测失败/未探测：显式标注"探测不可用"并点名原因（P1-1）。
        # 改前这里是 ok=True + "未采集到"——静默把病灶写成通过。
        checks.append({"name": "toolboxes", "ok": False,
                       "detail": "工具箱/许可探测不可用：%s"
                                 % (info.get("toolboxes_error")
                                    or info.get("toolboxes_note")
                                    or "探测结果缺失")})
    else:
        checks.append({"name": "toolboxes", "ok": True,
                       "detail": "；".join(
                           "%s %s（许可%s）"
                           % (b.get("name"), b.get("version"),
                              "可用" if b.get("license_available") else "不可用")
                           for b in boxes)})
    # ---- 资源占用（常驻会话占多少内存/线程，空闲多久被回收）----
    resources = _collect_resources(sessions, ctx)
    checks.append({
        "name": "session-resources",
        "ok": True,
        "detail": resources["summary"],
    })
    checks.append({
        "name": "cli-resources",
        "ok": True,
        "detail": "CLI 自身：RSS %.1f MB / 线程 %s"
                  % (resources["cli"]["rss_mb"] or 0.0,
                     resources["cli"]["threads"]),
    })
    locks = session_mod.lock_holders()
    checks.append({"name": "session-locks", "ok": True,
                   "detail": ("无排队锁" if not locks
                              else "排队锁 %s" % ", ".join(
                                  "%s->pid %s" % (k, v) for k, v in locks.items()))})
    # ---- 性能体检结论（给"我现在该不该起会话"的直接答案）----
    perf = _perf_verdict(ctx, mode, resources, baseline=_baseline,
                         live_attach_ms=(round(attach_sec * 1000, 2)
                                         if attach_sec else None))
    checks.append({
        "name": "performance",
        "ok": True,
        "detail": perf["summary"],
    })
    surface = None
    if opts.get("surface"):
        surface = [dict(d) for d in CAPABILITY_SURFACE]
        boxes = info.get("toolboxes")
        tb_error = info.get("toolboxes_error")
        for d in surface:
            if d["domain"] == "parallel":
                probe = {"parallel_toolbox": None, "toolboxes": boxes}
                if tb_error:
                    # 探测失败：**不能**把"没探到"说成"没装"（P1-1/P2-4）
                    probe["toolboxes_error"] = tb_error
                    d["detail"] = ("无法判定 Parallel Computing Toolbox "
                                   "是否可用：%s" % tb_error)
                    d["error_code"] = "CAPABILITY_UNAVAILABLE"
                elif boxes is None:
                    # 探测未进行（既无清单也无错误）：同样不猜（P2-4）
                    probe["toolboxes_error"] = (
                        "工具箱探测未进行（环境信息里没有 toolboxes 字段）")
                    d["detail"] = ("无法判定 Parallel Computing Toolbox 是否可用："
                                   "本次未采集到工具箱清单")
                    d["error_code"] = "CAPABILITY_UNAVAILABLE"
                else:
                    # 按**实际探测结果**三态报告（P2-4）：有/无/许可不可用
                    par = next(
                        (b for b in boxes
                         if "parallel" in str(b.get("name") or "").lower()),
                        None)
                    probe["parallel_toolbox"] = par is not None
                    if par is None:
                        d["status"] = "unsupported"
                        d["detail"] = ("本机**未装** Parallel Computing Toolbox："
                                       "parfor 不可用（doctor 明确报缺件）")
                        d["error_code"] = "CAPABILITY_DEPENDENCY_MISSING"
                    elif par.get("license_available"):
                        d["status"] = "supported"
                        d["detail"] = ("已装 Parallel Computing Toolbox %s 且"
                                       "**许可可用**：parfor 等并行构造可经 "
                                       "run --expr 调用" % par.get("version"))
                        d["error_code"] = None
                    else:
                        d["status"] = "unsupported"
                        d["detail"] = (
                            "已装 Parallel Computing Toolbox %s 但**许可不可用**"
                            "（%s）：parfor 会在运行期报许可错误"
                            % (par.get("version"),
                               par.get("license_note")
                               or "license(test) 对该特征名返回 0"))
                        d["error_code"] = "CAPABILITY_DEPENDENCY_MISSING"
                d["probe"] = probe
            if d["domain"] == "license-and-toolbox-probe":
                probe = {"license_matlab": info.get("license_matlab"),
                         "toolboxes": boxes}
                if tb_error:
                    probe["toolboxes_error"] = tb_error
                d["probe"] = probe
            if d["domain"] == "gpu":
                d["probe"] = {"gpu_present": False}
    return ok_envelope(
        type_="doctor",
        provider="matlab-cli",
        input_={"repeat": repeat, "surface": bool(opts.get("surface"))},
        output={"checks": checks, "matlab": info, "mode": mode,
                "sessions": sessions, "attach_sec": attach_sec,
                "cold_samples": cold_samples,
                "resources": resources,
                "performance": perf,
                "surface": surface,
                "backend_resolved": "engine" if engine_ok else "batch"},
        warnings=[],
        provenance={"kind": "environment-probe", "provider": "matlab-cli",
                    "evidence": [ctx.matlab_exe or ""], "residual": None,
                    "mode": mode},
    )


# ---------------------------------------------------------------- 命令：session

def cmd_session(ctx, positionals, opts):
    sub = (positionals[0] if positionals else "list").lower()
    if sub == "list":
        names = _shared_sessions()
        registered = session_mod.list_registered()
        return ok_envelope(
            type_="session-list", provider="matlab-cli",
            input_={},
            output={"sessions": names, "count": len(names),
                    "registered": registered,
                    "max_sessions": opts.get("max_sessions")
                                    or session_mod.DEFAULT_MAX_SESSIONS},
            provenance={"kind": "session-state", "provider": "matlab-cli",
                        "evidence": [], "residual": None},
        )
    if sub == "status":
        name = opts.get("name")
        entries = session_mod.list_registered()
        entry = None
        for it in entries:
            if name and it.get("session") == name:
                entry = it
                break
        if entry is None and not name:
            entry = entries[0] if entries else None
        if entry is None:
            raise CliError("SESSION_UNAVAILABLE", "没有可查的会话",
                           hint="先跑 `matlab-cli session list`")
        return ok_envelope(
            type_="session-status", provider="matlab-cli",
            input_={"session": name},
            output={"session": entry.get("session"),
                    "alias": entry.get("alias"),
                    "matlab_pid": entry.get("matlab_pid"),
                    "holder_pid": entry.get("holder_pid"),
                    "matlab_alive": session_mod.pid_alive(entry.get("matlab_pid")),
                    "holder_alive": session_mod.pid_alive(entry.get("holder_pid")),
                    "idle_sec": round(session_mod.idle_seconds(entry), 1),
                    "idle_remaining_sec": session_mod.idle_remaining(entry),
                    "idle_timeout_sec": entry.get("idle_timeout_sec")},
            provenance={"kind": "session-state", "provider": "matlab-cli",
                        "evidence": [], "residual": None},
        )
    if sub == "gc":
        report = session_mod.gc()
        return ok_envelope(type_="session-gc", provider="matlab-cli",
                           input_={"action": sub}, output=report,
                           provenance={"kind": "session-state", "provider": "matlab-cli",
                                       "evidence": [], "residual": None})
    if sub == "stop":
        return _session_stop(ctx, opts)
    if sub == "restart":
        # 重启 = 停掉再起一个（改了 .m 之后最省事的做法：
        # 不用手动清 MATLAB 的函数缓存）
        stop_payload, _code = dispatch("session", ["stop"], opts)
        start_payload, _code2 = dispatch("session", ["start"], opts)
        merged = dict(stop_payload)
        merged["output"] = {
            "stopped": stop_payload.get("output"),
            "started": start_payload.get("output"),
        }
        merged["ok"] = bool(stop_payload.get("ok")) and bool(start_payload.get("ok"))
        return merged
    if sub == "start":
        return _session_start(ctx, opts)
    raise CliError("USAGE_BAD_ARGUMENT",
                   "session 子命令：list|start|stop|status|gc")


def _session_start(ctx, opts):
    detached = bool(opts.get("detached"))
    max_sessions = opts.get("max_sessions")
    if max_sessions is None:
        max_sessions = session_mod.DEFAULT_MAX_SESSIONS
    # 先自愈：登记表里可能留着**已经死掉**的会话（holder 崩了/被 stop 过）。
    # 不清掉的话 check_session_limit 会误判"会话数超限"，于是起不了新会话。
    try:
        session_mod.heal()
    except Exception:
        pass
    session_mod.check_session_limit(max_sessions)
    idle_timeout = _as_int(opts.get("idle_timeout"), "--idle-timeout")
    if idle_timeout is None:
        idle_timeout = session_mod.DEFAULT_IDLE_TIMEOUT_SEC
    if detached:
        return _session_start_detached(ctx, opts, idle_timeout)
    return _session_start_hold(ctx, opts, idle_timeout)


def _session_start_hold(ctx, opts, idle_timeout):
    """前台持有：起一个 MATLAB 并 shareEngine，然后常驻阻塞。"""
    import matlab.engine as engmod
    # ServiceHost 归属基线：MATLAB 启动前**已存在**的日志文件——
    # 之后新建的才是本会话引发的，回收时只清自己的（ServiceHost 项①）。
    try:
        sh_baseline = os.listdir(session_mod.servicehost_logs_dir())
    except OSError:
        sh_baseline = []
    eng = engmod.start_matlab()
    try:
        eng.feval("matlab.engine.shareEngine", nargout=0)
    except Exception as e:
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "无法把当前 MATLAB 变成共享会话：%s" % e,
            hint="确认 matlabengine 与 MATLAB 版本匹配",
        )
    names = list(engmod.find_matlab())
    name = names[-1] if names else None
    # **一次**把驱动目录与能力目录加进路径：附着方就不必每次 attach 都 addpath
    # （每次 attach 省 2 次 feval 往返 ⇒ 附着路径更快）
    for p in (DEFAULT_DRIVER_DIR, ctx.cap_dir):
        if p and os.path.isdir(p):
            try:
                eng.addpath(p)
            except Exception:
                pass
    matlab_pid = None
    try:
        matlab_pid = int(eng.feval("feature", "getpid", nargout=1))
    except Exception:
        pass
    server = None
    if name:
        # "用完即回收"（--exit-after-call）：spawn_holder 把这个开关写进 holder
        # 命令行 ⇒ 这里从 opts 读，并**登记**下来（session list 因此能如实显示）。
        # 修复前这里读的是刚 register 出来的登记项，而 register 从不写这个键
        # ⇒ server.exit_after_call 恒为 False，开关是死的（文档承诺落空）。
        exit_after_call = bool(opts.get("exit_after_call"))
        session_mod.register(name, matlab_pid, os.getpid(), holder_pid=os.getpid(),
                             detached=False, alias=opts.get("alias") or "default",
                             idle_timeout_sec=idle_timeout,
                             exit_after_call=exit_after_call)
        try:
            session_mod.set_servicehost_baseline(name, sh_baseline)
        except Exception:
            pass
        if opts.get("stop_servicehost"):
            try:
                session_mod.set_stop_servicehost(name, True)
            except Exception:
                pass
        try:
            it = _entry_of(name) or {}
            if it.get("exit_after_call"):
                session_mod.set_exit_after_call(name, True)
        except Exception:
            pass
        # **常驻进程兼当请求服务端**（快路径的关键）：
        # 之后的 CLI 进程只发一条极短消息，完全不必 import matlab.engine。
        try:
            from .daemon import RequestServer
            d_backend = make_backend(
                "engine", matlab_exe=ctx.matlab_exe, driver_dir=ctx.driver_dir,
                cap_dir=ctx.cap_dir, timeout=ctx.timeout)
            d_backend.eng = eng
            d_backend.matlab_pid = matlab_pid
            server = RequestServer(d_backend)
            server.exit_after_call = exit_after_call
            host, port = server.start()
            # 让 MATLAB 立刻看到当前的能力目录结构（新加的包目录等）
            try:
                d_backend._refresh_matlab_cache()
            except Exception:
                pass
            session_mod.set_cap_fingerprint(
                name, session_mod.cap_listing_fingerprint(ctx.cap_dir))
            session_mod.set_daemon_endpoint(
                name, {"host": host, "port": port, "matlab_pid": matlab_pid})
        except Exception:
            server = None
        # 记录驱动目录指纹：驱动改过之后，附着方据此清一次 MATLAB 函数缓存
        try:
            session_mod.set_driver_fingerprint(
                name, session_mod.driver_fingerprint(DEFAULT_DRIVER_DIR))
        except Exception:
            pass
        # 把环境信息**缓存**进登记项：附着方不用再做 5 次 feval 往返
        try:
            info = {
                "version": str(eng.feval("version", nargout=1)),
                "release": str(eng.feval("version", "-release", nargout=1)),
                "license_matlab": float(eng.feval("license", "test", "MATLAB",
                                                  nargout=1)),
                "root": str(eng.feval("matlabroot", nargout=1)),
                "computer": str(eng.feval("computer", nargout=1)),
                "captured_at": now_iso(),
            }
            # 工具箱与许可探测（P1-1）：登记时探一次并缓存，
            # 之后每次附着/daemon 调用都读同一份清单 ⇒ doctor --surface 与
            # provenance.matlab.toolboxes 天然一致。探测失败显式留痕，
            # **不写空数组**（空数组正是"恒空"病灶）。
            try:
                from .backends.engine import probe_toolboxes_via_engine
                tb = probe_toolboxes_via_engine(eng)
                info["toolboxes"] = tb["toolboxes"]
                if tb.get("probe_warnings"):
                    info["toolbox_probe_warnings"] = tb["probe_warnings"]
            except Exception as e:
                info["toolboxes_error"] = "工具箱/许可探测失败：%s" % e
            session_mod.set_cached_matlab_info(name, info)
        except Exception:
            pass
        # **最后一步**才标记就绪：客户端只等 ready 的会话，
        # 于是不会撞上 holder 的 addpath / rehash / 请求服务端初始化
        # （实测：不这样排会 "MATLAB 调用失败：Unknown exception"）。
        try:
            session_mod.set_ready(name)
        except Exception:
            pass
    print(json.dumps({"session": name, "owner_pid": os.getpid(),
                      "matlab_pid": matlab_pid, "sessions": names},
                     ensure_ascii=False), flush=True)
    try:
        seen_requests = 0
        while True:
            time.sleep(0.5)
            entry = _entry_of(name)
            if entry is None:
                break
            # P1-2：刷新 last_used_at（判定按"距最近一次使用"，不是注册时间）。
            # 两个来源：① 请求服务端**执行中**（正持有 MATLAB 的串行锁）——
            # 单次调用比 TTL 还长时不误杀（修复前 last_used_at 从不刷新，
            # 长任务会被按注册时间杀掉）；② 每服务完一个请求（stats 变化）。
            # 客户端（core._execute）在调用结束后也会刷；这里覆盖执行中的窗口。
            if server is not None:
                try:
                    lock = getattr(server, "_lock", None)
                    busy = bool(lock is not None and lock.locked())
                    n = server.stats.get("requests", 0)
                    if busy or n != seen_requests:
                        seen_requests = n
                        session_mod.touch(name)
                        entry = _entry_of(name) or entry
                except Exception:
                    pass
            # "用完即回收"：服务完一次调用就退出（省内存）
            if (server is not None and getattr(server, "exit_after_call", False)
                    and server.stats.get("requests", 0) > 0):
                break
            remaining = session_mod.idle_remaining(entry)
            if remaining is not None and remaining <= 0:
                break
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass
        try:
            eng.exit()
        except Exception:
            pass
        # ---- 会话收尾：ServiceHost 治理（项①②）----
        # 空闲回收 / exit-after-call / 前台持有结束都走这里。
        try:
            entry_now = _entry_of(name) or {}
            baseline = entry_now.get("servicehost_baseline")
            if baseline is not None:
                session_mod.cleanup_servicehost_logs(baseline)
            if entry_now.get("stop_servicehost"):
                session_mod.stop_service_host()
        except Exception:
            pass
        if name:
            session_mod.unregister(name)
    return ok_envelope(type_="session", provider="matlab-cli",
                       input_={"action": "start", "detached": False},
                       output={"session": name, "matlab_pid": matlab_pid},
                       provenance={"kind": "session-state", "provider": "matlab-cli",
                                   "evidence": [], "residual": None})


def _pid_from_session_name(name):
    """从共享会话名 MATLAB_<pid> 里解析出 MATLAB 进程的 pid。"""
    try:
        tail = str(name).rsplit("_", 1)[-1]
        return int(tail) if tail.isdigit() else None
    except (ValueError, IndexError):
        return None


def _entry_of(name):
    for it in session_mod.list_registered():
        if it.get("session") == name:
            return it
    return None


def _session_start_detached(ctx, opts, idle_timeout):
    """后台持有：拉起一个脱离终端的 holder 进程持有共享会话，然后立刻返回。"""
    before = set(i.get("session") for i in session_mod.list_registered())
    # 拉起 holder 的逻辑统一在 session.py（自动会话与手动启动共用同一份）
    proc = session_mod.spawn_holder(
        opts.get("alias") or "default", idle_timeout,
        exit_after_call=bool(opts.get("exit_after_call")))
    entry = session_mod.wait_for_new_session(before, proc, timeout_sec=180)
    entry["holder_pid"] = proc.pid
    entry["detached"] = True
    session_mod.upsert_entry(entry)
    if opts.get("stop_servicehost"):
        try:
            session_mod.set_stop_servicehost(entry["session"], True)
        except Exception:
            pass
    return ok_envelope(
        type_="session",
        provider="matlab-cli",
        input_={"action": "start", "detached": True},
        output={"session": entry.get("session"),
                "matlab_pid": entry.get("matlab_pid"),
                "holder_pid": proc.pid,
                "alias": entry.get("alias"),
                "idle_timeout_sec": entry.get("idle_timeout_sec"),
                "detached": True},
        provenance={"kind": "session-state", "provider": "matlab-cli",
                    "evidence": [], "residual": None},
    )


def sys_executable():
    import sys
    return sys.executable


def _session_stop(ctx, opts):
    name = opts.get("name")
    if name:
        # **按会话名或别名解析**：登记表里两者都有（会话名 = MATLAB_<pid>，
        # 别名 = --alias，默认 "default"）。解析不到就**显式报错**——
        # 绝不"报 ok 却什么也没停"（实测踩过：`--name default` 静默空转，
        # MATLAB 与 holder 都还在跑）。
        entry = None
        for it in session_mod.list_registered():
            if it.get("session") == name or it.get("alias") == name:
                entry = it
                break
        if entry is None:
            raise CliError(
                "SESSION_UNAVAILABLE",
                "没有匹配的共享会话：%s" % name,
                hint="先跑 `matlab-cli session list` 看会话名与别名")
        name = entry.get("session")
    else:
        names = _shared_sessions()
        name = names[-1] if names else None
        if not name:
            raise CliError("SESSION_UNAVAILABLE", "没有可停止的共享会话",
                           hint="先跑 `matlab-cli session list`")
    entry = _entry_of(name)
    killed = []
    try:
        import matlab.engine as engmod
        eng = engmod.connect_matlab(name)
        eng.exit()
    except Exception:
        pass
    # 共享会话的官方命名就是 MATLAB_<pid> ⇒ 即使登记表里没有这条会话
    # （比如它是在**别的状态目录**下起的），也能拿到 pid 并真正收干净。
    # 实测踩过：eng.exit() 对共享会话**不生效**，只靠它会留下 MATLAB 残留。
    mp = (entry or {}).get("matlab_pid") or _pid_from_session_name(name)
    if mp and session_mod.pid_alive(mp):
        if not session_mod.wait_gone(mp, timeout=15.0):
            session_mod.kill_pid(mp)
            killed.append(mp)
    if entry:
        hp = entry.get("holder_pid")
        if hp and session_mod.pid_alive(hp):
            session_mod.kill_pid(hp)
            killed.append(hp)
    # ---- 会话收尾：ServiceHost 治理（项①②）----
    # holder 被 kill 时它的 finally 不会跑 ⇒ 停止方负责收尾。
    teardown = {"stop_servicehost": bool(opts.get("stop_servicehost"))}
    baseline = (entry or {}).get("servicehost_baseline")
    if baseline is not None:
        # ① 回收**本会话引发**的 ServiceHost 日志（保留最近 N 个）
        teardown["servicehost_logs"] = session_mod.cleanup_servicehost_logs(
            baseline)
    else:
        teardown["servicehost_logs"] = {
            "error": "登记项缺少归属基线（旧版会话或非本 CLI 起的会话），不清理"}
    # ② 可选开关：会话结束即停 MathWorks Service Host（默认关）
    if (opts.get("stop_servicehost")
            or (entry or {}).get("stop_servicehost")):
        teardown["servicehost_stop"] = session_mod.stop_service_host()
    if entry:
        session_mod.unregister(name)
    return ok_envelope(type_="session", provider="matlab-cli",
                       input_={"action": "stop", "session": name},
                       output={"session": name, "killed_pids": killed,
                               "teardown": teardown},
                       provenance={"kind": "session-state", "provider": "matlab-cli",
                                   "evidence": [], "residual": None})


# ---------------------------------------------------------------- 命令：bench

def cmd_bench(ctx, positionals, opts):
    calls = _as_int(opts.get("calls"), "--calls") or 30
    repeat = _as_int(opts.get("repeat"), "--repeat") or 3
    results = {"batch_cold_start_sec": [], "engine_cold_start_sec": [],
               "engine_warm_median_ms": None, "engine_warm_samples": []}
    for _ in range(max(1, repeat)):
        backend = make_backend("batch", matlab_exe=ctx.matlab_exe,
                               driver_dir=ctx.driver_dir, cap_dir=ctx.cap_dir,
                               timeout=ctx.timeout)
        t0 = time.perf_counter()
        backend.matlab_info()
        results["batch_cold_start_sec"].append(round(time.perf_counter() - t0, 3))
    if _engine_importable():
        ctx._backend = make_backend("engine", matlab_exe=ctx.matlab_exe,
                                    driver_dir=ctx.driver_dir, cap_dir=ctx.cap_dir,
                                    timeout=ctx.timeout)
        ctx._backend.allow_attach = False
        t0 = time.perf_counter()
        ctx._backend.start()
        results["engine_cold_start_sec"].append(round(time.perf_counter() - t0, 3))
        eng = ctx._backend.eng
        samples = []
        for _ in range(calls):
            a = time.perf_counter()
            eng.sqrt(42.0)
            samples.append(round((time.perf_counter() - a) * 1000, 3))
        results["engine_warm_samples"] = samples
        s = sorted(samples)
        results["engine_warm_median_ms"] = s[len(s) // 2]
        results["engine_warm_min_ms"] = s[0]
        results["engine_warm_max_ms"] = s[-1]
        proto = []
        for _ in range(calls):
            a = time.perf_counter()
            ctx._backend.execute("run", "add_numbers", {"a": 1, "b": 2})
            proto.append(round((time.perf_counter() - a) * 1000, 3))
        results["protocol_warm_samples"] = proto
        sp = sorted(proto)
        results["protocol_warm_median_ms"] = sp[len(sp) // 2]
        results["protocol_warm_min_ms"] = sp[0]
        results["protocol_warm_max_ms"] = sp[-1]

    def med(xs):
        s = sorted(xs)
        return s[len(s) // 2] if s else None

    results["batch_cold_start_median_sec"] = med(results["batch_cold_start_sec"])
    results["engine_cold_start_median_sec"] = med(results["engine_cold_start_sec"])
    results["speedup_x"] = (round(results["batch_cold_start_median_sec"]
                                   / results["engine_warm_median_ms"] * 1000, 1)
                             if results["batch_cold_start_median_sec"]
                             and results["engine_warm_median_ms"] else None)
    if results.get("protocol_warm_median_ms"):
        results["speedup_protocol_x"] = round(
            results["batch_cold_start_median_sec"] * 1000
            / results["protocol_warm_median_ms"], 1)
    resources = _collect_resources(session_mod.find_shared_sessions(), ctx)
    results["resources"] = resources
    return ok_envelope(
        type_="bench", provider="matlab-cli",
        input_={"calls": calls, "repeat": repeat},
        output=results,
        provenance={"kind": "measurement", "provider": "matlab-cli",
                    "evidence": [ctx.matlab_exe or ""], "residual": None},
    )


# ---------------------------------------------------------------- dispatch

_HANDLERS = {
    "list": cmd_list,
    "run": cmd_run,
    "script": cmd_script,
    "doctor": cmd_doctor,
    "bench": cmd_bench,
    "session": cmd_session,
    "schema": cmd_schema,
}

#: 各命令的**位置参数个数上限**（P1-4：USAGE_UNEXPECTED_ARGUMENT 的触发点）。
#: 改前多余位置参数被**静默忽略**——最危险的是 `session stop foo`：
#: foo 被吃掉，实际停掉的是"最后一个共享会话"（错的会话！）。
#: run 带 --expr 时上限为 0（表达式与函数名互斥，见 cmd_run）。
_COMMAND_ARITY = {
    "list": 0,
    "schema": 0,
    "doctor": 0,
    "bench": 0,
    "run": 1,
    "script": 1,
    "session": 1,
}


def dispatch(command, positionals=None, options=None):
    """**唯一**的命令实现入口。

    :param command: 命令名
    :param positionals: 位置参数列表
    :param options: 规范化后的选项 dict
    :return: (payload, exit_code)
    """
    positionals = list(positionals or [])
    opts = dict(DEFAULT_OPTIONS)
    opts.update(options or {})
    ctx = None
    try:
        # --stop-servicehost 只在**会话结束**时才有意义（session 命令）；
        # 别的命令收了它却什么都不做 = 静默无操作 ⇒ 显式拒绝（退 2）。
        if opts.get("stop_servicehost") and command != "session":
            raise CliError(
                "USAGE_BAD_ARGUMENT",
                "--stop-servicehost 只对 session 命令有意义"
                "（会话结束/回收时才停 MathWorks Service Host；"
                "%s 不会结束会话）" % command,
                path="--stop-servicehost")
        ctx = Ctx(opts)
        handler = _HANDLERS.get(command)
        if handler is None:
            raise CliError(
                "USAGE_UNKNOWN_COMMAND",
                "未知命令：%s（可用：%s）" % (command, ", ".join(sorted(_HANDLERS))),
            )
        arity = _COMMAND_ARITY.get(command)
        if arity is not None:
            if command == "run" and opts.get("expr"):
                arity = 0
            if len(positionals) > arity:
                raise CliError(
                    "USAGE_UNEXPECTED_ARGUMENT",
                    "命令 %s 最多接受 %d 个位置参数，多出：%s"
                    % (command, arity, " ".join(positionals[arity:])),
                    hint="去掉多余的位置参数；跑 `matlab-cli --help` 看用法")
        payload = handler(ctx, positionals, opts)
        exit_code = EXIT["OK"]
        if payload.get("type") == "batch":
            exit_code = max([int(item.get("exit_code", 0))
                             for item in payload.get("output", {}).get("results", [])]
                            or [0])
        return payload, exit_code
    except CliError as e:
        return err_envelope(e), e.exit_code
    except Exception as e:  # pragma: no cover - 兜底
        err = CliError("INTERNAL_ERROR", "内部错误：%s" % e)
        if opts.get("debug"):
            import traceback
            traceback.print_exc(file=sys.stderr)
        return err_envelope(err), EXIT["INTERNAL"]
    finally:
        if ctx is not None:
            ctx.close()


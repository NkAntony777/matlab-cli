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

import json
import os
import re
import sys
import time
from datetime import datetime

from . import discovery
from . import session as session_mod
from . import types as type_mod
from .backends.base import DEFAULT_EXEC_TIMEOUT_SEC as _DEFAULT_EXEC_TIMEOUT_SEC
from .encoding import system_acp
# SCHEMA_VERSION / canonical_json / verdict 是**故意再导出**的：库入口
# （from matlab_cli.core import ...）与 cli.py（core.SCHEMA_VERSION）都在用，
# 删掉就是破坏公开 API ⇒ 标 noqa，不是死代码。
from .envelope import (MAX_JSON_DEPTH, SCHEMA_VERSION,  # noqa: F401
                       canonical_json,  # noqa: F401
                       err_envelope, ok_envelope, scan_json_depth,
                       scan_json_tree, verdict)  # noqa: F401
from .errors import ERR_CODES, EXIT, EXIT_MEANING, CliError, exit_code_for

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
#: （退 4，与 OUTPUT_TYPE_UNSUPPORTED 同属"输出交付不了"族），**绝不静默截断**。
#: 选值依据：实测 26 MB 的回包就能把调用方（Agent/MCP 消费者）撑爆；
#: 16 MB 对正常结果（含 1e5 级数值结果）有富余，又能把大病回包拦在
#: 信封之外；更大的数据按 artifacts 契约走文件（role+sha256 可判定）。
#: 计量范围只有 `output`（value/console/artifacts/workspace）；信封里回显的
#: `input` 不计入（它是调用方自己传进来的），但超过同一上限会给
#: `LARGE_INPUT_ECHO` 告警（见 CONTRACT §9.8）。
DEFAULT_MAX_RESPONSE_BYTES = 16 * 1024 * 1024

#: 没给 `--timeout` 时，daemon 客户端等单次执行的兜底上限（定义与理由见
#: backends/base.py：以前是 60 s，与 engine 后端的"无限"不一致）。
DEFAULT_EXEC_TIMEOUT_SEC = _DEFAULT_EXEC_TIMEOUT_SEC


def make_backend(name, **kwargs):
    """后端工厂（薄封装）：注册表按需导入，省掉每次启动约 15 ms 的固定开销。

    刻意保持成模块级函数：`core.make_backend` 是测试与库入口的既有打桩点
    （`mock.patch.object(core, "make_backend", ...)`）。
    """
    from .backends import make_backend as _make_backend
    return _make_backend(name, **kwargs)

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
    "describe": "单个能力的完整说明：describe <id>（签名/参数类型/输出/docstring/来源/sha256）",
    "run": "调用一个 .m 函数：run <fn> --args '<json>'；批量：run [fn] --batch '<json>'",
    "script": "运行一个 .m 脚本：script <file.m>",
    "session": "常驻共享 MATLAB 会话：session list|start|stop|gc|status",
    "bench": "实测冷启动 vs 热调用延迟",
    "job": "异步长作业：job submit <fn> …｜status <id>｜result <id>｜cancel <id>｜list｜purge",
    "schema": "导出机器可读契约：schema [--what envelope|errors|type-mapping|all]",
}

GLOBAL_OPTIONS = {
    "json": "完整 JSON 信封（默认）",
    "text": "人读文本",
    "human": "人读文本（推荐写法；--text 是别名）",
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
    "capture-workspace": "run/script 用：读回调用结束后基础工作区里的变量（class/size/value）",
    "artifact-dir": "artifact 相对路径的基准目录",
    "artifact-allow-outside": "run/script 用：允许 artifact 落在允许根目录之外"
                              "（默认关；越界一律 ARTIFACT_OUTSIDE_ROOT 显式失败）",
    "max-sessions": "并发会话上限（默认 1）",
    "stop-servicehost": "会话结束时顺手停掉 MathWorks Service Host（默认关；"
                        "会影响 Connector/在线许可/包管理/Copilot/遥测，详见 CONTRACT.md 9.9）",
    "idle-timeout": "会话空闲自动回收阈值秒数（默认 1800）",
    "auto-session": "没有共享会话时自动拉起常驻会话（默认开；免预热）",
    "no-auto-session": "关闭自动拉起常驻会话",
    "detached": "session start 用：后台持有会话，命令立即返回（推荐）",
    "hold": "session start 用：前台持有会话（阻塞直到会话结束）",
    "exit-after-call": "session start 用：服务完一次调用就退出（用完即回收，省常驻内存）",
    "strict": "list 用：任一能力签名解析不出即以退出码 4 失败；"
              "doctor 用：任一检查项 FAIL 即以退出码 4 失败（默认只报不失败）",
    "brief": "list 用：只输出能力 id 与参数",
    "filter": "list 用：按 id/relpath 子串过滤（大小写不敏感）",
    "limit": "list 用：最多返回多少条（配合 --offset 分页）",
    "offset": "list 用：跳过前多少条（配合 --limit 分页）",
    "surface": "doctor 用：另报能力面（13 个能力域 + 工具箱/许可探测）",
    "what": "schema 用：导出哪一份契约",
    "args": "run 用：JSON 对象字面量",
    "args-file": "run 用：JSON 对象文件（大数据必用；Windows 命令行只有 32K；UTF-8 带 BOM 也能读）",
    "expr": "run 用：任意 MATLAB 代码——**通用执行入口**（与函数名/--args/--args-file 互斥）",
    "expr-file": "run 用：从文件读 MATLAB 代码（长代码必用；与 --expr 互斥）",
    "set": "run 用：--set name=<json>，先写入基础工作区再执行（可重复）",
    "batch": "run 用：批量调用 JSON 数组（与 expr/args/args-file/batch-file 互斥）",
    "batch-file": "run 用：批量调用 JSON 数组文件",
    "out-file": "把本次结果写到文件（原子写；stdout 照常输出）",
    "out-format": "out-file 写什么：envelope（默认，整封）|output|value",
    "wait": "job result 用：最多等多少秒让作业跑完（省略/0 = 不等）",
    "name": "session stop/status 用：会话名或别名",
    "alias": "session start 用：稳定别名",
    "calls": "bench 用：热调用样本数",
    "repeat": "bench/doctor 用：重复次数",
    "help": "帮助",
    "version": "打印版本（JSON 信封）",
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
    "artifact_allow_outside": False,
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
    """本机**本地时区**的 ISO 8601 时间戳（带偏移量，机器可判定）。

    以前写死 UTC+8（作者所在时区）：偏移量是真的，但换一台机器它报的
    仍是北京时间而不是用户的本地时间。`astimezone()` 不带参数 = 本地时区，
    偏移量照常写进字串 ⇒ 跨时区比较也不歧义。
    """
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _sha256_file(path):
    # hashlib 只在真要哈希 artifact 时才用（冷路径）⇒ 就地导入，
    # 每次启动省掉它约 6 ms 的固定开销（连同 shutil/tempfile 共约 25 ms）。
    import hashlib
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
        self._matlab_opt = opts.get("matlab")
        self._matlab_exe = None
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
        if self.queue_timeout is not None and self.queue_timeout < 0:
            # 负数既不是"0 秒都不等"也不是超时：settimeout(-1) 会直接抛
            # ValueError，报成内部错误。显式拒绝。
            raise CliError(
                "USAGE_BAD_ARGUMENT",
                "--queue-timeout 不能是负数：%s" % self.queue_timeout,
                path="--queue-timeout",
                # 口径与 CONTRACT §9.6 / daemon 客户端逐字一致：排队与执行合计
                # 受 "--queue-timeout + --timeout" 约束；连接阶段至少给 1 秒
                # （create_connection(timeout=0) 会走非阻塞路径，那是另一种病）。
                hint="排队与执行的总时限 = --queue-timeout + --timeout；"
                     "0 = 不为排队留时间（连接阶段仍至少给 1 秒）；"
                     "正数 = 排队与传输最多等这么多秒")
        # 免预热：默认自动拉起常驻会话（可用 --no-auto-session 关掉）
        self.auto_session = bool(opts.get("auto_session", True)) \
            and not bool(opts.get("no_auto_session", False))
        self.session_alias = opts.get("alias") or "default"
        self.idle_timeout = _as_int(opts.get("idle_timeout"), "--idle-timeout")
        self.max_sessions = _as_int(opts.get("max_sessions"), "--max-sessions")
        self.session_name = opts.get("session")
        self.cwd = opts.get("cwd")
        self.artifact_dir = opts.get("artifact_dir")
        self.artifact_allow_outside = bool(opts.get("artifact_allow_outside"))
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

    @property
    def matlab_exe(self):
        """`--matlab` 给了就直接用；否则**首次被读时**才去 PATH 里找。

        改前在 __init__ 里无条件 `shutil.which("matlab")`：每个命令（哪怕
        `--version` / `schema` / `list`）都要付一次 shutil 导入（13 ms）＋
        一遍 PATH 扫描，而只有真要起 MATLAB 的路径才用得上这个值。
        """
        if self._matlab_exe is None:
            if self._matlab_opt:
                self._matlab_exe = self._matlab_opt
            else:
                import shutil
                self._matlab_exe = shutil.which("matlab")
        return self._matlab_exe

    @matlab_exe.setter
    def matlab_exe(self, value):
        self._matlab_exe = value
        self._matlab_opt = value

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


def _artifact_roots(ctx, cwd):
    """artifact 允许落地的根目录（realpath + normcase 归一，便于前缀比较）。"""
    import tempfile  # 只有真收集 artifact 时才用（冷路径）
    roots = []
    for p in (getattr(ctx, "artifact_dir", None), cwd,
              getattr(ctx, "cwd", None), getattr(ctx, "cap_dir", None),
              tempfile.gettempdir()):
        if p:
            roots.append(os.path.normcase(os.path.realpath(p)))
    return roots


def _within_roots(full, roots):
    """``full`` 是否落在某个根目录**之内**（含根本身）。

    比的是 realpath，所以符号链接指到根外一样算越界 —— 否则一个指向
    ``C:\\Windows\\System32`` 的链接就能把哈希泄漏出去。
    """
    real = os.path.normcase(os.path.realpath(full))
    for root in roots:
        if real == root or real.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def collect_artifacts(value, ctx, cap=None, cwd=None):
    """从函数返回值里收集 artifact。

    约定：函数返回值是结构体且含 `artifacts` 字段时，
    `artifacts` 是 {role, path} 的数组（路径相对 --artifact-dir 解析）。
    CLI 负责补上 sha256 与字节数 ⇒ **role+sha256 集**可判定。

    路径必须落在允许的根目录内（--artifact-dir / 工作目录 / 能力目录 /
    系统临时目录）。修复前**完全不校验**：能力只要在返回值里写一个绝对路径
    或 `../../..`，CLI 就会去读并哈希本机任意文件，把"存在性 + 字节数 +
    sha256"泄漏进信封 —— 一个只能调用能力的 Agent 借此就能探测宿主机文件。
    越界一律 `ARTIFACT_OUTSIDE_ROOT` 显式失败（不静默跳过）；确实需要读
    根外文件时用 `--artifact-allow-outside` 显式豁免。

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
    allow_outside = bool(getattr(ctx, "artifact_allow_outside", False))
    roots = _artifact_roots(ctx, cwd)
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
        if not allow_outside and not _within_roots(full, roots):
            raise CliError(
                "ARTIFACT_OUTSIDE_ROOT",
                "artifact 路径越出允许的根目录：%s" % full,
                path=full,
                detail={"role": role, "declared_path": path,
                        "resolved_path": full, "allowed_roots": roots},
            )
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

def _cap_entry(cap):
    """能力条目的**唯一**形状（list 与 describe 共用，键集合由 test_p2 §3.20 锁）。"""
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
    return item


def _scan_capabilities(ctx):
    """扫描能力目录 -> (registry, caps, broken, warnings, id -> [relpath])。

    list 与 describe 必须用**同一份**扫描与告警口径，否则两个命令会给出
    互相矛盾的"能力是否存在"结论。
    """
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
    return reg, caps, broken, warnings, seen


def _nonneg_int(opts, key, flag):
    """把 --limit / --offset 规范成非负整数（非法即显式报错，绝不静默取整）。"""
    raw = opts.get(key)
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise CliError("USAGE_BAD_ARGUMENT",
                       "%s 必须是非负整数：%r" % (flag, raw), path=flag)
    if value < 0:
        raise CliError("USAGE_BAD_ARGUMENT",
                       "%s 不能为负：%d" % (flag, value), path=flag)
    return value


def cmd_list(ctx, positionals, opts):
    reg, caps, broken, warnings, _seen = _scan_capabilities(ctx)
    if broken and opts.get("strict"):
        first = broken[0]
        raise CliError(
            "CAPABILITY_SIGNATURE_UNPARSABLE",
            "%s：%s" % (first.get("relpath"), first["signature_error"]["message"]),
            path=first.get("file"),
            detail={"broken": [c.get("relpath") for c in broken]},
        )
    payload_caps = [_cap_entry(c) for c in caps]
    # 过滤必须在**投影之前**做：`--brief` 的投影只留 {id, params}，relpath 已经
    # 丢掉，先投影再过滤 ⇒ `--filter <路径>` 恒为空，而 `--filter none` 会因为
    # `str(None).lower() == "none"` 命中**全部**能力。
    needle = (opts.get("filter") or "").strip().lower()
    if needle:
        payload_caps = [c for c in payload_caps
                        if needle in str(c.get("id") or "").lower()
                        or needle in str(c.get("relpath") or "").lower()]
    if opts.get("brief"):
        payload_caps = [{"id": c["id"], "params": c["params"]} for c in payload_caps]
    # 分页在过滤之后：total 是"过滤后、分页前"的条数，
    # 调用方据此判断还有没有下一页（count 只是这一页的条数）。
    total = len(payload_caps)
    limit = _nonneg_int(opts, "limit", "--limit")
    offset = _nonneg_int(opts, "offset", "--offset") or 0
    if offset:
        payload_caps = payload_caps[offset:]
    if limit is not None:
        payload_caps = payload_caps[:limit]
    echo = {"cap_dir": ctx.cap_dir, "cap_dirs": ctx.cap_dirs,
            "registry": (reg or {}).get("path"),
            "brief": bool(opts.get("brief")), "strict": bool(opts.get("strict"))}
    # 只在真用了才回显：默认信封保持与旧版逐字一致（CLI↔MCP 比对不引入噪声）。
    if needle:
        echo["filter"] = opts.get("filter")
    if limit is not None:
        echo["limit"] = limit
    if offset:
        echo["offset"] = offset
    return ok_envelope(
        type_="capability-list",
        provider="matlab-cli",
        input_=echo,
        output={"capabilities": payload_caps, "count": len(payload_caps),
                "total": total,
                "cap_dir": ctx.cap_dir, "cap_dirs": ctx.cap_dirs,
                "registry": (reg or {}).get("path"),
                "signature_unparsable": [c.get("relpath") for c in broken]},
        warnings=warnings,
        provenance={"kind": "source-scan", "provider": "matlab-cli",
                    "evidence": [ctx.cap_dir], "residual": None,
                    "registry": (reg or {}).get("path")},
    )


def _args_skeleton(entry):
    """按签名给出**占位**入参模板（值是 `<类型>` 字符串，必须由调用方替换）。"""
    declared = entry.get("params_declared") or {}
    skeleton = {}
    for name in entry.get("params") or []:
        info = declared.get(name)
        kind = info.get("type") if isinstance(info, dict) else None
        if name == "varargin":
            # varargin 的实参必须是 **JSON 数组**（见 _prepare_run）；给字符串占位符
            # 等于发一个照抄必然 INPUT_INVALID_VALUE 的模板。
            skeleton[name] = ["<%s>" % (kind or "any")]
            continue
        skeleton[name] = "<%s>" % (kind or "any")
    return skeleton


def cmd_describe(ctx, positionals, opts):
    """单个能力的完整说明：Agent 只想知道"这**一个**怎么调"时不必拉全量 list。"""
    if not positionals:
        raise CliError("USAGE_MISSING_ARGUMENT", "用法：describe <能力 id>")
    cap_id = positionals[0]
    reg, caps, broken, warnings, seen = _scan_capabilities(ctx)
    matches = [c for c in caps if c.get("id") == cap_id]
    if not matches:
        near = sorted(i for i in seen if cap_id.lower() in i.lower())[:10]
        raise CliError(
            "USAGE_UNKNOWN_CAPABILITY",
            "未找到能力：%s" % cap_id,
            path=cap_id,
            detail={"candidates": near, "cap_dirs": ctx.cap_dirs,
                    "total_capabilities": len(seen)},
            hint="跑 `matlab-cli list` 看已登记的能力；"
                 "id 是函数名（包函数写成 pkg.fn，类方法写成 Cls.method）")
    entry = _cap_entry(matches[0])
    if entry.get("signature_error"):
        # 与 `run`（find_capability）逐字一致：签名解析不出来就不是"能调的能力"。
        # describe 绝不能一边 ok + 给调用模板，一边让 run 必然失败（两个命令对
        # 同一个能力给出矛盾结论）。
        raise CliError(
            "CAPABILITY_SIGNATURE_UNPARSABLE",
            entry["signature_error"]["message"],
            path=entry.get("file"),
            hint=entry["signature_error"].get("hint"),
        )
    paths = [c.get("relpath") for c in matches]
    if len(matches) > 1:
        warnings.append({
            "code": "DUPLICATE_CAPABILITY_ID",
            "message": "能力 id %s 出现在多个文件：%s（取第一个）"
                       % (cap_id, ", ".join(paths)),
        })
    skeleton = _args_skeleton(entry)
    skeleton_json = json.dumps(skeleton, ensure_ascii=False)
    return ok_envelope(
        type_="capability-describe",
        provider="matlab-cli",
        input_={"id": cap_id, "cap_dir": ctx.cap_dir, "cap_dirs": ctx.cap_dirs,
                "registry": (reg or {}).get("path")},
        output={"id": cap_id, "capability": entry, "paths": paths,
                "call": {
                    "cli": "matlab-cli run %s --args '%s'" % (cap_id, skeleton_json),
                    "mcp": {"tool": "matlab_run",
                            "arguments": {"fn": cap_id, "args": skeleton_json}},
                    "note": "args 里的 <类型> 是占位符，按 params_declared 换成真实值",
                },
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


def _annotate_uncertain(err):
    """把"结果不确定、未自动重放"写进错误——调用方必须知道别盲目重发。

    只有在**本可以自动重放但我们拒绝**时才调用：请求可能已经送达 MATLAB，
    换后端再跑一遍会重复副作用（文件写入、外部调用），并把第一次那个
    不确定的结果掩盖掉。宁可显式报不确定，也绝不替调用方偷偷再跑一遍。
    """
    note = ("结果不确定：请求可能已送达 MATLAB，未自动重放；"
            "确认副作用状态后再由调用方显式重试")
    if note not in (err.hint or ""):
        err.hint = ("%s。%s" % (err.hint, note)) if err.hint else note
    # detail 是自由对象（CONTRACT §1.3）：补两个可判定字段，让编排层/Agent
    # 能程序化识别"结果不确定"，而不是靠匹配 hint 里的中文。
    if err.detail is None:
        err.detail = {}
    if isinstance(err.detail, dict):
        err.detail.setdefault("outcome", "uncertain")
        err.detail.setdefault("replayed", False)
    return err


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
    import shutil  # 冷路径：只有真要预清工作区时才用
    import tempfile
    td = tempfile.mkdtemp(prefix="matlab-cli-clear-")
    saved_cap_dir = getattr(backend, "cap_dir", None)
    try:
        code_file = os.path.join(td, "clear.m")
        with open(code_file, "w", encoding="utf-8", newline="\n") as f:
            f.write("clear\n")
        if backend.name == "daemon":
            backend.cap_dir = None
        try:
            out = backend.execute("exec", code_file, {}, cwd=None,
                                  capture=False)
            # 引擎后端把 MATLAB 侧的异常写进结果文件并**返回**（不抛）⇒ 不看
            # ok 就会把"清失败"报成 workspace_cleared=true，脏工作区照跑
            # 用户代码（正是这条护栏要防的事）。
            if isinstance(out, dict) and out.get("ok") is False:
                raise CliError(
                    "RUNTIME_ERROR",
                    "预清工作区失败：%s" % (out.get("message") or "未知错误"),
                    detail={"identifier": out.get("identifier"),
                            "phase": "workspace_clear"})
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
              cap_dir=None, keep_workspace=False, nargout=None):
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
            try:
                cleared = _clear_workspace_before_call(
                    backend, keep_workspace, kind, capture)
            except CliError as clear_err:
                # 预清失败 ⇒ 能力**一次都没跑过**，而 `clear` 本身无副作用
                # （只清基础工作区变量）⇒ 重放安全，降级/自愈照常进行。
                # 不标这个，闸门会把"连不上常驻会话"误判成结果不确定。
                clear_err.retry_safe = True
                raise
            out = backend.execute(kind, target, args, cwd=cwd, capture=capture,
                                  nargout=nargout)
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
            # ② 会话/引擎连接已经死了 -> **自愈并重试一次**
            #    （实测：会话被 stop 掉、或成了孤儿时，引擎会报
            #     "MATLAB 调用失败：Unknown exception" —— 重建会话即可）
            dead_session = (attempt == 1 and ctx.backend_name == "auto"
                            and _is_dead_session_error(e))
            # **重放闸门**（唯一事实源：CliError.retry_safe）。
            # 只有"请求确定还没送达能力"的失败才允许自动重放/降级；一旦
            # 请求可能已经进了 MATLAB，换后端再跑一遍就会**重复副作用**
            # （文件写入、外部调用）并把第一次那个不确定的结果掩盖掉。
            # 以前这里只看错误码 ⇒ daemon 发送后的断连、引擎调用中途的
            # "Unknown exception" 都会被自动重跑一遍。
            if (nxt is not None or dead_session) and not getattr(
                    e, "retry_safe", False):
                _annotate_uncertain(e)
                _touch_used_session(backend)
                raise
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
            if dead_session:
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


#: 驱动 `mc_errstack.m` 把每帧压成 `<file>:<line> (<name>)` 字符串
#: （jsonencode 编不了 struct 数组）；这里把它**还原**成结构化帧，
#: 让调用方不必自己再写一遍字符串解析。
_STACK_FRAME_RE = re.compile(r"^(?P<file>.*):(?P<line>\d+)\s+\((?P<name>[^()]*)\)$")


def _structured_stack(stack):
    """把 MATLAB 栈帧整理成结构化列表；解析不出的帧**原样保留**，绝不丢。"""
    frames = []
    for item in stack or []:
        if isinstance(item, dict):
            frames.append(dict(item))
            continue
        m = _STACK_FRAME_RE.match(str(item).strip())
        if m:
            frames.append({"file": m.group("file"),
                           "line": int(m.group("line")),
                           "name": m.group("name")})
        else:
            frames.append({"raw": str(item)})
    return frames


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
    detail = {"exceptions": exceptions,
              "identifier": exc,
              "error_class": out.get("error_class"),
              "stack": out.get("stack") or []}
    if detail["stack"]:
        detail["stack_frames"] = _structured_stack(detail["stack"])
    # 驱动在多返回值编码失败时会点名是第几个（绝不静默丢）
    if out.get("output_index") is not None:
        detail["output_index"] = out.get("output_index")
    raise CliError(
        code,
        "MATLAB 报错：%s" % msg,
        path=target,
        detail=detail,
    )


def _declared_types(cap):
    out = {}
    for name, info in (cap.get("params_declared") or {}).items():
        if isinstance(info, dict) and info.get("type"):
            out[name] = info["type"]
    return out


def _validate_args(args, where="--args", sink=None):
    """入参体检 + 体积：**一次**完成嵌套深度（P0-2）、非有限值（P0-5）、
    规模上限（§9.4）三项；三项都显式报错给 code，不静默截断/降级。

    :param sink: 可选 dict；给出时把算好的字节数记到 ``sink["bytes"]``——
        调用方（_finish_run）据此判断入参回显是否过大，**不必再序列化一遍**
        （1e6 标量要多付 ~200 ms）。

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
    limit = _arg_limit()
    size = len(blob.encode("utf-8"))
    if sink is not None:
        sink["bytes"] = size
    if size > limit:
        raise CliError(
            "INPUT_TOO_LARGE",
            "入参 %.1f MB 超过上限 %.1f MB" % (size / 1048576.0,
                                             limit / 1048576.0),
            detail={"bytes": size, "limit_bytes": limit},
            hint="把数据分块传（每块单独调用），"
                 "或调大配置 <状态目录>/config.json 里的 max_arg_bytes")
    return size


#: `<状态目录>/config.json` 里体积上限的合法写法：正整数（字节），或
#: `<数><单位>`（b/k/kb/m/mb/g/gb，不区分大小写，可带空格，如 `"64mb"`）。
_BYTE_LIMIT_UNITS = {
    "b": 1, "k": 1024, "kb": 1024,
    "m": 1024 ** 2, "mb": 1024 ** 2,
    "g": 1024 ** 3, "gb": 1024 ** 3,
}

_BYTE_LIMIT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-z]*)\s*$", re.IGNORECASE)


def _parse_byte_limit(raw):
    """把配置里的体积上限解析成正整数字节数；非法值返回 None。

    非法值必须**显式报错**（见 `_config_byte_limit`），不能静默回退或截断：
      * 负数 / 0 ⇒ 上限为负，每一次调用都会被判成 INPUT_TOO_LARGE /
        OUTPUT_TOO_LARGE（"配置写错"被伪装成"数据太大"）；
      * `1.5` / `true` ⇒ `int()` 静默截成 1 字节，同样让所有调用失败；
      * 认不出的字符串 ⇒ 静默回退默认值，用户以为配置生效了（"64mb" 原来
        就是这样被悄悄忽略的，回包上限仍是默认 16 MB）。
    """
    if isinstance(raw, bool):            # bool 是 int 子类：true 不该等于 1 字节
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        if raw <= 0 or not raw.is_integer():
            return None
        return int(raw)
    if not isinstance(raw, str):
        return None
    m = _BYTE_LIMIT_RE.match(raw)
    if not m:
        return None
    unit_key = m.group(2).lower()
    unit = 1 if not unit_key else _BYTE_LIMIT_UNITS.get(unit_key)
    if unit is None:
        return None
    digits = m.group(1)
    num = float(digits) if "." in digits else int(digits)
    value = num * unit
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    return value if value > 0 else None


def _config_byte_limit(key, default):
    """读配置里的体积上限；没配用默认值，**配错就报错**（不静默回退）。"""
    raw = load_config().get(key)
    if raw is None:
        return default
    value = _parse_byte_limit(raw)
    if value is None:
        raise CliError(
            "USAGE_BAD_ARGUMENT",
            "配置 %s 的取值 %r 非法：必须是正整数（字节）或 <数><b|k|kb|m|mb|g|gb>"
            "（如 67108864 / \"64mb\"）" % (key, raw),
            path=os.path.join(session_mod.state_dir(), "config.json"),
            detail={"config_key": key, "value": raw, "default_bytes": default},
            hint="改 <状态目录>/config.json 里的 %s，或删掉该项用默认值 %d 字节"
                 % (key, default),
            retry_safe=True)
    return value


def _arg_limit():
    # 入参体积上限（配置 max_arg_bytes 可调，默认 DEFAULT_MAX_ARG_BYTES）。
    return _config_byte_limit("max_arg_bytes", DEFAULT_MAX_ARG_BYTES)


def _read_bounded(path, source):
    """按入参上限读文件：**先判大小再读**，绝不把超大文件整个塞进内存。

    修复前 `--args-file` / `--batch-file` 都是 `f.read()` 整读，读完才在
    `_enforce_arg_cap` 里判上限 —— 把一个 50 GB 的文件（或管道/设备）指过来
    就能让本进程先把内存吃光，上限形同虚设。现在两道闸：
      ① `getsize` 先判（普通文件根本不开读）；
      ② 读也只读 `limit + 1` 字节 —— 大小会说谎的场景（管道、正在被追加的
         文件）同样有界。
    """
    limit = _arg_limit()
    try:
        size = os.path.getsize(path)
    except OSError:
        size = None
    if size is not None and size > limit:
        raise _too_large(source, size, limit)
    try:
        with open(path, "rb") as f:
            raw = f.read(limit + 1)
    except OSError as e:
        raise CliError("USAGE_BAD_ARGUMENT",
                       "读不到 %s：%s" % (source, e), path=source)
    if len(raw) > limit:
        raise _too_large(source, len(raw), limit)
    try:
        # utf-8-sig：Windows PowerShell 5.1 的 `Set-Content -Encoding utf8`
        # 会写 UTF-8 BOM，普通 utf-8 读会让 json.loads 报 "Unexpected UTF-8 BOM"；
        # utf-8-sig 对无 BOM 的文件完全等价。
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise CliError("INPUT_INVALID_JSON",
                       "%s 不是合法 UTF-8：%s" % (source, e), path=source,
                       hint="把 JSON 文件保存为 UTF-8（可带 BOM）后重试")


def _too_large(source, size, limit):
    return CliError(
        "INPUT_TOO_LARGE",
        "%s 有 %.1f MB，超过上限 %.1f MB（未读取）"
        % (source, size / 1048576.0, limit / 1048576.0),
        path=source,
        detail={"bytes": size, "limit_bytes": limit, "scope": source},
        hint="把数据分块传（每块单独调用），"
             "或调大配置 <状态目录>/config.json 里的 max_arg_bytes")


def _response_limit():
    # 回包体积上限（配置 max_response_bytes 可调，默认 DEFAULT_MAX_RESPONSE_BYTES）。
    return _config_byte_limit("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES)


def _enforce_response_cap(output, where):
    # **回包体积上限**（P1-8）：超限显式报错，绝不静默截断。
    # 口径与入参侧 INPUT_TOO_LARGE 对称：按 json.dumps(output) 的
    # UTF-8 字节数计量（同 canonical_json 的 ensure_ascii=False 口径），
    # 超过上限抛 OUTPUT_TOO_LARGE（退 4），detail 带 bytes/limit_bytes，
    # hint 指引改走 artifacts 或让能力自己把结果分块（本 CLI **没有**回包
    # 分页/分块取回原语，hint 里不能承诺一个不存在的能力）。
    try:
        blob = json.dumps(output, ensure_ascii=False, allow_nan=False)
    except ValueError:
        # 非有限值：信封方向由 canonical_json 兜底（§1.6），此处不重复判定。
        raise
    # 纯 ASCII（数值/英文）时 UTF-8 字节数 = 字符数，省掉一次整块 encode 拷贝
    # （1e6 个数值实测约 5 ms）；含非 ASCII 才真编码。
    size = len(blob) if blob.isascii() else len(blob.encode("utf-8"))
    limit = _response_limit()
    if size > limit:
        raise CliError(
            "OUTPUT_TOO_LARGE",
            "%s 的回包 %.1f MB 超过上限 %.1f MB"
            % (where, size / 1048576.0, limit / 1048576.0),
            detail={"bytes": size, "limit_bytes": limit, "scope": "output"},
            hint="让能力把大数据写成文件、用 artifacts 契约取回"
                 "（role+sha256 可判定），或在能力/--expr 里先自己把结果分块、"
                 "只回传需要的子集（本 CLI 没有回包分页原语）；"
                 "确需更大回包可调大 <状态目录>/config.json 里的 "
                 "max_response_bytes（默认 %d MB）"
                 % (DEFAULT_MAX_RESPONSE_BYTES // (1024 * 1024)))
    return size


def _fmt_bytes(n):
    """>=1 MB 用 MB，否则用 KB（上限调得很小时 "0.0 MB 超过 0.0 MB" 没法读）。"""
    if n >= 1048576:
        return "%.1f MB" % (n / 1048576.0)
    return "%.1f KB" % (n / 1024.0)


def _warn_large_input_echo(warnings, echo, args_bytes=None):
    """信封里回显的入参（`input`）超过回包上限 ⇒ 给 `LARGE_INPUT_ECHO` 告警。

    为什么要有这条：回包上限（§9.8）只量 `output`，而信封还带着 `input`
    （调用方传的入参原样回显）与 `provenance.arguments`（按签名排序的同一份
    实参）⇒ 1e6 标量的入参会让 stdout 信封膨胀到入参的 ~2 倍，**完全绕过**
    专为保护 Agent 设的上限。回显是契约（§1 行 5），不能悄悄删；但调用方
    必须**知情**：告警点名字节数，并建议大数据走 `--args-file` + 让能力把
    结果写文件（artifacts）。只告警、不改判、不截断。

    :param echo: 回显对象（`input`）
    :param args_bytes: 已算好的字节数（_validate_args 的 sink）；None 时才现算
    """
    if not echo:
        return
    if args_bytes is None:
        try:
            args_bytes = len(json.dumps(echo, ensure_ascii=False,
                                        allow_nan=False).encode("utf-8"))
        except (TypeError, ValueError):
            return
    limit = _response_limit()
    if args_bytes > limit:
        warnings.append({
            "code": "LARGE_INPUT_ECHO",
            "message": "入参回显 %s 超过回包上限 %s：信封的 input / "
                       "provenance.arguments 会原样带回这份入参（两份），"
                       "且不计入 max_response_bytes；调用方若按回包上限预估"
                       "内存请把它算进去，或改用 --args-file 并让能力把大结果写文件"
                       "（artifacts 契约）"
                       % (_fmt_bytes(args_bytes), _fmt_bytes(limit)),
        })


def _upper_median(xs):
    """样本的**上中位**：升序后取 `s[len(s) // 2]`（偶数样本取靠上的那个，
    **不**取中间两数的平均）；空样本返回 None。

    为什么不用统计学默认的"中间两数平均"：`tools/perf-baseline.json` 与
    README / PERFORMANCE 里的历史数字都是按上中位实测的，换口径会让基线
    全部失真。四处中位数（doctor 冷启动、bench 的三个）统一走这一个函数，
    口径不许再各写各的（改前四处各写一遍 `s[len(s) // 2]`，漂移只是时间问题）。
    """
    s = sorted(xs)
    return s[len(s) // 2] if s else None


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

#: MATLAB 保留字（不能当变量名）。**不能**用 Python 的 `isidentifier()` 判：
#: 它认 `for` / `class` / `end` 这类 MATLAB 保留字，也放过 `_x`（MATLAB 要求
#: 变量名以**字母**开头），还会放过超长名（MATLAB 静默截到 namelengthmax，
#: 于是 `--capture-workspace` 读回来的名字和你写的不是同一个）。
_MATLAB_KEYWORDS = frozenset("""
break case catch classdef continue else elseif end for function global if
otherwise parfor persistent return spmd switch try while
""".split())

#: MATLAB 的 `namelengthmax`（R14 起固定 63）。
_MATLAB_NAMELENGTHMAX = 63


def _is_matlab_identifier(name):
    """变量名是否是合法 MATLAB 标识符（比 Python 的 isidentifier 严）。"""
    if not name or len(name) > _MATLAB_NAMELENGTHMAX:
        return False
    if name in _MATLAB_KEYWORDS:
        return False
    if not name[0].isalpha():          # MATLAB：必须以字母开头（`_x` 不行）
        return False
    return all(ch.isalnum() or ch == "_" for ch in name)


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
        if not _is_matlab_identifier(name):
            raise CliError(
                "USAGE_BAD_ARGUMENT",
                "--set 的变量名不是合法 MATLAB 标识符：%s" % name,
                path="--set",
                hint="MATLAB 变量名：以字母开头，只含字母/数字/下划线，"
                     "最长 %d 字符（namelengthmax），且不能是保留字"
                     % _MATLAB_NAMELENGTHMAX)
        if name in out:
            # 改前是 dict 覆盖 ⇒ `--set x=1 --set x=2` 静默丢掉前一个值。
            raise CliError(
                "USAGE_BAD_ARGUMENT",
                "--set 重复给了变量 %s（后一个会静默覆盖前一个）" % name,
                path="--set",
                hint="同名变量只给一次；要覆盖就显式改值，别写两遍")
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


def _cmd_exec(ctx, opts, code=None):
    """**通用入口**：在 MATLAB 基础工作区里跑任意代码，可读写工作区变量。

    这是"覆盖 MATLAB 全部能力"的关键机制之一：
    不为每个函数加命令，而是给一个**通用入口**。
    """
    if code is None:
        code = opts.get("expr")
    sets = _parse_set_values(opts.get("set"))
    import shutil  # 冷路径：只有 --expr / --set 真跑起来才用
    import tempfile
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
            detail = {"exceptions": excs}
            frames = _structured_stack(first.get("stack"))
            if frames:
                detail["stack_frames"] = frames
            raise CliError(
                "RUNTIME_ERROR",
                "MATLAB 报错：%s" % (first.get("message") or "未知错误"),
                path="--expr",
                detail=detail)
        ws = _normalize_workspace(out.get("workspace"))
        for d in out.get("diagnostics") or []:
            warnings.append({"code": d.get("code"), "message": d.get("message")})
        payload_output = {"value": out.get("value"),
                          "console": out.get("console", ""),
                          "workspace": ws, "artifacts": []}
        _enforce_response_cap(payload_output, "run --expr")
        # --set 的大值同样会随 `input.set` 回显进信封 ⇒ 超限同样知情
        _warn_large_input_echo(warnings, sets)
        echo = {"expr": code, "set": sets}
        if opts.get("expr_file"):
            echo["expr_file"] = opts.get("expr_file")
        return ok_envelope(
            type_="exec",
            provider="matlab:%s" % ((ctx.info() or {}).get("version") or "unknown"),
            input_=echo,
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


def _parse_run_args(opts, sink=None):
    """解析并体检 `--args` / `--args-file`。

    :param sink: 可选 dict，透传给 `_validate_args`（记入参字节数，供回显告警复用）
    """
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
        # ⚠️ **utf-8-sig**：Windows PowerShell 5.1 的
        # `Set-Content -Encoding utf8` 会写 **UTF-8 BOM**，
        # 用普通 utf-8 读会让 json.loads 报 "Unexpected UTF-8 BOM"。
        # _read_bounded 先判上限再读（改前是整读 ⇒ 超大文件直接吃光内存）。
        raw = _read_bounded(path, "--args-file")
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
    _validate_args(args, where="--args", sink=sink)

    return args


def _wanted_nargout(cap):
    """按能力声明的返回值个数决定要取几个输出 -> (nargout, warnings)。

    驱动以前写死 ``out = feval(...)``（永远 nargout=1），于是：
      · 零输出函数**必然**报 ``MATLAB:TooManyOutputs``（驱动的问题甩锅用户函数）；
      · 多输出函数的第 2..N 个返回值**静默消失**且 ok=true —— 调用方以为拿全了。
    现在按 discovery 报告的 ``outputs`` 驱动 nargout。

    保守纪律：**只有签名真的解析成函数**（kind=function/package_function）时
    ``outputs`` 才可信。脚本 / 方法 / 解析不出来的条目 ``outputs`` 恒为 ``[]``，
    那表示"未知"而不是"零输出"——把它当成 0 会静默丢掉返回值，所以退回历史
    行为（取 1 个）。``varargout`` 个数无法静态确定 ⇒ 同样取 1 并**显式告警**，
    绝不假装拿全了。
    """
    outputs = cap.get("outputs")
    if (not isinstance(outputs, list)
            or cap.get("kind") not in (discovery.KIND_FUNCTION,
                                       discovery.KIND_PACKAGE_FUNCTION)):
        return 1, []
    if any(o == "varargout" for o in outputs):
        return 1, [{
            "code": "VARARGOUT_NARGOUT_ASSUMED",
            "message": "能力 %s 用 varargout 声明返回值，个数无法静态确定；"
                       "本次只取第 1 个返回值" % (cap.get("id") or "?"),
        }]
    return len(outputs), []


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
    nargout, nargout_warnings = _wanted_nargout(cap)
    warnings.extend(nargout_warnings)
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
    # varargin 的实参是**位置参数**：谁排第几必须由调用方决定。
    #   ① 修复前 `extra = sorted(...)` 按**字母序**重排 —— 值被悄悄换到别的
    #      位置上，返回还是 ok=true，调用方无从发现；
    #   ② 修复前显式传 `varargin` 键会被**静默丢弃**（它既不在 extra 里，
    #      也不进 ordered）—— 函数一个 vararg 都收不到，同样没有任何提示。
    # 现在：文档序保留；显式 `varargin: [...]` 展开成 N 个位置参数；两种传法
    # 混用会报错（顺序有歧义）。
    extra = [k for k in args if k not in params]
    explicit = None
    if has_varargin and "varargin" in args:
        explicit = args["varargin"]
        extra = [k for k in extra if k != "varargin"]
        if not isinstance(explicit, list):
            raise CliError(
                "INPUT_INVALID_VALUE",
                "varargin 必须是 JSON 数组（每个元素是一个位置实参）",
                path="varargin",
                hint='传 \"varargin\": [v1, v2, ...]；或把每个实参写成顶层键并按'
                     "调用顺序排列")
        if extra:
            raise CliError(
                "USAGE_CONFLICTING_ARGUMENTS",
                "varargin 的两种传法不能混用：%s" % ", ".join(extra),
                path="varargin",
                hint='要么整体传 \"varargin\": [...]，要么把每个实参写成顶层键')
        for i, v in enumerate(explicit, 1):
            ordered["mc_varargin_%d" % i] = v
    elif extra and not has_varargin:
        warnings.append({
            "code": "EXTRA_ARGUMENTS_IGNORED",
            "message": "函数 %s 不接受这些参数，已忽略：%s" % (fn, ", ".join(extra)),
        })
    elif extra:
        for k in extra:
            ordered[k] = args[k]

    type_mod.validate_declared_args(ordered, _declared_types(cap), fn)

    # CWD = 能力的**根目录**（不是 .m 所在目录）：
    # 包函数的 .m 在 <root>/+pkg/ 下，若 CWD 落在 +pkg 里，
    # MATLAB 的包解析会失效（实测"未定义函数 'demo.demo_util'"）。
    run_cwd = (ctx.cwd or cap.get("root")
               or os.path.dirname(cap.get("file") or ctx.cap_dir))
    return cap, ordered, warnings, run_cwd, nargout


def _finish_run(ctx, fn, args, cap, ordered, warnings, exec_warnings, out,
                 backend, mode, cleared, started, duration_ms, cwd_override=None,
                 batch_transport=None, args_bytes=None, nargout=None):
    """封装一次 run 的信封。

    :param args_bytes: 入参字节数（`_validate_args` 已算好，经 sink 传进来）；
        只用于 `LARGE_INPUT_ECHO` 告警，避免为量回显再序列化一遍入参。
    :param nargout: 本次请求要取的返回值个数；驱动必须**回显同一个值**，
        否则说明常驻会话里的驱动还是旧版（只会给第 1 个返回值）——
        显式报错，绝不把"只拿到一部分"当成成功交出去。
    """
    warnings.extend(exec_warnings)

    if not out.get("ok"):
        _raise_runtime(out, fn)
    want = 1 if nargout is None else int(nargout)
    got = out.get("nargout")
    if want != 1 and got != want:
        # 能力函数**已经跑过一遍**（含副作用）才轮到这条判定 ⇒ 结果不确定，
        # 必须如实标注，否则调用方按"后端不可用"直接重试就会重复副作用。
        raise _annotate_uncertain(CliError(
            "BACKEND_UNAVAILABLE",
            "本次请求 %d 个返回值，但驱动只回显 %s：常驻会话里的驱动是旧版，"
            "只会返回第 1 个返回值" % (want, "无（旧驱动）" if got is None else got),
            path=fn,
            hint="跑 `matlab-cli session restart --detached` 重建常驻会话后重试；"
                 "或用 `--backend batch` 走一次性 -batch",
            detail={"requested_nargout": want, "reported_nargout": got}))
    value = None if want == 0 else out.get("value")
    # 多返回值时**每个**返回值都可能是产物载体：只扫第 1 个 ⇒ 第 2..N 个里声明
    # 的 artifacts 静默消失（与 §1.5「绝不静默丢返回值」同一个坑）。同 role+path
    # 只留一份，合并后仍按 (role, path) 排序，判定用的 role+sha256 集不变。
    if want <= 1:
        sources = [value]
    else:
        raw_values = out.get("values")
        sources = list(raw_values) if isinstance(raw_values, list) else [value]
    artifacts, art_warnings = [], []
    seen_artifacts = set()
    for src in sources:
        found, warns = collect_artifacts(src, ctx, cap, cwd=cwd_override)
        art_warnings.extend(warns)
        for art in found:
            key = (art["role"], art["path"])
            if key in seen_artifacts:
                continue
            seen_artifacts.add(key)
            artifacts.append(art)
    artifacts.sort(key=lambda a: (a["role"], a["path"]))
    warnings.extend(art_warnings)
    for d in out.get("diagnostics") or []:
        warnings.append({"code": d.get("code"), "message": d.get("message")})

    payload_output = {"value": value, "console": out.get("console", ""),
                      "artifacts": artifacts,
                      "workspace": _normalize_workspace(out.get("workspace")),
                      "nargout": want}
    if want != 1:
        # 只有 nargout != 1 才带 values：nargout=1 时它与 value 完全重复，
        # 带上去会把大回包的体积白白翻一倍。
        payload_output["values"] = out.get("values")
    _enforce_response_cap(payload_output, "run %s" % fn)
    # 回显的入参（input / provenance.arguments）不计入回包上限，但超限要知情
    _warn_large_input_echo(warnings, args, args_bytes)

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
    keys = [key for key in ("batch", "batch_file", "expr", "expr_file",
                            "args", "args_file")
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
        # _read_bounded 先判上限再读（改前是整读 ⇒ 超大文件直接吃光内存）；
        # 非 UTF-8 也在这里判成 INPUT_INVALID_JSON（改前只有 --batch-file 判）。
        raw = _read_bounded(path, "--batch-file")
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
    if not items:
        # 空数组改前当成功返回（results=[]、ok=true）⇒ 调用方会以为"跑完了"。
        # 一次调用都没有不是成功，是没有可执行的东西。
        raise CliError(
            "INPUT_EMPTY", "%s 是空数组：一项调用都没有" % source,
            path=source,
            hint="至少给一项；空数组不会被当成“什么都不做”的成功")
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
    sink = {}
    _validate_args(args, where=where + ".args", sink=sink)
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
    cap, ordered, warnings, run_cwd, nargout = _prepare_run(ctx, fn, args)
    return {
        "fn": fn, "args": args, "cap": cap, "ordered": ordered,
        "warnings": warnings, "cwd": cwd_override or run_cwd,
        "cwd_override": cwd_override, "capture": capture,
        "keep_workspace": keep_workspace,
        "args_bytes": sink.get("bytes"),
        "nargout": nargout,
    }


def _run_batch_sequential(ctx, prep):
    started = now_iso()
    t0 = time.perf_counter()
    out, backend, mode, exec_warnings, cleared, *_rest = _execute(
        ctx, "run", prep["fn"], prep["ordered"], cwd=prep["cwd"],
        capture=prep["capture"], keep_workspace=prep["keep_workspace"],
        cap_dir=prep["cap"].get("root"), nargout=prep.get("nargout"))
    duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    return _finish_run(
        ctx, prep["fn"], prep["args"], prep["cap"], prep["ordered"],
        prep["warnings"], exec_warnings, out, backend, mode, cleared, started,
        duration_ms, cwd_override=prep["cwd_override"],
        batch_transport="sequential", args_bytes=prep.get("args_bytes"),
        nargout=prep.get("nargout"))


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
        batch_transport="daemon-batch", args_bytes=prep.get("args_bytes"),
        nargout=prep.get("nargout"))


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
                    "nargout": prep.get("nargout"),
                } for _index, prep in prepared]
                try:
                    candidate = execute_batch(calls)
                    if not isinstance(candidate, list) or len(candidate) != len(calls):
                        raise CliError(
                            "BACKEND_UNAVAILABLE",
                            "daemon batch 响应条数不符（期望 %d，实际 %s）"
                            % (len(calls), len(candidate) if isinstance(candidate, list) else "非数组"),
                            hint="响应不完整 ⇒ 执行结果不确定，不自动重放；"
                                 "跑 matlab-cli doctor 检查请求服务端")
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
    # §2.2：顶层退出码是 error.code 的函数，而 dispatch 对 batch 取**各项退出码
    # 的 max** ⇒ 顶层 error 必须取"那个 max 项"的错误。改前取第一个失败项，
    # 于是"退 3（缺参）但 error 是退 1 的 RUNTIME_ERROR"这种自相矛盾被锁成了
    # 期望行为；各项自己的 error 仍在 output.results[] 里，一个都不丢。
    worst = max((r for r in results if r.get("error")),
                key=lambda r: int(r.get("exit_code") or 0), default=None)
    first_error = worst.get("error") if worst else None
    payload = ok_envelope(
        type_="batch", provider=provenance.get("provider") or "matlab-cli",
        input_={"batch": items},
        output={"results": results,
                "summary": {"total": len(results), "succeeded": succeeded,
                            "failed": failed}},
        warnings=warnings, provenance=provenance, error=first_error)
    payload["ok"] = failed == 0
    return payload


def _resolve_expr(opts):
    """把 `--expr` / `--expr-file` 解析成一段 MATLAB 代码（None = 不是表达式模式）。

    长代码走文件：Windows 命令行只有 32K，命令行上直接贴代码很容易被截断。
    两个通道同时给 = 互斥冲突（绝不静默选一个）。
    """
    code = opts.get("expr")
    expr_file = opts.get("expr_file")
    if code is not None and expr_file:
        raise CliError(
            "USAGE_CONFLICTING_ARGUMENTS",
            "--expr 与 --expr-file 同时指定（二者都是代码通道，只能选一个）",
            path="--expr",
            hint="短代码用 --expr '<code>'；长代码用 --expr-file <path>")
    if not expr_file:
        return code
    path = os.path.abspath(expr_file)
    if not os.path.isfile(path):
        raise CliError("USAGE_BAD_ARGUMENT",
                       "--expr-file 指向的文件不存在：%s" % path,
                       path="--expr-file")
    try:
        code = _read_bounded(path, "--expr-file")
    except CliError as e:
        if e.code != "INPUT_INVALID_JSON":
            raise
        raise CliError("INPUT_INVALID_VALUE",
                       "--expr-file 不是合法 UTF-8：%s" % path,
                       path="--expr-file",
                       hint="把代码文件保存为 UTF-8（可带 BOM）后重试")
    if not code.strip():
        raise CliError("USAGE_BAD_ARGUMENT",
                       "--expr-file 是空文件：%s" % path, path="--expr-file")
    return code


def cmd_run(ctx, positionals, opts):
    if opts.get("batch") is not None or opts.get("batch_file") is not None:
        return cmd_run_batch(ctx, positionals, opts)
    code = _resolve_expr(opts)
    if code:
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
        return _cmd_exec(ctx, opts, code)
    if not positionals:
        raise CliError("USAGE_MISSING_ARGUMENT", "用法：run <fn> --args '<json>'")
    fn = positionals[0]
    sink = {}
    args = _parse_run_args(opts, sink)
    cap, ordered, warnings, run_cwd, nargout = _prepare_run(ctx, fn, args)
    started = now_iso()
    t0 = time.perf_counter()
    out, backend, mode, exec_warnings, cleared, *_rest = _execute(
        ctx, "run", fn, ordered, cwd=run_cwd,
        capture=bool(opts.get("capture_workspace")),
        keep_workspace=bool(opts.get("keep_workspace")),
        cap_dir=cap.get("root"), nargout=nargout)
    duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    return _finish_run(ctx, fn, args, cap, ordered, warnings, exec_warnings,
                       out, backend, mode, cleared, started, duration_ms,
                       args_bytes=sink.get("bytes"), nargout=nargout)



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


def _perf_verdict(ctx, mode, resources, baseline=None, live_attach_ms=None,
                  live_cold_ms=None):
    # 性能体检结论：当前处于哪条路径、大概多快、该怎么更快。
    # P2-2：性能数字**不写死**。取值优先级：
    #   ① 本次 doctor 的现场测量（live_attach_ms / live_cold_ms）；
    #   ② tools/perf-baseline.json 的中位数（schema 2.0），并**标注来源
    #      与测量日期**（source / measured_at）；
    #   ③ 都没有 ⇒ 显式写"无基线数据"——绝不拿历史写死数字冒充实测。
    #
    # 冷路径上**现场测量优先于基线**：one-shot-batch 模式下 doctor 刚刚真的
    # 冷起了一次 MATLAB（cold_samples），却仍报基线里的陈旧中位数 ⇒ 同一份
    # 报告里两个数字互相矛盾（实测 37.09 s vs 基线 15.82 s，低估 2.3×）。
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
    if live_cold_ms is not None:
        source = ((source + "；") if source else "") + (
            "本次 doctor 现场测量：冷启动 %.3f s" % (live_cold_ms / 1000.0))

    def _ms_text(ms):
        if ms is None:
            return ("无基线数据（跑 tools/measure-latency.py "
                    "--write-baseline 生成）")
        return "%.2f s（基线中位 %s ms）" % (ms / 1000.0, ms)

    def _cold_text():
        if live_cold_ms is None:
            return _ms_text(cold_ms)
        live = "%.2f s（**本次 doctor 现场测量**）" % (live_cold_ms / 1000.0)
        if cold_ms is None:
            return live
        return "%s；基线中位 %.2f s（measured_at=%s，仅供对照）" % (
            live, cold_ms / 1000.0, measured_at)

    if mode == "attached":
        summary = ("当前附着在常驻会话上：单次调用%s；"
                   "会话常驻内存 %s MB，空闲 %s s 后自动回收"
                   % (_ms_text(fast_ms), rss, round(idle or 0)))
        advice = "已经是最快路径；批量任务建议合并成一次调用。"
    elif mode == "degraded-batch":
        summary = "会话不可用，已降级到 batch：单次调用%s" % _cold_text()
        advice = "跑 `matlab-cli session start --detached` 建常驻会话，或检查许可。"
    else:
        summary = "一次性 batch：单次调用%s" % _cold_text()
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
        "live_cold_ms": live_cold_ms,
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
    acp = system_acp()
    checks.append({"name": "windows-acp", "ok": True,
                   "detail": ("ACP=%s（MATLAB 控制台输出按此代码页编码；"
                              "本 CLI 的数据通道走 UTF-8 文件）" % acp)
                   if acp is not None else
                   "非 Windows：没有 ACP 概念；本 CLI 的数据通道走 UTF-8 文件"})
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
    cold_median = None
    if cold_samples:
        cold_median = _upper_median(cold_samples)
        checks.append({
            "name": "matlab-cold-start", "ok": True,
            "detail": "matlab -batch 冷启动中位 %.3f s（样本 %s）"
                      % (cold_median, cold_samples),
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
                                         if attach_sec else None),
                         live_cold_ms=(round(cold_median * 1000, 2)
                                       if cold_median is not None else None))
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
    failed_checks = [c["name"] for c in checks if not c.get("ok")]
    # 体检有 FAIL 项也**照常回完整报告**（诊断信息不能因为有病灶就不给），
    # 但必须给机器可读的总结论：调用方不该去遍历 checks[] 匹配名字。
    # `--strict` 才把 FAIL 升级成可判定的失败（退 4），给"体检不过就别往下跑"
    # 的编排层一个不用自己解析的信号。
    if failed_checks and opts.get("strict"):
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "doctor 体检未通过（--strict）：%s" % "、".join(failed_checks),
            detail={"failed_checks": failed_checks,
                    "checks": checks},
            hint="先修掉失败项；不加 --strict 时 doctor 仍返回全部检查结果")
    return ok_envelope(
        type_="doctor",
        provider="matlab-cli",
        input_={"repeat": repeat, "surface": bool(opts.get("surface")),
                "strict": bool(opts.get("strict"))},
        output={"checks": checks, "matlab": info, "mode": mode,
                "sessions": sessions, "attach_sec": attach_sec,
                "cold_samples": cold_samples,
                "healthy": not failed_checks,
                "failed_checks": failed_checks,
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
        # 不用手动清 MATLAB 的函数缓存）。
        #
        # **一律后台起**（除非显式 --hold）：restart 是一次性命令，必须返回。
        # 以前它原样透传 opts ⇒ 不带 --detached 时落到前台持有循环里
        # **永久阻塞**，而 README FAQ 推荐的正是裸 `session restart`。
        if not opts.get("hold"):
            opts = dict(opts, detached=True)
        stop_payload, _code = dispatch("session", ["stop"], opts)
        start_payload, _code2 = dispatch("session", ["start"], opts)
        merged = dict(stop_payload)
        merged["output"] = {
            "stopped": stop_payload.get("output"),
            "started": start_payload.get("output"),
        }
        merged["warnings"] = list(stop_payload.get("warnings") or []) + list(
            start_payload.get("warnings") or [])
        ok = bool(stop_payload.get("ok")) and bool(start_payload.get("ok"))
        merged["ok"] = ok
        # 契约 §1：ok=false ⇒ error 非空。以前 merged 继承 stop 信封的 error
        # ⇒ "stop 成功、start 失败"时 ok=false 却 error=null，且 dispatch 对它退 0。
        failed = (stop_payload if not stop_payload.get("ok") else start_payload)
        merged["error"] = None if ok else (failed.get("error") or {
            "code": "INTERNAL_ERROR",
            "message": "session restart 失败，但失败一侧未给出 error",
            "path": None, "hint": "加 --debug 重跑", "detail": None})
        return merged
    if sub == "start":
        return _session_start(ctx, opts)
    raise CliError("USAGE_BAD_ARGUMENT",
                   "session 子命令：list|start|stop|restart|status|gc")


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
    try:
        import matlab.engine as engmod
    except Exception as e:
        # 缺依赖不是"内部错误"：以前 ImportError 冒到 dispatch 的兜底分支
        # ⇒ INTERNAL_ERROR（退 5）+ hint「加 --debug 重跑看堆栈」，而真正的
        # 修法是装包。退 4（后端不可用）+ 可复制的 pip 命令。
        raise CliError(
            "BACKEND_UNAVAILABLE",
            "matlabengine 未安装或不可导入：%s" % e,
            hint="pip install matlabengine"
                 "（需要本机已装 MATLAB 并有许可；包版本须与 MATLAB 发行版匹配，"
                 "如 R2023b 对应 matlabengine==23.2.*）",
            retry_safe=True,
        )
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
    # 先拿自己的 pid，再按**官方命名** MATLAB_<pid> 在共享清单里精确认领自己
    # 刚起的这一个。以前直接取 find_matlab() 的最后一个：两个进程并发起会话时
    # 可能认领到别人刚起的那个，于是把 pid / 端点 / holder 登记到错的会话名下。
    matlab_pid = None
    try:
        matlab_pid = int(eng.feval("feature", "getpid", nargout=1))
    except Exception:
        pass
    names = list(engmod.find_matlab())
    name = None
    if matlab_pid is not None and ("MATLAB_%d" % matlab_pid) in names:
        name = "MATLAB_%d" % matlab_pid
    elif names:
        name = names[-1]          # 拿不到 pid 时的旧兜底（官方命名不可用时）
    # **一次**把驱动目录与能力目录加进路径：附着方就不必每次 attach 都 addpath
    # （每次 attach 省 2 次 feval 往返 ⇒ 附着路径更快）
    for p in (DEFAULT_DRIVER_DIR, ctx.cap_dir):
        if p and os.path.isdir(p):
            try:
                eng.addpath(p)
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
    max_sessions = opts.get("max_sessions")
    if max_sessions is None:
        max_sessions = session_mod.DEFAULT_MAX_SESSIONS
    # 与 `ensure_session` 同一把启动锁 + 锁内双检：改前这里既不持锁也不复核
    # 上限，两个并发 `session start --detached` 都能先在锁外通过上限检查，
    # 于是各自拉起一个 holder（超出单用户许可上限），而且两边的 `before`
    # 快照都过期 ⇒ `wait_for_new_session` 可能把**对方的**会话认领成自己的，
    # 剩下那个 holder 变成无登记的孤儿，继续占着许可。
    lock = session_mod.SessionLock("__session_start__", timeout_sec=180)
    lock.acquire()
    try:
        session_mod.check_session_limit(max_sessions)
        before = set(i.get("session") for i in session_mod.list_registered())
        # 拉起 holder 的逻辑统一在 session.py（自动会话与手动启动共用同一份）
        proc = session_mod.spawn_holder(
            opts.get("alias") or "default", idle_timeout,
            exit_after_call=bool(opts.get("exit_after_call")))
        entry = session_mod.wait_for_new_session(before, proc, timeout_sec=180)
        entry["holder_pid"] = proc.pid
        entry["detached"] = True
        session_mod.upsert_entry(entry)
    finally:
        lock.release()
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
        # 不点名 ⇒ **只在登记表里挑**，绝不碰未登记的共享会话。
        # 旧实现取 find_matlab() 的最后一个：那是**全机**所有 shareEngine 过的
        # MATLAB，可能正是用户自己 Desktop 里开着、还有未保存工作的那一个——
        # 与 session.py 的纪律（"登记表只记录我们自己启动的会话，绝不碰用户
        # 自己开的 MATLAB Desktop"）相悖。多个登记项时取**最近使用**的那个。
        registered = session_mod.list_registered()
        if not registered:
            foreign = _shared_sessions()
            raise CliError(
                "SESSION_UNAVAILABLE",
                "没有可停止的共享会话" + (
                    "（机器上的 %d 个共享会话都不是本 CLI 起的，不碰）"
                    % len(foreign) if foreign else ""),
                hint=("本 CLI 只停自己登记的会话；别人的 MATLAB 请在它里面自行退出。"
                      "先跑 `matlab-cli session list` 看登记表" if foreign
                      else "先跑 `matlab-cli session start --detached` 起一个，"
                           "或 `matlab-cli session list` 看登记表"),
                detail={"registered": [], "shared_not_ours": foreign})
        entry = max(registered,
                    key=lambda it: float(it.get("last_used_at") or 0))
        name = entry.get("session")
    # 重新读一次登记项（拿到最新 holder_pid / 归属基线）；读不到就沿用上面
    # 已解析出的那一条 —— 改前这里连写两行，第二行把第一行的兜底覆盖掉了，
    # 于是登记表刚被别处改动时 entry 直接变 None（兜底形同虚设）。
    entry = _entry_of(name) or entry
    killed = []
    survivors = []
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
            # 杀之前核对镜像名：pid 可能已被系统回收给别的程序
            if session_mod.kill_pid(mp, expect_image="matlab"):
                killed.append(mp)
            else:
                survivors.append(mp)
    if entry:
        hp = entry.get("holder_pid")
        if hp and session_mod.pid_alive(hp):
            if session_mod.kill_pid(hp, expect_image=("python", "matlab")):
                killed.append(hp)
            else:
                survivors.append(hp)
    warnings = []
    if survivors:
        # 杀不掉却照常注销 ⇒ MATLAB/holder 还在跑、还占着单用户许可，而
        # `session list` 再也看不见它、check_session_limit 也不再计数。
        # 登记项**保留**，让人能重试。
        warnings.append({
            "code": "SESSION_KILL_FAILED",
            "message": "以下进程没能杀掉（镜像名不符 / 权限不足 / taskkill 失败）：%s；"
                       "登记项已保留，可重试 `matlab-cli session stop %s`"
                       % (", ".join(str(p) for p in survivors), name),
        })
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
    if entry and not survivors:
        session_mod.unregister(name)
    return ok_envelope(type_="session", provider="matlab-cli",
                       input_={"action": "stop", "session": name},
                       output={"session": name, "killed_pids": killed,
                               "surviving_pids": survivors,
                               "teardown": teardown},
                       warnings=warnings,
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
        results["engine_warm_median_ms"] = _upper_median(samples)
        results["engine_warm_min_ms"] = s[0]
        results["engine_warm_max_ms"] = s[-1]
        proto = []
        for _ in range(calls):
            a = time.perf_counter()
            ctx._backend.execute("run", "add_numbers", {"a": 1, "b": 2})
            proto.append(round((time.perf_counter() - a) * 1000, 3))
        results["protocol_warm_samples"] = proto
        sp = sorted(proto)
        results["protocol_warm_median_ms"] = _upper_median(proto)
        results["protocol_warm_min_ms"] = sp[0]
        results["protocol_warm_max_ms"] = sp[-1]

    results["batch_cold_start_median_sec"] = _upper_median(
        results["batch_cold_start_sec"])
    results["engine_cold_start_median_sec"] = _upper_median(
        results["engine_cold_start_sec"])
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


# ---------------------------------------------------------------- 结果落盘出口

#: `--out-format` 的取值域
OUT_FORMATS = ("envelope", "output", "value")


def _validate_out_sink(opts):
    """在**执行之前**校验落盘出口；返回要用的格式（None = 本次不落盘）。"""
    out_file = opts.get("out_file")
    fmt = opts.get("out_format")
    if not out_file:
        if fmt:
            raise CliError(
                "USAGE_BAD_ARGUMENT", "--out-format 需要配合 --out-file 使用",
                path="--out-format")
        return None
    if fmt in (None, ""):
        return "envelope"
    if fmt not in OUT_FORMATS:
        raise CliError(
            "USAGE_BAD_ARGUMENT",
            "--out-format 取值：%s" % "|".join(OUT_FORMATS),
            path="--out-format")
    return fmt


def _out_text(payload, fmt):
    """按 --out-format 取出要落盘的文本。"""
    if fmt == "envelope":
        return canonical_json(payload)
    output = payload.get("output") or {}
    if fmt == "output":
        return canonical_json(output)
    if "value" not in output:
        raise CliError(
            "USAGE_BAD_ARGUMENT",
            "--out-format value 只适用于有 output.value 的命令（run/script/exec），"
            "本次是 %s" % payload.get("type"),
            path="--out-format",
            hint="改用 --out-format output 或 envelope")
    return canonical_json(output["value"])


def _write_out_file(payload, out_file, fmt):
    """**原子**写：临时文件 + os.replace ⇒ 绝不在目标路径留下写了一半的文件。"""
    path = os.path.abspath(out_file)
    text = _out_text(payload, fmt)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise CliError(
            "OUTPUT_WRITE_FAILED",
            "--out-file 写不进去：%s（%s）" % (path, e),
            path="--out-file",
            detail={"out_file": path, "format": fmt, "error": str(e)})


def _apply_out_sink(payload, exit_code, opts, fmt):
    """把本次结果写进 --out-file；写不进去**绝不静默**。

    - 本次成功 ⇒ 转成失败信封（`OUTPUT_WRITE_FAILED`），但 `output` 原样保留
      ⇒ 结果不丢，调用方仍可从 stdout 拿到完整结果；
    - 本次已经失败 ⇒ 保留原错误（主失败不能被落盘问题盖掉），只把落盘失败
      记进 `warnings`。
    """
    if fmt is None:
        return payload, exit_code
    try:
        _write_out_file(payload, opts.get("out_file"), fmt)
    except CliError as e:
        if payload.get("ok"):
            failed = dict(payload)
            failed["ok"] = False
            failed["error"] = err_envelope(e)["error"]
            return failed, e.exit_code
        failed = dict(payload)
        failed["warnings"] = list(payload.get("warnings") or []) + [
            {"code": "OUTPUT_WRITE_FAILED", "message": e.message}]
        return failed, exit_code
    return payload, exit_code


# ---------------------------------------------------------------- 命令：job（异步长作业）

JOB_ACTIONS = ("submit", "status", "result", "cancel", "list", "purge")

#: 提交时**转给 worker** 的选项。job 自己的（wait / out-file）与渲染用的
#: （json / text / human / debug）都不转——worker 只需要跑一次 run。
_JOB_RUN_OPTIONS = (
    "backend", "timeout", "queue_timeout", "cap_dir", "registry", "matlab",
    "session", "cwd", "artifact_dir", "max_sessions", "idle_timeout", "alias",
    "args", "args_file", "expr", "expr_file", "set", "batch", "batch_file",
    "capture_workspace", "keep_workspace", "artifact_allow_outside",
    "auto_session", "no_auto_session",
)

#: job result 轮询间隔（秒）
_JOB_POLL_SEC = 0.2


def _job_provenance():
    return {"kind": "job-state", "provider": "matlab-cli",
            "evidence": [], "residual": None}


def cmd_job(ctx, positionals, opts):
    action = (positionals[0] if positionals else "").lower()
    if action not in JOB_ACTIONS:
        raise CliError(
            "USAGE_BAD_ARGUMENT",
            "job 子命令：submit|status|result|cancel|list|purge（收到：%s）"
            % (positionals[0] if positionals else "（空）"),
            path="<action>",
            hint="`job submit <fn> --args '<json>'` 提交；"
                 "`job status|result|cancel <id>` 跟进；`job list` 看全部")
    rest = positionals[1:]
    if action == "submit":
        return _job_submit(ctx, rest, opts)
    if action in ("list", "purge"):
        if rest:
            raise CliError(
                "USAGE_UNEXPECTED_ARGUMENT",
                "job %s 不接受作业 id：%s" % (action, rest[0]),
                hint="`job list` / `job purge` 作用于全部作业")
        return _job_list() if action == "list" else _job_purge()
    if not rest:
        raise CliError("USAGE_MISSING_ARGUMENT",
                       "用法：job %s <job-id>" % action, path="<job-id>")
    if action == "status":
        return _job_status(rest[0])
    if action == "result":
        return _job_result(rest[0], opts)
    return _job_cancel(rest[0])


def _job_submit(ctx, rest, opts):
    from . import jobs
    # 提交前就把"通道互斥 / 代码文件"判掉：别让作业跑起来才发现是用法错。
    _check_batch_conflicts(opts)
    code = _resolve_expr(opts)
    if code:
        if rest:
            raise CliError(
                "USAGE_UNEXPECTED_ARGUMENT",
                "--expr 模式不接受位置参数（函数名）：%s" % rest[0],
                hint="--expr 跑任意代码；要调函数请去掉 --expr")
        if opts.get("args") is not None or opts.get("args_file"):
            raise CliError(
                "USAGE_CONFLICTING_ARGUMENTS",
                "--expr 与 --args/--args-file 互斥",
                path="--expr",
                hint="表达式模式用 --set name=<json> 传工作区变量；"
                     "要按函数签名传参请去掉 --expr")
    elif not rest and opts.get("batch") is None and opts.get("batch_file") is None:
        raise CliError(
            "USAGE_MISSING_ARGUMENT",
            "用法：job submit <fn> --args '<json>'"
            "（或 --expr / --expr-file / --batch / --batch-file）")
    else:
        # 入参通道先体检（与 run 用**同一个**解析器 ⇒ 错误逐字一致）：
        # 提交一个注定失败的作业没有意义，白占一个 worker 与一条作业记录。
        if opts.get("batch") is not None or opts.get("batch_file") is not None:
            _load_batch(opts)
        else:
            _parse_run_args(opts)
    run_options = {k: opts[k] for k in _JOB_RUN_OPTIONS
                   if opts.get(k) is not None}
    if code:
        # 提交时就把代码读进来：worker 跑的是**提交那一刻**的文件内容，
        # 之后文件被改也不会让"提交的和跑的"对不上。
        run_options["expr"] = code
        run_options.pop("expr_file", None)
    jobs.ensure_capacity()
    pruned = jobs.prune()
    state = jobs.submit("run", rest, run_options)
    warnings = []
    if pruned:
        warnings.append({
            "code": "JOB_STORE_PRUNED",
            "message": "作业存储超过 %d 个，已清掉最老的已结束作业：%s"
                       % (jobs.MAX_STORED_JOBS, ", ".join(pruned))})
    return ok_envelope(
        type_="job-submit", provider="matlab-cli",
        input_={"action": "submit", "command": "run",
                "positionals": rest, "options": run_options},
        output={"job_id": state["job_id"], "state": state["state"],
                "pid": state.get("pid"),
                "submitted_at": state.get("submitted_at"),
                "max_active_jobs": jobs.max_active_jobs(),
                "next": "matlab-cli job status %s" % state["job_id"]},
        warnings=warnings, provenance=_job_provenance())


def _job_status(job_id):
    from . import jobs
    state = jobs.read_state(job_id)
    output = {
        "job_id": state.get("job_id"), "state": state.get("state"),
        "pid": state.get("pid"), "submitted_at": state.get("submitted_at"),
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "exit_code": state.get("exit_code"),
        "error_code": state.get("error_code"),
        "cancel_requested": bool(state.get("cancel_requested")),
        "has_result": jobs.has_result(job_id),
        "request": jobs.read_spec(job_id),
    }
    if state.get("state") in ("failed", "lost", "cancelled"):
        output["log_tail"] = jobs.worker_log_tail(job_id)
    return ok_envelope(type_="job-status", provider="matlab-cli",
                       input_={"action": "status", "job_id": job_id},
                       output=output, provenance=_job_provenance())


def _job_result(job_id, opts):
    from . import jobs
    wait = _as_float(opts.get("wait"), "--wait")
    if wait is not None and wait < 0:
        raise CliError(
            "USAGE_BAD_ARGUMENT", "--wait 不能是负数：%s" % wait, path="--wait",
            hint="省略或 0 = 不等（拿不到结果就失败）；正数 = 最多等这么多秒")
    deadline = None if not wait else time.monotonic() + wait
    while True:
        state = jobs.read_state(job_id)
        if state.get("state") in jobs.TERMINAL_STATES:
            break
        if deadline is None or time.monotonic() >= deadline:
            raise CliError(
                "JOB_RESULT_UNAVAILABLE",
                "作业 %s 还在跑（state=%s），结果还没产生"
                % (job_id, state.get("state")),
                path="<job-id>",
                detail={"job_id": job_id, "state": state.get("state"),
                        "pid": state.get("pid")},
                hint="先 `matlab-cli job status %s`，或加 `--wait <秒>` 等它结束"
                     % job_id)
        time.sleep(_JOB_POLL_SEC)
    data = jobs.read_result(job_id)
    envelope = data.get("envelope") if isinstance(data, dict) else None
    if not isinstance(envelope, dict):
        raise CliError(
            "JOB_RESULT_UNAVAILABLE",
            "作业 %s 没有结果可取（state=%s）" % (job_id, state.get("state")),
            path="<job-id>",
            detail={"job_id": job_id, "state": state.get("state"),
                    "log_tail": jobs.worker_log_tail(job_id)},
            hint="state=lost 说明 worker 进程没了却没留下结果（看 worker.log 排查）；"
                 "state=cancelled 说明作业被取消；两者都只能重新提交")
    # 原样回放这次调用的信封（顶层键冻结 ⇒ 作业信息只进 input / provenance）
    payload = dict(envelope)
    payload["input"] = dict(payload.get("input") or {}, job_id=job_id)
    prov = dict(payload.get("provenance") or {})
    prov.update(kind="job-result", job_id=job_id,
                job_state=state.get("state"),
                submitted_at=state.get("submitted_at"))
    payload["provenance"] = prov
    return payload


def _job_cancel(job_id):
    from . import jobs
    state, killed = jobs.cancel(job_id)
    warnings = []
    if killed is None:
        warnings.append({
            "code": "JOB_ALREADY_FINISHED",
            "message": "作业 %s 已经结束（state=%s），没有可取消的东西"
                       % (job_id, state.get("state"))})
    elif state.get("state") in jobs.ACTIVE_STATES:
        raise CliError(
            "JOB_CANCEL_FAILED",
            "作业 %s 的 worker 没能杀掉（pid=%s）" % (job_id, state.get("pid")),
            path="<job-id>",
            detail={"job_id": job_id, "pid": state.get("pid"),
                    "state": state.get("state")},
            hint="worker 的进程镜像核对不上或权限不足；确认 pid 后手动结束它")
    return ok_envelope(
        type_="job-cancel", provider="matlab-cli",
        input_={"action": "cancel", "job_id": job_id},
        output={"job_id": job_id, "state": state.get("state"),
                "pid": state.get("pid"),
                "finished_at": state.get("finished_at"),
                "exit_code": state.get("exit_code"),
                "error_code": state.get("error_code"),
                "worker_killed": killed},
        warnings=warnings, provenance=_job_provenance())


def _job_list():
    from . import jobs
    warnings = []
    items = []
    for state in jobs.list_states():
        if state.get("state") == "unreadable":
            warnings.append({
                "code": "JOB_STATE_UNREADABLE",
                "message": "%s：%s" % (state.get("job_id"),
                                       state.get("error_message"))})
        items.append({
            "job_id": state.get("job_id"), "state": state.get("state"),
            "pid": state.get("pid"),
            "submitted_at": state.get("submitted_at"),
            "started_at": state.get("started_at"),
            "finished_at": state.get("finished_at"),
            "exit_code": state.get("exit_code"),
            "error_code": state.get("error_code"),
            "cancel_requested": bool(state.get("cancel_requested")),
            "positionals": state.get("positionals") or [],
        })
    active = sum(1 for s in items if s["state"] in jobs.ACTIVE_STATES)
    return ok_envelope(
        type_="job-list", provider="matlab-cli", input_={"action": "list"},
        output={"jobs": items, "count": len(items), "active": active,
                "max_active_jobs": jobs.max_active_jobs(),
                "jobs_dir": jobs.jobs_root()},
        warnings=warnings, provenance=_job_provenance())


def _job_purge():
    from . import jobs
    removed, kept = jobs.purge()
    return ok_envelope(
        type_="job-purge", provider="matlab-cli", input_={"action": "purge"},
        output={"removed": removed, "removed_count": len(removed),
                "kept": kept, "kept_count": len(kept)},
        provenance=_job_provenance())


# ---------------------------------------------------------------- dispatch

_HANDLERS = {
    "list": cmd_list,
    "describe": cmd_describe,
    "run": cmd_run,
    "script": cmd_script,
    "doctor": cmd_doctor,
    "bench": cmd_bench,
    "job": cmd_job,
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
    "describe": 1,
    "run": 1,
    "script": 1,
    "session": 1,
    "job": 2,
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
    sink_fmt = None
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
        # 先判命令名与位置参数个数，再构造 Ctx（契约 §2.1 的判定优先级）：
        # Ctx 会先因 --cap-dir / --backend 不合法抛 USAGE_BAD_ARGUMENT，
        # 放在前面会让"未知命令"永远报不出来。
        handler = _HANDLERS.get(command)
        if handler is None:
            raise CliError(
                "USAGE_UNKNOWN_COMMAND",
                "未知命令：%s（可用：%s）" % (command, ", ".join(sorted(_HANDLERS))),
            )
        arity = _COMMAND_ARITY.get(command)
        if arity is not None:
            if command == "run" and (opts.get("expr") or opts.get("expr_file")):
                arity = 0
            if len(positionals) > arity:
                raise CliError(
                    "USAGE_UNEXPECTED_ARGUMENT",
                    "命令 %s 最多接受 %d 个位置参数，多出：%s"
                    % (command, arity, " ".join(positionals[arity:])),
                    hint="去掉多余的位置参数；跑 `matlab-cli --help` 看用法")
        # 落盘出口的取值校验：必须在"真的去跑"之前（用法错不许等执行完才报），
        # 但同样排在命令名之后（§2.1：未知命令优先于选项合法性）。
        sink_fmt = _validate_out_sink(opts)
        ctx = Ctx(opts)
        payload = handler(ctx, positionals, opts)
        exit_code = EXIT["OK"]
        if payload.get("type") == "batch":
            exit_code = max([int(item.get("exit_code", 0))
                             for item in payload.get("output", {}).get("results", [])]
                            or [0])
        elif not payload.get("ok"):
            # §2.2：退出码是 error.code 的函数——handler **不抛异常**却返回
            # ok=false 时（如 session restart 的一半失败）同样成立。以前这里
            # 对非 batch 命令恒返回 0 ⇒ stdout 说失败、退出码说成功。
            # error 缺失本身违反 §1（ok=false ⇒ error 非空）⇒ 按内部错误退 5。
            err = payload.get("error") or {}
            exit_code = (exit_code_for(err.get("code")) if err.get("code")
                         else EXIT["INTERNAL"])
        return _apply_out_sink(payload, exit_code, opts, sink_fmt)
    except CliError as e:
        return _apply_out_sink(err_envelope(e), e.exit_code, opts, sink_fmt)
    except Exception as e:  # pragma: no cover - 兜底
        err = CliError("INTERNAL_ERROR", "内部错误：%s" % e)
        if opts.get("debug"):
            import traceback
            traceback.print_exc(file=sys.stderr)
        return _apply_out_sink(err_envelope(err), EXIT["INTERNAL"], opts, sink_fmt)
    finally:
        if ctx is not None:
            ctx.close()


# matlab-cli

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/brand/icon-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/brand/icon.svg">
  <img alt="matlab-cli" src="docs/assets/brand/icon.svg" width="128" height="128">
</picture>

**Call MATLAB from the command line with a frozen contract: structured JSON on stdout, judgeable exit codes, and a fast path that attaches to a resident session.**

让 **Agent 与脚本** 以命令行方式可靠调用 MATLAB：能力可发现、结构化 JSON 输出、可判定退出码、**默认就快**。

[![npm version](https://img.shields.io/npm/v/matlab-cli.svg)](https://www.npmjs.com/package/matlab-cli)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

---

## 这是什么

一个命令行前端，把 MATLAB 变成**机器可调用**的能力：

- **能力可发现** —— `matlab-cli list` 把当前目录、已登记目录与随包示例里的 `.m` 函数、脚本、包函数、类方法列成一张清单，带签名、docstring、源码指纹与工具箱依赖。
- **结构化 JSON 输出** —— 所有命令、所有出口（CLI 与 MCP）都输出**同一个信封**：`ok` / `schema_version` / `type` / `provider` / `input` / `output` / `warnings` / `error` / `provenance`。机器通道恒为严格合法 JSON。
- **可判定退出码** —— 失败时一定带**稳定错误码 + 一句「你接下来该做什么」的 hint**，不只是一段人类文本。35 个错误码到 7 个退出码的映射是冻结的。
- **默认就快** —— 第一次调用自动拉起一个常驻 MATLAB 会话（幂等、并发安全），之后每次调用附着上去，**快路径中位 332.23 ms**（本机基线，见下文「性能」）。不必手动 `session start`。

完整契约见 [CONTRACT.md](./CONTRACT.md)，能力覆盖矩阵见 [COVERAGE.md](./COVERAGE.md)。

## 为什么做

脚本和 Agent 调 MATLAB 时，真正的麻烦不在「跑一段代码」，而在三件事：

1. **结果怎么稳定地拿回来** —— MATLAB 控制台输出跟随系统代码页，参数里的非 ASCII 字符会被命令行解析器吃掉。逐字节搬数据既脆又难维护。
2. **失败怎么判定** —— 「这次到底成功没有」如果只能靠读 stderr，调用方就得写一堆字符串匹配。
3. **每次调用都付冷启动税** —— MATLAB 启动一次十几秒，把它放在每次调用的路径上，批量任务就不可用了。

matlab-cli 把这三件事各收成一个机制：**UTF-8 文件通道**（数据不走控制台）、**冻结信封 + 退出码表**（失败可判定）、**常驻会话兼当请求服务端**（启动税只付一次）。

## 30 秒上手

### 前置条件

| 需求 | 说明 |
|---|---|
| Python >= 3.10 | 启动器会自己找（`MATLAB_CLI_PYTHON` → `python3` → `python` → `py -3`）；找不到会给出安装指引，**不会自动安装**。 |
| MATLAB + 许可 | 只有真正执行 MATLAB 代码才需要。装没装、有没有许可，`matlab-cli doctor` 一条命令问清楚。 |
| Python 依赖 `mcp` | 核心命令（doctor / list / run / script / session / bench / schema）**只用标准库**，不装也能跑。缺哪个，启动器会打印**逐条可复制的 pip 命令**；同样**不会自动安装**。只有 MCP 出口（`matlab-cli-mcp`）真的需要 `mcp`，那里缺包会直接失败。`jsonschema` 只是测试用的（`pip install 'matlab-cli[test]'`），运行时不需要。 |

### 安装

```bash
npm install -g matlab-cli
```

npm 包自带 Python 源码与随包数据目录（`schemas/`、`mfunctions/`），装完即用，不需要先 `pip install` 本项目。

### 试一下

```console
$ matlab-cli list --brief
[ok] capability-list
  add_numbers              (a, b)
  demo.demo_util           (a, b)
  demo_script              ()
  demo_thing               (v)
  greet                    (name)
  make_artifacts           (out_dir, name)
  stats_summary            (values)
  subtract_numbers         (a, b)
  sum_array                (values)
  types_demo               (kind)
  unicode_demo             (text)
  ...
```

调用一个能力：

```console
$ matlab-cli run add_numbers --args '{"a":2,"b":40}'
{
  "ok": true,
  "schema_version": "1.0",
  "type": "add_numbers",
  "provider": "matlab:<matlab 版本>",
  "input": {
    "a": 2,
    "b": 40
  },
  "output": {
    "value": 42,
    "console": "",
    "artifacts": [],
    "workspace": {},
    "workspace_cleared": null
  },
  "warnings": [],
  "error": null,
  "provenance": {
    "backend": "daemon",
    "mode": "attached",
    "transport": "daemon-socket",
    "duration_ms": 433.8,
    ...
  }
}
```

上面这段输出是真实运行录下来的（完整逐行 transcript 见 [docs/assets/brand/transcript.txt](./docs/assets/brand/transcript.txt)）。注意 `provider` 里的 `<matlab 版本>` 是占位写法：实际取值是本机 MATLAB 的版本串，README 不写死某台机器的版本。

环境自检（MATLAB 装没装、许可可用吗、后端能不能用，一条命令问清楚）：

```console
$ matlab-cli doctor --human
[ok] doctor
  matlab-exe             OK    <matlab 可执行文件路径>
  python                 OK    3.12.15 (<python 解释器路径>)
  windows-acp            OK    ACP=936（MATLAB 控制台输出按此代码页编码；本 CLI 的数据通道走 UTF-8 文件）
  engine-backend         OK    matlabengine 可导入
  shared-session         OK    已发现共享会话 <会话名>（run/script/doctor 会自动附着，不再新起 MATLAB）
  matlab-license         OK    license('test','MATLAB') = 1
  mode = attached
```

## 能力覆盖

覆盖度不靠穷举命令，靠**三个通用机制**：

| 机制 | 入口 | 覆盖了什么 |
|---|---|---|
| **通用执行入口** | `run --expr '<code>'` | 任意代码、任意函数、任意脚本 |
| **工作区读写** | `--set name=<json>` / `--capture-workspace` | 写变量、读回变量（含 class/size/value） |
| **能力面** | `doctor --surface` | 13 个能力域 + 工具箱与许可探测 |

类型桥覆盖 **30 条 JSON↔MATLAB 类型映射**，分三档：**supported**（15 条）/ **partial**（11 条）/ **unsupported**（4 条）。

- partial ⇒ **降级必留痕**（进 `warnings[]`），并写清哪部分不支持；
- unsupported ⇒ **显式报错并给码**（`OUTPUT_TYPE_UNSUPPORTED` / `INPUT_TYPE_UNSUPPORTED`），**绝不静默降级**。

完整的逐能力矩阵（含每条的入口、边界与证据出处）见 [COVERAGE.md](./COVERAGE.md)。

## 性能

以下数字取自 `tools/perf-baseline.json`（**本机基线 · 2026-12-01 21:28 安静窗口**），每个都有可复跑命令。

| 路径 | 中位 | p95 | n |
|---|---|---|---|
| **快路径**（附着常驻会话，默认） | **332.23 ms** | 370.31 ms | 20 |
| 冷路径（每次新起 MATLAB） | **15815.97 ms** | 16641.41 ms | 3 |
| 大数据 1e4（文件通道） | **311.99 ms** | 352.25 ms | 3 |
| 大数据 1e5（文件通道） | **455.36 ms** | 464.75 ms | 3 |
| 大数据 1e6（文件通道） | **1762.37 ms** | 1782.84 ms | 3 |

复跑命令（在仓库根目录执行）：

```bash
# 全量测量，产出与上面同口径的 JSON
python tools/measure-latency.py --json out.json

# 性能回归护栏：超标即非零退出（快路径中位 > 基线×1.2、冷路径 > ×1.3、大数据 > ×1.3 即红）
python tools/measure-latency.py --check

# 批量调用的加速比（N=10）
python tools/measure-batch.py --n 10
```

**护栏是硬门禁**：中位数超过基线倍数即判红，p95 是参考红线。基线文件在 `tools/perf-baseline.json`，机器、测量时间与假设都写在文件里。

> npm 包**不含** `tools/`（避免把本机路径带进公开包），所以装完 npm 包跑 `doctor` 会走「无基线数据」的优雅降级路径，**不会**承诺「装完就有性能基线」。基线数字以本仓库的 `tools/perf-baseline.json` 为准。

性能怎么来的、以及每一项的测量口径，见 [docs/PERFORMANCE.md](./docs/PERFORMANCE.md)。

## JSON 输出与退出码契约

所有命令、所有出口输出同一个信封：

```json
{
  "ok": true,
  "schema_version": "1.0",
  "type": "<能力 id 或命令类型>",
  "provider": "matlab:<matlab 版本>",
  "input": {},
  "output": {},
  "warnings": [],
  "error": null,
  "provenance": {}
}
```

退出码（**冻结**，与 `schemas/error-codes.json` 逐字一致）：

> 信封默认按 2 空格缩进；紧凑形态超过 256 KB 的大信封改为**单行紧凑 JSON**（同一份合法 JSON、同一个 schema，CLI 与 MCP 输出仍逐字相同）。

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | MATLAB 运行期错误 |
| 2 | 用法错误（含未知能力 id） |
| 3 | 输入非法（含类型不受支持） |
| 4 | 能力或后端不可用 |
| 5 | 内部错误 |
| 6 | 超时（含许可排队超时） |

机器可读的契约随时能导出：

```bash
matlab-cli schema --what envelope       # 信封 JSON Schema
matlab-cli schema --what errors         # 退出码 + 错误码字典
matlab-cli schema --what type-mapping   # JSON↔MATLAB 类型映射表（30 条）
```

### 错误码表（35 个）

```
| 错误码 | 退出码 | 含义 |
|---|---|---|
| ARTIFACT_MISSING | 1 | 能力声明的 artifact 文件不存在 |
| ARTIFACT_OUTSIDE_ROOT | 1 | artifact 路径越出允许的根目录 |
| BACKEND_UNAVAILABLE | 4 | 执行后端不可用 |
| CAPABILITY_DEPENDENCY_MISSING | 4 | 能力依赖缺失 |
| CAPABILITY_SIGNATURE_UNPARSABLE | 4 | 无法解析 .m 函数签名 |
| CAPABILITY_UNAVAILABLE | 4 | 能力已声明但当前不可用 |
| INPUT_EMPTY | 3 | 输入为空（没有读到内容） |
| INPUT_INVALID_JSON | 3 | 输入不是合法 JSON |
| INPUT_INVALID_VALUE | 3 | 字段值非法 |
| INPUT_MISSING_FIELD | 3 | 缺少必填字段 |
| INPUT_NOT_OBJECT | 3 | 输入必须是 JSON 对象 |
| INPUT_SCHEMA_VIOLATION | 3 | 输入不符合 schema |
| INPUT_TOO_LARGE | 3 | 入参超过大小上限 |
| INPUT_TYPE_UNSUPPORTED | 3 | 输入类型不在 JSON↔MATLAB 映射表的支持范围内 |
| INTERNAL_ERROR | 5 | 内部错误 |
| JOB_CANCEL_FAILED | 4 | 作业没能取消 |
| JOB_LIMIT_EXCEEDED | 4 | 在跑的作业数超过上限 |
| JOB_NOT_FOUND | 3 | 没有这个作业 |
| JOB_RESULT_UNAVAILABLE | 4 | 作业结果还拿不到 |
| OUTPUT_TOO_LARGE | 4 | 回包超过大小上限 |
| OUTPUT_TYPE_UNSUPPORTED | 4 | 输出类型不在 JSON↔MATLAB 映射表的支持范围内 |
| OUTPUT_WRITE_FAILED | 4 | `--out-file` 结果落盘失败 |
| RUNTIME_ERROR | 1 | MATLAB 运行期错误 |
| SESSION_LIMIT_EXCEEDED | 4 | 会话数超过上限 |
| SESSION_QUEUE_TIMEOUT | 6 | 等待共享会话的许可排队超时 |
| SESSION_UNAVAILABLE | 4 | 共享会话不可用 |
| TIMEOUT | 6 | 执行超时 |
| USAGE_BAD_ARGUMENT | 2 | 参数值格式错误 |
| USAGE_CONFLICTING_ARGUMENTS | 2 | 参数互斥冲突 |
| USAGE_MISSING_ARGUMENT | 2 | 缺少必需参数 |
| USAGE_NO_COMMAND | 2 | 未指定命令 |
| USAGE_UNEXPECTED_ARGUMENT | 2 | 多余的位置参数 |
| USAGE_UNKNOWN_CAPABILITY | 2 | 未知能力 id |
| USAGE_UNKNOWN_COMMAND | 2 | 未知命令 |
| USAGE_UNKNOWN_OPTION | 2 | 未知选项 |
```

## 命令面

| 命令 | 用途 |
|---|---|
| `doctor` | 环境自检：MATLAB 路径/版本/许可/冷启动耗时/后端可用性/会话状态；`--surface` 另报 13 个能力域 |
| `list` | 能力发现：列出可调用的 `.m` 函数与脚本（含签名、docstring、源码指纹、工具箱依赖）；`--filter` 过滤、`--limit`/`--offset` 分页 |
| `describe` | 单个能力的完整说明：`describe <id>`（签名/参数类型/输出/docstring/来源/sha256 + 可直接复制的调用骨架） |
| `run` | 调用能力：`run <fn> --args '<json>'`；`--batch`/`--batch-file` 批量；`--expr`/`--expr-file` 跑任意代码；`--set` 写工作区 |
| `script` | 运行 `.m` 脚本：`script <file.m> [--capture-workspace]` |
| `job` | 异步长作业：`submit <fn> --args '<json>'` 立刻返回作业 id，之后 `status｜result｜cancel｜list｜purge` |
| `session` | 常驻共享会话：`list｜start｜stop｜restart｜gc｜status` |
| `bench` | 实测冷启动 vs 热调用延迟 |
| `schema` | 导出机器可读契约：`schema [--what envelope｜errors｜type-mapping｜all]` |

常用选项：`--backend`（`auto｜engine｜batch｜runmat｜fake`）、`--timeout`、`--queue-timeout`、`--cap-dir`、`--matlab`、`--keep-workspace`、`--idle-timeout`、`--strict`、`--human`（人读输出，`--text` 是别名）。

### 结果落盘与大代码量输入

```bash
# 长代码走文件，避免 shell 引号地狱（与 --expr 互斥）
matlab-cli run --expr-file ./analysis.m

# 只查一个能力怎么调，不必拉全量 list
matlab-cli describe add_numbers

# 能力太多时先过滤再分页（output.total=过滤后的总数，output.count=本页条数）
matlab-cli list --filter signal --limit 20 --offset 40

# 把结果原子写盘：envelope（默认）/ output / value 三种粒度
matlab-cli run add_numbers --args '{"a":1,"b":2}' --out-file ./result.json --out-format value
```

`--out-file` 写不进去**绝不静默**：成功调用降级成 `OUTPUT_WRITE_FAILED`（退出码 4）但 `output` 仍是完整结果；本来就失败的调用保留原错误码，只在 `warnings` 里追加 `OUTPUT_WRITE_FAILED`（与错误码同名，同一件事不出现第二种拼法）。

### 长作业（异步 job）

`run --timeout` 是软超时——MATLAB 侧照样跑完，长任务只能被 CLI 进程陪着阻塞。`job` 把「提交」和「取结果」拆成两次调用：

```bash
# 提交：参数面与 run 相同，立刻返回 output.job_id
matlab-cli job submit fit_model --args-file ./big_args.json

# 跟进：状态 / 取结果（--wait 最多等这么多秒）/ 取消 / 列表 / 清理已结束的
matlab-cli job status <id>
matlab-cli job result <id> --wait 600
matlab-cli job cancel <id>
matlab-cli job list
matlab-cli job purge
```

- 执行体是脱离终端的 worker 进程，走的是**同一条** `run` 实现：`job result` 回放那次调用的原信封（`ok`/`error`/退出码与同步调用一致，作业信息只进 `input.job_id` 与 `provenance`）。
- 状态机 `starting → running → succeeded｜failed｜cancelled｜lost`；worker 没了却没留结果就是 `lost`，**不会永远停在 running**。
- 还在跑时 `job result` 报 `JOB_RESULT_UNAVAILABLE`（退出码 4），**不会编一个空结果**。
- `job cancel` 先核对进程镜像再杀（pid 被复用时宁可漏杀也不误杀），杀不掉是 `JOB_CANCEL_FAILED`。
- 在跑作业数有上限（`<状态目录>/config.json` 的 `max_active_jobs`，默认 8），超限即 `JOB_LIMIT_EXCEEDED`。
- 用法错与入参体检在**提交前**就判掉（不留下注定失败的作业）；`--expr-file` 的代码在提交那一刻读入，之后改文件不影响已提交的作业。

## Agent 与脚本用法

### 三条铁律

1. **直接调就行** —— `matlab-cli run <fn> --args '<json>'` **不需要先起会话**：没有会话时会自动拉起一个常驻会话（幂等、并发安全）。
2. **只看 `ok` 和 `error.code`** —— 退出码是 `error.code` 的函数（见 `schemas/error-codes.json`），别自己另编一套判定。
3. **失败一定带 code + hint** —— 没见过 `error.code` 的失败就是本工具的 bug，请报。

### 判定流程

```
ok == true   -> 读 output.value
ok == false  -> 读 error.code（稳定码）+ error.hint（下一步动作）
warnings[] 非空 -> 有降级/部分支持发生过，别忽略
```

### 批量调用

```bash
matlab-cli run --batch '[{"name":"add_numbers","args":{"a":1,"b":2}},{"name":"add_numbers","args":{"a":3,"b":4}}]'
```

一次提交多项，输出仍是单个信封：`output.results` 逐项隔离失败，`output.summary` 给出 `total/succeeded/failed`，整体退出码取各项最大值。

### MCP 出口（stdio）

命令面一一对应暴露为 MCP 工具：`matlab_doctor` / `matlab_list` / `matlab_run` / `matlab_script` / `matlab_session` / `matlab_bench` / `matlab_schema`。

```bash
matlab-cli-mcp     # npm 包提供；或 python -m matlab_cli.mcp_server
```

返回值两段文本：第一段是**与 CLI stdout 逐字相同**的信封 JSON，第二段是 `{ok, exit_code, verdict}`。CLI 与 MCP 的判定结论必然一致。

更细的用法见 [docs/AGENT-USAGE.md](./docs/AGENT-USAGE.md)。

## 常见问题与故障排查

| 现象 | 原因 | 怎么办 |
|---|---|---|
| 启动器报「没有找到可用的 Python」 | 本机没有 Python，或不在 PATH 上 | 按提示装 Python >= 3.10；已装的话用 `MATLAB_CLI_PYTHON` 指向它 |
| 启动器提示「部分 Python 依赖缺失」 | 缺 `mcp` | 核心命令不受影响；只有 MCP 出口需要它，按提示执行 pip 命令即可（`jsonschema` 只在跑测试时用） |
| 状态目录（登记表 / 锁 / 日志）在哪 | 默认按平台惯例：`%LOCALAPPDATA%\matlab-cli`（Windows）、`~/.local/state/matlab-cli`（Linux）、`~/Library/Application Support/matlab-cli`（macOS） | 想放别处就设 `MATLAB_CLI_HOME=<目录>` |
| `run` 传了很大的入参后 stdout 特别大 | 信封会回显入参（`input` 与 `provenance.arguments` 各一份），且不计入回包上限 | 看到 `LARGE_INPUT_ECHO` 告警属正常；调用方按需只读 `output`，或让能力把大结果写文件走 artifacts |
| `run` 报 `USAGE_UNKNOWN_CAPABILITY`（退 2） | 能力 id 不对 | 先跑 `matlab-cli list --brief` 看有哪些 id |
| `--args` 报 `INPUT_INVALID_JSON`（退 3） | JSON 写法有问题 | 用**单引号**包住整段 JSON；Windows PowerShell 5.1 会剥掉内层双引号，改用 `--args-file <path>` |
| 每次调用都慢十几秒 | 冷路径：每次新起 MATLAB | 先 `matlab-cli session start --detached`；或直接调（会自动拉起常驻会话） |
| 报 `SESSION_QUEUE_TIMEOUT`（退 6） | 单用户许可同时只允许一个调用占用会话 | 错开并发，或调大 `--queue-timeout`，或换独立进程后端 |
| 改了 `.m` 后行为没变 | 常驻会话缓存着旧的函数定义 | `matlab-cli session restart`（后台重起，命令立即返回） |
| 报 `OUTPUT_TYPE_UNSUPPORTED`（退 4） | 返回值类型没法 JSON 化 | 让能力改返回可 JSON 化的类型；查 `matlab-cli schema --what type-mapping` |
| 报 `CAPABILITY_DEPENDENCY_MISSING`（退 4） | 缺工具箱或许可不可用 | `matlab-cli doctor --surface` 看缺哪个，hint 里会点名 |
| 装完 npm 包 `doctor` 说「无基线数据」 | npm 包不含 `tools/`（避免带本机路径） | 正常降级，不影响使用；基线数字见仓库的 `tools/perf-baseline.json` |

## 贡献指南

欢迎提 issue 和 PR。

- **契约是冻结的**：信封键、退出码语义、错误码改名都属于破坏性变更，必须同时升 `schema_version` 与包版本。详见 [CONTRACT.md](./CONTRACT.md) 的变更约定。
- **版本号三处必须相等**：`package.json`、`matlab_cli/__init__.py`、`pyproject.toml`。改完跑 `python tools/check-version.py` 确认（不一致会退 1）。
- **本地跑测试**：

  ```bash
  # 契约级（不启动 MATLAB，秒级）
  python -m unittest discover -s test -t .

  # 真 MATLAB（会真起 MATLAB）
  MATLAB_CLI_REAL_TESTS=1 python -m unittest test.test_real_matlab -v
  ```

- **改了性能相关的代码**：跑 `python tools/measure-latency.py --check`，超标会被门禁判红。
- **提交前自查**：新增的能力声明要有出处（测试名或文档章节）；性能数字要写清测量口径与复跑命令。

## 路线图

- 更多执行后端与更好的会话复用策略（详见 [docs/PERFORMANCE.md](./docs/PERFORMANCE.md) 的讨论）。
- 契约层的更多类型映射覆盖。
- 持续收紧「能力发现 → 调用 → 判定」这条链路的可观测性。

## 致谢

- 感谢所有提 issue、报 bug、补测试、做 review 的贡献者。
- 图标与演示动效为本项目原创资产（见 [docs/assets/brand/](./docs/assets/brand/)），不含任何第三方商标图形或品牌色。
- 本项目是独立的命令行前端，与 MATLAB 产品的所有者无隶属、背书或赞助关系；详细声明见 [NOTICE](./NOTICE)。

## 许可证

[Apache License 2.0](./LICENSE)。版权行见 LICENSE 末尾，版权与商标声明见 [NOTICE](./NOTICE)。

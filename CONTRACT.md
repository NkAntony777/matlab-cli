# CONTRACT —— matlab-cli v1 契约（冻结）

> 本文件是**契约的事实源**。机器可读版本在 [schemas/](./schemas/)，
> 由 `tools/gen-schemas.py` 从 Python 源码生成，二者由测试强制逐字一致。
>
> 契约版本：**1.0**（信封 `schema_version` = "1.0"）
> 破坏性变更（信封键增删、退出码语义变更、错误码改名）必须同时升契约版本。

**四张表**：

1. [`1 信封表](#1-信封表输出契约)
2. [`2 退出码表](#2-退出码表)
3. [`3 错误码表](#3-错误码表)
4. [`4 JSON↔MATLAB 类型映射表](#4-jsonmatlab-类型映射表)

外加 [`5 命令面 ↔ MCP 工具对照表](#5-命令面--mcp-工具对照表) 与
[`6 三入口一致性纪律](#6-三入口一致性纪律)。

---

## 0. 与同期 CLI 项目的约定关系

本 CLI 的退出码语义与同期 CLI 项目的错误码表
**逐字对齐**；错误码凡语义相同者**沿用同期 CLI 项目的码名**。

| 既有约定 | 本 CLI | 对齐情况 |
|---|---|---|
| 退出码 0/2/3/4/5 | 0/2/3/4/5 **+1（运行错）+6（超时）** | 语义**逐字一致**；新增码位**不重号** |
| 成功信封 `{ok, schema_version, type, provider, input, output, warnings, provenance}` | 同 8 键 **+ `error: null`** | **超集**（旧读者不受影响） |
| 失败信封 `{ok:false, error:{code,message,path,hint}}` | 同 4 键 **+ 其余键零值 + `error.detail`** | **超集** |
| 错误码表是唯一事实源 | `matlab_cli/errors.py` | 同职责划分 |
| 失败也输出 JSON | 同 | 一致 |
| 默认不打印堆栈，`--debug` 才写 stderr | 同 | 一致 |
| 全 CLI 只有一个错误出口 | `core.dispatch` | 一致 |

**为什么超时是 6 而不是 4**：同期 CLI 约定的 4 已被"能力/后端不可用"占用。
同一个 4 若同时表示"不可用"与"超时"，Agent 会把两种**处置方式完全不同**
的情况（"重试/换后端" vs "放弃"）误判成同一种。因此超时另立 6。

---

## 1. 信封表（输出契约）

**所有**命令、所有出口（CLI / MCP / 库）的输出都是同一个信封，
成功与失败共用同一组键。键顺序固定 ⇒ 可逐字比对。

| # | 键 | 类型 | 必现 | 说明 |
|---|---|---|---|---|
| 1 | `ok` | boolean | 是 | true=成功；false=失败（此时 `error` 非空） |
| 2 | `schema_version` | string | 是 | 契约版本，当前 `"1.0"`，形如 `^[0-9]+\.[0-9]+$` |
| 3 | `type` | string | 是 | 命令类型或能力 id；失败时为 `"error"` |
| 4 | `provider` | string | 是 | `matlab:<version>`（执行类）或 `matlab-cli`（自省类） |
| 5 | `input` | object | 是 | 本次调用的入参回显 |
| 6 | `output` | object | 是 | 结果数据；失败时为 `{}` |
| 7 | `warnings` | array | 是 | `[{code, message}]`；降级/忽略/部分支持都留痕 |
| 8 | `error` | object | null | 是 | 失败详情；成功时恒为 `null` |
| 9 | `provenance` | object | 是 | 溯源（MATLAB 版本/后端/模式/耗时/源码 sha256） |

### 1.1 `error` 的字段

| 键 | 类型 | 说明 |
|---|---|---|
| `code` | string | **稳定错误码**，见 `3；失败路径**必须**有 |
| `message` | string | 人读消息：哪里错了、错成什么样 |
| `path` | string | null | 出错位置（参数名 / 文件路径 / 选项名） |
| `hint` | string | null | 下一步动作 |
| `detail` | object | null | 结构化补充（如 `exceptions`：MATLAB 异常标识符与调用栈） |

### 1.2 `output` 里各命令的形状

| `type` | `output` 的键 |
|---|---|
| `capability-list` | `capabilities[]`、`count`、`total`（过滤后、分页前）、`cap_dir`、`cap_dirs`、`registry`、`signature_unparsable[]` |
| `capability-describe` | `id`、`capability`、`paths[]`、`call`（`cli` / `mcp` / `note`）；签名解析不出时**不返回**本信封，直接 `CAPABILITY_SIGNATURE_UNPARSABLE`（与 `run` 逐字一致） |
| `<能力 id>`（run） | `value`、`console`、`artifacts[]`、`workspace`、`workspace_cleared`、`nargout`；多返回值时另带 values 数组（见 §1.5） |
| `exec` | 同 run（`value`、`console`、`artifacts[]`、`workspace`、`workspace_cleared`） |
| `batch` | `results[]`、`summary`（`total` / `succeeded` / `failed`）；每项复用完整信封字段并加 `index` / `code` / `exit_code` |
| `script` | `value`、`console`、`artifacts[]`、`workspace`、`workspace_cleared` |
| `doctor` | `checks[]`、`matlab`、`mode`、`sessions[]`、`attach_sec`、`cold_samples[]`、`healthy`、`failed_checks[]`、`resources`、`performance`、`surface`（`--surface` 时才有内容）、`backend_resolved` |
| `session-list` / `session` / `session-status` / `session-gc` | 见 `5 各命令说明；`session`（stop）另带 `killed_pids[]` / `surviving_pids[]`（杀不掉的进程如实列出，登记项保留） |
| `job-submit` | `job_id`、`state`、`pid`、`submitted_at`、`max_active_jobs`、`next` |
| `job-status` | 作业状态机字段（`job_id` / `state` / `pid` / 时间戳 / `exit_code` / `error_code`）；终态失败时另带 `log_tail` |
| `job-cancel` | `job_id`、`state`、`pid`、`finished_at`、`exit_code`、`error_code`、`worker_killed` |
| `job-list` | `jobs[]`、`count`、`active`、`max_active_jobs`、`jobs_dir` |
| `job-purge` | `removed[]`、`removed_count`、`kept[]`、`kept_count`（删不掉的作业如实进 `kept`） |
| `bench` | 冷启动/热调用样本与中位数 |
| `schema` | `envelope`、`errors`、`type_mapping`（按 `--what` 选） |

### 1.3 `artifacts[]`（产物契约）

能力函数在**返回值**里声明产物，CLI 负责补齐校验信息：

    {
      "role": "data",              // 规范 role：figure|data|log|report|other
      "path": "D:\...\out.txt",  // 绝对路径（相对路径按 --artifact-dir 解析）
      "sha256": "…",               // 文件内容 sha256（CLI 计算）
      "bytes": 123                 // 文件字节数
    }

- 声明了但文件不存在 → `ARTIFACT_MISSING`（退出码 1），**不静默**。
- **多返回值**（§1.5）：**每个**返回值的 `artifacts` 都会被收集（不只第 1 个）；
  同 `(role, path)` 只留一份，合并后按 `(role, path)` 排序。
- **路径边界**：解析后的路径必须落在 `--artifact-dir` / 本次工作目录 / 能力目录 / 系统临时目录之内（按 realpath 比对，符号链接指向根外同样算越界）。越界 → `ARTIFACT_OUTSIDE_ROOT`（退出码 1），**不静默跳过、不哈希**；确实要读根外文件时显式加 `--artifact-allow-outside`。
- role 不在规范集合 → `warnings[]` 里给 `ARTIFACT_ROLE_UNKNOWN`，role 原样保留。
- 判定时只取 `(role, sha256)` 构成"role+sha256 集"（见 `6）。

### 1.4 `mode`（执行模式，必须如实标注）

| mode | 含义 |
|---|---|
| `attached` | 附着到共享会话（**不是**新起的 MATLAB） |
| `engine-self-started` | 自起引擎（本次进程自己起了一份 MATLAB） |
| `one-shot-batch` | 一次性 batch（每次付一次冷启动税） |
| `degraded-batch` | **会话/引擎不可用，已降级到 batch** |
| `one-shot-runmat` | RunMat 运行时的一次性执行（`--backend runmat`） |
| `fake-backend` | 假后端（契约级测试，**不启动 MATLAB**） |
| `batch-cold-start-benchmark` | doctor 的冷启动基准模式 |

`doctor.output.mode` 与 `provenance.mode` 都如实标注；**降级时同时给
warning `SESSION_DEGRADED_TO_BATCH`**——绝不假装自己附着在会话上。

### 1.5 多返回值（`output.nargout` / `output.values`）

run 按**能力声明的返回值个数**（discovery 的 `outputs`）驱动 MATLAB 的 `nargout`：

| 声明的 `outputs` | `output.nargout` | `output.value` | `output.values` |
|---|---|---|---|
| 0 个（`function f(a)`） | `0` | `null` | `[]` |
| 1 个 | `1` | 第 1 个返回值 | **不带**（与 `value` 重复，带上只会把大回包体积翻倍） |
| N 个（N>1） | `N` | 第 1 个返回值 | 长度 N 的数组，**逐个**按 §4 编码 |
| 含 `varargout` | `1` | 第 1 个返回值 | 不带；同时给 warning `VARARGOUT_NARGOUT_ASSUMED`（个数无法静态确定，**绝不假装拿全了**） |

纪律：

- **绝不静默丢返回值**：任一返回值无法编码 → 整体失败，`OUTPUT_TYPE_UNSUPPORTED`
  （退出码 4），`error.detail.output_index` **点名是第几个**。
- 驱动会把实际取的个数回显进 `output.nargout`；请求 ≠ 1 而回显对不上
  （常驻会话里的驱动还是旧版，只会返回第 1 个）⇒ 显式 `BACKEND_UNAVAILABLE`，
  **不把"只拿到一部分"当成成功交出去**。
- 修复前驱动写死 `out = feval(...)`（永远 `nargout=1`）：零输出函数**必然**报
  `MATLAB:TooManyOutputs`，多输出函数的第 2..N 个返回值**静默消失**且 `ok=true`。

### 1.6 输出编码

- **机器通道**（管道 / 文件重定向 / MCP stdio）：恒为 **UTF-8**，行尾 **LF**。
- **交互式终端**：沿用系统代码页（中文 Windows 上人读得舒服）。
- MATLAB ↔ Python 的**数据通道恒为 UTF-8 文件**（`mc_read_utf8` / `mc_write_utf8`），
  **不经控制台**（中文 Windows 的 ACP=936，控制台会毁掉非 ASCII）。
- **缩进与大信封**：信封默认按 2 空格缩进打印；紧凑形态超过 **256 KB**
  （`envelope.PRETTY_LIMIT_CHARS`）的信封改为**单行紧凑 JSON**（2026-12 审核：
  缩进走纯 Python 编码器，1e6 个数值 450 ms vs 紧凑 176 ms，体积还大 1.4 倍，
  而 1e6 行缩进没有人读）。两种形态都是同一份合法 JSON、同一个 schema；
  CLI stdout 与 MCP `content[0].text` 仍逐字相同。

### 1.7 信封合法性与顶层兜底

- **信封恒为严格合法 JSON**：唯一序列化口径是 `envelope.canonical_json`
  （`json.dumps(..., allow_nan=False)`）⇒ 信封的**任何位置**（含 `error.detail`）
  都**不得**出现裸 `NaN` / `Infinity` token——jsonschema / JS / jq 都能解析；
  Python 默认解析器容忍 NaN，拿它验证**不算数**。
- **任何异常都必须产出信封**（`cli.py` 顶层兜底）：
  - `CliError` ⇒ 按**已登记**的错误码给退出码（§3）；
  - 其它异常 ⇒ 退 5 + `INTERNAL_ERROR`（`--debug` 时堆栈才写 stderr）。
  绝不出现 **stdout 为空**或**裸 traceback**；退出码 1 只属于 MATLAB
  运行期错误，解析/序列化阶段的崩溃**绝不配**占用它。
- MCP 出口同口径：`content[0].text` 与 CLI stdout 逐字相同（§5）。

### 1.8 重放安全（`error.detail.outcome` / `replayed`）

自动降级与自愈重试**只在请求确定尚未送达能力时**允许。唯一事实源是
`CliError.retry_safe`（默认 `false`）：

| 失败点 | `retry_safe` | 说明 |
|---|---|---|
| 端点缺失、连接被拒（daemon 客户端连接阶段） | `true` | 请求一个字节都没发出去 |
| `matlab.engine` 不可导入、引擎握手失败 | `true` | 能力函数一次都没跑过 |
| 找不到 `matlab.exe` / `runmat.exe` | `true` | 连进程都没起 |
| 调用前的**工作区预清**失败 | `true` | 预清只 `clear` 变量，无副作用；能力尚未执行 |
| **发送后**的断连 / 超时 / 响应读不出 | `false` | MATLAB 可能已跑完 ⇒ 结果不确定 |
| MATLAB 调用中途报错（含 `Unknown exception`） | `false` | 同上 |
| 常驻会话服务端回报的错误 | 透传服务端标注 | 服务端知道请求有没有进 MATLAB |

`retry_safe=false` 时**绝不换后端再跑一遍**（否则文件写入等副作用翻倍，且第一次
那个不确定的结果被掩盖），直接失败并显式标注：

- `error.hint` 追加「结果不确定：请求可能已送达 MATLAB，未自动重放；确认副作用
  状态后再由调用方显式重试」；
- `error.detail.outcome = "uncertain"`、`error.detail.replayed = false`
  （`error.detail` 是自由对象，加键属 MINOR）。

修复前降级链只看错误码：daemon 发送后断连会被当成「后端不可用」换 engine 再跑一遍。
批量路径的同款纪律见 §8.2。

---

## 2. 退出码表

**冻结**。与同期 CLI 项目逐字对齐，另立 1 与 6。

| 码 | 名称 | 含义 | 触发 | 与既有约定的关系 |
|---|---|---|---|---|
| **0** | OK | 成功 | — | 同 |
| **1** | RUNTIME | MATLAB 运行期错误 | MATLAB 抛错、产物缺失 | **新增**（同期 CLI 项目把运行错并进 5） |
| **2** | USAGE | 用法错误 | 未知命令/选项、缺参数、参数值格式错、**未知能力 id** | 同 |
| **3** | INPUT | 输入非法 | JSON 非法、不是对象、缺必填字段、**类型不受支持** | 同 |
| **4** | CAPABILITY | 能力或后端不可用 | 能力已声明但不可用、签名解析不出、后端不可用、**输出类型不受支持**、会话数超限 | 同 |
| **5** | INTERNAL | 内部错误 | 注册表/目录损坏、未登记的错误码 | 同 |
| **6** | TIMEOUT | 超时 | 执行超时、**许可排队超时** | **新增**（既有 4 已被"不可用"占用） |

### 2.1 判定优先级

    未知命令/选项        → 2
    未知能力 id          → 2   （USAGE_UNKNOWN_CAPABILITY，与既有约定逐字一致）
    能力已声明但不可用    → 4   （CAPABILITY_UNAVAILABLE / SIGNATURE_UNPARSABLE）
    输入不合法           → 3
    MATLAB 跑起来但报错   → 1
    超时                 → 6

> ⚠️ 注意这条**与 spike 的旧行为不同**：spike 把"未知能力 id"判成 4。
> v1 按同期 CLI 项目的既有规范改为 **2**（"未知类型"属用法错误）。
> 这是一次**有意的、对齐既有仓语义**的修正。

### 2.2 退出码 ↔ 错误码是函数关系

    exit_code = 0                      if ok == true
    exit_code = ERR_CODES[error.code].exit   otherwise

所以**任何**出口（CLI 退出码、MCP 的 `exit_code` 字段）都由同一张表推导，
不可能对不上。

---

## 3. 错误码表

**冻结**。每个码 = 稳定 code + 退出码 + 摘要 + 修复建议。
**所有失败路径都必须给 code**，绝不允许只给人类文本。
机器可读版本：[schemas/error-codes.json](./schemas/error-codes.json)。

### 3.1 退出码 2 —— 用法错误

| code | 摘要 | hint | 沿用既有约定 |
|---|---|---|---|
| `USAGE_NO_COMMAND` | 未指定命令 | 运行 `matlab-cli --help` 看命令面 | ✅ |
| `USAGE_UNKNOWN_COMMAND` | 未知命令 | 运行 `matlab-cli --help` 看可用命令 | ✅ |
| `USAGE_UNKNOWN_CAPABILITY` | 未知能力 id | 先跑 `matlab-cli list --json` 看已登记能力 | ✅ |
| `USAGE_UNKNOWN_OPTION` | 未知选项 | 运行 `matlab-cli --help` 看全局选项 | ✅ |
| `USAGE_MISSING_ARGUMENT` | 缺少必需参数 | 按 `--help` 的用法补齐参数 | ✅ |
| `USAGE_CONFLICTING_ARGUMENTS` | 参数互斥冲突 | 去掉其中一个冲突参数 | ✅ |
| `USAGE_BAD_ARGUMENT` | 参数值格式错误 | 按 `--help` 修正该选项的取值格式 | ✅ |
| `USAGE_UNEXPECTED_ARGUMENT` | 多余的位置参数 | 去掉多余的位置参数 | ✅（骨架层扩展码） |

### 3.2 退出码 3 —— 输入非法

| code | 摘要 | hint | 沿用既有约定 |
|---|---|---|---|
| `INPUT_INVALID_JSON` | 输入不是合法 JSON | 检查引号、逗号与转义 | ✅ |
| `INPUT_NOT_OBJECT` | 输入必须是 JSON 对象 | `--args` 的顶层必须是 `{...}` | 本 CLI 专有 |
| `INPUT_SCHEMA_VIOLATION` | 输入不符合 schema | 对照 `matlab-cli schema` 与能力声明校验 | ✅ |
| `INPUT_MISSING_FIELD` | 缺少必填字段 | 按函数签名补齐该参数 | ✅ |
| `INPUT_INVALID_VALUE` | 字段值非法 | 按 `error.path` 指出的位置修正取值 | ✅ |
| `INPUT_EMPTY` | 输入为空 | 确认输入源里有内容 | ✅（骨架层扩展码） |
| `INPUT_TYPE_UNSUPPORTED` | 输入类型不在映射表支持范围内 | 查 `matlab-cli schema --what type-mapping` | 本 CLI 专有 |
| `INPUT_TOO_LARGE` | 入参超过大小上限（默认 64 MB） | 分块传，或调大配置里的 `max_arg_bytes` | 本 CLI 专有 |
| `JOB_NOT_FOUND` | 没有这个作业 | 作业 id 由 `matlab-cli job submit` 返回；跑 `matlab-cli job list` 看已提交的作业 | 本 CLI 专有 |

> **语义注记（v1.5/v1.6，P0-2/P0-5 修复，不新立错误码）**：
> `INPUT_INVALID_VALUE` 与 `INPUT_INVALID_JSON` 同时覆盖三类输入病态，
> 全部退 3 且带 `error.path`：
> ① JSON 嵌套超过 **64 层**上限（§9.4；修复前 65–990 层"成功"、
> 5000 层退 5，现统一退 3）；
> ② 非有限值——NaN/±Infinity 字面量（`INPUT_INVALID_JSON`，解析期即拒）
> 与 `1e999` 溢出型 inf（`INPUT_INVALID_VALUE`，迭代式体检拦下）；
> ③ `--set` 通道的同类问题（同一 parse 路径）。
> 深度超限/非有限值**没有为此新立码**——§3 的码集合是冻结的，
> 复用已登记码是契约收口方的决定。
>
> **触发点注记（v1.6，P1-4：不新立、也不移除码）**：§3 里有四个码曾
> **永远发不出**（字典里躺着，代码里没有发射点）。本轮给它们补了真实触发
> 路径（错误码集合本身**未变**，仍冻结）：
> `INPUT_EMPTY` = 入参源为空（`--args ''` / 空的 `--args-file`）；
> `USAGE_NO_COMMAND` = 裸调用没给命令（显式 `--help` 仍退 0 打帮助）；
> `USAGE_UNEXPECTED_ARGUMENT` = 位置参数个数超出该命令上限
> （如 `run fn extra`、`session stop foo`——后者改前会静默停掉错的会话）；
> `USAGE_CONFLICTING_ARGUMENTS` = 互斥选项同现
> （`--args` 与 `--args-file`、`--expr` 与 `--args`/`--args-file`）。
> 由 `test/test_p1_diagnostics_honesty.py` 逐条锁定。

### 3.3 退出码 4 —— 能力或后端不可用

| code | 摘要 | hint | 沿用既有约定 |
|---|---|---|---|
| `CAPABILITY_UNAVAILABLE` | 能力已声明但当前不可用 | 跑 `matlab-cli doctor` 看环境 | ✅ |
| `CAPABILITY_DEPENDENCY_MISSING` | 能力依赖缺失 | 安装缺失的工具箱或依赖后重试 | ✅ |
| `CAPABILITY_SIGNATURE_UNPARSABLE` | 无法解析 .m 函数签名 | 改成一行式函数头，或用注册表声明签名 | 本 CLI 专有 |
| `OUTPUT_TYPE_UNSUPPORTED` | 输出类型不在映射表支持范围内 | 查类型映射表 | 本 CLI 专有 |
| `OUTPUT_WRITE_FAILED` | `--out-file` 结果落盘失败 | 确认目标目录存在且可写、磁盘没满；信封 `output` 仍是完整结果 | 本 CLI 专有 |
| `OUTPUT_TOO_LARGE` | 回包超过大小上限（默认 16 MB，P1-8） | 让能力写文件走 artifacts 契约，或在能力里自己把结果分块、只回传子集（本 CLI 没有回包分页原语）；或调大配置里的 `max_response_bytes`（见 `9.8） | 本 CLI 专有 |
| `BACKEND_UNAVAILABLE` | 执行后端不可用 | 跑 `doctor`；可 `--backend batch` | 本 CLI 专有 |
| `SESSION_UNAVAILABLE` | 共享会话不可用 | `session list` / `session start --detached` | 本 CLI 专有 |
| `SESSION_LIMIT_EXCEEDED` | 会话数超过上限 | 先 `session stop` 掉闲置会话 | 本 CLI 专有 |
| `JOB_LIMIT_EXCEEDED` | 在跑的作业数超过上限 | 先 `job cancel <id>` 或等它们跑完；上限见 `<状态目录>/config.json` 的 `max_active_jobs`（默认 8） | 本 CLI 专有 |
| `JOB_RESULT_UNAVAILABLE` | 作业结果还拿不到 | 还在跑就 `job status <id>` 或 `--wait <秒>`；`lost`/`cancelled` 说明结果根本不存在，看 `worker.log` 后重新提交 | 本 CLI 专有 |
| `JOB_CANCEL_FAILED` | 作业没能取消 | worker 杀不掉（镜像名核对不上/权限不足）；确认 `output.pid` 后手动结束它 | 本 CLI 专有 |

### 3.4 退出码 1 / 5 / 6

| code | 退出 | 摘要 | 沿用既有约定 |
|---|---|---|---|
| `RUNTIME_ERROR` | 1 | MATLAB 运行期错误 | 本 CLI 专有 |
| `ARTIFACT_MISSING` | 1 | 能力声明的 artifact 文件不存在 | 本 CLI 专有 |
| `ARTIFACT_OUTSIDE_ROOT` | 1 | artifact 路径越出允许的根目录 | 本 CLI 专有 |
| `INTERNAL_ERROR` | 5 | 内部错误 | ✅ |
| `TIMEOUT` | 6 | 执行超时 | 本 CLI 专有 |
| `SESSION_QUEUE_TIMEOUT` | 6 | 等待共享会话的许可排队超时 | 本 CLI 专有 |

---

## 4. JSON↔MATLAB 类型映射表

**冻结**。机器可读版本：[schemas/type-mapping.json](./schemas/type-mapping.json)。

支持级别只有三档：

- **supported** —— 完全支持，双向无损。
- **partial** —— 部分支持：**降级必然留痕**（MATLAB 侧产出 diagnostics，
  CLI 侧变成 `warnings[]`），绝不静默。
- **unsupported** —— 不支持：**显式报错并给 code**
  （入参 `INPUT_TYPE_UNSUPPORTED` / 出参 `OUTPUT_TYPE_UNSUPPORTED`），绝不静默降级。

下表**逐行**对应机器可读事实源 [`schemas/type-mapping.json`](./schemas/type-mapping.json)
的 `types[]`（类型名 = `matlab`，形态 = `scope`，JSON 形态 = `json`，
方向 = `direction`，支持级别 = `support`，code = `error_code`）。
类型名里的 `|` 在本表用**空格**书写（`int8 int16 …`），事实源里是 `|` 分隔——
测试按**类型集合**比对，两边等价。
**任何一边改动而另一边没跟上，`test/test_contract_audit.py` 会直接失败**
（v1.4 之前这里与事实源矛盾过：table/categorical/sparse 被写成 unsupported）。

| MATLAB 类型 | 形态 | JSON 形态 | 方向 | 支持级别 | 不支持时的 code |
|---|---|---|---|---|---|
| `double` | 标量(scalar) | `number` | in+out | supported | — |
| `double` | 向量(vector) | `array<number>` | in+out | supported | — |
| `double` | 矩阵(matrix) | `array<array<number>>` | in+out | supported | — |
| `double` | N 维(nd) | `array<array<array<number>>>` | in+out | **partial** | — |
| `double` | NaN/Inf(nonfinite) | `null` | out | **partial** | — |
| `single` | 任意(any) | `number` | in+out | supported | — |
| `int8 int16 int32 uint8 uint16 uint32` | 任意(any) | `number` | in+out | supported | — |
| `int64 uint64` | 任意(any) | `number` | in+out | **partial** | — |
| `logical` | 标量(scalar) | `boolean` | in+out | supported | — |
| `logical` | 数组(array) | `array<boolean>` | in+out | supported | — |
| `char` | 标量(scalar) | `string` | in+out | supported | — |
| `char` | 矩阵(matrix) | `string` | out | **partial** | — |
| `string` | 标量(scalar) | `string` | in+out | supported | — |
| `string` | 数组(array) | `array<string>` | in+out | **partial** | — |
| `cell` | 数组(array) | `array` | in+out | supported | — |
| `cellstr` | 数组(array) | `array<string>` | in+out | supported | — |
| `struct` | 标量(scalar) | `object` | in+out | supported | — |
| `struct` | 数组(array) | `array<object>` | in+out | supported | — |
| `struct` | 嵌套(nested) | `object` | in+out | supported | — |
| `table` | 任意(any) | `object{columns, column_types, row_count, kind}` | out | **partial** | — |
| `timetable` | 任意(any) | `object{columns, column_types, row_count, time}` | out | **partial** | — |
| `categorical` | 任意(any) | `object{values, categories}` | out | **partial** | — |
| `datetime` | 任意(any) | `string(ISO8601)` | out | **partial** | — |
| `duration` | 任意(any) | `string` | out | **partial** | — |
| `sparse` | 任意(any) | `object{format, rows, cols, nnz, i, j, v}` | out | **partial** | — |
| `complex` | 任意(any) | `object{real, imag}` | out | **partial** | — |
| `function_handle` | 任意(any) | — | out | **unsupported** | `OUTPUT_TYPE_UNSUPPORTED` |
| `classdef` | 任意(any) | — | out | **unsupported** | `OUTPUT_TYPE_UNSUPPORTED` |
| `gpuArray` | 任意(any) | — | out | **unsupported** | `OUTPUT_TYPE_UNSUPPORTED` |
| `null` | 任意(any) | — | in | **unsupported** | `INPUT_TYPE_UNSUPPORTED` |

> **partial 的含义**：能编码，但**必然留痕**（MATLAB 侧产出 diagnostics ⇒ CLI 侧变成 `warnings[]`）；
> 同一个类型里遇到真正编不了的值（自定义 class 列等）才报 `OUTPUT_TYPE_UNSUPPORTED`。
>
> **symbolic** 没有单独一行：它与 `classdef` 同属"对象类"，走同一条拒绝分支
> ⇒ `OUTPUT_TYPE_UNSUPPORTED`（与 `classdef` 行同口径）。

### 4.1 约定细节

- **一维数值数组 → 1×N 行向量**（与 `jsondecode` 同向）；二维 → M×N 矩阵。
- **数值声明接受形状规整的数组/矩阵/nd**（P0-1 修复）：double/single/
  各整型声明接受标量/向量/矩阵/nd，与上表 `double` 四行
  （scalar/vector/matrix/nd 均 supported）逐字对齐；
  `--args` 与 `--args-file` 两条通道同口径。
- **`logical` / `char` / `string` 声明同样接受规整数组**（2026-12 审核）：
  `logical` 接受布尔标量与 `array<boolean>`（映射表 `logical/array` 行
  in+out supported）；`char`/`string` 类声明接受字符串标量与 `array<string>`
  （`string/array` 行 in+out partial）。改前这两类只认标量、数组一律退 3
  `INPUT_SCHEMA_VIOLATION`，与映射表矛盾。混合类型（如 `[true, 1]`）、
  不规整嵌套、空数组仍拒，hint 点名原因。
- **只能作为出参的类型不能声明为入参**（2026-12 审核）：映射表里只有
  `out` 行的类型（`table` / `timetable` / `categorical` / `datetime` /
  `duration` / `sparse` / `complex`）声明成参数类型时，Python 侧直接退 3
  `INPUT_TYPE_UNSUPPORTED`（detail 带 `direction: "out"`）——JSON 入参变不成
  这些对象，进了 MATLAB 也只会被参数校验打回，在调用 MATLAB 之前判死
  省掉一次冷启动（§5"不起 MATLAB 就能判死"）。
- **同构对象数组是合法入参**（2026-12 审核）：`[{"x":1},{"x":2}]` 这种
  "记录列表"经 `jsondecode` 成为 1×N struct 数组，与映射表 `struct/array`
  行（in+out supported）一致，原样交付给能力函数。改前 MATLAB 侧解码器
  对字段值也要求"结构体必须是标量"，把它当运行期错误拒掉（退 1）。
  顶层 `--args` 仍必须是标量对象（每个字段一个形参）。
- **空数组与不规整数组显式拒绝**（`INPUT_SCHEMA_VIOLATION`，退 3，
  带具体 hint）：空 `[]` 的语义在"空 double"与"空 cell"之间**不唯一**，
  JSON 形态断不出 MATLAB 该建哪个 ⇒ **宁缺勿滥**，显式拒绝
  （要传空值请在能力函数内部构造）；ragged（每层长度不一）与
  深浅不一的嵌套建不出矩形数值数组，同样拒绝。
  字符串/结构体/布尔/混合 cell 仍拒，**不放宽成"什么都接受"**。
- **空数组 `[]` 的统一口径**（P1-3，R2026b 实测，分两层）：
  **Python 校验层**：① `[]` **只在 cell 声明**（以及无声明直通）下合法；
  ② 数值/逻辑/字符串/结构体声明下 `[]` **显式拒绝**（`INPUT_SCHEMA_VIOLATION`，
  退 3）——调用方意图在"空 double / 空 cell"之间不唯一，这些声明要求无歧义
  实参，宁缺勿滥。
  **MATLAB 交付层**（同一 `jsondecode`，daemon-socket 与 engine 文件两通道
  逐字一致）：③ 能力用 **arguments 块**声明 `x cell` 时，MATLAB 参数校验把
  `[]` 转成 **0×0 cell**（实测 `iscell=true`）——调用方意图被兑现；
  ④ 仅注册表声明 / 无声明时交付 **0×0 double**（`jsondecode` 事实）；
  ⑤ 空 cell（`{}`）**无法从 JSON 直接构造**，出参方向 `{}` 与 `[]` 都编码为
  `[]` ⇒ 空数组**不往返**。
  建议：要空 cell 的能力用 arguments 块声明 cell（自动转换），或在函数内部
  `{}` 自建。裁定函数：`types.empty_array_ruling(declared)`（测试锁定，
  含改坏自检）。
- **datetime 编码为 ISO 8601**（格式串 `'yyyy-MM-dd''T''HH:mm:ss'`；
  MATLAB 记号 **MM=月、mm=分钟、ss=秒**）。编码期间 MATLAB 发出
  **任何 warning**、产出**空串**、或**回读校验不一致** ⇒ 显式
  `mc:unsupported` → `OUTPUT_TYPE_UNSUPPORTED`（退 4），
  **不静默降级**（历史 bug：月/分记号用反时 MATLAB 只发 warning，
  错值静默出境、调用照常退 0）。
- **字段名必须是合法 MATLAB 标识符**，否则 `INPUT_INVALID_VALUE`。
- **结构体数组字段并集**：MATLAB 语义下结构体数组的字段集**天然一致**——
  给数组里某个元素加字段，会给所有元素补上该字段并置空值。因此正常 MATLAB
  输出路径看到的就是字段并集；`STRUCT_ARRAY_FIELD_MISMATCH` 分支仅为防御
  异常/非标准表示，**正常路径不触发**，并集补空值本身不记该警告。
  JSON 入参侧的异构对象数组目前经 `jsondecode` 会形成 cell，并不会制造
  字段不齐的 MATLAB 结构体数组。
- **超过 2^53 的 JSON 整数入参显式拒绝**（P1-5，退 3
  `INPUT_INVALID_VALUE`，带 path 与 hint）：`--args` / `--args-file` / `--set`
  三条通道同口径。理由：MATLAB double 只能精确表示 ±2^53 内的整数，
  大整数经 JSON number 传入会**静默丢精度**——要么显式报错，要么如实标注，
  不许两者都没有。出参侧按 int64/uint64 原值与 flintmax(2^53) 比较；
  超出只记 `INT64_PRECISION` 诊断，调用仍成功（不是入参的退 3）。
  该诊断进 `warnings[]`。
- **降级诊断码**（进 `warnings[]`）：
  `COMPLEX_AS_OBJECT`、`NON_FINITE_AS_NULL`、`CHAR_MATRIX_FLATTENED`、
  `STRING_ARRAY_MISSING`、`INT64_PRECISION`、`STRUCT_ARRAY_FIELD_MISMATCH`
  （防御性，正常路径不触发）、`DATETIME_AS_STRING`、`DURATION_AS_STRING`。

### 4.2 类型从哪里来

入参类型校验用**声明类型**：

1. MATLAB 的 `arguments` 块（官方声明类型的地方，解析得到）；
2. 能力注册表 `capabilities.json` 的 `params` 字段（可覆盖 1）；
3. 都没有 → 只做 JSON 值层面的检查（null 判死）。

出参类型由 MATLAB 侧 `mc_encode.m` 按上表判定，不支持的类型**显式报错**。

---

## 5. 命令面 ↔ MCP 工具对照表

**一一对应，不多不少**（由 `test_mcp_consistency.py` 强制）。

| CLI 命令 | MCP 工具（stdio） | 位置参数 | 选项参数 |
|---|---|---|---|
| `matlab-cli doctor` | `matlab_doctor` | — | `repeat`、`backend`、`cap_dir`、`registry`、`matlab`、`session`、`timeout`、`queue_timeout`、`surface`、`strict`、`out_file`、`out_format` |
| `matlab-cli list` | `matlab_list` | — | `cap_dir`、`registry`、`brief`、`strict`、`filter`、`limit`、`offset`、`out_file`、`out_format` |
| `matlab-cli describe` | `matlab_describe` | `id` | `cap_dir`、`registry`、`out_file`、`out_format` |
| `matlab-cli run` | `matlab_run` | `fn` | `args`、`expr`、`expr_file`、`set`、`capture_workspace`、`keep_workspace`、`artifact_allow_outside`、`batch`、`batch_file`、`backend`、`cap_dir`、`registry`、`matlab`、`session`、`timeout`、`queue_timeout`、`cwd`、`artifact_dir`、`out_file`、`out_format` |
| `matlab-cli script` | `matlab_script` | `path` | `capture_workspace`、`keep_workspace`、`artifact_allow_outside`、`backend`、`cap_dir`、`registry`、`matlab`、`session`、`timeout`、`queue_timeout`、`cwd`、`out_file`、`out_format` |
| `matlab-cli session` | `matlab_session` | `action` | `name`、`alias`、`detached`、`hold`、`max_sessions`、`idle_timeout`、`backend`、`matlab`、`out_file`、`out_format` |
| `matlab-cli bench` | `matlab_bench` | — | `calls`、`repeat`、`backend`、`cap_dir`、`matlab`、`timeout`、`out_file`、`out_format` |
| `matlab-cli job` | `matlab_job` | `action`、`fn`（submit 用）、`id`（status/result/cancel 用） | `args`、`expr`、`expr_file`、`set`、`capture_workspace`、`keep_workspace`、`artifact_allow_outside`、`batch`、`batch_file`、`backend`、`cap_dir`、`registry`、`matlab`、`session`、`timeout`、`queue_timeout`、`cwd`、`artifact_dir`、`wait`、`out_file`、`out_format` |
| `matlab-cli schema` | `matlab_schema` | — | `what`（envelope｜errors｜type-mapping｜all）、`out_file`、`out_format` |

> `set` 是**可重复**选项（`--set a=1 --set b=2`），MCP 侧对应数组参数。
>
> `run <fn>` 的 `--args` 可省略，等价于显式 `--args '{}'`；需要参数的
> 函数缺参仍按签名报 `INPUT_MISSING_FIELD`（退 3，带 path 与 hint）。
> `--expr` 与显式 `--args` / `--args-file` 的互斥判定不变。
> `--expr-file`（长代码走文件；Windows 命令行只有 32K）与 `--expr` 互斥，
> 同时给即 `USAGE_CONFLICTING_ARGUMENTS`（退 2）；它同样进下面的批量互斥集。
> `--batch` / `--batch-file` 与 `--expr` / `--expr-file` / `--args` / `--args-file`
> 任一项同时出现均为 `USAGE_CONFLICTING_ARGUMENTS`（退 2，带 hint）；
> MCP 的 `batch` / `batch_file` 同口径。
>
> `list` 的 `--filter` 按 id/relpath 子串过滤（大小写不敏感），`--limit` / `--offset`
> 分页：`output.total` 是**过滤后、分页前**的条数，`output.count` 只是这一页的条数
> （调用方据此判断还有没有下一页）；负数或非整数一律 `USAGE_BAD_ARGUMENT`（退 2）。
>
> `describe <id>` 给出单个能力的完整条目（与 `list` 条目同形）+ 可直接照抄的调用
> 模板 `output.call`；id 不存在时 `USAGE_UNKNOWN_CAPABILITY`（退 2），
> `error.detail.candidates` 给出相近 id。
>
> **结果落盘出口**（`--out-file` / `--out-format`，**所有命令**通用）：
> `--out-file <path>` 把本次结果**原子**写进文件（临时文件 + `os.replace`，
> 绝不会在目标路径留下写了一半的文件），stdout 照常输出；
> `--out-format` 取 `envelope`（默认，整封信封）｜`output`｜`value`。
> 落盘失败**绝不静默**：本次调用成功时转成失败信封
> （`OUTPUT_WRITE_FAILED`，退 4）但 `output` **原样保留**（结果不丢，
> 调用方仍可从 stdout 取全量结果）；本次本来就失败时保留原错误，
> 只把落盘失败记进 `warnings`（码同为 `OUTPUT_WRITE_FAILED`；主失败不能被
> 落盘问题盖掉）。
> `--out-format` 不带 `--out-file` 是 `USAGE_BAD_ARGUMENT`（退 2），
> 取值非法同理——两者都在**执行之前**判定。
>
> **异步长作业**（`job`）：`job submit <fn> --args '<json>'`（参数面与 `run` 相同）
> 立刻返回 `output.job_id`，真正的执行在脱离终端的 worker 进程里跑
> `core.dispatch("run", …)`——**与同步调用同一条实现**，所以
> `job result <id>` 回放的是那次调用的**原信封**（`ok` / `error` / 退出码与同步
> 调用一致；作业信息只进 `input.job_id` 与 `provenance`，顶层键冻结不变）。
> 状态机：`starting` → `running` → `succeeded`｜`failed`｜`cancelled`｜`lost`；
> 读路径按 pid 存活**对账**，worker 没了却没留结果 ⇒ `lost`（绝不永远 `running`）。
> 还在跑时 `job result` 是 `JOB_RESULT_UNAVAILABLE`（退 4），`--wait <秒>` 可等它结束。
> `job cancel` 先核对进程镜像再杀（pid 复用时宁可漏杀也不误杀），杀不掉是
> `JOB_CANCEL_FAILED`（退 4）；已经结束则给 `JOB_ALREADY_FINISHED` 警告。
> 在跑作业数有上限（`<状态目录>/config.json` 的 `max_active_jobs`，默认 8），
> 超限即 `JOB_LIMIT_EXCEEDED`（退 4）；存储超过 200 个时提交会清掉最老的
> **已结束**作业并给 `JOB_STORE_PRUNED` 警告。`job purge` 只清已结束的作业。
> 提交前就把通道互斥（`--expr` 与 `--args`/`--batch` 等）、`--expr-file` 与
> 入参体检（`--args`/`--args-file`/`--batch`/`--batch-file` 走与 `run` 同一个
> 解析器，错误逐字一致）判掉——不留下"提交了却注定失败"的作业；
> 且 `--expr-file` 的代码在**提交那一刻**读入——之后文件被改也不影响已提交的作业
> （`--args-file`/`--batch-file` 由 worker 在**执行时**读取，提交后别就地改它）。
>
> ⚠️ 本表的**参数面**（不只是工具名）由 `test/test_mcp_params.py` **逐项强制**：
> ① CONTRACT 本表 ＝ ② MCP 工具的 `input_schema` 属性集 ＝ ③ CLI 认识的选项，
> 三者必须**逐字一致**（多一个少一个都失败）；另有测试锁住"参数真的透传到 dispatch"。
> （v1.2 之前只锁了工具名，参数面漏了三组——这正是独立复核揪出来的问题。）
>
> `doctor` 的 `ok` **恒为 true**：有 FAIL 项时体检报告照常给全（诊断信息不能因为
> 有病灶就不给），总结论看机器可读的 `output.healthy` 与 `output.failed_checks[]`。
> `--strict`（MCP：`strict=true`）才把 FAIL 升级成可判定的失败：
> `BACKEND_UNAVAILABLE`（退 4），`error.detail.failed_checks` 列出失败项。

MCP 返回值是**两段文本**：

1. `content[0].text` = **与 CLI stdout 逐字相同**的信封 JSON
   （CLI 多一个行尾 LF，MCP 不带）；
2. `content[1].text` = `{ok, exit_code, verdict}` 的 JSON。

---

## 6. 三入口一致性纪律

同一次语义调用走 **CLI / MCP / 库**，下面这个"判定结论"必须**逐字一致**：

    {
      "ok": bool,
      "exit_code": int,
      "error_code": string|null,
      "error_message": string|null,
      "artifacts": [ {"role": str, "sha256": str} ],   // role+sha256 集
      "exceptions": [ {"identifier": str, "message": str} ]
    }

- **刻意不含** `duration_ms` / `call_started_at` 这类随调用变化的字段——
  否则同一次语义调用在 CLI 与 MCP 里必然不等。
- 三入口共用 `matlab_cli/core.py::dispatch` —— 这是纪律能成立的根本原因。
- 交叉一致性测试见 `test/test_mcp_consistency.py`：
  进程内（服务器对象）与**真实 stdio 协议**（官方 client）两层都验。

---

## 7. 变更规则

| 变更 | 是否破坏契约 | 要求 |
|---|---|---|
| 新增命令 / 新增选项 | 否 | 补 `5 对照表 + 测试 |
| 新增错误码 | 否 | 补 `3 + `schemas/error-codes.json`（自动生成） |
| 信封增删键、退出码语义变更、错误码改名 | **是** | 升 `schema_version` 与包版本；更新本文件 |

本文件与 `schemas/*.json` 的同步由 `python tools/gen-schemas.py --check`
与 `test/test_contract.py` 强制，改了源码忘了重生成会**直接测试失败**。
---

## 8. 已知差异（与既有项目的逐条对照）

> **本项目不依赖任何其它项目**（无共享库、无跨项目 import；
> `pyproject.toml` 的运行时依赖只有 `mcp`；`jsonschema` 仅测试用，落在
> `test` extra 里）。
> 一致性靠**对齐**实现，不靠共享代码。
> 下列差异**如实记录**；是否要动既有项目由用户决定（本项目**不**去改别人的仓）。

### 8.1 错误码构成

| 类别 | 数量 | 码 |
|---|---|---|
| **沿用既有约定**（逐字同名同义） | **16** | `USAGE_NO_COMMAND`、`USAGE_UNKNOWN_COMMAND`、`USAGE_UNKNOWN_CAPABILITY`、`USAGE_UNKNOWN_OPTION`、`USAGE_MISSING_ARGUMENT`、`USAGE_CONFLICTING_ARGUMENTS`、`USAGE_BAD_ARGUMENT`、`USAGE_UNEXPECTED_ARGUMENT`、`INPUT_INVALID_JSON`、`INPUT_SCHEMA_VIOLATION`、`INPUT_MISSING_FIELD`、`INPUT_INVALID_VALUE`、`INPUT_EMPTY`、`CAPABILITY_UNAVAILABLE`、`CAPABILITY_DEPENDENCY_MISSING`、`INTERNAL_ERROR` |
| **本项目专有**（MATLAB/会话/类型域） | **19** | `INPUT_NOT_OBJECT`、`INPUT_TYPE_UNSUPPORTED`、`INPUT_TOO_LARGE`、`JOB_NOT_FOUND`、`OUTPUT_TOO_LARGE`、`OUTPUT_TYPE_UNSUPPORTED`、`OUTPUT_WRITE_FAILED`、`CAPABILITY_SIGNATURE_UNPARSABLE`、`BACKEND_UNAVAILABLE`、`SESSION_UNAVAILABLE`、`SESSION_LIMIT_EXCEEDED`、`SESSION_QUEUE_TIMEOUT`、`JOB_LIMIT_EXCEEDED`、`JOB_RESULT_UNAVAILABLE`、`JOB_CANCEL_FAILED`、`RUNTIME_ERROR`、`ARTIFACT_MISSING`、`ARTIFACT_OUTSIDE_ROOT`、`TIMEOUT` |

机器可读：`schemas/error-codes.json` 的 `inherited_from_reference` 字段逐条标注。

### 8.2 逐条差异

| # | 主题 | 同期 CLI 项目 | matlab-cli v1 | 性质 |
|---|---|---|---|---|
| D1 | **未知能力 id 的退出码** | **2**（`USAGE_UNKNOWN_CAPABILITY`） | **2**（同名同码） | ✅ **已对齐**。注：spike 旧行为是 4，v1 已按同期 CLI 规范**修正为 2** |
| D2 | 成功信封键数 | 8 键（无 `error`） | 9 键（多 `error: null`） | **超集**，旧读者不受影响 |
| D3 | 失败信封键数 | 4 键（`ok` + `error`） | 9 键（其余键取零值） | **超集** |
| D4 | `error` 子字段 | `code/message/path/hint` | 同 + `detail` | **超集** |
| D5 | 退出码 1（运行期错误） | 无（运行错并进 5） | **1** | **新增码位**，语义独立，不与既有码重号 |
| D6 | 退出码 6（超时） | 无 | **6** | **新增码位**（既有 4 已被"不可用"占用，重号会让 Agent 误判处置方式） |
| D7 | 退出码 4 的边界 | 仅"能力已声明但不可用" | 能力不可用 ＋ **后端不可用** ＋ **会话不可用/超限** ＋ **输出类型不受支持** | **语义扩展**（不冲突：4 仍是"不可用/做不了"这一族） |
| D8 | 能力自省字段 | `id/title/group/provider/available` 等 | `id/kind/file/relpath/signature/signature_error/docstring/sha256/bytes/toolboxes/params/params_declared/outputs`（**不含** `constructor`/`package`/`class` 标记——构造器的 id 就是类名；完整规则见 COVERAGE.md §1.1） | **领域不同**（MATLAB 的 .m 签名与源码指纹 vs 同期 CLI 项目的盘式能力），不构成冲突 |
| D9 | 能力清单的生成方式 | 注册表（`capabilities/*.json`） | **扫 .m 目录** ＋ 可选注册表补充 | 领域差异 |
| D10 | 类型映射 | 无此概念 | 冻结的 JSON↔MATLAB 映射表（三档支持级别） | 本项目专有 |
| D11 | MCP 出口 | 无 | 9 个工具与 CLI 一一对应（**参数面也逐项对应**，由 `test/test_mcp_params.py` 强制） | 本项目专有 |

## 9. 通用机制（覆盖 MATLAB 全部能力的落点）

覆盖度靠**三个通用机制**拿到，**不是**靠穷举命令（新增能力应当尽量不新增顶层命令）。

| 机制 | CLI | MCP | 覆盖了什么 |
|---|---|---|---|
| **通用执行入口** | `run --expr '<code>'` | `matlab_run(expr=...)` | 任意代码 / 任意函数 / 任意脚本 |
| **工作区读写** | `--set name=<json>`（写）、`--capture-workspace`（读） | 同名参数 | 脚本变量、eval 变量、变量类型（**默认每次调用开始清空基础工作区**，`--keep-workspace` 可保留，见 §9.7）。**函数的多返回值不走这里**——由 `output.values` 直接给出，见 §1.5 |
| **能力面** | `doctor --surface` | `matlab_doctor(surface=true)` | 按能力域报告支持状态 + 工具箱/许可探测 |

### 9.1 `exec` 类型的信封

`run --expr` 的 `type` 是 `"exec"`，`output` 多一个 `workspace`：

    "output": {
      "value": <最后一条表达式的值>,
      "console": "<控制台输出>",
      "workspace": { "x": {"class": "double", "size": "[1 1]", "value": 42} },
      "artifacts": [],
      "workspace_cleared": true|false|null
    }

- `value` ＝ **最后一条表达式**的值（MATLAB 的 `ans`）：
  `run --expr '6*7'` ⇒ `value` 是 `42`（同一个值也能在 `workspace.ans.value` 看到）。
  代码以分号结尾、或没有产生表达式结果时 ⇒ `value` 为**空**（`[]`），
  变量结果仍照常在 `workspace` 里（如 `workspace.x.value`）。
- 表达式的值**类型不受映射表支持**时（如 `run --expr '@sin'`）⇒ **显式报错**
  `OUTPUT_TYPE_UNSUPPORTED`（退出码 4），**绝不静默丢值**；
  `partial` 的类型按 §4 降级并留痕（进 `warnings[]`）。

### 9.2 免预热（自动会话）的契约

- **默认行为**：没有共享会话时，CLI **自动拉起**一个常驻会话（幂等、并发安全）。
- **如实标注**：`provenance.mode` 记 `attached`；`provenance.timing.auto_session` 记
  `existing`（复用）或 `started`（本次拉起）。
- **失败可判定**：拉不起来 ⇒ `provenance.timing.auto_session_error` 给出原因，
  并降级到自起引擎（`mode=engine-self-started`）。
- **可关闭**：`--no-auto-session`。
- **并发安全**：启动用文件锁串行化，多个进程同时来只有一个真的起。
- **状态目录**（登记表 `sessions.json` / 锁文件 / `config.json` / `holder.log`）：
  `MATLAB_CLI_HOME` 显式指定优先；否则按平台惯例落
  `%LOCALAPPDATA%\matlab-cli`（Windows）、`$XDG_STATE_HOME/matlab-cli` 或
  `~/.local/state/matlab-cli`（Linux）、`~/Library/Application Support/matlab-cli`
  （macOS）。目录按需创建，只有真正写它的入口才建；不再写探针文件
  （2026-12 审核：旧实现把状态目录写死在 D 盘上的一个固定位置——那是作者本机
  的个人约定，却会在每个有 D 盘的用户机器上凭空创建它；且并发时探针互相删除
  会让两个进程用不同的登记表）。
- **`session stop` 只停本 HOME 登记表里的会话**（2026-12 审核）：不带 `--name`
  时取登记表里**最近使用**的那一个；登记表为空就退 4 `SESSION_UNAVAILABLE`，
  哪怕机器上有别的共享 MATLAB（用户自己 `shareEngine` 过的 Desktop 不是本 CLI
  起的，**绝不碰**；detail 的 `shared_not_ours` 列出它们）。改前取
  `find_matlab()` 的最后一个 ⇒ 可能正好是用户开着的那一个。
- **`session restart` 一律后台起**（除非显式 `--hold`）：restart 是一次性命令，
  必须返回；以前它原样透传选项，不带 `--detached` 时会落进前台持有循环永久阻塞。
  整体 `ok=false` 时 `error` 取失败的那一半、退出码由它推导（以前 stop 成功而
  start 失败会 `ok=false` 却 `error=null` 且退 0）。
- **登记表并发读写（2026-11-30 Windows 修复）**：外部文件仍为
  `<MATLAB_CLI_HOME>/sessions.json`，`session list/status/gc/stop` 行为不变；
  不改成每会话一文件，避免扩大迁移与兼容面。CLI 的每次登记表**读取也进入**
  `sessions.registry.lock`，读-改-写全程持锁，杜绝本 CLI 进程间“读句柄顶住
  replace”。写入使用**每次唯一临时文件**（`sessions.json.<pid>.<随机>.tmp`），
  关闭后 `os.replace` 原子替换；Windows 上外部不协作读者短暂持有目标句柄时，
  仅对 `PermissionError`（WinError 5/13）做**总计最多 3 秒**的退避重试。
  超时仍显式 `INTERNAL_ERROR`（退 5），`error.detail` 带路径、尝试次数与最后
  原始错误，hint 指明外部读者/重试方向；不静默丢更新、不把失败伪装成空登记表。
- **空闲回收口径（P1-2，2026-11-30 修复并锁定）**：判定基准是登记表里的
  `last_used_at`（**距最近一次使用**），**不是** `registered_at`（注册时间）。
  每次调用结束都刷新 `last_used_at`——**成功与失败都算"最近使用"**：失败
  调用同样说明会话在被使用（`--timeout` 到点时 MATLAB 侧仍在计算，回收它会
  杀掉在跑的计算）；执行中的请求由 holder 侧刷新（单次调用长于 TTL 的长
  任务不误杀）。默认 TTL **1800 s**（`--idle-timeout` 可调），剩余时间见
  `doctor` / `session status`。刷新本身 best-effort：状态目录不可写时绝不
  让一次已完成的调用失败（宁可时间戳旧一点）。
- **"用完即回收"（`--exit-after-call`）**：
  `matlab-cli session start --detached --exit-after-call` 起一个"服务完一次
  调用就退出"的常驻会话——holder 退出、登记项注销、MATLAB 进程退出
  （省掉常驻的 ~885 MB）。口径：计的是**经请求服务端
  （daemon-socket 快路径）**送达的请求；直连引擎（`engine-attach`）的
  调用 holder 看不到、不触发回收。⚠️ 并发注意：配额按请求服务端**收到
  的请求**计，不区分调用方——多调用方共享一台机器时，这"一次调用"可能
  是别人发出的（2026-11-30 并行验证实测被别人的 CLI 蹭掉过）；该开关
  适合"机器此刻归我独占"的场景。

### 9.3 传输方式（provenance.transport）

| transport | 含义 | 何时用 |
|---|---|---|
| `daemon-socket` | 请求发给**常驻会话**（本地 socket，一行 JSON） | **默认快路径**：CLI 进程不 import matlab.engine，也不做引擎握手 |
| `engine-attach` | CLI 进程直接 `connect_matlab` 附着 | 会话不是本 CLI 起的（没有请求服务端） |
| `batch` | 官方 `matlab -batch`（每次新起 MATLAB） | 显式指定 `--backend batch` |
| `runmat` | RunMat 运行时（独立产品，见 COVERAGE.md） | `--backend runmat` |
| `fake` | 假后端（契约级测试） | `--backend fake` |

**两个字段的分工（不要混用）**

| 字段 | 含义 | 取值域 |
|---|---|---|
| `provenance.backend` | **执行后端**（用户可见的后端选择名） | `daemon` / `engine` / `batch` / `runmat` / `fake` |
| `provenance.transport` | **请求送达 MATLAB 的方式**（本表） | `daemon-socket` / `engine-attach` / `batch` / `runmat` / `fake` |

- `--backend` 的取值**不受** transport 标签影响（两者**解耦**）：
  `--backend engine` 依然选官方引擎，`--backend daemon` 选本地 socket 传输。
- `--backend daemon` **显式指定**时的行为（v1.3 修复并锁定）：
  CLI **自己**解析登记表里的请求服务端端点；没有就**按需拉起一个 holder**
  （与 auto 路径同一套"免预热"机制）；实在起不来才给 `BACKEND_UNAVAILABLE` + hint，
  **不静默换后端**。成功时信封为 `backend=daemon` / `transport=daemon-socket` / `mode=attached`。
  （回归锁：`test/test_backend_daemon.py` ＋ 真 MATLAB `test_explicit_daemon_backend_uses_local_socket`。）
- ⚠️ `daemon-socket` 与 `engine-attach` 的 `provenance.mode` **同为 `attached`**
  （都附着在共享会话上）⇒ **判断"是不是快路径"必须看 `transport`**，不能只看 mode。
- 这套取值由实现（`matlab_cli/core.py::TRANSPORT_BY_BACKEND`）生成进
  `schemas/envelope.schema.json` 的 `provenance.transport` enum，
  并由 `test/test_contract.py` 强制"契约 / 机器可读 schema / 实现信封"三者一致。

### 9.4 入参规模上限

- 默认上限 **64 MB**（`max_arg_bytes`，可在 `<状态目录>/config.json` 调；
  合法写法＝正整数（字节）或 `<数><b|k|kb|m|mb|g|gb>`（如 `67108864` / `"64mb"`）。
  **非法值显式报错**（`USAGE_BAD_ARGUMENT`，退 2）而不是静默回退/截断：
  负数会让**每一次**调用都被判成 `INPUT_TOO_LARGE`，`1.5`/`true` 会被 `int()`
  悄悄截成 1 字节，认不出的字符串则让人以为配置生效了）。
- **计量基准 ＝ "解析后重新序列化的 JSON 字节数"**：
  即 Python `json.dumps(args, ensure_ascii=False)` 的 UTF-8 字节长度
  （默认分隔符 `", "` / `": "`），
  **不是磁盘上的文件字节数**。
  ⇒ 同一份数据的两个数字会不同：实测一个 **59.38 MiB** 的磁盘文件，
  重新序列化后是 **66.94 MB**，**后者**才触发上限
  （`--args-file` 读进来是 JSON 文本 → 解析成 Python 对象 → 按上面的基准重新序列化，
  所以磁盘大小可以小于门槛，解析后的字节数却超过门槛）。
- 超限**显式报错**：`INPUT_TOO_LARGE`（退出码 3），hint 建议分块；
  **不静默截断、不偷偷降级**。
- **"64 MB ≈ 7.46e6 元素"这个换算的前提**：JSON 数组里每个元素平均
  **约 9 字节**（数字本身 ＋ 分隔符）；元素越大这个平均数越大
  （`1e9` 这种 10 位的数，单元素约 12 字节）⇒ 实际能装的元素个数会**明显更少**。
  真正的门槛是**字节数**，不是元素个数。
- **JSON 嵌套深度上限 64 层**（`envelope.MAX_JSON_DEPTH`）：≥65 层显式报
  `INPUT_INVALID_VALUE`（退 3，带 `error.path` 与 `detail.depth`）。
  体检是**迭代式**的（显式栈，自身绝不递归）⇒ 判定不依赖调用栈深度。
  ⚠️ **有意的行为变化**（P0-2 修复）：修复前 65–990 层会"成功"并产出
  最大约 2 MB 的信封，5000 层则退 5（`INTERNAL_ERROR`）；现在统一退 3。
  现实里的 MATLAB struct/cell 嵌套 ≤ 10 层，64 层已有数倍富余。
- **非有限值一律显式拒绝**（P0-5 修复）：`--args` / `--args-file` / `--set`
  里的 NaN/Infinity/-Infinity 字面量在**解析期**即拒
  （`INPUT_INVALID_JSON`，退 3）；`1e999` 这类**溢出型**字面量
  （解析成 inf，`parse_constant` 不拦数值溢出）由迭代式体检拦下
  （`INPUT_INVALID_VALUE`，退 3，带 path）。三条入参通道同一口径。
- **信封恒为严格合法 JSON**（§1.7）：序列化 `allow_nan=False`，
  任何位置不得出现裸 NaN/Infinity token。
- 实测的规模边界与两条通道的对比见 [docs/PERFORMANCE.md](./docs/PERFORMANCE.md)。

### 9.5 性能口径（对外承诺）

对外指标是**一条命令的端到端墙钟**（独立进程），分冷路径与快路径，
各给中位数与样本数；进程内 4–6 ms 只是参考口径。
测量工具：`tools/measure-latency.py`（`--json` 输出机器可读结果）。

**性能回归护栏（可执行，2026-11-30 P1 口径）**：
`tools/measure-latency.py --check` 按 `tools/perf-baseline.json`
（schema 2.0，逐项记 n/中位/p95/倍数/测量日期/机器假设）判定，超标退 1。
口径：测量前预热、快路径 n=20；**硬门禁看中位数**（快路径 ≤ 基线×1.2、
冷路径与大数组 ≤ 基线×1.3，超过一律红）；p95 为**参考红线**
（≤ 基线×1.5，富余吸收单次负载尖峰）；稳定性连跑 20 次失败必须为 0；
测不出来（预热失败/采样失败/n=0）**显式红**，不静默跳过。
测量阶段异常（含 holder 退出、登记表写入失败）必须进入可读 JSON 报告的
`measurement_errors[]`（stage/session/error/holder_log_tail），并让护栏判红；
不得以未捕获 traceback 收场，也不能把它当成普通工具故障跳过。
基线重测：`--json out.json --write-baseline`（与 `--check` 互斥——
护栏只对照**上一轮**的基线，同轮自检无意义）。

### 9.6 超时语义（`--timeout` / `--queue-timeout`）

- **`--timeout` 在所有后端语义一致**：默认快路径（daemon）也生效——
  请求里的 timeout 经常驻服务端**原样透传**给后端
  （P0-4 修复前它在快路径被丢掉：6 s 的任务配 `--timeout 2` 仍跑满并退 0）。
- **引擎侧是软超时**（engine 后端，以及 daemon 快路径内的引擎）：
  到点返回 `TIMEOUT`（退 6）并 `fut.cancel()`，但 **MATLAB 侧那次计算
  仍会跑完**——引擎无法中断已在执行的计算。这是软超时，**不是硬取消**，
  别当成硬取消用。
- **batch / runmat 是进程级超时**（杀进程），同样退 6 + `TIMEOUT`。
- **`--queue-timeout`**（默认 30 s）只管排队/传输：daemon 客户端 socket
  总上限 = `--queue-timeout` + `--timeout`；排队或传输层到期报
  `SESSION_QUEUE_TIMEOUT`（退 6）。两种 6 的错误码区分见 §3.4。
- **没给 `--timeout` 时**（2026-12 审核）：daemon 客户端的执行上限按
  `core.DEFAULT_EXEC_TIMEOUT_SEC` = **3600 s** 兜底（客户端 socket 必须有限，
  否则请求服务端死掉时客户端永远挂着）。改前这个兜底是 60 s 且未文档化：
  同一个 90 s 的调用，`--backend engine` 成功、默认快路径却报
  `SESSION_QUEUE_TIMEOUT`——两条路径的默认语义现在一致（engine 侧不设上限）。
- 每个后端 `execute()` 都收 per-call `timeout` 覆盖参数（`base.py` 契约），
  daemon 服务端靠它把请求里的 `--timeout` 透传给引擎后端。

### 9.7 工作区隔离语义（P2-8）

常驻会话的基础工作区**跨调用存活**——上一次调用（`run --expr` / `script`）留在
base 里的变量，下一次调用仍读得到（修复前实测复现：`run --expr 'leakvar=12345'`
之后 `run --expr 'leakvar+0'` 返回 `12345`）⇒ Agent 多轮复用同一会话时会拿到
"上一轮的中间状态"，极易误判。修复后的语义：

- **默认清空**：凡本次调用**经过基础工作区**——`run --expr` / `script` /
  `run --capture-workspace`——调用开始前先清（清请求与正式请求在常驻服务端
  串行执行；engine 附着路径上两者还在同一把客户端会话锁内 ⇒ 别的调用插不进
  两者之间）。
- **纯 `run <fn>` 不清**：MATLAB 函数在**自己的函数工作区**里执行，看不到也写不到
  基础工作区（要 `evalin`/`assignin` 是函数作者的显式选择，与 MATLAB 语义一致）
  ⇒ 没有残留通道。护栏测量的正是这条路径，**零新增开销**。
- **一次性后端无需清**：`batch` / `runmat` / `fake` 每次调用都是新进程，工作区随
  进程消亡 ⇒ 进程级隔离，无跨调用残留。
- **显式开关**：`--keep-workspace`（MCP：`keep_workspace`；`run`/`script` 可用）
  选择保留上一次调用的变量——所有后端语义一致。
- **可观测**：`run` / `script` / `run --expr` 信封的 `output.workspace_cleared`：
  - `true` = 本次调用开始前已清空基础工作区（默认）；
  - `false` = 显式 `--keep-workspace`，上一次调用的变量对本次可见；
  - `null` = 本次调用与基础工作区之间**没有残留通道**（纯函数调用，或一次性后端）。
  - 失败信封的 `output` 恒为 `{}`（§1 行 6）⇒ 错误时该键不出现。
- **代价**：常驻会话上多一次本地 socket 往返（daemon 快路径实测约 +29 ms），
  只由经过基础工作区的路径支付；`run <fn>`（护栏口径）不受影响。
- **并发边界**：若别的客户端在"清空请求"与"正式请求"之间并发写入同一会话，
  仍可能可见——并发共用同一会话本就是调用方需错开的场景（排队锁 /
  `--queue-timeout`，见 §9.6）。
- **批量逐项清**：`--batch` 走 daemon 一次往返时，**每一项**的清空与正式执行都在
  同一个请求、同一把执行锁内完成（§8.2），项与项之间同样不共享基础工作区。
  服务端持有的 engine 后端握着同一个 MATLAB 引擎句柄服务所有请求 ⇒ 基础工作区
  **必然**跨请求存活（与 `attached` 无关），`workspace_cleared` 如实按三态标注。
- **清失败必须报错**：预清走与正式调用同一条 `execute()` 通道，而引擎后端把
  MATLAB 侧的异常写进结果文件并**返回** `{"ok": false}`（不抛）⇒ 调用方必须看
  `ok`，否则会把"清失败"报成 `workspace_cleared=true`、让脏工作区照跑用户代码。
  清失败一律抛 `RUNTIME_ERROR`（`error.detail.phase="workspace_clear"`），
  **绝不静默跳过**——脏工作区跑用户代码正是这条护栏要防的事。

### 9.8 回包体积上限（P1-8）

- **默认上限 16 MB**（配置 `max_response_bytes` 可调；常量
  `core.DEFAULT_MAX_RESPONSE_BYTES`；合法写法与非法即报错的口径同 §9.4）。
- **计量基准 ＝ 序列化后的 output 字节数**：对 run/script/exec 的
  `output`（value/console/artifacts/workspace）按
  `json.dumps(..., ensure_ascii=False, allow_nan=False)` 的 UTF-8
  字节数计量（与信封序列化同口径），**不是**文件字节数。
- **超限显式报错**：`OUTPUT_TOO_LARGE`（退出码 4，与 `OUTPUT_TYPE_UNSUPPORTED`
  同属"输出交付不了"族——能力产出的结果无法经信封交付；调用方可通过改调用
  方式解决），detail 带 `bytes`/`limit_bytes`/`scope`，hint 指引
  **让能力把大数据写成文件、用 artifacts 契约取回**（role+sha256 可判定），
  或**在能力/`--expr` 里自己把结果分块、只回传需要的子集**——本 CLI **没有**
  回包分页/分块取回原语，hint 不承诺不存在的机制。
  **绝不静默截断**——截断会让调用方拿到残缺结果还以为成功。
- 选值依据：实测 26 MB 的回包即可把调用方（Agent / MCP 消费者）撑爆；
  16 MB 对正常结果有富余，又能把大病回包拦在信封之外。
- 覆盖范围：run / script / `run --expr`（exec）三类**执行回包**。
  list/doctor/session 等自省命令的回包不在本上限内（它们的结果由本 CLI
  自己产生，不随用户数据膨胀）。
- **入参回显不计入、但超限会告警**（2026-12 审核）：信封的 `input`（入参原样
  回显）与 `provenance.arguments`（按签名排序的同一份实参）**不**计入本上限——
  它们是调用方自己传进来的（§1 行 5 是契约）。后果是 1e6 标量的入参会让
  stdout 信封约为入参的 2 倍（两份回显）、完全绕过本上限。现在回显超过同一
  上限时 `warnings[]` 给 `LARGE_INPUT_ECHO`（点名字节数与上限）：只告警、
  不改判、不截断，调用方按上限预估内存时须把它算进去。

### 9.9 ServiceHost 治理（日志回收 ＋ 可选停服）

背景（实测）：MathWorks Service Host（`MathWorksServiceHost.exe` 及其
Monitor）每次会话往 `%LOCALAPPDATA%\MathWorks\ServiceHost\logs` 写约
2.5–8 MB 诊断日志（service + client 两类），无轮换，重度使用一天约
100 MB；夜间崩溃亦源于该宿主（根因未确证，只做可开关的止崩手段）。

**项①：会话结束回收自身日志**

- 触发点：会话停止（`session stop`）、holder 空闲回收 / `--exit-after-call`
  退出（holder 的收尾路径）——holder 被 kill 时由停止方代收。
- **归属口径（只清自己的，可判定）**：候选 = logs 目录里**不在归属基线里**
  的 `MathWorksServiceHost_*.log`（基线 = 该会话 MATLAB 启动时已存在的
  文件名快照，记在登记表 `servicehost_baseline`）；基线内的文件（含长命
  companion 服务日志）**一律不碰**。
- **保留最近 N 个**（配置 `servicehost_log_keep`，默认 3）：候选按修改时间
  排序，保留最近 N 个，删除其余；删除失败（文件仍被服务占用等）记进
  `skipped`，**不谎报成功**。
- **删了会怎样**：这些是纯诊断日志，删除只丢历史记录，不影响 MATLAB /
  会话 / 许可 / Connector 任何功能；下次会话会写新文件。要更激进回收，
  把 `servicehost_log_keep` 调小（如 1）。
- 实现：`session.cleanup_servicehost_logs(baseline)`；结果进
  `session stop` 信封的 `output.teardown.servicehost_logs`。

**项②：可选开关「会话结束即停 MathWorks Service Host」**

- 形态：`session start --stop-servicehost` / `session stop --stop-servicehost`
  （布尔开关，**默认关闭**；只对 session 命令有意义，别的命令收到即退 2）。
  开关记在登记表里，holder 空闲回收时同样生效。
- 行为：会话结束时结束 `MathWorksServiceHost.exe` 与
  `MathWorksServiceHost-Monitor.exe`（Monitor 一并停，否则它会秒级重启
  服务）——止住夜间崩溃循环与日志增长。
- **代价（开之前必须知道）**：ServiceHost 承载 MATLAB Connector、在线许可
  （onlinelicensing）、包管理（mpm）、OAuth、Copilot、桌面搜索、DDUX
  遥测等能力 ⇒ 停掉后这些能力不可用，直到下次 MATLAB 启动把它们拉起来；
  且按镜像名结束会影响本机**所有** MATLAB 客户端的 ServiceHost ⇒
  确认没有别的会话要用时再开。
- 结果进 `output.teardown.servicehost_stop`（stopped/absent/failed）。

### 9.10 批量 run（一次提交多个调用）

**入口**：CLI run [fn] --batch '<json>' / run [fn] --batch-file <path>；
MCP matlab_run(batch="...") / matlab_run(batch_file="...")。
JSON 顶层必须是数组：

    [
      {"name":"add_numbers","args":{"a":1,"b":2}},
      {"fn":"add_numbers","args":{"a":3,"b":4},"cwd":null,"capture":false,"keep_workspace":false}
    ]

- 函数名别名优先级为 fn > target > name > run 后的位置参数；
  没有位置参数且该项三个别名都缺省时，该项退 2 USAGE_MISSING_ARGUMENT，
  后续有效项继续执行。别名值不是非空字符串时退 2 USAGE_BAD_ARGUMENT。
- args 省略等价于 {}，显式给出时必须是 JSON 对象；cwd 必须是字符串或
  null；capture / keep_workspace 必须是布尔值。每项独立做与单条 run
  相同的参数、能力、类型和工具箱依赖预检。
- --batch / --batch-file 与 --expr / --args / --args-file 任一显式
  组合均退 2 USAGE_CONFLICTING_ARGUMENTS，error.hint 说明只保留一个通道。
- 输出是单个 type=batch 信封：output.results 与输入顺序一一对应，
  output.summary={total,succeeded,failed}。每项含完整信封字段
  （schema_version/type/provider/input/output/warnings/error/provenance）并加
  index、ok、code（成功为 null）、exit_code。
- 任一项失败不阻断后续项；整体 ok=false，顶层 error 取第一个失败项，
  整体退出码 = 所有 results[].exit_code 的最大值。批量源本身非法
  （JSON/文件/顶层类型）也表示为一个 index=0 的失败结果，不丢 results/summary。
- 默认 daemon 支持时走 op=batch：一次 socket 往返、服务端一次持锁，
  按输入顺序执行；capture 的清空与正式执行都在同一请求、同一把锁内完成，
  每项结束恢复 cap_dir。provenance.batch_transport="daemon-batch"。
  `backend=auto` 的**首批冷启动**也先尝试预起默认 daemon，不再退化成 N 次
  engine 往返；显式后端与 `--no-auto-session` 的选择不变。
- 客户端没有 execute_batch 能力，或批量请求**尚未发送**就失败时，显式降级为
  逐项 sequential，并给 BATCH_SEQUENTIAL_FALLBACK warning；
  provenance.batch_transport="sequential"。绝不把 sequential 宣称成一次往返。
- 请求**已发送后**超时、断连、响应缺失/条数不符 ⇒ 执行结果不确定：每项返回
  BACKEND_UNAVAILABLE（或 SESSION_QUEUE_TIMEOUT），provenance.batch_transport=
  "daemon-batch"，**绝不自动重放整批**，避免重复文件写入等副作用。调用方确认
  会话与副作用状态后才可显式重试。非 daemon 后端同样为 sequential。
- MCP 的 args/expr/batch/batch_file 用 None 表示未提供；显式空串与 "{}" 原样
  转发，不得静默改成单条调用或吞掉互斥冲突。
- 每项成功结果与单条 run 一致；批量只是复用同一预检、执行与结果封装路径。

### 8.3 冲突判定

**未发现与既有项目实质冲突的项。** D2–D4 是**超集**（向后兼容），
D5–D7 是**新增码位/扩展边界**（既有码位语义未被改动），
D8–D9 是**领域差异**（对象不同，无可比性）。

> 唯一一处**行为变化**是 D1：spike 曾把"未知能力 id"判成退出码 4，
> v1 按同期 CLI 项目的既有规范改成 **2**。这是**本项目**的修正，未改动任何既有仓。


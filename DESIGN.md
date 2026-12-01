# DESIGN —— matlab-cli v1 设计

> 面向 **Agent 与脚本** 的 MATLAB 命令行入口。
> 执行后端：**官方 MATLAB Engine API for Python（主）+ 官方 `matlab -batch`（退路）
> + RunMat（无 MATLAB 许可场景）+ 假后端（契约测试）**；
> **传输**另有 `daemon-socket`（常驻进程兼当请求服务端，默认快路径）。
> 选型依据见 [SELECTION.md](./SELECTION.md)。
> **契约四张表在 [CONTRACT.md](./CONTRACT.md)**（本文不重复，只讲"为什么这么设计"）。

---

## 1. 定位与分层纪律

沿用同期 CLI 项目的分层纪律：

    agent / 脚本
        |  JSON in / JSON out
        v
    matlab_cli/core.py             **命令内核**：唯一业务实现
        |  （CLI / MCP / 库三入口共用的唯一实现 ⇒ 三入口必然一致）
        +--> matlab_cli/cli.py        CLI 薄壳：解析 argv -> dispatch -> 渲染
        +--> matlab_cli/mcp_server.py MCP 薄壳：工具 -> dispatch -> 同一个信封
        +--> matlab_cli/discovery.py  能力发现：扫 .m + 注册表
        +--> matlab_cli/types.py      JSON↔MATLAB 类型映射表（冻结）
        +--> matlab_cli/errors.py     错误码表 <-> 退出码（唯一事实源）
        +--> matlab_cli/envelope.py   统一信封 + 判定结论抽取
        +--> matlab_cli/session.py    会话登记 / 许可排队锁 / 孤儿回收
        +--> matlab_cli/backends/     执行后端抽象
                +-- engine.py   官方 Engine API for Python（主）
                +-- batch.py    官方 matlab -batch（退路）
                +-- runmat.py   RunMat（无 MATLAB 许可场景，v1.1 起为真实后端）
                +-- daemon.py   常驻进程兼当请求服务端（本地 socket，默认快路径）
                +-- fake.py     假后端（契约级测试）

**MATLAB 侧驱动**（`matlab_cli/matlab/*.m`）只做三件事：
读 UTF-8 JSON 参数、调目标函数、写 UTF-8 JSON 结果。
它**不造信封、不管退出码**——这些是 CLI 层的职责。

### 1.1 为什么把业务实现收进 core.py

"CLI 与 MCP 的判定必须逐字一致"这条纪律，只有在**两边共用同一段代码**时才
可能成立并被测试保证。若 CLI 与 MCP 各写一份分派逻辑，任何一边改了
错误映射，另一边就会漂移——而漂移是**静默**的（两边都"能跑"）。
所以 `core.dispatch` 是唯一实现，CLI/MCP 都只是薄壳。

---

## 2. 命令面

| 命令 | MCP 工具 | 说明 |
|---|---|---|
| `doctor` | `matlab_doctor` | 环境自检 + **mode 如实标注** |
| `list` | `matlab_list` | 能力发现（签名/docstring/sha256/工具箱） |
| `run` | `matlab_run` | 调用 .m 函数 |
| `script` | `matlab_script` | 运行 .m 脚本 |
| `session` | `matlab_session` | 共享会话管理 |
| `bench` | `matlab_bench` | 延迟实测 |
| `schema` | `matlab_schema` | 导出机器可读契约 |

一一对应表与参数对照见 CONTRACT.md `5。

---

## 3. 契约冻结的三层

1. **信封**（8+1 键，固定顺序）—— 成功与失败**共用**同一组键。
   为什么不用同期 CLI 约定的"成功/失败两套信封"？因为 Agent 侧要**只写一套解析**。
   超集做法保证旧读者不受影响（`payload.ok` / `payload.error.code` 照常可用）。
2. **退出码**（0/2/3/4/5 与既有约定逐字一致，另立 1 与 6）——
   退出码是错误码的**函数**，不可能对不上。
3. **类型映射表**（支持/部分支持/不支持三档）——
   不支持的**显式报错并给 code**，部分支持的**降级必留痕**。

机器可读版本在 `schemas/`，由 `tools/gen-schemas.py` 从源码生成，
由测试强制"不漂移"（改了源码忘了重生成 ⇒ 直接测试失败）。

---

## 4. 能力发现

**扫 .m 文件（权威）＋ 可选注册表文件（补充）**。

- 扫目录：拿到 **来源路径、函数签名、docstring 首行、文件 sha256、字节数**；
- 注册表（`capabilities.json`）：补充扫不出来的东西——**声明参数类型**、
  **所需工具箱**、描述；
- MATLAB 的 `arguments` 块：**官方声明类型的地方**，被解析成 `params_declared`。

**签名解析不出 → 显式报错并给 code，不静默跳过**：
文件里**没有** function 头 ⇒ 它是**脚本**（不是错误）；
有 function 头但解析不出 ⇒ `signature=null` + `signature_error={code: CAPABILITY_SIGNATURE_UNPARSABLE}`，
进 `warnings[]`，`list --strict` 直接以退出码 4 失败，`run` 命中它也报 4。

**已知局限（v2 待补）**：类方法（`classdef`）、包函数（`+pkg`）、
嵌套/匿名函数扫不到；v2 改为"起一次引擎，用 `which -all` 枚举"。

---

## 5. 类型映射的落点

**入参**在 Python 侧校验（**不起 MATLAB 就能判死**，省 16 秒）：
声明类型来自 `arguments` 块 ＋ 注册表；类型不受支持 ⇒ `INPUT_TYPE_UNSUPPORTED`（3）。

**出参**在 MATLAB 侧判定（`mc_encode.m`）：
- 不支持（table/categorical/function_handle/symbolic/sparse）⇒ 抛 `mc:unsupported`
  ⇒ Python 翻译成 `OUTPUT_TYPE_UNSUPPORTED`（4）；
- 部分支持（复数/char 矩阵/NaN-Inf/datetime/duration/string 缺失值/int64 精度）
  ⇒ 产出 diagnostics ⇒ Python 变成 `warnings[]`（**降级必留痕**）。

---

## 6. 会话机制

### 6.1 固化的五件事

| 事项 | 做法 |
|---|---|
| **命名** | 会话名 = MATLAB 官方 `shareEngine` 名（`MATLAB_<pid>`）+ 本 CLI 的稳定别名 |
| **超时** | 单次调用 `--timeout`（软超时）＋ 会话空闲回收 `--idle-timeout`（默认 1800 s） |
| **空闲自动回收** | holder 进程盯着 `last_used_at`，空闲超阈值就自杀（**会话寿命 = holder 寿命**，这是设计） |
| **并发上限** | `--max-sessions`（默认 1，单用户许可）；超限报 `SESSION_LIMIT_EXCEEDED`（4），**不静默排队或抢占** |
| **崩溃后自愈** | holder 崩了 ⇒ MATLAB 成孤儿 ⇒ 回收；MATLAB 崩了 ⇒ 注销并让 holder 退出；锁文件成孤儿 ⇒ 打断 |

### 6.2 许可并发排队

共享 MATLAB 是**串行执行**的：多个调用同时打进去不会并行加速，但也不会互相破坏。
本 CLI 用**文件锁**把并发**排队**，并且排队超时给**可判定错误**
`SESSION_QUEUE_TIMEOUT`（退出码 6）——绝不无限期挂着，也绝不假装"已经拿到"。

### 6.3 两个必须记住的引擎陷阱

1. 官方 `matlab.engine` 包（`matlab/engine/__init__.py`）里
   **launch 与 attach 两条路径都会** `_engines.append(...)`，
   而同文件的 atexit 钩子会对列表里每个引擎调 `exit()`。
   对**附着**来的引擎调 `exit()` 有误杀共享会话的风险
   ⇒ `engine.py:_detach_from_atexit()` 主动把它摘掉。
2. 附着模式下我们**不拥有** MATLAB 进程 ⇒ `stop()` 只断开，**不** exit、**不**杀进程。

### 6.4 降级路径

会话/引擎不可用 ⇒ **自动退回 batch**，并把 `mode` 如实标成 `degraded-batch`
+ 给 warning `SESSION_DEGRADED_TO_BATCH`。**绝不假装自己附着在会话上。**

---

## 7. Windows 加固

| 坑 | 实测现象 | 处置 |
|---|---|---|
| 中文 Windows 控制台输出是 **ACP=936(GBK)** 字节 | UTF-8 解码得到 `����` | **数据一律走 UTF-8 文件**；只读原始 stderr 时按 ACP 解码 |
| 命令行参数里的非 ASCII 被按 ACP 解释 | `-batch disp("中文往返 OK")` → "文本字符无效" | 代码**不经过命令行**：参数写 UTF-8 文件 |
| **双引号被 Windows 命令行解析器吃掉** | `-batch disp("X")` → "函数或变量 X 无法识别" | batch 后端**只用单引号** |
| `eng.eval` 嵌套单引号被吃 | `eng.eval("version('-release')")` → 无法识别 | 引擎里只用 `feval(fn, arg1, arg2)` |
| .NET 的 `Encoding.Default.CodePage` 骗人 | .NET Core 上恒为 65001 | 用 `kernel32.GetACP()` 取真实 ACP |
| `native2unicode` 返回列向量 | `string(col)` 会切成 1xN 数组 | `reshape(bytes,1,numel(bytes))` |
| stdout 编码 | 管道里按 GBK 写会毁掉中文 | 机器通道强制 **UTF-8 + LF**；终端沿用系统代码页 |

---

## 8. 风险清单

| 风险 | 依据 | 处置 |
|---|---|---|
| MATLAB 不可再分发 | 【官方文档】MathWorks 许可 | 只调用本机已授权的 MATLAB，不打包 MATLAB |
| 引擎需本机许可 | 【实测】`license('test','MATLAB')`=1 | `doctor` 把许可作为一等检查项；失效 → 退出码 4 |
| 单用户许可的并发限制 | 【实测】同时存在 2 个引擎进程 | 单会话 + 排队锁；超限报错 |
| 官方 MCP Server "不得多用户共享" | 【官方文档】LICENSE.md | 本工具自建 CLI，面向本机单用户 |
| 引擎无法硬中断计算 | 【实测】FutureResult 只有 `cancel` | `--timeout` 是**软超时**，错误消息里如实写明 |

---

## 9. v1 范围

**做**：七个命令；冻结信封 + 退出码 + 错误码 + 类型映射表；
机器可读契约文件（`schemas/`）；能力发现（签名/docstring/sha256/工具箱）；
会话五件事 + 排队锁 + 降级路径；MCP 出口（stdio，工具一一对应）；
UTF-8 通道；Windows 路径与 CWD 语义。

**不做（明确划界）**：数值内核；许可绕过；MATLAB 语言解析；
并行执行多 MATLAB；硬中断正在计算的 MATLAB；打包 MATLAB / MATLAB Runtime 给第三方分发。

**v2 预留（结构已留位）**：
- **多后端**：`backends/` 的统一契约（`execute(kind, target, args, cwd)`）；
  **RunMat v1.1 起已是真实后端**（`--backend runmat`），Octave **未装**（需用户拍板）；
  再接新后端编排层不用改。
- **批量与并行调用**、**长任务 job 状态机**、**增量/事件订阅**、**管道式输入输出**：
  已在类型映射与信封上留好扩展位（`warnings[]`、`artifacts[]`、`provenance.mode`）。

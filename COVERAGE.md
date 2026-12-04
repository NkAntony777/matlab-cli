# COVERAGE —— matlab-cli 的能力覆盖矩阵

> 这张表回答一个问题：**通过 matlab-cli，我到底能用 MATLAB 做什么？**
> 口径：**不是**"我们再实现一遍 MATLAB"，而是"本 CLI 成为 MATLAB 的**完整网关**：
> 任何 .m 代码、任何数据类型、任何工作区行为、任何工具箱函数，
> 都能被它**调用、被观测、且失败可判定**"。
>
> 状态只有三档：**supported** / **partial** / **unsupported**。
> 每个 unsupported 都必须写明**原因**与**错误码**——
> **静默降级比不支持更糟**，所以本 CLI 绝不做静默降级。
>
> 机器可读形态：`matlab-cli doctor --surface`（同源数据，见 `matlab_cli/core.py::CAPABILITY_SURFACE`）。
> 类型级细节见 [CONTRACT.md `4](./CONTRACT.md)（四张表之二、四）。

---

## 1. 覆盖矩阵（按 MATLAB 能力域）

| # | 能力域 | 状态 | 入口 | 原因 / 边界 | 证据 | 不支持时的错误码 |
|---|---|---|---|---|---|---|
| 1 | **语言核心**（任意函数、语句、控制流） | supported | `run <fn>` / `run --expr '<code>'` | 通用入口，**不必预登记**函数 | `test_real_matlab.py::test_run_number`、`::test_generic_exec_runs_arbitrary_code` | — |
| 2 | **工具箱函数** | supported | 同上 | 与基础函数走**同一套调用机制**（run/--expr 不区分函数来源），但有三类前提：① 登记表**声明了**工具箱依赖的能力在调用 MATLAB **之前**预检，缺件/许可不可用 ⇒ `CAPABILITY_DEPENDENCY_MISSING` 点名缺什么，探不到清单 ⇒ `CAPABILITY_UNAVAILABLE`；② 返回 classdef 对象 / 函数句柄 / gpuArray 的工具箱函数**走不了**（`OUTPUT_TYPE_UNSUPPORTED`——JSON 通道给不出对象身份，需能力自己转成 struct 再返回）；③ 类的**实例方法**不可调（同②；静态方法可调）。未声明依赖的调用由 MATLAB 运行期自行报错 | `test_p1_toolbox_probe.py`、`test_real_matlab.py::test_doctor_reports_attached_mode` | 声明依赖缺件 → `CAPABILITY_DEPENDENCY_MISSING`(4)；返回对象 → `OUTPUT_TYPE_UNSUPPORTED`(4)；运行时 → `RUNTIME_ERROR`(1) |
| 3 | **工作区与脚本** | supported | `script <file.m> [--capture-workspace]`、`run --set name=<json>` | 脚本变量可读回；可先写变量再执行；**默认每次调用开始清空基础工作区**（跨调用残留已修，P2-8）——`--keep-workspace` 可显式保留，`output.workspace_cleared` 可观测（true=已清/false=保留/null=无残留通道），语义见 [CONTRACT](./CONTRACT.md) §9.7 | `test_real_matlab.py::test_script_capture_workspace`、`::test_generic_exec_writes_workspace_variables`、`test_p2_isolation_surface.py` | — |
| 4 | **类与面向对象** | partial | `run` / `run --expr` | **静态方法可调**；**构造器可调，但返回值必然触发 `OUTPUT_TYPE_UNSUPPORTED`**（classdef 实例不可通用序列化）；**实例方法可发现但不可调**（JSON 通道给不出对象身份） | `test_discovery.py::TestClassMethods` | 返回对象 → `OUTPUT_TYPE_UNSUPPORTED`(4)；调实例方法 → `RUNTIME_ERROR`(1) |
| 5 | **图形**（figure/plot） | partial | `script` / `run --expr`（自行 `savefig`/`print` 到文件） | CLI **不渲染图形**；无头环境下 `figure` 可能失败。**可让脚本把图存成文件，再用 artifact 契约取回** | `test_real_matlab.py::test_artifacts_carry_role_and_sha256` | 运行时 → `RUNTIME_ERROR`(1) |
| 6 | **并行**（parfor / Parallel Toolbox） | **按探测结果**（实测机当前 unsupported） | `run --expr`（parfor 等，装且许可可用时） | **不写死**（P2-4）：`doctor --surface` 按工具箱探测**实时三态**报告——已装且许可可用 ⇒ supported；**未装** ⇒ unsupported（`probe.parallel_toolbox=false`）；已装但**许可不可用** ⇒ unsupported 并点名许可状态；探测失败 ⇒ `CAPABILITY_UNAVAILABLE` 并点名原因（不猜装没装）。实测机 R2026b **未装** Parallel Computing Toolbox ⇒ parfor 不可用 | `doctor --surface` 的 live probe（与 `provenance.matlab.toolboxes` 同源） | 未装/许可不可用 → `CAPABILITY_DEPENDENCY_MISSING`(4)；探测失败 → `CAPABILITY_UNAVAILABLE`(4) |
| 7 | **GPU**（gpuArray） | **unsupported** | — | GPU 数组需专用传输通道（CUDA/主机显存拷贝），本 CLI 不提供；本机无 GPU 时该类型根本不会出现 | `schemas/type-mapping.json` 的 `gpuArray` 行 | `OUTPUT_TYPE_UNSUPPORTED`(4) |
| 8 | **编译与 MEX**（`mcc` / MEX 编译产物） | **unsupported** | — | 属 MATLAB Compiler 路线；本机**未装 `mcc.exe`**（`toolbox/compiler` 只有 `ui/`）。MEX 编译产物不由本 CLI 负责 | 本机文件系统实测 | `CAPABILITY_UNAVAILABLE`(4) |
| 9 | **引擎互操作**（Python ↔ MATLAB） | supported | 官方 Engine API for Python | 函数入参/出参、工作区变量、共享会话附着，**双向** | `test_real_matlab.py`（整套走真实引擎） | — |
| 10 | **许可与工具箱探测** | supported | `doctor` / `doctor --surface` | 许可状态、已装工具箱（**名称＋版本＋许可可用性**，附许可特征名）、缺件提示；`doctor` 与每次 run 的 `provenance.matlab.toolboxes` **报同一份探测结果**；探测失败显式标注"探测不可用"并点名原因，**绝不静默返回空数组**。**绝不代用户申请或购买** | `test_real_matlab.py::test_doctor_reports_attached_mode`、`test_p1_toolbox_probe.py` | — |
| 11 | **路径语义**（addpath / cd / path / userpath） | supported | `run`/`script` 的 cwd ＋ `run --expr` | CWD 语义明确：**run=能力目录、script=脚本目录、`--cwd` 可覆盖** | `test_windows.py::TestCwdSemantics` | — |
| 12 | **编码与 I/O**（非 ASCII、文件往返） | supported | UTF-8 文件通道 | 非 ASCII **不经控制台**（中文 Windows 的 ACP=936 会毁掉中文）；路径含空格与中文可跑 | `test_windows.py::TestUtf8Channel` | — |
| 13 | **类型桥**（JSON ↔ MATLAB） | partial | `schemas/type-mapping.json` | 覆盖 **30 条类型映射**（事实源 `schemas/type-mapping.json` 的 `types[]`）：supported 15 / partial 11 / unsupported 4。partial 的降级**一律留痕**（`warnings[]`），unsupported **显式报错并给 code**；**数组/矩阵入参（形状规整）已支持**，**ragged 与空数组显式拒绝**（空 `[]` 语义在空 double 与空 cell 间不唯一，宁缺勿滥）；**非有限值（NaN/±Infinity/1e999 溢出）显式拒绝**；**datetime 编码失败显式报错**（不静默降级）；**信封恒严格合法 JSON**（`allow_nan=False`，任何异常都出信封） | `test_types.py`（逐类）、`test_p0_array_args.py`、`test_p0_envelope_strict.py`、`test_p0_datetime_timeout.py` | `OUTPUT_TYPE_UNSUPPORTED`(4) / `INPUT_TYPE_UNSUPPORTED`(3) |
| 14 | **多后端** | partial | `--backend engine｜batch｜runmat｜fake｜daemon` | v1.1：官方 Engine API（主）＋ 官方 `-batch`（退路）＋ **RunMat v0.7.2（已接成后端）**＋ 假后端（契约测试）；**v1.3：`--backend daemon` 显式指定也能走通**（自解析端点/按需起 holder）。Octave 未装 | `artifacts/runmat/runmat_report.json`、`test_runmat_backend.py`、`test_backend_daemon.py` | `BACKEND_UNAVAILABLE`(4) |
| 15 | **能力发现：包函数（`+pkg`）** | supported | `run demo.demo_util` | 能力 id = `<包名>.<函数名>`。必须区分三种目录：① **`cap_dir` 扫描根**应为 `<根>/+pkg` 的父目录，run 默认 MATLAB CWD = 该根目录；② 显式 **`--cwd`** 只覆盖 MATLAB 执行目录，指向 `+pkg` 本身只要扫描根仍是父目录，调用成功（假后端 + 真机）；③ **进程 CWD** 与 `--cwd` 是不同概念，本轮真机验证进程 CWD 位于 `+pkg`、扫描根由 `MATLAB_CLI_CAP_DIR` 或显式 `--cap-dir` 指向父目录时也成功，**未复现审核所述“进程 CWD 在包内必然失败”**。稳定失败条件是 **`cap_dir` 根目录本身是 `+pkg`**：后端启动前退 2 `USAGE_BAD_ARGUMENT`。另做了从 `+pkg` 启动新 holder 的受控复现，R2026b 本次成功，故不把“启动必失败”写成承诺 | `test_package_cwd.py`、`test_discovery.py::TestPackageFunctions`、`test_p1_diagnostics_honesty.py` | `cap_dir` 根目录是包目录本身 → `USAGE_BAD_ARGUMENT`(2) |
| 16 | **能力发现：类方法（classdef）** | partial | `list` 可发现；`run` 可调**静态方法**与构造器 | 方法 id = `<类名>.<方法名>`；**构造器的 id 就是类名**（MATLAB 里是 `Class(...)` 这样调的）。**实例方法需要对象身份，JSON 通道给不出 ⇒ 不可调**（可发现，不可调） | `test_discovery.py::TestClassMethods` | 调实例方法 → `RUNTIME_ERROR`(1) |
---

## 1.1 能力发现的完整规则（P2-5 补齐：逐条可实测）

> 独立审核（审核报告未随本仓公开；62 用例：
> match 30 / undocumented 23 / mismatch 9，崩溃 0）发现 **21 项**「实测能发现、
> 但文档没写」的行为。逐条补齐如下；每条都能用 `matlab-cli list --json` / `run`
> 复现（契约级锁定见 `test/test_p2_isolation_surface.py`）。
> 纪律不变：解析不了的**显式报错/给警告**，绝不静默跳过。

| # | 规则 | 复现 / 证据 |
|---|---|---|
| 3.1 | **嵌套包** id 为多段点号：`outer.inner.inner_fn`（3 段也支持） | `list --cap-dir <含 +outer/+inner 的目录>` |
| 3.2 | **脚本也是能力**：无函数签名的 .m 以 `kind=script`、`signature=null` 列出 | `list --json` 条目的 `kind` 字段 |
| 3.3 | **脚本能力不能用 `run` 调**（`run a_script` 退 1 `RUNTIME_ERROR`）；入口是 `script <file.m>` | 审核用例 r10/r11 |
| 3.4 | **局部/子函数不产生独立能力**（每个 .m 只列第一个函数） | `list --cap-dir <含子函数的目录>` |
| 3.5 | **普通嵌套目录递归扫描**（显式 `--cap-dir` 时深层子目录的 .m 也列出） | 审核用例 c08a |
| 3.6 | **当前工作目录浅扫**（不带 `--cap-dir` 时只扫当前层，避免同一 .m 因嵌套出现两次）；`+pkg` 子目录照样进 | 审核用例 c08b |
| 3.7 | **private/protected/Hidden 方法被排除**；private 属性从不是能力 | 审核用例 c05/c05b |
| 3.8 | **包内 classdef 的 id 带包前缀**：`pkg2.ClsInPkg` / `pkg2.ClsInPkg.stat` | 审核用例 c15 |
| 3.9 | `arguments` 块解析进 `params_declared{type,size,default}` | `list --json` 条目 `params_declared` |
| 3.10 | `params_declared` **驱动运行时入参校验**（映射表 = `schema --what type-mapping`，30 条）：类型不符退 3 `INPUT_SCHEMA_VIOLATION`；声明 gpuArray 等不受支持类型退 3 `INPUT_TYPE_UNSUPPORTED`（**MATLAB 未被调用**） | 审核用例 r29/r31/r32 |
| 3.11 | `toolboxes` 字段由**声明类型推导**（如声明 `pointcloud` ⇒ `["Lidar Toolbox"]`） | 审核用例 c12 |
| 3.12 | **重复能力 id ⇒ 警告** `DUPLICATE_CAPABILITY_ID`（exit 0，条目列两次） | 审核用例 c11 |
| 3.13 | **签名解析失败 ⇒ 警告 + `signature_unparsable[]`**；`--strict` 时退 4 `CAPABILITY_SIGNATURE_UNPARSABLE`（`detail.broken` 列全） | 审核用例 c10/c10_strict |
| 3.14 | **多行（`...` 续行）函数头**可正常解析 | 审核用例 c10b |
| 3.15 | **文件名≠函数名时 id 取函数名**（`relpath` 仍是文件名） | 审核用例 c13 |
| 3.16 | **非 ASCII 标识符** ⇒ `signature=null` + `signature_error`（`CAPABILITY_SIGNATURE_UNPARSABLE`），id 照发；`run` 退 4 | 审核用例 c09/r24 |
| 3.17 | **空 .m 文件**被当作 `kind=script` 的能力列出；非 .m 文件忽略 | 审核用例 c14 |
| 3.18 | **不带 `--cap-dir` 时的默认能力目录集合**（顺序即优先级）：`MATLAB_CLI_CAP_DIR` ＞ `<状态目录>/config.json` 的 `cap_dirs` ＞ **当前工作目录**（浅扫）＞ 包自带 `mfunctions/` | CONTRACT §1.2 的 `cap_dirs` 键 |
| 3.19 | `capability-list` 的 output 键：`cap_dir`、`cap_dirs`、`capabilities`、`count`、`registry`、`signature_unparsable` | CONTRACT §1.2 |
| 3.20 | 能力条目键：`bytes`、`docstring`、`file`、`id`、`kind`、`outputs`、`params`、`params_declared`、`relpath`、`sha256`、`signature`、`signature_error`、`toolboxes` | CONTRACT §8.2 D8 |
| 3.21 | 条目**不含** `constructor`/`package`/`class` 标记 ⇒ 客户端无法从条目区分构造器（**构造器的 id 就是类名**，见矩阵行 16） | 审核用例 c04 |

> 行 3.2/3.3/3.5/3.6/3.7/3.12/3.13/3.16/3.21 修正的是文档**欠述**；
> 行 3.18–3.20 把此前只存在于实现里的输出形状写进契约。

---

## 2. 覆盖度靠**三个通用机制**拿到（不是靠穷举命令）

| 机制 | 入口 | 覆盖了什么 | 为什么不是"再堆命令" |
|---|---|---|---|
| **① 通用执行入口** | `run --expr '<code>'` | **任意**代码 / 任意函数 / 任意脚本 | 新增能力 = 新增一段代码，**不新增命令** |
| **② 工作区读写** | `--set name=<json>`（写）＋ `--capture-workspace`（读） | 脚本变量、eval 出来的变量、变量类型（class/size/value）。**函数的多返回值不走这里**——由 `output.values` 直接给出（见 CONTRACT §1.5） | 同上 |
| **③ 能力面** | `doctor --surface` | 按能力域报告支持状态 ＋ 工具箱探测 ＋ 许可探测 | 同上（本表 `1 的机器可读形态） |

> 设计纪律：**新增能力应当尽量不新增顶层命令**（可作为子命令/参数扩展）。
> v1 的顶层命令仍是 7 个：`doctor` / `list` / `run` / `script` / `session` / `bench` / `schema`。

### 2.1 传输方式也算"通用机制"之一

覆盖度与速度是一对：**常驻会话兼当请求服务端**（本地 socket，一行 JSON），
CLI 进程因此**不必 import matlab.engine、也不必做引擎握手** ⇒
快路径从 ~603 ms 降到 **~220 ms**（实测中位 220–226 ms，n=10，见 [docs/PERFORMANCE.md](./docs/PERFORMANCE.md)）。
传输方式在 `provenance.transport` 里如实标注
（`daemon-socket` / `engine-attach` / `batch` / `runmat` / `fake`，
与 `schemas/envelope.schema.json` 的 enum 逐字一致）。
⚠️ `daemon-socket` 与 `engine-attach` 的 `mode` **同为 `attached`** ——
判断"是不是快路径"要看 `transport`，不能只看 mode。

---

## 3. 完整类型覆盖（类型级矩阵）

机器可读：`schemas/type-mapping.json`（由 `matlab_cli/types.py` 生成，测试强制不漂移）。

| MATLAB 类型 | 支持级别 | JSON 形态 | **哪部分不支持**（partial 时） | 错误码 |
|---|---|---|---|---|
| double 标量/向量/矩阵/N 维 | supported（ND 为 partial） | number / array | N 维靠嵌套形状承载，维度语义由调用方约定；**入参侧**规整数组已支持（P0-1），**ragged 与空数组显式拒绝**（退 3 `INPUT_SCHEMA_VIOLATION`） | — |
| double NaN/Inf | partial | null | JSON 无 NaN/Inf 字面量（降级记 `NON_FINITE_AS_NULL`） | — |
| single | supported | number | — | — |
| int8/16/32, uint8/16/32 | supported | number | — | — |
| int64/uint64 | partial | number | 超过 2^53 的整数丢精度：**入参侧显式报错**（`INPUT_INVALID_VALUE`，P1-5），出参侧留痕（`INT64_PRECISION`） | — |
| logical 标量/数组 | supported | boolean / array<boolean> | — | — |
| char 标量 | supported | string | — | — |
| char 矩阵 | partial | string | **列结构丢失**（`CHAR_MATRIX_FLATTENED`） | — |
| string 标量 | supported | string | — | — |
| string 数组 | partial | array<string> | **missing 记空串**（`STRING_ARRAY_MISSING`） | — |
| cell / cellstr | supported | array | 元素类型各自按本表递归判定 | — |
| struct 标量/数组/**嵌套** | supported | object / array<object> | MATLAB 结构体数组字段集天然一致，并集补空值由 MATLAB 语义兜底；`STRUCT_ARRAY_FIELD_MISMATCH` 为防御分支，正常路径不触发 | — |
| **table** | partial | object{columns,column_types,row_count} | **列类型受限**：categorical 列变 {values,categories}、datetime 列变字符串、**自定义 class 列报不支持** | `OUTPUT_TYPE_UNSUPPORTED` |
| **timetable** | partial | object{…,time} | 同 table；时间列按 ISO 8601 字符串（时区丢失） | `OUTPUT_TYPE_UNSUPPORTED` |
| **categorical** | partial | object{values,categories} | 类别顺序与 missing 语义只能近似 | `OUTPUT_TYPE_UNSUPPORTED` |
| **datetime** | partial | string(ISO 8601) | **时区 / Format / NaT 无法表达**；编码失败（编码期间 MATLAB warning、空串、回读校验不一致）**显式报错**，不静默降级 | `OUTPUT_TYPE_UNSUPPORTED` |
| **duration** | partial | string | Format 与负时长语义简化 | `OUTPUT_TYPE_UNSUPPORTED` |
| **sparse** | partial | object{format,rows,cols,nnz,i,j,v} | JSON 没有稀疏类型，只能按 (i, j, v) 三元组表达；且只有出参方向 | — |
| complex | partial | object{real,imag} | JSON 无复数类型 | — |
| **function_handle** | unsupported | — | 函数句柄没有可移植的 JSON 表示 | `OUTPUT_TYPE_UNSUPPORTED`(4) |
| **classdef 对象** | unsupported | — | 内部状态不可通用序列化（私有属性/对象身份/句柄语义都丢） | `OUTPUT_TYPE_UNSUPPORTED`(4) |
| **gpuArray** | unsupported | — | 需专用 GPU 传输通道 | `OUTPUT_TYPE_UNSUPPORTED`(4) |
| JSON null（入参） | unsupported | — | MATLAB 没有与 null 对应的值（用 `[]` 或 missing） | `INPUT_TYPE_UNSUPPORTED`(3) |

**统计**：30 条映射，覆盖 27 个 MATLAB 类；supported 14 / partial 12 / unsupported 4。

---

## 4. 明确不支持时会发生什么（一律**可判定**）

| 场景 | 现象 | 退出码 | 错误码 |
|---|---|---|---|
| 能力返回 table 里含自定义 class 列 | 显式报错，不静默丢列 | 4 | `OUTPUT_TYPE_UNSUPPORTED` |
| 能力返回函数句柄 / classdef / gpuArray | 显式报错 | 4 | `OUTPUT_TYPE_UNSUPPORTED` |
| 入参含 JSON null | **调用 MATLAB 之前**就报错（不付 ~13–15 s 冷启动税） | 3 | `INPUT_TYPE_UNSUPPORTED` |
| 声明类型与实参不符 | 调用之前报错 | 3 | `INPUT_SCHEMA_VIOLATION` |
| MATLAB 抛运行期错误 | 信封带 `error.detail.exceptions`（标识符 + 调用栈） | 1 | `RUNTIME_ERROR` |
| MATLAB 缺工具箱（如 Parallel） | 运行期错误，doctor 另行报缺件 | 1 / 4 | `RUNTIME_ERROR` / `CAPABILITY_DEPENDENCY_MISSING` |
| 会话不可用 | 自动降级到 batch，**mode 如实标注** + warning | 0 | （warning `SESSION_DEGRADED_TO_BATCH`） |
| 数值声明收到**空数组**或**不规整数组**（ragged、深浅不一） | 调用 MATLAB 之前显式报错，给具体 hint | 3 | `INPUT_SCHEMA_VIOLATION` |
| 入参源为**空**（`--args ''` / 空的 `--args-file`） | 显式报错（没有读到内容 ≠ 内容不合法） | 3 | `INPUT_EMPTY` |
| 入参含**超过 2^53 的 JSON 整数** | 调用 MATLAB 之前显式报错，hint 说明精度损失与字符串绕法 | 3 | `INPUT_INVALID_VALUE` |
| 互斥选项同现（`--args`＋`--args-file`、`--expr`＋`--args`） | 显式报错，不静默二选一 | 2 | `USAGE_CONFLICTING_ARGUMENTS` |
| 位置参数个数超上限（`run fn extra`、`session stop foo`） | 显式报错（改前静默忽略，`session stop foo` 会停错会话） | 2 | `USAGE_UNEXPECTED_ARGUMENT` |
| 裸调用没给命令 | 显式报错（显式 `--help` 仍退 0） | 2 | `USAGE_NO_COMMAND` |
| 包函数的扫描根是 `+pkg` 目录本身 | 显式报错并提示去上层目录（不让 MATLAB 报看不懂的"未定义函数"） | 2 | `USAGE_BAD_ARGUMENT` |
| 入参含 NaN/Infinity 字面量，或 `1e999` 溢出成 inf | 解析期/体检期显式报错（`--args`/`--args-file`/`--set` 同口径） | 3 | `INPUT_INVALID_JSON` / `INPUT_INVALID_VALUE` |
| JSON 嵌套超过 64 层上限 | 迭代式体检（自身不递归）显式报错，带 path/depth | 3 | `INPUT_INVALID_VALUE` |
| datetime 编码失败（MATLAB warning / 空串 / 回读不一致） | 显式报错，不静默丢值 | 4 | `OUTPUT_TYPE_UNSUPPORTED` |
| 任何未预期异常（含序列化阶段） | 顶层兜底：仍出合法信封，不裸 traceback、不出空 stdout | 5 | `INTERNAL_ERROR` |
| 许可并发排队超时 | 可判定错误，不无限等 | 6 | `SESSION_QUEUE_TIMEOUT` |

---

## 4.1 RunMat 后端的差异口径（调用方必须知道）

RunMat v0.7.2 已接成 `--backend runmat`（默认安装位置由 `matlab_cli/backends/runmat.py` 的 `DEFAULT_EXE` 约定，可用 `MATLAB_CLI_RUNMAT` 覆盖）。
**它不是 MATLAB 的等价物**，差异如下（探针证据：`artifacts/runmat/probe-*.txt`）：

| # | 差异 | 实测 |
|---|---|---|
| 1 | **try/catch 抓得住未定义函数，抓不住未定义变量** | 后者直接终止进程，**已产生的 stdout 全部丢弃** |
| 2 | 捕获到的异常**没有 stack 字段** | 本后端 `stack=[]` |
| 3 | `jsondecode` 对扁平数组给 **1xN 行向量**（MATLAB 给 Nx1 列向量）；JSON 对象的字段顺序**按字母序** | 本后端显式按 Python dict 顺序传参，不依赖 fieldnames |
| 4 | `jsonencode` 对结构体**数组**给嵌套数组（MATLAB 给平坦数组） | 本后端用 cell 包装以对齐 MATLAB |
| 5 | **无工具箱**、无 `license('test')`、无 `ver()` | `doctor` 的工具箱探测只对 MATLAB 后端有意义 |
| 6 | **许可 = BSL-1.1（Business Source License 1.1）**，**非 OSI 批准** | **不可当作 MATLAB 替代品自由再分发**；本项目只是**本机调用**，不打包、不托管分发 |
| 7 | 数值数组**必须走文件通道** | 引擎直传会把 Python list 变成 cell 数组（类型变了！）⇒ 数值数组只用文件通道 |

**数值一致性**（`artifacts/runmat/runmat_report.json`）：与实测机 MATLAB R2026b
在同一段脚本上 **9/9 逐值完全一致**（`sqrt(42)`、矩阵乘、`sum`、`mean`、
自定义函数，17 位有效数字逐字符相同）。
**端到端耗时**（`matlab_cli run ... --backend runmat`，含 CLI 启动与进程创建；
每次都新起 RunMat 进程；**不需要 MATLAB 许可**）：
**中位 2263.79 ms**（n=5，2026-11-30 空闲机，样本区间 1991.64–2469.84 ms）；
同一命令在**负载较高**时实测 **中位 3204.79 ms**（n=5，p95 3338.97 ms）。
⇒ **按区间 ~2.0–3.3 s 取用，别把单点数字当保证值**。

---

## 5. 本轮**未实测**的边界（如实声明）

| 项 | 状态 | 说明 |
|---|---|---|
| Parallel Toolbox / parfor | 本机未装 ⇒ `doctor --surface` 实时探测报 unsupported（P2-4 起按探测结果报告，不写死） | 未测（缺件；探测路径本身已实测） |
| GPU array | 未测 | 本机无 GPU |
| MEX / `mcc` 编译 | 未测 | 本机无 `mcc.exe` |
| 图形渲染（figure 窗口） | 未测 | 无头环境；脚本存文件路径已测 |
| **RunMat 作为后端** | **已接入**（v1.1） | 已实测安装、数值一致性（9/9 逐值相同）与 CLI 端到端调用；**工具箱/图形/并行一律不支持**（RunMat 没有工具箱） |
| Octave 作为后端 | 未装 | 体积大、安装器可能写 C 盘，**需用户另行拍板** |
| table 的全部列类型组合 | 部分测 | 已测 double/string 列；含 cell 列的自定义类型组合未逐一枚举 |
| **并发极限**（同机多实例抢一个会话） | **未测** | 只测了"排队超时给可判定错误"；极限并发数/排队延迟分布未测 |
| **1e6 以上规模** | **未测** | 只测到 1e6 元素（文件通道）；再往上未测 |
| **RunMat 的 table/categorical 返回值** | **未测** | RunMat 缺 `categories()` 等函数，未逐类验证 |
| **RunMat 的 1e6 数组** | **未测** | RunMat 只测到 1e5 元素 |
| **图形 / 并行 / GPU / MEX 的真执行路径** | **未测** | 本机缺件（无头 / 无 Parallel Toolbox / 无 GPU / 无 `mcc.exe`） |
| **长时间压测** | **未测** | 只连跑 20 次；数小时级压测未做 |
| **CLI↔MCP 交叉一致性** | **已测**：仓内测试覆盖（进程内 + 真实 stdio 两层）＋ **独立复核实测 7/7 逐字一致**（含 exceptions 与 artifact sha256） | v1.3 另加**参数级**锁定（`test/test_mcp_params.py`：CONTRACT §5 ＝ input_schema ＝ CLI 选项） |
| **显式 `--backend daemon`** | **已测** | 无会话时自起 holder（~7 s）后成功；有会话时 ~230 ms。信封 `backend=daemon` / `transport=daemon-socket` / `mode=attached`（`test_backend_daemon.py` + 真 MATLAB 用例） |
| **MCP 的三个通用机制** | **已测** | `matlab_run(expr=..., set=[...], capture_workspace=True)`、`matlab_doctor(surface=True)`、`matlab_script(capture_workspace=True)` 均已声明并透传（v1.2 之前缺 `expr`/`set`/`capture_workspace`/`surface`） |
| **崩溃自愈（MATLAB 本体死）** | **已测** | 杀掉会话的 MATLAB 进程后，下一次调用自动重建会话并成功（`test_real_matlab.py::test_y_dead_matlab_session_self_heals`）。**独立复核期间出现过一次会话中途 "Unknown exception" 死亡，未能稳定复现**（同一载荷在健康会话 3/3 成功）⇒ 根因**未确证**，此处只记录已确定性覆盖的那条路径 |
| 超大数组（1e6 元素）的端到端吞吐 | **已测** | 中位 **1469–1512 ms** / p95 **1686.64 ms**（跨轮次 n=3，文件通道、`--args-file`，2026-11-30 空闲机）；MATLAB 侧 **绝对高水位 999.2 MB**、本次操作**增量 103.3 MB**（**每个规模换新会话**测，peak_rss 是单调高水位） |

### 5.1 P0 修复线的覆盖状态（2026-11-30 本轮，如实标注）

| 项 | 状态 | 证据 |
|---|---|---|
| **P0-1 数值数纳入参**（规整合法 / ragged 与空数组显式拒绝） | **已测（契约级）** | `test_p0_array_args.py`：单元 + CLI（fake 后端）+ 真实子进程三层；`--args` 与 `--args-file` 两通道一致性。**未新增真 MATLAB 用例**（数组走与既有真机用例同一文件通道编码路径） |
| **P0-2 / P0-5 信封严格性**（深度 64、非有限值、任何异常出信封） | **已测（进程级）** | `test_p0_envelope_strict.py`：真实 CLI 子进程验 65–5000 层、NaN/Infinity/1e999、顶层兜底；严格 JSON 解析（`parse_constant` 设坑） + jsonschema 校验 |
| **P0-3 datetime 编码**（ISO 8601；失败显式 `OUTPUT_TYPE_UNSUPPORTED`） | **已测（真机 + 源码级）** | 真机 MATLAB R2026b：标量/数组逐字段一致（`test_p0_datetime_timeout.py::TestP0RealMatlab`，本轮 10/10 通过）；**失败路径未在真机人为触发**，由源码级断言守门（`test_contract_audit.py::TestDatetimeEncodingContract`：格式串 + 三重守卫） |
| **P0-4 --timeout 双路径语义**（daemon 快路径 / engine 一致） | **已测（真机 + 协议级）** | 真机三路径（默认 auto→daemon、显式 daemon、engine）均退 6 + `TIMEOUT`（本轮通过）；daemon 服务端透传协议用录制后端验（不起 MATLAB） |
| 引擎软超时的"MATLAB 侧计算仍跑完" | **口径声明，未实测** | 引擎无法硬中断是官方 API 事实（FutureResult 只有 cancel）；"计算确实跑完"未做计时验证 |

> 上述行为同时写进 [CONTRACT.md](./CONTRACT.md)（§1.7 / §3.2 / §4.1 / §9.4 / §9.6），
> 并由 `test/test_contract_audit.py` 的 29 条新断言做「契约 ↔ 实现」双向锁定。

### 5.2 P1-1 工具箱与许可探测的覆盖状态（2026-11-30 本轮，如实标注）

| 项 | 状态 | 证据 |
|---|---|---|
| **工具箱+许可探测不再恒空**（`ver` + `license(test)`，整次探测 ~0.1 s） | **已测（真机三路径）** | 真机 R2026b：冷启动 batch、附着会话（登记缓存）、附着会话（旧缓存缺字段现场补探）三条路径均报出真实清单 `MATLAB 26.2 / MATLAB Copilot 26.2 / Simulink 26.2` 及许可可用性；`provenance.matlab.toolboxes` 与 `doctor` 逐字一致（`test_p1_toolbox_probe.py::TestRealToolboxProbe`，本轮 2/2 通过） |
| **缺件点名报错**（声明了工具箱依赖的能力） | **已测（契约级 + 真机）** | 契约级：假后端验 `CAPABILITY_DEPENDENCY_MISSING` 点名缺什么、许可不可用单独点名、探测失败走 `CAPABILITY_UNAVAILABLE`；真机：声明 `Lidar Toolbox` 的能力在调用 MATLAB 前退 4 并点名 |
| **探测失败不静默** | **已测（契约级 + 白盒）** | `toolboxes_error` 显式留痕（doctor 检查 ok=false、provenance 带原因）；daemon 快路径对旧版会话缓存显式标注并给 `session restart` 补救；RunMat 标注"未探测"而非空数组 |
| **快路径零回归** | **已测** | 探测只在会话登记/doctor/缺件预检时发生；daemon 快路径读缓存，本轮隔离 home 实测 10 次端到端：中位 **265.9 ms** / p95 **339.7 ms** / min 237.1 ms（transport=daemon-socket），与改前同量级 |

### 5.3 int64 精度与包目录 CWD 复核（2026-11-30）

| 项 | 状态 | 证据 / 边界 |
|---|---|---|
| int64/uint64 出参精度诊断 | **已测（真机 daemon 会话）** | 改前 `int64(9007199254740993)` 退 0 且 warnings 为空；改为按整数原值与 `flintmax(2^53)` 比较，±2^53 不告警，±(2^53+1)、int64 min、uint64 max 告警。测试见 `test_int64_precision.py`；真机项需 `MATLAB_CLI_REAL_TESTS=1` |
| 显式 `--cwd +pkg` | **已测（假后端 + 真机）** | `cap_dir` 仍为父目录时成功；`--cwd` 是 MATLAB 执行目录，不是能力扫描根 |
| 进程 CWD 位于 `+pkg`，复用正常会话 | **已测（假后端 + 真机）** | (a) 无 `--cap-dir`、由 `MATLAB_CLI_CAP_DIR` 指定父目录；(b) 显式 `--cap-dir <父目录>`：均退 0、返回 3 |
| 从 `+pkg` 启动新 holder | **受控复现未失败（真机）** | 使用临时 `+demo/util.m` 与全新私有 HOME，从 `+demo` 执行 `session start --detached --cap-dir <父目录>`，随后 `run demo.util` 退 0、返回 3。此前一次启动后退出的观察不稳定，不能作为行为承诺；审核所述进程 CWD 失败条件未复现 |
| `cap_dir` 根目录本身为 `+pkg` | **已测（假后端）** | 后端启动前退 2 `USAGE_BAD_ARGUMENT`；与显式 `--cwd` 无关 |

---

## 6. 怎么自己核对

    # 机器可读的能力面（13 个能力域 + 工具箱/许可探测）
    matlab-cli doctor --surface

    # 完整类型映射表（27 个类、三档支持级别、原因与错误码）
    matlab-cli schema --what type-mapping

    # 机器可读的契约（信封 JSON Schema / 退出码与错误码字典）
    matlab-cli schema --what envelope
    matlab-cli schema --what errors

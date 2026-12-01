# MATLAB CLI 执行后端选型（带实测）

> 结论先行：**主后端 = 官方 MATLAB Engine API for Python；退路 = 官方 `matlab -batch`；冒烟替身 = RunMat；无许可退路 = GNU Octave。**
> 自研的部分是**编排层**（契约、能力发现、provenance、会话管理、退出码、编码通道），不是 MATLAB 运行时。
>
> 本文所有【实测】数字来自一台实测机（2026-11-29，MATLAB R2026b Update 1 / 26.2.x，Windows x64）。
> 【官方文档】给 URL，【推断】明确标注。
>
> **⚠️ 口径更新（v1.3，2026-11-30）**：本文是**选型**文档，`2.2 的延迟数字是
> **v1 选型期**（2026-11-29，v1.0 代码：每次调用新起 MATLAB 或走引擎握手）的实测留档，
> 用来支撑"为什么选 Engine API"。**现行口径**（v1.1/v1.2 起：常驻进程兼当请求服务端）
> 见 [docs/PERFORMANCE.md](./docs/PERFORMANCE.md)：跨进程附着共享会话
> **中位 220–226 ms（n=10）**、冷路径 **13.0–14.9 s（n=3）**。
> 本文凡是描述"现在是多少"的措辞都已按现行口径更新，或标注为**选型期留档**。

---

## 0. 本机事实（先摆事实）

| 项 | 值 | 来源 |
|---|---|---|
| MATLAB | R2026b Update 1，26.2.x | 【实测】`matlab -batch "disp(version)"` |
| 安装路径 | `matlab`（在 PATH 中） | 【实测】 |
| 许可 | `license('test','MATLAB')` = 1 | 【实测】 |
| 已装工具箱 | MATLAB / MATLAB Copilot / Simulink（**仅 3 个**） | 【实测】`ver` |
| Windows ANSI 代码页 ACP | **936（GBK）** | 【实测】`GetACP` |
| Python | 3.12.x，venv 自建（路径不入仓） | 【实测】 |
| Octave | **未安装**（`octave` / `octave-cli` 均不在 PATH） | 【实测】 |

> 中文 Windows 的 ACP=936 是本轮最重要的环境事实：MATLAB 的控制台输出与命令行参数都跟随 ACP，
> 而 .NET 报的 `Encoding.Default.CodePage=65001` 是 .NET Core 的内部默认值，**不代表 Windows ACP**。
> 这一点在下面"结构化出入参"一列反复咬人。

---

## 1. 六候选对比表

| 维度 | 1 官方 batch | 2 官方 Engine API for Python | 3 官方 MCP Core Server | 4 MATLAB Compiler / Runtime | 5 RunMat | 6 GNU Octave |
|---|---|---|---|---|---|---|
| **启动开销** | **冷启动中位 15.120 s**（3 样本 15.973 / 15.120 / 14.936；另一次 15.296 s）【v1 选型期实测；**现行 13.0–14.9 s**（n=3）】 | **5.544 s**（bench 实测）；另三次 5.404 / 8.04 / 8.94 s【实测】→ 区间 5–9 s。**有共享会话时这笔开销不必付**（附着耗时 0.89 s【v1 选型期】；**现行 220–226 ms**，n=10）【实测】 | 由 MCP 客户端拉起，内部同样付 MATLAB 启动税；官方未公布本机口径 | 编译期一次性；产物启动极快【推断】 | Rust VM 解释器，"fast-startup VM"，毫秒到百毫秒级【官方文档，未在本机实测】 | 进程启动通常 < 1 s【推断】 |
| **单次调用延迟** | 约等于冷启动（每次都付）【实测】 | **必须分场景**（**现行口径**）：独立进程冷启动 **13.0–14.9 s**；跨进程附着共享会话 **220–226 ms**；进程内热调用 **1.45 ms**；走完整协议 **6.09 ms**（§2.2 是 v1 选型期留档）【实测】 | 同 1 或 2 | 约等于进程启动【推断】 | 解释执行；README 定位"更快"指的是融合/编译路径【官方文档】 | 通常比 MATLAB 慢【官方文档】 |
| **能否常驻** | 否（进程结束即退出） | **是**：`start_matlab()` 常驻；**`matlab.engine.shareEngine` 可跨进程共享**（实测会话名 `MATLAB_27728`）【实测】 | 是（客户端持有连接期间） | 否（产物独立进程） | 是 | 是 |
| **结构化出入参** | **否**：stdout 是 **GBK 字节**（UTF-8 解码得到 U+FFFD 乱码）；且**双引号会被 Windows 命令行解析器吃掉**（`disp("X")` 实际执行成 `disp(X)`）【实测】→ 必须自建文件通道 | **部分**：引擎能回传 MATLAB 值但类型受限（见 §2.3）；**消息里的中文解码正确**（引擎自己处理代码页）【实测】 | 返回结构由各工具定义 | 否（固定产物） | 需自建 | 需自建 |
| **许可与分发成本** | 需本机 MATLAB 许可；**MATLAB 不可再分发** | 同左；`matlabengine` wheel 仅 **21 KB**（不含二进制，运行时定位本机 MATLAB）【实测】 | BSD-3 风格 + 条款"**仅限配合 MathWorks 产品与服务使用**"，且"**不得多用户共享**"【官方文档】 | MATLAB Compiler 是**付费产品**；MATLAB Runtime **免版税、可随产品分发**、版本与编译版本绑定【官方文档】 | **BSL-1.1 + Free Use Grant = source-available，非 OSI 开源**；免费条件：个人 / 高校 / 开源贡献者 / 250 人以内且营收 1000 万美元以下【官方文档】 | **GPL-3.0**【官方文档】 |
| **Windows 可用性** | 是；**唯一官方脚本化入口**，`-h` 实测选项表见 §3 | 是（本机实测跑通） | 是（官方提供 Windows release 二进制，Go 写的） | **本机未安装**（无 `mcc.exe`，`toolbox/compiler` 仅 `ui/`）；Runtime 本机也未装 | 是（README 给 `iwr https://runmat.com/install.ps1` + `iex`） | 是（官方提供 Windows 版） |
| **成熟度证据** | 官方，随 R2026b 发布；`-h` 选项表稳定【实测】 | 官方，PyPI `matlabengine` **26.2.5**（与 R2026b 26.2 匹配）【实测】 | **1887★ / 148 forks / 24 open issues**，最近 push **2026-11-26**，建仓 2025-10，Go 实现；license=**NOASSERTION**（引 LICENSE.md 原文）【实测·GitHub API 2026-11-29】 | 官方 GA 产品线 | **278★ / 12 forks / 6 open issues**，最近 push **2026-11-26**，建仓 **2025-07-28（仅 16 个月）**，release v0.7.2，Rust，CI `ci.yml`；license=**NOASSERTION**（BSL-1.1 原文）【实测·GitHub API 2026-11-29】 | **685★ / 112 forks**，最近 push **2026-11-29**，最新 release **release-11-3-0**，GPL-3.0（GitHub 是镜像，主仓在 Savannah）【实测·GitHub API 2026-11-29】 |
| **定位结论** | **退路 / 对照基线** | **主后端** | **不用**（做执行后端） | **不用**（固定算法交付场景可选） | **冒烟替身** | **退路**（无 MATLAB 许可时） |

---

## 2. 决定性实测：Engine API for Python

### 2.1 装得上吗？装得上，而且很轻

- PyPI 包名是 `matlabengine`（**不是** `matlab-engine`），版本 **26.2.5**，与 R2026b（26.2）匹配。
  【官方文档】<https://ww2.mathworks.cn/help/matlab/matlab_external/install-matlab-engine-api-for-python.html?lang=en>
- wheel 只有 **21 KB**（`matlabengine-26.2.5.tar.gz`）——**不含 MATLAB 二进制**，只是一个 launcher：
  安装后 `matlab/engine/_arch.txt` 指向本机的
  `<MATLAB 安装目录>\extern\engines\python\dist\matlab\engine\win64` 与 `<MATLAB 安装目录>\externin\win64`。【实测】
- `import matlab.engine` 成功。`find_matlab()` 返回 `()`——它列的是**共享会话**而不是安装位置，不是"没找到 MATLAB"。【实测】

### 2.2 冷启动与热调用（**v1 选型期**实测留档，2026-11-29）

**先分清三条口径** —— 单说"从 15 秒降到 6 毫秒"会让人误以为默认用法就是 6 ms。
>
> ⚠️ 本节数字取自 **v1.0 代码**（那时还没有"常驻进程兼当请求服务端"）：
> 跨进程附着共享会话当时是 **778.3 ms**；v1.2 起同样的用法是 **中位 220–226 ms（n=10）**。
> 现行数字与可复跑命令见 [docs/PERFORMANCE.md](./docs/PERFORMANCE.md)。

| 口径 | 单次调用中位 | 样本 | 成立条件 | 谁会命中 |
|---|---|---|---|---|
| **A 独立进程·冷启动** | **15909.4 ms**（min 15851.6 / max 16147.4） | n=5 | 每个 CLI 进程自己起一份 MATLAB | **默认状态**；Agent 不做任何前置动作时 |
| **C 跨进程·附着共享会话** | **778.3 ms**（min 754.7 / max 806.3） | n=5 | 先 `session start --detached`，CLI 进程自动附着 | 先起了会话的 Agent |
| **B 进程内·热调用** | **6.516 ms**（min 5.148 / max 13.451） | n=30 | 同一进程内复用同一 MATLAB，走完整协议 | 单个长驻进程内的连续调用；**Agent 一次一进程时拿不到** |

- A → C = **快 20.4 倍**；A → B = **快 2441 倍**。
- B 的前置成本：进程内 attach 到共享会话 **0.892 s**，attach 后首调 **32.78 ms**。
- 起一个共享会话的一次性成本：`session start --detached` = **6307 ms**。

| 其它基准 | 数值 | 样本 |
|---|---|---|
| Engine 冷启动 `start_matlab()` | **5.404 s** / **5.544 s** / 8.04 s / 8.94 s | 4 次独立实测，区间 5–9 s |
| `-batch` 冷启动 | **中位 15.120 s**（另一次 15.296 s） | 3 样本 15.973 / 15.120 / 14.936 |
| Engine 原始热调用 `eng.sqrt(42.0)` | **中位 1.452 ms**（另一次 1.787 ms；min 0.91 / max 338.8） | 30 次 |

> ⚠️ **表述纪律**（本轮返工重点）：
> **"15.12 s → 6.088 ms（2484 倍）"只在复用同一个 MATLAB 进程时成立。**
> （这两个数是 **v1 选型期**的实测；现行快路径是 **中位 220–237 ms**，见 docs/PERFORMANCE.md）
> Agent 逐次起进程调用 CLI、又不先起共享会话，每次仍然付约 **13–15 秒**启动税（A 口径；v1 选型期实测约 16 秒）。
> 选型结论不变（Engine API 仍是唯一同时满足常驻/官方/许可合规/Windows 可用的后端），
> 但**收益的前提必须写清楚：先 `session start --detached`**。
> 原始数据：`artifacts/paths_measurement.json`。

> 用户先前测到的 30.4 s 与本轮 15.3 s 的差异：前者应为更冷的首次启动（许可签出 + 文件缓存未热），
> 本轮是缓存已热后的重复测量。**保守口径：一次冷调用 15–30 s。**

### 2.3 结构化返回的真实类型限制（实测矩阵）

| MATLAB 值 | Python 类型 | 可否直接 JSON 化 | 说明 |
|---|---|---|---|
| `42.0` | `float` | 是 | |
| `[1 2 3]` / `magic(3)` | `matlab.double`（二维） | 否（默认序列化器） | 必须自行转 list / 嵌套 list |
| `true` | `bool` | 是 | |
| `int32(7)` | 整型 | 是（MATLAB 侧 jsonencode 得 `7`） | |
| `3+4i`（复数） | 复数 | 否 | MATLAB 侧 jsonencode 直接报错："无法将 double 类的复数值对象编码为 JSON 格式的文本" → 本 spike 转成 `{real, imag}` |
| `'hello'` | `str` | 是 | |
| `['a';'b']`（char 列） | `str` | 注意 | MATLAB 侧 jsonencode **拼成 `"ab"`**，列结构丢失（字符矩阵按行拼接） |
| `"hi"`（string）/ `["a","b"]` | `str` / list | 是 | |
| cell | 嵌套 list | 是 | |
| struct | `dict` | 是 | |
| struct 数组 | list | 是 | |
| **function_handle** | — | 否 | jsonencode 报错："无法将 function_handle 类的对象编码为 JSON 格式的文本" → 本 spike 显式报 `mc:unsupported` |
| **table** | — | 否 | jsonencode 不支持 → 显式报 `mc:unsupported` |
| categorical | — | 否 | 同上 |
| **sym** | — | — | 本机**未装 Symbolic Math Toolbox**：报"函数或变量 'sym' 无法识别" |

**结论**：Engine 本身**不提供**"任意 MATLAB 值 ↔ JSON"的通用通道。
必须自建一层规范化（数值/字符/结构体/cell 可用；复数/函数句柄/table/categorical/symbolic 要显式定义策略）。
这正是"自研 CLI 的价值在编排层"的直接证据。

### 2.4 异常映射（实测）

| MATLAB 侧 | Python 侧 |
|---|---|
| `error('my:code','boom %d',7)` | `matlab.engine.MatlabExecutionError` |
| 未定义函数 | 同上（"函数或变量 'xxx' 无法识别"） |
| 语法错误 | 同上（"'=' 运算符的使用不正确"） |
| 索引越界 | 同上 |
| `warning(...)` | **不抛异常**，只在 stderr 打印 |

**实测坑（两条都很反直觉，v1 必须绕开）**：

1. `eng.eval` 的默认 `nargout=1`。于是 `eng.eval("disp(1)")`、`eng.eval("error('x')")` 全都报
   **"输出参量太多"**，而 `eng.eval("x = magic(4)")` 报 **"'=' 运算符的使用不正确"**（eval 只吃表达式，不吃语句）。
   → **引擎里一律用 `feval(fn, ..., nargout=0/1)`，不要用 `eval`。**
2. `eng.eval` 里**嵌套单引号会被吃掉**：`eng.eval("version('-release')")` → 报"函数或变量 'release' 无法识别"。
   → 参数一律用 `feval` 的独立参数位传，不在字符串里嵌引号。

### 2.5 shareEngine：多进程共享一个 MATLAB，可用

| 项 | 实测 |
|---|---|
| MATLAB 侧函数位置 | `<MATLAB 安装目录>\toolbox\matlab\external\engines\engine_api\+matlab\+engine\shareEngine.m`（`which` 查得到，**无需 addpath**） |
| 正确调用 | `eng.feval('matlab.engine.shareEngine', nargout=0)` —— **包名 + nargout=0** |
| 错误调用 1 | `eng.shareEngine()` → 报"函数或变量 'shareEngine' 无法识别"（走根命名空间） |
| 错误调用 2 | `eng.feval('matlab.engine.shareEngine', nargout=1)` → **"输出参量太多"**（该函数无返回值） |
| 结果 | `find_matlab()` → `['MATLAB_27728']`（名字 = `MATLAB_<pid>`） |
| 跨进程复用 | 是：另起 Python 进程 `connect_matlab('MATLAB_27728')` 成功调用，墙钟 **543–891 ms/次** |

---

## 3. 官方 `matlab -batch` 的逐项实测

`matlab -h` 实测输出的 **Windows 版合法选项全集**（R2026b）：

    matlab [-? | -h | -help]
           [-c licensefile]
           [-nosplash]
           [-singleCompThread]
           [-batch MATLAB_command | -r MATLAB_command]
           [-sd folder | -useStartupFolderPref]
           [-logfile log]
           [-wait]
           [-noFigureWindows]
           [-automation] [-regserver] [-unregserver]
           [-jdb [port]]
           [-nouserjavapath]
           [-softwareopengl | -nosoftwareopengl]

| 选项 | 实测行为 |
|---|---|
| `-batch` | **官方非交互入口**。**出错时退出码 = 1**（stderr 尾部 `ERROR: MATLAB error Exit Status: 0x00000001`），成功 = 0。冷启动 **13.0–14.9 s**（现行实测 n=3；v1 选型期实测 15.1 s） |
| `-r` | **Windows 上是"发射后不管"**：启动器立刻返回（实测 51 ms / 55 ms），**MATLAB 在后台继续跑**（实测留下 2 个后台 MATLAB 进程）。加 `-wait` 才等（实测 14.071 s）。而且 `-r` 的 stdout **抓不到**（实测 outBytes=0）→ **不可用于脚本化** |
| `-nodisplay` | **Windows 上不被识别**，MATLAB 打印警告"无法识别的命令行选项: nodisplay"（Linux/macOS 才有） |
| `-nodesktop` | 接受且无警告（虽不在 `-h` 表里） |
| `-nojvm` | 同 `-nodisplay`，不被识别 |
| `-logfile <f>` | **是"复制一份输出到文件"，不会把 stdout 清空**（实测 stdout 仍有 16 bytes，文件里也有） |
| `-singleCompThread` | 接受，无警告；耗时无显著差异（16.258 s） |
| `-c <licensefile>` | 传伪造 license `00000-00000-00000-00000` 时**仍 exit 0 并正常执行**（回落到默认许可源）→ `-c` 是"指向 license 文件"而非"指定 license 号" |
| `-wait` | 让启动器等 MATLAB 真正结束（`-r` 必配） |
| `-h` | 打印帮助后**不退出**（实测 48 ms 后仍挂着，被超时杀掉）——别在脚本里用 |
| `-nosplash` / `-sd` / `-noFigureWindows` / `-automation` / `-jdb` | 本轮未逐项实测（`-h` 表列出） |

**两次 `-batch` 有无缓存差异？** 无显著差异：9 次测量落在 **15.2–16.6 s**，中位 **15.3 s**，离散度小于 10%。
启动税是**结构性的**，不是缓存能消掉的。

---

## 4. 开源候选逐个给成熟度证据

> **数据来源与抓取时间**：GitHub REST API `https://api.github.com/repos/<owner>/<repo>`，
> 经**服务端侧**抓取（我本机 IP 的匿名 API 配额当日已耗尽，返回 403 rate limit）。
> **抓取日期：2026-11-29 23:33 (GMT+8)**；同一批数据用 shields.io 交叉验证（stars/forks/last-commit 一致）。
> 许可证原文引自各仓 LICENSE 文件（raw.githubusercontent.com）与 PyPI 元数据，抓取日期同为 2026-11-29。

### 4.1 RunMat —— **github.com/runmat-org/runmat**（活跃主仓）

> **先澄清一个易混点**：`github.com/sungoku/runmat` 与 `github.com/runmat-org/runmat` 是**两个不同的仓库**。
> API 实测：`sungoku/runmat` 的 `fork=true`、`parent=runmat-org/runmat` —— 它是作者**自己主仓的 fork**，
> 停在 2025-12-12 不再更新（0 star / 0 fork）。**项目本体已迁到组织账号 `runmat-org/runmat`**，下面所有活跃度数据都指它。

| 证据 | 值 |
|---|---|
| 真实路径 | **github.com/runmat-org/runmat**（非 sungoku/runmat） |
| star | **278** |
| forks | **12** |
| open issues | **6** |
| 最近 push | **2026-11-26T02:48:29Z**（距抓取 3 天） |
| 建仓时间 | 2025-07-28 ⇒ **项目仅 16 个月大** |
| 最新 release | **v0.7.2** |
| archived | false |
| license（GitHub 字段） | **NOASSERTION**（GitHub 侧无法归类为标准 SPDX） |
| CI | GitHub Actions workflow `ci.yml` 存在（README badge 指向 actions/workflow/status/runmat-org/runmat/ci.yml） |
| 语言 | Rust（另有 crates.io 与 npm 发行） |
| 许可 | **BSL-1.1（Business Source License 1.1）+ Additional Use Grant** —— GitHub 字段 NOASSERTION 与原文一致；**source-available，明确不是开源** |
| Free Use 条件（FREE-USE.md 原文） | 个人自用 / 高校教学研究 / 开源项目贡献者 / 组织 250 人以内且年营收 1000 万美元以下；任何人都可非生产使用 |
| 禁止 | **不能做 Competing Offering**（例如托管 RunMat 服务） |
| Free Use 条件（原文） | 个人自用 / 高校教学研究 / 开源项目贡献者 / 组织 250 人以内且年营收 1000 万美元以下；任何人都可非生产使用 |
| 禁止 | **不能做 Competing Offering**（例如托管 RunMat 服务） |
**许可原文**（`https://raw.githubusercontent.com/runmat-org/runmat/HEAD/LICENSE.md`，抓取 2026-11-29）：

    Business Source License 1.1
    Licensor:             Dystr, Inc.
    Licensed Work:        RunMat, version 0.7.0 and later, including the
                          development versions that precede 0.7.0. The Licensed
                          Work is (c) 2025-2026 Dystr, Inc.
    Additional Use Grant: The Additional Use Grant is set out in the FREE-USE.md
                          file distributed with the Licensed Work, which forms
                          part of this License.
    Change Date:          Three years after the date each version of the
                          Licensed Work is first published.
    Change License:       Apache License, Version 2.0
    ...
    The Business Source License (this document, or the "License") is not an Open
    Source license. However, the Licensed Work will eventually be made available
    under an Open Source License, as stated in this License.

⇒ **三年后转 Apache-2.0**；在此之前是 source-available，不是 OSI 开源。

| README 原文（能力面） | "runs MATLAB-syntax .m files with automatic operation fusion, a high-performance compiler"；"2,300+ documented built-in functions"；支持 "arrays, functions, classes, packages"；CLI 有 `runmat` / `runmat compile` / `runmat check` / `runmat test` |
| Windows | README 直接给 `iwr https://runmat.com/install.ps1` + `iex` |

**判定**：**不能当主后端**。理由：(1) 许可不是开源，商用有营收门槛且禁托管服务；
(2) 2 300+ 函数相对 MATLAB 本体加工具箱仍有明显缺口（尤其工具箱）；
(3) 数值结果与 MATLAB 不保证逐位一致，而我们要的就是 MATLAB 的权威语义。
**可以当"无 MATLAB 许可环境下的冒烟替身"**：跑语法与基础数值冒烟，且装起来很轻。

### 4.2 GNU Octave

| 证据 | 值 |
|---|---|
| 当前版本 | **11.3.0**（GNU FTP 目录 11.x 最高为 11.3.0；GitHub 镜像 gnu-octave/octave 最新 release 标签 `release-11-3-0`） |
| star（GitHub 镜像） | **685**（注意：Octave 主仓在 Savannah，GitHub 只是镜像） |
| 最近提交 | **today**（极活跃） |
| 许可 | **GPL-3.0**（官网 <https://octave.org/>："licensed under the GNU General Public License (GPL)"） |
| CLI 形态 | `octave-cli --eval "..."`、`--no-gui`、`--norc`（官网："The Octave interpreter can be run in GUI mode, as a console, or invoked as part of a shell script"） |
| 与 MATLAB 差异 | 官网措辞是 "**drop-in compatible with many** Matlab scripts"（很多，不是全部）；语法大体兼容，但**工具箱/包生态缺口大** |
| Windows 成本 | 官方提供 Windows 版；安装包为数百 MB 量级 —— **本机未装，体积未实测**，需用户拍板才装 |
| 本机状态 | **未安装** |

**判定**：**退路**。在没有 MATLAB 许可的环境里当替身；要接受"工具箱缺口 + 与 MATLAB 语义不等价"。

### 4.3 jupyter-matlab-proxy（MathWorks 官方 Jupyter 内核）

| 证据 | 值 |
|---|---|
| **真实仓库路径** | **github.com/mathworks/jupyter-matlab-proxy**（官方 MathWorks 组织账号下；不是 `mwiede/`，也不是 `matlab/`） |
| star | **390**（来源 api.github.com/repos/mathworks/jupyter-matlab-proxy，抓取 2026-11-29 23:33；shields 交叉一致） |
| forks | **59** |
| open issues | **14** |
| 最近 push | **2026-11-12T11:46:20Z** |
| 建仓时间 | 2020-12-15（**5 年半**，比 RunMat 老得多） |
| archived | false |
| license（GitHub 字段） | **NOASSERTION**（非标准 SPDX） |
| PyPI | `jupyter-matlab-proxy` **0.21.0**，wheel 0.16 MB / sdist 5.68 MB，Python 3.10–3.14 |
| 许可原文 | 仓库 LICENSE 文件在 HEAD 路径**取不到（404）**，改引 PyPI 元数据（`https://pypi.org/pypi/jupyter-matlab-proxy/json`，抓取 2026-11-29）：**"MATHWORKS CLOUD REFERENCE ARCHITECTURE LICENSE"**，BSD-3 变体 + 第 3 条 "licensed to you solely for use in conjunction with MathWorks products and service offerings" |
| Windows | 官方 README："Windows (supported from v0.6.0)" |
| 要求 | MATLAB **R2020b+** 且在 PATH |
| 能力 | 在 Jupyter 里跑 MATLAB 代码、在浏览器里开 MATLAB Desktop、编辑 .m 文件 |

**判定**：**不是 CLI**。它是 Jupyter 内核，对"Agent 调 MATLAB 代码"没有直接价值（Agent 不在 Notebook 里）。

### 4.4 官方 MATLAB MCP Core Server —— github.com/matlab/matlab-mcp-server

> MathWorks 博客（2025-10-31 发布公告）里写的仓库名是 `matlab/matlab-mcp-core-server`，
> **现在该地址重定向到 `matlab/matlab-mcp-server`**（实测 API 重定向），以新名为准。

| 证据 | 值 |
|---|---|
| 真实路径 | `github.com/matlab/matlab-mcp-core-server` **请求会重定向到 `github.com/matlab/matlab-mcp-server`**（API 返回的 `full_name` 即新名） |
| star | **1887**（api.github.com，抓取 2026-11-29 23:33；shields 显示 1.9k，一致） |
| forks | **148** |
| open issues | **24** |
| 最近 push | **2026-11-26T17:11:31Z**（距抓取 3 天） |
| 建仓时间 | 2025-10-22 |
| archived | false |
| license（GitHub 字段） | **NOASSERTION** —— GitHub 侧无法归类为标准 SPDX，**故引用其 LICENSE 文件原文**（见下） |
| 实现语言 | **Go**（官方给 `go install github.com/matlab/matlab-mcp-server/cmd/matlab-mcp-server@latest`） |
| 发行 | 官方提供 Windows/Linux/macOS 预编译 release 二进制 |
| 工具面 | `detect_matlab_toolboxes` / `check_matlab_code`（静态检查，不执行）/ `evaluate_matlab_code` / `run_matlab_file` / `run_matlab_test_file` |
| 资源 | `matlab_coding_guidelines`、`plain_text_live_code_guidelines` |
| 许可 | 见下方 LICENSE.md 原文引用 |
| 遥测 | 默认开启，`--disable-telemetry=true` 可关 |

**许可原文**（`https://raw.githubusercontent.com/matlab/matlab-mcp-server/main/LICENSE.md`，抓取 2026-11-29）——
GitHub 侧 license 字段是 NOASSERTION，正是因为它在 BSD-3 三条款之外**加了第 3 条限用条款**：

    Copyright 2025-2026 The MathWorks, Inc.
    All rights reserved.
    Redistribution and use in source and binary forms, with or without modification,
    are permitted provided that the following conditions are met:
    1. Redistributions of source code must retain the above copyright notice ...
    2. Redistributions in binary form must reproduce the above copyright notice ...
    3. In all cases, the software is, and all modifications and derivatives of the
       software shall be, licensed to you solely for use in conjunction with
       MathWorks products and service offerings.

另外其 README 的 Licensing 段明写："MCP servers are only permitted to be used with MATLAB in
accordance with the MathWorks Software License Agreement, and **must not be shared by multiple
users**."

**它解决的是什么**：把 MATLAB 变成 MCP 工具，让 Claude Code / Cursor / Codex 这类 AI 客户端能
"起 MATLAB → 写代码 → 跑 → 看结果"。它**就是"Agent 调 MATLAB"的官方答案**。

**与 Engine API 的关系**：二者是**互补的两层**——MCP Server 是"对外的 Agent 协议面"，
Engine API 是"对内的执行机制"。我们要做的 CLI 定位是"Agent 与脚本的命令行入口"，
与 MCP Server 功能有重叠但**契约不同**（MCP 是给 LLM 的工具调用协议；我们要给脚本/人/Agent 一套稳定 CLI 契约 + 退出码 + provenance）。

**判定**：**不用**（不作为执行后端），但**必须知道它存在**——它是官方给出的"Agent 调 MATLAB"路线。
v1 应当：主后端用 Engine API，**不重造 MCP 协议**；将来若要接 MCP，直接用官方 server 而不是自造。

### 4.5 "有没有成熟的 MATLAB CLI 开源项目？"

**明确回答：没有。**

| 项目 | 为什么不算"成熟的 MATLAB CLI" |
|---|---|
| RunMat | 最接近，但：1 许可 **BSL-1.1 明确不是开源**（原文 "is not an Open Source license"），三年后才转 Apache-2.0；2 是**很新的项目**（建仓 2025-07-28，到 2026-11 仅 16 个月，278★，release v0.7.2）；3 没有面向 agent 的 CLI 契约（退出码表 / JSON 信封 / provenance 一套都没有）；4 数值不保证与 MATLAB 等价；5 项目本体已从个人仓 `sungoku/runmat` 迁到组织仓 `runmat-org/runmat`，旧仓是休眠 fork（0★，停在 2025-12） |
| GNU Octave | 是成熟实现，但它是**另一种语言**，不是 MATLAB 的 CLI；工具箱缺口大 |
| jupyter-matlab-proxy | 是 Jupyter 内核，不是 CLI |
| matlab-mcp-server | 官方，但是 **MCP 协议**，不是 CLI 契约；且明确"不得多用户共享" |
| 各类 `matlab` PyPI wrapper / 小 CLI 包 | 无 star / 无 CI / 无契约，不构成"成熟项目" |

→ **"成熟的 MATLAB CLI 开源项目"这个品类是空的。**
官方提供的是**运行机制**（`-batch` / Engine API / MCP Server），不是**命令行产品形态**
（能力发现 + JSON 契约 + 退出码 + provenance + 会话管理）。**这正是我们要自研的那一层。**

---

## 5. 结论

### 5.1 执行后端选谁

| 角色 | 选谁 | 一句话理由 |
|---|---|---|
| **主后端** | **官方 Engine API for Python** | 唯一同时满足：常驻（省掉 13–15 s 启动税）、官方维护、许可合规、Windows 实测跑通、热调用 1.787 ms |
| **退路 / 对照** | **官方 `matlab -batch`** | 无 Python 环境 / 引擎起不来时的唯一可靠路径；同时是性能对照基线 |
| **冒烟替身** | **RunMat** | 无 MATLAB 许可时做语法与基础数值冒烟；**不能**进生产路径 |
| **退路（无许可）** | **GNU Octave** | 完全没有 MATLAB 时的最后退路 |
| **不用** | MATLAB Compiler / Runtime | 是"把固定算法交付给终端用户"的发布形态，不适合交互式、参数化、随叫随到的 CLI 调用 |
| **不用** | 官方 MCP Core Server | 解决的是 Agent 协议问题，不是 CLI 契约问题；官方已提供，不需要重造 |

### 5.2 我们自己写哪一层 / 哪些绝不自己写

**自己写（编排层，全部是"确定性契约"，不是数值内核）：**

1. **能力发现**：扫 .m 文件 → 能力目录（id / 参数签名 / sha256）
2. **输入输出契约**：JSON 信封、schema 校验、错误码
3. **退出码表**：可判定的机器语义
4. **provenance**：MATLAB release、函数文件 sha256、调用时刻、参数、后端、耗时
5. **常驻会话管理**：会话登记、跨进程复用、孤儿回收
6. **超时与取消语义**
7. **编码通道**：Python↔MATLAB 的 UTF-8 文件通道（绕开 GBK 控制台）
8. **后端抽象**：engine / batch 双后端 + 自动降级

**绝不自己写：**

1. **数值内核**（MATLAB 的算法实现）——绝不重写
2. **许可 / 许可管理**——不自研、不绕过、不代理
3. **MATLAB 语言解析器**——用 MATLAB 自己的（RunMat / Octave 也不碰）
4. **工具箱**——缺失就是缺失，不做近似替代

### 5.3 这一轮明确不做的事

- 不装 Octave（体积数百 MB，且本轮结论不依赖它）—— 留给用户拍板
- 不申请 license / 不注册账号 / 不付费
- 不重造 MCP 协议
- 不做数值内核的任何替代实现

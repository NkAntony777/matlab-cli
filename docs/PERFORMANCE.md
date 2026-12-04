# PERFORMANCE —— matlab-cli v1.8 性能规格

> 口径：**一条命令的端到端墙钟**（独立进程），不是进程内耗时。
> 每个数字都有**可复跑的命令**；测量工具是 `tools/measure-latency.py`。
>
>    python tools\measure-latency.py --json out.json   # 全量测量
>    python tools\measure-latency.py --quick          # 快子集
>    python tools\measure-latency.py --check          # **回归护栏**（超标即非零退出）
>
> **安全警告**：全量 `--check` 会进入 `fresh_session()`，现在**必须显式设置私有
> `MATLAB_CLI_HOME`**，只停止该 HOME 登记的会话；共享列表含未登记会话时拒绝继续。
> 仍建议只在独占机器运行。**本轮已做最小真机验证（主代理执行），完整三轮
> `--check` 未跑**。
>
> **数字来源**：本文大部分真机数字来自主代理此前轮次，作为历史参考；本轮最小真机
> 结果单列在 §9.5，不冒充完整三轮回归。
>
> 实测机：Windows 10 / MATLAB R2026b Update 1 / Python 3.12.x。

---

## 0. 一句话

**默认路径已经从 ~603 ms（v1.0）压到 ~332 ms（v1.8 公开版基线，数字沿用 2026-12-01 21:28 空闲机实测：中位 332.23 ms，n=20）**,
（v1.1–v1.3 那几轮空闲机实测曾到 220–237 ms、负载机约 263 ms；机器更闲时手工连测到 125–142 ms ——
这些是**历史观测**，见 §1 的逐轮记录；对外一律以 `tools/perf-baseline.json` 为准），
做法是让**常驻会话兼当请求服务端**：CLI 进程不再 `import matlab.engine`、
不再做引擎握手。

| 路径 | v1.0 | v1.8（当前基线 2026-12-01 21:28，数字沿用） | 说明 |
|---|---|---|---|
| 冷路径（每次新起 MATLAB） | 14356 ms | **15.82 s**（中位 15815.97 ms，n=3） | MATLAB 自己的启动税，本 CLI 压不动 |
| 快路径（附着常驻会话） | 680 ms | **332.23 ms**（中位，n=20；p95 370.31 ms） | **传输换成本地 socket** |
| 首次调用（无会话） | 需手动 `session start`（~7 s） | **自动拉起（~7 s）** | 免预热 |

---

## 1. 端到端墙钟（中位数 + p95）

| 口径 | n | 中位数 | p95 | min | max |
|---|---|---|---|---|---|
| 裸 Python 解释器启动（对照基线） | 5 | 64.39 ms | 73.47 ms | 60.07 | 73.47 |
| `import matlab.engine` | 5 | 183.61 ms | 196.83 ms | 155.38 | 196.83 |
| `import matlab_cli.core`（本项目自己的 import） | 5 | 109.98 ms | 114.69 ms | 107.78 | 114.69 |
| **冷路径**（`--backend batch`，每次新起 MATLAB，**2026-12-01 基线**） | 3 | **15815.97 ms** | 16641.41 ms | — | — |
| **快路径**（`auto`，附着常驻会话，**2026-12-01 基线**） | 20 | **332.23 ms** | 370.31 ms | — | — |
| 冷路径（历史轮：2026-11-30 及更早） | 3 | 14817.97 ms（更早复测 13683.94 / 14379.43 ms ⇒ 区间 13.0–14.9 s） | 14861.17 ms | 13032.69 | 14861.17 |
| **快路径**（`auto`，附着常驻会话，2026-11-30 空闲机） | 10 | 226.33 ms | 498.65 ms | 201.88 | 498.65 |
| **快路径（纯 daemon socket，同轮单独测）** | 10 | **220.50 ms** | 240.58 ms | 209.83 | 240.58 |
| **快路径（机器有负载，历史复测）** | 10 | 262.93 ms | 523.02 ms | 225.83 | 523.02 |
| **快路径（v1.3 复测，空闲机）** | 10 | **236.98 ms** | 266.34 ms | 214.84 | 266.34 |
| **快路径（独立核对同轮复跑）** | 10 | **227.15 ms** | — | — | — |
| **快路径（登记表修复后历史轮，2026-11-30）** | 20 | **230.38 ms** | **257.00 ms** | — | — |

> **登记表修复后历史真机轮（主代理复测）**：quiet fast path 中位 **230.38 ms**、
> p95 **257.00 ms**（n=20），收尾残留 MATLAB **0**。上一轮历史数字保留供对照。
>
> 快路径的 p95 受**并发负载**影响明显：另有一个 RunMat 进程在跑时 p95 到 523 ms。
> **2026-11-30 空闲机复测：`auto` 口径中位 226.33 ms / p95 498.65 ms（n=10，
> p95 落在**单次离群样本**上）；同轮纯 daemon socket 口径中位 220.50 ms / p95 240.58 ms。**
> v1.3 再测一轮：`auto` 口径中位 **236.98 ms** / p95 266.34 ms（n=10，空闲机）
> ⇒ v1.1–v1.3 那几轮空闲机快路径落在**区间 220–237 ms**（历史观测）；**v1.8 公开版基线（2026-12-01 21:28，数字沿用）以 `tools/perf-baseline.json` 为准：快路径中位 332.23 ms / p95 370.31 ms（n=20）。**
> 手工连测 5 次曾低到 125–142 ms（那台机器更闲）。
> **护栏用的是同机同负载下的相对比较**（见 `9），绝对值随机器状态浮动；
> 基线取的是**较保守**（有负载时）的值，避免把"机器忙"误报成"代码劣化"。

---

## 2. 启动与就绪

| 阶段 | 耗时 | 怎么测的 |
|---|---|---|
| 解释器启动 | 64.39 ms | `python -c pass` × 5 |
| 导入本项目 | 109.98 ms | `import matlab_cli.core` × 5 |
| 导入官方引擎 SDK | 183.61 ms | `import matlab.engine` × 5 |
| **会话就绪**（含 MATLAB 启动 + shareEngine） | ~6.9 s | `session start --detached` |
| **首次调用**（自动拉起会话） | 7467 ms | 无会话时直接 `run` |
| 后续调用（稳态） | 147–266 ms | 见 `1 |

---

## 3. 传输与 attach 的内部拆解（v1.0 的最大头）

**v1.0 的分解**（快路径 603 ms）：

| 环节 | 耗时 | 占比 |
|---|---|---|
| `import matlab.engine` | 94–189 ms | ~25% |
| `connect_matlab`（引擎握手） | **263–289 ms** | ~45% |
| MATLAB 实际调用 | 4.5–6.1 ms | ~1% |
| 文件往返（写参数 + 读结果） | 0.58–0.6 ms | ~0.1% |
| 结果 JSON 解析 | 0.01–0.02 ms | ~0.003% |
| 其余（CLI 自身 import / 收尾） | ~110–160 ms | ~25% |

**v1.1 的做法**：把前两项（合计 ~73%）**从每次调用里拿掉** ——
常驻进程已经持有引擎连接，CLI 进程只发一条本地 socket 消息。

| 环节（v1.1/v1.2 稳态） | 耗时 |
|---|---|
| Python 解释器 + 本项目 import | ~110 ms（实测 `import matlab_cli.core` 中位 109.98 ms） |
| socket 连接 + 一行 JSON 往返 | ~2 ms |
| 常驻进程侧：MATLAB 调用 + 文件往返 | ~5 ms（另有能力目录指纹扫描，见 `6.1） |
| **端到端** | **~220–226 ms（历史 n=10）** |

**"工具箱加载"在哪？** 工具箱是 **MATLAB 启动时**加载的（冷路径的一次性成本），
附着路径上不重复加载；附着时只做一次 `ver` 之类的清单查询。

---

## 4. 吞吐与并发

| 项 | 实测 | 说明 |
|---|---|---|
| 引擎并发 | **1（串行）** | MATLAB 引擎单实例；共享会话上的请求排队执行 |
| 本 CLI 的并发策略 | **排队**（文件锁 / daemon 单锁） | 排队超时 → `SESSION_QUEUE_TIMEOUT`（退出码 6） |
| 单次调用的实际计算 | 4.5–6.1 ms | 进程内热调用口径 |
| 端到端吞吐 | ~4–7 calls/s（稳态） | 瓶颈是进程启动与 attach，不是 MATLAB |

> **事实**：并发**不会**让 MATLAB 变快（引擎串行）。本 CLI 的并发只是让多个
> Agent 调用**有序排队**而不是互相破坏。

---

## 5. 资源占用

| 对象 | RSS | Private | 线程 |
|---|---|---|---|
| **常驻 MATLAB 会话** | **886.4 MB** | **755.0 MB** | **109** |
| CLI（测量进程） | 135.7 MB | 100.8 MB | 20 |
| CLI（单次快路径调用） | ~20–30 MB | — | ~2 |

- 常驻会话的占用与本项目官方核验的 884.9 MB / 756.7 MB / 110 线程**一致**。
- **可见性**：`matlab-cli doctor` 的 `session-resources` / `cli-resources` 检查项，
  以及 `doctor --surface` 里的 `resources` 段，都直接给出这些数字。
- **空闲回收**：默认 TTL **1800 s**（`--idle-timeout` 可调；`doctor` /
  `session status` 显示剩余时间）。判定基准是登记表的 **`last_used_at`
  （距最近一次使用）**，**不是**注册时间：每次调用结束都刷新它——**成功
  与失败都算"最近使用"**（失败调用同样说明会话在被用；`--timeout` 到点时
  MATLAB 侧还在算，回收它等于杀掉在跑的计算）；执行中的请求由 holder 侧
  刷新（单次调用比 TTL 还长时不误杀）。（P1-2，2026-11-30 修复：修复前
  `touch()` 无任何调用点 ⇒ 实际按注册时间计，正被调用的会话也会被回收。）
- **用完即回收**：`matlab-cli session start --detached --exit-after-call`
  ⇒ 服务完一次调用就退出（省掉那 888 MB）。口径：计的是**经请求服务端**
  （默认快路径 daemon-socket）送达的请求；直连引擎（`--backend engine`）
  的调用 holder 看不到、不触发回收——那种场景请改用 `session stop`。
  ⚠️ 并发注意：配额不区分调用方，多调用方共享机器时这"一次调用"可能
  是别人发出的（2026-11-30 并行验证实测被蹭掉过）⇒ 该开关适合"机器
  此刻归我独占"的场景。
- **残留必须为 0**：每轮测量后 `session gc` 回收；测试断言残留进程数为 0。

### 5.1 ServiceHost 日志与可选停服（P1 修复线）

MathWorks Service Host（`MathWorksServiceHost.exe` + Monitor）每次会话往
`%LOCALAPPDATA%\MathWorks\ServiceHost\logs` 写约 **2.5–8 MB** 诊断日志
（service 0.46–5 MB + client 2–3 MB），**无轮换**，重度使用一天约 **100 MB**。

| 手段 | 形态 | 口径 |
|---|---|---|
| 会话结束回收自身日志 | 自动（stop / 空闲回收 / exit-after-call） | 只删**本会话引发**的（归属基线之外的新建文件），保留最近 N 个（`servicehost_log_keep`，默认 3）；删了只丢历史记录，不影响任何功能 |
| 会话结束即停 Service Host | `--stop-servicehost`（**默认关**） | 结束 ServiceHost + Monitor，止住夜间崩溃与日志增长；代价：Connector／在线许可／包管理／OAuth／Copilot／遥测停摆至下次 MATLAB 启动，且影响本机所有 MATLAB 客户端 |

口径与「删了会怎样」的完整说明见 CONTRACT.md `9.9`。

---

## 6. 大数据量路径

**先说一个硬约束**（实测踩到）：**Windows 的命令行只有 32 K**
⇒ `--args '<1e4 个数字>'` 直接 `WinError 206 文件名或扩展名太长`。
所以大数据**必须**走 `--args-file <path>`（此前轮新增的参数）。

| 规模 | 参数文件大小 | 端到端中位 | p95 | MATLAB 绝对高水位 / 本次增量（新会话） | 副本数 |
|---|---|---|---|---|---|
| 1e4 | 58.9 KB | 376.71 ms（P1 复测 2026-11-30；历史空闲机 251–259 ms） | 963.03 ms | 890.8 MB / 2.7 MB | 4 |
| 1e5 | 688.9 KB | 437.06 ms（P1 复测；历史空闲机 358–392 ms） | 830.22 ms | 902.7 MB / 8.0 MB | 4 |
| 1e6 | 7.89 MB | **1846.49 ms**（P1 复测；历史空闲机 1412–1512 ms） | 2421.81 ms | **988.9 MB / 97.0 MB** | 4 |

> **机器状态说明（重要）**：P1 复测（2026-11-30 17:05）时机器有桌面常驻负载
> （同时刻裸 Python 启动 87.29 ms，历史空闲机 64.39 ms ⇒ 整机慢约 35%），
> 所以上表 P1 数列比历史空闲机数高一截；同机同时刻的旧代码对照测量见下。
> 护栏按**同机同负载**的相对比较判定（见 `9），换机器请先重测基线。

> **内存峰值口径（重要）**：MATLAB 的 `PeakWorkingSet64` 是**单调高水位**——
> 同一会话里第二次跑 1e6 只显示**增量**（实测 4.4 MB），会**低估**真实峰值。
> 因此测量工具**每个规模都换新会话**再测：上表给的是该会话的**绝对高水位**
> （含 MATLAB 自身 ~880 MB 基线）与**本次操作的增量**两个数。
> 1e6 的端到端耗时：历史复测中位 **1411.93 ms** / p95 **1418.30 ms**，
> v1.2 历史轮中位 **1469.15 ms** / p95 **1686.64 ms** ⇒ **区间 ~1.4–1.7 s**；
> P1 复测（2026-11-30 17:05，机器有桌面负载）中位 **1846.49 ms** / p95 **2421.81 ms**。
>
> **P1 修掉的一处无谓开销（体检与序列化合并）**：改前入参体检是
> `scan_json_tree`（逐元素 Python 循环）＋ `json.dumps`（算体积）**两遍**，
> 1e6 标量的传参光体检就多付约 151 ms（float 口径进程内实测 153.7 ms）。
> P1 把深度判定改成只压容器 + C 级 type 集合快路，非有限值与体积改由
> **同一次** `json.dumps(allow_nan=False)` 拿到 ⇒ 体检净开销降到
> **5.0 ms（int）/ 15.0 ms（float）**（进程内受测），≥65 层仍显式报
> `INPUT_INVALID_VALUE`（退 3，带 path）。端到端 A/B（新旧实现各两轮、
> 顺序反转）新代码均值 1738.8 ms vs 旧代码 1827.9 ms，方向一致但
> 端到端轮间波动 ±15% 大于该效应 ⇒ 以进程内受测数字为准。

**哪条通道最快 / 能不能更快的通道？**
实测**引擎直传（进程内 feval）这条路对数值数组不可用**：官方引擎把 Python 的
`list` 变成 **cell 数组**（类型变了！对数值数组就是错的）。
要直传数值数组需要 numpy（本 venv **没有**装）。
⇒ **文件通道是唯一类型正确的通道**（4 次副本，类型不变），本 CLI 保持只用它。
（这条也正好符合"绝不静默降级"的纪律：宁可慢一点，也不把数值悄悄变成 cell。）

**规模上限与超限策略**

| 限制 | 值 | 超了怎么办 |
|---|---|---|
| 命令行长度 | 32 KB（Windows 硬限） | 改用 `--args-file` |
| 入参体积（默认） | **64 MB**（配置 `max_arg_bytes`） | 显式报错 `INPUT_TOO_LARGE`（**退出码 3**），hint 建议分块 |
| 换算 | 64 MB ≈ **7.46e6 个元素** | 同上 |

**分块**：本 CLI **不做**自动分块（会改变调用语义）；由调用方按块调用，
或自己在 MATLAB 侧循环。

---

## 6.1 v1.2 修掉的一个隐性性能坑（能力目录指纹）

**症状**：在**上层工作区目录**（比如含几十个子项目的工作区根）里跑本 CLI，
快路径从 ~220 ms 变成 **~3.6 s/次**——同一台机器、同一份代码，**换个目录就慢 16 倍**。

**根因**：`session.cap_listing_fingerprint()` 为了检测"新增了 .m 文件 / +包目录"
**递归**走一遍能力目录；而**当前工作目录**默认就是一个能力目录，
holder 又继承调用方的 cwd ⇒ 每来一个请求就把**整个工作区**扫一遍。
（`discovery` 扫能力目录时对"当前工作目录"是**浅扫**的，只有指纹函数是递归的——
两处规则不一致。）

**修法（v1.2）**：指纹函数加 `shallow` 参数，**当前工作目录走浅扫**
（仍进 `+包目录`，与 `discovery.scan_dir` 的规则完全一致）；
显式 `--cap-dir` / 登记目录保持递归。

**实测**：修前 holder 侧每个请求的 `ensure_path` = **3.7 s**
（其中 addpath 98 ms、rehash 1.6 ms、**指纹扫描 ~3.6 s**），修后 = **~100 ms**；
同机裸 socket 往返 **3.6 s → 106–160 ms**。

**修法（2026-12 全量审核）**：上面修后每个请求**仍然**要付 addpath ×2（各 ~30 ms）
+ rehash（~3 ms）+ 一次登记表写入（fsync + replace）——**目录根本没变也照付**。
现在 `ensure_path` 先比对 `(cap_dir, 结构指纹)` 戳，没变就直接返回
（一次浅扫 + 一次登记表读，~1 ms）；指纹变了（新增 .m / +包目录）才真的
addpath + rehash。同机实测（R2026b，n=12–15）：快路径**进程内
`duration_ms` 135 → 23 ms（-83%）**，墙钟 335 → ~270 ms。

同一轮的两处配套修复：

| 位置 | 改前 | 改后 | 实测 |
|---|---|---|---|
| daemon 收包循环（服务端 1 处 + 客户端 2 处） | `buf += chunk` + `b"\n" not in buf`：bytes 不可变，每次追加复制整个缓冲区、每轮再整个重扫 ⇒ O(n²) | chunk 进列表，只在新 chunk 里找换行 ⇒ O(n) | 18 MB 报文 **568 → 22 ms**；60 MB **6.5 s → 77 ms** |
| 信封序列化 | 一律 `indent=2`（json 的纯 Python 编码器） | 紧凑形态 > 256 KB 的信封改单行紧凑（C 编码器） | 1e6 个数值：**450 → 176 ms**，体积 13.9 → 9.9 MB |
| `pid_alive()` | spawn `tasklist` | Windows `OpenProcess`（ctypes）/ POSIX `os.kill(pid, 0)` | **152 ms → ~3 µs**/次；`heal()` 一次 ~0.6 s → 毫秒级，且不再在持登记表锁时起子进程 |
| `validate_declared_args`（1e6 数值 + `double` 声明） | 为判 null 把数组扫两遍 + 逐元素递归判形状 | C 级 type 集快路 | **226 → 20 ms** |
| npm 启动器 | 先 spawn 3 次 Python（`--version` / 取版本 / 查依赖）再跑命令 | 一次探测拿齐版本与依赖 | 4 次 spawn → **2 次** |

---

## 7. 长任务 / 超时 / 取消

| 项 | 行为 | 退出码 |
|---|---|---|
| `--timeout N`（engine 后端） | **软超时**：到点返回，`future.cancel()`；**MATLAB 侧那次计算仍会跑完** | 6（`TIMEOUT`） |
| `--timeout N`（batch 后端） | 硬超时：杀进程 | 6 |
| `--timeout N`（**daemon 后端＝默认快路径**） | **软超时**（2026-11-30 修复 P0-4：此前 daemon 服务端把请求里的 timeout 丢掉，`--timeout` 在快路径完全失效——`slow_add(a,6)` 配 `--timeout 2` 仍跑满 6 s 并退 0）。现在请求的 timeout 透传给常驻进程内的引擎后端：到点返回并 `future.cancel()` ⇒ 退 6（`TIMEOUT`）；**MATLAB 侧那次计算仍会跑完**（引擎无法中断已在执行的计算——这是软超时，不是硬取消）。客户端 socket 总上限 = `--queue-timeout` + `--timeout`（排队＋执行），传输层到期才报 `SESSION_QUEUE_TIMEOUT`（退 6） | 6（`TIMEOUT`；排队/传输超时为 `SESSION_QUEUE_TIMEOUT`） |
| `--queue-timeout N` | 许可排队超时 | 6（`SESSION_QUEUE_TIMEOUT`） |
| 硬中断正在计算的 MATLAB | **引擎做不到**（FutureResult 只有 cancel） | — |
| 后台 job 状态机 | **v2 预留**，本轮未做 | — |

---

## 8. 稳定性与自愈

| 指标 | 实测 |
|---|---|
| 连跑 20 次 | **20 成功 / 0 失败 / 0 超时（失败率 0）** |
| 跑完后残留 MATLAB 进程 | **1**（就是那个常驻会话本身；会话停掉后为 0） |
| **崩溃自愈**（杀掉 holder 后的下一次调用） | **约 15 s**（v1.6 起是**有界自愈**：只重建**本 HOME 登记表里**的会话；重建要起一台 MATLAB，实测约 15 s；拿不到新端点就退 4 `BACKEND_UNAVAILABLE`（带 `phase=rebuild` 与 holder 日志尾部），不无限重试。**8.4–10.2 s 是 v1.2–v1.3 旧引擎自起路径的历史值**，随机器负载浮动，**别当保证值用**） |
| 会话空闲回收 | 到 TTL 自动退出（按**距最近一次使用**计，`--idle-timeout`；每次调用结束刷新，见 §5） |
| 孤儿进程回收 | `session gc`（只回收**登记过的** pid，不碰用户自己的 MATLAB Desktop） |

---

## 9. **性能回归护栏**（可执行，不是文档）

```
python tools\measure-latency.py --check                          # 超标 ⇒ 退出码 1
python tools\measure-latency.py --json out.json --write-baseline  # 干净机上重测并落新基线
```

### 9.1 判定口径（2026-11-30 P1 重定）

旧口径只押 **p95**，两个实测踩出来的坑：

| 坑 | 实测证据（2026-11-30 复现） | 新口径怎么堵 |
|---|---|---|
| **单个样本顶穿** | `session stop` 后第一次调用要付约 8 s 冷启动税；n=10 的 nearest-rank p95 **等于最大值** ⇒ 一个样本就把 p95 顶红。复现轮：p95 666.9 ms > 阈值 627.62 ms 报红，而中位数只有 257.98 ms | 测量前**预热**（一次不计样本的调用）＋ 快路径样本量 **n=20** ⇒ p95 不再等于最大值，单个尖峰顶不穿 |
| **机器负载顶红 / 基线过时** | 同一轮曾因负载让 bigdata 1e5/1e6 超 ×1.3 阈值约 1.3% 而报红，干净重跑即过；基线还是 v1.1 时代测的，相对当前实现余量约 2.45×（复现轮：中位 257.98 ms 要涨到 627.62 ms，约 2.4×，才撞旧阈值 ⇒ 中间段劣化门禁根本看不见） | **硬门禁改看中位数**（超过基线 ×1.2/×1.3 **一律红**，劣化必被抓住）；p95 降级为**参考红线**（基线 ×1.5 富余）；基线按当前实现（6261db9 之后）在干净机上重测 |

判定规则：

| 指标 | 硬门禁（超过即红） | 参考红线（超过即红，富余倍数） |
|---|---|---|
| 快路径（预热后 n=20） | **全部成功样本**中位数 ≤ 基线 × **1.2** | 剔除确认重启、疑似重启与未解释慢的成功样本后 p95 ≤ 基线 × **1.5**；剔除后 n<2 显式红 |
| 冷路径（n=3） | 中位数 ≤ 基线 × **1.3** | p95 ≤ 基线 × **1.5** |
| 大数组 1e4/1e5/1e6 文件通道（n=3，每规模换新会话） | 中位数 ≤ 基线 × **1.3** | p95 ≤ 基线 × **1.5** |
| 稳定性（连跑 20 次） | 失败数 = **0** | — |
| 同规模吞吐比 | — | 只是中位数门禁的另一种表述（1/1.3≈0.77），不再单设硬门禁，避免同一劣化两个口径 |

**大数据各规模口径统一（P2-1）**：基线文件里 1e4 / 1e5 / 1e6 **每一项**都是
同一份「中位数硬门禁（×1.3）＋ p95 参考红线（×1.5）」，逐项带 `gate` 说明；
实现侧（`check()`）对三个规模逐项判定，**测到样本但基线缺该项也显式红**
（那等于该规模没人守，不许静默跳过）。要改口径就改全部三项，别只改一个。

**测不出来 = 显式红**：预热调用失败、采样中有调用失败、某项 n=0，都让
`--check` 非零退出并打印原因——改前 1e5 测不出时基线为 `null` 被悄悄放过
（2026-11-30 复现轮真发生过：`"wall": {"n": 0}` 却被跳过）。

### 9.1.1 崩溃/自愈与真实劣化的区分（2026-11-30 新口径）

逐样本比较 `provenance.session.name/matlab_pid` 与 before/after 稳定身份。
会话名、MATLAB PID、holder PID、owner PID、注册时间或 daemon endpoint 任一变化，
**本身就记为确认重启事件**，不再强制要求 warning；`last_used_at` 不参与比较。

| 分类 | 条件 | p95 处理 | 是否单独判红 |
|---|---|---|---|
| 确认重启 | 稳定身份变化 | 成功样本剔除 | 否；事件显著报告 |
| 疑似重启 | 无身份变化，但异常慢 + 恢复证据 | 成功样本剔除 | 否；计数与明细显著报告 |
| 未解释慢 | 无身份变化，异常慢且无恢复证据 | 成功样本剔除 | 孤立不单独红；计数与明细显著报告 |
| 证据不足 | 身份读取不足或登记表读取失败 | 不剔除 | 是，显式红 |

异常慢阈值为 `max(600 ms, 全部成功样本中位数 × 4)`，常量
`SLOW_SAMPLE_MIN_MS` / `SLOW_SAMPLE_MEDIAN_FACTOR` 可测。恢复证据仍只认会话失效/
重建相关 warning、失败信封或 stderr，普通 warning 不算。

判定与输出口径：

- **确认重启事件**输出次数、样本索引/耗时、旧新会话名与完整身份、变化字段、
  `basis`（`identity_change` 或 `identity_change+recovery_evidence`）。
- **已确认重启导致的失败样本**继续采样，不单独判红；未知失败仍停止并显式红。
- **中位数硬门禁不变**：仍看全部成功样本中位数。持续真实变慢必红；疑似/未解释慢
  不能用来抬高或压低这个硬门禁。
- **p95 仍为参考红线**：确认重启、疑似重启、未解释慢的成功样本都剔除；剔除后
  **n<2** 或剩余 p95 超基线 ×1.5 仍显式红。
- **不能只写“通过”**：若最终通过但存在未解释慢样本，main 总结打印
  `通过（但有 N 次未解释慢样本，详见报告）`；check report 列样本索引、耗时、阈值、
  会话身份与判定原因。
- **身份/登记表错误仍红**：读不到身份不能伪装成“没有重启”。

JSON 查看 `process.crash_recovery`：`event_count/confirmed_count`、`events`、
`suspected_count/suspected`、`unexplained_slow_count/unexplained_slow`、
`unconfirmed_count/unconfirmed`、`excluded_sample_indices/excluded_indices`、
`slow_sample_threshold_ms`；逐样本标记在 `process.fast_path_samples`。
`fast_path_auto` 保留原始 stats，`fast_path_auto_without_crash_recovery` 是兼容旧名、
实际已剔除三类样本的 p95 参考 stats。生成基线时中位仍用原始成功样本，p95 用剔除后
有效样本；剔除后不足 2 个样本时拒绝落基线。

### 9.1.2 登记表并发修复与测量错误报告（2026-11-30）

此前登记表并发修复口径：写入使用**唯一临时文件 + 原子替换**，避免两个写方
共用同一个 `.tmp`；Windows 上瞬时的 `PermissionError`（WinError 5）在 **3 秒**
窗口内重试；读取路径加读锁，避免持有原始读句柄时与替换/写入相撞。测量工具
不假设登记表永远可读：`_session_snapshot()` 失败会留下结构化错误，身份不完整时
崩溃/自愈判定标记为**证据不足**并显式红，不能把“读不到”当成“没有会话”。

为降低测量工具自身撞车概率，`_cli_wall()` 对 N 个样本只在**首样本前读一次、
每个样本后读一次**（共 N+1 次）；后续样本的 before 复用上次 after/provenance
身份。`probe-guard-recovery.py` 复用一次批量 `_cli_wall(..., n)`，通过采样前回调
在第 n//2 个样本前注入 holder 崩溃，不再循环调用单样本 `_cli_wall()`；
`kill_pid` 返回 False 立即按 `BACKEND_UNAVAILABLE` 失败，注入后若
`crash_recovery.event_count=0` 也必须 `passed=false`，不能假通过。

JSON 报告新增/强调字段：

- 顶层 `measurement_errors`：任一非空即让 `check()` 显式红；每项含
  `stage` / `session` / `error.code` / `error.message` / `holder_log_tail` /
  `explanation`，大数据逐规模失败使用 `stage='measure_bigdata_size'` 并带
  `size`，该规模完整测量体（启动/写文件/子进程/资源采样）失败后继续后续规模；
  通用异常沿用已登记的
  `INTERNAL_ERROR`，会话/后端 `CliError` 保留原 `code`，不新立错误码；
- `process.fast_path_samples[].snapshot_error(s)`：登记表读取失败及 before/after
  阶段，能拿到时同时上抛到 `measurement_errors`；
- `process.crash_recovery.unconfirmed[].identity_evidence_incomplete` 与
  `snapshot_errors`：身份读取不足或登记表读取失败不标崩溃、不剔除，并由
  `crash_identity_evidence_incomplete` 判红；
- `--quick` 未测大数据时 `bigdata` 保持缺省，`measurement_errors` 为空，不误报。

登记表并发探针复跑（只操作显式 HOME 下的 `registry-probe-*` 子目录，worker 的
`MATLAB_CLI_HOME` 指向该子目录，结束时自动清理；不启动 MATLAB、不碰父 HOME
的会话）：

```powershell
$env:MATLAB_CLI_HOME="$env:TEMP\matlab-cli-registry-probe-home"
python tools\probe-registry-concurrency.py --mode replace
# replace 通过后再跑并发压力：
python tools\probe-registry-concurrency.py --mode stress --readers 4 --writers 4 --writes-per-writer 25
```

### 9.1.3 fresh_session 与大数据预热（2026-11-30 新口径）

- `fresh_session()` 只接受显式私有 `MATLAB_CLI_HOME`。它只 stop 该 HOME 登记表里的
  会话；若共享列表含未登记会话，无法确认归属，直接拒绝且不停止它。
- stop 完成后才开始计算 **120 秒**退场等待预算（stop 耗时单独记入
  `detail.stop_seconds`）。每 **0.2 秒**用 `pid_alive/list_registered/find_shared_sessions`
  复核，直到旧 MATLAB/holder PID 均消失、登记表与共享列表均为空，才调用
  `ensure_session()`，不再固定 `sleep(2)`。
- stop 失败、退场超时或轮询状态读取失败抛 `BACKEND_UNAVAILABLE`，message/detail 含
  会话名、等待秒数、仍存活 PID、登记表会话与共享列表；不静默继续。
- 大数据每个规模写入 args 后，先跑 **1 次不计样本预热**，再取 `repeats=3` 个正式
  样本；`file_channel.warmup_ms` 记录预热耗时。预热失败抛可读错误并进入该规模的
  `measurement_errors`，护栏显式红。

### 9.2 基线文件（机器可读，逐字可复核）

[`tools/perf-baseline.json`](./perf-baseline.json)（schema 2.0）每项记录：

- `n` / `median` / `p95`：样本量、中位数、p95（nearest-rank）；
- `median_max_factor` / `p95_max_factor`：硬门禁与参考红线的倍数；
- `measured_at` / `machine`（python/os/matlab/cpu）/ `assumptions`：
  测量日期、机器与**机器状态假设**（空闲机、有预热、样本量口径、必须同机比较）；
  大数据明确为“每规模 n=3，且每规模换新会话并先做 1 次不计样本预热”。

```
python tools\measure-latency.py --json out.json --write-baseline   # 重测并落基线
python tools\measure-latency.py --check                            # 对照上一轮基线判定
```

> `--check` 与 `--write-baseline` **不能同用**：护栏必须对照**上一轮**的基线，
> 同轮自检无意义（脚本显式拒绝并退 2）。换机器或机器状态差别大时，
> 先重测基线再比。

### 9.3 门禁确实能抓住劣化（注入式负例）

- **合成数据层**（`test/test_perf_guard.py`，永远跑）：中位数超标必红、
  持续真实慢必红、单个 8 s 离群样本在 n=20 下不单独红；
- **崩溃/自愈注入层**（monkeypatch 采样函数与逐样本身份，不靠源码 grep）：
  身份变化无 warning 也记确认重启并剔除 p95；疑似重启与未解释慢显著计数/列明细且
  剔除 p95，孤立未解释慢不单独红；已确认重启失败不单独判红且继续采样；未知失败仍红；
  原始中位超硬门禁仍红；剔除后 n<2 仍红；身份/登记表读取失败仍红；
- **fresh_session 层**：mock 旧 PID 延迟退出，断言退场后才 ensure；stop 慢不侵占
  退场等待预算；超时/stop 失败/轮询读失败/缺显式 HOME/未登记共享会话均拒绝并给可读错误；
- **大数据层**：每规模一次预热 + 三次样本（共 4 次 CLI），预热失败进入
  `measurement_errors` 且判红。
- **CLI 层**（`MATLAB_CLI_PERF_GUARD=1`，仅专用机器）：临时把基线
  `fast_path_ms.median` 改严到 1 ms ⇒ `--check --quick` 非零退出并打印
  `fast_path_median_ms … 硬门禁` 明细；复原后必须通过。

### 9.4 接进测试与复跑命令

只用指定解释器运行单元/注入测试（默认不起 MATLAB）：

```powershell
python -m unittest test.test_perf_guard test.test_guard_probe -v
python -m unittest discover -s test -t . -v
```

不启动 MATLAB 的四模式复现（全部 mock 会话与 CLI 子进程）：

```powershell
$env:MATLAB_CLI_HOME="$env:TEMP\matlab-cli-measure-probe-home"
foreach ($mode in @('fresh-session','single-restart','bigdata-warmup','sustained-slow')) {
  python tools\probe-measure-guard.py $mode
}
```

需要真机测量时，先隔离状态目录并确认其中没有别人的会话；**不要运行全量
`--check`**，它内部的 `fresh_session()` 会停该 HOME 登记的会话：

```powershell
$env:MATLAB_CLI_HOME="$env:TEMP\matlab-cli-guard-home"
python -m matlab_cli session list
# 确认登记表为空且没有需保留的共享会话后，才做最小冒烟。
python tools\measure-latency.py --quick --json guard-quick.json
```

仅在**独占机器**上才可执行全量回归护栏（会停止共享会话并重测大数据）：

```powershell
python tools\measure-latency.py --check
```

### 9.5 本轮已测 / 未测（2026-11-30）

- **已测（本线纯 Python/注入）**：定向 `test.test_perf_guard` +
  `test.test_guard_probe` 共 **66 条，63 通过、3 条真机开关测试跳过**；覆盖
  身份变化无 warning 重启、疑似/未解释慢分类与明细、持续真实慢判红、fresh_session
  初始登记表/共享引擎读取失败、延迟退场/stop 慢/超时/stop 失败/轮询读失败、
  空身份判红、大数据预热与预热失败判红、N+1 次登记表读取、探针 kill 失败/
  注入后零事件失败等。
- **已测（四模式 mock 探针）**：`fresh-session` 改为 0.2 秒轮询并确认退场后才
  ensure；`single-restart` 身份变化事件可见、p95 剔除且通过；`bigdata-warmup` 为
  4 次 CLI/3 个正式样本；`sustained-slow` 中位 1000 ms 仍红。
- **已测（本线全量单测）**：`python -m unittest discover -s test -t . -q`
  共 **627 条，568 通过、59 条按开关跳过**。
- **登记表线复跑（主代理执行，非本线声称自测）**：修正原始读者在 replace
  瞬间重开后，`--mode stress --readers 4 --writers 4 --writes-per-writer 25`
  结果 `failed_workers=0`、`count=100`、`unique=100`。
- **历史真机注入（主代理此前轮次执行）**：`MATLAB_40948 → MATLAB_40900`，
  样本 #10 恢复耗时 **11563.88 ms**，`event_count=1`；原始中位 **258.47 ms**，
  剔除后 n=19、p95 **336.34 ms**，`passed=true`、未解释失败 **0**。
- **历史真机结果（此前轮次，非本轮复测）**：真实 holder 崩溃注入曾得到
  `MATLAB_36224 → MATLAB_33288`、事件数 1、恢复样本 14235.21 ms、20/20 成功；
  干净 HOME 快路径曾得到中位 306.89 ms / p95 346.02 ms、收尾残留 MATLAB 0。
- **已测（主代理真实 MATLAB，本轮）**：全新私有 HOME 连续调用两次
  `fresh_session()` 得到 `MATLAB_33656 → MATLAB_39088`，旧会话退场后才起新会话；
  随后 `n=10` 大数据预热 **619.01 ms**，3 个正式样本中位 **306.81 ms**、
  p95 **321.61 ms**。另一私有 HOME 真实注入 holder 崩溃：样本 #10
  **12745.34 ms**，`MATLAB_42176 → MATLAB_29140`，确认重启 1 次、p95 剔除 1 次；
  原始中位 **313.23 ms**，剔除后 n=19、p95 **374.59 ms**，`passed=true`、
  未解释慢 0、未解释失败 0。
- **本轮未测**：按任务纪律**未运行** `measure-latency.py --check`、未重写
  `tools/perf-baseline.json`、未连跑三轮全量护栏；这些留给用户在安静窗口统一判定。

复跑（每次使用**全新**私有 HOME，避免复用未登记的共享会话）：

```powershell
$env:MATLAB_CLI_HOME="$env:TEMP\matlab-cli-guard-probe-home"
python tools\probe-guard-recovery.py --inject-crash
```

⇒ 持续真实劣化仍会被门禁抓住；**身份变化的单次崩溃/自愈**不再污染 p95 结论，
但事件始终显著可见；疑似重启与未解释慢也只剔除 p95，并显式报告计数/明细，
孤立未解释慢通过时总结会带“但有 N 次未解释慢样本”。

### 9.6 批量调用性能（N=10，真实 MATLAB）

**登记表修复后历史轮（2026-11-30，主代理真机复测）**：R2026b、默认 daemon
路径，两种方式都先预热，逐项结果全部校验为 `ok=true/code=null/exit_code=0`，
10/10 批量传输为 `daemon-batch`：

| 方式 | N=10 端到端总墙钟 | 单次中位 |
|---|---:|---:|
| 10 次独立 CLI | **2391.08 ms** | **232.84 ms** |
| 1 次批量 CLI（10 项） | **817.98 ms** | 817.98 ms（整批） |

**历史加速比 2.92×**。更早轮次曾得到 2923.26 ms vs 953.28 ms、加速比 3.07×
（前两轮分别为 2.86×、2.89×），保留作对照。批量仍串行执行 MATLAB 计算，节省的是
9 次 Python 进程启动、能力预检与 socket 往返；不是并行执行。复跑：

```powershell
$env:MATLAB_CLI_HOME="$env:TEMP\matlab-cli-batch-perf-home"
python tools\measure-batch.py --n 10
```

该脚本只测量并校验结果，不停止会话；测量前必须确认 HOME 是全新私有目录。
此前轮另有一次复用未登记共享会话的无效测量（端点失效、回落 engine），未计入
上表，也不能用于宣称快路径性能。

---

## 10. 面向用户的"怎么更快"指南

| 你的场景 | 走哪条 | 怎么写 |
|---|---|---|
| 连续调多次（最常见） | **默认就行**（自动常驻会话） | 直接 `matlab-cli run ...` |
| 只调一次、能等 | 冷路径 | 无需操作（会自动降级） |
| 批量很多次 | **`run --batch` / `--batch-file`** | 一次提交多项，daemon 合并往返；N=10 历史实测 2.92×（§9.6） |
| 数据量大 | **`--args-file`** | `matlab-cli run f --args-file big.json`（命令行只有 32 K！） |
| 要省内存 | 用完即回收 | `session start --detached --exit-after-call` |
| 不想常驻 | 显式关掉 | `--no-auto-session`（每次都付 ~14 s 冷启动） |
| 并发调用 | 排队 | 队列是串行的；错开而不是加并发 |
| 长任务 | 调大超时 | `--timeout 600`（注意：引擎是软超时） |
| 想知道现在在哪条路 | 看 `provenance.mode` / `provenance.transport` | `mode=attached` + `transport=daemon-socket` 就是最快路径 |
| 想知道性能数字哪来的 | `doctor` 的 `performance` 检查项 | 数字引用 `tools/perf-baseline.json`（带 `source`/`measured_at`）或本次现场测量，**不写死**（P2-2） |

**一句话**：**别手动 `session start`，别用 `--args` 传大数据，
批量合并成一次调用，其余交给默认路径。**

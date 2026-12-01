# 给 Agent 的用法（matlab-cli v1）

> 面向**自动化调用方**（Agent / 脚本）。人读版见 [../README.md](../README.md)，
> 契约见 [../CONTRACT.md](../CONTRACT.md)，覆盖矩阵见 [../COVERAGE.md](../COVERAGE.md)。

---

## 0. 三条铁律

1. **直接调就行**。`matlab-cli run <fn> --args '<json>'` **不需要先起会话**：
   没有会话时会自动拉起一个常驻会话（幂等、并发安全、失败可判定）。
   第一次调用 ~7 s，之后每次 **~0.22 s**（实测中位 220–237 ms，n=10）。
2. **只看 `ok` 和 `error.code`**。退出码是 `error.code` 的**函数**
   （`schemas/error-codes.json`），不要自己另编一套判定。
3. **失败一定带 code + hint**。没见过 `error.code` 的失败 = 本 CLI 的 bug，请报。

---

## 1. 两条路径

| | **快路径（默认）** | **冷路径（兜底）** |
|---|---|---|
| 准备 | **无**（自动拉起常驻会话） | 无 |
| 每次调用 | **~0.22 s**（实测中位 220–237 ms，n=10） | ~13.0–14.9 s（n=3 实测区间） |
| `provenance.mode` | `attached` | `one-shot-batch` / `degraded-batch` |
| `provenance.transport` | `daemon-socket`（快路径） | `batch` |
| 何时用 | **默认** | 会话起不来时自动降级（mode 会如实标注） |

- **想要更快/更稳**：`matlab-cli session start --detached` 手动起一个常驻会话
  （省掉第一次的 ~7 s）。
- **改了 .m 之后**：`matlab-cli session restart`（常驻会话会缓存 MATLAB 的函数定义）。

---

## 2. 标准工作流

    # 1) 我有什么能力（零参数：当前目录 + 已登记目录 + 包内示例；
    #    当前目录只扫当前层与 +包目录，子目录里的 .m 要 --cap-dir 才扫）
    matlab-cli list --brief            # 只要 id 和参数，最省 token
    matlab-cli list --json             # 要签名/docstring/sha256/工具箱时

    # 2) 干活
    matlab-cli run add_numbers --args '{"a":2,"b":40}'

    # 3) 要人读摘要（一条命令）
    matlab-cli doctor --human

省 token 的调用顺序：`--help --human` → `list --brief` → `run`。

---

## 3. 通用入口（覆盖 MATLAB 全部能力）

| 需求 | 命令 |
|---|---|
| 调任意函数 | `matlab-cli run <fn> --args '<json>'` |
| 跑任意代码 | `matlab-cli run --expr '<code>'` |
| 跑任意脚本 | `matlab-cli script <file.m>` |
| **读**工作区变量 | 加 `--capture-workspace`（返回 `output.workspace`，含 class/size/value） |
| **写**工作区变量 | `--set name=<json>`（可重复） |
| **保留**上一次调用的工作区变量 | 加 `--keep-workspace`（默认是**每次调用开始清空**，见下） |
| 我现在能干什么 | `matlab-cli doctor --surface`（13 个能力域 + 工具箱/许可探测） |

`output.workspace` 的形状：

    "workspace": { "x": {"class": "double", "size": "[1 1]", "value": 42} }

**工作区隔离（默认清空）**：常驻会话里，`run --expr` / `script` /
`run --capture-workspace` 在**每次调用开始前清空**基础工作区——上一次调用留下的
变量不会漏到这一次（修复前会：`run --expr 'x=1'` 之后 `run --expr 'x+0'` 拿到 1）。
信封 `output.workspace_cleared` 可观测：`true`=已清空 / `false`=用了
`--keep-workspace` 显式保留 / `null`=本次调用不经基础工作区（纯函数调用，或
batch/runmat/fake 一次性后端）。完整语义见 [CONTRACT](../CONTRACT.md) §9.7。

---

## 4. 怎么读返回值

    {
      "ok": true|false,
      "schema_version": "1.0",
      "type": "<能力 id>",
      "output": {"value": ..., "console": "...", "artifacts": [...], "workspace": {...}},
      "warnings": [{"code": "...", "message": "..."}],
      "error": null | {"code": "...", "message": "...", "path": ..., "hint": ...}
    }

判定流程：

1. `ok == true` → 看 `output.value`；
2. `ok == false` → 看 `error.code`（**稳定码**）与 `error.hint`（**下一步动作**）；
3. `warnings[]` 非空 → **降级/部分支持发生过**，别忽略它。

### 退出码 ↔ error.code

    exit = 0  if ok
    exit = ERR_CODES[error.code].exit  otherwise

| exit | 处置建议 |
|---|---|
| 0 | 成功 |
| 1 | MATLAB 运行期错误：看 `error.detail.exceptions`（标识符 + 调用栈） |
| 2 | **用法错**：改调用方式（未知能力 id 就先 `list`） |
| 3 | **输入非法**：改 `--args`（类型不支持见类型映射表；**空/不规整数组**、**NaN/Infinity**、**嵌套 >64 层**都退 3） |
| 4 | **能力/后端不可用**：换能力/换后端（`--backend batch`）；会话类先 `session list` |
| 5 | 本 CLI 的 bug：请报 |
| 6 | **超时**：调大 `--timeout`；排队超时就错开并发或换独立进程后端 |

机器可读的完整表：`matlab-cli schema --what errors`。

---

## 5. 常见坑（别踩）

| 坑 | 症状 | 解法 |
|---|---|---|
| Windows 下双引号被吃掉 | `--args '{"a":1}'` 被解析坏 | **用单引号**包住整段 JSON（⚠️ **Windows PowerShell 5.1 例外**，见下一行） |
| **Windows PowerShell 5.1 会剥掉内层双引号** | `--args '{"a":1}'` 被传成 `{a:1}` ⇒ 退 3 `INPUT_INVALID_JSON`；**5.1 下命令行里没有可靠写法**（单引号 / 反斜杠转义 / 反引号转义实测都会被吃掉） | ① 改用 `--args-file <path>`（JSON 写文件；UTF-8 带不带 BOM 都能读）② 换 **pwsh 7+**（PowerShell 7 的原生参数传递不剥引号）③ 换 cmd/bash 时用双引号包单引号 |
| 未知能力 id | 退出码 2，`USAGE_UNKNOWN_CAPABILITY` | 先 `matlab-cli list --brief` |
| 多余参数 | `warnings` 里 `EXTRA_ARGUMENTS_IGNORED` | 按签名传参 |
| 输出类型不支持 | 退出码 4，`OUTPUT_TYPE_UNSUPPORTED` | 让能力改返回可 JSON 化的类型 |
| 部分支持（table/categorical…） | `warnings` 里有 `TABLE_AS_OBJECT` 等 | 看类型映射表：**哪部分不支持**已写明 |
| 许可并发排队超时 | 退出码 6，`SESSION_QUEUE_TIMEOUT` | 错开并发，或改用独立进程后端 |
| 改了 .m 但行为没变 | 常驻会话缓存了旧函数定义 | `matlab-cli session restart` |
| 空数组 / 不规整数组（ragged）入参 | 退 3 `INPUT_SCHEMA_VIOLATION` | 传**形状规整**的矩形数值数组；空 `[]` 语义不唯一被显式拒绝，要空值请在 MATLAB 侧构造 |
| 入参写 NaN / Infinity | 退 3 `INPUT_INVALID_JSON` | NaN/Infinity 不是合法 JSON；改用字符串占位或分次计算（`1e999` 溢出同样被拒） |
| JSON 嵌套超过 64 层 | 退 3 `INPUT_INVALID_VALUE` | 拆平或分块传参（`--args-file`） |
| 读到「上一次调用」的变量，或该读到的变量不见了 | 修复前：工作区跨调用残留；现在：默认每次调用开始清空 ⇒ 不 `--keep-workspace` 时旧变量必然消失（读它会退 1 `RUNTIME_ERROR`） | 要跨调用传变量就加 `--keep-workspace`；`output.workspace_cleared` 告知本次是否清过 |
| `--timeout` 在快路径失效？ | **不会**：所有后端语义一致 | daemon 服务端把 timeout 透传给引擎；引擎侧是**软超时** |
| 引擎软超时 | 退出码 6，但 MATLAB 侧那次计算**仍会跑完** | 引擎无法硬中断；要硬中断用 `--backend batch` |

---

## 6. MCP 用法

工具面与 CLI **一一对应**：
`matlab_doctor` / `matlab_list` / `matlab_run` / `matlab_script` /
`matlab_session` / `matlab_bench` / `matlab_schema`。

返回值**两段文本**：

1. `content[0].text` = 信封 JSON（与 CLI stdout 逐字相同）；
2. `content[1].text` = `{ok, exit_code, verdict}`。

`verdict` = CLI/MCP **必然逐字一致**的判定结论：
`ok` / `exit_code` / `error_code` / `error_message` /
artifacts 的 **role+sha256 集** / exceptions。

MCP 侧同样"直接调就行"：`matlab_run` 会在没有会话时自动拉起。

---

## 7. 契约自检

    matlab-cli schema --what envelope       # 信封 JSON Schema
    matlab-cli schema --what errors         # 退出码 + 错误码字典
    matlab-cli schema --what type-mapping   # JSON↔MATLAB 类型映射表（30 条）

拿 `--what envelope` 的 schema 去校验别人的输出即可——
这是本 CLI 对外承诺的机器可读契约。

# -*- coding: utf-8 -*-
"""JSON ↔ MATLAB 类型映射表（**冻结**，唯一事实源）。

本模块是类型映射的**唯一事实源**；`schemas/type-mapping.json` 由
`type_mapping_table()` 生成，两者必须逐字一致（由测试强制）。

支持级别只有三档，语义固定：

    supported    完全支持，双向无损
    partial      部分支持：**降级必然被记录**（MATLAB 侧进 diagnostics，
                 CLI 侧变成 warnings[]），绝不静默
    unsupported 不支持：显式报错并给 code（INPUT_TYPE_UNSUPPORTED /
                 OUTPUT_TYPE_UNSUPPORTED），绝不静默降级

方向语义：

    in    JSON -> MATLAB（入参）
    out   MATLAB -> JSON（出参）
    in+out 双向

int64/uint64 精度边界（与 envelope.INT64_EXACT_LIMIT 一致）：
    in   JSON integer 超过 ±2^53 显式 INPUT_INVALID_VALUE（退 3）；
         ±2^53 本身可精确表示，放行。
    out  MATLAB 按整数原值比较 flintmax(2^53)，仅真正越界记
         INT64_PRECISION warning，仍成功；±2^53 不告警。
"""

from .errors import CliError

SUPPORTED = "supported"
PARTIAL = "partial"
UNSUPPORTED = "unsupported"

#: 输入方向不支持时的错误码
INPUT_UNSUPPORTED_CODE = "INPUT_TYPE_UNSUPPORTED"
#: 输出方向不支持时的错误码
OUTPUT_UNSUPPORTED_CODE = "OUTPUT_TYPE_UNSUPPORTED"

# ---------------------------------------------------------------- 映射表
# 每条：matlab / scope / json / direction / support / error_code / reason / notes
_TABLE = [
    {
        "matlab": "double", "scope": "scalar", "json": "number",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "JSON 数字 -> MATLAB 标量 double；MATLAB 标量 double -> JSON 数字。",
    },
    {
        "matlab": "double", "scope": "vector", "json": "array<number>",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "一维数字数组 -> 1xN 行向量（与 jsondecode 同向）；反向还原为 1 ��数组。",
    },
    {
        "matlab": "double", "scope": "matrix", "json": "array<array<number>>",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "二维嵌套数组 -> MxN 矩阵；外层长度=行数，内层=列数。",
    },
    {
        "matlab": "double", "scope": "nd", "json": "array<array<array<number>>>",
        "direction": "in+out", "support": PARTIAL, "error_code": None,
        "reason": "维度信息靠嵌套形状承载，超过三维后形状语义由调用方自行约定",
        "notes": "三维及以上按嵌套数组逐层展开。",
    },
    {
        "matlab": "double", "scope": "nonfinite", "json": "null",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "JSON 没有 NaN/Inf 的字面量",
        "notes": "NaN/Inf 按 JSON 惯例记为 null，并产出诊断 NON_FINITE_AS_NULL。",
    },
    {
        "matlab": "single", "scope": "any", "json": "number",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "单精度；JSON number 无类型位，按 double 解析后由 MATLAB 收敛。",
    },
    {
        "matlab": "int8|int16|int32|uint8|uint16|uint32", "scope": "any",
        "json": "number", "direction": "in+out", "support": SUPPORTED,
        "error_code": None, "reason": "",
        "notes": "整型；取值范围由 MATLAB 侧校验，超范围由 MATLAB 报运行期错误。",
    },
    {
        "matlab": "int64|uint64", "scope": "any", "json": "number",
        "direction": "in+out", "support": PARTIAL, "error_code": None,
        "reason": "JSON number 是双精度，超过 2^53 的整数无法精确表示",
        "notes": "入参侧：超过 2^53 的 JSON 整数**显式报错**"
                 "（INPUT_INVALID_VALUE + hint，P1-5，--args/--args-file/--set 同口径）；"
                 "出参侧：超出精确范围即丢精度并留痕"
                 "（MATLAB diagnostics INT64_PRECISION -> warnings[]）。",
    },
    {
        "matlab": "logical", "scope": "scalar", "json": "boolean",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "JSON true/false -> MATLAB logical 标量。",
    },
    {
        "matlab": "logical", "scope": "array", "json": "array<boolean>",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "布尔数组 -> logical 数组。",
    },
    {
        "matlab": "char", "scope": "scalar", "json": "string",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "JSON 字符串 -> 1x1 char；MATLAB 1x1 char -> JSON 字符串。",
    },
    {
        "matlab": "char", "scope": "matrix", "json": "string",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "char 矩阵的**列结构**在 JSON 字符串里无法表达",
        "notes": "被拼成单个字符串（列结构丢失），产出诊断 CHAR_MATRIX_FLATTENED。",
    },
    {
        "matlab": "string", "scope": "scalar", "json": "string",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "MATLAB string 标量 <-> JSON 字符串。",
    },
    {
        "matlab": "string", "scope": "array", "json": "array<string>",
        "direction": "in+out", "support": PARTIAL, "error_code": None,
        "reason": "string 数组的 missing（<missing>）在 JSON 里没有对应值",
        "notes": "缺失值记为空字符串（产出诊断 STRING_ARRAY_MISSING）。",
    },
    {
        "matlab": "cell", "scope": "array", "json": "array",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "cell 数组 <-> 混合类型数组；元素类型各自按本表递归判定。"
                  "空数组口径（P1-3）：入参 `[]` 只有 cell 声明（或无声明直通）下合法；"
                  "交付形态取决于声明方式——arguments 块声明 cell 时 MATLAB 参数校验"
                  "把 `[]` 转成 0×0 cell（实测），仅注册表/无声明时是 0×0 double"
                  "（jsondecode 事实，daemon-socket 与 engine 文件两通道逐字一致）；"
                  "出参 `{}` 与 `[]` 都编码为 `[]`（jsonencode 事实）⇒ 空数组不往返。",
    },
    {
        "matlab": "cellstr", "scope": "array", "json": "array<string>",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "cellstr（全是 char 的 cell）<-> 字符串数组；与普通 cell 按元素递归判定一致。",
    },
    {
        "matlab": "struct", "scope": "scalar", "json": "object",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "标量结构体 <-> JSON 对象；字段名必须是合法 MATLAB 标识符。",
    },
    {
        "matlab": "struct", "scope": "array", "json": "array<object>",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "结构体数组 <-> 对象数组；MATLAB 语义会自动把字段并集补到所有元素（缺失值为 []）。STRUCT_ARRAY_FIELD_MISMATCH 仅为防御异常/非标准表示，正常路径不触发；JSON 异构对象数组经 jsondecode 通常成为 cell。",
    },
    {
        "matlab": "struct", "scope": "nested", "json": "object",
        "direction": "in+out", "support": SUPPORTED, "error_code": None,
        "reason": "",
        "notes": "嵌套结构体（struct 字段里还有 struct/cell）逐层递归编码。",
    },
    {
        "matlab": "table", "scope": "any",
        "json": "object{columns, column_types, row_count, kind}",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "JSON 没有表格类型；**列类型受限**：cell 列会变成嵌套数组，"
                  "categorical 列会变成 {values, categories}，datetime 列变成字符串，"
                  "自定义 class 列会报 OUTPUT_TYPE_UNSUPPORTED",
        "notes": "table 编码为 {kind, columns, column_types, row_count}，"
                 "列名作为 columns 的键；产出诊断 TABLE_AS_OBJECT。",
    },
    {
        "matlab": "timetable", "scope": "any",
        "json": "object{columns, column_types, row_count, time}",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "同 table；另外时间列按 ISO 8601 字符串输出（时区信息丢失）",
        "notes": "timetable 比 table 多一个 time 字段（行时间戳数组）。",
    },
    {
        "matlab": "categorical", "scope": "any",
        "json": "object{values, categories}",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "JSON 没有分类类型；**类别顺序与 missing 语义**只能近似",
        "notes": "编码为 {values, categories}：values 是字符串数组，"
                 "categories 是类别列表；missing 记空串（诊断 CATEGORICAL_AS_STRINGS）。",
    },
    {
        "matlab": "datetime", "scope": "any", "json": "string(ISO8601)",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "**时区、Format、NaT** 在字符串里无法表达",
        "notes": "按 ISO 8601 字符串输出（诊断 DATETIME_AS_STRING）。",
    },
    {
        "matlab": "duration", "scope": "any", "json": "string",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "duration 的 Format 与负时长语义在字符串里简化",
        "notes": "按 MATLAB 显示格式的字符串输出（诊断 DURATION_AS_STRING）。",
    },
    {
        "matlab": "sparse", "scope": "any",
        "json": "object{format, rows, cols, nnz, i, j, v}",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "JSON 没有稀疏矩阵类型，只能按 (i, j, v) 三元组表达；"
                  "且只有出参方向（声明成入参直接拒绝）",
        "notes": "按 (i, j, v) 三元组编码，避免稠密化撑爆内存（诊断 SPARSE_AS_TRIPLET）。",
    },
    {
        "matlab": "complex", "scope": "any", "json": "object{real, imag}",
        "direction": "out", "support": PARTIAL, "error_code": None,
        "reason": "JSON 没有复数类型",
        "notes": "编码为 {real, imag}（诊断 COMPLEX_AS_OBJECT）。",
    },
    {
        "matlab": "function_handle", "scope": "any", "json": None,
        "direction": "out", "support": UNSUPPORTED,
        "error_code": OUTPUT_UNSUPPORTED_CODE,
        "reason": "函数句柄没有可移植的 JSON 表示（MATLAB/Octave 内部函数指针）",
        "notes": "显式报 OUTPUT_TYPE_UNSUPPORTED，不静默降级。",
    },
    {
        "matlab": "classdef", "scope": "any", "json": None,
        "direction": "out", "support": UNSUPPORTED,
        "error_code": OUTPUT_UNSUPPORTED_CODE,
        "reason": "classdef 对象的**内部状态不可通用序列化**"
                  "（私有属性、对象身份、句柄语义都丢失）",
        "notes": "显式报 OUTPUT_TYPE_UNSUPPORTED；建议能力函数自己转成 struct 再返回。",
    },
    {
        "matlab": "gpuArray", "scope": "any", "json": None,
        "direction": "out", "support": UNSUPPORTED,
        "error_code": OUTPUT_UNSUPPORTED_CODE,
        "reason": "GPU 数组需要专用传输通道（CUDA/主机显存拷贝），本 CLI 不提供",
        "notes": "显式报 OUTPUT_TYPE_UNSUPPORTED；本机若无 GPU 则该类型根本不会出现。",
    },
    {
        "matlab": "null", "scope": "any", "json": None,
        "direction": "in", "support": UNSUPPORTED,
        "error_code": INPUT_UNSUPPORTED_CODE,
        "reason": "MATLAB 没有与 JSON null 对应的值（空值要用 [] 或 missing）",
        "notes": "入参显式报 INPUT_TYPE_UNSUPPORTED；出参用 null 表示 NaN/Inf。",
    },
]

#: 声明类型（能力注册表里的 type 字符串）-> 该类型所在行的支持级别
_DECLARED_INDEX = {}
for _row in _TABLE:
    for _name in _row["matlab"].split("|"):
        _DECLARED_INDEX.setdefault(_name.strip().lower(), []).append(_row)

#: MATLAB 基础类 -> 允许的 JSON 形态（用于按声明类型校验入参）
_NUMERIC = {"double", "single", "numeric", "real",
            "int8", "int16", "int32", "int64",
            "uint8", "uint16", "uint32", "uint64"}
_TEXTUAL = {"char", "string", "text", "textscalar", "charrow", "stringrow"}
_LOGICAL = {"logical"}
_CELL = {"cell"}
_STRUCT = {"struct"}


def type_mapping_table():
    """机器可读的类型映射表（写入 `schemas/type-mapping.json`）。"""
    return {
        "schema_version": "1.0",
        "support_levels": [SUPPORTED, PARTIAL, UNSUPPORTED],
        "directions": ["in", "out", "in+out"],
        "input_unsupported_code": INPUT_UNSUPPORTED_CODE,
        "output_unsupported_code": OUTPUT_UNSUPPORTED_CODE,
        "types": [dict(row) for row in _TABLE],
    }


def support_for(matlab_type):
    """查某个 MATLAB 类型名（可含 | 分隔的别名）的支持级别。

    查不到 -> 不支持（宁可显式报错，也不猜）。
    """
    if not matlab_type:
        return UNSUPPORTED
    key = str(matlab_type).strip().lower()
    rows = _DECLARED_INDEX.get(key)
    if not rows:
        return UNSUPPORTED
    for row in rows:
        if row["support"] == SUPPORTED:
            return SUPPORTED
    for row in rows:
        if row["support"] == PARTIAL:
            return PARTIAL
    return UNSUPPORTED


def error_code_for(matlab_type, direction):
    """该类型在该方向上不支持时应当报的错误码。"""
    key = str(matlab_type or "").strip().lower()
    rows = _DECLARED_INDEX.get(key) or []
    for row in rows:
        if row["direction"] in (direction, "in+out"):
            if row["support"] == UNSUPPORTED and row.get("error_code"):
                return row["error_code"]
    return INPUT_UNSUPPORTED_CODE if direction == "in" else OUTPUT_UNSUPPORTED_CODE


#: 出参方向的判定用：声明类型在**入参方向**是否允许（映射表里至少有一行
#: direction 是 in 或 in+out）。table/timetable/categorical/datetime/duration/
#: sparse/complex 只有 out 行 ⇒ 声明成入参就在 Python 侧拦下，不进 MATLAB 等 16 s。
def input_allowed(matlab_type):
    if not matlab_type:
        return True          # 未声明类型不做判定（与 json_matches_declared 同口径）
    rows = _DECLARED_INDEX.get(str(matlab_type).strip().lower())
    if not rows:
        return False         # 映射表里没有的类型 ⇒ 不支持（support_for 同样报 UNSUPPORTED）
    return any(row["direction"] in ("in", "in+out") for row in rows)


def classify_json(value):
    """给一个 JSON 值定名：返回 (matlab 类型, 形态)。

    数组判定走 **C 级 type 集**（`set(map(type, ...))`）而不是逐元素
    `all(isinstance(...))`：后者对 1e6 标量是两遍 Python 循环（~100 ms），
    而本函数在入参体检里对每个带声明的参数都会被调一次。口径不变。
    """
    if value is None:
        return ("null", "any")
    if isinstance(value, bool):
        return ("logical", "scalar")
    if isinstance(value, (int, float)):
        return ("double", "scalar")
    if isinstance(value, str):
        return ("char", "scalar")
    if isinstance(value, list):
        if not value:
            return ("cell", "array")
        types = set(map(type, value))
        if types == {bool}:
            return ("logical", "array")
        if types <= {int, float}:
            return ("double", "vector")
        if types == {list}:
            return ("double", "matrix")
        return ("cell", "array")
    if isinstance(value, dict):
        return ("struct", "scalar")
    return ("null", "any")


def _is_json_number(value):
    """JSON number（bool 在 MATLAB 里是 logical，不算数值）。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


#: 三类"叶子同质"数组的叶子谓词与精确类型集（type 集，bool 与 int 在这里严格区分）
_NUMERIC_LEAF = frozenset((int, float))
_LOGICAL_LEAF = frozenset((bool,))
_TEXT_LEAF = frozenset((str,))


def _regular_shape(value, leaf_ok, leaf_types):
    """规整数组的形状：每个叶子都满足 ``leaf_ok``、各层长度一致。

    :return: 形状 tuple（叶子 ``()``、``(3,)`` 向量、``(2,2)`` 矩阵、``(2,2,2)`` nd）；
             不规整 / 含不合格叶子 / 空数组 -> None

    性能口径（**不许回归** bigdata 路径）：**宽而浅快路**——一层的 type 集
    全是叶子类型时直接判 ``(len,)``，一次 C 级迭代、零逐元素 Python 调用
    （1e6 标量 ~10 ms；改前逐元素递归 ~150 ms）。有子数组的才逐个比对形状。
    """
    if leaf_ok(value):
        return ()
    if not isinstance(value, list) or not value:
        # 空数组形状不唯一：[] 既是空 double 也是空 cell，无法从 JSON 断定
        return None
    if set(map(type, value)) <= leaf_types:
        return (len(value),)
    first = _regular_shape(value[0], leaf_ok, leaf_types)
    if first is None:
        return None
    for item in value[1:]:
        if _regular_shape(item, leaf_ok, leaf_types) != first:
            return None
    return (len(value),) + first


def _numeric_array_shape(value):
    """纯数值嵌套数组的形状（规则与 MATLAB jsondecode 建矩阵一致）。

    :return: 形状 tuple（如 (3,) 向量、(2,2) 矩阵、(2,2,2) nd）；
             不规整 -> None
    """
    return _regular_shape(value, _is_json_number, _NUMERIC_LEAF)


def _logical_array_shape(value):
    """纯布尔嵌套数组的形状（logical 数组 ⇔ array<boolean>）。"""
    return _regular_shape(value, lambda v: isinstance(v, bool), _LOGICAL_LEAF)


def _text_array_shape(value):
    """纯字符串嵌套数组的形状（string/cellstr 数组 ⇔ array<string>）。"""
    return _regular_shape(value, lambda v: isinstance(v, str), _TEXT_LEAF)


def _leaves_all_of(value, leaf_ok):
    """递归检查所有叶子是否都满足 ``leaf_ok``。"""
    if isinstance(value, list):
        return all(_leaves_all_of(item, leaf_ok) for item in value)
    return leaf_ok(value)


def _list_problem(value, label, shape_fn, leaf_ok):
    """list 入参被拒的具体问题；(label, hint) 或 None（形状规整 ⇒ 没问题）。

    :param label: "数值" / "布尔" / "字符串"（错误信息与 hint 里用）
    :param shape_fn: 形状判定（同 json_matches_declared 用的那一个）
    :param leaf_ok: 叶子谓词（区分"叶子都对、只是形状不规整"与"混了别的类型"）
    """
    if not isinstance(value, list):
        return None
    if not value:
        return ("空数组",
                "空 JSON 数组无法确定是空 double 还是空 cell，语义不唯一，"
                "显式拒绝；要传空值请在能力函数内部构造。"
                "若确需传空：把声明改成 cell（`[]` 在 cell 声明下合法；"
                "用 arguments 块声明时 MATLAB 会转成 0×0 cell），"
                "或让能力函数内部自建空值")
    if shape_fn(value) is not None:
        return None
    if _leaves_all_of(value, leaf_ok):
        return ("形状不规整的%s数组" % label,
                "嵌套深度与每层长度必须一致（MATLAB 只接受矩形数组）")
    return ("含非%s元素的数组" % label,
            "%s声明只接受%s标量或纯%s数组；混合类型请把声明改成 cell"
            % (label, label, label))


def _numeric_list_problem(value):
    """数值声明下 list 入参被拒的具体问题；(label, hint) 或 None。"""
    return _list_problem(value, "数值", _numeric_array_shape, _is_json_number)



#: 空数组 `[]` 的**统一口径**（P1-3，2026-11-30；MATLAB R2026b 实测）。
#: 分两层写清，因为两层的事实不同：
#:   **Python 校验层**：
#:     ① `[]` **只有 cell 声明**（以及无声明直通）下合法；
#:     ② 数值/逻辑/字符串/结构体声明下 `[]` **显式拒绝**
#:        （INPUT_SCHEMA_VIOLATION，退 3）：调用方意图在"空 double /
#:        空 cell"之间不唯一，这些声明要求无歧义实参 ⇒ 宁缺勿滥
#:        （要传空值请在能力函数内部构造）。
#:   **MATLAB 交付层**（同一 jsondecode，两传输通道逐字一致）：
#:     ③ 能力用 **arguments 块**声明 `x cell` 时，MATLAB 的参数校验会把
#:        `[]` 转成 **0×0 cell**（实测 iscell=true）——调用方意图被兑现；
#:     ④ 仅注册表声明 / 无声明时交付 **0×0 double**（jsondecode 事实）；
#:     ⑤ 空 cell（`{}`）**无法从 JSON 直接构造**；出参方向 `{}` 与 `[]`
#:        都编码为 `[]`（jsonencode 事实）⇒ 空数组**不往返**。
#: 建议：要空 cell 的能力用 arguments 块声明 cell（自动转换），
#: 或在函数内部 `{}` 自建。本口径由
#: test/test_p1p2_perf_observability.py 锁定（含"改坏必失败"自检）。
EMPTY_ARRAY_LEGAL_UNDER = ("cell",)


def empty_array_ruling(declared):
    # `[]` 在该声明下的裁定（机器可判定，P1-3）。
    # :return: {"legal": bool, "declared": str, "delivers": str,
    #           "code": str|None, "reason": str}
    key = str(declared or "").strip().lower()
    legal = (not key) or key in _CELL
    if legal:
        return {
            "legal": True,
            "declared": key or "（无声明）",
            "delivers": ("arguments 块声明 cell：MATLAB 转成 0×0 cell；"
                         "仅注册表/无声明：0×0 double（jsondecode 事实）"),
            "code": None,
            "reason": "cell 对元素类型无约束，空数组是无歧义实参；"
                       "交付形态取决于声明方式（见 delivers）",
        }
    return {
        "legal": False,
        "declared": key,
        "delivers": None,
        "code": "INPUT_SCHEMA_VIOLATION",
        "reason": "空 JSON 数组的类型/形态不唯一（空 double 还是空 cell），"
                   "该声明要求无歧义实参，显式拒绝；要空值请在能力函数内部构造",
    }



def json_matches_declared(value, declared):
    """入参值是否符合**声明类型**（能力注册表里的 type）。

    数值类声明（double/single/各整型）接受：
      - 数值标量；
      - 形状规整的数值数组/矩阵/nd——与 schemas/type-mapping.json 的
        double scalar/vector/matrix/nd 四行（标量/向量/矩阵/nd 均
        supported）逐字对齐。
    `logical` 声明接受布尔标量与规整的布尔数组；`char`/`string` 类声明接受
    字符串标量与规整的字符串数组——与映射表的 `logical/array`（in+out
    supported）和 `string/array`（in+out partial）两行对齐。改前这两类只认
    标量、数组一律退 3，与映射表矛盾（审核发现）。
    空数组 `[]` 在以上任何声明下都拒绝（形状不唯一，见 types.empty_array_ruling）；
    结构体、null、混合 cell 对数值/逻辑/字符串声明仍不匹配，**不放宽成"什么都接受"**。
    """
    key = str(declared or "").strip().lower()
    if key in _NUMERIC:
        if _is_json_number(value):
            return True
        if isinstance(value, list):
            return _numeric_array_shape(value) is not None
        return False
    if key in _LOGICAL:
        if isinstance(value, bool):
            return True
        return isinstance(value, list) and _logical_array_shape(value) is not None
    if key in _TEXTUAL:
        if isinstance(value, str):
            return True
        return isinstance(value, list) and _text_array_shape(value) is not None
    if key in _CELL:
        return isinstance(value, list)
    if key in _STRUCT:
        return isinstance(value, dict)
    return True  # 未知声明类型不做判定（不误伤），但会在支持级别查询时报不支持


def check_input_supported(value, path=None):
    """入参方向的类型检查：**不支持就显式报错**，不做静默降级。"""
    kind, _scope = classify_json(value)
    if kind == "null":
        raise CliError(
            INPUT_UNSUPPORTED_CODE,
            "入参类型不受支持：JSON null 在 MATLAB 里没有对应值",
            path=path,
            detail={"json_type": "null", "matlab_type": "null"},
        )
    return kind


def validate_declared_args(args, declared, cap_name=None):
    """按能力注册表声明的类型校验入参。

    :param args: 实参 dict
    :param declared: {参数名: 声明类型字符串}
    :param cap_name: 能力 id（用于错误信息）
    """
    for name, decl in (declared or {}).items():
        if name not in args:
            continue
        value = args[name]
        check_input_supported(value, path=name)
        key = str(decl or "").strip().lower()
        if key and support_for(key) == UNSUPPORTED:
            raise CliError(
                INPUT_UNSUPPORTED_CODE,
                "能力 %s 的参数 %s 声明为 %s，该类型在 JSON↔MATLAB 映射表里"
                "不受支持" % (cap_name or "?", name, decl),
                path=name,
                detail={"declared_type": decl, "matlab_type": decl},
            )
        if key and not input_allowed(key):
            # 映射表里只有 out 行的类型（table/datetime/categorical/…）：
            # JSON 入参变不成它们，进了 MATLAB 也只会被参数校验打回。
            # 在这里拦下 = 省掉一次冷启动（"不起 MATLAB 就能判死"）。
            raise CliError(
                INPUT_UNSUPPORTED_CODE,
                "能力 %s 的参数 %s 声明为 %s，该类型在 JSON↔MATLAB 映射表里"
                "只能作为出参（direction=out），不能作为入参" % (
                    cap_name or "?", name, decl),
                path=name,
                hint="入参改传可映射的基础类型（数值/字符串/逻辑/结构体/cell），"
                     "让能力函数内部再构造该对象",
                detail={"declared_type": decl, "matlab_type": decl,
                        "direction": "out"},
            )
        if not json_matches_declared(value, key):
            label = _json_kind_cn(value)
            hint = None
            if key in _NUMERIC:
                problem = _numeric_list_problem(value)
            elif key in _LOGICAL:
                problem = _list_problem(value, "布尔", _logical_array_shape,
                                        lambda v: isinstance(v, bool))
            elif key in _TEXTUAL:
                problem = _list_problem(value, "字符串", _text_array_shape,
                                        lambda v: isinstance(v, str))
            else:
                problem = None
            if problem:
                label, hint = problem
            raise CliError(
                "INPUT_SCHEMA_VIOLATION",
                "能力 %s 的参数 %s 声明为 %s，收到的是 %s"
                % (cap_name or "?", name, decl, label),
                path=name,
                hint=hint,
                detail={"declared_type": decl, "actual_json_type": label},
            )


def _json_kind_cn(value):
    kind, scope = classify_json(value)
    label = {
        "null": "null",
        "logical": "布尔",
        "double": "数值",
        "char": "字符串",
        "cell": "数组",
        "struct": "对象",
    }.get(kind, kind)
    if kind == "double" and scope in ("vector", "matrix", "nd"):
        label = "数值数组"
    if kind == "cell" and scope == "array":
        label = "数组"
    return label

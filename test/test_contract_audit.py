# -*- coding: utf-8 -*-
"""**按 CONTRACT.md 逐条自查**的可执行审计（v1.3）。

上一轮两处契约级不一致——
    ① 显式 §--backend daemon§ 必然退 4（合同 §9.3 说它选本地 socket）；
    ② MCP 工具缺 §expr§/§set§/§capture_workspace§/§surface§（合同 §5/§9 说一一对应）
——都是**独立复核**才发现的：仓内测试只锁了"信封 / schema / 错误码"，
没有锁"**契约文档里承诺的表** vs **实现实际产生的取值**"。

本文件把 CONTRACT.md 里**机器可核对**的表逐条对齐（双向：多一个少一个都失败）：
    §1   信封 9 键（名字 + 顺序）      ↔ envelope.ENVELOPE_KEYS
    §1.1 error 的 5 个字段              ↔ 实现产出的 error 字典
    §1.4 mode 取值域                    ↔ core.MODES
    §2   退出码表（7 个码 + 名称 + 语义）↔ errors.EXIT / errors.EXIT_MEANING
    §3   错误码表                        ↔ errors.ERR_CODES
    §9.3 transport 取值域               ↔ core.TRANSPORT_VALUES
    §9.4 入参上限 64 MB                 ↔ core.DEFAULT_MAX_ARG_BYTES
    schema 的 mode 描述 / transport enum ↔ 上述两个取值域
    §9.4 嵌套深度上限 64 / 非有限值拒绝    ↔ envelope.MAX_JSON_DEPTH / scan_json_tree / canonical_json
    §4.1 规整数组入参 / ragged 与空数组拒绝  ↔ types.json_matches_declared
    §4.1 datetime ISO 8601 与失败显式报错   ↔ matlab/mc_encode.m（源码级）+ errors.ERR_CODES
    §9.6 --timeout 全后端一致 / 引擎软超时   ↔ 各后端 execute 签名 + daemon 透传（源码级）
    §1.6 信封恒严格合法 JSON / 任何异常出信封 ↔ canonical_json(allow_nan=False) + cli.main 兜底
"""

import inspect
import io
import json
import os
import re
import unittest
from contextlib import redirect_stdout
from unittest import mock

from matlab_cli import cli, core, envelope, errors, types

from . import support

CONTRACT_PATH = os.path.join(support.REPO_ROOT, "CONTRACT.md")
SCHEMA_PATH = os.path.join(support.REPO_ROOT, "schemas", "envelope.schema.json")


def _text():
    with open(CONTRACT_PATH, "r", encoding="utf-8") as f:
        return f.read()


def _section(text, start, end):
    i = text.index(start)
    j = text.index(end, i + len(start)) if end else len(text)
    return text[i:j]


def _rows(section):
    """取表格数据行（去掉表头与分隔行）。"""
    out = []
    for line in section.splitlines():
        s = line.strip()
        if not s.startswith("|") or s.startswith("|---") or s.startswith("| #"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not cells or not cells[0]:
            continue
        out.append(cells)
    return out


def _backticked(cell):
    m = re.match(r"^`([^`]+)`", cell)
    return m.group(1) if m else None


class TestEnvelopeContract(unittest.TestCase):
    def test_section1_envelope_keys_match_implementation(self):
        sec = _section(_text(), "## 1. 信封表", "### 1.1")
        doc_keys = [_backticked(r[1]) for r in _rows(sec)]
        doc_keys = [k for k in doc_keys if k]
        self.assertEqual(doc_keys, list(envelope.ENVELOPE_KEYS))

    def test_section1_1_error_fields_match_implementation(self):
        sec = _section(_text(), "### 1.1", "### 1.2")
        doc_fields = [_backticked(r[0]) for r in _rows(sec)]
        doc_fields = [f for f in doc_fields if f]
        payload = envelope.err_envelope(errors.CliError("USAGE_NO_COMMAND"))
        self.assertEqual(sorted(doc_fields), sorted(payload["error"].keys()))


class TestModeContract(unittest.TestCase):
    def test_section1_4_modes_match_implementation(self):
        sec = _section(_text(), "### 1.4", "### 1.5")
        doc_modes = [_backticked(r[0]) for r in _rows(sec)]
        doc_modes = [m for m in doc_modes if m]
        self.assertEqual(sorted(doc_modes), sorted(core.MODES))

    def test_schema_mode_description_lists_every_mode(self):
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            schema = json.load(f)
        desc = schema["properties"]["provenance"]["properties"]["mode"]["description"]
        for mode in core.MODES:
            self.assertIn(mode, desc, "schema 的 mode 描述漏了 %s" % mode)

    def test_every_mode_literal_in_core_is_declared(self):
        """实现里出现的 mode 字面量必须在 core.MODES 里（防止加了 mode 忘写契约）。"""
        with open(os.path.join(support.REPO_ROOT, "matlab_cli", "core.py"),
                  "r", encoding="utf-8") as f:
            src = f.read()
        found = set(re.findall(r"mode\s*=\s*\"([a-z0-9-]+)\"", src))
        for mode in found:
            self.assertIn(mode, core.MODES,
                          "core.py 里的 mode %s 没登记进 core.MODES" % mode)


class TestExitCodeContract(unittest.TestCase):
    def test_section2_exit_codes_match_implementation(self):
        sec = _section(_text(), "## 2. 退出码表", "### 2.1")
        doc = {}
        for cells in _rows(sec):
            m = re.match(r"^\*\*(\d+)\*\*$", cells[0])
            if not m:
                continue
            doc[int(m.group(1))] = cells[1]
        impl = {code: name for name, code in errors.EXIT.items()}
        self.assertEqual(doc, impl)

    def test_section2_meaning_matches_implementation(self):
        sec = _section(_text(), "## 2. 退出码表", "### 2.1")
        meanings = {}
        for cells in _rows(sec):
            m = re.match(r"^\*\*(\d+)\*\*$", cells[0])
            if m:
                meanings[int(m.group(1))] = cells[2]
        self.assertEqual(meanings, errors.EXIT_MEANING)


class TestErrorCodeContract(unittest.TestCase):
    def test_section3_codes_match_implementation(self):
        sec = _section(_text(), "## 3. 错误码表", "## 4.")
        doc_codes = set()
        for cells in _rows(sec):
            code = _backticked(cells[0])
            if code and re.match(r"^[A-Z][A-Z0-9_]*$", code):
                doc_codes.add(code)
        self.assertEqual(doc_codes, set(errors.ERR_CODES.keys()),
                         "契约 §3 的错误码表与实现不一致（多/少一个都算）")

    def test_section8_1_counts_match_implementation(self):
        """§8.1 的"沿用既有约定 16 / 本项目专有 13"必须与实现一致。"""
        sec = _section(_text(), "### 8.1", "### 8.2")
        inherited = [c for c in errors.ERR_CODES
                     if errors.ERR_CODES[c]["inherited_from_reference"]]
        own = [c for c in errors.ERR_CODES
               if not errors.ERR_CODES[c]["inherited_from_reference"]]
        self.assertIn("**%d**" % len(inherited), sec)
        self.assertIn("**%d**" % len(own), sec)

    def test_every_code_has_exit_and_hint(self):
        for code, row in errors.ERR_CODES.items():
            self.assertIn("exit", row, code)
            self.assertTrue(row.get("hint"), code)
            self.assertIn(row["exit"], errors.EXIT.values(), code)


class TestErrorCodeExitMappingContract(unittest.TestCase):
    """**R5**：契约 §3 里每个错误码的**退出码**必须与实现一致（双向）。

    （v1.4 之前审计只锁"错误码集合"，**不锁**"码 → 退出码"的映射：
      复核把某码的退出码 4 改成 5 时，审计本身仍然通过。）
    """

    def _contract_exit_map(self):
        text = _text()
        out = {}
        for start, end in (("### 3.1", "### 3.2"),
                            ("### 3.2", "### 3.3"),
                            ("### 3.3", "### 3.4")):
            block = _section(text, start, end)
            # 退出码**从章节标题里读**（"### 3.3 退出码 4 —— …"）
            # ⇒ 改标题里的数字，审计立刻能发现
            head = block.splitlines()[0]
            m = re.search(r"退出码\s*(\d+)", head)
            self.assertIsNotNone(m, head)
            fixed = int(m.group(1))
            for cells in _rows(block):
                code = _backticked(cells[0])
                if code and re.match(r"^[A-Z][A-Z0-9_]*$", code):
                    out[code] = fixed
        # §3.4 的表自带"退出"列
        for cells in _rows(_section(text, "### 3.4", "## 4.")):
            code = _backticked(cells[0])
            if code and re.match(r"^[A-Z][A-Z0-9_]*$", code):
                out[code] = int(cells[1])
        return out

    def test_every_code_exit_matches_implementation(self):
        doc = self._contract_exit_map()
        impl = {code: row["exit"] for code, row in errors.ERR_CODES.items()}
        self.assertEqual(doc, impl,
                         "契约 §3 的「错误码 → 退出码」映射与实现不一致")

    def test_a_changed_exit_code_would_be_caught(self):
        """负例：把某个码的退出码改掉 ⇒ 审计必须失败（不是只锁集合）。"""
        doc = self._contract_exit_map()
        impl = {code: row["exit"] for code, row in errors.ERR_CODES.items()}
        tampered = dict(doc)
        first = sorted(tampered)[0]
        tampered[first] = 5 if tampered[first] != 5 else 4
        self.assertNotEqual(tampered, impl)


class TestTypeMappingContract(unittest.TestCase):
    """**R1**：契约 §4 的类型映射表必须与事实源逐行一致。

    （v1.4 之前：契约 §4 把 table/categorical/sparse 写成 unsupported，
    而事实源是 partial/partial/supported —— 文档与实现矛盾。）
    """

    @staticmethod
    def _fact_source():
        with open(os.path.join(support.REPO_ROOT, "schemas", "type-mapping.json"),
                  "r", encoding="utf-8") as f:
            data = json.load(f)
        out = []
        for r in data["types"]:
            out.append({
                "types": tuple(sorted(str(r["matlab"]).replace(" ", "|").split("|"))),
                "scope": r["scope"],
                "json": r.get("json"),
                "direction": r["direction"],
                "support": r["support"],
                "error_code": r.get("error_code"),
            })
        return out

    @staticmethod
    def _contract_rows():
        sec = _section(_text(), "## 4. JSON", "### 4.1")
        rows = []
        for cells in _rows(sec):
            if cells[0] == "MATLAB 类型" or len(cells) < 6:
                continue
            types = tuple(sorted(cells[0].strip().strip("`").replace("|", " ").split()))
            scope = cells[1].split("(")[-1].rstrip(")").strip()

            def _val(cell):
                c = cell.strip()
                return None if c == "—" else c.strip("`")

            rows.append({
                "types": types,
                "scope": scope,
                "json": _val(cells[2]),
                "direction": cells[3].strip(),
                "support": cells[4].replace("*", "").strip(),
                "error_code": _val(cells[5]),
            })
        return rows

    def test_contract_table_matches_fact_source_row_by_row(self):
        fact = self._fact_source()
        doc = self._contract_rows()
        self.assertEqual(len(doc), len(fact),
                         "契约 §4 的行数与事实源不一致（多/少一行都算）")
        for i, (d, f) in enumerate(zip(doc, fact)):
            self.assertEqual(d["types"], f["types"], "第 %d 行类型名不一致" % (i + 1))
            self.assertEqual(d["scope"], f["scope"], "%s 的形态不一致" % (f["types"],))
            self.assertEqual(d["json"], f["json"], "%s 的 JSON 形态不一致" % (f["types"],))
            self.assertEqual(d["direction"], f["direction"], "%s 的方向不一致" % (f["types"],))
            self.assertEqual(d["support"], f["support"], "%s 的支持级别不一致" % (f["types"],))
            self.assertEqual(d["error_code"], f["error_code"], "%s 的 code 不一致" % (f["types"],))

    def test_coverage_type_counts_match_fact_source(self):
        """COVERAGE 的类型桥计数也要与事实源一致（v1.4 发现它写着 27，实际 30）。"""
        import collections
        with open(os.path.join(support.REPO_ROOT, "COVERAGE.md"),
                  "r", encoding="utf-8") as f:
            text = f.read()
        counts = collections.Counter(r["support"] for r in self._fact_source())
        total = sum(counts.values())
        m = re.search(r"覆盖 \*\*(\d+) 条类型映射\*\*", text)
        self.assertIsNotNone(m, "COVERAGE.md 里找不到类型映射计数")
        self.assertEqual(int(m.group(1)), total)
        for level in ("supported", "partial", "unsupported"):
            self.assertIn("%s %d" % (level, counts[level]), text,
                          "COVERAGE.md 的 %s 计数与事实源不符" % level)

    def test_contract_table_covers_every_fact_source_type(self):
        doc_types = set()
        for r in self._contract_rows():
            doc_types.update(r["types"])
        fact_types = set()
        for r in self._fact_source():
            fact_types.update(r["types"])
        self.assertEqual(doc_types, fact_types)


class TestOutputShapeContract(unittest.TestCase):
    """契约 §1.2 / §9.1 承诺的 **output 键**必须与实现产出的一致。

    （v1.4 之前 §1.2 漏了 run/script 的 `workspace`、doctor 的
      `resources`/`performance`/`surface`；§9.1 承诺的 exec value 也没兑现。）
    用**假后端**跑，毫秒级、不依赖 MATLAB。
    """

    @staticmethod
    def _doc_section12_keys():
        """**解析契约 §1.2 的 output 键表** -> {"run"/"script"/"doctor": 键集合}。

        ⚠️ 必须**从文档解析**（不能硬编码列表）：
        v1.4 之前这里硬编码了 ["artifacts","console","value","workspace"]，
        于是把 §1.2 表格改坏（删 workspace / 改成 workspaceX）审计仍然 exit 0
        ⇒ §1.2 实际**无人守门**。
        """
        sec = _section(_text(), "### 1.2", "### 1.3")
        out = {}
        for line in sec.splitlines():
            if not line.startswith("|"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 2:
                continue
            label, cell = cells[0], cells[1]
            keys = set(re.findall(r"`([a-z_]+)(?:\[\])?`", cell))
            if not keys:
                continue
            if "run" in label:
                out["run"] = keys
            elif label.startswith("`script`"):
                out["script"] = keys
            elif label.startswith("`doctor`"):
                out["doctor"] = keys
        return out

    @staticmethod
    def _impl_doctor_output_keys():
        """doctor 的 output 键（**从实现源码**取，不起 MATLAB ⇒ 默认可跑）。"""
        with open(os.path.join(support.REPO_ROOT, "matlab_cli", "core.py"),
                  "r", encoding="utf-8") as f:
            src = f.read()
        chunk = src[src.index("def cmd_doctor("):]
        chunk = chunk[:chunk.index("\ndef ", 10)]
        m = re.search(r"output=\{([^}]*)\}", chunk, flags=re.S)
        if m is None:
            raise AssertionError("core.py 的 cmd_doctor 里找不到 output 字典")
        # 键是**带引号**的："checks": checks, …
        self_keys = set(re.findall(r'"([a-z_]+)"\s*:', m.group(1)))
        return self_keys

    @staticmethod
    def _dispatch(command, positionals, options):
        from matlab_cli import core
        payload, _code = core.dispatch(command, positionals, options)
        return payload

    @staticmethod
    def _doc_output_keys(section_marker):
        """取契约里某个 `"output": { ... }` 块的**顶层**键（按缩进判层级）。"""
        sec = _section(_text(), section_marker, "###")
        keys = []
        inside = False
        indent = 0
        for line in sec.splitlines():
            if not inside:
                if re.search(r'"output"\s*:\s*\{', line):
                    inside = True
                    indent = len(line) - len(line.lstrip()) + 2
                continue
            m = re.match(r'^(\s*)"([a-z_]+)"\s*:', line)
            if m and len(m.group(1)) == indent:
                keys.append(m.group(2))
            elif line.strip().startswith("}"):
                break
        return set(keys)

    def test_run_output_keys_match_contract(self):
        payload = self._dispatch(
            "run", ["add_numbers"],
            {"backend": "fake", "args": '{"a": 1, "b": 2}'})
        doc = self._doc_section12_keys()["run"]
        self.assertEqual(sorted(doc), sorted(payload["output"].keys()),
                         "契约 §1.2 的 run output 键与实现不符")

    def test_script_output_keys_match_contract(self):
        payload = self._dispatch(
            "script", [os.path.join(support.CAP_DIR, "demo_script.m")],
            {"backend": "fake"})
        doc = self._doc_section12_keys()["script"]
        self.assertEqual(sorted(doc), sorted(payload["output"].keys()),
                         "契约 §1.2 的 script output 键与实现不符")

    def test_exec_output_keys_match_contract(self):
        payload = self._dispatch(
            "run", [], {"backend": "fake", "expr": "1+1"})
        self.assertEqual(sorted(payload["output"].keys()),
                         ["artifacts", "console", "value", "workspace",
                          "workspace_cleared"])
        # §9.1 承诺的 output 键集
        doc = self._doc_output_keys("### 9.1")
        self.assertIsNotNone(doc, "契约 §9.1 里找不到 output 块")
        doc = self._doc_section12_keys()["exec"] if "exec" in self._doc_section12_keys() else None
        if doc is None:
            # §9.1 的 exec 信封块（§1.2 表里没有 exec 行）
            doc = self._doc_output_keys("### 9.1")
        self.assertEqual(sorted(doc),
                         ["artifacts", "console", "value", "workspace",
                          "workspace_cleared"])

    def test_doctor_output_keys_match_contract(self):
        """doctor 行也走**解析式**断言（不依赖默认跳过的真 MATLAB 测试兜底）。"""
        doc = self._doc_section12_keys()["doctor"]
        self.assertEqual(sorted(doc),
                         sorted(self._impl_doctor_output_keys()),
                         "契约 §1.2 的 doctor output 键与实现不符")

    def test_artifact_roles_match_contract(self):
        """§1.3 的规范 role 集合 ↔ 实现常量。"""
        from matlab_cli import core
        sec = _section(_text(), "### 1.3", "### 1.4")
        m = re.search(r"规范 role：([a-z|]+)", sec)
        self.assertIsNotNone(m, "契约 §1.3 里找不到 role 集合")
        doc_roles = tuple(m.group(1).split("|"))
        self.assertEqual(doc_roles, core.CANONICAL_ROLES)


class TestModesHaveSingleSource(unittest.TestCase):
    """**R3**：core.py 里的 MODES 只能有**一个**定义源。

    （v1.4 之前有两份：一份旧的 6 值定义 + 一份现行 7 值定义，后者覆盖前者，
    旧的那份是死代码——读代码的人会以为 mode 只有 6 种。）
    """

    def test_modes_defined_exactly_once(self):
        with open(os.path.join(support.REPO_ROOT, "matlab_cli", "core.py"),
                  "r", encoding="utf-8") as f:
            src = f.read()
        assignments = re.findall(r"^MODES\s*=", src, flags=re.M)
        self.assertEqual(len(assignments), 1,
                         "core.py 里 MODES 有 %d 处定义（只能有 1 处）" % len(assignments))

    def test_modes_value_is_the_contract_vocabulary(self):
        self.assertIn("fake-backend", core.MODES)
        self.assertEqual(len(core.MODES), 7)


class TestAutoSessionContract(unittest.TestCase):
    """§9.2：免预热的 §provenance.timing.auto_session§ 取值域。"""

    def test_contract_lists_existing_and_started(self):
        sec = _section(_text(), "### 9.2", "### 9.3")
        self.assertIn("`existing`", sec)
        self.assertIn("`started`", sec)

    def test_implementation_returns_only_those(self):
        with open(os.path.join(support.REPO_ROOT, "matlab_cli", "session.py"),
                  "r", encoding="utf-8") as f:
            src = f.read()
        body = src[src.index("def ensure_session("):]
        body = body[:body.index("\ndef ", 10)]
        found = set(re.findall(r'return [^\n]*?\"(existing|started)\"', body))
        self.assertEqual(found, {"existing", "started"})


class TestTransportContract(unittest.TestCase):
    def test_section9_3_transports_match_implementation(self):
        sec = _section(_text(), "### 9.3", "### 9.4")
        doc = [_backticked(r[0]) for r in _rows(sec)]
        doc = [d for d in doc if d]
        # 表里还有 backend/transport 字段说明表，行首不是 backtick 的要滤掉
        doc = [d for d in doc if d in core.TRANSPORT_VALUES
               or d in core.TRANSPORT_BY_BACKEND.values()]
        self.assertEqual(sorted(set(doc)), sorted(core.TRANSPORT_VALUES))

    def test_section9_4_limit_matches_implementation(self):
        sec = _section(_text(), "### 9.4", "### 9.5")
        self.assertIn("64 MB", sec)
        self.assertEqual(core.DEFAULT_MAX_ARG_BYTES, 64 * 1024 * 1024)


# ---------------------------------------------------------------- P0 修复线的契约审计
# 下面六组断言把三条 P0 修复线写进 CONTRACT.md 的行为变成**可执行审计**
# （契约文本 <-> 实现，双向对齐；每组带「改坏->必须失败」自检）：
#   §9.4 JSON 嵌套深度上限 64 / 非有限值显式拒绝
#   §4.1 规整数组入参合法 / ragged 与空数组显式拒绝
#   §4.1 datetime ISO 8601、编码失败显式报错（源码级）
#   §9.6 --timeout 全后端一致 / 引擎侧软超时（源码级）
#   §1.6 信封恒严格合法 JSON / 任何异常都产出信封


def _nest_lists(n, innermost=1):
    """n 层嵌套数组：[[[...innermost...]]]。"""
    value = innermost
    for _ in range(n):
        value = [value]
    return value


def _strict_loads(text):
    """严格 JSON 解析：一遇裸 NaN/Infinity 立即失败。

    Python 默认解析器容忍 NaN/Infinity，拿它验证**不算数**（§1.6）。
    """
    def boom(const):
        raise ValueError("裸 JSON 常量 %r（不是严格合法 JSON）" % const)

    return json.loads(text, parse_constant=boom)


def _dispatch_fake(positionals, options):
    """进程内跑一次 run（fake 后端，毫秒级，不起 MATLAB）。"""
    opts = dict(options or {})
    opts.setdefault("backend", "fake")
    opts.setdefault("cap_dir", support.CAP_DIR)
    return core.dispatch("run", positionals, opts)


class TestDepthLimitContract(unittest.TestCase):
    """§9.4：JSON 嵌套深度上限 64 层——契约数字 <-> 实现常量 <-> 行为。"""

    def _doc_limit(self):
        sec = _section(_text(), "### 9.4", "### 9.5")
        m = re.search(r"嵌套深度上限[^\d]*(\d+)\s*层", sec)
        self.assertIsNotNone(m, "契约 §9.4 里找不到「嵌套深度上限 N 层」")
        return int(m.group(1))

    def _assert_matches_implementation(self):
        self.assertEqual(self._doc_limit(), envelope.MAX_JSON_DEPTH)

    def test_contract_limit_matches_implementation(self):
        self._assert_matches_implementation()

    def test_at_limit_passes_over_limit_rejected(self):
        self.assertIsNone(
            envelope.scan_json_tree(_nest_lists(envelope.MAX_JSON_DEPTH)))
        with self.assertRaises(errors.CliError) as ctx:
            envelope.scan_json_tree(_nest_lists(envelope.MAX_JSON_DEPTH + 1),
                                    where="--args")
        err = ctx.exception
        self.assertEqual(err.code, "INPUT_INVALID_VALUE")
        self.assertEqual(err.exit_code, 3)
        self.assertEqual(err.detail["depth"], envelope.MAX_JSON_DEPTH + 1)

    def test_limit_has_margin_on_both_sides(self):
        self.assertGreater(envelope.MAX_JSON_DEPTH, 16)
        self.assertLess(envelope.MAX_JSON_DEPTH, 500)

    def test_tampered_limit_would_be_caught(self):
        """改坏自检：实现常量被改成 1000（放任深层）=> 断言必须失败。"""
        with mock.patch.object(envelope, "MAX_JSON_DEPTH", 1000):
            with self.assertRaises(AssertionError):
                self._assert_matches_implementation()

class TestNonFiniteContract(unittest.TestCase):
    """§9.4 / §1.6：非有限值显式拒绝；信封恒严格合法 JSON。"""

    def test_contract_documents_non_finite_rejection(self):
        sec = _section(_text(), "### 9.4", "### 9.5")
        self.assertIn("非有限", sec)
        self.assertIn("INPUT_INVALID_JSON", sec)
        self.assertIn("INPUT_INVALID_VALUE", sec)

    def test_scan_rejects_non_finite_with_path(self):
        with self.assertRaises(errors.CliError) as ctx:
            envelope.scan_json_tree({"a": [1.0, float("inf")]}, where="--args")
        err = ctx.exception
        self.assertEqual(err.code, "INPUT_INVALID_VALUE")
        self.assertEqual(err.exit_code, 3)
        self.assertEqual(err.path, "$.a[1]")

    def test_canonical_json_never_emits_bare_tokens(self):
        payload = envelope.ok_envelope(type_="t", provider="p",
                                       input_={"a": 1}, output={"v": 2})
        text = envelope.canonical_json(payload)
        self.assertEqual(_strict_loads(text), payload)
        # 判别力：默认 json.dumps 会写裸 NaN，canonical_json 必须拒绝
        self.assertIn("NaN", json.dumps({"a": float("nan")}))
        with self.assertRaises(ValueError):
            envelope.canonical_json(envelope.ok_envelope(
                type_="t", provider="p", input_={"a": float("nan")}, output={}))

    def test_cli_rejects_non_finite_args_and_overflow(self):
        payload, code = _dispatch_fake(["add_numbers"], {"args": '{"a":NaN,"b":2}'})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_JSON")
        payload, code = _dispatch_fake(["add_numbers"], {"args": '{"a":1e999,"b":2}'})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_VALUE")
        self.assertEqual(payload["error"]["path"], "$.a")

    def test_set_channel_rejects_non_finite(self):
        payload, code = _dispatch_fake([], {"expr": "a+1", "set": ["a=Infinity"]})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_INVALID_JSON")


class TestArrayInputContract(unittest.TestCase):
    """§4.1：规整数组/矩阵/nd 入参合法；ragged 与空数组显式拒绝。"""

    def test_contract_documents_array_rules(self):
        sec = _section(_text(), "### 4.1", "### 4.2")
        self.assertIn("空数组", sec)
        self.assertIn("不规整", sec)
        self.assertIn("INPUT_SCHEMA_VIOLATION", sec)

    def test_numeric_declaration_accepts_regular_arrays(self):
        for value in (3, [1, 2, 3], [[1, 2], [3, 4]],
                      [[[1, 2], [3, 4]], [[5, 6], [7, 8]]]):
            self.assertTrue(types.json_matches_declared(value, "double"),
                            "%r 应被 double 声明接受" % (value,))

    def test_empty_and_ragged_rejected_with_hint(self):
        for bad, label in (([], "空数组"), ([[1, 2], [3]], "矩形")):
            with self.assertRaises(errors.CliError) as ctx:
                types.validate_declared_args({"a": bad}, {"a": "double"}, "demo")
            err = ctx.exception
            self.assertEqual(err.code, "INPUT_SCHEMA_VIOLATION")
            self.assertEqual(err.path, "a")
            self.assertIn(label, (err.message or "") + (err.hint or ""))

    def test_cli_level_arrays_accepted_and_rejected(self):
        payload, code = _dispatch_fake(
            ["add_numbers"], {"args": '{"a":[[1,2],[3,4]],"b":2}'})
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        for raw in ('{"a":[],"b":2}', '{"a":[[1,2],[3]],"b":2}', '{"a":"x","b":2}'):
            payload, code = _dispatch_fake(["add_numbers"], {"args": raw})
            self.assertEqual(code, 3, raw)
            self.assertEqual(payload["error"]["code"],
                             "INPUT_SCHEMA_VIOLATION", raw)
            self.assertEqual(payload["error"]["path"], "a", raw)

    def test_tampered_scalar_only_matcher_would_be_caught(self):
        """改坏自检：数值匹配退回「只认标量」=> 数组入参必须被拒（改坏现形）。"""
        def scalar_only(value, declared):
            return isinstance(value, (int, float)) and not isinstance(value, bool)

        with mock.patch.object(types, "json_matches_declared", scalar_only):
            payload, code = _dispatch_fake(
                ["add_numbers"], {"args": '{"a":[[1,2],[3,4]],"b":2}'})
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_SCHEMA_VIOLATION")

class TestDatetimeEncodingContract(unittest.TestCase):
    """§4.1：datetime 编码 ISO 8601；失败显式 OUTPUT_TYPE_UNSUPPORTED（源码级）。

    MATLAB 侧行为不起进程也能审计：格式串与三重守卫都在
    `matlab_cli/matlab/mc_encode.m` 里，改坏（含改回历史 bug 的
    月/分记号）会被这里的源码断言抓住。
    """

    ENCODE_PATH = os.path.join(support.REPO_ROOT, "matlab_cli", "matlab",
                               "mc_encode.m")

    @classmethod
    def _source(cls):
        with open(cls.ENCODE_PATH, "r", encoding="utf-8") as f:
            return f.read()

    def test_contract_documents_iso_and_failure_code(self):
        sec = _section(_text(), "### 4.1", "### 4.2")
        self.assertIn("ISO 8601", sec)
        self.assertIn("OUTPUT_TYPE_UNSUPPORTED", sec)
        self.assertIn("不静默降级", sec)

    def test_format_string_uses_matlab_month_minute_notation(self):
        found = re.findall(r"fmt\s*=\s*'((?:[^']|'')*)'", self._source())
        self.assertEqual(found, ["yyyy-MM-dd''T''HH:mm:ss"],
                         "mc_encode.m 的 datetime 格式串必须是 ISO 8601"
                         "（MATLAB 记号 MM=月、mm=分钟、ss=秒）")

    def test_datetime_failure_paths_map_to_mc_unsupported(self):
        src = self._source()
        chunk = src[src.index("function v = mc_enc_datetime(v)"):]
        chunk = chunk[:chunk.index("function v = mc_enc_duration")]
        # 三重守卫：编码期 warning / 空串 / 回读校验不一致（另加 NaT 自校验）
        self.assertGreaterEqual(chunk.count("mc:unsupported"), 3)
        self.assertIn("lastwarn", chunk)

    def test_failure_code_is_registered_with_exit_4(self):
        self.assertEqual(errors.ERR_CODES["OUTPUT_TYPE_UNSUPPORTED"]["exit"], 4)

    def test_tampered_format_string_would_be_caught(self):
        """改坏自检：历史 bug 的格式串（月/分用反）必须被探测器抓住。"""
        broken = "fmt = 'yyyy-mm-dd''T''HH:MM:SS';"
        self.assertNotEqual(
            re.findall(r"fmt\s*=\s*'((?:[^']|'')*)'", broken),
            ["yyyy-MM-dd''T''HH:mm:ss"])


class TestTimeoutSemanticsContract(unittest.TestCase):
    """§9.6：--timeout 全后端语义一致；引擎侧是软超时（不是硬取消）。"""

    #: P0-4 修复**前** daemon 服务端的 execute 调用（git 8185623 原样）——
    #: timeout 被丢掉，--timeout 在默认快路径完全失效。
    PRE_FIX_SERVER_CALL = (
        'result = self.backend.execute(\n'
        '                    req.get("op") or "run",\n'
        '                    req.get("target"),\n'
        '                    req.get("args"),\n'
        '                    cwd=req.get("cwd"),\n'
        '                    capture=bool(req.get("capture")))')

    def test_contract_documents_timeout_semantics(self):
        sec = _section(_text(), "### 9.6", "### 8.3")
        self.assertIn("软超时", sec)
        self.assertIn("所有后端", sec)
        self.assertIn("daemon", sec)
        self.assertIn("仍会跑完", sec)

    def test_every_backend_execute_takes_per_call_timeout(self):
        from matlab_cli.backends.base import Backend
        from matlab_cli.backends.batch import BatchBackend
        from matlab_cli.backends.daemon import DaemonBackend
        from matlab_cli.backends.engine import EngineBackend
        from matlab_cli.backends.fake import FakeBackend
        classes = [Backend, BatchBackend, DaemonBackend, EngineBackend,
                   FakeBackend]
        try:
            from matlab_cli.backends.runmat import RunMatBackend
        except ImportError:
            pass
        else:
            classes.append(RunMatBackend)
        for cls in classes:
            params = inspect.signature(cls.execute).parameters
            self.assertIn("timeout", params,
                          "%s.execute 缺 per-call timeout 参数" % cls.__name__)

    def test_daemon_server_forwards_request_timeout(self):
        with open(os.path.join(support.REPO_ROOT, "matlab_cli", "daemon.py"),
                  "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn('timeout=req.get("timeout")', src,
                      "daemon 服务端必须把请求里的 timeout 透传给后端（P0-4）")

    def test_daemon_client_sends_timeout_in_request(self):
        with open(os.path.join(support.REPO_ROOT, "matlab_cli", "backends",
                               "daemon.py"), "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn('"timeout": eff_timeout', src)

    def test_engine_side_is_soft_timeout(self):
        with open(os.path.join(support.REPO_ROOT, "matlab_cli", "backends",
                               "engine.py"), "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn("fut.cancel()", src)
        self.assertIn('"TIMEOUT"', src)

    def test_timeout_error_codes_exit_6(self):
        self.assertEqual(errors.EXIT["TIMEOUT"], 6)
        self.assertEqual(errors.ERR_CODES["TIMEOUT"]["exit"], 6)
        self.assertEqual(errors.ERR_CODES["SESSION_QUEUE_TIMEOUT"]["exit"], 6)

    def test_tampered_passthrough_would_be_caught(self):
        """改坏自检：P0-4 修复前的服务端调用（timeout 被丢）必须被探测器抓住。"""
        self.assertNotIn('timeout=req.get("timeout")', self.PRE_FIX_SERVER_CALL)

class TestEnvelopeLegalityContract(unittest.TestCase):
    """§1.6：信封恒严格合法 JSON；任何异常都产出信封（顶层兜底）。"""

    def test_contract_documents_legality_and_fallback(self):
        sec = _section(_text(), "### 1.6", "## 2.")
        self.assertIn("allow_nan=False", sec)
        self.assertIn("INTERNAL_ERROR", sec)
        self.assertIn("裸 traceback", sec)
        self.assertIn("stdout 为空", sec)

    def test_unexpected_exception_yields_internal_error_envelope(self):
        """dispatch 抛未预期异常 => 退 5 + INTERNAL_ERROR + 合法信封。

        兜底一旦被删掉（回到裸 traceback / 空 stdout），本用例直接失败。
        """
        def boom(*a, **kw):
            raise RuntimeError("模拟未预期异常")

        buf = io.StringIO()
        with mock.patch.object(core, "dispatch", boom):
            with redirect_stdout(buf):
                code = cli.main(["run", "add_numbers", "--args",
                                 '{"a":1,"b":2}', "--cap-dir",
                                 support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 5)
        payload = _strict_loads(buf.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "INTERNAL_ERROR")

    def test_exit_1_reserved_for_matlab_runtime_errors(self):
        self.assertEqual(errors.EXIT_MEANING[1], "MATLAB 运行期错误")


if __name__ == "__main__":
    unittest.main()

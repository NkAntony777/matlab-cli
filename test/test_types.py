# -*- coding: utf-8 -*-
"""JSON ↔ MATLAB 类型映射表的**逐类**测试。

纪律：每一类都必须明确标注 支持／部分支持／不支持；
不支持的必须**显式报错并给 code**（绝不静默降级）；
部分支持的降级必须**留痕**（warnings）。
"""

import unittest

from matlab_cli import types
from matlab_cli.errors import CliError

from . import support


class TestMappingTableShape(unittest.TestCase):
    def test_table_has_three_support_levels_only(self):
        table = types.type_mapping_table()
        self.assertEqual(table["support_levels"],
                         ["supported", "partial", "unsupported"])

    def test_every_row_declares_error_code_when_unsupported(self):
        for row in types.type_mapping_table()["types"]:
            if row["support"] == "unsupported":
                self.assertTrue(row["error_code"], row["matlab"])
            else:
                self.assertIsNone(row["error_code"], row["matlab"])

    def test_required_classes_are_present(self):
        """**完整**的 MATLAB 类型集合都必须有明确条目。"""
        names = set()
        for row in types.type_mapping_table()["types"]:
            names.update(n.strip() for n in row["matlab"].split("|"))
        for required in ("double", "single", "int8", "int64", "char", "logical",
                         "cell", "cellstr", "string", "struct", "table",
                         "timetable", "categorical", "datetime", "duration",
                         "sparse", "function_handle", "classdef", "gpuArray"):
            self.assertIn(required, names, required)

    def test_every_class_has_exactly_one_support_level(self):
        for row in types.type_mapping_table()["types"]:
            self.assertIn(row["support"],
                          ("supported", "partial", "unsupported"), row["matlab"])

    def test_table_covers_the_task_required_classes(self):
        """任务要求的十类：数值标量/向量/矩阵、字符、逻辑、cell、结构体、
        table、时间。"""
        scopes = {(row["matlab"], row["scope"]) for row
                  in types.type_mapping_table()["types"]}
        for key in (("double", "scalar"), ("double", "vector"),
                    ("double", "matrix"), ("char", "scalar"),
                    ("logical", "scalar"), ("cell", "array"),
                    ("struct", "scalar"), ("table", "any"),
                    ("datetime", "any")):
            self.assertIn(key, scopes)


class TestClassifyJson(unittest.TestCase):
    def test_number(self):
        self.assertEqual(types.classify_json(1.5), ("double", "scalar"))

    def test_bool_is_logical_not_double(self):
        self.assertEqual(types.classify_json(True), ("logical", "scalar"))

    def test_string_is_char(self):
        self.assertEqual(types.classify_json("hi"), ("char", "scalar"))

    def test_number_array_is_vector(self):
        self.assertEqual(types.classify_json([1, 2, 3]), ("double", "vector"))

    def test_bool_array_is_logical(self):
        self.assertEqual(types.classify_json([True, False]),
                         ("logical", "array"))

    def test_matrix(self):
        self.assertEqual(types.classify_json([[1, 2], [3, 4]]),
                         ("double", "matrix"))

    def test_mixed_array_is_cell(self):
        self.assertEqual(types.classify_json([1, "a", True]),
                         ("cell", "array"))

    def test_object_is_struct(self):
        self.assertEqual(types.classify_json({"a": 1}), ("struct", "scalar"))

    def test_null_is_null(self):
        self.assertEqual(types.classify_json(None), ("null", "any"))


class TestSupportLookup(unittest.TestCase):
    def test_supported_types(self):
        for t in ("double", "char", "logical", "cell", "struct"):
            self.assertEqual(types.support_for(t), types.SUPPORTED, t)

    def test_unsupported_types(self):
        """明确不支持的类型（必须显式报错并给 code）。"""
        for t in ("function_handle", "classdef", "gpuArray"):
            self.assertEqual(types.support_for(t), types.UNSUPPORTED, t)

    def test_table_is_partial_not_unsupported(self):
        """table/timetable/categorical 已实现为**部分支持**（列类型受限）。"""
        for t in ("table", "timetable", "categorical"):
            self.assertEqual(types.support_for(t), types.PARTIAL, t)

    def test_partial_rows_state_what_is_lost(self):
        """部分支持必须写清**哪部分不支持**（含原因）。"""
        for row in types.type_mapping_table()["types"]:
            if row["support"] == types.PARTIAL:
                self.assertTrue(row.get("reason"),
                                "partial 行必须写明原因：%s" % row["matlab"])

    def test_partial_types(self):
        for t in ("complex", "datetime", "duration"):
            self.assertEqual(types.support_for(t), types.PARTIAL, t)

    def test_unknown_type_is_unsupported_not_guessed(self):
        """查不到的类型 -> 不支持（宁可显式报错，也不猜）。"""
        self.assertEqual(types.support_for("some_weird_type"),
                         types.UNSUPPORTED)


class TestInputValidation(unittest.TestCase):
    def test_null_input_raises_with_code(self):
        with self.assertRaises(CliError) as ctx:
            types.check_input_supported(None, path="a")
        self.assertEqual(ctx.exception.code, "INPUT_TYPE_UNSUPPORTED")
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_declared_unsupported_type_raises_with_code(self):
        with self.assertRaises(CliError) as ctx:
            types.validate_declared_args({"t": "x"},
                                         {"t": "function_handle"}, "demo")
        self.assertEqual(ctx.exception.code, "INPUT_TYPE_UNSUPPORTED")
        self.assertEqual(ctx.exception.path, "t")

    def test_declared_type_mismatch_raises_schema_violation(self):
        with self.assertRaises(CliError) as ctx:
            types.validate_declared_args({"a": "not a number"},
                                         {"a": "double"}, "demo")
        self.assertEqual(ctx.exception.code, "INPUT_SCHEMA_VIOLATION")
        self.assertEqual(ctx.exception.path, "a")

    def test_correct_declared_type_passes(self):
        types.validate_declared_args({"a": 1.0}, {"a": "double"}, "demo")
        types.validate_declared_args({"a": "x"}, {"a": "char"}, "demo")
        types.validate_declared_args({"a": True}, {"a": "logical"}, "demo")
        types.validate_declared_args({"a": [1]}, {"a": "cell"}, "demo")
        types.validate_declared_args({"a": {"k": 1}}, {"a": "struct"}, "demo")

    def test_no_silent_degradation_through_cli(self):
        """不支持的输入类型：CLI 必须给退出码 3 + 稳定 code。"""
        code, payload, _ = support.cli_json(
            ["run", "add_numbers", "--args", '{"a": null, "b": 1}',
             "--cap-dir", support.CAP_DIR, "--backend", "fake"])
        self.assertEqual(code, 3)
        self.assertEqual(payload["error"]["code"], "INPUT_TYPE_UNSUPPORTED")
        self.assertFalse(payload["ok"])


class TestMappingIsDocumented(unittest.TestCase):
    def test_mapping_table_json_matches(self):
        import json
        import os
        path = os.path.join(support.REPO_ROOT, "schemas", "type-mapping.json")
        with open(path, "r", encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk, types.type_mapping_table())

    def test_contract_doc_mentions_every_class(self):
        import os
        path = os.path.join(support.REPO_ROOT, "CONTRACT.md")
        if not os.path.exists(path):
            self.skipTest("CONTRACT.md 尚未生成")
        with open(path, "r", encoding="utf-8") as f:
            doc = f.read()
        for name in ("double", "char", "logical", "cell", "struct", "table",
                     "datetime"):
            self.assertIn(name, doc, name)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""**打包布局**的锁定测试（发布前审计 B3 的回归防线）。

背景：装出来的 wheel 里**没有** `schemas/`、`mfunctions/`，而
`core.py` 按"源码仓布局"去找它们 ⇒ 装完 `matlab-cli schema --json` 退 5、
`matlab-cli list --brief` count=0、README 的 `run add_numbers` 跑不起来。

本文件锁三件事：

1. **定位逻辑**：同一份 `resolve_data_dir` 在三种布局下都能找到随包数据：
       L1 源码仓布局   <repo>/matlab_cli  +  <repo>/schemas
       L2 安装布局     site-packages/matlab_cli/{schemas,mfunctions}（随包数据）
       L3 npm tarball  <tarball>/matlab_cli  +  <tarball>/schemas
2. **定位优先级**：环境变量覆盖 > 包内随包数据 > 源码树同级目录；
   三层都没命中时返回 None（**不许**静默当成空目录）。
3. **打包声明**：`pyproject.toml` 仍然声明了这些数据（版本、SPDX 许可、
   `matlab_cli.matlab` 包、`package-dir` 映射、`package-data`）——
   改漏任何一条 ⇒ 这里立刻红。

不真的建 wheel（太慢、还要联网）；wheel 的真实内容由发布前的实跑验收兜底。
"""

import os
import unittest
from unittest import mock

from matlab_cli import __version__, core

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYPROJECT = os.path.join(REPO_ROOT, "pyproject.toml")


def _make_tree(root, relpath, filename, content="x"):
    """在 root 下造一个文件（顺带造出中间目录）。"""
    d = os.path.join(root, relpath)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, filename)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


class TestResolveDataDirLayouts(unittest.TestCase):
    """三种布局都能定位到随包数据（用假目录复现，毫秒级）。"""

    def setUp(self):
        self._tmp = os.path.join(REPO_ROOT, ".tmp", "test-package-layout")
        os.makedirs(self._tmp, exist_ok=True)

    def tearDown(self):
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_l1_source_checkout_layout(self):
        """L1 源码仓：包目录的**父目录**下有 schemas/ 与 mfunctions/。"""
        root = os.path.join(self._tmp, "l1")
        pkg = os.path.join(root, "matlab_cli")
        os.makedirs(pkg, exist_ok=True)
        _make_tree(root, "schemas", "envelope.schema.json")
        _make_tree(root, "mfunctions", "add_numbers.m")
        self.assertEqual(
            core.resolve_data_dir("schemas", package_dir=pkg, repo_root=root),
            os.path.join(root, "schemas"))
        self.assertEqual(
            core.resolve_data_dir("mfunctions", package_dir=pkg, repo_root=root),
            os.path.join(root, "mfunctions"))

    def test_l2_installed_site_packages_layout(self):
        """L2 安装后：数据在**包目录内**（随包数据）⇒ 命中 P1。"""
        root = os.path.join(self._tmp, "l2")
        pkg = os.path.join(root, "matlab_cli")
        os.makedirs(pkg, exist_ok=True)
        _make_tree(pkg, "schemas", "envelope.schema.json")
        _make_tree(pkg, "mfunctions", "add_numbers.m")
        self.assertEqual(
            core.resolve_data_dir("schemas", package_dir=pkg, repo_root=root),
            os.path.join(pkg, "schemas"))
        self.assertEqual(
            core.resolve_data_dir("mfunctions", package_dir=pkg, repo_root=root),
            os.path.join(pkg, "mfunctions"))

    def test_l3_npm_tarball_layout(self):
        """L3 npm tarball：包目录与 schemas/ 同级（源码树）⇒ 命中 P2。"""
        root = os.path.join(self._tmp, "l3")
        pkg = os.path.join(root, "matlab_cli")
        os.makedirs(pkg, exist_ok=True)
        _make_tree(root, "schemas", "envelope.schema.json")
        _make_tree(root, "mfunctions", "add_numbers.m")
        self.assertEqual(
            core.resolve_data_dir("schemas", package_dir=pkg, repo_root=root),
            os.path.join(root, "schemas"))
        self.assertEqual(
            core.resolve_data_dir("mfunctions", package_dir=pkg, repo_root=root),
            os.path.join(root, "mfunctions"))

    def test_priority_package_data_beats_repo_root(self):
        """P1 包内随包数据 **优先于** P2 源码树同级目录。"""
        root = os.path.join(self._tmp, "prio")
        pkg = os.path.join(root, "matlab_cli")
        os.makedirs(pkg, exist_ok=True)
        _make_tree(pkg, "schemas", "envelope.schema.json")
        _make_tree(root, "schemas", "envelope.schema.json")
        self.assertEqual(
            core.resolve_data_dir("schemas", package_dir=pkg, repo_root=root),
            os.path.join(pkg, "schemas"))

    def test_priority_env_override_wins(self):
        """P0 环境变量覆盖优先级最高。"""
        root = os.path.join(self._tmp, "env")
        pkg = os.path.join(root, "matlab_cli")
        os.makedirs(pkg, exist_ok=True)
        _make_tree(pkg, "schemas", "envelope.schema.json")
        override = os.path.join(root, "my-schemas")
        os.makedirs(override, exist_ok=True)
        with mock.patch.dict(os.environ, {"MATLAB_CLI_SCHEMAS_DIR": override}):
            self.assertEqual(
                core.resolve_data_dir("schemas", package_dir=pkg, repo_root=root),
                override)

    def test_bogus_env_override_is_ignored(self):
        """环境变量指向不存在的目录 ⇒ 忽略该覆盖，继续往下找（不静默变 None）。"""
        root = os.path.join(self._tmp, "bogus")
        pkg = os.path.join(root, "matlab_cli")
        os.makedirs(pkg, exist_ok=True)
        _make_tree(pkg, "schemas", "envelope.schema.json")
        with mock.patch.dict(os.environ,
                             {"MATLAB_CLI_SCHEMAS_DIR": os.path.join(root, "nope")}):
            self.assertEqual(
                core.resolve_data_dir("schemas", package_dir=pkg, repo_root=root),
                os.path.join(pkg, "schemas"))

    def test_not_found_returns_none(self):
        """三层都没命中 ⇒ None（**不是**空目录路径）。"""
        root = os.path.join(self._tmp, "empty")
        pkg = os.path.join(root, "matlab_cli")
        os.makedirs(pkg, exist_ok=True)
        self.assertIsNone(
            core.resolve_data_dir("schemas", package_dir=pkg, repo_root=root))


class TestModuleConstantsPointAtRealData(unittest.TestCase):
    """模块级常量必须指向**真实存在**的随包数据（否则装完即坏）。"""

    def test_schema_dir_has_contract_files(self):
        self.assertTrue(os.path.isdir(core.SCHEMA_DIR), core.SCHEMA_DIR)
        for name in ("envelope.schema.json", "error-codes.json",
                     "type-mapping.json"):
            self.assertTrue(
                os.path.isfile(os.path.join(core.SCHEMA_DIR, name)),
                "%s 缺 %s" % (core.SCHEMA_DIR, name))

    def test_default_cap_dir_has_examples(self):
        self.assertTrue(os.path.isdir(core.DEFAULT_CAP_DIR), core.DEFAULT_CAP_DIR)
        self.assertTrue(
            os.path.isfile(os.path.join(core.DEFAULT_CAP_DIR, "add_numbers.m")))

    def test_driver_dir_has_matlab_drivers(self):
        self.assertTrue(os.path.isdir(core.DEFAULT_DRIVER_DIR),
                        core.DEFAULT_DRIVER_DIR)
        self.assertTrue(os.path.isfile(
            os.path.join(core.DEFAULT_DRIVER_DIR, "mc_run.m")))

    def test_installed_package_prefers_package_data(self):
        """在**已安装**的包里（包目录内就有 schemas/）⇒ 必须用包内那份。"""
        pkg_schemas = os.path.join(core.HERE, "schemas")
        if not os.path.isdir(pkg_schemas):
            self.skipTest("当前不是安装态（包目录内没有 schemas/），跳过")
        self.assertEqual(os.path.normcase(core.SCHEMA_DIR),
                         os.path.normcase(pkg_schemas))


@unittest.skipIf(tomllib is None, "需要 Python 3.11+ 的 tomllib")
class TestPackagingMetadata(unittest.TestCase):
    """打包声明不许被改漏（pyproject.toml 是发布的唯一事实源）。"""

    @classmethod
    def setUpClass(cls):
        with open(PYPROJECT, "rb") as f:
            cls.data = tomllib.load(f)

    def test_version_matches_package(self):
        self.assertEqual(self.data["project"]["version"], __version__)
        self.assertNotEqual(__version__, "1.0.0",
                            "版本号没跟上文档自称的 v1.6")

    def test_license_is_spdx_expression(self):
        self.assertEqual(self.data["project"]["license"], "Apache-2.0")
        self.assertNotIsInstance(self.data["project"]["license"], dict,
                                 "必须用 SPDX 表达式，不是已弃用的 {text=...}")

    def test_license_files_declared(self):
        self.assertIn("license-files", self.data["project"])

    def test_matlab_package_is_listed(self):
        """漏了 matlab_cli.matlab ⇒ 驱动 .m 不会进 wheel ⇒ run 装完即坏。"""
        self.assertIn("matlab_cli.matlab",
                      self.data["tool"]["setuptools"]["packages"])

    def test_data_dirs_are_mapped_into_the_package(self):
        pkg_dir = self.data["tool"]["setuptools"]["package-dir"]
        self.assertEqual(pkg_dir["matlab_cli.schemas"], "schemas")
        self.assertEqual(pkg_dir["matlab_cli.mfunctions"], "mfunctions")

    def test_package_data_covers_schemas_and_mfunctions(self):
        pkg_data = self.data["tool"]["setuptools"]["package-data"]
        self.assertIn("*.json", pkg_data["matlab_cli.schemas"])
        self.assertIn("*.m", pkg_data["matlab_cli.mfunctions"])
        self.assertIn("*.m", pkg_data["matlab_cli.matlab"])

    def test_documentation_url_is_not_a_placeholder(self):
        urls = self.data["project"].get("urls", {})
        for key, url in urls.items():
            self.assertNotIn("example.invalid", url,
                             "%s 还是占位 URL" % key)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""配置/脚本安全读写（Web 管理后端）。

回归背景（v2.11.0）—— 这一轮补 Web 配置管理时实测踩到的四个真实缺陷，
每个都在下面留了一条用例：

1. `yaml.YAMLError` 直接继承 `Exception`（不是 `ValueError`）。原来的
   `except (ValueError, KeyError, TypeError)` 抓不到它，于是在网页编辑器里
   写错一个缩进，用户拿到的是 HTTP 500 堆栈，而不是"第几行错了"。
2. `validate_content` 的 instance 分支写成 `errors = validate_instance(...)`，
   把上一句刚 append 的「文件名与 instance_id 一致」检查整个覆盖掉 ——
   检查代码在，但从未生效。同类问题还有"文件名不一致要不要拦"：既有部署里
   `robot-mcu-v2.yaml` 的 instance_id 就是 `inst-robot-mcu-v2`，做成硬拦截
   等于这个文件永远存不下去，所以降级为提示。
3. 校验用临时文件原先写在**配置目录**里（`.validate-<pid>-x.yaml`），而
   `_reload_config` 与 `config_paths` 都是"扫目录里所有 .yaml"，并发请求下
   会把别人正在校验的临时文件当成真实配置加载。
4. 脚本集里 `_mock.py` 这类辅助模块既读不了也改不了（白名单只有七个入口），
   而仓库自带的示例脚本集入口脚本就 `from _mock import main`。补上之后又发现
   写入分支按"文件名是不是入口"分叉走二进制写，`open(path,"wb").write(str)`
   直接 TypeError。
"""

import os
import shutil
import tempfile
import unittest
import zipfile
import io

from ota.config_api import (ConfigApiError, MAX_SET_FILES, delete_config,
                            import_script_zip, list_config_files, list_script_sets,
                            read_config, read_script_file, resolve, script_file_ok,
                            validate_content, write_config, write_script_file)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_CONFIG = os.path.join(ROOT, "config")
ENTRY = "#!/usr/bin/env python3\nprint('x')\n"


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ota_cfg_")
        self.cfg = os.path.join(self.tmp, "config")
        shutil.copytree(SRC_CONFIG, self.cfg)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def read(self, rel):
        with open(os.path.join(self.cfg, rel), "r", encoding="utf-8") as f:
            return f.read()


class TestResolve(_Base):
    def test_rejects_traversal_and_unknown_kind(self):
        for bad in ("../x", "../../etc/passwd", "a/b", "", ".."):
            with self.assertRaises(ConfigApiError):
                resolve(self.cfg, "instance", bad)
        with self.assertRaises(ConfigApiError):
            resolve(self.cfg, "bogus", "x")

    def test_extension_optional(self):
        a = resolve(self.cfg, "instance", "robot-mcu-v2")
        b = resolve(self.cfg, "instance", "robot-mcu-v2.yaml")
        self.assertEqual(a, b)

    def test_rules_filename_is_fixed(self):
        self.assertTrue(resolve(self.cfg, "rules", "").endswith("rules.schema.yaml"))
        with self.assertRaises(ConfigApiError):
            resolve(self.cfg, "rules", "other.yaml")


class TestValidateContent(_Base):
    def test_bad_yaml_reports_line_not_500(self):
        """缺陷 1：YAML 语法错误必须返回可读行号，不是抛异常。"""
        errors, _, _ = validate_content(self.cfg, "instance", "robot-mcu-v2",
                                        "::: 坏 yaml :::")
        self.assertTrue(errors)
        self.assertIn("YAML 解析失败", errors[0])
        self.assertIn("行", errors[0])

    def test_instance_name_mismatch_is_warning_not_error(self):
        """缺陷 2：命名不一致降级为提示，且不能被后续校验覆盖。"""
        content = self.read(os.path.join("instances", "robot-mcu-v2.yaml"))
        self.assertIn("inst-robot-mcu-v2", content)
        errors, ident, warns = validate_content(self.cfg, "instance",
                                               "robot-mcu-v2", content)
        self.assertEqual(errors, [])
        self.assertEqual(ident, "inst-robot-mcu-v2")
        self.assertEqual(len(warns), 1)
        self.assertIn("不一致", warns[0])

    def test_type_name_mismatch_is_error(self):
        """类型模板不行：instance 靠 types/<type_id>.yaml 找模板，必须拦。"""
        content = self.read(os.path.join("types", "mcu_firmware.yaml"))
        errors, _, _ = validate_content(self.cfg, "type", "other-name", content)
        self.assertTrue(any("不一致" in e for e in errors))

    def test_validate_leaves_no_file_in_config_dir(self):
        """缺陷 3：校验过程不得在配置目录留下临时文件。"""
        before = sorted(os.listdir(os.path.join(self.cfg, "instances")))
        validate_content(self.cfg, "instance", "robot-mcu-v2",
                         self.read(os.path.join("instances", "robot-mcu-v2.yaml")))
        after = sorted(os.listdir(os.path.join(self.cfg, "instances")))
        self.assertEqual(before, after)


class TestWriteConfig(_Base):
    def test_save_backs_up_and_audits_ident(self):
        content = self.read(os.path.join("instances", "robot-mcu-v2.yaml"))
        res = write_config(self.cfg, "instance", "robot-mcu-v2", content,
                           state_root=self.state)
        self.assertTrue(res["backup"])
        self.assertFalse(res["created"])
        self.assertTrue(os.path.isfile(os.path.join(self.state, "_config_backups",
                                                   res["backup"])))

    def test_invalid_content_does_not_touch_disk(self):
        """校验失败必须"一个字节都不改"，不能先写坏再报错。"""
        path = os.path.join(self.cfg, "instances", "robot-mcu-v2.yaml")
        before = self.read(os.path.join("instances", "robot-mcu-v2.yaml"))
        with self.assertRaises(ConfigApiError):
            write_config(self.cfg, "instance", "robot-mcu-v2", "::: 坏 :::",
                         state_root=self.state)
        with open(path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), before)

    def test_missing_file_needs_explicit_create(self):
        with self.assertRaises(ConfigApiError) as ctx:
            write_config(self.cfg, "instance", "nope", "x: 1")
        self.assertEqual(ctx.exception.code, 404)

    def test_rules_cannot_be_deleted(self):
        with self.assertRaises(ConfigApiError):
            delete_config(self.cfg, "rules", "rules", state_root=self.state)

    def test_create_script_set_does_not_leak_state_dir(self):
        """防回归：create_script_set 必须把 state_root 往下传。

        v2.11 实测踩到：没传时 `_backup_root("")` 回退成相对路径 `.ota-state`，
        也就是"相对当前工作目录"，跑一次网页端验证就在仓库根目录多出一个状态
        目录。这里断言备份落在指定状态目录，且当前工作目录没有被写入。
        """
        from ota.config_api import create_script_set
        cwd_before = set(os.listdir(os.getcwd()))
        create_script_set(self.cfg, "leakset", "1.0.0",
                          meta="script_set_id: leakset\nscript_version: 1.0.0\n"
                               "script_hash: h\nfiles: []\n",
                          state_root=self.state)
        cwd_after = set(os.listdir(os.getcwd()))
        # 全新脚本集没有旧文件可备份，所以这一步不该产生备份目录 ——
        # 也不该在当前工作目录留下任何东西
        self.assertEqual(cwd_before, cwd_after)
        self.assertFalse(os.path.isdir(os.path.join(self.cfg, "_config_backups")))
        self.assertFalse(os.path.isdir(os.path.join(self.state, "_config_backups")))
        # 再写一次同名文件，这时才有备份；它必须落在传入的 state_root
        write_script_file(self.cfg, "leakset", "1.0.0", "script.yaml",
                          "script_set_id: leakset\nscript_version: 1.0.0\n"
                          "script_hash: h2\nfiles: []\n", state_root=self.state)
        self.assertEqual(len(os.listdir(os.path.join(self.state, "_config_backups"))), 1)

    def test_delete_backs_up(self):
        content = self.read(os.path.join("instances", "robot-mcu-v2.yaml"))
        write_config(self.cfg, "instance", "todelete", content, state_root=self.state,
                     allow_create=True)
        res = delete_config(self.cfg, "instance", "todelete", state_root=self.state)
        self.assertTrue(res["backup"])
        self.assertFalse(os.path.exists(os.path.join(self.cfg, "instances",
                                                     "todelete.yaml")))


class TestScriptFiles(_Base):
    def test_helper_module_is_manageable(self):
        """缺陷 4：`_mock.py` 这类辅助模块必须可读可改。"""
        self.assertTrue(script_file_ok("_mock.py"))
        self.assertFalse(script_file_ok("../x"))
        self.assertFalse(script_file_ok("a/b"))
        info = read_script_file(self.cfg, "example-mcu", "1.0.0", "_mock.py")
        self.assertGreater(info["size"], 0)
        # 顺手改一遍，确认写入路径不再走二进制分支
        res = write_script_file(self.cfg, "example-mcu", "1.0.0", "_mock.py",
                                info["content"], state_root=self.state)
        self.assertTrue(res["backup"])

    def test_python_syntax_error_rejected(self):
        with self.assertRaises(ConfigApiError) as ctx:
            write_script_file(self.cfg, "example-mcu", "1.0.0", "precheck",
                              "#!/usr/bin/env python3\ndef f(:\n")
        self.assertIn("语法", ctx.exception.msg)

    def test_helper_py_without_shebang_is_checked(self):
        with self.assertRaises(ConfigApiError):
            write_script_file(self.cfg, "example-mcu", "1.0.0", "_x.py",
                              "def f(:\n", allow_create=True)

    def test_zip_import_reports_skipped_and_blocks_zip_slip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for e in ("precheck", "fetch_artifacts", "build_manifest", "apply_update",
                      "self_accept", "handle_failure", "handle_rollback"):
                z.writestr("pkg/" + e, ENTRY)
            z.writestr("pkg/_helper.py", "X = 1\n")
            z.writestr("pkg/script.yaml",
                       "script_set_id: zset\nscript_version: 2.0.0\n"
                       "script_hash: h\nfiles: []\n")
            z.writestr("pkg/README.txt", "无关文件")
            z.writestr("../../../evil.py", "X = 1\n")
        res = import_script_zip(self.cfg, "zset", "2.0.0", buf.getvalue())
        self.assertEqual(len(res["written"]), 9)   # 7 入口 + script.yaml + 辅助模块
        self.assertIn("README.txt", res["skipped"])
        self.assertEqual(res["missing"], [])
        self.assertEqual(res["errors"], [])
        # 只在脚本集目录里落盘，绝不越界
        self.assertFalse(os.path.exists(os.path.join(self.cfg, "evil.py")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.py")))

    def test_zip_reimport_needs_overwrite(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("precheck", ENTRY)
        import_script_zip(self.cfg, "dup", "1.0.0", buf.getvalue())
        with self.assertRaises(ConfigApiError) as ctx:
            import_script_zip(self.cfg, "dup", "1.0.0", buf.getvalue())
        self.assertEqual(ctx.exception.code, 409)

    def test_zip_without_known_files_fails(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("a.txt", "x")
        with self.assertRaises(ConfigApiError):
            import_script_zip(self.cfg, "empty", "1.0.0", buf.getvalue())

    def test_bad_zip_rejected(self):
        with self.assertRaises(ConfigApiError):
            import_script_zip(self.cfg, "bad", "1.0.0", b"not a zip")


class TestListing(_Base):
    def test_list_covers_all_kinds(self):
        kinds = {f["kind"] for f in list_config_files(self.cfg)}
        self.assertEqual(kinds, {"rules", "type", "instance", "manifest"})
        for f in list_config_files(self.cfg):
            self.assertNotIn("content", f)     # 列表不带文件内容

    def test_script_sets_report_extra_modules(self):
        sets = list_script_sets(self.cfg)
        self.assertEqual(len(sets), 1)
        s = sets[0]
        self.assertEqual((s["set_id"], s["version"]), ("example-mcu", "1.0.0"))
        self.assertTrue(s["ok"])
        self.assertEqual(len(s["entrypoints"]), 7)
        self.assertEqual([e["name"] for e in s["extra"]], ["_mock.py"])

    def test_read_config_returns_hash(self):
        info = read_config(self.cfg, "rules", "rules")
        self.assertTrue(info["hash"].startswith("sha256:"))
        self.assertIn("rule_version", info["content"])


if __name__ == "__main__":
    unittest.main()

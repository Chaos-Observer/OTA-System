# -*- coding: utf-8 -*-
"""脚本接入契约：入口启动声明校验（跨平台一致）。

回归背景（v2.10.4）：`validate_script_dir` 原先在非 Windows 上用
`os.access(X_OK)` 判断入口是否可用。Windows 上 git 的 `core.filemode` 默认
false，提交时统一记 100644，检出到 Linux 就没有可执行位 —— 于是同一份仓库
Windows 全绿、Linux 全红（CI「业务脚本接入契约」七个入口全报不可执行）。
测试用 patch 模拟 `os.name='posix'` + `X_OK=False`，在 Windows 上也能锁住两端
行为一致，不依赖跑真 Linux。
"""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from ota.script_contract import ENTRYPOINTS, validate_script_dir


def _fake_no_x(real_access):
    """模拟 Linux 上 644 文件：除 X_OK 外按真实行为。"""
    def _access(path, mode):
        if mode == os.X_OK:
            return False
        return real_access(path, mode)
    return _access


class TestEntryLaunchDeclared(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _write(self, name, content):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return p

    def _full_set(self, content):
        """写齐七个入口 + script.yaml，返回脚本目录错误列表。"""
        for e in ENTRYPOINTS:
            self._write(e, content.format(entry=e))
        self._write("script.yaml",
                    "script_set_id: s\nscript_version: 1.0.0\nscript_hash: abc\n"
                    "files: [precheck]\n")
        return validate_script_dir(self.dir)

    def test_shebang_passes_on_posix_without_exec_bit(self):
        """有 shebang、无可执行位：Linux 上必须通过（这正是 CI 失败的场景）。"""
        errs = self._full_set("#!/usr/bin/env python3\nprint('{entry}')\n")
        real = os.access
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "access", _fake_no_x(real)):
            self.assertEqual(errs, [])

    def test_shebang_passes_on_windows(self):
        """同一份内容在 Windows 上结论必须相同。"""
        errs = self._full_set("#!/usr/bin/env python3\nprint('{entry}')\n")
        self.assertEqual(errs, [])

    def test_no_shebang_no_exec_bit_rejected(self):
        """既无 shebang 又无可执行位：两端都拒绝（校验不能被削弱）。"""
        self._full_set("# 没有 shebang，只有注释\nprint('{entry}')\n")
        real = os.access
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "access", _fake_no_x(real)):
            errs = validate_script_dir(self.dir)
        self.assertEqual(len(errs), len(ENTRYPOINTS))
        self.assertTrue(all("无法确定启动方式" in e for e in errs), errs)

    def test_exec_bit_passes_on_posix(self):
        """无 shebang 但有可执行位：Linux 上视为合法启动声明。"""
        self._full_set("# 二进制或已授权脚本\n")
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "access", lambda p, m: True):
            errs = validate_script_dir(self.dir)
        self.assertEqual(errs, [])

    def test_example_script_set_both_platforms(self):
        """仓库自带的示例脚本集：两端都必须零错误。"""
        sd = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "config", "scripts", "example-mcu", "1.0.0")
        real = os.access
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "access", _fake_no_x(real)):
            self.assertEqual(validate_script_dir(sd), [])
        self.assertEqual(validate_script_dir(sd), [])


if __name__ == "__main__":
    unittest.main()

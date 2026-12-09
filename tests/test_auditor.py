# -*- coding: utf-8 -*-
"""审计链：连续、防篡改、批次摘要。"""

import json
import os
import tempfile
import unittest

from ota.auditor import AuditLog, batch_digest


class TestAuditLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wal = os.path.join(self.tmp.name, "audit.wal")
        self.log = AuditLog(self.wal)

    def tearDown(self):
        # Windows 上必须先关审计仲裁连接，否则临时目录删不掉（WinError 32）
        self.log.close()
        self.tmp.cleanup()

    def test_chain_basic(self):
        self.log.append("a", "op", payload={"v": 1})
        self.log.append("b", "op", payload={"v": 2})
        self.assertEqual(self.log.count(), 2)
        self.assertTrue(self.log.chain_valid())
        self.assertEqual(self.log.verify(), -1)
        self.assertEqual(self.log.events("a")[0].payload["v"], 1)

    def test_tamper_detected(self):
        self.log.append("a", "op", payload={"v": 1})
        with open(self.wal, encoding="utf-8") as f:
            lines = f.read().splitlines()
        d = json.loads(lines[0])
        d["payload"]["v"] = 999
        lines[0] = json.dumps(d)
        with open(self.wal, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        reopened = AuditLog(self.wal)
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.chain_valid())
        self.assertEqual(reopened.verify(), 0)

    def test_export_batch_and_digest(self):
        self.log.append("a", "op", payload={"v": 1})
        self.log.append("b", "op", payload={"v": 2})
        batch = self.log.export_batch(1)
        self.assertEqual(len(batch), 1)
        # 独立构造内容相同/不同的批次，验证摘要的确定性与区分能力
        from ota.auditor import as_dict
        e = self.log.events("b")[0]
        self.assertEqual(batch_digest(batch), batch_digest([as_dict(e)]))
        other = dict(as_dict(e), payload={"v": 999})
        self.assertNotEqual(batch_digest(batch), batch_digest([other]))

    def test_close_gates_releases_handles(self):
        """close_gates 必须真正释放仲裁连接，否则状态目录在 Windows 上删不掉。

        回归背景（v2.10.3）：`_GATES` 按 WAL 路径永久缓存仲裁器，连接在进程存活
        期间不放；验证脚本跑完删不掉工作目录，每条残留几十 MB，累积到 246 MB。
        """
        import shutil
        from ota.auditor import close_gates

        d = tempfile.mkdtemp()
        wal = os.path.join(d, "a.wal")
        log = AuditLog(wal)
        log.append("a", "op", payload={"v": 1})
        # 连接此刻应处于打开状态（刚写过，未到空闲释放窗口）
        self.assertGreaterEqual(close_gates(), 1, "应至少释放一个仲裁连接")
        # 释放后必须能删掉目录（Windows 上句柄未放会 WinError 32）
        shutil.rmtree(d, ignore_errors=False)
        self.assertFalse(os.path.exists(d))
        # 幂等：无缓存时再调不报错
        self.assertEqual(close_gates(), 0)


if __name__ == "__main__":
    unittest.main()

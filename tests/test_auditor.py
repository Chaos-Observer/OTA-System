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


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""守护循环：单步统计、审计批次上报、游标持久化、停止事件。"""

import json
import os
import tempfile
import threading
import unittest

from ota import AuditLog, Framework, Store
from ota.daemon import Daemon


class TestDaemon(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = self.tmp.name
        self.fw = Framework(2, Store(os.path.join(p, "local.db")),
                            AuditLog(os.path.join(p, "local.wal")), node_id="robot-A")
        self.up = Framework(1, Store(os.path.join(p, "upper.db")),
                            AuditLog(os.path.join(p, "upper.wal")), node_id="server")
        self.cursor = os.path.join(p, "cursor.json")
        self.d = Daemon(self.fw, self.up, interval=0.01, cursor_path=self.cursor)

    def tearDown(self):
        self.fw.store.close()
        self.up.store.close()
        self.tmp.cleanup()

    def test_step_uploads_and_cursor_persists(self):
        steps = [self.d.step() for _ in range(3)]
        self.assertEqual([s["round"] for s in steps], [1, 2, 3])
        self.assertTrue(steps[1]["audit_uploaded"])
        self.assertEqual(len(self.up.audit.events("audit_batch_uploaded")), 2)
        d2 = Daemon(self.fw, self.up, cursor_path=self.cursor)
        self.assertEqual(d2.cursor, self.d.cursor)
        self.assertEqual(json.load(open(self.cursor, encoding="utf-8"))["audit_cursor"],
                         self.d.cursor)

    def test_stop_event(self):
        stop = threading.Event()
        stop.set()
        self.d.run(stop)
        self.assertEqual(self.d.rounds, 0)


if __name__ == "__main__":
    unittest.main()

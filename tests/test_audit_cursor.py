# -*- coding: utf-8 -*-
"""审计上报游标必须跨轮转存活（v2.12.1）。

回归背景（v2.12.0 自查发现）：daemon 用 `count()` + 索引游标上报。轮转后重启，
`count()` 只剩活动段（实测 20 条事件 → count=5），旧索引越界 → 触发
`audit_cursor_reset` → 只上报活动段 5 条。**封存段里未上报的事件永久丢失**，
而且上级按 batch_hash 幂等去重，没有任何人会报警。

"审计漏了一段"比"审计报错"严重得多：报错有人修，漏了没人知道。
"""
import json
import os
import tempfile
import unittest

from ota import Framework, Store
from ota.auditor import AuditLog, close_gates
from ota.daemon import Daemon


class CursorAcrossRotation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self._fw = []

    def tearDown(self):
        for fw in self._fw:
            try:
                fw.store.close()
                fw.audit.close()
            except Exception:
                pass
        close_gates()
        self.tmp.cleanup()

    def mk(self, name, max_events=0):
        d = os.path.join(self.dir, name)
        os.makedirs(d, exist_ok=True)
        fw = Framework(1, Store(os.path.join(d, "ota.db")),
                       AuditLog(os.path.join(d, "audit.wal"), max_events=max_events),
                       node_id=name)
        self._fw.append(fw)
        return fw, d

    # ---- 核心：轮转 + 重启后不得漏报 ----
    def test_upload_covers_sealed_segments_after_restart(self):
        fw, d = self.mk("lower", max_events=6)
        for i in range(20):
            fw.append_audit("ev", "op", {"i": i})
        total = fw.audit.count()
        self.assertGreater(total, 20, "至少有一次轮转产生了接链事件")
        cursor = os.path.join(d, "cursor.json")
        fw.store.close()
        fw.audit.close()

        # 重启：新进程只装活动段（这正是旧实现丢掉封存段的地方）
        up, _ud = self.mk("upper")
        fw2 = Framework(1, Store(os.path.join(d, "ota.db")),
                        AuditLog(os.path.join(d, "audit.wal")), node_id="lower")
        self._fw.append(fw2)
        self.assertLess(fw2.audit.count(), total, "重启后视图应只含活动段")

        dm = Daemon(fw2, up, interval=0.01, cursor_path=cursor,
                    audit_batch_size=0)
        ok, msg = dm._upload_audit()
        self.assertTrue(ok, msg)

        uploaded = []
        for e in up.audit.events("audit_batch_uploaded"):
            uploaded.extend(e.payload.get("event_ids") or [])
        self.assertEqual(len(uploaded), total,
                         "上报的事件数必须等于轮转前的总事件数（含封存段）")
        self.assertEqual(uploaded[0], "E1", "必须从最早一条开始，不能只剩活动段")
        self.assertEqual(len(set(uploaded)), len(uploaded), "不得重号")
        self.assertEqual(dm.cursor, uploaded[-1], "游标推进到最后一条 event_id")

    # ---- 断点续传：不重发、不漏发 ----
    def test_cursor_resumes_without_resending(self):
        fw, d = self.mk("resume", max_events=4)
        for i in range(12):
            fw.append_audit("ev", "op", {"i": i})
        up, _ = self.mk("resume-up")
        cur = os.path.join(d, "cursor.json")
        dm = Daemon(fw, up, interval=0.01, cursor_path=cur, audit_batch_size=5)

        self.assertTrue(dm._upload_audit()[0])
        first = dm.cursor
        self.assertTrue(dm._upload_audit()[0])
        second = dm.cursor
        self.assertNotEqual(first, second, "第二批应继续推进游标")

        # 逐批检查没有重复事件跨批出现
        batches = [e.payload.get("event_ids") or []
                   for e in up.audit.events("audit_batch_uploaded")]
        self.assertGreaterEqual(len(batches), 2)
        flat = [x for b in batches for x in b]
        self.assertEqual(len(flat), len(set(flat)), "跨批次不得重复上报")
        self.assertEqual(flat[0], "E1")
        # 单调递增的全局序号
        seqs = [int(x[1:]) for x in flat]
        self.assertEqual(seqs, sorted(seqs), "上报顺序必须是事件序号升序")

    # ---- 旧格式游标：宁可重传，不可漏传 ----
    def test_legacy_integer_cursor_restarts_from_scratch(self):
        fw, d = self.mk("legacy")
        for i in range(5):
            fw.append_audit("ev", "op", {"i": i})
        cur = os.path.join(d, "cursor.json")
        with open(cur, "w", encoding="utf-8") as f:
            json.dump({"audit_cursor": 5, "saved_at": "T"}, f)   # v2.12 前的整数游标
        dm = Daemon(fw, None, cursor_path=cur)
        self.assertEqual(dm.cursor, "", "旧整数游标必须丢弃，从头重传")

    def test_cursor_file_still_human_readable(self):
        """游标文件仍是一眼能看懂的 JSON，运维排查不用解码。"""
        fw, d = self.mk("fmt")
        fw.append_audit("ev", "op", {})
        cur = os.path.join(d, "cursor.json")
        up, _ = self.mk("fmt-up")
        dm = Daemon(fw, up, interval=0.01, cursor_path=cur)
        dm._upload_audit()
        with open(cur, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["audit_cursor"], dm.cursor)
        self.assertIsInstance(data["audit_cursor"], str)

    # ---- 游标指向的事件已不存在（归档移走）：从头，不静默留空档 ----
    def test_unknown_cursor_falls_back_to_full_export(self):
        fw, d = self.mk("gone", max_events=4)
        for i in range(10):
            fw.append_audit("ev", "op", {"i": i})
        events, cur, found = fw.audit.export_after("E99999")
        self.assertFalse(found, "不存在的游标必须被识别出来（供调用方留痕）")
        self.assertGreater(len(events), 0, "游标找不到时必须从头导出")
        self.assertEqual(events[0]["event_id"], "E1")
        self.assertEqual(cur, events[-1]["event_id"])

    # ---- 游标失效必须留痕（不能默默重传）----
    def test_missed_cursor_is_audited_not_silent(self):
        fw, d = self.mk("miss")
        up, _ = self.mk("miss-up")
        for i in range(4):
            fw.append_audit("ev", "op", {"i": i})
        dm = Daemon(fw, up, interval=0.01,
                    cursor_path=os.path.join(d, "cursor.json"))
        dm.cursor = "E999999"
        ok, msg = dm._upload_audit()
        self.assertTrue(ok, msg)
        self.assertNotEqual(dm.cursor, "E999999", "游标必须自愈")
        resets = fw.audit.events("audit_cursor_reset")
        self.assertEqual(len(resets), 1, "游标失效必须写审计，不能无声重传")
        self.assertEqual(resets[0].payload.get("cursor"), "E999999")

    # ---- 迁移漏拷封存段：要指出少拷了文件，而不是笼统说"哈希断裂" ----
    def test_missing_sealed_segments_gives_clear_reason(self):
        import shutil as _sh
        from ota.auditor import verify_segments

        fw, d = self.mk("mig", max_events=4)
        for i in range(12):
            fw.append_audit("ev", "op", {"i": i})
        wal = fw.audit.wal_path
        dst = os.path.join(self.dir, "mig-copy")
        os.makedirs(dst, exist_ok=True)
        _sh.copy2(wal, os.path.join(dst, "audit.wal"))   # 只拷活动段
        r = verify_segments(os.path.join(dst, "audit.wal"))
        self.assertFalse(r["ok"])
        self.assertIn("缺少前序封存段", r["reason"])

    # ---- 导出范围：默认跨段，且不得重复 ----
    def test_batch_after_includes_all_segments_without_duplicates(self):
        """同进程内轮转不清理内存视图，"封存段 + 视图"会重叠，导出必须去重。

        实测过的错法：读封存段 16 条 + 视图 18 条 -> 34 条，其中 16 条重复。
        重复上报会让上级的 batch_digest 每次不同，幂等去重形同失效。
        """
        from ota.auditor import verify_segments

        fw, d = self.mk("scope", max_events=4)
        for i in range(14):
            fw.append_audit("ev", "op", {"i": i})
        on_disk = verify_segments(fw.audit.wal_path)["events"]

        batch = fw.export_audit_batch_after("")
        ids = [e["event_id"] for e in batch["events"]]
        self.assertEqual(len(ids), on_disk, "跨段导出必须覆盖全部事件")
        self.assertEqual(len(ids), len(set(ids)), "导出不得有重复事件")
        self.assertEqual(ids[0], "E1")
        self.assertEqual([int(x[1:]) for x in ids], sorted(int(x[1:]) for x in ids),
                         "导出顺序必须是事件序号升序")


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""审计 WAL 分段轮转（v2.12）。

回归背景：`audit.wal` 是单文件追加，默认参数下实测 5.4 MB/天、1.91 GB/年，
既不能归档也不能删。加轮转最容易犯的错不是"切不开文件"，而是**切完链断了却
看不出来** —— 每个文件单独校验都是完美的。这组用例就盯这一点：

  - 跨文件接链是否连续（直接读文件断言 prev_hash，不信 API 的自述）
  - 重启后事件序号会不会重号（E1 又从 E1 开始）
  - 落后的进程/进程组能否发现"别人轮转了"，而不是把新文件当成被截断
  - 轮转在"改名完成、新段未建"之间被打断，能否恢复
  - 段落被删、被封存段篡改，能否被发现
  - 默认（不传阈值）行为是否与 v2.11 完全一致
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from ota.auditor import (AuditLog, _last_event, close_gates,
                         list_segments, segment_path, verify_segments)


class RotationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.wal = os.path.join(self.dir, "audit.wal")
        self._logs = []

    def tearDown(self):
        for lg in self._logs:
            try:
                lg.close()
            except Exception:
                pass
        close_gates()          # 不关仲裁连接，Windows 上临时目录删不掉
        self.tmp.cleanup()

    # ---- 工具 ----
    def log(self, **kw):
        lg = AuditLog(self.wal, **kw)
        self._logs.append(lg)
        return lg

    def lines_of(self, path):
        with open(path, "rb") as f:
            return [json.loads(x) for x in f.read().split(b"\n") if x.strip()]

    def sealed(self):
        return list_segments(self.wal)

    # ---- 1. 默认行为不变 ----
    def test_default_off_keeps_single_file(self):
        """不传阈值时必须与 v2.11 完全一致：只有一个文件，ID 从 E1 连续。"""
        lg = self.log()
        for i in range(30):
            lg.append("ev", "op", payload={"i": i})
        self.assertEqual(self.sealed(), [])
        self.assertEqual(sorted(os.listdir(self.dir)), ["audit.wal"])
        self.assertEqual([e.event_id for e in lg.events()],
                         ["E%d" % i for i in range(1, 31)])
        self.assertTrue(lg.chain_valid())
        self.assertEqual(lg.rotations, 0)

    # ---- 2. 接链：新段首条指向上段末条 ----
    def test_segment_boundary_is_linked_by_prev_hash(self):
        """跨文件接链要能直接从文件里读出来，而不是靠进程内存自述。"""
        lg = self.log(max_events=5)
        for i in range(20):
            lg.append("ev", "op", payload={"i": i})
        segs = self.sealed()
        self.assertGreaterEqual(len(segs), 2)
        self.assertEqual([n for n, _ in segs], list(range(1, len(segs) + 1)))
        for idx, (_n, path) in enumerate(segs[:-1]):
            cur = self.lines_of(path)
            nxt = self.lines_of(segs[idx + 1][1])
            self.assertEqual(nxt[0]["event_type"], "audit_segment_start")
            self.assertEqual(nxt[0]["prev_hash"], cur[-1]["hash"],
                             "第 %d 段首条必须接第 %d 段末条" % (idx + 2, idx + 1))
        va = verify_segments(self.wal)
        self.assertTrue(va["ok"], va)
        self.assertGreater(va["events"], 20)

    def test_event_ids_unique_and_monotonic_across_segments(self):
        """轮转不能重号：event_id 用全局序号，不能用"内存里第几条"。"""
        lg = self.log(max_events=4)
        for i in range(25):
            lg.append("ev", "op", payload={"i": i})
        ids = [e.event_id for e in lg.events()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual([int(x[1:]) for x in ids], list(range(1, len(ids) + 1)))

    # ---- 3. 重启 ----
    def test_restart_continues_seq_and_chain(self):
        """重启后内存只装活动段，序号要接着封存段走，链要从封存段末条起算。

        旧实现 `event_id = len(_events) + 1` 在这里会从 E1 重新编号 —— 同一状态
        目录里出现重号事件，级联去重与人工追溯都会错。
        """
        lg = self.log(max_events=5)
        for i in range(17):
            lg.append("ev", "op", payload={"i": i})
        last_id = lg.events()[-1].event_id
        lg.close()

        again = self.log(max_events=5)
        self.assertEqual(again.events()[0].event_type, "audit_segment_start")
        self.assertTrue(again.chain_valid(), "重启后视图内链必须有效")
        again.append("ev", "op", payload={"i": 999})
        new_id = again.events()[-1].event_id
        self.assertGreater(int(new_id[1:]), int(last_id[1:]),
                           "重启后新事件序号必须大于轮转前的最大序号")
        va = verify_segments(self.wal)
        self.assertTrue(va["ok"], va)

    # ---- 4. 落后的一方如何发现轮转 ----
    def test_stale_writer_adopts_rotation_instead_of_truncation(self):
        """别的实例轮转了，落后的实例必须接上新段，而不是当成"文件被截断"。

        判据是段序号而不是文件大小：只看"变小了"区分不出轮转和截断，后者会把
        链退回 GENESIS，接出来的链每段自己看都正常。
        """
        slow = self.log()                    # 不轮转，代表"落后的写入方"
        fast = self.log(max_events=3)        # 负责触发轮转
        for i in range(3):
            slow.append("a", "A", payload={"i": i})
        fast.append("b", "B")                # 这里发生轮转
        self.assertEqual(fast.rotations, 1)

        slow.append("a2", "A")
        self.assertTrue(slow.chain_valid(), "落后实例接上新段后链必须仍然有效")
        self.assertFalse(slow._truncated, "轮转不能被误判为截断")
        va = verify_segments(self.wal)
        self.assertTrue(va["ok"], va)

    def test_seq_never_goes_backwards_across_rotation(self):
        """事件序号跨段单调 —— 这是"接链接对地方"的硬指标。

        回归背景（v2.12.8 实测抓到的证据）：6 进程 × 30 条、max_events=2 的极限
        轮转压测下，链条会从中间断开，断点特征是 **event_id 从 E298 跳回 E3**。
        成因是 `_last_seq` 有若干处 `if seq: self._last_seq = seq` 的赋值，只要
        某次从落后视图里读到一条旧事件，序号就回退；接下来的接链事件写成 E3，
        prev_hash 也指向早已不在段尾的事件。每段自己看都连续，所以极难发现。

        这里把最小复现固化成断言：落后方轮转后写的事件，序号必须大于历史最大。
        """
        slow = self.log()
        fast = self.log(max_events=3)
        for i in range(3):
            slow.append("a", "A", payload={"i": i})
        fast.append("b", "B")                # 触发轮转，fast 写接链 + 本事件
        before = 0
        for _n, path in list_segments(self.wal):
            e = _last_event(path)
            if e is not None:
                before = max(before, int(e.event_id[1:]))
        slow.append("a2", "A")
        after = int(slow.events()[-1].event_id[1:])
        self.assertGreater(after, before,
                           "落后实例写出的事件序号必须大于所有已封存事件的序号")
        va = verify_segments(self.wal)
        self.assertTrue(va["ok"], va)
        ids = [e.event_id for e in self.log().events()]
        self.assertEqual(len(ids), len(set(ids)), "事件 ID 不得重号")

    def test_every_segment_links_to_disk_tail(self):
        """每一段的接链哈希都必须等于**上一段文件里的末条 hash**。

        直接读文件断言，不信任何 API 自述。这条覆盖的是"接链基准取自哪里"：
        取内存视图时，只要视图比段实际内容落后一条，新段首条就指向一条早不在
        段尾的事件 —— 链在文件边界断掉，而两段各自看都连续，属于最难排查的
        损坏形态（v2.12.8 实测：6 进程压测下 7/10 复现，断点特征是 E298→E3）。
        """
        lg = self.log(max_events=3)
        for i in range(10):
            lg.append("ev", "op", payload={"i": i})
        seals = list_segments(self.wal)
        self.assertGreaterEqual(len(seals), 3, "这条用例要求至少切出 3 段")
        prev_tail = None
        for n, path in seals:
            evs = list(self._read(path))
            self.assertTrue(evs, "段 %d 不应为空" % n)
            head = evs[0]
            if prev_tail is not None:
                self.assertEqual(head["prev_hash"], prev_tail,
                                 "段 %d 的首条必须指向段 %d 的末条 hash"
                                 % (n, n - 1))
            self.assertIn(head["event_type"], ("audit_segment_start", "ev"),
                          "每段首条要么是接链事件，要么是首个业务事件")
            # 段尾也用裸行判定，但额外与 `_last_event`（从尾部反读的那个实现）
            # 对一次：两者不一致说明反读窗口的实现有偏差，接链时就会取错基准。
            tail = evs[-1]
            rev = _last_event(path)
            self.assertIsNotNone(rev, "段 %d 的末条必须能被反读出来" % n)
            self.assertEqual(rev.hash, tail["hash"],
                             "段 %d 的反读末条与全量扫描末条不一致" % n)
            prev_tail = tail["hash"]
        va = verify_segments(self.wal)
        self.assertTrue(va["ok"], va)

    @staticmethod
    def _read(path):
        """逐行读段文件，产出**裸 dict**（json.loads 的结果）。

        刻意不转成 AuditEvent：这条用例要验证的就是"落盘字节里写了什么"，
        走 `_event_from` 会把被测对象（解析层）也拉进断言链路，解析层的偏差
        反而被掩盖。字段名以 `AuditEvent.to_dict()` 为准。
        """
        with open(path, "rb") as f:
            for raw in f.read().split(b"\n"):
                line = raw.strip()
                if line:
                    yield json.loads(line.decode("utf-8"))

    def test_readonly_load_repairs_interrupted_rotation(self):
        """改名完成、新段未建时被打断：只读进程也必须看到正确的视图。

        不修就返回"0 条事件 + 链有效" —— 比报错更误导：界面会显示审计是空的。
        """
        lg = self.log()
        for i in range(4):
            lg.append("x", "op")
        lg.close()
        os.replace(self.wal, segment_path(self.wal, 1))   # 模拟崩溃现场
        self.assertFalse(os.path.exists(self.wal))

        reader = self.log()                  # 只读，不 append
        self.assertEqual(reader.count(), 1)
        self.assertEqual(reader.events()[0].event_type, "audit_segment_start")
        self.assertTrue(reader.chain_valid())
        va = verify_segments(self.wal)
        self.assertTrue(va["ok"], va)
        self.assertEqual(va["events"], 5, "4 条原事件 + 1 条接链事件")

    # ---- 5. 截断 vs 轮转 ----
    def test_truncation_without_segments_is_reported(self):
        """没有封存段时文件变小只能是截断：要报假，不能静默从头起链。"""
        lg = self.log()
        for i in range(5):
            lg.append("z", "op")
        with open(self.wal, "rb") as f:
            lines = f.read().split(b"\n")
        with open(self.wal, "wb") as f:
            f.write(b"\n".join(lines[:2]) + b"\n")
        lg.refresh()
        self.assertTrue(lg._truncated)
        self.assertFalse(lg.chain_valid())

    def test_shrink_with_segments_is_not_truncation(self):
        """有封存段的"变小"是轮转，不能标记截断（否则链有效永远为假）。"""
        lg = self.log(max_events=3)
        for i in range(10):
            lg.append("z", "op")
        self.assertFalse(lg._truncated)
        self.assertTrue(lg.chain_valid())

    # ---- 6. 损坏与缺段 ----
    def test_tamper_in_sealed_segment_is_located(self):
        """改封存段中间的负载，全链校验必须失败并给出全局下标。"""
        lg = self.log(max_events=4)
        for i in range(12):
            lg.append("ev", "op", payload={"i": i})
        lg.close()
        segs = self.sealed()
        path = segs[0][1]
        lines = self.lines_of(path)
        lines[-1]["payload"]["i"] = 999           # 改内容不改 hash
        with open(path, "w", encoding="utf-8") as f:
            for d in lines:
                f.write(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n")
        va = verify_segments(self.wal)
        self.assertFalse(va["ok"])
        self.assertEqual(va["file"], os.path.basename(path))
        self.assertEqual(va["first_bad"], len(lines) - 1)

    def test_missing_segment_number_is_detected(self):
        """段落被删：编号缺口必须被报出来，不能因为"剩下的都能连"就算通过。"""
        lg = self.log(max_events=3)
        for i in range(12):
            lg.append("v", "op")
        lg.close()
        segs = self.sealed()
        self.assertGreaterEqual(len(segs), 2)
        os.remove(segs[0][1])
        va = verify_segments(self.wal)
        self.assertFalse(va["ok"])
        self.assertIn("不连续", va["reason"])

    # ---- 7. 触发条件 ----
    def test_byte_threshold_triggers_rotation(self):
        lg = self.log(max_bytes=2048)
        for i in range(40):
            lg.append("ev", "op", payload={"pad": "x" * 200})
        segs = self.sealed()
        self.assertGreaterEqual(len(segs), 2)
        for _n, path in segs:
            self.assertGreaterEqual(os.path.getsize(path), 2048,
                                    "封存段都是达到阈值才封存的")
        self.assertTrue(verify_segments(self.wal)["ok"])

    def test_empty_active_file_is_not_sealed(self):
        """空活动段不该封成一个空文件：会产生无意义的段，还让"段数"骗人。"""
        lg = self.log()
        self.assertFalse(lg.rotate_now(), "空文件不应轮转")
        self.assertEqual(self.sealed(), [])

    def test_rotate_refused_when_active_is_unparsable(self):
        """活动段整体不可解析时不许封存：否则链会断在文件边界上且看不出来。"""
        lg = self.log()
        for i in range(3):
            lg.append("ok", "op")
        with open(self.wal, "wb") as f:
            f.write(b"{ not json\n{ also not json\n")
        lg2 = self.log()                    # 重新加载：corrupted 非空、_events 为空
        self.assertEqual(lg2.count(), 0)
        self.assertTrue(lg2.corrupted)
        self.assertFalse(lg2.rotate_now(), "不可解析时不得轮转")
        self.assertEqual(self.sealed(), [], "不得产生封存段")
        self.assertFalse(lg2.chain_valid(), "视图必须报不健康")

    def test_manual_rotate_then_verify(self):
        lg = self.log()
        for i in range(6):
            lg.append("m", "op")
        self.assertTrue(lg.rotate_now())
        self.assertEqual(len(self.sealed()), 1)
        stats = lg.rotation_stats()
        self.assertEqual(stats["segments"], 2, "口径含活动段")
        self.assertEqual(stats["active_events"], 1, "活动段里只有接链事件")
        self.assertEqual(verify_segments(self.wal)["segments"], 2)
        self.assertTrue(lg.verify_all()["ok"])

    # ---- 8. 真·多进程 ----
    def test_multiprocess_rotation_stays_consistent(self):
        """4 进程并发写 + 小阈值轮转：不丢、不重、跨段链连续。

        轮转全部发生在仲裁临界区内，这段是唯一验证"跨进程同时想轮转"的地方。
        """
        code = (
            "import sys\n"
            "from ota.auditor import AuditLog\n"
            "lg = AuditLog(sys.argv[1], max_events=8)\n"
            "for i in range(20):\n"
            "    lg.append('mp', sys.argv[2], payload={'i': i})\n"
            "lg.close()\n"
        )
        procs = [subprocess.Popen([sys.executable, "-c", code, self.wal, "P%d" % k],
                                  cwd=os.getcwd(),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for k in range(4)]
        for p in procs:
            _out, err = p.communicate(timeout=180)
            self.assertEqual(p.returncode, 0, err.decode("utf-8", "replace")[:800])

        va = verify_segments(self.wal)
        self.assertTrue(va["ok"], va)
        lg = self.log()
        ids = [e.event_id for e in lg.events()]
        self.assertEqual(len(ids), len(set(ids)), "事件 ID 不得重号")
        self.assertEqual(va["events"], 80 + va["segments"] - 1,
                         "总记录数 = 80 条业务事件 + 每个后续段一条接链事件")
        self.assertGreaterEqual(va["segments"], 2)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""引擎核心不变量：锁、终态、幂等、灰度、超时、指针。"""

import io
import os
import tempfile
import unittest

from ota import (AuditLog, Framework, Rollout, RunStatus, ScriptResult, Store,
                 TaskState)
from ota.rules import load_archive, load_instance

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = 1000.0
        self.fw = Framework(1, Store(os.path.join(self.tmp.name, "ota.db")),
                            AuditLog(os.path.join(self.tmp.name, "audit.wal")),
                            clock=lambda: self.t)
        self.inst = load_instance(os.path.join(ROOT, "config", "instances",
                                               "robot-mcu-v2.yaml"))
        self.fw.register_instance(self.inst)
        self.fw.publish_archive(load_archive(
            os.path.join(ROOT, "config", "manifests", "mcu-1.0.0.json")))
        self.fw.publish_archive(load_archive(
            os.path.join(ROOT, "config", "manifests", "mcu-2.0.0.json")))
        self.n = 0

    def tearDown(self):
        self.fw.close()   # Windows 上必须先关 SQLite 连接才能删临时目录
        self.tmp.cleanup()

    def result(self, tid, status="SUCCESS", version="2.0.0", passed=True, ts=None):
        self.n += 1
        return ScriptResult(task_id=tid, status=status, current_version=version,
                            self_accept_result={"passed": passed},
                            timestamp=ts or "2026-11-27T10:%02d:%02d" % divmod(self.n, 60),
                            nonce="n%d" % self.n)

    def finish_all(self, run):
        for tid in list(self.fw.dispatchable(run.run_id)):
            self.fw.precheck(run.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
            self.fw.handle_result(run.run_id, self.result(tid))

    def test_success_advances_pointer_and_unlocks(self):
        run = self.fw.create_run(self.inst.instance_id, "ops", "2.0.0")
        self.finish_all(run)
        r = self.fw.get_run(run.run_id)
        self.assertEqual(r.status, RunStatus.SUCCESS)
        self.assertTrue(r.closed)
        self.assertEqual(self.fw.store.load_instance(self.inst.instance_id)
                         .target_version_ptr.version, "2.0.0")
        self.assertIsNone(self.fw.store.load_instance(self.inst.instance_id).locked_by)

    def test_terminal_rejects_late_result(self):
        run = self.fw.create_run(self.inst.instance_id, "ops", "2.0.0")
        tid = self.fw.dispatchable(run.run_id)[0]
        self.fw.precheck(run.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
        self.fw.handle_result(run.run_id, self.result(tid))
        ok, _ = self.fw.handle_result(run.run_id, self.result(tid, "FAILED"))
        self.assertFalse(ok)
        self.assertEqual(self.fw.get_run(run.run_id).tasks[0].state, TaskState.SUCCESS)

    def test_precheck_reject_is_terminal(self):
        run = self.fw.create_run(self.inst.instance_id, "ops", "2.0.0")
        tid = self.fw.dispatchable(run.run_id)[0]
        self.assertFalse(self.fw.precheck(run.run_id, tid, "bad", ["robot-mcu-v2"]))
        self.assertEqual(self.fw.get_run(run.run_id).tasks[0].state, TaskState.REJECTED)

    def test_downgrade_requires_policy(self):
        run = self.fw.create_run(self.inst.instance_id, "ops", "2.0.0")
        self.finish_all(run)
        with self.assertRaises(ValueError):
            self.fw.create_run(self.inst.instance_id, "ops", "1.0.0")

    def test_timeout_retry_then_wait(self):
        inst = self.inst
        inst.device_selector.member_snapshot = ["DEV-001"]
        inst.strategy.timeout_sec = 10
        inst.strategy.retry_count = 1
        self.fw.store.save_instance(inst)
        run = self.fw.create_run(inst.instance_id, "ops", "2.0.0")
        tid = self.fw.dispatchable(run.run_id)[0]
        self.fw.precheck(run.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
        self.t += 11
        self.assertEqual(self.fw.tick(), [tid])
        self.t += 11
        self.fw.tick()
        self.assertEqual(self.fw.get_run(run.run_id).tasks[0].state, TaskState.WAIT_CONFIRM)

    def test_wave_abort(self):
        inst = self.inst
        inst.device_selector.member_snapshot = ["D1", "D2", "D3", "D4"]
        self.fw.store.save_instance(inst)
        run = self.fw.create_run(inst.instance_id, "ops", "2.0.0",
                                 rollout=Rollout(mode="staged", batch_size=2,
                                                 abort_threshold=0.1))
        self.assertEqual(len(self.fw.dispatchable(run.run_id)), 2)
        for tid in self.fw.dispatchable(run.run_id):
            self.fw.precheck(run.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
            self.fw.handle_result(run.run_id, self.result(tid, "FAILED"))
        r = self.fw.get_run(run.run_id)
        self.assertEqual(r.status, RunStatus.ABORTED)
        self.assertEqual(r.summary["cancelled"], 2)


class TestRollbackMode(unittest.TestCase):
    """`Strategy.rollback_mode` 必须真的生效。

    缺陷背景（v2.12.7 盘点发现）
    ---------------------------
    这个字段从 v1.1 就在 models.py 里、在实例 yaml 里、在界面的「回退模式」下拉里
    （manual_confirm / auto），**但全仓没有任何代码读它** —— 用户选 auto，
    什么都不会发生，出事时照样得人守着点。它与 v2.12.6 修的 settings
    「写进去没人读」同形，但失效的是一条安全策略，所以单独一组盯住。

    这一组的默认前提是 manual_confirm（仓库自带的实例配置就是），也就是
    **新逻辑对默认配置零影响** —— 所以这里两个方向都要测。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = 1000.0
        self.fw = Framework(1, Store(os.path.join(self.tmp.name, "ota.db")),
                            AuditLog(os.path.join(self.tmp.name, "audit.wal")),
                            clock=lambda: self.t)
        self.inst = load_instance(os.path.join(ROOT, "config", "instances",
                                               "robot-mcu-v2.yaml"))
        self.inst.device_selector.member_snapshot = ["D1", "D2"]
        self.fw.register_instance(self.inst)
        self.fw.publish_archive(load_archive(
            os.path.join(ROOT, "config", "manifests", "mcu-1.0.0.json")))
        self.fw.publish_archive(load_archive(
            os.path.join(ROOT, "config", "manifests", "mcu-2.0.0.json")))
        self.n = 0

    def tearDown(self):
        self.fw.close()
        self.tmp.cleanup()

    def result(self, tid, status="SUCCESS", version="2.0.0", passed=True):
        self.n += 1
        return ScriptResult(task_id=tid, status=status, current_version=version,
                            self_accept_result={"passed": passed},
                            timestamp="2026-11-27T11:%02d:%02d" % divmod(self.n, 60),
                            nonce="r%d" % self.n)

    def _degrade(self, mode):
        """跑一张"一成功一失败"的单，返回关闭后的原单。结局是 DEGRADED。"""
        self.inst.strategy.rollback_mode = mode
        self.fw.store.save_instance(self.inst)
        run = self.fw.create_run(self.inst.instance_id, "ops", "2.0.0")
        tids = self.fw.dispatchable(run.run_id)
        self.assertEqual(len(tids), 2)
        self.fw.precheck(run.run_id, tids[0], "robot-mcu-v2", ["robot-mcu-v2"])
        self.fw.handle_result(run.run_id, self.result(tids[0], "SUCCESS"))
        self.fw.precheck(run.run_id, tids[1], "robot-mcu-v2", ["robot-mcu-v2"])
        self.fw.handle_result(run.run_id, self.result(tids[1], "FAILED"))
        return self.fw.get_run(run.run_id)

    def _rollback_runs(self):
        return [r for r in self.fw.store.list_runs() if r.kind == "rollback"]

    def test_manual_confirm_does_not_rollback(self):
        """默认值必须保持原行为：不自动建单，等人点。"""
        run = self._degrade("manual_confirm")
        self.assertEqual(run.status, RunStatus.DEGRADED)
        self.assertTrue(run.closed)
        self.assertEqual(self._rollback_runs(), [],
                         "manual_confirm 下不该自动回退")

    def test_auto_creates_rollback_run(self):
        """auto：DEGRADED 关闭后自动建回退单，目标是被退单的 from_version。"""
        run = self._degrade("auto")
        self.assertEqual(run.status, RunStatus.DEGRADED)
        rb = self._rollback_runs()
        self.assertEqual(len(rb), 1, "auto 下应自动建一张回退单")
        self.assertEqual(rb[0].rollback_of, run.run_id)
        self.assertEqual(rb[0].target_version, run.from_version)
        self.assertEqual(rb[0].from_version, run.target_version)
        self.assertEqual(rb[0].kind, "rollback")

    def test_auto_is_idempotent(self):
        """同一张单只自动回退一次 —— 多进程可能同时关闭同一单。"""
        run = self._degrade("auto")
        self.assertEqual(len(self._rollback_runs()), 1)
        # 再触发一次关闭流程（_after_change 可能被重复调用）
        self.fw._after_change(self.fw.get_run(run.run_id))
        self.assertEqual(len(self._rollback_runs()), 1, "重复关闭不该建出第二张回退单")

    def test_aborted_does_not_auto_rollback(self):
        """ABORTED 不自动回退：中止的语义是"停下来"，不是"退回去"。"""
        self.inst.strategy.rollback_mode = "auto"
        self.inst.strategy.abort_threshold = 0.1
        self.inst.device_selector.member_snapshot = ["D1", "D2", "D3", "D4"]
        self.fw.store.save_instance(self.inst)
        run = self.fw.create_run(self.inst.instance_id, "ops", "2.0.0",
                                 rollout=Rollout(mode="staged", batch_size=2,
                                                 abort_threshold=0.1))
        for tid in self.fw.dispatchable(run.run_id):
            self.fw.precheck(run.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
            self.fw.handle_result(run.run_id, self.run_result_failed(tid))
        r = self.fw.get_run(run.run_id)
        self.assertEqual(r.status, RunStatus.ABORTED)
        self.assertEqual(self._rollback_runs(), [],
                         "ABORTED 下不该自动回退（人工中止常意味着别再动它）")

    def run_result_failed(self, tid):
        self.n += 1
        return ScriptResult(task_id=tid, status="FAILED", current_version="1.0.0",
                            timestamp="2026-11-27T12:%02d:%02d" % divmod(self.n, 60),
                            nonce="f%d" % self.n)

    def test_rollback_run_failure_does_not_recurse(self):
        """回退单自己失败时不再回退，否则无限递归。"""
        run = self._degrade("auto")
        rb = self._rollback_runs()[0]
        # 让回退单也全部失败并关闭
        for tid in self.fw.dispatchable(rb.run_id):
            self.fw.precheck(rb.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
            self.fw.handle_result(rb.run_id, self.run_result_failed(tid))
        r2 = self.fw.get_run(rb.run_id)
        self.assertEqual(r2.status, RunStatus.DEGRADED)
        self.assertEqual(len(self._rollback_runs()), 1,
                         "回退单失败不该再建第二层回退单")

    def test_no_from_version_means_no_rollback(self):
        """from_version 与 target_version 相同（同版本重刷）时无可退版本。"""
        self.inst.strategy.rollback_mode = "auto"
        self.fw.store.save_instance(self.inst)
        # 实例指针本来就在 1.0.0，建一张"升到 1.0.0"的单就是同版本重刷。
        run = self.fw.create_run(self.inst.instance_id, "ops", "1.0.0")
        tids = self.fw.dispatchable(run.run_id)
        self.fw.precheck(run.run_id, tids[0], "robot-mcu-v2", ["robot-mcu-v2"])
        self.fw.handle_result(run.run_id, self.result(tids[0], "FAILED"))
        self.fw.precheck(run.run_id, tids[1], "robot-mcu-v2", ["robot-mcu-v2"])
        self.fw.handle_result(run.run_id, self.result(tids[1], "FAILED"))
        r = self.fw.get_run(run.run_id)
        self.assertEqual(r.status, RunStatus.DEGRADED)
        self.assertEqual(self._rollback_runs(), [], "同版本重刷不该产生回退单")

    def test_every_strategy_field_is_read_somewhere(self):
        """策略字段必须有读取点 —— 与 settings 的 applied 断言同一精神。

        `rollback_mode` 就是靠这条才被抓出来的：它声明了却没人读，界面上还能选。
        """
        import re as _re
        body = ""
        for name in ("engine.py", "executor.py", "rules.py", "scripts.py",
                     "notifier.py", "web.py"):
            path = os.path.join(ROOT, "ota", name)
            if os.path.exists(path):
                with io.open(path, encoding="utf-8") as f:
                    body += f.read() + "\n"
        with io.open(os.path.join(ROOT, "ota", "models.py"), encoding="utf-8") as f:
            models = f.read()
        fields = [ln.split(":")[0].strip()
                  for ln in models.split("class Strategy:")[1]
                  .split("class ", 1)[0].splitlines()
                  if ":" in ln and not ln.strip().startswith("#")
                  and not ln.strip().startswith('"""')]
        missing = [f for f in fields
                   if f and not _re.search(r"\.%s\b" % _re.escape(f), body)]
        self.assertEqual(missing, [],
                         "这些策略字段没有任何代码读它，界面上却能配：%s" % missing)


if __name__ == "__main__":
    unittest.main()

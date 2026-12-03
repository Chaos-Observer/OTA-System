# -*- coding: utf-8 -*-
"""引擎核心不变量：锁、终态、幂等、灰度、超时、指针。"""

import os
import shutil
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
        self.fw.store.close()   # Windows 上必须先关 SQLite 连接才能删临时目录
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


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""扩展模拟场景 - 验证组合故障、审批门禁、规模波次、多次回退与时间戳异常。"""

import hashlib
from typing import List

from ota import Rollout, RunStatus, TaskState

from .device import DeviceBehavior
from .scenario import SimScenario


def devs(n: int, prefix: str = "D", **kw) -> List[DeviceBehavior]:
    return [DeviceBehavior(device_id="%s%03d" % (prefix, i), **kw)
            for i in range(1, n + 1)]


def scenario_approval():
    """审批门禁：PENDING 不调度；批准后才执行；拒绝即解锁。"""
    sc = SimScenario("approval", timeout_sec=0)
    sc.setup_instance(devs(1))
    inst = sc.fw.store.list_instances()[0]
    inst.strategy.require_approval = True
    inst.strategy.approval_level = 2
    sc.fw.store.save_instance(inst)
    run = sc.fw.create_run(inst.instance_id, "ops", "2.0.0")
    sc.run_until(10)
    r = sc.fw.get_run(run.run_id)
    ids0 = [t.task_id for t in r.tasks]
    return {
        "pending_state": r.approval_state,
        "dispatch_before": sc.fw.dispatchable(run.run_id),
        "tasks_before": [t.state.value for t in r.tasks],
        "run_id": run.run_id,
        "need_level": r.approval_level,
        "ids": ids0,
    }


def scenario_combo_fault():
    """组合故障：一台掉线超时、一台自验收失败、一台型号不符、一台正常。"""
    sc = SimScenario("combo", timeout_sec=4)
    bs = [
        DeviceBehavior(device_id="OFFLINE", offline_until=30.0, stage_delay=1.0),
        DeviceBehavior(device_id="ACCEPT_FAIL", accept_fail=True),
        DeviceBehavior(device_id="WRONG_HW", precheck_reject=True),
        DeviceBehavior(device_id="GOOD"),
    ]
    sc.start_run("2.0.0", bs)
    sc.start_daemons(1, interval=2.0)
    sc.run_until(50)
    r = sc.closed_run()
    return {
        "status": r.status.value, "closed": r.closed,
        "states": {t.device_id: t.state.value for t in r.tasks},
        "errors": {t.device_id: t.error_code for t in r.tasks},
        "summary": r.summary,
        "timeouts": sc.boundary.count("DEVICE_OFFLINE"),
    }


def scenario_scale(n: int = 120, batch: int = 15):
    """规模波次：120 台分 8 批，验证波次推进与并发上限。"""
    sc = SimScenario("scale")
    sc.setup_instance(devs(n))
    inst = sc.fw.store.list_instances()[0]
    inst.strategy.concurrency = batch
    sc.fw.store.save_instance(inst)
    bs = devs(n)
    sc.start_run("2.0.0", bs, rollout=Rollout(mode="staged", batch_size=batch,
                                              abort_threshold=0.2))
    sc.run_until(400)
    r = sc.closed_run()
    return {
        "total": len(r.tasks), "status": r.status.value, "closed": r.closed,
        "waves": r.summary["waves"], "waves_done": r.waves_done,
        "expected_waves": (n + batch - 1) // batch,
        "success": r.summary["success"], "started": len(sc.started),
    }


def scenario_multi_rollback():
    """多次回退：升级失败 → 回退成功 → 再升级失败 → 再回退。"""
    sc = SimScenario("rollback_chain")
    bs = [DeviceBehavior(device_id="D001", accept_fail=True)]
    sc.start_run("2.0.0", bs)
    sc.run_until(20)
    r1 = sc.closed_run()
    rb1 = sc.fw.confirm_rollback(r1.run_id, "ops")
    bs[0].accept_fail = False
    sc.attach_run(rb1, bs)
    sc.run_until(40)
    r2 = sc.closed_run()
    bs[0].accept_fail = True
    r3 = sc.fw.create_run(sc.fw.store.list_instances()[0].instance_id, "ops", "2.0.0")
    sc.attach_run(r3, bs)
    sc.run_until(60)
    r3 = sc.closed_run()
    rb2 = sc.fw.confirm_rollback(r3.run_id, "ops")
    bs[0].accept_fail = False
    sc.attach_run(rb2, bs)
    sc.run_until(80)
    r4 = sc.closed_run()
    return {
        "chain": [r1.status.value, r2.status.value, r3.status.value, r4.status.value],
        "kinds": [r1.kind, rb1.kind, r3.kind, rb2.kind],
        "final_ptr": sc.fw.store.load_instance(sc.fw.store.list_instances()[0].instance_id)
                     .target_version_ptr.version,
        "all_closed": all([r1.closed, r2.closed, r3.closed, r4.closed]),
        "rollback_of": [rb1.rollback_of, rb2.rollback_of],
    }


def scenario_timestamp():
    """时间戳异常：同任务内非定长时间戳导致旧帧拒收。"""
    sc = SimScenario("timestamp")
    bs = [DeviceBehavior(device_id="D001")]
    sc.start_run("2.0.0", bs)
    run = sc.run
    tid = run.tasks[0].task_id
    sc.fw.precheck(run.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
    from ota import ScriptResult
    good = ScriptResult(task_id=tid, status="RUNNING", timestamp="t0010", nonce="a",
                        stage="fetch", progress=20)
    bad = ScriptResult(task_id=tid, status="RUNNING", timestamp="t0009", nonce="b",
                       stage="apply", progress=60)
    ok1, m1 = sc.fw.handle_result(run.run_id, good)
    ok2, m2 = sc.fw.handle_result(run.run_id, bad)
    r = sc.fw.get_run(run.run_id)
    return {"first": (ok1, m1), "second": (ok2, m2),
            "progress": r.tasks[0].progress, "stage": r.tasks[0].stage,
            "drift_events": len([e for e in sc.fw.audit.events()
                                 if e.event_type == "stale_result_dropped"])}


def scenario_intermittent():
    """间歇性丢包：分区恢复后又断开，验证只按最后状态上报。"""
    sc = SimScenario("intermittent", levels=2)
    sc.start_run("2.0.0", devs(2))
    sc.run_until(20)
    sc.network.partition("L2", "L1")
    sc.report("DEGRADED")
    dropped1 = len(sc.network.dropped)
    sc.network.heal("L2", "L1")
    sc.report("DEGRADED")
    sc.run_until(25)
    view1 = sc.nodes[0].fw.view_status
    sc.network.partition("L2", "L1")
    sc.report("SUCCESS")
    dropped2 = len(sc.network.dropped)
    sc.run_until(30)
    return {
        "dropped": [dropped1, dropped2],
        "view_after_heal": view1,
        "view_after_second_partition": sc.nodes[0].fw.view_status,
        "delivered": len(sc.network.delivered),
    }

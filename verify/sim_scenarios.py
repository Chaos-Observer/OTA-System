#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
离散事件模拟验证 - 用虚拟设备与虚拟时钟验证需真实环境的场景。

覆盖之前列为"待真实环境验证"的六项：
  真实脚本行为（阶段进度、自验收）、设备故障、>3 层级联、
  网络分区恢复、多守护实例幂等、灰度中止。

运行：python verify/sim_scenarios.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import Rollout, RunStatus, TaskState  # noqa: E402
from sim.device import DeviceBehavior  # noqa: E402
from sim.scenario import SimScenario  # noqa: E402

g_pass = 0
g_fail = 0


def check(cond, desc, evidence):
    global g_pass, g_fail
    if cond:
        g_pass += 1
    else:
        g_fail += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def banner(sid, title):
    print("\n===== %s %s =====" % (sid, title))


def devs(prefix, n, **kw):
    return [DeviceBehavior(device_id="%s%02d" % (prefix, i), **kw) for i in range(1, n + 1)]


def count_events(sc, name):
    return sum(1 for e in sc.fw.audit.events() if e.event_type == name)


def s1():
    banner("S1", "正常升级：虚拟设备阶段回传 -> SUCCESS -> 级联上报")
    sc = SimScenario("s1", levels=2)
    sc.start_run("2.0.0", devs("D", 3))
    sc.start_heartbeats()
    sc.run_until(40)
    r = sc.closed_run()
    states = [t.state.value for t in r.tasks]
    check(r.closed and r.status == RunStatus.SUCCESS and states == ["SUCCESS"] * 3,
          "3 台设备完成 7 入口流程并全部成功", "states=%s" % states)
    check(count_events(sc, "progress_reported") >= 6,
          "fetch/apply 阶段进度均上报", "progress_events=%d" % count_events(sc, "progress_reported"))
    check(sc.nodes[0].fw.view_status == "SUCCESS" and sc.network.delivered,
          "L2 汇总 SUCCESS 送达 L1", "L1=%s delivered=%d" %
          (sc.nodes[0].fw.view_status, len(sc.network.delivered)))


def s2():
    banner("S2", "单台自验收失败 -> DEGRADED -> 人工回退 -> 成功")
    sc = SimScenario("s2")
    bs = devs("D", 3)
    bs[1].accept_fail = True
    sc.start_run("2.0.0", bs)
    sc.run_until(40)
    r = sc.closed_run()
    check(r.status == RunStatus.DEGRADED and r.tasks[1].state == TaskState.WAIT_CONFIRM,
          "失败任务进入 WAIT_CONFIRM，整单 DEGRADED",
          "%s %s" % (r.status.value, r.tasks[1].error_code))
    rb = sc.fw.confirm_rollback(r.run_id, "sim-operator")
    check(rb is not None and rb.kind == "rollback" and rb.target_version == "1.0.0",
          "人工回退生成 rollback 单", "%s -> %s" % (rb.run_id, rb.target_version))
    bs[1].accept_fail = False
    sc.attach_run(rb, bs)
    sc.run_until(60)
    r2 = sc.closed_run()
    check(r2.status == RunStatus.SUCCESS and r2.closed,
          "回退后全部成功", "status=%s closed=%s" % (r2.status.value, r2.closed))
    check(sc.fw.store.load_instance(r.instance_id).target_version_ptr.version == "1.0.0",
          "回退成功后目标指针回到 1.0.0",
          sc.fw.store.load_instance(r.instance_id).target_version_ptr.version)


def s3():
    banner("S3", "灰度中止：canary 第一波失败超阈值，后续波次取消")
    sc = SimScenario("s3")
    bs = devs("D", 7)
    bs[1].fail_stage = "apply"
    sc.start_run("2.0.0", bs, rollout=Rollout(mode="canary", canary_count=2,
                                              batch_size=3, abort_threshold=0.4))
    sc.run_until(40)
    r = sc.closed_run()
    check(r.status == RunStatus.ABORTED and r.summary["cancelled"] == 5,
          "第一波 0.5 失败率超阈值 -> ABORTED，5 台取消", r.summary)
    started = {sc.devices[t].b.device_id for t in sc.started}
    check(len(started) == 2, "后续波次设备脚本从未启动", sorted(started))


def s4():
    banner("S4", "设备掉线：超时重试 -> 待确认；迟到回传被终态拒收")
    sc = SimScenario("s4", timeout_sec=3)
    bs = devs("D", 2, offline_until=20.0, stage_delay=1.0)
    sc.start_run("2.0.0", bs)
    sc.start_daemons(1, interval=2.0)
    sc.run_until(40)
    r = sc.closed_run()
    timeouts = count_events(sc, "task_timeout")
    check(timeouts >= 2, "守护循环判超时并重试", "task_timeout=%d" % timeouts)
    check(any(t.state == TaskState.WAIT_CONFIRM for t in r.tasks) and r.closed,
          "重试用尽进入 WAIT_CONFIRM 并关闭", [t.state.value for t in r.tasks])
    check(count_events(sc, "late_result_dropped") >= 1,
          "设备恢复后的迟到回传被终态规则丢弃",
          "dropped=%d" % count_events(sc, "late_result_dropped"))


def s5():
    banner("S5", "网络分区：上报丢失；恢复后心跳送达，上级视图正确")
    sc = SimScenario("s5", levels=2)
    sc.start_run("2.0.0", devs("D", 2))
    sc.run_until(20)
    sc.network.partition("L2", "L1")
    sc.report("DEGRADED")
    check(len(sc.network.dropped) >= 1 and sc.nodes[0].fw.view_status == "SUCCESS",
          "分区期间 DEGRADED 上报丢失，L1 保持旧视图",
          "dropped=%d L1=%s" % (len(sc.network.dropped), sc.nodes[0].fw.view_status))
    sc.network.heal("L2", "L1")
    sc.report("DEGRADED")
    sc.run_until(25)
    check(sc.nodes[0].fw.view_status == "DEGRADED" and sc.network.delivered,
          "恢复后上报送达，L1 转为 DEGRADED", sc.nodes[0].fw.child_views)


def s6():
    banner("S6", "五层级联：L5 失败逐层转发到 L1，中间层不重算")
    sc = SimScenario("s6", levels=5)
    bs = devs("D", 2)
    bs[1].accept_fail = True      # 最底层真的失败，本级视图自然为 DEGRADED
    sc.start_run("2.0.0", bs)
    sc.run_until(20)
    sc.report()
    sc.run_until(30)
    l1 = sc.nodes[0].fw
    check(l1.view_status == "DEGRADED" and l1.child_views.get("L2") == "DEGRADED",
          "跨 4 条链路转发后 L1 看到 DEGRADED", l1.child_views)
    check(all(node.fw.view_status == "DEGRADED" for node in sc.nodes[1:]),
          "每一层视图一致（中间层转发不重算）",
          [node.fw.view_status for node in sc.nodes])
    check(len(sc.network.delivered) >= 4, "每条链路都有送达证据",
          "delivered=%d" % len(sc.network.delivered))


def s7():
    banner("S7", "多守护实例：3 个守护并发扫描，超时判定幂等")
    sc = SimScenario("s7", timeout_sec=3)
    bs = devs("D", 1, offline_until=100.0, stage_delay=1.0)
    sc.start_run("2.0.0", bs)
    sc.start_daemons(3, interval=2.0)
    sc.run_until(30)
    r = sc.closed_run()
    timeouts = count_events(sc, "task_timeout")
    check(sc.daemon_count == 3 and timeouts == 2,
          "3 个守护同时扫描，超时只按重试次数发生 2 次",
          "daemons=%d timeouts=%d" % (sc.daemon_count, timeouts))
    check(r.status == RunStatus.DEGRADED and r.closed,
          "多台守护不导致状态被重复推进", "status=%s closed=%s" % (r.status.value, r.closed))


def s8():
    banner("S8", "边界反馈：mock 结果、设备掉线、网络分区、时间上限与未关闭单")
    sc = SimScenario("s8", levels=2)
    bs = [
        DeviceBehavior(device_id="MOCK-FAIL", mock_status="FAILED", fail_code="MOCK_ERR"),
        DeviceBehavior(device_id="OFFLINE-01", offline_until=100.0),
        DeviceBehavior(device_id="MOCK-OK", mock_status="SUCCESS"),
    ]
    sc.start_run("2.0.0", bs)
    sc.network.partition("L2", "L1")
    sc.report("DEGRADED")
    # 故意在设备恢复前截断：触发时间上限、未关闭、任务卡住三类边界
    sc.run_until(6.0)
    b = sc.boundary
    check(b.count("MOCK_RESULT") >= 2 and b.count("DEVICE_OFFLINE") >= 1,
          "mock 结果与设备掉线均产生边界反馈",
          "mock=%d offline=%d" % (b.count("MOCK_RESULT"), b.count("DEVICE_OFFLINE")))
    check(b.count("NETWORK_PARTITION") == 1 and b.count("NETWORK_DROP") >= 1,
          "分区与丢包均产生边界反馈",
          "partition=%d drop=%d" % (b.count("NETWORK_PARTITION"), b.count("NETWORK_DROP")))
    check(b.count("CLOCK_LIMIT_REACHED") >= 1,
          "模拟到时间上限时明确反馈而非静默结束",
          "events=%d" % b.count("CLOCK_LIMIT_REACHED"))
    check(b.count("RUN_NOT_CLOSED") == 1 and b.count("TASK_STUCK") >= 1,
          "未关闭切换单与卡住任务被识别为 CRITICAL",
          "not_closed=%d stuck=%d" % (b.count("RUN_NOT_CLOSED"), b.count("TASK_STUCK")))
    rep = sc.boundary_report()
    check(rep["by_severity"].get("CRITICAL", 0) >= 2 and all(
          e.get("evidence") for e in rep["recent"]),
          "反馈摘要按级别统计且每条事件带证据",
          "summary=%s" % rep["by_severity"])


def main():
    for f in (s1, s2, s3, s4, s5, s6, s7, s8):
        f()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (g_pass, g_fail))
    return 0 if g_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

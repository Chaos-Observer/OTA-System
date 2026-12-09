#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
单机部署基线验证 - 机器人主控单机多进程部署的实际形态。

不依赖 sim/ 的虚拟时钟与网络：直接用生产包 ota/ 的接口验证：
  同机多进程共享 SQLite + 租约 CAS、同进程传输上报审计、
  插件路由 + 执行器闭环、配置变更检测、级联视图。

运行：python verify/single_host.py
"""

import datetime
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import (AuditLog, CallableRunner, ConfigWatcher, Executor, Framework,  # noqa: E402
                 InProcessTransport, PluginRegistry, RunStatus, Store, TaskState)
from ota.rules import config_paths, load_archive, load_instance  # noqa: E402
from sim.plugins import CanPlugin, SerialPlugin, SshPlugin  # noqa: E402

from _sandbox import work_dir  # noqa: E402
WORK = work_dir("single_host_%d" % os.getpid())
PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def banner(sid, title):
    print("\n===== %s %s =====" % (sid, title))


def mw(name):
    d = os.path.join(WORK, name)
    os.makedirs(d, exist_ok=True)
    return d


def base_fw(d, level=1, node="L1"):
    os.makedirs(d, exist_ok=True)
    return Framework(level, Store(os.path.join(d, "ota.db")),
                     AuditLog(os.path.join(d, "audit.wal")), node_id=node)


def setup(fw):
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    fw.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    return inst


def s1():
    banner("S1", "单机多进程：共享 SQLite + 租约 CAS 互斥")
    d = mw("s1")
    db = os.path.join(d, "ota.db")
    f1 = Framework(1, Store(db), AuditLog(os.path.join(d, "a.wal")), node_id="ex-A")
    f2 = Framework(1, Store(db), AuditLog(os.path.join(d, "b.wal")), node_id="ex-B")
    inst = setup(f1)
    run = f1.create_run(inst.instance_id, "ops", "2.0.0")
    tid = run.tasks[0].task_id
    check(f1.claim_task(run.run_id, tid, "ex-A", 60) and
          not f2.claim_task(run.run_id, tid, "ex-B", 60),
          "同机两进程不能重复领取同一任务", "A=True B=False")
    check(f1.release_task(run.run_id, tid, "ex-A") and
          f2.claim_task(run.run_id, tid, "ex-B", 60),
          "释放后另一进程可领取", "B=True")
    f1.store.close()
    f2.store.close()


def s2():
    banner("S2", "同进程传输：审计批次上报到上级框架")
    d = mw("s2")
    lo = base_fw(d, 2, "robot")
    up = base_fw(os.path.join(d, "upper"), 1, "server")
    transport = InProcessTransport()
    transport.subscribe("ota/audit", lambda batch: up.import_audit_batch(batch, actor="daemon"))
    lo.append_audit("single_host_check", "ops", {"v": 1})
    batch = lo.export_audit_batch(0)
    ok = transport.publish("ota/audit", batch, qos=1)
    check(ok and len(transport.sent) == 1, "同进程传输发布成功", "published=%d" % len(transport.sent))
    check(len(up.audit.events("audit_batch_uploaded")) == 1,
          "上级收到并记录批次摘要", up.audit.count())
    ok2, msg = up.import_audit_batch(batch)
    check(not ok2 and "重复" in msg, "重复上报幂等丢弃", msg)


def s3():
    banner("S3", "插件 + 执行器：单机完整闭环")
    d = mw("s3")
    fw = base_fw(d)
    inst = setup(fw)
    reg = PluginRegistry()
    for p in (SerialPlugin(), CanPlugin(), SshPlugin()):
        reg.register(p)
    seq = [0]

    def runner(entry, ctx):
        seq[0] += 1
        base = {"task_id": ctx["task_id"], "timestamp": "t%04d" % seq[0],
                "nonce": "n%d" % seq[0]}
        if entry == "precheck":
            return {"hw_model": "robot-mcu-v2"}
        if entry == "self_accept":
            return dict(base, status="SUCCESS", current_version="2.0.0",
                        self_accept_result={"passed": True})
        return dict(base, status="RUNNING")

    ex = Executor(fw, runner=CallableRunner(runner), plugins=reg)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    recs = ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    check(len(recs) == 3 and r.status == RunStatus.SUCCESS and r.closed,
          "3 台设备经插件路由与执行器完成升级", r.status.value)
    check(reg.for_type(inst.type_id).plugin_id == "serial",
          "MCU 实例路由到串口插件", reg.for_type(inst.type_id).plugin_id)
    check(fw.store.load_instance(inst.instance_id).target_version_ptr.version == "2.0.0",
          "目标指针推进", "2.0.0")


def s4():
    banner("S4", "单机级联：L2 汇总视图经同进程上报到 L1")
    d = mw("s4")
    lo = base_fw(d, 2, "robot")
    up = base_fw(os.path.join(d, "upper"), 1, "server")
    inst = setup(lo)
    run = lo.create_run(inst.instance_id, "ops", "2.0.0")
    lo.sync_view_from_run(run.run_id)
    # 单机部署：下级框架直接调用 report_up(upper)，无需网络
    lo.report_up(up, lo.view_status)
    check(up.child_views.get("robot") == "RUNNING" and up.view_status == "RUNNING",
          "L1 收到 L2 的在途汇总视图（RUNNING）", up.child_views)
    lo.append_audit("view_changed", "ops", {"status": "DEGRADED"})
    lo.report_up(up, "DEGRADED")
    check(up.view_status == "DEGRADED", "下级转 DEGRADED 后上级同步",
          up.view_status)


def s5():
    banner("S5", "配置热加载：单机守护检测变更，锁定实例跳过")
    d = mw("s5")
    fw = base_fw(d)
    inst = setup(fw)
    watcher = ConfigWatcher(config_paths(os.path.join(ROOT, "config")))
    check(watcher.changed() == [], "初始配置无变更", [])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    check(fw.store.load_instance(inst.instance_id).locked_by == run.run_id,
          "实例在途被锁定", run.run_id)
    # 真实修改一份实例配置并走 reload：锁定的实例必须跳过，目标指针不变
    from ota.cli import cmd_reload
    import argparse
    cfg = os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml")
    original = open(cfg, encoding="utf-8").read()
    try:
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(original.replace("device_ids: [DEV-001, DEV-002, DEV-003]",
                                     "device_ids: [EVIL-001]"))
        # 必须带 state_root：否则 cmd_reload 会用默认 .ota-state，
        # 把验证产物写进项目的状态目录（v2.10.3 实测残留 ota.db）。
        rc = cmd_reload(argparse.Namespace(state_root=d))
        cur = fw.store.load_instance(inst.instance_id)
        check(rc == 0 and cur.device_selector.member_snapshot == ["DEV-001", "DEV-002", "DEV-003"],
              "reload 跳过锁定实例，成员清单未被覆盖", cur.device_selector.member_snapshot)
    finally:
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(original)


def s6():
    banner("S6", "重启恢复：单机状态与审计链跨进程重启")
    d = mw("s6")
    fw = base_fw(d)
    inst = setup(fw)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    fw.store.close()
    fw2 = base_fw(d)
    r = fw2.get_run(run.run_id)
    check(r is not None and not r.closed and
          fw2.store.load_instance(inst.instance_id).locked_by == run.run_id,
          "重启后切换单与锁恢复", r.run_id if r else "-")
    check(fw2.audit.chain_valid(), "审计链连续", fw2.audit.count())
    fw2.store.close()


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    for f in (s1, s2, s3, s4, s5, s6):
        f()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

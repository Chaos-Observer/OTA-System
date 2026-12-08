# -*- coding: utf-8 -*-
"""多实例与全功能矩阵模拟 - 每组场景返回可断言的结构化结果。"""

import atexit
import os
import shutil
import tempfile
from typing import Dict, List

from ota import (AuditLog, Framework, LoggingNotifier, Rollout, RunStatus,
                 Store, TaskState)
from ota.models import Instance, VersionArchive
from ota.rules import load_archive, load_instance
from sim.clock import SimClock
from sim.device import DeviceBehavior
from sim.scripted_runner import ScriptedRunner
from ota.executor import Executor


def base(clock=None, notifier=None):
    d = tempfile.mkdtemp(prefix="multi_")
    atexit.register(shutil.rmtree, d, True)
    clk = clock or SimClock()
    fw = Framework(1, Store(os.path.join(d, "ota.db")),
                   AuditLog(os.path.join(d, "audit.wal")), clock=clk,
                   notifier=notifier)
    return fw, clk, d


def inst(iid, devices, type_id="mcu_firmware", **kw):
    i = load_instance(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "config", "instances", "robot-mcu-v2.yaml"))
    i.instance_id = iid
    i.device_type = "robot-mcu-v2"
    i.type_id = type_id
    i.device_selector.member_snapshot = list(devices)
    i.locked_by = None
    for k, v in kw.items():
        setattr(i.strategy, k, v)
    return i


def archives(fw):
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "config", "manifests")
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(p, fn)))
    fw.publish_archive(VersionArchive(version_set_id="vs-robot-mcu", version="3.0.0",
                                      type_id="mcu_firmware", manifest_hash="sha256:v3",
                                      security_version=13))


def run_all(fw, run_id, clk, ok=True):
    inst_obj = fw.store.list_instances()[0]
    calls = []
    b = DeviceBehavior(device_id="D", accept_fail=not ok)
    ex = Executor(fw, runner=ScriptedRunner(clk, b, calls=calls))
    ex.execute_ready(run_id)
    return calls


# ---------------- 多实例 ----------------
def multi_register():
    fw, clk, _ = base()
    a = inst("inst-A", ["A1", "A2"])
    b = inst("inst-B", ["B1", "B2"])
    fw.register_instance(a)
    fw.register_instance(b)
    return {"count": len(fw.store.list_instances()),
            "ids": sorted(i.instance_id for i in fw.store.list_instances())}


def multi_shared_archives():
    fw, clk, _ = base()
    archives(fw)
    a = inst("inst-A", ["A1"])
    b = inst("inst-B", ["B1"])
    fw.register_instance(a)
    fw.register_instance(b)
    r1 = fw.create_run("inst-A", "ops", "2.0.0")
    r2 = fw.create_run("inst-B", "ops", "2.0.0", )
    return {"both_created": bool(r1 and r2),
            "versions": [r.target_version for r in (r1, r2)],
            "archives": len(fw.list_versions("vs-robot-mcu"))}


def multi_device_overlap():
    fw, clk, _ = base()
    archives(fw)
    fw.register_instance(inst("inst-A", ["SHARED", "A2"]))
    fw.register_instance(inst("inst-B", ["SHARED", "B2"]))
    r1 = fw.create_run("inst-A", "ops", "2.0.0")
    try:
        fw.create_run("inst-B", "ops", "2.0.0")
        blocked = False
    except ValueError as e:
        blocked = "未关闭切换单" in str(e)
    # 关闭第一单后第二实例可用
    fw.abort_run(r1.run_id, "ops")
    r2 = fw.create_run("inst-B", "ops", "2.0.0")
    return {"blocked": blocked, "after_close": bool(r2),
            "devices_b": [t.device_id for t in r2.tasks]}


def multi_independent_progress():
    fw, clk, _ = base()
    archives(fw)
    fw.register_instance(inst("inst-A", ["A1"]))
    fw.register_instance(inst("inst-B", ["B1"]))
    r1 = fw.create_run("inst-A", "ops", "2.0.0")
    r2 = fw.create_run("inst-B", "ops", "3.0.0")
    # A 成功，B 失败
    ex = Executor(fw, runner=ScriptedRunner(clk, DeviceBehavior(device_id="A"), calls=[]))
    ex.execute_ready(r1.run_id)
    ex2 = Executor(fw, runner=ScriptedRunner(clk, DeviceBehavior(device_id="B",
                                                                 accept_fail=True), calls=[]))
    ex2.execute_ready(r2.run_id)
    ia = fw.store.load_instance("inst-A")
    ib = fw.store.load_instance("inst-B")
    return {"a_ptr": ia.target_version_ptr.version, "b_ptr": ib.target_version_ptr.version,
            "a_status": fw.get_run(r1.run_id).status.value,
            "b_status": fw.get_run(r2.run_id).status.value,
            "a_lock": ia.locked_by, "b_lock": ib.locked_by}


def multi_cascade_views():
    clk = SimClock()
    nodes = []
    for i in range(1, 5):
        fw, _, _ = base(clk)
        fw.level = i
        fw.node_id = "L%d" % i
        nodes.append(fw)
    nodes[3].append_audit("local", "ops", {"v": 1})
    nodes[3].view_status = "DEGRADED"
    nodes[3].report_up(nodes[2], "DEGRADED")
    clk.run_idle(10)
    nodes[2].report_up(nodes[1], nodes[2].view_status)
    clk.run_idle(10)
    nodes[1].report_up(nodes[0], nodes[1].view_status)
    clk.run_idle(10)
    return {"views": [n.view_status for n in nodes],
            "l1_children": nodes[0].store.load_child_views()}


# ---------------- 功能矩阵 ----------------
def feature_versions():
    fw, clk, _ = base()
    archives(fw)
    a = inst("inst-A", ["A1"])
    fw.register_instance(a)
    latest = fw.resolve_version("vs-robot-mcu", "latest")
    exact = fw.resolve_version("vs-robot-mcu", "exact", "1.0.0")
    compat = fw.resolve_version("vs-robot-mcu", "latest", device_type="robot-mcu-v2")
    removed = fw.gc_versions("vs-robot-mcu", retain=2, protect=["1.0.0"])
    return {"latest": latest.version if latest else None,
            "exact": exact.version if exact else None,
            "compat": compat.version if compat else None,
            "removed": removed, "remaining": [a.version for a in fw.list_versions("vs-robot-mcu")]}


def feature_notifier():
    sent = []
    class Capture:
        def notify(self, e):
            sent.append(e)
            return True
    fw, clk, _ = base(notifier=Capture())
    archives(fw)
    fw.register_instance(inst("inst-A", ["A1"]))
    r = fw.create_run("inst-A", "ops", "2.0.0")
    ex = Executor(fw, runner=ScriptedRunner(clk, DeviceBehavior(device_id="A",
                                                                 accept_fail=True), calls=[]))
    ex.execute_ready(r.run_id)
    return {"notified": len(sent), "types": [e.get("event_type") for e in sent],
            "severities": [e.get("severity") for e in sent]}


def feature_approval_reject():
    fw, clk, _ = base()
    archives(fw)
    i = inst("inst-A", ["A1"], require_approval=True, approval_level=2)
    fw.register_instance(i)
    r = fw.create_run("inst-A", "ops", "2.0.0")
    before = fw.dispatchable(r.run_id)
    try:
        fw.approve_run(r.run_id, "boss", 1)
        level_ok = False
    except ValueError:
        level_ok = True
    fw.approve_run(r.run_id, "boss", 2)
    after = fw.dispatchable(r.run_id)
    return {"pending": r.approval_state, "before": before, "level_ok": level_ok,
            "after_count": len(after), "approver": r.approver}


def feature_lease():
    fw, clk, _ = base()
    archives(fw)
    fw.register_instance(inst("inst-A", ["A1", "A2"]))
    r = fw.create_run("inst-A", "ops", "2.0.0")
    t1, t2 = [t.task_id for t in r.tasks]
    a = fw.claim_task(r.run_id, t1, "ex-A", 10)
    b = fw.claim_task(r.run_id, t1, "ex-B", 10)
    clk.t += 11
    c = fw.claim_task(r.run_id, t1, "ex-B", 10)
    fw.release_task(r.run_id, t1, "ex-B")
    d = fw.claim_task(r.run_id, t1, "ex-A", 10)
    return {"a": a, "b": b, "after_expire": c, "after_release": d}


def feature_audit_batch():
    fw, clk, _ = base()
    archives(fw)
    fw.register_instance(inst("inst-A", ["A1"]))
    for i in range(5):
        fw.append_audit("evt%d" % i, "ops", {"n": i})
    batch = fw.export_audit_batch(0)
    ok1, _ = fw.import_audit_batch(batch)
    ok2, msg = fw.import_audit_batch(batch)
    return {"count": batch["count"], "hash_len": len(batch["batch_hash"]),
            "first": ok1, "second": ok2, "msg": msg}

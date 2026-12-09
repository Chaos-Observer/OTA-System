#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交付审查修复回归：7 项真实缺陷的针对性断言。

运行：python verify/ota_review_fixes.py
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import (AuditLog, CallableRunner, Executor, Framework, InProcessTransport,  # noqa: E402
                 PluginRegistry, RunStatus, ScriptResult, Store, TaskState)
from ota.daemon import Daemon  # noqa: E402
from ota.rules import load_archive, load_instance  # noqa: E402
from ota.version_set import VersionArchive  # noqa: E402

from _sandbox import work_dir  # noqa: E402
WORK = work_dir("review_fixes_%d" % os.getpid())
PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def env(name):
    d = os.path.join(WORK, name)
    os.makedirs(d, exist_ok=True)
    fw = Framework(1, Store(os.path.join(d, "o.db")),
                   AuditLog(os.path.join(d, "a.wal")), node_id="L1")
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    fw.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    return fw, inst, d


def s1():
    print("\n===== F1 拒绝审批后实例解锁 =====")
    fw, inst, _ = env("f1")
    inst.strategy.require_approval = True
    fw.store.save_instance(inst)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    fw.reject_run(run.run_id, "boss", "拒绝")
    r = fw.get_run(run.run_id)
    check(r.closed and all(t.state == TaskState.CANCELLED for t in r.tasks) and
          fw.store.load_instance(inst.instance_id).locked_by is None,
          "拒绝后任务取消、切换单关闭、实例解锁",
          "closed=%s states=%s" % (r.closed, [t.state.value for t in r.tasks]))
    run2 = fw.create_run(inst.instance_id, "ops", "2.0.0")
    check(run2.run_id != run.run_id, "拒绝后可重新建单", run2.run_id)


def s2():
    print("\n===== F2 失败回传契约不抛异常 =====")
    from ota.scripts import invoke_script, parse_result
    d = os.path.join(WORK, "f2")
    os.makedirs(d, exist_ok=True)
    bad = os.path.join(d, "bad.bat")
    with open(bad, "w", encoding="utf-8") as f:
        f.write("@echo off\necho not json\nexit /b 3\n")
    raw = invoke_script(d, "bad.bat", {"task_id": "T1"}, 5)
    rules = load_rules()
    try:
        r = parse_result(raw, rules)
        check(r.status == "FAILED" and r.error_code.startswith("SCRIPT_EXIT"),
              "脚本非零退出产生合法 FAILED 帧", r.error_code)
    except ValueError as e:
        check(False, "脚本非零退出产生合法 FAILED 帧", str(e))


def load_rules():
    from ota.rules import load_rule_template
    return load_rule_template(os.path.join(ROOT, "config", "rules.schema.yaml"))


def s3():
    print("\n===== F3 跨进程回传不丢更新 =====")
    d = os.path.join(WORK, "f3")
    os.makedirs(d, exist_ok=True)
    db = os.path.join(d, "o.db")
    f1 = Framework(1, Store(db), AuditLog(os.path.join(d, "a.wal")), node_id="A")
    f2 = Framework(1, Store(db), AuditLog(os.path.join(d, "b.wal")), node_id="B")
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    f1.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        f1.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    run = f1.create_run(inst.instance_id, "ops", "2.0.0")
    t1, t2 = [t.task_id for t in run.tasks[:2]]
    for t in (t1, t2):
        f1.precheck(run.run_id, t, "robot-mcu-v2", ["robot-mcu-v2"])
    f1.handle_result(run.run_id, ScriptResult(task_id=t1, status="RUNNING",
                                              timestamp="t1", nonce="1", progress=11))
    f2.handle_result(run.run_id, ScriptResult(task_id=t2, status="RUNNING",
                                              timestamp="t2", nonce="2", progress=22))
    r = f1.get_run(run.run_id)
    check([t.progress for t in r.tasks] == [11, 22, -1],
          "两进程改不同任务，更新不互相覆盖", [t.progress for t in r.tasks])
    f1.store.close()
    f2.store.close()


def s4():
    print("\n===== F4 release 事务不泄漏 =====")
    fw, inst, _ = env("f4")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t = run.tasks[0].task_id
    fw.claim_task(run.run_id, t, "A", 10)
    fw.release_task(run.run_id, t, "A")
    in_tx = fw.store.conn.in_transaction
    other = []
    try:
        fw.store.conn.execute("UPDATE runs SET status='RUNNING' WHERE run_id=?", (run.run_id,))
        fw.store.conn.commit()
        other.append("ok")
    except Exception as e:
        other.append(str(e))
    check(not in_tx and other == ["ok"], "释放租约后连接无悬挂事务", "in_tx=%s %s" % (in_tx, other))


def s5():
    print("\n===== F5 传输上报游标推进 =====")
    d = os.path.join(WORK, "f5")
    os.makedirs(d, exist_ok=True)
    fw = Framework(1, Store(os.path.join(d, "o.db")),
                   AuditLog(os.path.join(d, "a.wal")), node_id="L1")
    up = Framework(1, Store(os.path.join(d, "u.db")),
                   AuditLog(os.path.join(d, "u.wal")), node_id="U")
    tr = InProcessTransport()
    tr.subscribe("ota/audit", lambda b: up.import_audit_batch(b))
    cur = os.path.join(d, "cursor.json")
    fw.append_audit("x", "op", {})
    dm = Daemon(fw, transport=tr, cursor_path=cur, interval=0.01)
    r = dm.step()
    # 游标是 event_id（轮转后索引会失效，见 auditor.export_after 说明）
    check(dm.cursor == "E1" and r["audit_uploaded"],
          "transport 上报成功后游标推进", "cursor=%s" % dm.cursor)
    r2 = dm.step()
    # 第二轮有新 daemon_step 事件，应发送新批次而非重发第一批
    ids1 = [e["event_id"] for e in tr.sent[0]["payload"]["events"]]
    ids2 = [e["event_id"] for e in tr.sent[1]["payload"]["events"]]
    check(dm.cursor != "E1" and not set(ids1) & set(ids2),
          "第二轮只发新事件，不重发旧批次", "sent=%d cursor=%s" % (len(tr.sent), dm.cursor))


def s6():
    print("\n===== F6 依赖基线限定版本集 =====")
    fw, inst, _ = env("f6")
    dep = VersionArchive(
        version_set_id="vs-robot-mcu", version="2.0.1", type_id="mcu_firmware",
        manifest_hash="h", dependencies=["kernel@9.9.9"])
    check(len(fw.versions.check_dependencies(dep)) == 1,
          "其他版本集的同名版本不算依赖满足", fw.versions.check_dependencies(dep))
    fw.publish_archive(VersionArchive(
        version_set_id="OTHER", version="9.9.9", type_id="kernel", manifest_hash="h2"))
    check(len(fw.versions.check_dependencies(dep)) == 1,
          "跨版本集发布同名版本仍不算满足", fw.versions.check_dependencies(dep))


def s7():
    print("\n===== F7 空成员清单拒绝建单 =====")
    fw, inst, _ = env("f7")
    inst.device_selector.member_snapshot = []
    fw.store.save_instance(inst)
    try:
        fw.create_run(inst.instance_id, "ops", "2.0.0")
        msg = "允许"
    except ValueError as e:
        msg = str(e)
    check("设备清单为空" in msg, "空清单建单被拒，避免误判 SUCCESS", msg)


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    for f in (s1, s2, s3, s4, s5, s6, s7):
        f()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

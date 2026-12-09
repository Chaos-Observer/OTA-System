#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OTA 管理框架 v1.1 设计验证（针对 ota/ 生产包）

对 v1.0 探针复现的 12 项语义缺口 G1-G12 逐项断言，并验证 v1.1 新增机制：
灰度波次自动评估、并发槽位、人工中止、重启续跑、旧库兼容。

每项断言给出实测证据（状态值/返回值/审计事件）。
运行：python verify/ota_design_v11.py      （在项目根目录）
"""

import copy
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import (AuditLog, Framework, Rollout, RunStatus, ScriptResult,  # noqa: E402
                 Store, TaskState)
from ota.rules import load_archive, load_instance  # noqa: E402

from _sandbox import work_dir  # noqa: E402
WORK = work_dir("verify_v11_%d" % os.getpid())
HW = "robot-mcu-v2"
ALLOWED = ["robot-mcu-v2", "robot-mcu-v3"]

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


class Clock:
    """可注入的框架时钟，用于超时验证。"""
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def env(name, level=1, node="", clock=None, members=None, **strategy):
    """独立工作目录 + 已注册实例 + 已发布 1.0.0/2.0.0/3.0.0 版本档。"""
    d = os.path.join(WORK, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    fw = Framework(level, Store(os.path.join(d, "ota.db")),
                   AuditLog(os.path.join(d, "audit.wal")),
                   node_id=node, clock=clock or Clock())
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    if members is not None:
        inst.device_selector.member_snapshot = list(members)
    for k, v in strategy.items():
        setattr(inst.strategy, k, v)
    fw.register_instance(inst)
    base = load_archive(os.path.join(ROOT, "config", "manifests", "mcu-2.0.0.json"))
    fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", "mcu-1.0.0.json")))
    fw.publish_archive(base)
    v3 = copy.deepcopy(base)
    v3.version, v3.manifest_hash = "3.0.0", "sha256:v3"
    fw.publish_archive(v3)
    return fw, inst, d


_seq = [0]


def res(task_id, status, version="2.0.0", passed=True, ts=None, **kw):
    _seq[0] += 1
    return ScriptResult(task_id=task_id, status=status, current_version=version,
                        self_accept_result={"passed": passed},
                        timestamp=ts or "2026-11-26T21:%02d:%02d" % divmod(_seq[0], 60),
                        nonce="n%d" % _seq[0], **kw)


def ok_all(fw, run, version="2.0.0"):
    for tid in list(fw.dispatchable(run.run_id)):
        fw.precheck(run.run_id, tid, HW, ALLOWED)
        fw.handle_result(run.run_id, res(tid, "SUCCESS", version))
    return fw.get_run(run.run_id)


def events(fw, et):
    return [e for e in fw.audit.events() if e.event_type == et]


# ============================================================
def g1():
    banner("G1", "precheck 拒绝 -> REJECTED 终态，整单可关闭")
    fw, inst, _ = env("g1")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t1, t2, t3 = [t.task_id for t in run.tasks]
    for t in (t1, t2):
        fw.precheck(run.run_id, t, HW, ALLOWED)
        fw.handle_result(run.run_id, res(t, "SUCCESS"))
    passed = fw.precheck(run.run_id, t3, "robot-mcu-v9", ALLOWED)
    r = fw.get_run(run.run_id)
    check(not passed and r.tasks[2].state == TaskState.REJECTED,
          "型号不符任务进入 REJECTED", "precheck=%s state=%s" % (passed, r.tasks[2].state.value))
    check(r.closed and r.status == RunStatus.DEGRADED,
          "整单关闭且为 DEGRADED（非全成功）", "closed=%s status=%s" % (r.closed, r.status.value))
    check(fw.store.load_instance(inst.instance_id).locked_by is None,
          "关闭后实例解锁", "locked_by=None")


def g2():
    banner("G2", "视图 DEGRADED 与关闭分离：在途时不解锁、不可回退")
    fw, inst, _ = env("g2")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t1, t2, t3 = [t.task_id for t in run.tasks]
    for t in (t1, t2, t3):
        fw.precheck(run.run_id, t, HW, ALLOWED)
    fw.handle_result(run.run_id, res(t1, "FAILED", error_code="FLASH_ERR"))
    r = fw.get_run(run.run_id)
    lk = fw.store.load_instance(inst.instance_id).locked_by
    check(r.status == RunStatus.DEGRADED and not r.closed,
          "单台失败后视图立即 DEGRADED，但未关闭", "status=%s closed=%s" % (r.status.value, r.closed))
    check(lk == run.run_id, "在途期间实例仍锁定", "locked_by=%s" % lk)
    try:
        fw.confirm_rollback(run.run_id, "ops")
        rb = "允许"
    except ValueError as e:
        rb = str(e)
    check("关闭后才能回退" in rb, "在途时回退被拒", rb)
    try:
        fw.create_run(inst.instance_id, "ops", "3.0.0")
        c = "允许"
    except ValueError as e:
        c = str(e)
    check("已锁定" in c, "在途时不能新建切换单", c)
    fw.handle_result(run.run_id, res(t2, "SUCCESS"))
    fw.handle_result(run.run_id, res(t3, "SUCCESS"))
    r = fw.get_run(run.run_id)
    check(r.closed and fw.store.load_instance(inst.instance_id).locked_by is None,
          "其余任务终态后关闭并解锁", "closed=%s summary=%s" % (r.closed, r.summary))
    rb = fw.confirm_rollback(run.run_id, "ops")
    check(rb is not None and rb.kind == "rollback" and rb.target_version == "1.0.0",
          "关闭后可回退，生成 rollback 切换单", "%s kind=%s target=%s" %
          (rb.run_id, rb.kind, rb.target_version))


def g3():
    banner("G3", "终态不可被迟到帧改写；旧时间戳帧拒收")
    fw, inst, _ = env("g3", members=["D1"])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t = run.tasks[0].task_id
    fw.precheck(run.run_id, t, HW, ALLOWED)
    fw.handle_result(run.run_id, res(t, "RUNNING", ts="2026-11-26T21:00:05", stage="apply", progress=60))
    ok, msg = fw.handle_result(run.run_id, res(t, "FAILED", ts="2026-11-26T21:00:01"))
    check(not ok and "旧帧" in msg, "早于已接受时间戳的帧被拒", msg)
    fw.handle_result(run.run_id, res(t, "SUCCESS", ts="2026-11-26T21:00:09"))
    ok, msg = fw.handle_result(run.run_id, res(t, "FAILED", ts="2026-11-26T21:00:30"))
    st = fw.get_run(run.run_id).tasks[0].state
    check(not ok and st == TaskState.SUCCESS, "终态后的回传被丢弃，状态保持 SUCCESS",
          "%s state=%s" % (msg, st.value))
    check(len(events(fw, "late_result_dropped")) == 1 and len(events(fw, "stale_result_dropped")) == 1,
          "两类丢弃均有审计", "late=1 stale=1")


def g4():
    banner("G4", "设备级互斥：同一设备不得属于两张未关闭切换单")
    fw, inst, _ = env("g4")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    i2 = copy.deepcopy(inst)
    i2.instance_id = "inst-robot-mcu-v2-b"
    i2.locked_by = None
    fw.register_instance(i2)
    try:
        fw.create_run(i2.instance_id, "ops", "2.0.0")
        c = "允许"
    except ValueError as e:
        c = str(e)
    check("未关闭切换单" in c, "另一实例覆盖相同设备时建单被拒", c[:80])
    ok_all(fw, run)
    r2 = fw.create_run(i2.instance_id, "ops", "2.0.0")
    check(len(r2.tasks) == 3, "前单关闭后可建单", "%s tasks=%d" % (r2.run_id, len(r2.tasks)))


def g5():
    banner("G5", "成功关闭推进实例目标版本指针；失败不推进")
    fw, inst, _ = env("g5")
    r = ok_all(fw, fw.create_run(inst.instance_id, "ops", "2.0.0"))
    p = fw.store.load_instance(inst.instance_id).target_version_ptr
    check(r.closed and p.version == "2.0.0" and p.artifact_hash == "sha256:5e2b9c1d",
          "SUCCESS 关闭后指针推进", "ptr=%s %s" % (p.version, p.artifact_hash))
    run = fw.create_run(inst.instance_id, "ops", "3.0.0")
    check(run.from_version == "2.0.0", "下一单 from_version 取推进后的指针", run.from_version)
    for t in fw.dispatchable(run.run_id):
        fw.precheck(run.run_id, t, HW, ALLOWED)
        fw.handle_result(run.run_id, res(t, "FAILED", "2.0.0"))
    p = fw.store.load_instance(inst.instance_id).target_version_ptr
    check(p.version == "2.0.0", "DEGRADED 关闭不推进指针", "ptr=%s" % p.version)
    check(len(events(fw, "target_pointer_advanced")) == 1, "指针推进有审计", "events=1")


def g6():
    banner("G6", "建单校验：版本档存在、哈希一致、降级受策略约束")
    fw, inst, _ = env("g6")
    cases = [("9.9.9", "", "未发布"), ("2.0.0", "sha256:forged", "不一致")]
    for ver, h, key in cases:
        try:
            fw.create_run(inst.instance_id, "ops", ver, h)
            m = "允许"
        except ValueError as e:
            m = str(e)
        check(key in m, "拒绝 %s/%s" % (ver, h or "-"), m)
    r = ok_all(fw, fw.create_run(inst.instance_id, "ops", "3.0.0", ""), "3.0.0")
    check(r.status == RunStatus.SUCCESS and r.target_hash == "sha256:v3",
          "哈希缺省取版本档 manifest_hash", r.target_hash)
    try:
        fw.create_run(inst.instance_id, "ops", "2.0.0")
        m = "允许"
    except ValueError as e:
        m = str(e)
    check("禁止降级" in m, "allow_downgrade=false 时普通降级被拒", m[:60])
    fw2, inst2, _ = env("g6b", allow_downgrade=True)
    ok_all(fw2, fw2.create_run(inst2.instance_id, "ops", "3.0.0"), "3.0.0")
    r = fw2.create_run(inst2.instance_id, "ops", "2.0.0")
    check(r.direction == "downgrade", "allow_downgrade=true 时允许降级", r.direction)


def g7():
    banner("G7", "级联：同层多个子节点按 node_id 区分，互不覆盖，且持久化")
    srv, _, d = env("g7", level=1, node="server")
    a, _, _ = env("g7a", level=2, node="robot-A")
    b, _, _ = env("g7b", level=2, node="robot-B")
    a.report_up(srv, "DEGRADED")
    b.report_up(srv, "SUCCESS")
    check(srv.child_views == {"robot-A": "DEGRADED", "robot-B": "SUCCESS"} and
          srv.view_status == "DEGRADED", "后报 SUCCESS 不覆盖先报 DEGRADED",
          "views=%s view=%s" % (srv.child_views, srv.view_status))
    srv2 = Framework(1, Store(os.path.join(d, "ota.db")), AuditLog(os.path.join(d, "audit.wal")),
                     node_id="server")
    check(srv2.recompute_view() == "DEGRADED", "重启后子视图从库恢复", srv2.child_views)
    a.report_up(srv, "SUCCESS")
    check(srv.view_status == "SUCCESS", "子节点恢复后上级视图恢复", srv.view_status)
    # 三层：中间层转发
    mid, _, _ = env("g7m", level=2, node="robot-C")
    leaf, _, _ = env("g7l", level=3, node="robot-C/arm")
    leaf.report_up(mid, "DEGRADED")
    mid.report_up(srv)
    check(srv.view_status == "DEGRADED" and srv.child_views["robot-C"] == "DEGRADED",
          "三层：中间层转发子视图，不重算", srv.child_views)


def g8():
    banner("G8", "审计防篡改：改 payload 不改 hash 字段必须被发现")
    _, _, d = env("g8")
    p = os.path.join(d, "audit.wal")
    check(AuditLog(p).chain_valid(), "原始链有效", "verify=-1")
    lines = open(p, encoding="utf-8").read().splitlines()
    e = json.loads(lines[0])
    e["payload"]["members"] = 999
    lines[0] = json.dumps(e, ensure_ascii=False, sort_keys=True)
    open(p, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    log = AuditLog(p)
    check(not log.chain_valid() and log.verify() == 0, "篡改首条 payload 被定位",
          "verify()=%d" % log.verify())


def g9():
    banner("G9", "锁定期间禁止重新注册实例；注册不得覆盖目标指针")
    fw, inst, _ = env("g9")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    evil = copy.deepcopy(inst)
    evil.device_selector.member_snapshot = ["EVIL"]
    try:
        fw.register_instance(evil)
        m = "允许"
    except ValueError as e:
        m = str(e)
    cur = fw.store.load_instance(inst.instance_id)
    check("已锁定" in m and cur.locked_by == run.run_id and
          cur.device_selector.member_snapshot == ["DEV-001", "DEV-002", "DEV-003"],
          "重新注册被拒，锁与成员不变", m)
    ok_all(fw, fw.get_run(run.run_id))
    fresh = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    fw.register_instance(fresh)
    p = fw.store.load_instance(inst.instance_id).target_version_ptr.version
    check(p == "2.0.0", "解锁后重新注册，目标指针不被配置文件回拨", "ptr=%s（文件中为 1.0.0）" % p)


def g10_11():
    banner("G10/G11", "SUCCESS 但自验收失败 / 版本不符 -> 按失败处理")
    fw, inst, _ = env("g10")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t1, t2, t3 = [t.task_id for t in run.tasks]
    for t in (t1, t2, t3):
        fw.precheck(run.run_id, t, HW, ALLOWED)
    a = fw.handle_result(run.run_id, res(t1, "SUCCESS", passed=False))
    b = fw.handle_result(run.run_id, res(t2, "SUCCESS", version="1.0.0"))
    fw.handle_result(run.run_id, res(t3, "SUCCESS"))
    r = fw.get_run(run.run_id)
    check(a[0] and r.tasks[0].state == TaskState.WAIT_CONFIRM and
          r.tasks[0].error_code == "SELF_ACCEPT_FAILED", "自验收失败 -> WAIT_CONFIRM",
          "%s err=%s" % (r.tasks[0].state.value, r.tasks[0].error_code))
    check(b[0] and r.tasks[1].state == TaskState.WAIT_CONFIRM and
          r.tasks[1].error_code == "VERSION_MISMATCH", "版本不符 -> WAIT_CONFIRM",
          "%s err=%s cur=%s" % (r.tasks[1].state.value, r.tasks[1].error_code,
                                r.tasks[1].current_version))
    check(r.closed and r.status == RunStatus.DEGRADED, "整单 DEGRADED 关闭", r.summary)


def g12():
    banner("G12", "超时：在途任务超过 timeout_sec 无回传 -> 重试 -> 待确认")
    clk = Clock()
    fw, inst, _ = env("g12", clock=clk, members=["D1"], timeout_sec=60, retry_count=1)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t = run.tasks[0].task_id
    fw.precheck(run.run_id, t, HW, ALLOWED)
    clk.t += 30
    fw.handle_result(run.run_id, res(t, "RUNNING", stage="fetch", progress=10))
    clk.t += 50
    check(fw.tick() == [], "有心跳的任务 50s 内不超时", "idle=50 < 60")
    clk.t += 20
    hit = fw.tick()
    s = fw.get_run(run.run_id).tasks[0]
    check(hit == [t] and s.state == TaskState.RETRYING and s.attempts == 1,
          "首次超时 -> RETRYING", "state=%s attempts=%d" % (s.state.value, s.attempts))
    clk.t += 61
    fw.tick()
    r = fw.get_run(run.run_id)
    check(r.tasks[0].state == TaskState.WAIT_CONFIRM and r.closed,
          "重试用尽 -> WAIT_CONFIRM，整单关闭", "err=%s closed=%s" %
          (r.tasks[0].error_code, r.closed))


def w1():
    banner("W1", "灰度波次：canary 失败超阈值自动中止，后续波次取消")
    devs = ["D%02d" % i for i in range(1, 8)]
    fw, inst, _ = env("w1", members=devs)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0",
                        rollout=Rollout(mode="canary", canary_count=2, batch_size=3,
                                        abort_threshold=0.4))
    ws = fw.waves(run)
    check([len(w) for w in ws] == [2, 3, 2], "波次划分 canary2 + 3 + 2", [len(w) for w in ws])
    first = fw.dispatchable(run.run_id)
    check(first == ws[0], "只能调度第一波", first)
    try:
        fw.precheck(run.run_id, ws[1][0], HW, ALLOWED)
        m = "允许"
    except ValueError as e:
        m = str(e)
    check("调度时机" in m, "越波次 precheck 被拒", m)
    fw.precheck(run.run_id, first[0], HW, ALLOWED)
    fw.precheck(run.run_id, first[1], HW, ALLOWED)
    fw.handle_result(run.run_id, res(first[0], "SUCCESS"))
    fw.handle_result(run.run_id, res(first[1], "FAILED"))
    r = fw.get_run(run.run_id)
    check(r.status == RunStatus.ABORTED and r.summary["cancelled"] == 5 and r.closed,
          "失败率 0.5 > 0.4 -> ABORTED，5 台取消，整单关闭", r.summary)
    check(fw.store.load_instance(inst.instance_id).target_version_ptr.version == "1.0.0",
          "中止不推进指针", "ptr=1.0.0")


def w2():
    banner("W2", "灰度波次：每波通过后自动放行下一波")
    devs = ["D%02d" % i for i in range(1, 6)]
    fw, inst, _ = env("w2", members=devs)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0",
                        rollout=Rollout(mode="staged", batch_size=2, abort_threshold=0.5))
    rounds = 0
    while fw.dispatchable(run.run_id):
        ok_all(fw, run)
        rounds += 1
    r = fw.get_run(run.run_id)
    check(rounds == 3 and r.status == RunStatus.SUCCESS and r.summary["waves"] == "3/3",
          "2+2+1 三波依次放行并全部成功", "rounds=%d %s" % (rounds, r.summary["waves"]))


def w3():
    banner("W3", "并发上限：concurrency 限制同时在途任务数")
    devs = ["D%02d" % i for i in range(1, 6)]
    fw, inst, _ = env("w3", members=devs, concurrency=2)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    d1 = fw.dispatchable(run.run_id)
    check(len(d1) == 2, "初始可调度 2 台", d1)
    for t in d1:
        fw.precheck(run.run_id, t, HW, ALLOWED)
    check(fw.dispatchable(run.run_id) == [], "槽位占满后不可调度", "[]")
    fw.handle_result(run.run_id, res(d1[0], "SUCCESS"))
    check(len(fw.dispatchable(run.run_id)) == 1, "完成一台释放一个槽位", "1")


def w4():
    banner("W4", "人工中止：未启动任务取消，在途任务跑完后关闭")
    fw, inst, _ = env("w4", concurrency=1)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t = fw.dispatchable(run.run_id)[0]
    fw.precheck(run.run_id, t, HW, ALLOWED)
    r = fw.abort_run(run.run_id, "ops")
    check(r.status == RunStatus.ABORTED and not r.closed and r.summary["cancelled"] == 2,
          "中止后 2 台取消，在途 1 台未关闭", r.summary)
    fw.handle_result(run.run_id, res(t, "SUCCESS"))
    r = fw.get_run(run.run_id)
    check(r.closed and r.status == RunStatus.ABORTED and
          fw.store.load_instance(inst.instance_id).locked_by is None,
          "在途任务终态后关闭并解锁", "closed=%s" % r.closed)


def w5():
    banner("W5", "重启续跑：关闭重开存储，超时时钟/波次/锁状态保持")
    fw, inst, d = env("w5", members=["D1", "D2"],)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    t1, t2 = [t.task_id for t in run.tasks]
    fw.precheck(run.run_id, t1, HW, ALLOWED)
    fw.handle_result(run.run_id, res(t1, "SUCCESS"))
    fw.store.close()
    fw2 = Framework(1, Store(os.path.join(d, "ota.db")), AuditLog(os.path.join(d, "audit.wal")))
    r = fw2.get_run(run.run_id)
    check(r.tasks[0].state == TaskState.SUCCESS and not r.closed and
          fw2.store.load_instance(inst.instance_id).locked_by == run.run_id,
          "重启后状态与锁恢复", "T1=%s closed=%s" % (r.tasks[0].state.value, r.closed))
    fw2.precheck(run.run_id, t2, HW, ALLOWED)
    fw2.handle_result(run.run_id, res(t2, "SUCCESS"))
    r = fw2.get_run(run.run_id)
    check(r.closed and r.status == RunStatus.SUCCESS and fw2.audit.chain_valid(),
          "续跑完成，审计链跨重启有效", "events=%d" % fw2.audit.count())


def w6():
    banner("W6", "兼容：v1.0 旧库（无新字段）可加载")
    fw, inst, d = env("w6", members=["D1"])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    c = fw.store.conn
    for tbl, key in (("runs", "run_id"), ("tasks", "task_id")):
        for row in c.execute("SELECT %s, data FROM %s" % (key, tbl)).fetchall():
            data = json.loads(row["data"])
            for k in ("closed", "kind", "rollback_of", "waves_done", "last_ts",
                      "updated_at", "stage", "progress"):
                data.pop(k, None)
            data["legacy_field"] = "x"
            c.execute("UPDATE %s SET data=? WHERE %s=?" % (tbl, key),
                      (json.dumps(data), row[key]))
    c.commit()
    r = fw.get_run(run.run_id)
    check(r is not None and r.closed is False and r.kind == "switch",
          "旧记录按默认值加载，未知字段忽略", "kind=%s closed=%s" % (r.kind, r.closed))


def main():
    # 每次运行使用独立目录（目录名含 PID），不做整体删除，
    # 避免测试状态清理触发批量删除保护；旧目录由 .gitignore 排除。
    for f in (g1, g2, g3, g4, g5, g6, g7, g8, g9, g10_11, g12, w1, w2, w3, w4, w5, w6):
        f()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (g_pass, g_fail))
    return 0 if g_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

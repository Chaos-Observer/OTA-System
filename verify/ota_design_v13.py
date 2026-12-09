#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
v1.3 架构补全验证 - 执行器、版本集、审批、错误码、通知、租约、热加载、契约校验。

运行：python verify/ota_design_v13.py
"""

import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import (AuditLog, CallableRunner, ConfigWatcher, ErrorCode, Executor,  # noqa: E402
                 Framework, LoggingNotifier, NotifierChain, Rollout, RunStatus,
                 Store, TaskState, VersionSetService, classify)
from ota.daemon import Daemon  # noqa: E402
from ota.models import VersionArchive  # noqa: E402
from ota.rules import (load_archive, load_instance, load_rule_template,  # noqa: E402
                       transition_valid, validate_result)
from ota.scripts import parse_result  # noqa: E402

from _sandbox import work_dir  # noqa: E402
WORK = work_dir("verify_v13_%d" % os.getpid())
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


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def env(name, require_approval=False, notifier=None):
    d = os.path.join(WORK, name)
    os.makedirs(d, exist_ok=True)
    clk = Clock()
    fw = Framework(1, Store(os.path.join(d, "ota.db")),
                   AuditLog(os.path.join(d, "audit.wal")), clock=clk,
                   notifier=notifier)
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    inst.strategy.require_approval = require_approval
    inst.strategy.approval_level = 2 if require_approval else 1
    fw.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    return fw, inst, clk, d


def s1():
    banner("S1", "执行器：七入口调用链闭合，阶段帧与自验收终态")
    fw, inst, _, _ = env("s1")
    calls = []
    tick = [0]

    def runner(entry, ctx):
        calls.append(entry)
        tick[0] += 1
        base = {"task_id": ctx["task_id"], "timestamp": "t%04d" % tick[0],
                "nonce": "n%d" % tick[0]}
        if entry == "precheck":
            return {"hw_model": "robot-mcu-v2"}
        if entry == "self_accept":
            return dict(base, status="SUCCESS", current_version="2.0.0",
                        self_accept_result={"passed": True})
        return dict(base, status="RUNNING")

    ex = Executor(fw, runner=CallableRunner(runner), owner="ex-A")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    recs = ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    check(len(recs) == 3 and all(x["result"] == "已接受" for x in recs),
          "3 台设备全部由执行器驱动完成", [x["result"] for x in recs])
    check(calls[:5] == ["precheck", "fetch_artifacts", "build_manifest",
                        "apply_update", "self_accept"],
          "precheck → 三阶段 → self_accept 顺序正确", calls[:5])
    check(r.status == RunStatus.SUCCESS and r.closed,
          "执行器回传后整单 SUCCESS 并关闭", r.status.value)
    check(len(fw.audit.events("progress_reported")) >= 9,
          "阶段进度写入审计", len(fw.audit.events("progress_reported")))


def s2():
    banner("S2", "执行器失败路径：handle_failure 被调用，整单 DEGRADED")
    fw, inst, _, _ = env("s2")
    calls = []
    tick = [0]

    def runner(entry, ctx):
        calls.append(entry)
        tick[0] += 1
        base = {"task_id": ctx["task_id"], "timestamp": "t%04d" % tick[0],
                "nonce": "n%d" % tick[0]}
        if entry == "precheck":
            return {"hw_model": "robot-mcu-v2"}
        if entry == "apply_update":
            return dict(base, status="FAILED", error_code="FLASH_ERR")
        if entry == "self_accept":
            return dict(base, status="SUCCESS", current_version="2.0.0",
                        self_accept_result={"passed": True})
        return dict(base, status="RUNNING")

    ex = Executor(fw, runner=CallableRunner(runner))
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    check("handle_failure" in calls and calls.count("handle_failure") == 3,
          "每台失败都调用 handle_failure", "count=%d" % calls.count("handle_failure"))
    check(r.status == RunStatus.DEGRADED and
          all(t.state == TaskState.WAIT_CONFIRM for t in r.tasks),
          "失败后整单 DEGRADED，任务待确认", r.status.value)


def s3():
    banner("S3", "版本集服务：排序、解析、兼容矩阵、依赖基线、安全版本、GC")
    fw, inst, _, _ = env("s3")
    svc = VersionSetService(fw.store)
    vs = "vs-robot-mcu"
    check([a.version for a in svc.versions(vs)] == ["1.0.0", "2.0.0"],
          "版本登记按语义版本排序", [a.version for a in svc.versions(vs)])
    check(svc.resolve(vs, "latest").version == "2.0.0" and
          svc.resolve(vs, "exact", "1.0.0").version == "1.0.0",
          "latest/exact 目标版本解析", "latest=2.0.0 exact=1.0.0")
    arc2 = fw.store.load_archive(vs, "2.0.0")
    check(svc.check_compatibility(arc2, inst) == [], "兼容矩阵通过", [])
    bad = VersionArchive(version_set_id=vs, version="2.0.0", type_id="mcu_firmware",
                         manifest_hash="h", compatibility={"hardware_models": ["other"]})
    check(len(svc.check_compatibility(bad, inst)) == 1, "不兼容设备被拒",
          svc.check_compatibility(bad, inst))
    dep = VersionArchive(version_set_id=vs, version="2.0.0", type_id="mcu_firmware",
                         manifest_hash="h", dependencies=["kernel@9.9.9"])
    check(len(svc.check_dependencies(dep)) == 1, "依赖基线缺失被拒", svc.check_dependencies(dep))
    check(svc.check_security_version(arc2, "1.0.0") == [] and
          len(svc.check_security_version(fw.store.load_archive(vs, "1.0.0"), "2.0.0")) == 1,
          "安全版本号单调检查", "upgrade=ok downgrade=rejected")
    fw.publish_archive(VersionArchive(version_set_id=vs, version="3.0.0",
                                      type_id="mcu_firmware", manifest_hash="h3"))
    removed = fw.gc_versions(vs, retain=1, protect=["1.0.0"])
    check(removed == ["2.0.0"] and [a.version for a in svc.versions(vs)] == ["1.0.0", "3.0.0"],
          "GC 保留最近版本与保护版本", "removed=%s" % removed)


def s4():
    banner("S4", "审批门禁：未批准不可调度，拒绝后不执行")
    fw, inst, _, _ = env("s4", require_approval=True)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    check(run.approval_state == "PENDING" and fw.dispatchable(run.run_id) == [],
          "待审批切换单不返回可调度任务", run.approval_state)
    try:
        fw.approve_run(run.run_id, "boss", 1)
        msg = "允许"
    except ValueError as e:
        msg = str(e)
    check("级别不足" in msg, "审批级别不足被拒", msg)
    fw.approve_run(run.run_id, "boss", 2)
    check(fw.dispatchable(run.run_id) == [t.task_id for t in run.tasks],
          "批准后任务可调度", len(fw.dispatchable(run.run_id)))
    fw.abort_run(run.run_id, "boss")   # 关闭第一单，释放实例锁
    run2 = fw.create_run(inst.instance_id, "ops", "2.0.0")
    fw.reject_run(run2.run_id, "boss", "窗口不合适")
    current = fw.get_run(run2.run_id)
    check(fw.dispatchable(run2.run_id) == [] and current.approval_state == "REJECTED",
          "拒绝后任务不可执行", current.approval_state)


def s5():
    banner("S5", "错误码与通知：自由码归类、多通道容错")
    check(classify("SELF_ACCEPT_FAILED").code == ErrorCode.SELF_ACCEPT_FAILED.value and
          classify("SCRIPT_EXIT_3").retryable and
          classify("whatever").code == ErrorCode.UNKNOWN.value,
          "自由错误码归类为稳定编码",
          [classify("SELF_ACCEPT_FAILED").code, classify("whatever").code])
    printed = []
    class Good:
        def notify(self, e):
            printed.append(e)
            return True
    class Bad:
        def notify(self, e):
            raise RuntimeError("network down")
    chain = NotifierChain([Bad(), Good()])
    ok = chain.notify({"event_type": "wait_confirm"})
    check(ok and len(printed) == 1, "通道失败不影响其他通道", "ok=%s delivered=%d" % (ok, len(printed)))
    fw, inst, _, _ = env("s5", notifier=chain)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    tid = fw.dispatchable(run.run_id)[0]
    fw.precheck(run.run_id, tid, "robot-mcu-v2", ["robot-mcu-v2"])
    import datetime
    result = parse_result({"task_id": tid, "status": "FAILED", "error_code": "X",
                           "timestamp": datetime.datetime.now().isoformat(), "nonce": "a"})
    fw.handle_result(run.run_id, result)
    check(any(e["event_type"] == "wait_confirm" for e in printed),
          "引擎在告警时调用通知通道", printed[-1]["event_type"] if printed else "-")


def s6():
    banner("S6", "租约互斥：多执行器不能同时拿到同一任务")
    fw, inst, clk, _ = env("s6")
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    tid = run.tasks[0].task_id
    check(fw.claim_task(run.run_id, tid, "A", ttl_sec=10) and
          not fw.claim_task(run.run_id, tid, "B", ttl_sec=10),
          "租约期内其他执行器领取失败", "A=True B=False")
    clk.t += 11
    check(fw.claim_task(run.run_id, tid, "B", ttl_sec=10),
          "租约过期后可被其他执行器领取", "B=True")
    check(fw.release_task(run.run_id, tid, "B") and
          not fw.release_task(run.run_id, tid, "B"),
          "释放租约幂等", "release=True again=False")


def s7():
    banner("S7", "规则驱动：回传契约校验与状态迁移表")
    rules = load_rule_template(os.path.join(ROOT, "config", "rules.schema.yaml"))
    base = {"task_id": "T1", "status": "SUCCESS", "current_version": "2.0.0",
            "self_accept_result": {"passed": True}, "timestamp": "t", "nonce": "n"}
    check(validate_result(base, rules) == [], "完整回传通过契约校验", [])
    missing = dict(base)
    missing.pop("nonce")
    check(len(validate_result(missing, rules)) == 1, "缺少必填字段被拒",
          validate_result(missing, rules))
    running = {"task_id": "T1", "status": "RUNNING", "timestamp": "t", "nonce": "n"}
    check(validate_result(running, rules) == [], "过程帧不要求自验收字段", [])
    bad = dict(base, status="UNKNOWN_STATUS")
    check(len(validate_result(bad, rules)) == 1, "非法状态被拒", validate_result(bad, rules))
    check(transition_valid("PENDING", "RUNNING", rules) and
          not transition_valid("PENDING", "SUCCESS", rules),
          "状态迁移表声明正确（引擎当前按硬编码状态机执行）",
          "规则表仅作契约声明；引擎状态机在 engine.py 中实现")


def s8():
    banner("S8", "热加载与守护接入：配置指纹变化被识别")
    d = os.path.join(WORK, "s8")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "instance.yaml")
    with open(p, "w", encoding="utf-8") as f:
        f.write("v1\n")
    w = ConfigWatcher([p])
    check(w.changed() == [], "初始无变更", [])
    with open(p, "w", encoding="utf-8") as f:
        f.write("v2 changed\n")
    check(w.changed() == [p], "文件修改被检测", [p])
    with open(p, "w", encoding="utf-8") as f:
        f.write("v3 changed\n")
    check(w.changed() == [p], "第二次变更被检测", [p])
    check(w.changed() == [], "检测后更新基线，不重复告警", [])
    fw, inst, _, _ = env("s8d")
    calls = []
    tick = [0]

    def runner(entry, ctx):
        tick[0] += 1
        base = {"task_id": ctx["task_id"], "timestamp": "t%04d" % tick[0],
                "nonce": "n%d" % tick[0]}
        if entry == "precheck":
            return {"hw_model": "robot-mcu-v2"}
        if entry == "self_accept":
            return dict(base, status="SUCCESS", current_version="2.0.0",
                        self_accept_result={"passed": True})
        return dict(base, status="RUNNING")

    ex = Executor(fw, runner=CallableRunner(runner))
    dmn = Daemon(fw, executor=ex, interval=0.01)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    r = dmn.step()
    check(len(r["executed"]) == 3 and fw.get_run(run.run_id).status == RunStatus.SUCCESS,
          "守护循环接入执行器后自动完成任务", r["executed"])


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    for f in (s1, s2, s3, s4, s5, s6, s7, s8):
        f()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

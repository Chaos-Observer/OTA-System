#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OTA 管理框架边界验证程序
验证最小闭环未覆盖的三项边界，复用 ota_min.py 的核心内核：

  S5 脚本契约字段充分性：用真实脚本执行流程压测七字段回传契约，发现并扩展缺口
  S6 多批次并发聚合：canary/staged 灰度下的失败率阈值与中止逻辑
  S7 三层级联一致性：degraded 状态跨三层向上汇总

运行：python ota_edge.py [s5|s6|s7|all]
"""

import sys
from dataclasses import dataclass
from typing import Dict, List

from ota_min import Framework, ScriptResult, fnv1a64

# 独立计数，不影响 ota_min 的 19 项结果
g_pass = 0
g_fail = 0


def check(cond: bool, desc: str, evidence: str) -> None:
    global g_pass, g_fail
    tag = "[PASS]" if cond else "[FAIL]"
    if cond:
        g_pass += 1
    else:
        g_fail += 1
    print("  %s %s | %s" % (tag, desc, evidence))


def banner(sid: str, title: str) -> None:
    print("\n===== %s %s =====" % (sid, title))


# ============================================================
# 扩展契约：在七字段基础上增加进度与阶段
# ============================================================
@dataclass
class EdgeScriptResult(ScriptResult):
    stage: str = ""        # fetch / verify / apply / reboot / accept
    progress: int = -1     # 0-100，-1 表示无进度


class EdgeFramework(Framework):
    """在核心内核上扩展：进度记录、灰度批次、级联视图。"""

    def __init__(self, level: int):
        super().__init__(level)
        self.child_views: Dict[int, str] = {}   # 下级层级 -> 汇总状态
        self.view_status: str = "UNKNOWN"        # 本级对外视图
        self.locked_instances: Dict[str, str] = {}  # 实例ID -> 锁定它的切换单（执行期锁定）
        self.instance_config: Dict[str, dict] = {}  # 实例配置（简化为字典）
        self.precheck_results: Dict[str, bool] = {}  # task_id -> precheck 结果

    # ---- S8: 执行期锁定 ----
    def lock_instance(self, run_id: str) -> bool:
        """切换单创建后锁定实例配置；已锁定则拒绝。"""
        r = self.runs[run_id]
        iid = r.instance_id
        if iid in self.locked_instances:
            self.append_audit("lock_rejected", "framework",
                              "%s|already_locked_by=%s" % (iid, self.locked_instances[iid]))
            return False
        self.locked_instances[iid] = run_id
        self.append_audit("instance_locked", "framework", "%s|%s" % (iid, run_id))
        return True

    def unlock_instance(self, run_id: str) -> bool:
        """切换单进入终态后解锁。"""
        r = self.runs[run_id]
        iid = r.instance_id
        if self.locked_instances.get(iid) != run_id:
            return False
        del self.locked_instances[iid]
        self.append_audit("instance_unlocked", "framework", "%s|%s" % (iid, run_id))
        return True

    def modify_instance_config(self, instance_id: str, field: str, value) -> bool:
        """锁定期间拒绝修改实例配置。"""
        if instance_id in self.locked_instances:
            self.append_audit("config_modify_rejected", "framework",
                              "%s|%s|locked" % (instance_id, field))
            return False
        self.instance_config.setdefault(instance_id, {})[field] = value
        return True

    # ---- S8: precheck 拒绝 ----
    def precheck(self, run_id: str, task_id: str, hw_model: str,
                 allowed_models: list) -> bool:
        """安装前校验硬件型号，不匹配直接拒绝，不进入下载/安装。"""
        r = self.runs[run_id]
        passed = hw_model in allowed_models
        self.precheck_results[task_id] = passed
        if passed:
            self.append_audit("precheck_passed", "script", "%s|%s" % (task_id, hw_model))
            self.start_task(run_id, task_id)
        else:
            self.append_audit("precheck_rejected", "script",
                              "%s|hw=%s|allowed=%s" % (task_id, hw_model, ",".join(allowed_models)))
        return passed

    # ---- S5: 扩展回传处理 ----
    def handle_edge_result(self, run_id: str, res: EdgeScriptResult) -> bool:
        accepted = self.handle_result(run_id, res)  # 复用幂等与状态机
        if accepted and res.progress >= 0:
            self.append_audit(
                "progress_reported",
                "script",
                "%s|stage=%s|progress=%d" % (res.task_id, res.stage, res.progress),
            )
        return accepted

    # ---- S6: 灰度批次执行 ----
    def execute_with_rollout(self, run_id: str, results: Dict[str, ScriptResult]) -> str:
        """按 rollout 策略分批执行，返回最终状态。"""
        r = self.runs[run_id]
        rollout = getattr(r, "rollout", {"mode": "all"})
        mode = rollout.get("mode", "all")
        tasks = list(r.tasks)
        canary_count = rollout.get("canary_count", 1)
        batch_size = rollout.get("batch_size", len(tasks) or 1)
        threshold = rollout.get("abort_threshold", 1.0)

        # 划分批次
        if mode == "all":
            batches = [tasks]
        elif mode == "canary":
            first = tasks[:canary_count]
            rest = tasks[canary_count:]
            batches = [first] + [rest[i:i + batch_size] for i in range(0, len(rest), batch_size)]
            batches = [b for b in batches if b]
        elif mode == "staged":
            batches = [tasks[i:i + batch_size] for i in range(0, len(tasks), batch_size)]
        else:
            batches = [tasks]

        for batch in batches:
            for t in batch:
                self.start_task(run_id, t.task_id)
                if t.task_id in results:
                    self.handle_result(run_id, results[t.task_id])
            failures = sum(1 for t in batch if t.state in ("FAILED", "WAIT_CONFIRM"))
            rate = failures / len(batch)
            self.append_audit("batch_evaluated", "framework",
                              "size=%d|fail=%d|rate=%.2f|threshold=%.2f" % (len(batch), failures, rate, threshold))
            if rate > threshold:
                r.status = "ABORTED"
                unexecuted = sum(1 for t in r.tasks if t.state == "PENDING")
                self.append_audit("run_aborted", "framework",
                                  "%s|unexecuted=%d" % (run_id, unexecuted))
                return r.status
        return r.status

    # ---- S7: 级联视图 ----
    def report_up(self, upper: "EdgeFramework", aggregate: str) -> None:
        """覆盖父类：显式上报本级汇总状态，不引用上级不存在的 run_id。

        实测发现（S7）：
        1) 原实现假设上级持有同一个 run_id -> KeyError；
        2) 中间层没有自己的切换单，从 self.runs 重算会得到 UNKNOWN。
        正确语义：状态由调用方显式给出（最底层从切换单算，中间层转发
        下级发来的状态），本方法只负责写入上级视图与审计。
        """
        upper.child_views[self.level] = aggregate
        upper.append_audit("child_status_reported", "framework",
                           "L%d|%s" % (self.level, aggregate))
        if aggregate == "DEGRADED":
            upper.degraded_reports += 1
        # 上级视图：任一子级 degraded 则本级视图 degraded
        bad = any(v in ("DEGRADED", "ABORTED") for v in upper.child_views.values())
        upper.view_status = "DEGRADED" if bad else "SUCCESS"


def res(task_id, status, ver="", accept=False, err="", ts="", nonce="",
        stage="", progress=-1) -> EdgeScriptResult:
    return EdgeScriptResult(
        task_id=task_id, status=status, current_version=ver,
        self_accept_passed=accept, error_code=err,
        verification_result="hash:ok", timestamp=ts, nonce=nonce,
        stage=stage, progress=progress,
    )


# ============================================================
# S5 脚本契约字段充分性
# ============================================================
def scenario_s5():
    banner("S5", "脚本契约字段充分性：真实执行流程压测七字段")
    # 真实场景：固件升级脚本上报阶段与进度（fetch/verify/apply/reboot/accept）
    stages = [
        ("fetch", 10, "T1", "p1"),
        ("fetch", 45, "T2", "p2"),
        ("fetch", 100, "T3", "p3"),
        ("verify", 100, "T4", "p4"),
        ("apply", 60, "T5", "p5"),
        ("reboot", 0, "T6", "p6"),
        ("accept", 100, "T7", "p7"),
    ]

    # 严格七字段模式：脚本只能把进度塞进 status，框架无法识别
    fw = Framework(1)
    fw.create_run("R-S5A", "I-S5", "5.0.0", ["D1"])
    t = fw.runs["R-S5A"].tasks[0]
    fw.start_task("R-S5A", t.task_id)
    for stage, progress, ts, nonce in stages:
        # 七字段没有 stage/progress，脚本只能塞进 status 字段
        fw.handle_result("R-S5A", ScriptResult(
            task_id=t.task_id, status=stage + "_" + str(progress) + "%",
            self_accept_passed=False, timestamp=ts, nonce=nonce))
    lost = not any("%" in e.payload or "progress" in e.payload for e in fw.audit)
    check(lost, "严格七字段下阶段与进度信息全部丢失",
          "audit_events=%d progress_recorded=%s" % (len(fw.audit), str(not lost)))

    # 扩展模式：增加 stage + progress 字段
    efw = EdgeFramework(1)
    efw.create_run("R-S5B", "I-S5", "5.0.0", ["D1"])
    t2 = efw.runs["R-S5B"].tasks[0]
    efw.start_task("R-S5B", t2.task_id)
    for stage, progress, ts, nonce in stages:
        efw.handle_edge_result("R-S5B", res(t2.task_id, "RUNNING", ts=ts, nonce=nonce,
                                            stage=stage, progress=progress))
    progress_events = [e for e in efw.audit if e.event_type == "progress_reported"]
    check(len(progress_events) == len(stages), "扩展字段后全部阶段进度被记录",
          "progress_events=%d expected=%d" % (len(progress_events), len(stages)))
    stages_recorded = [e.payload.split("stage=")[1].split("|")[0] for e in progress_events]
    expected_stages = [s[0] for s in stages]
    check(stages_recorded == expected_stages, "阶段序列完整保留",
          "recorded=%s" % ",".join(stages_recorded))

    # 结论：七字段不足以表达长任务进度，必须扩展
    print("  [FINDING] 七字段契约缺少 stage/progress；已扩展并验证有效。")


# ============================================================
# S6 多批次并发聚合
# ============================================================
def scenario_s6():
    banner("S6", "多批次并发聚合：canary 失败率阈值与中止")
    devices = ["D1", "D2", "D3", "D4", "D5"]

    # 场景 A：canary 2 台，1 台失败，阈值 0.1 -> 中止
    fw = EdgeFramework(1)
    r = fw.create_run("R-S6A", "I-S6", "6.0.0", devices)
    r.rollout = {"mode": "canary", "canary_count": 2, "batch_size": 2, "abort_threshold": 0.1}
    results = {
        r.tasks[0].task_id: res(r.tasks[0].task_id, "SUCCESS", "6.0.0", True, "", "T1", "a1"),
        r.tasks[1].task_id: res(r.tasks[1].task_id, "FAILED", "", False, "SELF_ACCEPT_FAIL", "T2", "a2"),
    }
    status = fw.execute_with_rollout("R-S6A", results)
    check(status == "ABORTED", "canary 失败率超阈值 -> ABORTED", "status=" + status)
    pending = sum(1 for t in r.tasks if t.state == "PENDING")
    check(pending == 3, "未执行批次保持 PENDING", "pending=%d" % pending)
    check(not any(e.event_type == "progress_reported" for e in fw.audit),
          "灰度路径不误触发进度审计", "ok")

    # 场景 B：canary 全成功，后续批次成功 -> SUCCESS
    fw2 = EdgeFramework(1)
    r2 = fw2.create_run("R-S6B", "I-S6", "6.0.0", devices)
    r2.rollout = {"mode": "canary", "canary_count": 2, "batch_size": 3, "abort_threshold": 0.1}
    results2 = {}
    for i, t in enumerate(r2.tasks):
        results2[t.task_id] = res(t.task_id, "SUCCESS", "6.0.0", True, "", "T" + str(i + 1), "b" + str(i))
    status2 = fw2.execute_with_rollout("R-S6B", results2)
    check(status2 == "SUCCESS", "canary 与后续批次全成功 -> SUCCESS", "status=" + status2)
    batches = [e for e in fw2.audit if e.event_type == "batch_evaluated"]
    check(len(batches) == 2, "批次划分正确（canary 2 台 + 剩余 3 台一批）",
          "batch_events=%d" % len(batches))

    # 场景 C：staged 模式，第二批全失败超阈值 -> 中止
    fw3 = EdgeFramework(1)
    r3 = fw3.create_run("R-S6C", "I-S6", "6.0.0", devices)
    r3.rollout = {"mode": "staged", "batch_size": 2, "abort_threshold": 0.3}
    results3 = {}
    for i, t in enumerate(r3.tasks):
        ok = i < 2  # 第一批成功，第二批起失败
        results3[t.task_id] = res(
            t.task_id, "SUCCESS" if ok else "FAILED", "6.0.0" if ok else "",
            ok, "" if ok else "APPLY_FAIL", "T" + str(i + 1), "c" + str(i))
    status3 = fw3.execute_with_rollout("R-S6C", results3)
    check(status3 == "ABORTED", "staged 第二批失败超阈值 -> ABORTED", "status=" + status3)
    done = sum(1 for t in r3.tasks if t.state == "SUCCESS")
    check(done == 2, "中止前已完成批次保留", "success=%d" % done)


# ============================================================
# S7 三层级联一致性
# ============================================================
def scenario_s7():
    banner("S7", "三层级联一致性：degraded 状态跨层汇总")
    l1 = EdgeFramework(1)   # 顶层
    l2 = EdgeFramework(2)   # 中间层
    l3 = EdgeFramework(3)   # 最底层

    # L3 执行三个设备任务，一个失败
    l3.create_run("R-S7", "I-S7", "7.0.0", ["D1", "D2", "D3"], 1)
    r = l3.runs["R-S7"]
    for t in r.tasks:
        l3.start_task("R-S7", t.task_id)
    l3.handle_result("R-S7", res(r.tasks[0].task_id, "SUCCESS", "7.0.0", True, "", "T1", "n1"))
    l3.handle_result("R-S7", res(r.tasks[1].task_id, "SUCCESS", "7.0.0", True, "", "T2", "n2"))
    l3.handle_result("R-S7", res(r.tasks[2].task_id, "FAILED", "", False, "HB_LOST", "T3", "n3"))
    check(r.status == "DEGRADED", "L3 切换单 DEGRADED", "status=" + r.status)

    # 逐层上报：每层显式给出汇总状态，不传递 run_id
    l3.report_up(l2, r.status)
    check(l2.child_views.get(3) == "DEGRADED", "L2 视图记录 L3 degraded",
          "child_views=%s" % str(l2.child_views))
    check(l2.view_status == "DEGRADED", "L2 对外视图 degraded", "view=" + l2.view_status)

    l2.report_up(l1, l2.view_status)
    check(l1.child_views.get(2) == "DEGRADED", "L1 视图记录 L2 degraded",
          "child_views=%s" % str(l1.child_views))
    check(l1.view_status == "DEGRADED", "L1 对外视图 degraded", "view=" + l1.view_status)
    check(l1.degraded_reports == 1, "L1 收到一次 degraded 上报",
          "degraded_reports=%d" % l1.degraded_reports)

    reports = [e for e in l1.audit if e.event_type == "child_status_reported"]
    check(len(reports) == 1 and reports[0].payload.startswith("L2|"),
          "L1 审计层级标记正确（来自 L2，不携带下级 run_id）",
          "payload=%s" % reports[0].payload if reports else "none")

    # 反例：全部成功时视图应为 SUCCESS
    l3b = EdgeFramework(3)
    l1b = EdgeFramework(1)
    l3b.create_run("R-S7B", "I-S7", "7.0.1", ["D1"])
    rb = l3b.runs["R-S7B"]
    l3b.start_task("R-S7B", rb.tasks[0].task_id)
    l3b.handle_result("R-S7B", res(rb.tasks[0].task_id, "SUCCESS", "7.0.1", True, "", "T1", "z1"))
    l3b.report_up(l1b, rb.status)
    check(l1b.view_status == "SUCCESS", "全成功时 L1 视图 SUCCESS", "view=" + l1b.view_status)


# ============================================================
# S8 借鉴机制适配验证：执行期锁定 + precheck 拒绝
# ============================================================
def scenario_s8():
    banner("S8", "借鉴机制适配：执行期锁定与 precheck 拒绝")
    fw = EdgeFramework(1)
    fw.create_run("R-S8", "I-S8", "8.0.0", ["D1"], 1)
    check(fw.lock_instance("R-S8"), "切换单创建后实例锁定成功",
          "locked=" + str(fw.locked_instances))

    # 锁定期间改配置应被拒绝
    modified = fw.modify_instance_config("I-S8", "target_version", "9.9.9")
    check(not modified, "执行期修改实例配置被拒绝", "modified=" + str(modified))
    rejected = [e for e in fw.audit if e.event_type == "config_modify_rejected"]
    check(len(rejected) == 1, "拒绝事件写入审计", "events=%d" % len(rejected))

    # 同一实例第二个切换单加锁应被拒绝
    fw.create_run("R-S8B", "I-S8", "8.0.1", ["D2"], 1)
    second_lock = fw.lock_instance("R-S8B")
    check(not second_lock, "同一实例并发切换单加锁被拒绝", "second_lock=" + str(second_lock))

    # precheck：硬件型号不匹配直接拒绝
    r = fw.runs["R-S8"]
    task_id = r.tasks[0].task_id
    passed = fw.precheck("R-S8", task_id, "robot-mcu-v1", ["robot-mcu-v2", "robot-mcu-v3"])
    check(not passed, "硬件型号不匹配 precheck 拒绝", "passed=" + str(passed))
    check(r.tasks[0].state == "PENDING", "precheck 拒绝后任务未启动",
          "state=" + r.tasks[0].state)
    pc_reject = [e for e in fw.audit if e.event_type == "precheck_rejected"]
    check(len(pc_reject) == 1, "precheck 拒绝写入审计", "events=%d" % len(pc_reject))

    # 匹配则通过并启动
    passed2 = fw.precheck("R-S8", task_id, "robot-mcu-v2", ["robot-mcu-v2", "robot-mcu-v3"])
    check(passed2, "硬件型号匹配 precheck 通过", "passed=" + str(passed2))
    check(r.tasks[0].state == "RUNNING", "precheck 通过后任务启动",
          "state=" + r.tasks[0].state)

    # 切换单完成后解锁
    fw.handle_result("R-S8", res(task_id, "SUCCESS", "8.0.0", True, "", "T1", "s8n1"))
    unlocked = fw.unlock_instance("R-S8")
    check(unlocked, "切换单终态后实例解锁", "locked=" + str(fw.locked_instances))
    modified2 = fw.modify_instance_config("I-S8", "target_version", "9.9.9")
    check(modified2, "解锁后配置可修改", "modified=" + str(modified2))


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "all"
    print("OTA 管理框架边界验证（S5-S8）")
    scenarios = {"s5": scenario_s5, "s6": scenario_s6, "s7": scenario_s7, "s8": scenario_s8}
    if arg == "all":
        for fn in scenarios.values():
            fn()
    elif arg in scenarios:
        scenarios[arg]()
    else:
        print("未知场景: %s（可选 s5/s6/s7/all）" % arg)
        return 1
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (g_pass, g_fail))
    return 0 if g_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

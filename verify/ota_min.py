#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OTA 管理框架最小闭环验证（Python 版）
与 ota_min.cpp 逻辑等价，用于交叉验证。

场景：
  S1 切换成功闭环：自验收通过 -> SUCCESS，审计哈希链连续
  S2 失败告警与人工确认回退：FAILED -> WAIT_CONFIRM -> 新切换单 -> SUCCESS
  S3 中途重启恢复：状态入库 + 幂等键 + 续跑
  S4 级联汇总：下级 degraded 向上汇总

运行：python ota_min.py [s1|s2|s3|s4|all]
"""

import sys
from dataclasses import dataclass, field
from typing import Dict, List


# ---------- 领域对象 ----------
@dataclass
class Task:
    task_id: str
    device_id: str
    state: str = "PENDING"
    attempts: int = 0
    max_retry: int = 1
    current_version: str = ""
    last_nonce: str = ""      # 幂等键，内部用 ~ 拼接（避免与持久化 | 冲突）
    confirmed: bool = False


@dataclass
class Run:
    run_id: str
    instance_id: str
    target_version: str
    tasks: List[Task] = field(default_factory=list)
    status: str = "RUNNING"   # RUNNING / SUCCESS / DEGRADED


@dataclass
class AuditEvent:
    event_id: str
    prev_hash: str
    event_type: str
    actor: str
    payload: str
    hash: str


@dataclass
class ScriptResult:
    task_id: str
    status: str               # SUCCESS / FAILED / RETRYING
    current_version: str = ""
    self_accept_passed: bool = False
    error_code: str = ""
    verification_result: str = "hash:ok"
    timestamp: str = ""
    nonce: str = ""


def fnv1a64(s: str) -> str:
    """确定性哈希，仅用于证据链，非安全用途。等价于 C++ 版的 simple_hash。"""
    h = 1469598103934665603
    for b in s.encode("utf-8"):
        h ^= b
        h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return format(h, "x")


class Framework:
    """最小框架内核，与 C++ 版 Framework 对应。"""

    def __init__(self, level: int):
        self.level = level
        self.runs: Dict[str, Run] = {}
        self.audit: List[AuditEvent] = []
        self.degraded_reports = 0

    def append_audit(self, event_type: str, actor: str, payload: str) -> None:
        e = AuditEvent(
            event_id="E" + str(len(self.audit) + 1),
            prev_hash=self.audit[-1].hash if self.audit else "GENESIS",
            event_type=event_type,
            actor=actor,
            payload=payload,
            hash="",
        )
        e.hash = fnv1a64(e.prev_hash + event_type + actor + payload)
        self.audit.append(e)

    def create_run(self, run_id, instance_id, target_version, device_ids, max_retry=1) -> Run:
        r = Run(run_id, instance_id, target_version)
        for i, did in enumerate(device_ids, 1):
            r.tasks.append(Task(run_id + "-T" + str(i), did, max_retry=max_retry))
        self.runs[run_id] = r
        self.append_audit("run_created", "operator", run_id + "|" + target_version)
        return r

    def _task(self, run_id: str, task_id: str) -> Task:
        for t in self.runs[run_id].tasks:
            if t.task_id == task_id:
                return t
        raise KeyError("task not found: " + task_id)

    def start_task(self, run_id: str, task_id: str) -> None:
        t = self._task(run_id, task_id)
        if t.state == "PENDING":
            t.state = "RUNNING"
            self.append_audit("task_started", "framework", run_id + "|" + task_id)

    def handle_result(self, run_id: str, res: ScriptResult) -> bool:
        """处理脚本回传，返回 True 表示接受，False 表示幂等丢弃。"""
        t = self._task(run_id, res.task_id)
        key = res.timestamp + "~" + res.nonce
        if key == t.last_nonce:
            self.append_audit("duplicate_dropped", "framework", res.task_id + "|" + key)
            return False
        t.last_nonce = key

        if res.status == "SUCCESS" and res.self_accept_passed:
            t.state = "SUCCESS"
            t.current_version = res.current_version
            self.append_audit("task_success", "script", res.task_id + "|" + res.current_version)
        elif res.status == "RETRYING":
            t.attempts += 1
            if t.attempts <= t.max_retry:
                t.state = "RETRYING"
                self.append_audit("task_retry", "script", res.task_id + "|attempt=" + str(t.attempts))
            else:
                t.state = "FAILED"
                self.append_audit("task_failed", "framework", res.task_id + "|retry_exhausted")
                self._to_wait_confirm(t, run_id)
        elif res.status == "FAILED":
            t.state = "FAILED"
            self.append_audit("task_failed", "script", res.task_id + "|" + res.error_code)
            self._to_wait_confirm(t, run_id)

        self._refresh(run_id)
        return True

    def _to_wait_confirm(self, t: Task, run_id: str) -> None:
        t.state = "WAIT_CONFIRM"
        self.append_audit("wait_confirm", "framework", run_id + "|" + t.task_id)

    def _refresh(self, run_id: str) -> None:
        r = self.runs[run_id]
        all_success = all(t.state == "SUCCESS" for t in r.tasks)
        any_pending = any(t.state in ("PENDING", "RUNNING", "RETRYING") for t in r.tasks)
        if all_success:
            r.status = "SUCCESS"
            self.append_audit("run_success", "framework", run_id)
        elif not any_pending:
            r.status = "DEGRADED"
            self.append_audit("run_degraded", "framework", run_id)

    def confirm_rollback(self, run_id, new_run_id, old_version) -> Run:
        r = self.runs[run_id]
        ids = [t.device_id for t in r.tasks]
        nr = self.create_run(new_run_id, r.instance_id, old_version, ids, 1)
        self.append_audit("rollback_confirmed", "operator", run_id + "->" + new_run_id)
        return nr

    def report_up(self, upper: "Framework", run_id: str) -> None:
        r = self.runs[run_id]
        upper.append_audit("child_status_reported", "framework",
                           "L" + str(self.level) + "|" + run_id + "|" + r.status)
        if r.status == "DEGRADED":
            upper.degraded_reports += 1

    def persist(self, path: str) -> bool:
        try:
            with open(path, "w", encoding="utf-8") as f:
                for r in self.runs.values():
                    f.write("RUN|%s|%s|%s|%s\n" % (r.run_id, r.instance_id, r.target_version, r.status))
                    for t in r.tasks:
                        f.write("TASK|%s|%s|%s|%s|%d|%d|%s|%s|%d\n" % (
                            r.run_id, t.task_id, t.device_id, t.state, t.attempts,
                            t.max_retry, t.current_version, t.last_nonce, int(t.confirmed)))
                for e in self.audit:
                    f.write("AUDIT|%s|%s|%s|%s|%s|%s\n" % (
                        e.event_id, e.prev_hash, e.event_type, e.actor, e.payload, e.hash))
            return True
        except OSError:
            return False

    def restore(self, path: str) -> bool:
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            return False
        self.runs.clear()
        self.audit.clear()
        for line in lines:
            p = line.split("|")
            if not p:
                continue
            if p[0] == "RUN" and len(p) >= 5:
                self.runs[p[1]] = Run(p[1], p[2], p[3], status=p[4])
            elif p[0] == "TASK" and len(p) >= 10:
                t = Task(p[2], p[3], state=p[4], attempts=int(p[5]),
                         max_retry=int(p[6]), current_version=p[7],
                         last_nonce=p[8], confirmed=(p[9] == "1"))
                self.runs[p[1]].tasks.append(t)
            elif p[0] == "AUDIT" and len(p) >= 7:
                self.audit.append(AuditEvent(p[1], p[2], p[3], p[4], p[5], p[6]))
        return True


# ---------- 断言与输出 ----------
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


def result(task_id, status, ver="", accept=False, err="", ts="", nonce=""):
    return ScriptResult(task_id, status, ver, accept, err, "hash:ok", ts, nonce)


# ---------- S1 ----------
def scenario_s1():
    banner("S1", "切换成功闭环：自验收通过 -> SUCCESS")
    fw = Framework(1)
    fw.create_run("R-S1", "I-S1", "2.3.1", ["D1", "D2", "D3"], 1)
    r = fw.runs["R-S1"]
    for t in r.tasks:
        fw.start_task("R-S1", t.task_id)
    for i, t in enumerate(r.tasks, 1):
        fw.handle_result("R-S1", result(t.task_id, "SUCCESS", "2.3.1", True, "", "T" + str(i), "n" + t.task_id))
    rr = fw.runs["R-S1"]
    states = " ".join("%s=%s" % (t.device_id, t.state) for t in rr.tasks)
    check(rr.status == "SUCCESS", "切换单状态为 SUCCESS", "status=" + rr.status)
    check("FAILED" not in states, "全部设备成功", states)
    chain_ok = all(fw.audit[k].prev_hash == fw.audit[k - 1].hash for k in range(1, len(fw.audit)))
    check(chain_ok, "审计哈希链连续", "events=" + str(len(fw.audit)))


# ---------- S2 ----------
def scenario_s2():
    banner("S2", "失败告警与人工确认回退")
    fw = Framework(1)
    fw.create_run("R-S2", "I-S2", "2.3.1", ["D1", "D2"], 1)
    r = fw.runs["R-S2"]
    for t in r.tasks:
        fw.start_task("R-S2", t.task_id)
    fw.handle_result("R-S2", result(r.tasks[0].task_id, "SUCCESS", "2.3.1", True, "", "T1", "n1"))
    fw.handle_result("R-S2", result(r.tasks[1].task_id, "FAILED", "2.2.0", False, "SELF_ACCEPT_FAIL", "T2", "n2"))
    rr = fw.runs["R-S2"]
    check(rr.status == "DEGRADED", "部分失败 -> DEGRADED", "status=" + rr.status)
    check(rr.tasks[1].state == "WAIT_CONFIRM", "失败任务进入 WAIT_CONFIRM", "state=" + rr.tasks[1].state)
    check(any(e.event_type == "wait_confirm" for e in fw.audit), "产生告警事件", "audit has wait_confirm")

    nr = fw.confirm_rollback("R-S2", "R-S2-RB", "2.2.0")
    for t in nr.tasks:
        fw.start_task("R-S2-RB", t.task_id)
        fw.handle_result("R-S2-RB", result(t.task_id, "SUCCESS", "2.2.0", True, "", "T3", "rb" + t.task_id))
    nrr = fw.runs["R-S2-RB"]
    check(nrr.status == "SUCCESS", "回退切换单成功", "status=" + nrr.status)
    check(nrr.target_version == "2.2.0", "回退目标为旧版本", "target=" + nrr.target_version)


# ---------- S3 ----------
def scenario_s3():
    banner("S3", "中途重启恢复：状态入库 + 幂等键 + 续跑")
    path = "verify_state_s3_py.dat"
    fw = Framework(1)
    fw.create_run("R-S3", "I-S3", "3.0.0", ["D1", "D2"], 1)
    r = fw.runs["R-S3"]
    for t in r.tasks:
        fw.start_task("R-S3", t.task_id)
    fw.handle_result("R-S3", result(r.tasks[0].task_id, "SUCCESS", "3.0.0", True, "", "T1", "n1"))
    ok = fw.persist(path)
    check(ok, "状态持久化成功", "file=" + path)

    fw2 = Framework(1)
    restored = fw2.restore(path)
    check(restored, "重启后状态恢复成功", "restore=" + str(int(restored)))
    rr = fw2.runs["R-S3"]
    states = " ".join("%s=%s" % (t.device_id, t.state) for t in rr.tasks)
    check(rr.tasks[0].state == "SUCCESS", "已完成任务状态保留", states)
    check(rr.tasks[1].state == "RUNNING", "在途任务保留为 RUNNING", states)

    before = len(fw2.audit)
    accepted_dup = fw2.handle_result("R-S3", result(rr.tasks[0].task_id, "SUCCESS", "3.0.0", True, "", "T1", "n1"))
    check(not accepted_dup, "重复回传被幂等丢弃", "accepted=" + str(int(accepted_dup)))
    after = len(fw2.audit)
    check(after == before + 1, "重复回传仅记一条去重审计",
          "before=" + str(before) + " after=" + str(after))

    fw2.handle_result("R-S3", result(rr.tasks[1].task_id, "SUCCESS", "3.0.0", True, "", "T2", "n2"))
    check(rr.status == "SUCCESS", "续跑后切换单成功", "status=" + rr.status)


# ---------- S4 ----------
def scenario_s4():
    banner("S4", "级联汇总：下级 degraded 向上汇总")
    lower, upper = Framework(2), Framework(1)
    lower.create_run("R-S4", "I-S4", "4.0.0", ["D1", "D2", "D3"], 2)
    r = lower.runs["R-S4"]
    for t in r.tasks:
        lower.start_task("R-S4", t.task_id)
    lower.handle_result("R-S4", result(r.tasks[0].task_id, "SUCCESS", "4.0.0", True, "", "T1", "n1"))
    lower.handle_result("R-S4", result(r.tasks[1].task_id, "SUCCESS", "4.0.0", True, "", "T2", "n2"))
    lower.handle_result("R-S4", result(r.tasks[2].task_id, "RETRYING", "", False, "TIMEOUT", "T3", "n3a"))
    lower.handle_result("R-S4", result(r.tasks[2].task_id, "RETRYING", "", False, "TIMEOUT", "T4", "n3b"))
    lower.handle_result("R-S4", result(r.tasks[2].task_id, "FAILED", "", False, "TIMEOUT", "T5", "n3c"))
    rr = lower.runs["R-S4"]
    states = " ".join(t.state for t in rr.tasks)
    check(rr.status == "DEGRADED", "下级切换单 DEGRADED", "status=" + rr.status + " states=" + states)
    check(rr.tasks[2].attempts == 2, "重试次数达到上限", "attempts=" + str(rr.tasks[2].attempts))

    lower.report_up(upper, "R-S4")
    check(upper.degraded_reports == 1, "上级收到 degraded 汇总",
          "degraded_reports=" + str(upper.degraded_reports))
    check(any(e.event_type == "child_status_reported" for e in upper.audit),
          "上级审计记录来源层级", "audit has child_status_reported")


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "all"
    print("OTA 管理框架最小闭环验证（Python 版）")
    scenarios = {
        "s1": scenario_s1, "s2": scenario_s2,
        "s3": scenario_s3, "s4": scenario_s4,
    }
    if arg == "all":
        for fn in scenarios.values():
            fn()
    elif arg in scenarios:
        scenarios[arg]()
    else:
        print("未知场景: " + arg + "（可选 s1/s2/s3/s4/all）")
        return 1
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (g_pass, g_fail))
    return 0 if g_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

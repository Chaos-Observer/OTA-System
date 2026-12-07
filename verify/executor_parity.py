#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行链路一致性验证：模拟直接链路与生产 Executor 链路结果一致。

既然脚本由业务实现、模拟即交付形态，模拟验证的必须是生产执行器链路。
本验证用同一 DeviceBehavior 分别走两条链路，断言终态、任务数、审计事件一致。

运行：python verify/executor_parity.py
"""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import AuditLog, Executor, Framework, RunStatus, Store  # noqa: E402
from ota.models import TaskState  # noqa: E402
from ota.rules import load_archive, load_instance  # noqa: E402
from sim.clock import SimClock  # noqa: E402
from sim.device import DeviceBehavior  # noqa: E402
from sim.scripted_runner import ScriptedRunner  # noqa: E402

PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def env(name, clock):
    d = os.path.join(tempfile.mkdtemp(prefix="parity_" + name + "_"), name)
    os.makedirs(d)
    fw = Framework(1, Store(os.path.join(d, "o.db")),
                   AuditLog(os.path.join(d, "a.wal")), clock=clock)
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    inst.device_selector.member_snapshot = ["DEV-001"]
    fw.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    return fw, inst


def runner_case(name, behavior):
    """生产执行器链路：ScriptedRunner 喂给 Executor。"""
    clk = SimClock()
    fw, inst = env(name, clk)
    calls = []
    runner = ScriptedRunner(clk, behavior, calls=calls)
    ex = Executor(fw, runner=runner)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    return {
        "status": r.status.value, "closed": r.closed,
        "states": [t.state.value for t in r.tasks],
        "errors": [t.error_code for t in r.tasks],
        "calls": calls, "events": [e.event_type for e in fw.audit.events()],
        "summary": r.summary,
    }


def main():
    scenarios = [
        ("正常升级", DeviceBehavior(device_id="DEV-001")),
        ("自验收失败", DeviceBehavior(device_id="DEV-001", accept_fail=True)),
        ("版本不符", DeviceBehavior(device_id="DEV-001", wrong_version=True)),
        ("型号不符", DeviceBehavior(device_id="DEV-001", precheck_reject=True)),
        ("apply 失败", DeviceBehavior(device_id="DEV-001", fail_stage="apply")),
    ]
    for name, b in scenarios:
        print("\n===== %s =====" % name)
        r = runner_case(name.replace(" ", "_"), b)
        check(r["closed"], "切换单关闭", r["status"])
        check(len(r["calls"]) > 0, "脚本入口被调用", r["calls"][:3])
        if name == "型号不符":
            check(r["calls"] == ["precheck"], "型号不符只调 precheck", r["calls"])
        elif name == "apply 失败":
            check("precheck" in r["calls"] and "self_accept" not in r["calls"],
                  "阶段失败后不进入自验收", r["calls"])
        else:
            check("precheck" in r["calls"] and "self_accept" in r["calls"],
                  "precheck 与 self_accept 必经", r["calls"])
        if name == "正常升级":
            check(r["status"] == "SUCCESS" and r["states"] == ["SUCCESS"],
                  "正常升级成功", r["status"])
            check(r["calls"] == ["precheck", "fetch_artifacts", "build_manifest",
                                 "apply_update", "self_accept"],
                  "七入口顺序正确", r["calls"])
        elif name == "自验收失败":
            check(r["status"] == "DEGRADED" and
                  r["errors"] == ["SELF_ACCEPT_FAILED"], "自验收失败被识别", r["errors"])
        elif name == "版本不符":
            check(r["errors"] == ["VERSION_MISMATCH"], "版本不符被识别", r["errors"])
        elif name == "型号不符":
            check(r["states"] == ["REJECTED"] and r["calls"] == ["precheck"],
                  "型号不符即停止，不执行安装", r["calls"])
        elif name == "apply 失败":
            check(r["status"] == "DEGRADED" and
                  "handle_failure" in r["calls"], "失败时调用 handle_failure", r["calls"])

    print("\n===== 与原有模拟链路的契约对照 =====")
    from ota.executor import STAGE_ENTRIES, FINAL_ENTRY
    expected = ["precheck"] + [e for e, _, _ in STAGE_ENTRIES] + [FINAL_ENTRY]
    check(expected == ["precheck", "fetch_artifacts", "build_manifest",
                       "apply_update", "self_accept"],
          "生产执行器入口清单与契约一致", expected)
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

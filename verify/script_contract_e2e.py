#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务脚本接入契约验证：目录校验、模拟描述加载、走生产执行器。

运行：python verify/script_contract_e2e.py
"""

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import (AuditLog, Executor, Framework, RunStatus, Store,  # noqa: E402
                 load_simulation, simulation_to_behavior, validate_script_dir)
from ota.rules import load_archive, load_instance  # noqa: E402
from sim.clock import SimClock  # noqa: E402
from sim.scripted_runner import ScriptedRunner  # noqa: E402

PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def make_dir(d, with_sim=True):
    os.makedirs(d, exist_ok=True)
    for e in ("precheck", "fetch_artifacts", "build_manifest", "apply_update",
              "self_accept", "handle_failure", "handle_rollback"):
        with open(os.path.join(d, e), "w", encoding="utf-8") as f:
            # 用带 shebang 的 Python 入口，而不是 @echo off 批处理：
            # 批处理只是 Windows 专属启动方式，在 Linux 上无法执行，
            # 拿它当"完整合法目录"的样本会让契约测试本身变成平台绑定的。
            f.write('#!/usr/bin/env python3\nprint("{}")\n')
    with open(os.path.join(d, "script.yaml"), "w", encoding="utf-8") as f:
        json.dump({"script_set_id": "s", "script_version": "1", "script_hash": "h",
                   "files": {}}, f)
    if with_sim:
        with open(os.path.join(d, "simulation.yaml"), "w", encoding="utf-8") as f:
            json.dump({"hw_model": "robot-mcu-v2", "accept_fail": True,
                       "stage_delay": 0.5, "fail_code": "E2001"}, f)


def main():
    import subprocess

    print("===== C1 脚本目录契约校验 =====")
    d = tempfile.mkdtemp(prefix="script_contract_")
    sd = os.path.join(d, "scripts")
    make_dir(sd)
    check(validate_script_dir(sd) == [], "完整目录通过校验", validate_script_dir(sd))
    os.remove(os.path.join(sd, "precheck"))
    errs = validate_script_dir(sd)
    check(any("precheck" in e for e in errs), "缺入口被拒", errs[:1])
    make_dir(sd)
    os.remove(os.path.join(sd, "script.yaml"))
    check(any("script.yaml" in e for e in validate_script_dir(sd)),
          "缺 script.yaml 被拒", "缺失")
    check(validate_script_dir(os.path.join(d, "none")) != [],
          "不存在的目录被拒", "缺失")

    print("\n===== C2 模拟描述加载与转换 =====")
    make_dir(sd)
    sim = load_simulation(sd)
    check(sim["accept_fail"] and sim["stage_delay"] == 0.5, "模拟描述可读", sim)
    b = simulation_to_behavior("DEV-001", sim)
    check(b.accept_fail and b.hw_model == "robot-mcu-v2" and
          b.fail_code == "E2001", "行为对象转换正确", b.accept_fail)

    print("\n===== C3 走生产执行器的模拟结果 =====")
    clk = SimClock()
    root = os.path.join(d, "state")
    os.makedirs(root)
    fw = Framework(1, Store(os.path.join(root, "o.db")),
                   AuditLog(os.path.join(root, "a.wal")), clock=clk)
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    inst.device_selector.member_snapshot = ["DEV-001"]
    fw.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    calls = []
    runner = ScriptedRunner(clk, b, calls=calls)
    ex = Executor(fw, runner=runner)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    check(r.status == RunStatus.DEGRADED and r.tasks[0].error_code == "SELF_ACCEPT_FAILED",
          "模拟描述驱动生产执行器得到预期失败", r.tasks[0].error_code)
    check("handle_failure" in calls, "失败时调用 handle_failure", calls)

    print("\n===== C4 CLI script-check =====")
    p = subprocess.run([sys.executable, "-m", "ota.cli", "script-check",
                        "--script-dir", sd], cwd=ROOT, capture_output=True, text=True)
    check(p.returncode == 0 and "校验通过" in p.stdout, "CLI 校验通过", p.stdout[:60])

    shutil.rmtree(d, ignore_errors=True)
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

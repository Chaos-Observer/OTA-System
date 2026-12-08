#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实子进程脚本链路验证（生产路径）。

此前所有执行验证都用 ScriptedRunner 在进程内伪造回传，`invoke_script`
（subprocess.run -> 脚本文件 -> stdout JSON）这条生产路径从未被覆盖。
本验证用默认 ScriptRunner 真正起子进程跑示例 MOCK 脚本集。

覆盖：七入口契约字段、完整升级链路、四类故障注入、超时、脚本缺失、
脚本输出非 JSON、回退单走 handle_rollback、时间戳单调。

运行：python verify/script_subprocess_e2e.py
"""

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import AuditLog, Executor, Framework, Store  # noqa: E402
from ota.rules import load_archive, load_instance  # noqa: E402
from ota.script_contract import (ENTRYPOINTS, RESULT_FIELDS,  # noqa: E402
                                 validate_script_dir)
from ota.scripts import invoke_script  # noqa: E402

PASS = FAIL = 0
SRC_SD = os.path.join(ROOT, "config", "scripts", "example-mcu", "1.0.0")
WORK = tempfile.mkdtemp(prefix="subproc_")


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def banner(code, title):
    print("\n===== %s %s =====" % (code, title))


def make_sd(name, sim=None):
    """复制示例脚本集到沙箱，按需改写 simulation.yaml。"""
    sd = os.path.join(WORK, name, "scripts")
    shutil.copytree(SRC_SD, sd)
    if sim is not None:
        base = {}
        p = os.path.join(sd, "simulation.yaml")
        try:
            with open(p, encoding="utf-8") as f:
                base = json.load(f)
        except (ValueError, OSError):
            base = {}
        base.update(sim)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False, indent=2)
    return sd


def env(name, sd, devices=("DEV-001",), timeout_sec=30):
    d = os.path.join(WORK, name)
    os.makedirs(d, exist_ok=True)
    fw = Framework(1, Store(os.path.join(d, "o.db")),
                   AuditLog(os.path.join(d, "a.wal")))
    inst = load_instance(os.path.join(ROOT, "config", "instances",
                                      "robot-mcu-v2.yaml"))
    inst.device_selector.member_snapshot = list(devices)
    inst.strategy.timeout_sec = timeout_sec
    fw.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config",
                                                     "manifests", fn)))
    ex = Executor(fw, script_dir=sd)      # 默认 ScriptRunner：真实子进程
    return fw, inst, ex


def ctx(task="T1", version="2.0.0", last=""):
    return {"task_id": task, "device_id": "DEV-001", "run_kind": "switch",
            "target_version": {"version": version}, "last_accepted_ts": last}


def s1():
    banner("S1", "七入口真实子进程调用：回传契约字段齐全")
    sd = make_sd("s1")
    errs = validate_script_dir(sd)
    check(errs == [], "脚本目录满足接入契约", errs or "无错误")
    missing = []
    for ep in ENTRYPOINTS:
        r = invoke_script(sd, ep, ctx(), timeout_sec=20)
        for f in RESULT_FIELDS:
            if f not in r or r[f] in ("", None):
                missing.append("%s 缺 %s" % (ep, f))
    check(not missing, "七个入口都回传 task_id/status/timestamp/nonce",
          missing or "全部齐全")
    stages = {}
    for ep in ENTRYPOINTS:
        r = invoke_script(sd, ep, ctx(), timeout_sec=20)
        stages[ep] = (r.get("status"), r.get("stage"), r.get("progress"))
    check(stages["precheck"][0] == "RUNNING" and stages["precheck"][2] == 0,
          "precheck 只上报型号不带终态", stages["precheck"])
    check(stages["fetch_artifacts"][1] == "fetch" and stages["fetch_artifacts"][2] == 20,
          "fetch 阶段名与进度正确", stages["fetch_artifacts"])
    check(stages["self_accept"][0] == "SUCCESS"
          and stages["self_accept"][1] == "accept",
          "self_accept 是唯一终态入口", stages["self_accept"])
    r = invoke_script(sd, "self_accept", ctx(), timeout_sec=20)
    check(r["current_version"] == "2.0.0"
          and r["self_accept_result"]["passed"] is True,
          "成功帧：版本等于目标且自验收通过",
          "%s / %s" % (r["current_version"], r["self_accept_result"]))


def s2():
    banner("S2", "生产 Executor + 真实子进程：完整升级链路")
    sd = make_sd("s2")
    fw, inst, ex = env("s2", sd)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    res = ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    check(r.closed and r.status.value == "SUCCESS", "切换单 SUCCESS 并关闭",
          "%s closed=%s" % (r.status.value, r.closed))
    check(all(t.state.value == "SUCCESS" for t in r.tasks), "任务全部成功",
          [t.state.value for t in r.tasks])
    check(len(res) > 0 and res[0].get("status") == "SUCCESS"
          and res[0].get("final_state") == "SUCCESS",
          "执行器返回结构化结果", res[:1])
    evs = [e.event_type for e in fw.audit.events()]
    check("run_created" in evs and fw.audit.chain_valid(),
          "审计事件齐全且哈希链有效", "%d 事件" % len(evs))
    fw.close()


def s3():
    banner("S3", "故障注入（真实子进程读 simulation.yaml）")
    cases = [
        ("型号不符", {"precheck_reject": True}, "precheck"),
        ("apply 失败", {"fail_stage": "apply"}, "apply"),
        ("自验收失败", {"accept_fail": True}, "accept"),
        ("版本不符", {"wrong_version": True}, "accept"),
    ]
    for name, sim, where in cases:
        tag = name.replace(" ", "_")
        sd = make_sd("s3_" + tag, sim)
        fw, inst, ex = env("s3_" + tag, sd)
        run = fw.create_run(inst.instance_id, "ops", "2.0.0")
        ex.execute_ready(run.run_id)
        r = fw.get_run(run.run_id)
        t = r.tasks[0]
        ok = r.closed and r.status.value != "SUCCESS"
        check(ok, "%s：切换单未判成功且已关闭" % name,
              "run=%s task=%s err=%s" % (r.status.value, t.state.value,
                                         t.error_code))
        if name == "型号不符":
            check(t.error_code == "PRECHECK_REJECTED",
                  "型号不符给出 PRECHECK_REJECTED", t.error_code)
        if name == "apply 失败":
            check(t.error_code == "DEVICE_FAIL",
                  "阶段失败透传脚本错误码", t.error_code)
        if name == "自验收失败":
            check(t.state.value == "WAIT_CONFIRM",
                  "自验收不通过进待确认", t.state.value)
        fw.close()


def s4():
    banner("S4", "脚本超时转合法失败帧（不卡 RUNNING）")
    sd = make_sd("s4", {"sleep_sec": 3})
    fw, inst, ex = env("s4", sd, timeout_sec=1)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    t = r.tasks[0]
    check("Timeout" in (t.error_code or "") or t.state.value != "RUNNING",
          "超时被转成失败帧而非卡住", "%s / %s" % (t.state.value, t.error_code))
    check(r.closed or t.state.value in ("FAILED", "WAIT_CONFIRM"),
          "切换单不悬空", "run=%s closed=%s" % (r.status.value, r.closed))
    fw.close()


def s5():
    banner("S5", "脚本缺失与输出非法")
    empty = os.path.join(WORK, "s5_empty")
    os.makedirs(empty, exist_ok=True)
    r = invoke_script(empty, "precheck", ctx(), timeout_sec=5)
    check(r["status"] == "FAILED" and r["error_code"] == "SCRIPT_NOT_FOUND",
          "入口缺失返回 SCRIPT_NOT_FOUND", r["error_code"])
    for f in RESULT_FIELDS:
        if f not in r:
            check(False, "失败帧也必须满足契约字段", "缺 %s" % f)
            break
    else:
        check(True, "失败帧也满足回传契约字段", "字段齐全")

    sd = make_sd("s5_bad")
    bad = os.path.join(sd, "precheck")
    with open(bad, "w", encoding="utf-8", newline="\n") as f:
        f.write("#!/usr/bin/env python3\n"
                "import sys\n"
                "sys.stdin.read()\n"
                "print('this is not json')\n")
    r = invoke_script(sd, "precheck", ctx(), timeout_sec=10)
    check(r["status"] == "FAILED" and r["error_code"],
          "输出非 JSON 被转成合法失败帧", r["error_code"])

    crash = os.path.join(sd, "fetch_artifacts")
    with open(crash, "w", encoding="utf-8", newline="\n") as f:
        f.write("#!/usr/bin/env python3\nimport sys; sys.exit(3)\n")
    r = invoke_script(sd, "fetch_artifacts", ctx(), timeout_sec=10)
    check(r["status"] == "FAILED" and r["error_code"],
          "脚本非零退出被转成合法失败帧", r["error_code"])


def s6():
    banner("S6", "回退单走 handle_rollback（真实子进程）")
    # 回退只允许在 DEGRADED/ABORTED 状态下发起，先用自验收失败造出 DEGRADED
    sd_fail = make_sd("s6_fail", {"accept_fail": True})
    sd_ok = make_sd("s6_ok")
    fw, inst, ex = env("s6", sd_fail)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    ex.execute_ready(run.run_id)
    base = fw.get_run(run.run_id)
    check(base.status.value == "DEGRADED", "先造出 DEGRADED 切换单",
          base.status.value)
    rb = fw.confirm_rollback(run.run_id, "boss")
    check(rb.kind == "rollback", "建出回退单", rb.kind)
    entries = []
    ex2 = Executor(fw, script_dir=sd_ok,
                   runner=_RecordingRunner(sd_ok, entries))
    ex2.execute_ready(rb.run_id)
    r = fw.get_run(rb.run_id)
    check("handle_rollback" in entries and "apply_update" not in entries,
          "回退单只调 handle_rollback，不重走 apply_update", entries)
    check(r.closed, "回退单关闭", "%s closed=%s" % (r.status.value, r.closed))
    fw.close()


class _RecordingRunner:
    """记录入口调用顺序，底层仍走真实子进程。"""

    def __init__(self, sd, sink):
        self.sd = sd
        self.sink = sink

    def run(self, script_dir, entrypoint, context, timeout_sec=60):
        self.sink.append(entrypoint)
        return invoke_script(self.sd, entrypoint, context, timeout_sec)


def s7():
    banner("S7", "时间戳单调：回传不早于已接受时间戳")
    sd = make_sd("s7")
    last = "2099-01-01T00:00:00+00:00"     # 故意超前，逼迫 MOCK 抬到 last 之后
    ts = []
    for _ in range(3):
        r = invoke_script(sd, "fetch_artifacts", ctx(last=last), timeout_sec=20)
        ts.append(r["timestamp"])
    check(all(t > last for t in ts), "回传时间戳不早于 last_accepted_ts", ts)
    check(ts == sorted(ts), "连续回传时间戳不倒退", ts)
    r = invoke_script(sd, "self_accept", ctx(last=""), timeout_sec=20)
    check(r["timestamp"], "正常时钟下也能生成时间戳", r["timestamp"])



def s8():
    banner("S8", "接入自检工具：能检出不合规脚本")
    from ota.rules import load_rule_template
    from ota.script_selftest import selftest_script_dir
    rules = load_rule_template(os.path.join(ROOT, "config", "rules.schema.yaml"))

    # 1) 合规的 MOCK 脚本集必须通过
    ok_sd = make_sd("s8_ok")
    r = selftest_script_dir(ok_sd, rules)
    check(r["ok"] and not r["errors"], "MOCK 脚本集通过自检",
          r["errors"] or "无错误")
    check(not r["hints"], "MOCK 脚本集无语义提示", r["hints"] or "无")

    # 2) 缺字段 + 状态非法 + nonce 空 + timestamp 不可解析
    bad = make_sd("s8_bad")
    with open(os.path.join(bad, "fetch_artifacts"), "w",
              encoding="utf-8", newline="\n") as f:
        f.write("#!/usr/bin/env python3\n"
                "import json,sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'task_id':'T','status':'DONE',"
                "'timestamp':'not-a-date','self_accept_result':{}}))\n")
    r = selftest_script_dir(bad, rules)
    joined = " | ".join(r["errors"])
    check(not r["ok"], "不合规脚本集自检不通过", joined[:120])
    check("状态非法" in joined, "检出非法状态", joined[:80])
    check("nonce" in joined, "检出幂等键缺失", joined[:80])
    check("timestamp" in joined, "检出时间戳不可解析", joined[:80])

    # 3) 时间戳倒退（timestamp_monotonic）
    mono = make_sd("s8_mono")
    with open(os.path.join(mono, "build_manifest"), "w",
              encoding="utf-8", newline="\n") as f:
        f.write("#!/usr/bin/env python3\n"
                "import json,sys\n"
                "ctx=json.load(sys.stdin)\n"
                "# 收到已接受时间戳后反而回传更早的时间戳（真正倒退）\n"
                "ts=('1999-01-01T00:00:00+00:00' if ctx.get('last_accepted_ts')"
                " else '2000-01-01T00:00:00+00:00')\n"
                "print(json.dumps({'task_id':ctx.get('task_id',''),"
                "'status':'RUNNING','timestamp':ts,"
                "'nonce':'n1','self_accept_result':{'passed':False},"
                "'current_version':''}))\n")
    r = selftest_script_dir(mono, rules)
    check(any("倒退" in e for e in r["errors"]),
          "检出时间戳倒退（会被框架按旧帧丢弃）",
          [e for e in r["errors"] if "倒退" in e][:1])

    # 4) 语义提示：SUCCESS 但版本不符 / 自验收未通过
    hint = make_sd("s8_hint", {"wrong_version": True})
    r = selftest_script_dir(hint, rules)
    check(r["ok"], "语义问题不算格式错误（不阻断接入）", r["errors"] or "无错误")
    check(any("VERSION_MISMATCH" in h for h in r["hints"]),
          "给出 VERSION_MISMATCH 语义提示", r["hints"][:1])

    hint2 = make_sd("s8_hint2", {"accept_fail": True})
    r = selftest_script_dir(hint2, rules)
    check(any("SELF_ACCEPT_FAILED" in h for h in r["hints"]),
          "给出 SELF_ACCEPT_FAILED 语义提示", r["hints"][:1])

    # 5) 目录结构不合规直接拦下
    empty = os.path.join(WORK, "s8_empty")
    os.makedirs(empty, exist_ok=True)
    r = selftest_script_dir(empty, rules)
    check(not r["ok"] and r["structure"],
          "目录结构不合规直接拦下", r["structure"][:2])

    # 6) CLI 出口码
    import subprocess
    p = subprocess.run([sys.executable, "-m", "ota.cli", "script-selftest",
                        "--script-dir", ok_sd], cwd=ROOT, capture_output=True,
                       text=True, timeout=180)
    check(p.returncode == 0, "CLI 自检通过返回 0", p.stdout.strip()[-80:])
    p = subprocess.run([sys.executable, "-m", "ota.cli", "script-selftest",
                        "--script-dir", bad], cwd=ROOT, capture_output=True,
                       text=True, timeout=180)
    check(p.returncode == 1, "CLI 自检不通过返回 1", p.stdout.strip()[-80:])

def main():
    for fn in (s1, s2, s3, s4, s5, s6, s7, s8):
        fn()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    shutil.rmtree(WORK, ignore_errors=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

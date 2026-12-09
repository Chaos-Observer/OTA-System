#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI 冒烟验证：26 个子命令的正常路径、错误路径、退出码与输出可读性。

此前 12 个命令（abort/approve/audit/cascade-report/dispatch/gc-versions/
reject/reload/report/resolve/run/tick）没有任何验证直接引用 —— 功能虽通过
Framework API 测过，但 CLI 层本身（参数解析、错误处理、退出码）是盲区，
`cmd_reload` 就曾因 Namespace 缺属性抛过异常。

运行：python verify/cli_smoke_e2e.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS = FAIL = 0
WORK = tempfile.mkdtemp(prefix="clismoke_")
TRACE = "Traceback (most recent call last)"


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def banner(code, title):
    print("\n===== %s %s =====" % (code, title))


def cli(args, stdin=None, timeout=120):
    p = subprocess.run([sys.executable, "-m", "ota.cli"] + args, cwd=ROOT,
                       input=stdin, capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def clean(rc, out, err):
    """成功且没有裸 Traceback。"""
    return rc == 0 and TRACE not in err and TRACE not in out


def friendly(rc, out, err):
    """失败但给出可读信息（不是裸异常）。"""
    return rc != 0 and TRACE not in err and TRACE not in out


def new_run_id(out):
    """只从“切换单 <id> 已创建”行取单号。

    建单失败时错误消息里会带上在途单号（如“实例配置已锁定，在途切换单: RUN-x”），
    不能当成新单号。
    """
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("切换单 ") and "已创建" in line:
            return line.split()[1]
    return ""


def main():
    state = os.path.join(WORK, "state")
    cfg = os.path.join(WORK, "config")
    os.makedirs(state)
    shutil.copytree(os.path.join(ROOT, "config"), cfg)
    sd = os.path.join(cfg, "scripts", "example-mcu", "1.0.0")
    base = ["--state-root", state, "--config-root", cfg]

    # ---------- S1 初始化与配置校验 ----------
    banner("S1", "init / plan / reload / script-check / script-selftest")
    rc, out, err = cli(["init"] + base)
    check(clean(rc, out, err) and "已注册实例" in out, "init 注册实例与版本档",
          out.strip()[:80])
    rc, out, err = cli(["plan"] + base)
    check(clean(rc, out, err), "plan 校验全部配置", out.strip()[:80])
    rc, out, err = cli(["reload"] + base)
    check(clean(rc, out, err), "reload 热加载配置", out.strip()[:80])
    rc, out, err = cli(["script-check", "--script-dir", sd] + base)
    check(clean(rc, out, err), "script-check 校验脚本目录", out.strip()[:80])
    rc, out, err = cli(["script-selftest", "--script-dir", sd] + base)
    check(clean(rc, out, err), "script-selftest 接入自检", out.strip()[-60:])

    # ---------- S2 建单与只读查询 ----------
    banner("S2", "run / status / dispatch / resolve / audit / tick")
    rc, out, err = cli(["run", "--instance", "inst-robot-mcu-v2",
                        "--operator", "ops", "--version", "2.0.0"] + base)
    check(clean(rc, out, err), "run 创建切换单", out.strip()[:80])
    rid = new_run_id(out)
    check(bool(rid), "从输出解析出切换单号", rid or out.strip()[:80])
    if not rid:
        return finish()

    rc, out, err = cli(["status", "--run", rid] + base)
    check(clean(rc, out, err), "status 查询切换单", out.strip()[:80])
    rc, out, err = cli(["dispatch", "--run", rid] + base)
    check(clean(rc, out, err), "dispatch 查询可调度任务", out.strip()[:80])
    rc, out, err = cli(["resolve", "--version-set", "vs-robot-mcu"] + base)
    check(clean(rc, out, err), "resolve 解析目标版本", out.strip()[:80])
    rc, out, err = cli(["audit", "--last", "5"] + base)
    check(clean(rc, out, err), "audit 查询审计链", out.strip()[:80])
    rc, out, err = cli(["tick"] + base)
    check(clean(rc, out, err), "tick 超时扫描", out.strip()[:80])

    # ---------- S3 回传链路 ----------
    banner("S3", "precheck / report / execute")
    tid = rid + "-T1"
    rc, out, err = cli(["precheck", "--run", rid, "--task", tid,
                        "--hw-model", "robot-mcu-v2",
                        "--allowed", "robot-mcu-v2,robot-mcu-v3"] + base)
    check(clean(rc, out, err), "precheck 前置校验", out.strip()[:80])

    rf = os.path.join(WORK, "result.json")
    with open(rf, "w", encoding="utf-8") as f:
        json.dump({"task_id": tid, "status": "RUNNING",
                   "timestamp": "2026-12-08T20:00:00+00:00",
                   "nonce": "smoke-1", "current_version": "2.0.0",
                   "self_accept_result": {"passed": False},
                   "log_ref": "smoke"}, f)
    rc, out, err = cli(["report", "--run", rid, "--result-file", rf] + base)
    check(clean(rc, out, err), "report 回传过程帧", out.strip()[:80])

    rc, out, err = cli(["approve", "--run", rid, "--operator", "boss"] + base)
    check(clean(rc, out, err), "approve 批准切换单", out.strip()[:80])
    rc, out, err = cli(["execute", "--run", rid, "--script-dir", sd,
                        "--owner", "smoke-exec"] + base)
    check(clean(rc, out, err), "execute 执行可调度任务", out.strip()[:80])

    # T1 由人工回传（precheck + report 路径），补一个终态帧让切换单关闭，
    # 否则实例锁会一直保持，后续建单全部被拒（这本身是正确行为）。
    fin = os.path.join(WORK, "final.json")
    with open(fin, "w", encoding="utf-8") as f:
        json.dump({"task_id": tid, "status": "SUCCESS",
                   "timestamp": "2026-12-08T20:05:00+00:00",
                   "nonce": "smoke-final", "current_version": "2.0.0",
                   "self_accept_result": {"passed": True},
                   "log_ref": "smoke"}, f)
    rc, out, err = cli(["report", "--run", rid, "--result-file", fin] + base)
    check(clean(rc, out, err), "report 回传终态帧", out.strip()[:80])
    rc, out, err = cli(["status", "--run", rid] + base)
    check("SUCCESS" in out, "切换单关闭并释放实例锁", out.strip()[:70])

    # ---------- S4 审计导出导入 / 级联 / 回收 ----------
    banner("S4", "audit-export / audit-import / cascade-report / gc-versions")
    ef = os.path.join(WORK, "batch.json")
    rc, out, err = cli(["audit-export", "--file", ef] + base)
    check(clean(rc, out, err) and os.path.isfile(ef), "audit-export 导出批次",
          out.strip()[:80])
    rc, out, err = cli(["audit-import", "--file", ef] + base)
    check(clean(rc, out, err), "audit-import 导入批次", out.strip()[:80])
    rc, out, err = cli(["cascade-report", "--run", rid, "--level", "2"] + base)
    check(clean(rc, out, err), "cascade-report 向上级上报", out.strip()[:80])
    rc, out, err = cli(["gc-versions", "--version-set", "vs-robot-mcu",
                        "--retain", "5"] + base)
    check(clean(rc, out, err), "gc-versions 回收旧版本档", out.strip()[:80])

    # ---------- S5 拒绝 / 中止 / 回退 ----------
    banner("S5", "reject / abort / rollback")
    # S3 已让切换单关闭、实例锁释放，这里可以直接建新单
    rc, out, err = cli(["run", "--instance", "inst-robot-mcu-v2",
                        "--operator", "ops", "--version", "2.0.0"] + base)
    rid2 = new_run_id(out)
    check(bool(rid2), "中止后可再建单", rid2 or out.strip()[:80])
    rc, out, err = cli(["reject", "--run", rid2, "--operator", "boss",
                        "--reason", "冒烟测试"] + base)
    check(clean(rc, out, err), "reject 拒绝切换单", out.strip()[:80])

    rc, out, err = cli(["run", "--instance", "inst-robot-mcu-v2",
                        "--operator", "ops", "--version", "2.0.0"] + base)
    rid3 = new_run_id(out)
    rc, out, err = cli(["abort", "--run", rid3, "--operator", "boss"] + base)
    check(clean(rc, out, err), "abort 中止切换单", out.strip()[:80])

    # rollback 只在 DEGRADED/ABORTED 可发起：abort 后的单应可回退
    rc, out, err = cli(["rollback", "--run", rid3, "--operator", "boss"] + base)
    check(rc == 0 or friendly(rc, out, err),
          "rollback 在 ABORTED 单上可执行或给出可读原因",
          out.strip()[:60] or err.strip()[:60])

    # ---------- S6 迁移包 ----------
    banner("S6", "bundle create / inspect / import")
    bp = os.path.join(state, "bundles", "smoke.tar.gz")
    rc, out, err = cli(["bundle", "create", "--instance", "inst-robot-mcu-v2",
                        "--output", bp] + base)
    check(clean(rc, out, err) and os.path.isfile(bp), "bundle create 打包",
          out.strip()[:80])
    rc, out, err = cli(["bundle", "inspect", "--bundle", bp] + base)
    check(clean(rc, out, err), "bundle inspect 校验", (out or err).strip()[:80])
    rc, out, err = cli(["bundle", "verify", "--bundle", bp] + base)
    check(clean(rc, out, err), "bundle verify 逐文件校验", (out or err).strip()[:80])
    dst = os.path.join(WORK, "imported")
    os.makedirs(dst, exist_ok=True)
    rc, out, err = cli(["bundle", "import", "--bundle", bp,
                        "--config-root", dst, "--state-root", state])
    check(clean(rc, out, err), "bundle import 精准导入", (out or err).strip()[:80])

    # ---------- S7 错误路径：可读且退出码正确 ----------
    banner("S7", "错误路径：可读消息 + 非零退出码")
    rc, out, err = cli(["status", "--run", "NOPE"] + base)
    check(friendly(rc, out, err), "未知切换单给人话", (out or err).strip()[:80])
    rc, out, err = cli(["run", "--instance", "inst-robot-mcu-v2"] + base)
    check(rc == 2, "缺必需参数退出码 2", "rc=%d" % rc)
    rc, out, err = cli(["run", "--instance", "inst-robot-mcu-v2",
                        "--operator", "o", "--version", "2.0.0",
                        "--rollout", "bogus"] + base)
    check(rc == 2, "非法枚举值退出码 2", "rc=%d" % rc)
    rc, out, err = cli(["script-check", "--script-dir", os.path.join(WORK, "nope")] + base)
    check(friendly(rc, out, err), "脚本目录不存在给出可读错误",
          (out or err).strip()[:80])
    rc, out, err = cli(["nosuchcmd"] + base)
    check(rc == 2, "未知子命令退出码 2", "rc=%d" % rc)
    rc, out, err = cli(["audit-import", "--file",
                        os.path.join(WORK, "missing.json")] + base)
    check(friendly(rc, out, err), "导入文件不存在给出可读错误",
          (out or err).strip()[:80])
    rc, out, err = cli(["precheck", "--run", "NOPE", "--task", "T",
                        "--hw-model", "m", "--allowed", "m"] + base)
    check(friendly(rc, out, err), "precheck 未知单给出可读错误",
          (out or err).strip()[:80])

    # ---------- S8 长驻命令只校验参数解析 ----------
    banner("S8", "serve / web 参数解析（不真正长驻）")
    rc, out, err = cli(["serve", "--help"] + base)
    check(rc == 0 and "--heartbeat-every" in out, "serve 参数完整", "rc=%d" % rc)
    rc, out, err = cli(["web", "--help"] + base)
    check(rc == 0 and "--writable" in out, "web 参数完整", "rc=%d" % rc)

    # ---------- S9 全命令 --help 可用 ----------
    banner("S9", "全部子命令 --help 可用")
    # 不再硬编码清单：从 build_parser() 枚举。v2.12.0 新增 audit-rotate 时这里
    # 没跟上，26 个命令只测了 25 个 —— 人工维护清单就一定会漏，改成自动枚举。
    sys.path.insert(0, ROOT)
    import argparse as _ap

    from ota.cli import build_parser
    parser = build_parser()
    subs = [a for a in parser._actions if isinstance(a, _ap._SubParsersAction)]
    cmds = sorted(subs[0].choices) if subs else []
    check(len(cmds) >= 26 and "audit-rotate" in cmds,
          "自动枚举到全部子命令", "%d 个" % len(cmds))
    bad = []
    for c in cmds:
        rc, out, err = cli([c, "--help"])
        if rc != 0 or TRACE in err:
            bad.append("%s(rc=%d)" % (c, rc))
    check(not bad, "%d 个子命令 --help 均正常（自动枚举）" % len(cmds),
          bad or "全部通过")

    return finish()


def finish():
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    shutil.rmtree(WORK, ignore_errors=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

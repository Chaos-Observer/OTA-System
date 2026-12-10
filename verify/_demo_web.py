# -*- coding: utf-8 -*-
"""起一个带演示数据的 Web 现场，用来看界面。

为什么不直接 `ota web --state-root <空目录>`：空库里只有配置校验能看，实例/版本档/
切换单/审计/运行监控全是空页，看不出东西。这个脚本用**生产 API** 播一批数据
（不伪造数据库），然后起服务。

    python verify/_demo_web.py                 # 播种 + 前台起服务（Ctrl-C 结束）
    python verify/_demo_web.py --reset         # 丢掉旧演示数据重新播
    python verify/_demo_web.py --port 18800
    python verify/_demo_web.py --seed-only     # 只播种不起服务

数据落在 `.demo-state/`（已 gitignore），配置用仓库自带 `config/` 的**副本**
（`.demo-state/config/`）。用副本而不是原件：演示里会在界面上改设置、删实例、删版本档，
直接写仓库那份 `config/` 会把演示操作混进下一次提交。
文件名以 `_` 开头是刻意的：`verify/[!_]*.py` 的自动发现（CI 与本地全量回归）
会跳过它 —— 否则它会被当成验证脚本执行，然后阻塞在起服务上。

演示数据覆盖各页面该有的东西：

    实例      2 个（一个 3 台成员、一个 2 台），其中一个有运行中切换单 → 显示锁定
    版本档    2 个已发布版本（1.0.0 / 2.0.0），可解析、可发布、可 GC
    切换单    4 个：全部成功(已关闭) / 单台失败(已关闭 DEGRADED) / 待确认 / 在途
    审计      跨段：主动封存一次，于是「本段 N / 全部 M」有真分母可看
    运行监控  一个被领取的任务租约、一个可调度任务
"""
import argparse
import copy
import io
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import AuditLog, Framework, Store                      # noqa: E402
from ota.models import RunStatus, ScriptResult, TaskState       # noqa: E402
from ota.rules import load_archive, load_instance               # noqa: E402

STATE = os.path.join(ROOT, ".demo-state")
SRC_CONFIG = os.path.join(ROOT, "config")
CONFIG = os.path.join(STATE, "config")
HW = "robot-mcu-v2"
ALLOWED = ["robot-mcu-v2", "robot-mcu-v3"]
_seq = [0]


def res(task_id, status, version, passed=True, **kw):
    _seq[0] += 1
    return ScriptResult(task_id=task_id, status=status, current_version=version,
                        self_accept_result={"passed": passed},
                        timestamp="2026-12-10T09:%02d:%02d" % divmod(_seq[0], 60),
                        nonce="demo-%d" % _seq[0], **kw)


def _instance(instance_id, device_ids, target="1.0.0"):
    """同一份 yaml 派生出另一个实例：设备型号不变（否则兼容性矩阵会拒单），
    只换 instance_id 与成员清单 —— 相当于两条产线跑同一型号设备。"""
    inst = copy.deepcopy(
        load_instance(os.path.join(CONFIG, "instances", "robot-mcu-v2.yaml")))
    inst.instance_id = instance_id
    # 成员清单在 device_selector.member_snapshot 上，不是 Instance 的直接字段
    inst.device_selector.member_snapshot = list(device_ids)
    inst.target_version_ptr.version = target
    return inst


def seed(reset=False):
    if reset and os.path.isdir(STATE):
        shutil.rmtree(STATE, ignore_errors=True)
        print("已清空旧的演示状态")
    os.makedirs(STATE, exist_ok=True)
    # 配置副本：演示里会改设置/删实例，不能动仓库那份
    if not os.path.isdir(CONFIG):
        shutil.copytree(SRC_CONFIG, CONFIG)
    db = os.path.join(STATE, "ota.db")
    wal = os.path.join(STATE, "audit.wal")
    if os.path.exists(db):
        print("复用已有演示数据（想重播加 --reset）")
        return

    fw = Framework(1, Store(db), AuditLog(wal), node_id="L1")
    try:
        # ---- 实例：两个，成员数不同，便于看筛选与"锁定" ----
        fw.register_instance(_instance("inst-robot-mcu-v2",
                                       ["DEV-001", "DEV-002", "DEV-003"]))
        fw.register_instance(_instance("inst-line-b-arm", ["DEV-101", "DEV-102"]))
        print("实例 2 个")

        # ---- 版本档：两个已发布 ----
        for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
            fw.publish_archive(load_archive(os.path.join(CONFIG, "manifests", fn)))
        print("版本档 2 个")

        # ---- 切换单 1：全部成功，已关闭 ----
        r1 = fw.create_run("inst-robot-mcu-v2", "zhang.ops", "2.0.0")
        for t in [x.task_id for x in r1.tasks]:
            fw.precheck(r1.run_id, t, HW, ALLOWED)
            fw.handle_result(r1.run_id, res(t, "SUCCESS", "2.0.0"))
        print("切换单 %s 全部成功" % r1.run_id)

        # ---- 切换单 2：单台型号不符 → DEGRADED 关闭，留一条 REJECTED 可看 ----
        r2 = fw.create_run("inst-line-b-arm", "li.ops", "2.0.0")
        t2 = [x.task_id for x in r2.tasks]
        fw.precheck(r2.run_id, t2[0], "robot-mcu-v2", ALLOWED)
        fw.handle_result(r2.run_id, res(t2[0], "SUCCESS", "2.0.0"))
        fw.precheck(r2.run_id, t2[1], "robot-mcu-v9", ALLOWED)   # 型号不符
        print("切换单 %s 单台 REJECTED（DEGRADED 关闭）" % r2.run_id)

        # ---- 切换单 3：自验收不过 → WAIT_CONFIRM，需要人工处理 ----
        r3 = fw.create_run("inst-robot-mcu-v2", "wang.ops", "2.0.0")
        t3 = [x.task_id for x in r3.tasks]
        fw.precheck(r3.run_id, t3[0], HW, ALLOWED)
        fw.handle_result(r3.run_id, res(t3[0], "SUCCESS", "2.0.0", passed=False))
        print("切换单 %s 待确认" % r3.run_id)

        # ---- 切换单 4：在途（保持不关闭），并留一条被领取的租约 ----
        # 换第二个实例：r3 是"待确认"，仍锁着 inst-robot-mcu-v2（G9 执行期锁定），
        # 同一实例不能再建单。这正好也让两个实例都处于锁定态，实例页看得出来。
        r4 = fw.create_run("inst-line-b-arm", "zhang.ops", "2.0.0")
        t4 = [x.task_id for x in r4.tasks]
        fw.precheck(r4.run_id, t4[0], HW, ALLOWED)
        fw.handle_result(r4.run_id, res(t4[0], "SUCCESS", "2.0.0"))
        if len(t4) > 1:
            fw.claim_task(r4.run_id, t4[1], "executor-01", ttl_sec=900)
        print("切换单 %s 在途（含 1 条租约）" % r4.run_id)

        # ---- 少量手工事件：让审计列表有多种类型，便于看中文映射 ----
        # append_audit(event_type, actor, payload) —— 没有 target 参数，
        # 目标信息写进 payload（审计页的"摘要"列就是从 payload 里挑字段拼的）
        fw.append_audit("config_reloaded", "zhang.ops",
                        {"scope": "config", "files": 3})
        fw.append_audit("script_selftest_run", "li.ops",
                        {"script_set": "scripts-mcu-v2", "version": "1.0.0",
                         "entries": 7})
        fw.append_audit("notify_failed", "system",
                        {"channel": "webhook", "reason": "连接超时"})

        # ---- 封存一段：制造「本段 N / 全部 M」的真分母 ----
        ok = fw.audit.rotate_now()
        fw.append_audit("run_created", "system",
                        {"note": "封存后写入的事件", "phase": "after-rotate"})
        print("审计封存：%s，当前共 %d 条 / %d 段" % (
            "已封存" if ok else "跳过", fw.audit.total_events(),
            fw.audit.sealed_segments() + 1))
    finally:
        fw.store.close()


def main():
    ap = argparse.ArgumentParser(description="演示用 Web 现场")
    ap.add_argument("--port", type=int, default=18800)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--reset", action="store_true", help="清空旧演示数据重新播种")
    ap.add_argument("--seed-only", action="store_true")
    args = ap.parse_args()

    seed(reset=args.reset)
    if args.seed_only:
        print("状态目录：%s" % STATE)
        return 0

    cmd = [sys.executable, "-m", "ota.cli", "web",
           "--host", args.host, "--port", str(args.port),
           "--state-root", STATE, "--config-root", CONFIG,
           "--writable", "--node", "L1", "--level", "1"]
    print("\n启动 %s:%d  （可写模式，会记录审计）" % (args.host, args.port))
    print("浏览器打开 http://%s:%d/" % (args.host, args.port))
    print("Ctrl-C 结束；数据留在 %s\n" % STATE)
    os.chdir(ROOT)
    os.execv(sys.executable, cmd)


if __name__ == "__main__":
    sys.exit(main())

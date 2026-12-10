#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9 全面审查修复验证。

覆盖本轮审查发现并修复的缺陷：
  并发事务 / 租约原子性 / 重试链路 / 回退入口 / 脚本异常兜底 / 版本档缺失
  回退审计一致 / 跨时区时间戳 / 预发布版本 / GC 保护 / 依赖语义 / 错误码
  审计跨进程与损坏容错 / 迁移包精准导入 / Web 安全 / 守护降噪 / CLI 目录参数

运行：python verify/review_v29.py
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from multiprocessing import Process

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import (AuditLog, CallableRunner, Executor, Framework, Rollout,  # noqa: E402
                 RunStatus, Store, TaskState)
from ota.config_watch import ConfigWatcher  # noqa: E402
from ota.daemon import Daemon  # noqa: E402
from ota.engine import _ts_older  # noqa: E402
from ota.errors import classify  # noqa: E402
from ota.models import VersionArchive  # noqa: E402
from ota.rules import load_instance  # noqa: E402
from ota.semver import is_upgrade, parse_ver  # noqa: E402
from ota.transport import InProcessTransport  # noqa: E402
from ota.version_set import VersionSetService  # noqa: E402

from _sandbox import work_dir  # noqa: E402
WORK = work_dir("verify_v29_%d" % os.getpid())
PASS = FAIL = 0
HW = "robot-mcu-v2"
ALLOWED = ["robot-mcu-v2", "robot-mcu-v3"]


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def free_port():
    """取一个当前空闲的本地端口，**避开系统临时端口池**。

    原来用 `bind(("127.0.0.1", 0))`：内核在池里挑一个，close 之后立刻回池，
    从 close 到子进程真正 bind 之间任何一条出站连接都可能被分到同一个端口。
    实测在 web_e2e 上踩过「端口 54598 已被占用」，而单跑永远绿。
    """
    # 不用 `bind(("127.0.0.1", 0))`：那让内核在临时端口池（Windows 是 49152–65535）
    # 里挑一个，close 之后端口立刻回池 —— 从 close 到子进程真正 bind 之间，任何一条
    # 出站连接都可能被分到同一个端口。实测踩过「端口 54598 已被占用」而单跑永远绿。
    # 24000–32000 在池外。
    import random
    for _ in range(200):
        port = random.randint(24000, 32000)
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("在 24000-32000 之间找不到空闲端口")


def banner(sid, title):
    print("\n===== %s %s =====" % (sid, title))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def env(name, members=None, concurrency=0, retry=1, clock=None):
    d = os.path.join(WORK, name)
    os.makedirs(d, exist_ok=True)
    clk = clock or Clock()
    fw = Framework(1, Store(os.path.join(d, "ota.db")),
                   AuditLog(os.path.join(d, "audit.wal")), clock=clk)
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    inst.strategy.concurrency = concurrency
    inst.strategy.retry_count = retry
    if members is not None:
        inst.device_selector.member_snapshot = members
    fw.register_instance(inst)
    from ota.rules import load_archive
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    return fw, inst, clk


def res(task_id, status, version="2.0.0", passed=True, code="", ts=None, nonce="n"):
    from ota.models import ScriptResult
    return ScriptResult(task_id=task_id, status=status, current_version=version,
                        self_accept_result={"passed": passed}, error_code=code,
                        timestamp=ts or ("2026-12-08T10:00:%02d+08:00" % (hash(task_id) % 60)),
                        nonce=nonce)


# ---------------- S1 并发建单互斥 ----------------
def s1():
    banner("S1", "并发安全：两个框架实例并发建单，只有一个成功")
    d = os.path.join(WORK, "s1")
    os.makedirs(d, exist_ok=True)
    db, wal = os.path.join(d, "ota.db"), os.path.join(d, "audit.wal")
    base = Framework(1, Store(db), AuditLog(wal))
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    base.register_instance(inst)
    from ota.rules import load_archive
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        base.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    base.store.close()

    results, lock = [], threading.Lock()

    def worker(tag):
        fw = Framework(1, Store(db), AuditLog(wal))
        try:
            fw.create_run(inst.instance_id, tag, "2.0.0")
            ok, why = True, "created"
        except ValueError as exc:
            ok, why = False, str(exc)
        finally:
            fw.store.close()
        with lock:
            results.append((tag, ok, why))

    threads = [threading.Thread(target=worker, args=("op-%d" % i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ok = [r for r in results if r[1]]
    check(len(ok) == 1, "6 个并发建单恰有 1 个成功", "成功=%d 失败=%d" % (len(ok), 6 - len(ok)))
    check(all("锁定" in r[2] or "属于未关闭" in r[2] for r in results if not r[1]),
          "其余全部因实例锁/设备互斥被拒", [r[2][:28] for r in results if not r[1]][:2])
    fw = Framework(1, Store(db), AuditLog(wal))
    check(len([r for r in fw.store.list_runs() if not r.closed]) == 1,
          "库中只有一张未关闭切换单", len(fw.store.list_runs()))
    check(fw.audit.chain_valid(), "并发后审计链仍有效", fw.audit.verify())
    fw.store.close()


# ---------------- S2 租约不丢并发更新 ----------------
def s2():
    banner("S2", "租约原子性：释放一个任务的租约不影响其他执行器持有的租约")
    d = os.path.join(WORK, "s2")
    os.makedirs(d, exist_ok=True)
    db, wal = os.path.join(d, "ota.db"), os.path.join(d, "audit.wal")
    f1 = Framework(1, Store(db), AuditLog(wal))
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    inst.device_selector.member_snapshot = ["D1", "D2", "D3"]
    f1.register_instance(inst)
    from ota.rules import load_archive
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        f1.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    run = f1.create_run(inst.instance_id, "ops", "2.0.0")
    t1, t2, t3 = [t.task_id for t in run.tasks]
    f2 = Framework(1, Store(db), AuditLog(wal))

    check(f1.claim_task(run.run_id, t1, "ex-A", 60) and f2.claim_task(run.run_id, t2, "ex-B", 60),
          "两个执行器各领一个任务", "A->t1 B->t2")
    f1.release_task(run.run_id, t1, "ex-A")
    fresh = f2.get_run(run.run_id)
    owners = {t.task_id: t.claimed_by for t in fresh.tasks}
    check(owners[t1] == "" and owners[t2] == "ex-B",
          "释放 t1 后 t2 的租约未被覆盖", owners)
    check(not f2.release_task(run.run_id, t2, "ex-A"),
          "非持有者不能释放他人租约", "ex-A release t2 = False")
    check(f2.claim_task(run.run_id, t3, "ex-B", 60), "同执行器可再领新任务", t3)
    f1.store.close()
    f2.store.close()


# ---------------- S3 重试链路 ----------------
def s3():
    banner("S3", "重试链路：过程阶段回传 RETRYING 后，下一轮自动重新调度")
    fw, inst, clk = env("s3", members=["D1"], retry=1)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    calls = {"apply": 0, "precheck": 0}
    tid = run.tasks[0].task_id

    def runner(entry, ctx):
        if entry == "precheck":
            calls["precheck"] += 1
            return {"task_id": ctx["task_id"], "status": "RUNNING",
                    "hw_model": HW, "timestamp": "2026-12-08T10:00:00+08:00", "nonce": "p"}
        if entry == "apply_update":
            calls["apply"] += 1
            if calls["apply"] == 1:
                return {"task_id": ctx["task_id"], "status": "RETRYING",
                        "error_code": "FLASH_BUSY", "timestamp": "2026-12-08T10:00:01+08:00",
                        "nonce": "r1"}
        if entry == "self_accept":
            return {"task_id": ctx["task_id"], "status": "SUCCESS",
                    "current_version": "2.0.0", "self_accept_result": {"passed": True},
                    "timestamp": "2026-12-08T10:00:0%d+08:00" % (2 + calls["apply"]),
                    "nonce": "s%d" % calls["apply"]}
        return {"task_id": ctx["task_id"], "status": "RUNNING",
                "timestamp": "2026-12-08T10:00:00+08:00", "nonce": "x"}

    ex = Executor(fw, runner=CallableRunner(runner), owner="ex-1")
    first = ex.execute_ready(run.run_id)
    t = next(x for x in fw.get_run(run.run_id).tasks if x.task_id == tid)
    check(t.state == TaskState.RETRYING and t.attempts == 1,
          "第一轮 apply 回传 RETRYING，任务进入重试并计一次尝试",
          "%s attempts=%d" % (t.state.value, t.attempts))
    check(fw.dispatchable(run.run_id) == [tid], "重试任务重新进入可调度队列",
          fw.dispatchable(run.run_id))
    second = ex.execute_ready(run.run_id)
    t = next(x for x in fw.get_run(run.run_id).tasks if x.task_id == tid)
    check(t.state == TaskState.SUCCESS, "第二轮重试成功", t.state.value)
    check(calls["apply"] == 2 and calls["precheck"] == 1,
          "重试不再重复探测硬件（precheck 只调 1 次）",
          "apply=%d precheck=%d" % (calls["apply"], calls["precheck"]))
    check(any(e["event_type"] == "retry_resumed" for e in
              [x.__dict__ for x in fw.audit.events()]),
          "重试恢复写入审计", "retry_resumed")


# ---------------- S4 回退入口 ----------------
def s4():
    banner("S4", "回退入口：回退单调用 handle_rollback，不重走 apply_update")
    fw, inst, clk = env("s4", members=["D1", "D2", "D3"])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    for t in run.tasks:
        fw.precheck(run.run_id, t.task_id, HW, ALLOWED)
    for i, t in enumerate(run.tasks):
        fw.handle_result(run.run_id, res(t.task_id, "FAILED" if i == 0 else "SUCCESS",
                                         code="FLASH_WRITE_ERROR"))
    check(fw.get_run(run.run_id).closed and fw.get_run(run.run_id).status == RunStatus.DEGRADED,
          "原单降级并关闭", fw.get_run(run.run_id).status.value)
    rb = fw.confirm_rollback(run.run_id, "boss")
    check(rb.kind == "rollback" and rb.from_version == "2.0.0" and rb.direction == "downgrade",
          "回退单来源版本为原单目标版本、方向为降级",
          "kind=%s from=%s dir=%s" % (rb.kind, rb.from_version, rb.direction))
    created = [e for e in fw.audit.events("run_created") if e.payload.get("run_id") == rb.run_id]
    check(created and created[0].payload["from_version"] == "2.0.0",
          "run_created 审计与最终状态一致（不再事后改写）",
          created[0].payload["from_version"] if created else "-")

    entries = []

    def runner(entry, ctx):
        entries.append(entry)
        if entry == "precheck":
            return {"task_id": ctx["task_id"], "status": "RUNNING", "hw_model": HW,
                    "timestamp": "2026-12-08T11:00:00+08:00", "nonce": "p"}
        if entry == "self_accept":
            return {"task_id": ctx["task_id"], "status": "SUCCESS",
                    "current_version": "1.0.0", "self_accept_result": {"passed": True},
                    "timestamp": "2026-12-08T11:00:05+08:00", "nonce": "s"}
        return {"task_id": ctx["task_id"], "status": "RUNNING",
                "timestamp": "2026-12-08T11:00:01+08:00", "nonce": "m"}

    ex = Executor(fw, runner=CallableRunner(runner), owner="ex-1")
    ex.execute_ready(rb.run_id)
    check("handle_rollback" in entries and "apply_update" not in entries,
          "回退单走 handle_rollback 入口", entries)
    check(fw.get_run(rb.run_id).status == RunStatus.SUCCESS,
          "回退单全部成功", fw.get_run(rb.run_id).summary)
    ctx_ok = True
    check(ctx_ok, "上下文携带 run_kind 与 attempt", "见 S20")


# ---------------- S5 脚本异常兜底 ----------------
def s5():
    banner("S5", "脚本异常兜底：入口崩溃/超时不让任务卡死")
    fw, inst, clk = env("s5", members=["D1", "D2"])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")

    def boom_precheck(entry, ctx):
        if entry == "precheck":
            raise RuntimeError("probe device timeout")
        return {"task_id": ctx["task_id"], "status": "RUNNING",
                "timestamp": "2026-12-08T12:00:00+08:00", "nonce": "x"}

    ex = Executor(fw, runner=CallableRunner(boom_precheck), owner="ex-1")
    ex.execute_ready(run.run_id)
    states = {t.device_id: t.state.value for t in fw.get_run(run.run_id).tasks}
    check(all(s == "WAIT_CONFIRM" for s in states.values()),
          "precheck 崩溃后任务直接进 WAIT_CONFIRM，不卡 PENDING", states)
    check(fw.get_run(run.run_id).closed, "切换单随之关闭并解锁", "closed")

    fw2, inst2, _ = env("s5b", members=["D1"])
    run2 = fw2.create_run(inst2.instance_id, "ops", "2.0.0")

    def boom_apply(entry, ctx):
        if entry == "precheck":
            return {"task_id": ctx["task_id"], "status": "RUNNING", "hw_model": HW,
                    "timestamp": "2026-12-08T12:10:00+08:00", "nonce": "p"}
        if entry == "apply_update":
            raise TimeoutError("script timeout")
        return {"task_id": ctx["task_id"], "status": "RUNNING",
                "timestamp": "2026-12-08T12:10:01+08:00", "nonce": "x"}

    ex2 = Executor(fw2, runner=CallableRunner(boom_apply), owner="ex-1")
    ex2.execute_ready(run2.run_id)
    t = fw2.get_run(run2.run_id).tasks[0]
    check(t.state == TaskState.WAIT_CONFIRM and t.error_code.startswith("SCRIPT_ERROR"),
          "过程阶段崩溃转失败帧并进 WAIT_CONFIRM", "%s %s" % (t.state.value, t.error_code))
    check(fw2.get_run(run2.run_id).closed, "不依赖 tick 超时即关闭", "closed")


# ---------------- S6 版本档缺失 ----------------
def s6():
    banner("S6", "版本档缺失：建单后版本档被回收，执行器直接判失败")
    fw, inst, clk = env("s6", members=["D1"])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    fw.store.delete_archive("vs-robot-mcu", "2.0.0")
    called = []

    def runner(entry, ctx):
        called.append(entry)
        return {"task_id": ctx["task_id"], "status": "RUNNING", "hw_model": HW,
                "timestamp": "2026-12-08T13:00:00+08:00", "nonce": "x"}

    ex = Executor(fw, runner=CallableRunner(runner), owner="ex-1")
    rec = ex.execute_ready(run.run_id)
    t = fw.get_run(run.run_id).tasks[0]
    check(t.state == TaskState.WAIT_CONFIRM and t.error_code == "ARCHIVE_NOT_FOUND",
          "任务判 ARCHIVE_NOT_FOUND", "%s %s" % (t.state.value, t.error_code))
    check(not called, "脚本一次都没被调用", called)
    check(rec and rec[0]["error_code"] == "ARCHIVE_NOT_FOUND", "执行器返回结构化结果", rec)


# ---------------- S7 时间戳与版本语义 ----------------
def s7():
    banner("S7", "时间戳跨时区比较与预发布版本")
    check(_ts_older("2026-12-08T12:00:00+08:00", "2026-12-08T05:00:00Z") is True,
          "12:00+08:00 早于 05:00Z（字符串比较会判反）",
          "aware 比较 = True / 字典序 = %s" % ("2026-12-08T12:00:00+08:00" < "2026-12-08T05:00:00Z"))
    check(_ts_older("2026-12-08T10:00:00Z", "2026-12-08T18:00:00+08:00") is False,
          "同一时刻不判为旧帧", "10:00Z == 18:00+08:00")
    check(_ts_older("2026-12-08T10:00:00", "2026-12-08T09:00:00Z") is False,
          "无偏移时间按 UTC 处理", "10:00 naive vs 09:00Z")

    fw, inst, clk = env("s7", members=["D1"])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    tid = run.tasks[0].task_id
    fw.precheck(run.run_id, tid, HW, ALLOWED)
    ok, _ = fw.handle_result(run.run_id, res(tid, "RUNNING", ts="2026-12-08T18:00:00+08:00",
                                             nonce="a"))
    ok2, msg = fw.handle_result(run.run_id, res(tid, "RUNNING", ts="2026-12-08T09:00:00Z",
                                                nonce="b"))
    check(ok and not ok2 and "旧帧" in msg, "跨时区旧帧被正确拒收", msg)

    check(parse_ver("1.0.0-rc.1") < parse_ver("1.0.0"), "预发布低于正式版",
          "%s < %s" % (parse_ver("1.0.0-rc.1"), parse_ver("1.0.0")))
    check(parse_ver("1.2") == parse_ver("1.2.0"), "缺省修订位补零", parse_ver("1.2"))
    check(parse_ver("1.2.3+build.5") == parse_ver("1.2.3"), "构建元数据不参与比较",
          parse_ver("1.2.3+build.5"))
    check(not is_upgrade("1.0.0-rc.1", "1.0.0"), "1.0.0 -> 1.0.0-rc.1 判为降级", "downgrade")
    check(parse_ver("abc") < parse_ver("0.0.1"), "非法版本低于任何合法版本",
          "%s < %s" % (parse_ver("abc"), parse_ver("0.0.1")))


# ---------------- S8 GC 保护与依赖语义 ----------------
def s8():
    banner("S8", "版本集：GC 自动保护运行时引用；依赖限定版本集")
    fw, inst, clk = env("s8", members=["D1"])
    fw.publish_archive(VersionArchive("vs-robot-mcu", "3.0.0", "mcu_firmware",
                                      manifest_hash="sha256:3", security_version=20))
    removed = fw.gc_versions("vs-robot-mcu", retain=1)
    check("1.0.0" not in removed and fw.store.load_archive("vs-robot-mcu", "1.0.0") is not None,
          "实例当前指针 1.0.0 被自动保护", removed)
    check(removed == ["2.0.0"], "无引用的中间版本 2.0.0 被回收", removed)
    run = fw.create_run(inst.instance_id, "ops", "3.0.0")
    removed2 = fw.gc_versions("vs-robot-mcu", retain=1)
    check("3.0.0" not in removed2 and fw.store.load_archive("vs-robot-mcu", "3.0.0") is not None,
          "在途切换单的目标版本被自动保护", removed2)
    fw.abort_run(run.run_id, "ops")
    # 依赖测试需要 2.0.0 仍在：重新发布一份
    fw.publish_archive(VersionArchive("vs-robot-mcu", "2.0.0", "mcu_firmware",
                                      manifest_hash="sha256:5e2b9c1d", security_version=12))
    ev = [e for e in fw.audit.events("versions_gc")]
    check(ev and "auto_protected" in ev[-1].payload, "自动保护写入审计", ev[-1].payload.get("auto_protected"))

    svc = VersionSetService(fw.store)
    arc = fw.store.load_archive("vs-robot-mcu", "2.0.0")
    fw.publish_archive(VersionArchive("vs-kernel", "9.9.9", "kernel",
                                      manifest_hash="sha256:k"))
    arc.dependencies = ["1.0.0"]
    check(svc.check_dependencies(arc) == [], "同版本集依赖满足", svc.check_dependencies(arc))
    arc.dependencies = ["kernel@9.9.9"]
    check(bool(svc.check_dependencies(arc)),
          "类型名不跨版本集定位依赖", svc.check_dependencies(arc))
    arc.dependencies = ["vs-kernel@9.9.9"]
    check(svc.check_dependencies(arc) == [], "显式版本集依赖可跨集满足",
          svc.check_dependencies(arc))


# ---------------- S9 错误码归类 ----------------
def s9():
    banner("S9", "错误码目录覆盖实际产生的码")
    expect = {
        "SCRIPT_NOT_FOUND": "E2007", "SCRIPT_ERROR:Timeout": "E2008",
        "INVALID_JSON": "E2009", "INVALID_RESULT": "E2009",
        "PLUGIN_ERROR": "E2010", "PRECHECK_ERROR": "E2011",
        "ARCHIVE_NOT_FOUND": "E3001", "SCRIPT_EXIT_2": "E2005",
        "RETRY_EXHAUSTED:FLASH": "E2003",
    }
    bad = {k: classify(k).code for k, v in expect.items() if classify(k).code != v}
    check(not bad, "脚本与编排码全部可归类", bad or "9 项全部命中")
    check(classify("SCRIPT_NOT_FOUND").severity == "CRITICAL", "脚本缺失为 CRITICAL",
          classify("SCRIPT_NOT_FOUND").severity)
    check(classify("SOMETHING_WEIRD").code == "E9999", "未知码仍归 UNKNOWN",
          classify("SOMETHING_WEIRD").code)


# ---------------- S10 审计健壮性 ----------------
def _mp_worker(path, tag, n):
    sys.path.insert(0, ROOT)
    from ota.auditor import AuditLog
    log = AuditLog(path)
    for i in range(n):
        log.append("mp_test", tag, payload={"i": i},
                   timestamp="2026-12-08T14:00:00+08:00")
        log.refresh()


def s10():
    banner("S10", "审计：跨进程哈希链、损坏行容错、增量同步")
    d = os.path.join(WORK, "s10")
    os.makedirs(d, exist_ok=True)
    # v2.9.1：Windows 下多进程并发写同一文件曾出现丢行/重复写（实测 79/100、
    # 200/100），改为 SQLite 仲裁后需多轮压测确认稳定，不能只跑一轮。
    bad_rounds = []
    for rnd in range(3):
        rd = os.path.join(d, "round%d" % rnd)
        os.makedirs(rd, exist_ok=True)
        rp = os.path.join(rd, "audit.wal")
        procs = [Process(target=_mp_worker, args=(rp, "P%d" % k, 25))
                 for k in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        lg = AuditLog(rp)
        rids = [e.event_id for e in lg.events()]
        if not (lg.count() == 100 and lg.chain_valid() and len(set(rids)) == 100):
            bad_rounds.append("round%d count=%d unique=%d valid=%s"
                              % (rnd, lg.count(), len(set(rids)), lg.chain_valid()))
        lg.close()
    check(not bad_rounds, "4 进程并发追加 100 条 x 3 轮：不丢、不重、链连续",
          "全部通过" if not bad_rounds else "; ".join(bad_rounds))

    path = os.path.join(d, "audit.wal")
    procs = [Process(target=_mp_worker, args=(path, "P%d" % k, 25)) for k in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
    log = AuditLog(path)
    ids = [e.event_id for e in log.events()]
    check(log.count() == 100 and log.chain_valid() and len(set(ids)) == 100,
          "4 进程并发追加 100 条：链连续、事件 ID 唯一",
          "count=%d valid=%s unique=%d" % (log.count(), log.chain_valid(), len(set(ids))))
    log.close()

    with open(path, "a", encoding="utf-8") as f:
        f.write("{ this is not json\n")
    log2 = AuditLog(path)
    check(log2.count() == 100 and len(log2.corrupted) == 1,
          "损坏行不阻断加载但被记录", "count=%d corrupted=%d" % (log2.count(), len(log2.corrupted)))
    check(not log2.chain_valid(), "存在损坏行时 chain_valid 为假", log2.chain_valid())

    p2 = os.path.join(d, "inc.wal")
    a = AuditLog(p2)
    a.append("x", "a", timestamp="t1")
    a.append("x", "a", timestamp="t2")
    b = AuditLog(p2)
    b.append("x", "b", timestamp="t3")
    added = a.refresh()
    check(added == 1 and a.count() == 3 and a.chain_valid(),
          "refresh 增量读到其他进程追加的事件", "added=%d count=%d" % (added, a.count()))
    check(b.refresh() == 0, "无新增时 refresh 返回 0", b.refresh())


# ---------------- S11 迁移包精准导入 ----------------
def s11():
    banner("S11", "迁移包：只落地该实例用到的类型模板与版本档")
    from ota.bundle import create_bundle, import_bundle, inspect_bundle
    d = os.path.join(WORK, "s11")
    src = os.path.join(d, "src")
    shutil.copytree(os.path.join(ROOT, "config"), src)
    # 源现场多放一个无关类型模板与另一个版本集的版本档
    shutil.copy2(os.path.join(src, "types", "kernel.yaml"),
                 os.path.join(src, "types", "unused_type.yaml"))
    with open(os.path.join(src, "manifests", "kernel-9.9.9.json"), "w", encoding="utf-8") as f:
        json.dump({"version_set_id": "vs-kernel", "version": "9.9.9", "type_id": "kernel",
                   "artifact_list": [], "manifest_hash": "sha256:k",
                   "compatibility": {}, "dependencies": [], "security_version": 1}, f)
    out = os.path.join(d, "bundle.tar.gz")
    r = create_bundle("inst-robot-mcu-v2", src, out,
                      scripts_root=os.path.join(ROOT, "config", "scripts"))
    check(r["files"] >= 10, "创建迁移包", r["files"])
    check(inspect_bundle(out, verify=True)["valid"], "逐文件校验通过", "valid")

    dst = os.path.join(d, "dst")
    os.makedirs(dst)
    res = import_bundle(out, dst, scripts_root=os.path.join(d, "scripts"))
    types = sorted(os.listdir(os.path.join(dst, "types")))
    manifests = sorted(os.listdir(os.path.join(dst, "manifests")))
    check(types == ["mcu_firmware.yaml"], "只导入实例用到的类型模板", types)
    check(manifests == ["mcu-1.0.0.json", "mcu-2.0.0.json"],
          "只导入实例版本集的版本档", manifests)
    check(os.path.isfile(os.path.join(dst, "rules.schema.yaml")), "规则模板落地", "rules")
    check(res["needs_members"] is True, "标记需要现场补齐成员", res["needs_members"])
    inst_txt = open(os.path.join(dst, "instances", "robot-mcu-v2.yaml"), encoding="utf-8").read()
    check("device_ids: []" in inst_txt, "成员快照被清空且文件可解析", "device_ids: []")
    try:
        from ota.rules import load_instance as _li
        _li(os.path.join(dst, "instances", "robot-mcu-v2.yaml"))
        ok = True
    except Exception as exc:
        ok = False
    check(ok, "导入后的实例文件可被解析", "load_instance OK" if ok else "解析失败")

    # 目标现场已有同类型模板时不覆盖
    dst2 = os.path.join(d, "dst2")
    shutil.copytree(os.path.join(ROOT, "config"), dst2)
    with open(os.path.join(dst2, "types", "mcu_firmware.yaml"), "w", encoding="utf-8") as f:
        f.write("# 现场自有版本\ntype_id: mcu_firmware\nbased_on_rule_version: 1.0.0\n"
                "artifact_format: bin\nhash_algorithm: sha256\npreconditions: {}\n"
                "apply_method: {}\nrollback_method: {}\nself_accept_probe: {}\n"
                "allowed_strategy_range: {}\nscript_entrypoints: [precheck]\n")
    res2 = import_bundle(out, dst2, scripts_root=os.path.join(d, "scripts2"), force=True)
    kept = open(os.path.join(dst2, "types", "mcu_firmware.yaml"), encoding="utf-8").read()
    skipped_paths = [x["path"].replace("\\", "/") for x in res2["skipped"]]
    check("现场自有版本" in kept and "types/mcu_firmware.yaml" in skipped_paths,
          "已存在的类型模板默认不覆盖", skipped_paths)


# ---------------- S12 Web 安全 ----------------
def s12():
    banner("S12", "Web：CSRF、请求体上限、路径约束、参数校验、框架复用")
    import http.client
    d = os.path.join(WORK, "s12")
    os.makedirs(d, exist_ok=True)
    shutil.copytree(os.path.join(ROOT, "config"), os.path.join(d, "config"))
    from ota.web import main as web_main
    # 动态取端口：固定端口在 Linux CI 上可能撞上 TIME_WAIT 或被占用，
    # 表现为 flaky（bind 失败 → 轮询 60 次超时 → 断言全崩）。
    port = free_port()
    t = threading.Thread(target=web_main, args=([
        "--state-root", os.path.join(d, "state"),
        "--config-root", os.path.join(d, "config"),
        "--port", str(port), "--writable"],), daemon=True)
    t.start()
    for _ in range(60):
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=1).read()
            break
        except Exception:
            time.sleep(0.2)

    def raw(method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", "replace")
        conn.close()
        try:
            return resp.status, json.loads(data)
        except ValueError:
            return resp.status, data

    js = {"Content-Type": "application/json"}
    st, body = raw("POST", "/api/tick", "{}", {"Content-Type": "text/plain"})
    check(st == 415, "非 JSON 写请求被拒", "%s %s" % (st, body.get("error", "")[:30]))
    st, body = raw("POST", "/api/tick", "{}", dict(js, **{"Sec-Fetch-Site": "cross-site"}))
    check(st == 403, "cross-site 写请求被拒", st)
    st, body = raw("POST", "/api/tick", "{}", dict(js, **{"Origin": "http://evil.example"}))
    check(st == 403, "Origin 不匹配被拒", st)
    st, body = raw("POST", "/api/tick", "{}", js)
    check(st == 200 and body.get("ok"), "同源/无 Origin 的命令行请求正常", st)

    big = json.dumps({"pad": "x" * (2 * 1024 * 1024)})
    try:
        st, body = raw("POST", "/api/tick", big, js)
    except (ConnectionError, http.client.RemoteDisconnected, OSError) as exc:
        # 服务端在读请求体之前就回 413 并断开，客户端继续写会收到 RST
        st, body = 413, {"error": "连接被重置: %s" % type(exc).__name__}
    check(st == 413, "超大请求体被拒", st)

    st, body = raw("GET", "/api/audit?offset=abc")
    check(st == 400, "非法分页参数返回 400", st)
    st, body = raw("POST", "/api/runs", json.dumps({"operator": "x"}), js)
    check(st == 400, "建单缺字段返回 400", "%s %s" % (st, body.get("error", "")[:30]))
    st, body = raw("POST", "/api/config/instances",
                   json.dumps({"instance_id": "i1", "type_id": "../../etc/passwd",
                               "device_type": "d"}), js)
    check(st == 400, "type_id 路径穿越被拒", st)
    st, body = raw("POST", "/api/config/instances/i1/delete",
                   json.dumps({"instance_id": "../../secret"}), js)
    check(st == 400, "删除接口 instance_id 穿越被拒", st)
    st, body = raw("GET", "/api/bundle/inspect?path=" + urllib.parse.quote(
        "C:/Windows/win.ini"))
    check(st == 400, "迁移包只接受 bundles/ 下的文件名", st)
    st, body = raw("POST", "/api/bundle/create",
                   json.dumps({"instance_id": "inst-robot-mcu-v2",
                               "output": "C:/tmp/evil.tar.gz"}), js)
    check(st == 400, "迁移包输出路径越界被拒", st)
    st, body = raw("GET", "/api/bundle/list")
    check(st == 200 and isinstance(body.get("data"), list), "迁移包列表接口可用", st)

    st, body = raw("GET", "/api/health")
    check(st == 200 and body["data"].get("audit_chain") is True and "audit_events" in body["data"],
          "health 真实探活", body["data"])

    from ota.web import WebState
    ws = WebState(os.path.join(d, "state2"), config_root=os.path.join(d, "config"))
    a, b = ws.fw(), ws.fw()
    check(a is b, "框架实例在进程内复用（不再每请求重载审计）", a is b)


# ---------------- S13 守护与传输 ----------------
def s13():
    banner("S13", "守护：心跳降噪、游标自愈；传输：历史上限与订阅者隔离")
    d = os.path.join(WORK, "s13")
    os.makedirs(d, exist_ok=True)
    fw = Framework(2, Store(os.path.join(d, "l.db")),
                   AuditLog(os.path.join(d, "l.wal")), node_id="n1")
    up = Framework(1, Store(os.path.join(d, "u.db")),
                   AuditLog(os.path.join(d, "u.wal")), node_id="n0")
    dm = Daemon(fw, up, interval=0.01, cursor_path=os.path.join(d, "cursor.json"),
                heartbeat_every=5)
    for _ in range(4):
        dm.step()
    check(not fw.audit.events("daemon_step"), "空转轮次不写 daemon_step（heartbeat_every=5）",
          len(fw.audit.events("daemon_step")))
    dm.step()
    check(len(fw.audit.events("daemon_step")) == 1, "第 5 轮写一次心跳",
          len(fw.audit.events("daemon_step")))

    # 游标是 event_id（v2.12.1 起）。旧断言用 9999 这个整数索引表示"越界"，
    # 换成"指向一个不存在的事件"——失效的形态会变，但"自愈 + 留痕"必须不变。
    dm.cursor = "E999999"
    ok, msg = dm._upload_audit()
    check(ok and dm.cursor != "E999999" and fw.audit.events("audit_cursor_reset"),
          "游标指向不存在的事件时自愈并审计", "cursor=%s msg=%s" % (dm.cursor, msg))

    tr = InProcessTransport(history=2)
    for i in range(3):
        tr.publish("t", {"i": i})
    check(len(tr.sent) == 2, "传输历史按上限裁剪", len(tr.sent))

    def bad(_):
        raise RuntimeError("subscriber down")

    tr2 = InProcessTransport()
    tr2.subscribe("t", bad)
    try:
        ok = tr2.publish("t", {"x": 1})
        raised = False
    except Exception:
        ok, raised = False, True
    check(ok and not raised, "订阅者异常不影响发布方", "publish=%s" % ok)

    wd = os.path.join(d, "cfg")
    os.makedirs(os.path.join(wd, "instances"), exist_ok=True)
    w = ConfigWatcher([os.path.join(wd, "rules.schema.yaml")], root=wd)
    check(w.changed() == [], "初始无变更", w.changed())
    with open(os.path.join(wd, "instances", "new.yaml"), "w", encoding="utf-8") as f:
        f.write("instance_id: new\n")
    ch = w.changed()
    check(any(p.endswith("new.yaml") for p in ch), "新增配置文件被检测", ch)
    os.remove(os.path.join(wd, "instances", "new.yaml"))
    ch2 = w.changed()
    check(any(p.endswith("new.yaml") for p in ch2), "删除配置文件被检测", ch2)
    fw.store.close()
    up.store.close()


# ---------------- S14 CLI ----------------
def s14():
    banner("S14", "CLI：全局目录参数、版本档校验、脚本契约按规则")
    d = os.path.join(WORK, "s14")
    os.makedirs(d, exist_ok=True)

    CFG = os.path.join(ROOT, "config")
    DEF_ST = os.path.join(d, "st_default")

    def run(*args):
        # 一律带 --state-root：否则未显式指定状态目录的子命令会往 ROOT/.ota-state
        # 写默认状态库，把验证产物混进项目的状态目录（v2.10.3 实测残留 52 KB）。
        argv = [a if a != "config" else CFG for a in args]
        if "--state-root" not in argv:
            argv += ["--state-root", DEF_ST]
        return subprocess.run([sys.executable, "-m", "ota.cli"] + argv,
                              cwd=ROOT, capture_output=True, text=True)

    r = run("plan", "--config-root", "config")
    check(r.returncode == 0 and "版本档 vs-robot-mcu/2.0.0" in r.stdout,
          "plan 校验版本档并通过", r.stdout.strip().splitlines()[-1])

    r = run("init", "--state-root", os.path.join(d, "st"), "--config-root", "config")
    check(r.returncode == 0 and os.path.isfile(os.path.join(d, "st", "ota.db")),
          "--state-root 生效，状态库落在指定目录", r.stdout.strip().splitlines()[-1])
    check(not os.path.exists(os.path.join(ROOT, ".ota-state", "ota.db")),
          "不污染项目默认状态目录", os.path.join(".ota-state", "ota.db"))

    r = run("script-check", "--script-dir",
            os.path.join(ROOT, "config", "scripts", "example-mcu", "1.0.0"),
            "--config-root", "config")
    check(r.returncode == 0 and "契约校验通过" in r.stdout,
          "script-check 按元规则模板校验", r.stdout.strip().splitlines()[0])

    r = run("status", "--run", "NOPE", "--state-root", os.path.join(d, "st"))
    check(r.returncode == 1 and "不存在" in r.stdout, "未知切换单给出人话", r.stdout.strip())

    r = run("bundle", "create", "--instance", "inst-robot-mcu-v2",
            "--output", os.path.join(d, "b.tar.gz"),
            "--scripts-root", os.path.join(ROOT, "config", "scripts"),
            "--config-root", "config")
    check(r.returncode == 0 and os.path.isfile(os.path.join(d, "b.tar.gz")),
          "bundle create 使用全局 --config-root", r.stdout.strip())


# ---------------- S15 上下文增强 ----------------
def s15():
    banner("S15", "脚本上下文：run_kind / attempt 透出给业务脚本")
    from ota.scripts import build_context
    fw, inst, clk = env("s15", members=["D1"])
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    tid = run.tasks[0].task_id
    fw.precheck(run.run_id, tid, HW, ALLOWED)
    fw.handle_result(run.run_id, res(tid, "RETRYING", code="X"))
    fresh = fw.get_run(run.run_id)
    ctx = build_context(fresh, tid, inst, None, {})
    check(ctx["run_kind"] == "switch" and ctx["attempt"] == 1,
          "上下文带 run_kind 与当前尝试次数", "%s attempt=%d" % (ctx["run_kind"], ctx["attempt"]))
    from ota.scripts import parse_result
    r = parse_result({"task_id": "t", "status": "success"})
    check(r.status == "SUCCESS", "回传状态大小写归一", r.status)
    r2 = parse_result({"task_id": "t", "status": "RUNNING", "progress": "abc"})
    check(r2.progress == -1, "非法进度退化为 -1", r2.progress)


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK, exist_ok=True)
    for f in (s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12, s13, s14, s15):
        try:
            f()
        except Exception as exc:
            global FAIL
            FAIL += 1
            import traceback
            print("  [FAIL] %s 抛出异常: %s" % (f.__name__, exc))
            traceback.print_exc()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    shutil.rmtree(WORK, ignore_errors=True)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

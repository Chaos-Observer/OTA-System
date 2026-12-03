#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OTA 管理框架 v1.2 运维可靠性验证（直接验证 ota/ 生产包）

覆盖：
  S1-S3 子节点心跳过期判定（含旧库迁移、多节点、恢复）
  S4    集中审计：批次导出/导入/幂等/摘要防篡改
  S5    守护循环：单步任务、审计游标持久化、停止事件
  S6-S7 规则强制入口与类型模板扩展
  S8    CLI 新命令冒烟

运行：python verify/ota_design_v12.py（项目根或 verify 目录均可）
"""

import json
import os
import shutil
import sqlite3
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import AuditLog, Framework, Store  # noqa: E402
from ota.auditor import batch_digest  # noqa: E402
from ota.daemon import Daemon  # noqa: E402
from ota.rules import (load_rule_template, load_type_template,  # noqa: E402
                       validate_type_template)

WORK = os.path.join(ROOT, ".ota-state", "verify_v12_" + str(os.getpid()))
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
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def env(name, level=1, node="", stale_after=0.0, clock=None):
    d = os.path.join(WORK, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    clk = clock or Clock()
    fw = Framework(level, Store(os.path.join(d, "ota.db")),
                   AuditLog(os.path.join(d, "audit.wal")),
                   node_id=node, clock=clk, stale_after=stale_after)
    return fw, clk, d


def mk_node(name, level, node, clock):
    return env(name, level, node, 0.0, clock)[0]


def s1():
    banner("S1", "子节点过期：视图 DEGRADED、只审计一次、恢复上报后自动清除")
    clk = Clock()
    srv, _, _ = env("s1srv", 1, "server", 10.0, clk)
    child = mk_node("s1child", 2, "robot-A", clk)
    child.report_up(srv, "SUCCESS")
    check(srv.view_status == "SUCCESS", "正常上报时上级视图 SUCCESS", srv.view_status)
    clk.t += 11
    srv.recompute_view()
    meta = srv.store.load_child_views_meta()["robot-A"]
    stale_ev = [e for e in srv.audit.events("child_view_stale")]
    check(meta["stale"] and srv.view_status == "DEGRADED", "心跳超时 -> 标记过期且视图 DEGRADED",
          "stale=%s view=%s" % (meta["stale"], srv.view_status))
    check(len(stale_ev) == 1 and stale_ev[0].payload["last_status"] == "SUCCESS",
          "过期审计记录原状态", stale_ev[0].payload)
    srv.recompute_view()
    check(len(srv.audit.events("child_view_stale")) == 1, "重复扫描不重复告警", "stale_events=1")
    child.report_up(srv, "SUCCESS")
    meta = srv.store.load_child_views_meta()["robot-A"]
    check(not meta["stale"] and srv.view_status == "SUCCESS" and
          len(srv.audit.events("child_view_recovered")) == 1,
          "恢复上报后过期标记清除，视图恢复", "view=%s" % srv.view_status)


def s2():
    banner("S2", "多子节点：一个失败/过期不被另一个 SUCCESS 覆盖")
    clk = Clock()
    srv, _, _ = env("s2srv", 1, "server", 10.0, clk)
    a = mk_node("s2a", 2, "robot-A", clk)
    b = mk_node("s2b", 2, "robot-B", clk)
    a.report_up(srv, "SUCCESS")
    b.report_up(srv, "SUCCESS")
    clk.t += 5
    a.report_up(srv, "DEGRADED")
    check(srv.view_status == "DEGRADED" and srv.child_views["robot-B"] == "SUCCESS",
          "较早上报的 DEGRADED 保留，另一节点不受影响", srv.child_views)
    a.report_up(srv, "SUCCESS")
    clk.t += 20
    srv.recompute_view()
    check(srv.view_status == "DEGRADED" and srv.child_views["robot-A"] == "SUCCESS",
          "A 过期而 B 正常时仍 DEGRADED", srv.child_views)
    clk.t -= 20
    a.report_up(srv, "SUCCESS")
    b.report_up(srv, "SUCCESS")
    check(srv.view_status == "SUCCESS", "两节点恢复后视图恢复", srv.view_status)


def s3():
    banner("S3", "旧库迁移：v1.1 child_views 表缺列时自动升级")
    fw, _, d = env("s3", 1, "server", 10.0)
    fw.store.close()
    db = os.path.join(d, "ota.db")
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE child_views")
    conn.execute("CREATE TABLE child_views (node_id TEXT PRIMARY KEY, level INTEGER, status TEXT)")
    conn.execute("INSERT INTO child_views VALUES('legacy-node',2,'DEGRADED')")
    conn.commit()
    conn.close()
    store = Store(db)
    meta = store.load_child_views_meta()
    check(meta["legacy-node"]["status"] == "DEGRADED" and
          meta["legacy-node"]["last_seen"] == 0 and not meta["legacy-node"]["stale"],
          "旧表读出并按默认值补列", meta["legacy-node"])
    fw2 = Framework(1, store, AuditLog(os.path.join(d, "audit.wal")),
                    node_id="server", stale_after=10.0, clock=Clock())
    store.save_child_view("new-node", 2, "SUCCESS", last_seen=fw2.clock())
    check(fw2.recompute_view() == "DEGRADED", "迁移后新视图写入与合成正常",
          fw2.child_views)
    store.close()


def s4():
    banner("S4", "集中审计：批次导出、幂等导入、摘要防篡改")
    fw, _, d = env("s4child", 2, "robot-A")
    up, _, _ = env("s4up", 1, "server")
    fw.append_audit("a", "script", {"v": 1})
    fw.append_audit("b", "script", {"v": 2})
    batch = fw.export_audit_batch(0)
    check(batch["count"] == 2 and batch["next_index"] == 2 and len(batch["events"]) == 2,
          "导出批次含全量事件与游标", "count=%d next=%d" % (batch["count"], batch["next_index"]))
    ok, digest = up.import_audit_batch(batch)
    ev = up.audit.events("audit_batch_uploaded")[0]
    check(ok and ev.payload["batch_hash"] == digest and len(ev.payload["event_ids"]) == 2,
          "导入后上级记录批次摘要与事件 ID 列表", ev.payload["batch_hash"])
    ok, msg = up.import_audit_batch(batch)
    check(not ok and "重复" in msg, "同批次重复导入被幂等丢弃", msg)
    bad = dict(batch)
    bad["batch_hash"] = "deadbeef"
    ok, msg = up.import_audit_batch(bad)
    check(not ok and "摘要不符" in msg, "摘要不符的批次被拒", msg)
    ok, msg = up.import_audit_batch({"events": []})
    check(not ok and "空批次" in msg, "空批次被拒", msg)
    part = fw.export_audit_batch(1)
    ok, msg = up.import_audit_batch(part)
    check(ok and len(up.audit.events("audit_batch_uploaded")) == 2,
          "按游标导出增量批次可导入", "count=%d" % part["count"])


def s5():
    banner("S5", "守护循环：周期任务、审计上报、游标持久化、停止事件")
    clk = Clock()
    fw, _, d = env("s5local", 2, "robot-A", 10.0, clk)
    up, _, _ = env("s5up", 1, "server")
    cursor = os.path.join(d, "cursor.json")
    daemon = Daemon(fw, up, interval=0.01, cursor_path=cursor)
    r1 = daemon.step()
    r2 = daemon.step()
    check(r1["round"] == 1 and r2["round"] == 2 and r2["audit_uploaded"],
          "每轮产生统计，第二轮上传审计", "round=%d upload=%s" % (r2["round"], r2["audit_uploaded"]))
    check(len(up.audit.events("audit_batch_uploaded")) == 1,
          "上级只收到一条批次事件", up.audit.count())
    d2 = Daemon(fw, up, cursor_path=cursor)
    check(d2.cursor == daemon.cursor and os.path.exists(cursor),
          "重建守护进程后游标从文件恢复", "cursor=%d" % d2.cursor)
    stop = threading.Event()
    stop.set()
    daemon.run(stop)
    check(daemon.rounds == 2, "停止事件置位时立即退出，不空转", "rounds=%d" % daemon.rounds)


def s6():
    banner("S6", "规则强制入口：顶层 required_script_entrypoints 必须生效")
    rules = load_rule_template(os.path.join(ROOT, "config", "rules.schema.yaml"))
    check("precheck" in rules.required_script_entrypoints,
          "元规则模板顶层声明 precheck 为强制入口", rules.required_script_entrypoints)
    tt = load_type_template(os.path.join(ROOT, "config", "types", "mcu_firmware.yaml"))
    tt.script_entrypoints = [e for e in tt.script_entrypoints if e != "precheck"]
    errs = validate_type_template(tt, rules)
    check(any("precheck" in e for e in errs), "缺少 precheck 的类型模板校验失败", errs)


def s7():
    banner("S7", "类型模板扩展：MCU / Linux 包 / 驱动 / 内核")
    rules = load_rule_template(os.path.join(ROOT, "config", "rules.schema.yaml"))
    tdir = os.path.join(ROOT, "config", "types")
    names = sorted(f for f in os.listdir(tdir) if f.endswith(".yaml"))
    results = []
    for fn in names:
        tt = load_type_template(os.path.join(tdir, fn))
        errs = validate_type_template(tt, rules)
        results.append((tt.type_id, errs))
    check(len(results) == 4 and all(not e for _, e in results),
          "四类类型模板全部通过元规则校验", [(n, len(e)) for n, e in results])
    kernel = dict(results).get("kernel")
    check(kernel is not None, "内核类型模板存在", [n for n, _ in results])


def s8():
    banner("S8", "CLI 新命令冒烟：audit-export / audit-import / serve --help")
    import subprocess
    cmds = [
        [sys.executable, "-m", "ota.cli", "plan"],
        [sys.executable, "-m", "ota.cli", "audit-export", "--help"],
        [sys.executable, "-m", "ota.cli", "audit-import", "--help"],
        [sys.executable, "-m", "ota.cli", "serve", "--help"],
    ]
    outs = []
    for c in cmds:
        p = subprocess.run(c, cwd=ROOT, capture_output=True, text=True)
        outs.append((c[-1], p.returncode, p.stdout[:60]))
    check(all(rc == 0 for _, rc, _ in outs), "四个命令均返回 0",
          [(n, rc) for n, rc, _ in outs])


def main():
    # 每次运行使用独立目录（目录名含 PID），不做整体删除，
    # 避免测试状态清理触发批量删除保护；旧目录由 .gitignore 排除。
    for f in (s1, s2, s3, s4, s5, s6, s7, s8):
        f()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (g_pass, g_fail))
    return 0 if g_fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

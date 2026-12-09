#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
基础设施仿真验证 - 跨机传输、边缘插件、配置广播、多进程租约。

运行：python verify/sim_infra.py
"""

import os
from collections import defaultdict
import shutil
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import (AuditLog, Framework, PluginRegistry, RunStatus, Store,  # noqa: E402
                 TaskState)
from ota.plugin import DevicePlugin  # noqa: E402
from ota.rules import load_instance  # noqa: E402
from sim.clock import SimClock  # noqa: E402
from sim.config_broadcast import ConfigBroadcaster  # noqa: E402
from sim.mqtt import MqttTransport  # noqa: E402
from sim.network import Network  # noqa: E402
from sim.plugins import BrokenPlugin, CanPlugin, SerialPlugin, SshPlugin  # noqa: E402

from _sandbox import work_dir  # noqa: E402
WORK = work_dir("sim_infra_%d" % os.getpid())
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


def mqtt_env(name):
    d = os.path.join(WORK, name)
    os.makedirs(d, exist_ok=True)
    clk = SimClock()
    net = Network(clk)
    shared_subs = defaultdict(list)
    pub = MqttTransport("nodeA", net, clk, shared_subs=shared_subs)
    sub = MqttTransport("nodeB", net, clk, shared_subs=shared_subs)
    got = []
    sub.subscribe("ota/audit", lambda p: got.append(p), client_id="nodeB")
    return clk, net, pub, sub, got


def s1():
    banner("S1", "MQTT QoS0：分区期间消息丢失")
    clk, net, pub, sub, got = mqtt_env("s1")
    net.partition("nodeA", "BROKER")
    ok = pub.publish("ota/audit", {"n": 1}, qos=0)
    clk.run_idle(20)
    check(not ok and got == [] and len(net.dropped) >= 1,
          "QoS0 分区即丢，不缓存", "sent=%s got=%d dropped=%d" %
          (ok, len(got), len(net.dropped)))


def s2():
    banner("S2", "MQTT QoS1：离线缓存，重连重放")
    clk, net, pub, sub, got = mqtt_env("s2")
    net.partition("nodeA", "BROKER")
    pub.publish("ota/audit", {"n": 1}, qos=1)
    pub.publish("ota/audit", {"n": 2}, qos=1)
    check(len(pub.offline) == 2 and got == [], "分区期间缓存两条 QoS1", "offline=%d" % len(pub.offline))
    net.heal("nodeA", "BROKER")
    n = pub.reconnect()
    clk.run_idle(20)
    check(n == 2 and len(got) == 2, "重连后全部重放并送达",
          "replayed=%d delivered=%d" % (n, len(got)))
    check(len(pub.replayed) == 2, "重放有审计证据", pub.replayed)


def s3():
    banner("S3", "插件路由：按类型选择串口/CAN/SSH")
    reg = PluginRegistry()
    for p in (SerialPlugin(), CanPlugin(), SshPlugin()):
        reg.register(p)
    check(reg.for_type("mcu_firmware").plugin_id == "serial" and
          reg.for_type("device_driver").plugin_id == "can" and
          reg.for_type("linux_package").plugin_id == "ssh",
          "三类更新单元路由到不同插件",
          [reg.for_type(t).plugin_id for t in
           ("mcu_firmware", "device_driver", "linux_package")])
    p = reg.for_type("mcu_firmware")
    translated = p.translate("self_accept", {"raw": "ACK:2.0.0", "task_id": "T1"})
    check(translated["status"] == "SUCCESS" and translated["current_version"] == "2.0.0",
          "串口 ACK 文本被翻译为统一结构", translated)
    check(p.probe({})["hw_model"] == "robot-mcu-v2", "插件探测设备型号", p.probe({}))


def s4():
    banner("S4", "插件故障隔离：翻译异常不摧毁执行器")
    d = os.path.join(WORK, "s4")
    os.makedirs(d, exist_ok=True)
    clk = SimClock()
    fw = Framework(1, Store(os.path.join(d, "ota.db")),
                   AuditLog(os.path.join(d, "audit.wal")), clock=clk)
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    fw.register_instance(inst)
    fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", "mcu-1.0.0.json")))
    fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", "mcu-2.0.0.json")))
    from ota import CallableRunner, Executor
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

    reg = PluginRegistry()
    reg.register(BrokenPlugin())
    ex = Executor(fw, runner=CallableRunner(runner), plugins=reg)
    run = fw.create_run(inst.instance_id, "ops", "2.0.0")
    recs = ex.execute_ready(run.run_id)
    r = fw.get_run(run.run_id)
    check(len(recs) == 3 and r.status == RunStatus.DEGRADED and
          all(t.error_code == "PLUGIN_ERROR" for t in r.tasks),
          "插件异常被翻译成任务失败，整单 DEGRADED", [t.error_code for t in r.tasks])


def s5():
    banner("S5", "配置广播：变更发布、分区丢失、恢复后最终一致")
    clk, net, pub, sub, got = mqtt_env("s5")
    d = os.path.join(WORK, "s5")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "instance.yaml")
    with open(p, "w", encoding="utf-8") as f:
        f.write("v1\n")
    a = ConfigBroadcaster("nodeA", [p], pub)
    b = ConfigBroadcaster("nodeB", [p], sub)
    a.subscribe()
    b.subscribe()
    net.partition("nodeA", "BROKER")
    with open(p, "w", encoding="utf-8") as f:
        f.write("v2\n")
    check(a.tick() is False and got == [], "分区期间广播丢失", "published=False")
    net.heal("nodeA", "BROKER")
    with open(p, "w", encoding="utf-8") as f:
        f.write("v3\n")
    check(a.tick() is True and len(pub.offline) == 1,
          "重连后 QoS1 广播可发", "offline=%d" % len(pub.offline))
    pub.reconnect()
    clk.run_idle(20)
    check(len(b.received) >= 1, "B 节点收到配置变更", b.received)
    # A 再发一次，B 会再收到；验证最终一致（同一份配置被广播）
    with open(p, "w", encoding="utf-8") as f:
        f.write("v4\n")
    a.tick()
    clk.run_idle(20)
    check(all(m["node"] == "nodeA" for m in b.received),
          "广播来源一致，无串扰", [m["node"] for m in b.received])


def s6():
    banner("S6", "多进程租约 CAS：两个框架实例共享数据库竞争同一任务")
    d = os.path.join(WORK, "s6")
    os.makedirs(d, exist_ok=True)
    db = os.path.join(d, "ota.db")
    clk1, clk2 = SimClock(), SimClock()
    f1 = Framework(1, Store(db), AuditLog(os.path.join(d, "a.wal")),
                   node_id="ex-A", clock=clk1)
    f2 = Framework(1, Store(db), AuditLog(os.path.join(d, "b.wal")),
                   node_id="ex-B", clock=clk2)
    inst = load_instance(os.path.join(ROOT, "config", "instances", "robot-mcu-v2.yaml"))
    f1.register_instance(inst)
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        f1.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    run = f1.create_run(inst.instance_id, "ops", "2.0.0")
    t1, t2 = run.tasks[0].task_id, run.tasks[1].task_id
    check(f1.claim_task(run.run_id, t1, "ex-A", 10) and
          not f2.claim_task(run.run_id, t1, "ex-B", 10),
          "跨实例 CAS 阻止重复领取", "A=True B=False")
    check(f2.claim_task(run.run_id, t2, "ex-B", 10),
          "不同任务可由另一实例领取", "B(t2)=True")
    clk2.t += 11
    f2.store.close()
    f2b = Framework(1, Store(db), AuditLog(os.path.join(d, "b.wal")),
                    node_id="ex-B", clock=clk2)
    check(f2b.claim_task(run.run_id, t1, "ex-B", 10),
          "租约过期后另一实例可接管（崩溃恢复）", "B(t1)=True")
    for fw in (f1, f2b):
        fw.store.close()


def s7():
    banner("S7", "旧库迁移：tasks 表缺租约列时自动补列")
    d = os.path.join(WORK, "s7")
    os.makedirs(d, exist_ok=True)
    db = os.path.join(d, "ota.db")
    conn = sqlite3.connect(db)
    conn.executescript("""
      CREATE TABLE instances(instance_id TEXT PRIMARY KEY, data TEXT);
      CREATE TABLE archives(version_set_id TEXT, version TEXT, data TEXT, PRIMARY KEY(version_set_id,version));
      CREATE TABLE runs(run_id TEXT PRIMARY KEY, data TEXT, status TEXT);
      CREATE TABLE tasks(task_id TEXT PRIMARY KEY, run_id TEXT, device_id TEXT,
        state TEXT, attempts INTEGER, max_retry INTEGER, current_version TEXT,
        last_nonce TEXT, data TEXT);
      CREATE TABLE child_views(node_id TEXT PRIMARY KEY, level INTEGER, status TEXT);
    """)
    conn.commit()
    conn.close()
    store = Store(db)
    cols = {r[1] for r in store.conn.execute("PRAGMA table_info(tasks)")}
    check("claimed_by" in cols and "lease_until" in cols,
          "旧 tasks 表补出租约列", sorted(cols)[-3:])
    store.close()


def load_archive(path):
    from ota.rules import load_archive as _load
    return _load(path)


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    for f in (s1, s2, s3, s4, s5, s6, s7):
        f()
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

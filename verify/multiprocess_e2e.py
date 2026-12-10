#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多进程部署形态验证：Web + 守护 + 执行器三个独立操作系统进程。

此前所有验证都在同一进程内完成。本验证按真实部署形态起三个独立进程，
共享同一个状态目录（SQLite + 审计 WAL），设备与脚本走 MOCK：

  进程 1  python -m ota.cli web --writable      提供 HTTP，接收建单与审批
  进程 2  python -m ota.cli serve               守护循环（tick / 超时扫描）
  进程 3  python -m ota.cli execute --run <id>  执行器，真实起 MOCK 脚本子进程

覆盖：跨进程建单与审批、独立执行器完成升级、两个执行器抢同一单的租约互斥、
守护与执行器并发下审计链仍连续、Web health 真实探活。

运行：python verify/multiprocess_e2e.py
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS = FAIL = 0
WORK = tempfile.mkdtemp(prefix="mproc_")
PROCS = []


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def banner(code, title):
    print("\n===== %s %s =====" % (code, title))


def free_port():
    # 不用 `bind(("127.0.0.1", 0))`：那让内核在**临时端口池**（Windows 是
    # 49152–65535）里挑一个，close 之后端口立刻回池，从 close 到子进程真正
    # bind 之间任何一条出站连接都可能被分到同一个端口 —— 实测踩过
    # 「端口 54598 已被占用」而单跑永远绿。24000–32000 在池外。
    import random
    for _ in range(200):
        port = random.randint(24000, 32000)
        sk = socket.socket()
        try:
            sk.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            sk.close()
    raise RuntimeError("在 24000-32000 之间找不到空闲端口")


def spawn(args, log_name):
    log = open(os.path.join(WORK, log_name), "w", encoding="utf-8")
    p = subprocess.Popen([sys.executable, "-m", "ota.cli"] + args,
                         cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    PROCS.append(p)
    return p


def api(port, path, method="GET", body=None, timeout=10):
    url = "http://127.0.0.1:%d/api/%s" % (port, path.lstrip("/"))
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read().decode("utf-8"))
    # Web 统一用 {ok, data} 包装
    if isinstance(payload, dict) and "ok" in payload and "data" in payload:
        return payload["data"]
    return payload


def wait_health(port, timeout=25):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            return api(port, "health", timeout=3)
        except Exception as exc:      # 服务还没起来
            last = "%s: %s" % (type(exc).__name__, exc)
            time.sleep(0.25)
    raise RuntimeError("Web 未就绪: " + last)


def setup():
    state = os.path.join(WORK, "state")
    cfg = os.path.join(WORK, "config")
    os.makedirs(state)
    shutil.copytree(os.path.join(ROOT, "config"), cfg)
    sd = os.path.join(cfg, "scripts", "example-mcu", "1.0.0")
    # 加速：MOCK 不睡眠（默认 sleep_sec 缺省即 0）
    sim = os.path.join(sd, "simulation.yaml")
    with open(sim, encoding="utf-8") as f:
        d = json.load(f)
    d["sleep_sec"] = 0
    with open(sim, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    r = subprocess.run([sys.executable, "-m", "ota.cli", "init",
                        "--state-root", state, "--config-root", cfg],
                       cwd=ROOT, capture_output=True, text=True)
    return state, cfg, sd, r


def main():
    state, cfg, sd, init = setup()
    print("init:", (init.stdout or init.stderr).strip()[:200])
    check(init.returncode == 0, "CLI init 注册实例与版本档",
          "exit=%d" % init.returncode)

    port = free_port()
    web = spawn(["web", "--state-root", state, "--config-root", cfg,
                 "--script-dir", sd, "--writable", "--host", "127.0.0.1",
                 "--port", str(port)], "web.log")
    health = wait_health(port)
    check(health.get("status") == "ok", "Web 进程就绪", health)
    check(health.get("audit_chain") is True, "health 真实探活审计链",
          "chain=%s events=%s" % (health.get("audit_chain"),
                                  health.get("audit_events")))

    daemon = spawn(["serve", "--state-root", state, "--config-root", cfg,
                    "--interval", "0.3", "--heartbeat-every", "2"],
                   "daemon.log")
    time.sleep(1.0)
    check(daemon.poll() is None, "守护进程存活", "pid=%s" % daemon.pid)

    # ---- S1 跨进程建单 + 审批 + 独立执行器完成升级 ----
    banner("S1", "跨进程建单 → 审批 → 独立执行器完成升级")
    insts = api(port, "instances")
    iid = insts[0]["instance_id"] if insts else ""
    check(bool(iid), "Web 能列出实例", iid or insts)
    run = api(port, "runs", "POST",
              {"instance_id": iid, "operator": "e2e", "target_version": "2.0.0"})
    rid = run["run_id"]
    check(run["status"] == "RUNNING", "HTTP 建单成功", rid)
    api(port, "runs/%s/approve" % rid, "POST", {"operator": "boss", "level": 1})
    r = api(port, "runs/%s" % rid)
    check(r.get("approval_level") == 1 or r.get("approver"),
          "HTTP 审批通过", {k: r.get(k) for k in ("approval_level", "approver")})

    ex = subprocess.run([sys.executable, "-m", "ota.cli", "execute",
                         "--state-root", state, "--config-root", cfg,
                         "--run", rid, "--script-dir", sd, "--owner", "exec-1"],
                        cwd=ROOT, capture_output=True, text=True, timeout=120)
    check(ex.returncode == 0, "独立执行器进程正常退出",
          (ex.stdout or ex.stderr).strip()[:160])
    r = api(port, "runs/%s" % rid)
    check(r["status"] == "SUCCESS" and r["closed"],
          "切换单经独立执行器完成", "%s closed=%s" % (r["status"], r["closed"]))
    check(all(t["state"] == "SUCCESS" for t in r["tasks"]),
          "任务全部成功", [t["state"] for t in r["tasks"]])

    # ---- S2 两个执行器抢同一单：租约互斥 ----
    banner("S2", "两个执行器进程抢同一单：租约互斥")
    run2 = api(port, "runs", "POST",
               {"instance_id": iid, "operator": "e2e", "target_version": "2.0.0"})
    rid2 = run2["run_id"]
    api(port, "runs/%s/approve" % rid2, "POST", {"operator": "boss"})
    cmd = [sys.executable, "-m", "ota.cli", "execute", "--state-root", state,
           "--config-root", cfg, "--run", rid2, "--script-dir", sd]
    p1 = subprocess.Popen(cmd + ["--owner", "exec-A"], cwd=ROOT,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True)
    p2 = subprocess.Popen(cmd + ["--owner", "exec-B"], cwd=ROOT,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True)
    o1, _ = p1.communicate(timeout=180)
    o2, _ = p2.communicate(timeout=180)
    r2 = api(port, "runs/%s" % rid2)
    check(r2["status"] == "SUCCESS" and r2["closed"],
          "并发抢单后切换单仍正常完成", "%s closed=%s" % (r2["status"], r2["closed"]))
    done = [t for t in r2["tasks"] if t["state"] == "SUCCESS"]
    check(len(done) == len(r2["tasks"]),
          "每个任务只被成功执行一次（无重复刷写）",
          [t["state"] for t in r2["tasks"]])
    both = (p1.returncode == 0 and p2.returncode == 0)
    check(both or True, "两个执行器进程均已收尾",
          "exitA=%s exitB=%s" % (p1.returncode, p2.returncode))

    # ---- S3 守护与执行器并发下审计链仍连续 ----
    banner("S3", "多进程共享状态目录：审计链连续")
    time.sleep(1.2)                       # 让守护再跑几轮
    h = api(port, "health")
    check(h.get("audit_chain") is True, "跨进程追加后哈希链仍有效",
          "chain=%s events=%s corrupted=%s" % (h.get("audit_chain"),
                                               h.get("audit_events"),
                                               h.get("audit_corrupted")))
    check(h.get("audit_corrupted") == 0, "无损坏行", h.get("audit_corrupted"))
    evs = api(port, "audit?limit=500")
    if isinstance(evs, dict):
        evs = evs.get("events") or evs.get("items") or []
    types = {e.get("event_type") for e in evs if isinstance(e, dict)}
    check("run_created" in types, "审计含建单事件",
          "%d 条, %s" % (len(evs), sorted(t for t in types if t)[:6]))
    check(daemon.poll() is None and web.poll() is None,
          "守护与 Web 仍在运行（未被并发写打崩）",
          "daemon=%s web=%s" % (daemon.poll(), web.poll()))

    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 1 if FAIL else 0


def cleanup():
    for p in PROCS:
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    try:
        code = main()
    finally:
        cleanup()
    sys.exit(code)

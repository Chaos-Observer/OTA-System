#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Web 管理界面端到端验证 - 真实 HTTP 服务 + 真实 SQLite + 静态资源。

启动独立端口与独立状态目录，验证：
  S1 静态资源与只读接口
  S2 token 认证与只读模式
  S3 写操作链路：建单 → 执行 → 终态 → 回退（用 mock runner 不可行，测脚本缺失路径）
  S4 中止与审计链
  S5 前端资源完整性

运行：python verify/web_e2e.py
"""

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

WORK = os.path.join(ROOT, ".ota-state", "web_e2e_%d" % os.getpid())
PORT = 18300 + os.getpid() % 500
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


def req(path, method="GET", body=None, token="", port=None):
    url = "http://127.0.0.1:%d%s" % (port or PORT, path)
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "json" in ctype else raw), ctype
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), e.headers.get("Content-Type", "")


def start(port, writable=False, token="", name="main"):
    d = os.path.join(WORK, name)
    os.makedirs(d, exist_ok=True)
    # 用生产 API 自建初始数据：不依赖开发者本地状态库，CI 可独立运行
    sys.path.insert(0, ROOT)
    from ota import AuditLog, Framework, Store
    from ota.rules import load_archive, load_instance
    fw = Framework(1, Store(os.path.join(d, "ota.db")),
                   AuditLog(os.path.join(d, "audit.wal")), node_id="e2e")
    fw.register_instance(load_instance(os.path.join(ROOT, "config", "instances",
                                                   "robot-mcu-v2.yaml")))
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    fw.store.close()
    args = [sys.executable, "-m", "ota.cli", "web", "--host", "127.0.0.1",
            "--port", str(port), "--state-root", d]
    if writable:
        args.append("--writable")
    if token:
        args += ["--token", token]
    p = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    for _ in range(30):
        try:
            req("/api/health", port=port)
            return p
        except Exception:
            time.sleep(0.1)
    p.terminate()
    raise RuntimeError("服务启动失败: " + name)


def stop(p):
    if p:
        p.terminate()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()


def s1():
    banner("S1", "静态资源与只读接口")
    code, health, _ = req("/api/health")
    check(code == 200 and health["data"]["status"] == "ok", "health 返回 200", health["data"])
    code, ov, _ = req("/api/overview")
    check(code == 200 and ov["data"]["chain_valid"], "审计链校验通过", ov["data"]["chain_valid"])
    code, insts, _ = req("/api/instances")
    check(code == 200 and len(insts["data"]) >= 1, "实例列表非空", len(insts["data"]))
    code, arcs, _ = req("/api/archives")
    check(code == 200 and len(arcs["data"]) >= 2, "版本档列表非空", len(arcs["data"]))
    for path, kw in (("/", "text/html"), ("/app.js", "javascript"), ("/style.css", "text/css")):
        code, body, ctype = req(path)
        check(code == 200 and kw in ctype and len(body) > 100,
              "静态资源 " + path, "%s %s bytes" % (code, len(body)))


def s2():
    banner("S2", "token 认证与只读模式")
    d = os.path.join(WORK, "auth")
    os.makedirs(d, exist_ok=True)
    p = start(PORT + 1, token="secret", name="auth")
    try:
        code, body, _ = req("/api/health", port=PORT + 1)
        check(code == 401 and not body["ok"], "无 token 被拒", body)
        code, body, _ = req("/api/health", token="bad", port=PORT + 1)
        check(code == 401, "错误 token 被拒", body)
        code, body, _ = req("/api/health", token="secret", port=PORT + 1)
        check(code == 200 and body["data"]["status"] == "ok", "正确 token 通过", body["data"])
        code, body, _ = req("/api/runs", "POST", {}, token="secret", port=PORT + 1)
        check(code == 403 and "只读" in body["error"], "只读模式拒绝建单", body["error"])
    finally:
        stop(p)


def s3():
    banner("S3", "写操作：建单 → 执行 → WAIT_CONFIRM → 回退")
    code, body, _ = req("/api/runs", "POST", {
        "instance_id": "inst-robot-mcu-v2", "target_version": "2.0.0",
        "operator": "e2e"})
    check(code == 200 and body["ok"], "建单成功", body.get("data", {}).get("run_id", body))
    rid = body["data"]["run_id"]
    code, body, _ = req("/api/runs/" + rid)
    check(len(body["data"]["tasks"]) == 3, "生成 3 个设备任务", len(body["data"]["tasks"]))
    code, body, _ = req("/api/runs/" + rid + "/execute", "POST", {})
    check(code == 200 and body["ok"] and len(body["data"]) == 3,
          "执行接口返回 3 条结果", "ok=%s" % body["ok"])
    check(all(x["error_code"] == "SCRIPT_NOT_FOUND" for x in body["data"]),
          "脚本缺失转失败帧而非 500", body["data"][0]["error_code"])
    code, body, _ = req("/api/runs/" + rid)
    r = body["data"]
    check(r["status"] == "DEGRADED" and all(
        t["state"] == "WAIT_CONFIRM" for t in r["tasks"]),
        "整单 DEGRADED，任务待确认", r["status"])
    code, body, _ = req("/api/runs/" + rid + "/rollback", "POST", {"operator": "e2e"})
    check(code == 200 and body["data"]["kind"] == "rollback",
          "人工确认回退生成 rollback 单", body["data"]["run_id"])


def s4():
    banner("S4", "中止与审计链")
    # 关闭回退单，腾出实例锁
    code, runs, _ = req("/api/runs")
    for r in runs["data"]:
        if not r["closed"]:
            req("/api/runs/" + r["run_id"] + "/abort", "POST", {})
    code, body, _ = req("/api/runs", "POST", {
        "instance_id": "inst-robot-mcu-v2", "target_version": "2.0.0",
        "operator": "e2e-abort"})
    rid = body["data"]["run_id"]
    code, body, _ = req("/api/runs/" + rid + "/abort", "POST", {})
    check(code == 200 and body["data"]["status"] == "ABORTED" and body["data"]["closed"],
          "中止后关闭切换单", body["data"]["status"])
    code, body, _ = req("/api/audit?last=10")
    check(code == 200 and body["data"]["chain_valid"] and body["data"]["total"] > 0,
          "审计链有效", body["data"]["total"])


def s5():
    banner("S5", "前端资源完整性")
    code, js, _ = req("/app.js")
    for fn in ("renderDash", "renderInstances", "renderArchives", "renderRuns",
               "renderAudit", "createRun", "actRun", "detail", "refresh"):
        check(fn in js.decode("utf-8"), "前端函数 " + fn, "存在")
    code, html, _ = req("/")
    for tab in ("仪表盘", "实例", "版本档", "切换单", "审计"):
        check(tab in html.decode("utf-8"), "页面标签 " + tab, "存在")


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    p = start(PORT, writable=True)
    try:
        for f in (s1, s2, s3, s4, s5):
            f()
    finally:
        stop(p)
        shutil.rmtree(WORK, ignore_errors=True)
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

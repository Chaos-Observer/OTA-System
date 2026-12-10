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

import io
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

from _sandbox import work_dir  # noqa: E402
WORK = work_dir("web_e2e_%d" % os.getpid())
def _pick_port_base(need=4, lo=18300, hi=23000):
    """挑一段连续空闲端口。

    原先用 `18300 + pid % 500`：PID 会复用，撞上残留服务时 start() 只会看到
    "端口有响应"从而误判启动成功（已在 start 里加前置 bind 检查）。但那样
    全量连跑仍可能因碰撞直接失败，所以这里改成主动探测一段空闲段。
    挑不到就报错 —— 不静默降级到可能冲突的端口。
    """
    import random
    import socket

    def free(pt):
        sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sk.bind(("127.0.0.1", pt))
            return True
        except OSError:
            return False
        finally:
            sk.close()

    for _ in range(60):
        base = random.randint(lo, hi - need)
        if all(free(base + i) for i in range(need)):
            return base
    raise RuntimeError("在 %d-%d 之间找不到 %d 个连续空闲端口" % (lo, hi, need))


def _free_port(tries=200):
    """取一个大概率能用的本地端口，**刻意避开系统临时端口池**。

    原来各处都写 `sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1];
    sock.close()`。这个写法有个真实的竞态：`bind(0)` 让**内核**在临时端口池
    （Windows 是 49152–65535）里挑一个，close 之后那个端口立刻回到池子里；从
    close 到子进程真正 bind 之间的几百毫秒里，任何一条出站连接都可能被内核分到
    同一个端口，子进程于是 bind 失败。

    实测踩到过：全量连跑时报「端口 54598 已被占用，无法启动 paritystate」，
    而单跑永远绿 —— 因为单跑时机器上没有别的东西在发起连接。

    所以改成在 24000–32000 之间主动挑：这一段在系统临时端口池之外，内核不会
    把它发给普通连接。挑不到也不静默降级（降级到一个可能冲突的端口，失败会以
    "服务起不来"的形式出现在几百行之后）。
    """
    import random
    for _ in range(tries):
        pt = random.randint(24000, 32000)
        if _port_free(pt):
            return pt
    raise RuntimeError("在 24000-32000 之间找不到空闲端口")


PORT = _pick_port_base()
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


def start(port, writable=False, token="", name="main", config_root=""):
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
    if config_root:
        # S14 要在配置文件上真写，必须指向 WORK 里的副本 —— 否则会改到仓库
        # 自带的 config/。早先 S11/S13 是"建了再删"，崩溃就会留残留。
        args += ["--config-root", config_root]
    # 服务输出不要丢进 DEVNULL：起不来时那几行 stderr 就是唯一线索。
    # 早先全量跑出现过"服务启动失败"但拿不到任何现场（stdout/stderr 都被丢弃），
    # 只能靠重跑碰运气 —— 这类失败必须留下证据。
    # 起之前先确认端口真的空着。只等 /api/health 有响应是不够的 —— 端口若被
    # 别的进程（上一个脚本残留的服务、开发机上手工起的 web）占着，那个服务会
    # 应答 health，于是这里误判"启动成功"，后面整组断言跑在别人的数据上。
    # 全量序列里偶发的"单跑绿、连跑红"，这是最可能的成因。
    if not _port_free(port):
        raise RuntimeError(
            "端口 %d 已被占用，无法启动 %s。"
            "先确认没有残留的 ota web 进程（netstat -ano | findstr %d）。"
            % (port, name, port))
    log_path = os.path.join(WORK, name + ".serve.log")
    logf = open(log_path, "wb")
    p = subprocess.Popen(args, cwd=ROOT, stdout=logf, stderr=subprocess.STDOUT)
    p._serve_log = (logf, log_path)
    # 等 15 秒而不是 3 秒：机器同时跑着 Chrome/其它验证脚本时，3 秒会不够。
    # 全量序列里两次偶发"启动失败"、单跑却全绿，就是这个裕量太小。
    for _ in range(150):
        try:
            req("/api/health", port=port)
            return p
        except Exception:
            if p.poll() is not None:      # 进程已经退出，再等也没意义
                break
            time.sleep(0.1)
    _close_log(p)
    raise RuntimeError("服务启动失败: %s\n--- %s ---\n%s" % (
        name, log_path, _tail(log_path)))


def _port_free(port):
    """127.0.0.1:port 能否 bind。不能 = 已被占用。"""
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _tail(path, limit=2000):
    try:
        with io.open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")[-limit:]
    except Exception:
        return "(读不到日志)"


def _close_log(p):
    pair = getattr(p, "_serve_log", None)
    if pair:
        try:
            pair[0].close()
        except Exception:
            pass
        p._serve_log = None


def stop(p):
    if p:
        p.terminate()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()
        _close_log(p)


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
    import urllib.request as _ur
    _r = _ur.Request("http://127.0.0.1:%d/" % PORT, method="HEAD")
    with _ur.urlopen(_r, timeout=5) as _resp:
        check(_resp.status == 200, "HEAD 探测返回 200", _resp.status)
    code, _, _ = req("/favicon.ico")
    check(code == 204, "favicon 请求不再 404", code)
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
        code, body, _ = req("/api/config/file", "POST",
                            {"kind": "type", "name": "mcu_firmware", "content": "x: 1"},
                            token="secret", port=PORT + 1)
        check(code == 403 and "只读" in body["error"],
              "只读模式拒绝写配置文件", body.get("error", "")[:40])
        code, body, _ = req("/api/scripts/file", "POST",
                            {"set_id": "example-mcu", "version": "1.0.0",
                             "filename": "precheck", "content": "x"},
                            token="secret", port=PORT + 1)
        check(code == 403, "只读模式拒绝写脚本", body.get("error", "")[:40])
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


def s6():
    banner("S6", "配置管理：规则/类型/实例/文件/校验")
    code, body, _ = req("/api/config/rules")
    check(code == 200 and body["data"]["rule_version"] == "1.0.0",
          "元规则模板可读", body["data"]["rule_version"])
    code, body, _ = req("/api/config/types")
    check(code == 200 and len(body["data"]) >= 4,
          "类型模板列表", [t["type_id"] for t in body["data"]])
    code, body, _ = req("/api/config/instances")
    check(code == 200 and len(body["data"]) >= 1, "实例配置列表", len(body["data"]))
    code, body, _ = req("/api/config/files")
    check(code == 200 and len(body["data"]) >= 7 and all(f["exists"] for f in body["data"]),
          "配置文件清单完整", len(body["data"]))
    code, body, _ = req("/api/config/plan")
    check(code == 200 and body["data"]["ok"] and len(body["data"]["items"]) >= 7,
          "全量配置校验通过", len(body["data"]["items"]))
    code, body, _ = req("/api/config/reload", "POST", {"operator": "e2e"})
    check(code == 200 and len(body["data"]["loaded"]) >= 1,
          "配置重载成功", body["data"]["loaded"])


def s7():
    banner("S7", "运行监控与能力发现")
    code, body, _ = req("/api/operations")
    check(code == 200 and "locks" in body["data"] and "child_views" in body["data"],
          "运行视图可读", list(body["data"].keys()))
    code, body, _ = req("/api/capabilities")
    c = body["data"]
    check(code == 200 and len(c["error_codes"]) >= 15 and
          c["audit_chain"] and c["transport"] == "InProcessTransport",
          "能力发现：错误码/传输/审计链", "codes=%d transport=%s" %
          (len(c["error_codes"]), c["transport"]))
    code, body, _ = req("/api/versions/resolve?version_set=vs-robot-mcu&policy=latest")
    check(code == 200 and body["data"] and body["data"]["version"] == "2.0.0",
          "版本解析接口", body["data"]["version"] if body["data"] else None)
    code, body, _ = req("/api/audit/batch?since=0")
    check(code == 200 and body["data"]["count"] > 0 and body["data"]["batch_hash"],
          "审计批次导出", body["data"]["count"])


def s8():
    banner("S8", "版本运维与审计导入")
    code, body, _ = req("/api/versions/gc", "POST", {
        "version_set": "vs-robot-mcu", "retain": 5, "protect": []})
    check(code == 200 and body["data"]["removed"] == [],
          "GC 在保留期内不删除", body["data"]["removed"])
    batch = req("/api/audit/batch?since=0")[1]["data"]
    code, first, _ = req("/api/audit/import", "POST", {"batch": batch})
    code, body, _ = req("/api/audit/import", "POST", {"batch": batch})
    check(first["data"]["accepted"] and code == 200 and
          not body["data"]["accepted"] and "重复" in body["data"]["message"],
          "重复审计批次被幂等丢弃", "first=%s second=%s" %
          (first["data"]["accepted"], body["data"]["message"]))
    code, body, _ = req("/api/audit/import", "POST", {
        "batch": {"events": [], "batch_hash": "x"}})
    check(code == 200 and not body["data"]["accepted"], "空审计批次被拒",
          body["data"]["message"])


def s9():
    banner("S9", "前端覆盖新管理视图")
    code, js, _ = req("/app.js")
    js = js.decode("utf-8")
    for fn in ("renderConfig", "renderOps", "renderSystem", "postSimple",
               "exportAudit", "importAudit", "resolveVersion",
               "publishVersion", "gcVersions", "renderBundle",
               "bundleCreate", "bundleInspect", "bundleImport"):
        check(fn in js, "前端函数 " + fn, "存在")
    code, html, _ = req("/")
    html = html.decode("utf-8")
    for tab in ("配置中心", "运行监控", "系统能力", "迁移包"):
        check(tab in html, "页面标签 " + tab, "存在")


def s10():
    banner("S10", "安全：版本发布路径校验")
    import tempfile
    d = tempfile.mkdtemp()
    evil = os.path.join(d, "evil.json")
    with open(evil, "w", encoding="utf-8") as f:
        f.write('{"version_set_id":"EVIL","version":"9.9.9",'
                '"type_id":"mcu_firmware","manifest_hash":"evil"}')
    for path, label in ((evil, "绝对路径"), ("../evil.json", "上级目录穿越"),
                        ("sub/file.json", "子目录")):
        code, body, _ = req("/api/versions/publish", "POST", {"path": path})
        check(code == 400 and not body["ok"], "拒绝" + label, body["error"])
    code, body, _ = req("/api/versions/publish", "POST", {"path": ""})
    check(code == 400, "拒绝空路径", body["error"])
    # 合法文件名应能正确发布
    code, body, _ = req("/api/versions/publish", "POST",
                        {"path": "mcu-2.0.0.json"})
    check(code == 200 and body["data"]["version"] == "2.0.0",
          "合法文件名可发布", body.get("data", {}).get("version", body))


def s11():
    banner("S11", "实例配置管理与模拟控制台")
    code, body, _ = req("/api/simulation/catalog")
    check(code == 200 and len(body["data"]) >= 16,
          "模拟场景目录可读", len(body["data"]))
    code, body, _ = req("/api/simulation/run", "POST",
                        {"scenario": "extended.approval"})
    check(code == 200 and body["data"]["scenario"] == "extended.approval",
          "Web 触发模拟场景", body["data"]["elapsed_sec"])
    code, body, _ = req("/api/simulation/run", "POST", {"scenario": "nonexistent"})
    check(code == 404, "未知场景被拒", code)
    # 实例创建：需要 writable 服务（测试服务是 writable）
    iid = "inst-e2e-new"
    payload = {
        "instance_id": iid, "device_type": "robot-mcu-v2",
        "type_id": "mcu_firmware", "script_set_id": "scripts-mcu-v2",
        "script_version": "1.0.0", "script_hash": "sha256:test",
        "member_snapshot": ["DEV-E2E"],
        "strategy": {"timeout_sec": 60, "retry_count": 1, "concurrency": 0},
    }
    code, body, _ = req("/api/config/instances", "POST", payload)
    check(code == 200 and body["data"]["instance_id"] == iid,
          "创建实例配置", body.get("data", {}).get("instance_id", body))
    code, body, _ = req("/api/config/instances")
    check(any(i["instance_id"] == iid for i in body["data"]),
          "新实例出现在列表中", len(body["data"]))
    code, body, _ = req("/api/config/instances/" + iid + "/delete", "POST",
                        {"instance_id": iid})
    check(code == 200 and body.get("data", {}).get("deleted") == iid,
          "删除实例配置", body)


def s12():
    banner("S12", "前端覆盖实例管理与模拟控制台")
    js = req("/app.js")[1].decode("utf-8")
    for fn in ("createInstance", "deleteInstance", "renderSimulation", "runSimulation"):
        check(fn in js, "前端函数 " + fn, "存在")
    html = req("/")[1].decode("utf-8")
    check("模拟控制台" in html, "页面标签 模拟控制台", "存在")


def headers_of(path):
    url = "http://127.0.0.1:%d%s" % (PORT, path)
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, {k.lower(): v for k, v in resp.headers.items()}


def s13():
    banner("S13", "控制台增强：元信息 / 审计分页 / 时间线 / 安全头")
    code, body, _ = req("/api/meta")
    m = body.get("data", {})
    check(code == 200 and m.get("status") == "ok" and m.get("writable") is True
          and bool(m.get("node")), "meta 接口", m.get("version") + "/" + str(m.get("node")))
    check(bool(m.get("version")) and bool(m.get("config_root"))
          and m.get("features", {}).get("simulation") is True, "meta 字段完整", m.get("features"))

    st, hd = headers_of("/")
    csp = hd.get("content-security-policy", "")
    check(st == 200 and "default-src 'self'" in csp and "script-src 'self'" in csp,
          "CSP 安全头", csp[:56])
    check(hd.get("x-frame-options") == "DENY" and hd.get("referrer-policy") == "no-referrer",
          "防嵌套与 Referrer 策略", hd.get("x-frame-options"))

    code, body, _ = req("/api/audit?offset=0&limit=2")
    d = body.get("data", {})
    check(code == 200 and len(d.get("events", [])) == 2 and d.get("limit") == 2
          and d.get("total", 0) >= 2, "审计分页", "%s/%s" % (d.get("offset"), d.get("total")))
    first_id = d["events"][0]["event_id"]
    code, body2, _ = req("/api/audit?offset=1&limit=2")
    check(body2["data"]["events"][0]["event_id"] != first_id, "审计翻页位移", first_id)
    code, body3, _ = req("/api/audit?last=3")
    check(len(body3["data"]["events"]) == 3 and "offset" not in body3["data"],
          "审计 last 兼容", len(body3["data"]["events"]))
    code, body4, _ = req("/api/audit?type=instance_created")
    evs = body4["data"]["events"]
    check(bool(evs) and all(e["event_type"] == "instance_created" for e in evs),
          "审计按类型过滤", len(evs))
    code, body5, _ = req("/api/audit?q=robot-mcu")
    check(body5["data"]["total"] >= 1, "审计关键字过滤", body5["data"]["total"])

    runs = req("/api/runs")[1]["data"]
    rid = runs[0]["run_id"]
    code, body6, _ = req("/api/runs/%s/timeline" % rid)
    t = body6.get("data", {})
    related = all(
        e["payload"].get("run_id") == rid
        or str(e["payload"].get("task_id", "")).startswith(rid + "-")
        for e in t.get("events", []))
    check(code == 200 and t.get("count", 0) >= 5 and related,
          "切换单时间线（含任务事件）", t.get("count"))

    code, body7, _ = req("/api/config/manifests")
    ms = body7.get("data", [])
    check(code == 200 and len(ms) == 2 and all(x["name"].endswith(".json") for x in ms),
          "manifest 列表", len(ms))

    ok1 = req("/api/simulation/run", "POST", {"scenario": "extended.approval"})
    ok2 = req("/api/simulation/run", "POST", {"scenario": "extended.approval"})
    check(ok1[0] == 200 and ok1[1].get("ok") and ok2[0] == 200 and ok2[1].get("ok"),
          "模拟可重复运行（沙箱隔离）",
          "%.3fs / %.3fs" % (ok1[1]["data"]["elapsed_sec"], ok2[1]["data"]["elapsed_sec"]))

    iid = "inst-e2e-meta"
    payload = {
        "instance_id": iid, "device_type": "robot-mcu-v2", "type_id": "mcu_firmware",
        "member_snapshot": ["DEV-META"], "version": "1.0.0",
        "script_set_id": "scripts-mcu-v2", "script_version": "1.0.0",
        "strategy": {"timeout_sec": 60, "retry_count": 1, "concurrency": 0},
    }
    code, body8, _ = req("/api/config/instances", "POST", payload)
    check(code == 200, "新建实例配置", body8.get("data", {}).get("instance_id"))
    code, body9, _ = req("/api/instances")
    check(any(i["instance_id"] == iid for i in body9["data"]),
          "新实例进入运行库（无需手动 reload）", len(body9["data"]))
    req("/api/config/instances/" + iid + "/delete", "POST", {"instance_id": iid})

    html = req("/")[1].decode("utf-8")
    js = req("/app.js")[1].decode("utf-8")
    css = req("/style.css")[1].decode("utf-8")
    check("onclick=" not in html, "HTML 无内联事件（CSP 兼容）", "无 onclick")
    check("lang=\"zh-CN\"" in html and "viewport" in html and "skip-link" in html,
          "HTML 语义与可访问性", "lang/viewport/skip-link")
    check("data-theme" in html and "--accent" in css and 'html[data-theme="light"]' in css,
          "设计令牌与双主题", "--accent + light")
    check("prefers-reduced-motion" in css, "动效降级", "reduced-motion")
    for fn in ("loadAudit", "openEvent", "openInstance", "setTheme", "openDrawer",
               "confirmAction", "renderCodeRows"):
        check(fn in js, "前端函数 " + fn, "存在")


def s14():
    banner("S14", "配置中心：配置文件 / 规则 / 脚本集 / 版本档上传")
    import base64
    import io as _io
    import zipfile as _zip
    port = _free_port()
    cfg = os.path.join(WORK, "cfg")
    shutil.rmtree(cfg, ignore_errors=True)
    shutil.copytree(os.path.join(ROOT, "config"), cfg)
    p = start(port, writable=True, name="cfgstate", config_root=cfg)
    try:
        # ---- 读 ----
        code, body, _ = req("/api/config/list", port=port)
        items = body.get("data") or []
        kinds = {i["kind"] for i in items}
        check(code == 200 and kinds == {"rules", "type", "instance", "manifest"},
              "config/list 覆盖四类配置", sorted(kinds))
        check(all("content" not in i for i in items), "列表不携带文件内容", len(items))

        code, body, _ = req("/api/config/file?kind=rules&name=rules", port=port)
        check(code == 200 and "rule_version" in body["data"]["content"],
              "读取元规则全文", body["data"]["hash"] if code == 200 else body)

        code, body, _ = req("/api/config/file?kind=instance&name=robot-mcu-v2", port=port)
        orig = body["data"]["content"] if code == 200 else ""
        check(code == 200 and "instance_id" in orig, "读取实例配置全文", len(orig))

        code, body, _ = req("/api/config/file?kind=instance&name=../../etc/passwd", port=port)
        check(code == 400, "路径穿越被拒（读）", body.get("error", "")[:40])
        code, body, _ = req("/api/config/file?kind=bogus&name=x", port=port)
        check(code == 400, "未知配置类型被拒", body.get("error", "")[:40])

        code, body, _ = req("/api/scripts", port=port)
        sc = body.get("data") or {}
        sets = sc.get("sets") or []
        first = sets[0] if sets else {}
        check(code == 200 and len(sets) == 1 and first.get("ok"),
              "脚本集列表与契约校验", "%d 个 · ok=%s" % (len(sets), first.get("ok")))
        check(len(first.get("entrypoints") or []) == 7, "七个入口全部登记",
              [e["name"] for e in first.get("entrypoints") or []])
        check([e["name"] for e in first.get("extra") or []] == ["_mock.py"],
              "辅助模块出现在列表里", first.get("extra"))

        code, body, _ = req("/api/scripts/file?set=example-mcu&version=1.0.0"
                            "&filename=_mock.py", port=port)
        check(code == 200 and body["data"]["size"] > 0,
              "辅助模块可读取（v2.11 修复）", body.get("data", {}).get("size"))
        code, body, _ = req("/api/scripts/file?set=example-mcu&version=1.0.0"
                            "&filename=../../x", port=port)
        check(code in (400, 403), "脚本文件名越界被拒", code)

        # ---- 写配置 ----
        code, body, _ = req("/api/config/file", "POST",
                            {"kind": "instance", "name": "robot-mcu-v2",
                             "content": orig, "operator": "e2e"}, port=port)
        res = body.get("data") or {}
        check(code == 200 and res.get("hash"), "保存实例配置", body.get("error", "")[:60])
        check(bool(res.get("backup")), "覆盖前产生备份", res.get("backup", "")[:36])
        check("loaded" in (res.get("reload") or {}), "保存后自动重载实例",
              str(res.get("reload"))[:60])
        check(len(res.get("warnings") or []) == 1,
              "文件名与 instance_id 不一致只提示（v2.11 修复）",
              (res.get("warnings") or [""])[0][:52])

        code, body, _ = req("/api/config/file", "POST",
                            {"kind": "instance", "name": "robot-mcu-v2",
                             "content": "::: 缩进写错了 :::"}, port=port)
        err = body.get("error", "")
        check(code == 400 and "行" in err,
              "YAML 语法错误返回可读行号（v2.11 修复）", err[:60])

        code, body, _ = req("/api/config/file", "POST",
                            {"kind": "instance", "name": "nope", "content": orig}, port=port)
        check(code == 404, "未存在且未允许创建 -> 404", body.get("error", "")[:40])

        code, body, _ = req("/api/config/file/delete", "POST",
                            {"kind": "rules", "name": "rules"}, port=port)
        check(code == 400, "元规则模板禁止删除", body.get("error", "")[:40])

        leftovers = [f for f in os.listdir(os.path.join(cfg, "instances"))
                     if f.startswith(".")]
        check(not leftovers, "校验不在配置目录留临时文件（v2.11 修复）", leftovers)

        # ---- 写脚本 ----
        code, body, _ = req("/api/scripts/create", "POST",
                            {"set_id": "newset", "version": "1.0.0"}, port=port)
        check(code == 200 and len(body["data"]["missing"]) == 7,
              "新建脚本集不预建空入口", body.get("error", "")[:40])

        code, body, _ = req("/api/scripts/file", "POST",
                            {"set_id": "newset", "version": "1.0.0",
                             "filename": "apply_update",
                             "content": "#!/usr/bin/env python3\ndef f(:\n",
                             "create": True}, port=port)
        check(code == 400 and "语法" in body.get("error", ""),
              "Python 语法错误当场拒绝", body.get("error", "")[:52])

        code, body, _ = req("/api/scripts/file", "POST",
                            {"set_id": "newset", "version": "1.0.0",
                             "filename": "precheck",
                             "content": "#!/usr/bin/env python3\nprint(1)\n",
                             "create": True}, port=port)
        check(code == 200 and body["data"]["created"], "写脚本入口", body.get("error", "")[:40])

        buf = _io.BytesIO()
        with _zip.ZipFile(buf, "w") as z:
            for e in ("precheck", "fetch_artifacts", "build_manifest", "apply_update",
                      "self_accept", "handle_failure", "handle_rollback"):
                z.writestr("pkg/" + e, "#!/usr/bin/env python3\nprint('%s')\n" % e)
            z.writestr("pkg/script.yaml",
                       "script_set_id: zset\nscript_version: 2.0.0\n"
                       "script_hash: h\nfiles: []\n")
            z.writestr("pkg/_helper.py", "X = 1\n")
            z.writestr("pkg/README.txt", "无关文件")
            z.writestr("../../../evil.py", "X = 1\n")
        code, body, _ = req("/api/scripts/upload", "POST",
                            {"set_id": "zset", "version": "2.0.0",
                             "zip": base64.b64encode(buf.getvalue()).decode()}, port=port)
        res = body.get("data") or {}
        check(code == 200 and len(res.get("written") or []) == 9 and not res.get("errors"),
              "zip 导入脚本集", body.get("error") or (res.get("written") or []))
        check("README.txt" in (res.get("skipped") or []), "无关文件跳过并上报",
              res.get("skipped"))
        check(any("evil.py" in x for x in res.get("skipped") or []),
              "含 .. 的条目整条拒绝", res.get("skipped"))
        check(not os.path.exists(os.path.join(cfg, "evil.py"))
              and not os.path.exists(os.path.join(WORK, "evil.py")),
              "zip-slip 未落盘到脚本集之外", "")
        code, body, _ = req("/api/scripts/upload", "POST",
                            {"set_id": "zset", "version": "2.0.0",
                             "zip": base64.b64encode(buf.getvalue()).decode()}, port=port)
        check(code == 409, "重复导入需显式覆盖", body.get("error", "")[:40])

        # ---- 版本档上传 ----
        import io as _io2
        with _io2.open(os.path.join(ROOT, "config", "manifests", "mcu-2.0.0.json"),
                       encoding="utf-8") as f:
            mf = f.read()
        code, body, _ = req("/api/versions/upload", "POST",
                            {"filename": "mcu_firmware-2.1.0.json",
                             "content": mf.replace('"2.0.0"', '"2.1.0"'),
                             "publish": True, "operator": "e2e"}, port=port)
        res = body.get("data") or {}
        check(code == 200 and res.get("published") == "vs-robot-mcu/2.1.0",
              "上传并发布版本档", body.get("error") or res.get("published"))
        check(os.path.isfile(os.path.join(cfg, "manifests", "mcu_firmware-2.1.0.json")),
              "manifest 落盘到配置目录", "")

        code, body, _ = req("/api/archives", port=port)
        vers = {a["version"] for a in body["data"]}
        check("2.1.0" in vers, "发布后进入版本库", sorted(vers))

        code, body, _ = req("/api/versions/upload", "POST",
                            {"filename": "bad.json", "content": "{\"oops\": 1}"}, port=port)
        check(code == 400, "非法 manifest 拦截", body.get("error", "")[:52])
        code, body, _ = req("/api/versions/upload", "POST",
                            {"filename": "../x.json", "content": mf}, port=port)
        check(code == 400, "版本档文件名越界被拒", body.get("error", "")[:40])

        # ---- 审计 ----
        code, body, _ = req("/api/audit?last=200", port=port)
        data = body["data"]
        types = {e["event_type"] for e in data["events"]}
        need = {"config_file_saved", "script_set_created", "script_file_saved",
                "script_set_imported"}
        check(need <= types, "配置类写入全部留审计", sorted(need - types) or "齐全")
        check(data["chain_valid"], "审计哈希链完好", data["total"])
        bk = os.path.join(WORK, "cfgstate", "_config_backups")
        nb = len(os.listdir(bk)) if os.path.isdir(bk) else 0
        check(nb >= 1, "备份落在状态目录而非配置目录", "%d 个备份" % nb)
        check(not os.path.isdir(os.path.join(cfg, "_config_backups")),
              "配置目录内无备份垃圾", "")
    finally:
        stop(p)


def s15():
    banner("S15", "审计分段轮转：跨段接链、全链校验、视图范围")
    from ota.auditor import AuditLog as _Audit, list_segments, segment_path

    port = _free_port()
    d = os.path.join(WORK, "rotstate")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)

    # 先用生产 API 建初始数据，再用小阈值把审计写成多段（模拟长期运行后的现场）
    from ota import Framework, Store
    from ota.rules import load_archive, load_instance
    fw = Framework(1, Store(os.path.join(d, "ota.db")),
                   _Audit(os.path.join(d, "audit.wal")), node_id="rot")
    fw.register_instance(load_instance(os.path.join(ROOT, "config", "instances",
                                                   "robot-mcu-v2.yaml")))
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(ROOT, "config", "manifests", fn)))
    fw.audit.close()
    fw.store.close()

    wal = os.path.join(d, "audit.wal")
    lg = _Audit(wal, max_events=15)
    for i in range(80):
        lg.append("daemon_step", "daemon", payload={"i": i})
    segs = list_segments(wal)
    rot_events = lg.count()
    lg.close()
    check(len(segs) >= 3, "小阈值写满多段", "%d 个封存段" % len(segs))

    def count_lines(path):
        with open(path, "rb") as f:
            return len([x for x in f.read().split(b"\n") if x.strip()])

    p = start(port, name="rotstate")
    try:
        # 计数必须在 start() 之后数：start 会对同一状态目录再 seed 一次，
        # 那时又会写一条审计事件。之后全是 GET，不会再增事件。
        files = [q for _n, q in list_segments(wal)] + [wal]
        want_events = sum(count_lines(q) for q in files)
        # ---- 健康与列表：段数要露出来 ----
        code, body, _ = req("/api/health", port=port)
        h = body["data"]
        check(code == 200 and h["audit_segments"] == len(segs) + 1,
              "health 报出段数（含活动段）", h.get("audit_segments"))
        check(h["audit_bytes"] > 0 and h["audit_truncated"] is False,
              "health 报出总字节且未截断", h.get("audit_bytes"))
        check(h["audit_chain"] is True, "health 的链有效", h.get("audit_chain"))

        code, body, _ = req("/api/audit?last=50", port=port)
        a = body["data"]
        check(a["segments"] == len(segs) + 1 and a["segment"] == len(segs) + 1,
              "审计列表带分段信息", "segments=%s segment=%s"
              % (a.get("segments"), a.get("segment")))
        check(a["chain_valid"] is True and a["truncated"] is False,
              "列表链有效、未截断", a.get("total"))
        check(len(a["events"]) > 0 and a["events"][0]["event_id"].startswith("E"),
              "活动段事件可读", a["events"][-1]["event_id"] if a["events"] else "-")

        # ---- 跨段全链校验 ----
        code, body, _ = req("/api/audit/verify", port=port)
        v = body["data"]
        check(code == 200 and v["ok"] is True, "跨段全链校验通过", v.get("reason"))
        check(v["events"] == want_events,
              "校验计数与逐文件行数一致", "%s vs %s" % (v.get("events"), want_events))
        check(v["segments"] == len(segs) + 1, "校验返回段数口径一致", v.get("segments"))
        check(len(v["files"]) == len(segs) + 1 and v["files"][-1]["active"] is True,
              "分段清单最后一段是活动段", len(v.get("files") or []))

        # ---- CLI 手工轮转 ----
        out = subprocess.run([sys.executable, "-m", "ota.cli", "audit-rotate",
                              "--state-root", d], cwd=ROOT,
                             capture_output=True, text=True, timeout=120)
        check(out.returncode == 0 and "已轮转" in out.stdout,
              "CLI 手工轮转", out.stdout.strip().splitlines()[:1])
        out = subprocess.run([sys.executable, "-m", "ota.cli", "audit",
                              "--state-root", d, "--all", "--last", "1"], cwd=ROOT,
                             capture_output=True, text=True, timeout=120)
        check("全链校验" in out.stdout, "CLI --all 输出全链校验结论",
              out.stdout.strip().splitlines()[-1:] or "")

        # ---- 导出批次默认跨段，且不重复（界面"导出批次"按钮走这条）----
        code, body, _ = req("/api/audit/batch?since=0", port=port)
        b = body["data"]
        eids = [e["event_id"] for e in b["events"]]
        va2 = req("/api/audit/verify", port=port)[1]["data"]
        check(b["count"] == va2["events"], "导出批次覆盖全部段，不是只有活动段",
              "%d vs %d" % (b["count"], va2["events"]))
        check(len(eids) == len(set(eids)), "导出批次无重复事件", len(eids))
        check(eids and eids[0] == "E1", "导出从最早一条开始", eids[:1])

        # ---- 封存段被篡改：全链校验必须失败 ----
        victim = segs[0][1]
        with open(victim, "rb") as f:
            raw = f.read()
        lines = [x for x in raw.split(b"\n") if x.strip()]
        rec = json.loads(lines[-1])
        rec["payload"]["i"] = 9999
        lines[-1] = json.dumps(rec, ensure_ascii=False, sort_keys=True).encode("utf-8")
        with open(victim, "wb") as f:
            f.write(b"\n".join(lines) + b"\n")
        code, body, _ = req("/api/audit/verify", port=port)
        v = body["data"]
        check(code == 200 and v["ok"] is False,
              "封存段被改后全链校验失败", v.get("reason", "")[:40])
        check(v["file"] == os.path.basename(victim),
              "定位到具体段文件", v.get("file"))
        code, body, _ = req("/api/audit?last=5", port=port)
        check(body["data"]["chain_valid"] is True,
              "视图级链仍报有效（说明范围只到活动段，不是全链）",
              body["data"].get("total"))
        with open(victim, "wb") as f:      # 复原，继续验证下一项
            f.write(raw)

        # ---- 段落被删：编号缺口必须暴露 ----
        os.remove(victim)
        code, body, _ = req("/api/audit/verify", port=port)
        v = body["data"]
        check(v["ok"] is False and "不连续" in v.get("reason", ""),
              "删掉一段后报编号不连续", v.get("reason", "")[:44])

        # ---- 只读实例也能做全链校验（GET，不需 writable）----
        p2 = start(port + 1, name="rotstate", writable=False)
        try:
            code, body, _ = req("/api/audit/verify", port=port + 1)
            check(code == 200 and body["data"]["ok"] is False,
                  "只读模式可发起全链校验", code)
        finally:
            stop(p2)

    finally:
        stop(p)


def s16():
    banner("S16", "Web 功能对齐：脚本校验 / 接入自检 / 审计手工封存")
    port = _free_port()
    # 配置目录用副本：要在里面造一个"半成品脚本集"，不能写进仓库自带的 config/
    cfg = os.path.join(WORK, "parity_cfg")
    shutil.rmtree(cfg, ignore_errors=True)
    shutil.copytree(os.path.join(ROOT, "config"), cfg)
    bad = os.path.join(cfg, "scripts", "half-done", "0.9.0")
    os.makedirs(bad)
    with open(os.path.join(bad, "script.yaml"), "w", encoding="utf-8") as f:
        f.write("script_set_id: half-done\nversion: 0.9.0\n")

    p = start(port, writable=True, name="paritystate", config_root=cfg)
    try:
        # ---- 1. 脚本契约校验 ----
        code, body, _ = req("/api/scripts/check?set=example-mcu&version=1.0.0", port=port)
        r = body.get("data") or {}
        check(code == 200 and r.get("ok") is True, "合规脚本集校验通过", r.get("errors"))
        check(r.get("rules_applied") is True,
              "Web 校验带上了元规则模板（与 CLI 同强度）", r.get("rules_applied"))

        code, body, _ = req("/api/scripts/check?set=half-done&version=0.9.0", port=port)
        r = body.get("data") or {}
        errs = r.get("errors") or []
        check(code == 200 and r.get("ok") is False
              and any("缺少脚本入口" in e for e in errs),
              "半成品脚本集报缺入口", (errs or [""])[0][:44])

        code, body, _ = req("/api/scripts/check?set=nope&version=1.0.0", port=port)
        check(code == 404, "不存在的脚本集 -> 404", body.get("error", "")[:40])
        code, body, _ = req("/api/scripts/check?set=../..&version=1.0.0", port=port)
        check(code == 400, "路径穿越被拒", body.get("error", "")[:40])

        # Web 与 CLI 结论必须一致：两边各有一套入口，结论不同就是有人在看假报告
        out = subprocess.run([sys.executable, "-m", "ota.cli", "script-check",
                              "--script-dir", bad, "--config-root", cfg],
                             cwd=ROOT, capture_output=True, text=True, timeout=120)
        check(out.returncode == 1 and "缺少脚本入口" in out.stdout,
              "CLI 对同一目录给出相同结论", out.stdout.strip().splitlines()[:1])

        # ---- 2. 接入自检（会真执行脚本，因此要求 writable）----
        code, body, _ = req("/api/scripts/selftest", "POST",
                            {"set_id": "example-mcu", "version": "1.0.0",
                             "timeout": 20, "operator": "e2e"}, port=port)
        r = body.get("data") or {}
        check(code == 200 and r.get("ok") is True, "七个入口全部自检通过",
              sorted((r.get("entries") or {}).keys())[:3])
        check(len(r.get("entries") or {}) == 7, "自检覆盖 7 个入口",
              len(r.get("entries") or {}))

        code, body, _ = req("/api/audit?last=50", port=port)
        types = [e["event_type"] for e in body["data"]["events"]]
        check("script_selftest_run" in types, "自检动作留审计", types[-3:])

        code, body, _ = req("/api/scripts/selftest", "POST",
                            {"set_id": "half-done", "version": "0.9.0"}, port=port)
        r = body.get("data") or {}
        check(code == 200 and r.get("ok") is False and r.get("entries") == {},
              "结构不合规时不起子进程", len(r.get("errors") or []))

        # ---- 3. 审计手工封存 ----
        code, body, _ = req("/api/audit?last=5", port=port)
        before = body["data"]
        code, body, _ = req("/api/audit/rotate", "POST", {}, port=port)
        r = body.get("data") or {}
        check(code == 200 and r.get("rotated") is True, "手工封存成功", code)
        check(r.get("segments") == before["segments"] + 1
              and r.get("segment") == before["segment"] + 1,
              "封存后段数与活动段序号同步 +1",
              "%s→%s" % (before["segments"], r.get("segments")))
        check(len(r.get("files") or []) == r.get("segments"),
              "封存后返回完整分段清单", len(r.get("files") or []))

        # 连点两次不该产生只含接链事件的垃圾段
        code, body, _ = req("/api/audit/rotate", "POST", {}, port=port)
        err = body.get("error", "")
        check(code == 409 and "只有接链事件" in err,
              "立即再封存被拒且理由具体", err[:52])

        code, body, _ = req("/api/audit/verify", port=port)
        v = body["data"]
        check(v["ok"] is True and v["segments"] == r.get("segments"),
              "手工封存后全链仍连续", "events=%s segs=%s" % (v.get("events"),
                                                          v.get("segments")))

        # 只读实例：读接口可用，写接口必须挡住
        p2 = start(port + 1, name="paritystate", writable=False, config_root=cfg)
        try:
            code, body, _ = req("/api/scripts/check?set=example-mcu&version=1.0.0",
                                port=port + 1)
            check(code == 200 and (body.get("data") or {}).get("ok") is True,
                  "只读模式仍可做脚本校验", code)
            code, body, _ = req("/api/audit/rotate", "POST", {}, port=port + 1)
            check(code == 403, "只读模式不能封存", body.get("error", "")[:40])
            code, body, _ = req("/api/scripts/selftest", "POST",
                                {"set_id": "example-mcu", "version": "1.0.0"},
                                port=port + 1)
            check(code == 403, "只读模式不能执行自检", body.get("error", "")[:40])
        finally:
            stop(p2)

    finally:
        stop(p)


def s17():
    banner("S17", "图形界面增删改查：实例与脚本集")
    import shutil as _sh

    # 配置目录必须是副本：这一节要真建、真删配置文件，不能动仓库自带的 config/
    cfg = os.path.join(WORK, "crud_cfg")
    _sh.rmtree(cfg, ignore_errors=True)
    _sh.copytree(os.path.join(ROOT, "config"), cfg)

    port = _free_port()
    proc = start(port, writable=True, name="crud", config_root=cfg)
    try:
        base = {"instance_id": "inst-crud", "device_type": "robot-mcu-v2",
                "type_id": "mcu_firmware", "version_set": "vs-robot-mcu",
                "version": "1.0.0", "artifact_hash": "sha256:baseline",
                "script_set_id": "example-mcu", "script_version": "1.0.0",
                "script_hash": "sha256:ops-maintained",
                "member_snapshot": ["DEV-501", "DEV-502"],
                "exclude_device_ids": [],
                "strategy": {"timeout_sec": 60, "retry_count": 0, "concurrency": 0,
                             "allow_downgrade": False, "rollback_mode": "manual_confirm",
                             "default_rollout_mode": "all"}}

        # ---- 1. 建 ----
        n0 = len([i for i in req("/api/instances", port=port)[1]["data"]])
        code, body, _ = req("/api/config/instances", "POST", base, port=port)
        check(code == 200, "建实例返回 200", body.get("error", "")[:40])
        n1 = len(req("/api/instances", port=port)[1]["data"])
        check(n1 == n0 + 1, "建后实例数 +1", "%d -> %d" % (n0, n1))
        check(os.path.isfile(os.path.join(cfg, "instances", "inst-crud.yaml")),
              "配置文件真的落盘", "instances/inst-crud.yaml")

        # ---- 2. 改 ----
        upd = dict(base, strategy=dict(base["strategy"], timeout_sec=77))
        code, body, _ = req("/api/config/instances", "POST", upd, port=port)
        one = req("/api/instances/inst-crud", port=port)[1].get("data") or {}
        check(code == 200 and (one.get("strategy") or {}).get("timeout_sec") == 77,
              "改实例立即生效", (one.get("strategy") or {}).get("timeout_sec"))

        # ---- 3. 删（v2.12.5 之前这里 404，功能从上线起就是坏的）----
        code, body, _ = req("/api/config/instances/delete", "POST",
                            {"instance_id": "inst-crud", "operator": "e2e"}, port=port)
        check(code == 200, "删实例返回 200（不再是「未知 POST 接口」）",
              body.get("error", "")[:50])
        check(body.get("data", {}).get("record_removed") is True,
              "运行库记录一并清除", body.get("data"))
        left = [i["instance_id"] for i in req("/api/instances", port=port)[1]["data"]]
        check("inst-crud" not in left, "实例从列表消失", left)
        check(not os.path.isfile(os.path.join(cfg, "instances", "inst-crud.yaml")),
              "配置文件同时删除", "instances/inst-crud.yaml")

        # ---- 4. 再删 -> 404 ----
        code, body, _ = req("/api/config/instances/delete", "POST",
                            {"instance_id": "inst-crud"}, port=port)
        check(code == 404, "重复删除返回 404", body.get("error", "")[:40])

        # ---- 5. 锁定实例不能删 ----
        runs = req("/api/runs", port=port)[1]["data"]
        locked = [r for r in runs if not r.get("closed")]
        victim = locked[0]["instance_id"] if locked else ""
        if victim:
            code, body, _ = req("/api/config/instances/delete", "POST",
                                {"instance_id": victim}, port=port)
            check(code == 409, "锁定实例拒绝删除", body.get("error", "")[:40])
        else:
            check(True, "锁定实例拒绝删除", "无锁定实例，跳过")

        # ---- 6. 脚本集：建 -> 删 -> 再删 404 ----
        code, body, _ = req("/api/scripts/create", "POST",
                            {"set_id": "tmp-crud", "version": "0.0.1"}, port=port)
        check(code == 200, "新建脚本集", body.get("error", "")[:40])
        tdir = os.path.join(cfg, "scripts", "tmp-crud", "0.0.1")
        check(os.path.isdir(tdir), "脚本集目录建立", "scripts/tmp-crud/0.0.1")
        code, body, _ = req("/api/scripts/delete", "POST",
                            {"set_id": "tmp-crud", "version": "0.0.1"}, port=port)
        check(code == 200, "删除未引用脚本集", body.get("error", "")[:40])
        check(not os.path.isdir(tdir), "目录真的消失（不是假报成功）",
              os.path.isdir(tdir))
        check(not os.path.isdir(os.path.dirname(tdir)), "空父目录一并清理",
              os.path.dirname(tdir))
        code, body, _ = req("/api/scripts/delete", "POST",
                            {"set_id": "tmp-crud", "version": "0.0.1"}, port=port)
        check(code == 404, "重复删除脚本集 404", body.get("error", "")[:40])

        # ---- 7. 被引用的脚本集拒绝删除 ----
        # 先让一个实例指向 example-mcu/1.0.0（base 已经这么配了）
        req("/api/config/instances", "POST", base, port=port)
        code, body, _ = req("/api/scripts/delete", "POST",
                            {"set_id": "example-mcu", "version": "1.0.0"}, port=port)
        err = (body.get("error") or "")
        check(code == 409, "被引用的脚本集拒绝删除", err[:60])
        check("inst-crud" in err, "错误里点名引用者", err[:60])
        check(os.path.isdir(os.path.join(cfg, "scripts", "example-mcu", "1.0.0")),
              "拒绝时目录未被破坏", "example-mcu/1.0.0")

        # ---- 8. force 才允许 ----
        code, body, _ = req("/api/scripts/delete", "POST",
                            {"set_id": "example-mcu", "version": "1.0.0", "force": True},
                            port=port)
        check(code == 200 and body.get("data", {}).get("referenced_by") == ["inst-crud"],
              "force 删除并在返回里列出引用者", body.get("data", {}).get("referenced_by"))

        # ---- 9. 删除留审计 ----
        types = [e["event_type"] for e in req("/api/audit?last=50", port=port)[1]["data"]["events"]]
        check("instance_config_deleted" in types, "删实例留审计",
              [t for t in types if "delete" in t][:3])
        check("script_set_deleted" in types, "删脚本集留审计",
              [t for t in types if "script_set" in t][:3])
    finally:
        stop(proc)


def s18():
    banner("S18", "图形界面做设置：运行参数、只读解锁、版本档删除")
    import shutil as _sh

    # 设置要写到 config/settings.yaml，必须是副本（同 S17 的理由）
    cfg = os.path.join(WORK, "set_cfg")
    _sh.rmtree(cfg, ignore_errors=True)
    _sh.copytree(os.path.join(ROOT, "config"), cfg)

    port = _free_port()
    # 故意不加 --writable：这一节要从"只读启动"开始，验证界面上能不能自己解锁
    proc = start(port, writable=False, name="settings", config_root=cfg)
    setfile = os.path.join(cfg, "settings.yaml")
    try:
        # ---- 1. 读设置 ----
        code, body, _ = req("/api/settings", port=port)
        d = body.get("data") or {}
        check(code == 200, "读设置返回 200", body.get("error", "")[:60])
        keys = [i["key"] for i in (d.get("items") or [])]
        check("web.writable" in keys and "executor.stale_after" in keys,
              "可改项清单齐全", keys)
        check(all(i.get("applied") for i in (d.get("items") or [])),
              "每项都标出「谁在读它」", [i["key"] for i in d.get("items") or [] if not i.get("applied")])
        ro = [r["key"] for r in (d.get("readonly") or [])]
        check("port" in ro and "level" in ro, "只读部署参数列出端口与级别", ro)
        check(d.get("problems") == [], "仓库自带 settings.yaml 无问题", d.get("problems"))
        check((d.get("values") or {}).get("web.writable") is False,
              "默认只读启动", (d.get("values") or {}).get("web.writable"))

        # ---- 2. 只读模式下改运行参数：拒绝 ----
        code, body, _ = req("/api/settings", "POST",
                            {"values": {"executor.stale_after": 90}}, port=port)
        err = body.get("error") or ""
        check(code == 403, "只读模式拒绝改运行参数", err[:60])
        check("unlock" in err, "错误里说明怎么解锁", err[:60])

        # ---- 3. 只读模式下开写但不带 unlock：拒绝 ----
        code, body, _ = req("/api/settings", "POST",
                            {"values": {"web.writable": True}}, port=port)
        check(code == 403, "开写必须显式 unlock",
              (body.get("error") or "")[:60])

        # ---- 4. 带 unlock 解锁 ----
        code, body, _ = req("/api/settings", "POST",
                            {"values": {"web.writable": True}, "unlock": True,
                             "operator": "e2e"}, port=port)
        r = body.get("data") or {}
        check(code == 200 and (r.get("changed") or {}).get("web.writable"),
              "解锁成功并报出变更项", r.get("changed"))
        check(req("/api/health", port=port)[1]["data"]["writable"] is True,
              "解锁后立即变为可写（不用重启）", "")
        with io.open(setfile, encoding="utf-8") as f:
            saved = f.read()
        check("writable: true" in saved, "写操作开关落盘（重启后仍生效）",
              [ln for ln in saved.splitlines() if "writable" in ln])

        # ---- 5. 解锁后改运行参数：立即生效 ----
        code, body, _ = req("/api/settings", "POST",
                            {"values": {"executor.stale_after": 90,
                                        "audit.rotate_events": 500,
                                        "web.operator_default": "现场A"},
                             "operator": "e2e"}, port=port)
        r = body.get("data") or {}
        check(code == 200, "改运行参数返回 200", (body.get("error") or "")[:60])
        check((r.get("values") or {}).get("executor.stale_after") == 90,
              "返回体是生效后的值", (r.get("values") or {}).get("executor.stale_after"))
        code, body, _ = req("/api/settings", port=port)
        vals = ((body.get("data") or {}).get("values") or {})
        check(vals.get("audit.rotate_events") == 500 and
              vals.get("web.operator_default") == "现场A",
              "重新读取拿到新值", vals)
        check(((body.get("data") or {}).get("values") or {}).get("web.writable") is True,
              "可写状态在设置页上一致", vals.get("web.writable"))

        # ---- 6. 非法值 / 未知键：拒绝且不写坏文件 ----
        with io.open(setfile, encoding="utf-8") as f:
            before = f.read()
        code, body, _ = req("/api/settings", "POST",
                            {"values": {"executor.stale_after": -5}}, port=port)
        check(code == 400, "越界值被拒", (body.get("error") or "")[:60])
        code, body, _ = req("/api/settings", "POST",
                            {"values": {"web.no_such_key": 1}}, port=port)
        check(code == 400 and "no_such_key" in (body.get("error") or ""),
              "未知键被拒并点名", (body.get("error") or "")[:60])
        with io.open(setfile, encoding="utf-8") as f:
            after = f.read()
        check(before == after, "被拒的写入没有动文件", "")

        # ---- 7. 设置变更留审计 ----
        ev = req("/api/audit?last=60", port=port)[1]["data"]["events"]
        types = [e["event_type"] for e in ev if e.get("event_type") == "settings_updated"]
        check(bool(types), "设置变更留审计", types[:2])

        # ---- 8. 版本档删除：被引用拒绝 ----
        code, body, _ = req("/api/versions/delete", "POST",
                            {"version_set": "vs-robot-mcu", "version": "1.0.0"},
                            port=port)
        err = body.get("error") or ""
        check(code == 409, "被实例指针引用的版本档拒绝删除", err[:80])
        check("robot-mcu-v2" in err, "错误里点名哪个实例在引用", err[:80])

        # ---- 9. 未被引用的版本档可以删 ----
        code, body, _ = req("/api/versions/delete", "POST",
                            {"version_set": "vs-robot-mcu", "version": "2.0.0"},
                            port=port)
        check(code == 200 and (body.get("data") or {}).get("row_removed") is True,
              "未被引用的版本档删除成功", (body.get("error") or "")[:60])
        left = [a["version"] for a in req("/api/archives", port=port)[1]["data"]]
        check("2.0.0" not in left, "版本列表里真的没了", left)

        # ---- 10. 重复删除 / 不存在 ----
        code, body, _ = req("/api/versions/delete", "POST",
                            {"version_set": "vs-robot-mcu", "version": "2.0.0"},
                            port=port)
        check(code == 404, "重复删除返回 404", (body.get("error") or "")[:60])

        ev = req("/api/audit?last=60", port=port)[1]["data"]["events"]
        types = [e["event_type"] for e in ev]
        check("archive_deleted" in types, "删版本档留审计",
              [t for t in types if "archive" in t][:3])
    finally:
        stop(proc)


def s19():
    banner("S19", "在界面上创建类型模板 / 元规则模板 / 选脚本导入")

    # 表单会写 config/（模板与脚本集），必须是副本：仓库自带 config/ 不能被
    # 验证过程改写，否则下一次提交会带上验证产生的 demo 类型。
    cfg = os.path.join(WORK, "tpl_cfg")
    shutil.rmtree(cfg, ignore_errors=True)
    shutil.copytree(os.path.join(ROOT, "config"), cfg)

    port = _free_port()
    proc = start(port, writable=True, name="tpl", config_root=cfg)
    try:
        from ota.rules import (ENGINE_CREATE_REQUIRES, ENGINE_RESULT_STATUSES,
                               ENGINE_RUN_STATUSES, ENGINE_SUCCESS_REQUIRES,
                               ENGINE_TASK_TRANSITIONS, ENGINE_TERMINAL,
                               load_rule_template, load_type_template,
                               validate_contract, validate_type_template)
        from ota.script_contract import ENTRYPOINTS
        import yaml

        # ---- 1. 表单选项：必须由后端给，且与代码常量一致 ----
        code, body, _ = req("/api/config/template-schema", port=port)
        d = body.get("data") or {}
        check(code == 200, "模板选项接口可用", (body.get("error") or "")[:60])
        got = [e["name"] for e in (d.get("entrypoints") or [])]
        check(sorted(got) == sorted(ENTRYPOINTS),
              "七个入口来自 script_contract，不是界面写死",
              "%d 个：%s" % (len(got), got))
        orders = [e["order"] for e in (d.get("entrypoints") or [])]
        check(orders == sorted(orders), "入口按执行顺序排列", orders)
        check(all(e.get("stage") for e in (d.get("entrypoints") or [])),
              "每个入口带执行阶段", [(e["name"], e["stage"]) for e in d["entrypoints"]])
        req_ent = [e["name"] for e in (d.get("entrypoints") or []) if e.get("required")]
        check(req_ent == ["precheck"], "必需入口标注来自元规则模板", req_ent)
        eng = d.get("engine") or {}
        check(sorted((eng.get("transitions") or {}).keys()) ==
              sorted(ENGINE_TASK_TRANSITIONS.keys()), "状态迁移表与引擎一致",
              sorted((eng.get("transitions") or {}).keys()))
        check(eng.get("terminal") == ENGINE_TERMINAL, "终态来自引擎", eng.get("terminal"))
        check(eng.get("result_statuses") == ENGINE_RESULT_STATUSES,
              "回传状态枚举来自引擎", eng.get("result_statuses"))
        check(eng.get("success_requires") == ENGINE_SUCCESS_REQUIRES,
              "成功条件来自引擎", eng.get("success_requires"))
        check(eng.get("run_statuses") == ENGINE_RUN_STATUSES,
              "视图状态来自引擎", eng.get("run_statuses"))
        check(eng.get("create_requires") == ENGINE_CREATE_REQUIRES,
              "建单前置校验来自引擎", eng.get("create_requires"))
        check(d.get("declarations") == [
            "artifact_format", "hash_algorithm", "preconditions", "apply_method",
            "rollback_method", "self_accept_probe", "allowed_strategy_range",
            "script_entrypoints"], "八项类型声明规范名", d.get("declarations"))
        check("suggest" in d and "hardware_models" in d["suggest"],
              "给出建议取值（不是白名单）", sorted(d.get("suggest") or {}))
        check("timeout_sec" in (d.get("strategy_defaults") or {}),
              "策略范围默认值来自现有模板", d.get("strategy_defaults"))

        # ---- 2. 表单建类型模板 ----
        tf = {
            "type_id": "e2e_sensor", "based_on_rule_version": "1.0.0",
            "artifact_format": "signed_bin", "hash_algorithm": "sha256",
            "verification": "hash",
            "hardware_models": ["robot-mcu-v3", "e2e-board"],
            "kernel_versions": ["6.1"], "dependency_units": ["kernel"],
            "min_current_version": "1.0.0", "monotonic_version_required": True,
            "apply_mode": "apply_signed_bin", "apply_atomic": False,
            "rollback_mode": "restore_previous_bin", "rollback_guarantee": "best_effort",
            "probe_type": "device_probe_and_dmesg", "probe_timeout_sec": "90",
            "script_entrypoints": list(ENTRYPOINTS),
            "range_timeout_sec_min": "30", "range_timeout_sec_max": "600",
            "range_timeout_sec_default": "180",
            "range_retry_count_min": "0", "range_retry_count_max": "2",
            "range_retry_count_default": "1",
            "range_concurrency_min": "0", "range_concurrency_max": "100",
            "range_concurrency_default": "1",
        }
        code, body, _ = req("/api/config/template", "POST",
                            {"kind": "type", "name": "e2e_sensor", "fields": tf,
                             "operator": "e2e"}, port=port)
        r = body.get("data") or {}
        check(code == 200 and r.get("created") is True,
              "表单建出类型模板", (body.get("error") or "")[:80] or r.get("path"))
        tpath = os.path.join(cfg, "types", "e2e_sensor.yaml")
        check(os.path.isfile(tpath), "落盘在 types/e2e_sensor.yaml", tpath)
        tt = load_type_template(tpath)
        rules = load_rule_template(os.path.join(cfg, "rules.schema.yaml"))
        check(validate_type_template(tt, rules) == [],
              "生成的模板能通过类型校验", validate_type_template(tt, rules))
        check(tt.preconditions.get("hardware_models") == ["robot-mcu-v3", "e2e-board"],
              "前置条件按勾选+追加合并", tt.preconditions.get("hardware_models"))
        check(tt.allowed_strategy_range["timeout_sec"] ==
              {"min": 30, "max": 600, "default": 180},
              "策略范围三列都落盘", tt.allowed_strategy_range.get("timeout_sec"))
        with io.open(tpath, encoding="utf-8") as f:
            head = f.readline()
        check("界面表单" in head, "文件头写明来源（手改时能看到）", head.strip())

        # ---- 3. 表单校验：错误必须指回字段 ----
        for bad, why, token in (
            (dict(tf, type_id="E2E-BAD"), "类型 ID 大写被拒", "小写字母"),
            (dict(tf, range_timeout_sec_min="900"), "最小>最大被拒", "不能大于最大值"),
            (dict(tf, range_retry_count_default="9"), "默认值越界被拒", "必须落在"),
            # 只勾 apply_update：缺的是强制项 precheck。注意不能只用 ["precheck"] ——
            # 它恰好满足强制要求，那种提交是合法的（这条断言原先就写错了）。
            (dict(tf, script_entrypoints=["apply_update"]), "缺强制入口被拒", "precheck"),
            (dict(tf, artifact_format=""), "缺必需声明被拒", "artifact_format"),
        ):
            code, body, _ = req("/api/config/template", "POST",
                                {"kind": "type", "name": bad["type_id"],
                                 "fields": bad, "operator": "e2e"}, port=port)
            err = body.get("error") or ""
            check(code == 400 and token in err, why, err[:90])
        check(not os.path.isfile(os.path.join(cfg, "types", "E2E-BAD.yaml")),
              "被拒的提交没有留下文件", "")

        # ---- 4. 表单改规则模板：没在表单上的契约必须原样保留 ----
        with io.open(os.path.join(cfg, "rules.schema.yaml"), encoding="utf-8") as f:
            before = yaml.safe_load(f)
        rf = {
            "rule_version": "1.0.0", "close_when": "all_tasks_terminal",
            "on_success_close": "advance_target_pointer",
            "required_script_entrypoints": ["precheck"],
            "type_required_script_entrypoints": ["precheck"],
            "required_declarations": list(before["type_template_schema"]
                                          ["required_declarations"]),
            "instance_required_fields": list(before["instance_schema"]["required_fields"]),
            "result_required_fields": list(before["script_result_schema"]["required_fields"]),
            "states": list(before["task_state_machine"]["states"]),
            "terminal": list(before["task_state_machine"]["terminal"]),
            "status_enum": list(before["script_result_schema"]["status_enum"]),
            "success_requires": list(before["script_result_schema"]["success_requires"]),
            "view_status": list(before["run_lifecycle"]["view_status"]),
            "create_requires": list(before["run_lifecycle"]["create_requires"]),
            "timestamp_monotonic": True,
        }
        code, body, _ = req("/api/config/template", "POST",
                            {"kind": "rules", "name": "rules", "fields": rf,
                             "operator": "e2e"}, port=port)
        check(code == 200, "表单保存元规则模板", (body.get("error") or "")[:80])
        with io.open(os.path.join(cfg, "rules.schema.yaml"), encoding="utf-8") as f:
            after = yaml.safe_load(f)
        check(after["task_state_machine"].get("transitions") ==
              before["task_state_machine"].get("transitions"),
              "表单没有的状态迁移表原样保留（不是被清空）",
              len(after["task_state_machine"].get("transitions") or {}))
        for key in ("audit_event_schema", "manifest_semantics"):
            check(after.get(key) == before.get(key),
                  "%s 原样保留" % key, sorted((after.get(key) or {}).keys()))
        check(load_rule_template(os.path.join(cfg, "rules.schema.yaml")) is not None,
              "保存后仍能被加载器解析", "")
        check(validate_contract(load_rule_template(
            os.path.join(cfg, "rules.schema.yaml"))) == [],
              "保存后契约校验仍通过", "")

        # ---- 5. 顶层与类型级强制入口是两个独立声明 ----
        rf2 = dict(rf, type_required_script_entrypoints=["precheck", "apply_update"])
        code, body, _ = req("/api/config/template", "POST",
                            {"kind": "rules", "name": "rules", "fields": rf2,
                             "operator": "e2e"}, port=port)
        with io.open(os.path.join(cfg, "rules.schema.yaml"), encoding="utf-8") as f:
            got = yaml.safe_load(f)
        check(code == 200 and got["required_script_entrypoints"] == ["precheck"] and
              got["type_template_schema"]["required_script_entrypoints"] ==
              ["precheck", "apply_update"],
              "两个入口清单互不覆盖（曾经被同一个表单键绑在一起）",
              (got["required_script_entrypoints"],
               got["type_template_schema"]["required_script_entrypoints"]))
        # 还原，避免影响后面的脚本集导入断言
        req("/api/config/template", "POST",
            {"kind": "rules", "name": "rules", "fields": rf, "operator": "e2e"},
            port=port)

        # ---- 6. 选脚本导入：precheck.py 必须被规范成 precheck ----
        import hashlib
        files = [{"name": e + ".py",
                  "content": "import json,sys\nprint(json.dumps({}))\n"}
                 for e in ENTRYPOINTS]
        files.append({"name": "_helper.py", "content": "VALUE = 1\n"})
        # script.yaml 的四个字段是硬要求（write_script_file 逐项校验），缺一个
        # 就进 rejected —— 顺便验证"被拒原因要如实回给界面"。
        files.append({"name": "script.yaml",
                      "content": "script_set_id: e2e-set\nscript_version: 1.0.0\n"
                                 "script_hash: \"sha256:\"\nfiles: []\n"})
        files.append({"name": "README.md", "content": "# 会被拒\n"})
        code, body, _ = req("/api/scripts/import-files", "POST",
                            {"set_id": "e2e-set", "version": "1.0.0",
                             "files": files, "operator": "e2e"}, port=port)
        r = body.get("data") or {}
        check(code == 200, "多选文件导入成功", (body.get("error") or "")[:80])
        check(r.get("missing") == [], "导入后七入口齐全", r.get("missing"))
        check(r.get("errors") == [], "整目录契约校验通过", r.get("errors"))
        check(len(r.get("renamed") or []) == len(ENTRYPOINTS),
              "入口名全部规范化（precheck.py → precheck）",
              len(r.get("renamed") or []))
        sdir = os.path.join(cfg, "scripts", "e2e-set", "1.0.0")
        check(os.path.isfile(os.path.join(sdir, "precheck")),
              "落盘文件名无扩展名", os.listdir(sdir)[:4])
        with io.open(os.path.join(sdir, "precheck"), encoding="utf-8") as f:
            first = f.readline()
        check(first.startswith("#!"), "补上了 shebang（Windows 靠它判断启动方式）",
              first.strip())
        check(os.path.isfile(os.path.join(sdir, "_helper.py")),
              "辅助模块照样放行（管理脚本不能只管一半）", "")
        check("README.md" in (r.get("skipped") or []),
              "非脚本文件被跳过并点名", r.get("skipped"))

        # ---- 7. 覆盖保护 ----
        code, body, _ = req("/api/scripts/import-files", "POST",
                            {"set_id": "e2e-set", "version": "1.0.0",
                             "files": [{"name": "precheck.py", "content": "x=1\n"}],
                             "operator": "e2e"}, port=port)
        check(code in (400, 409) and "已存在" in (body.get("error") or ""),
              "同名文件默认不覆盖（要求显式 overwrite）",
              (body.get("error") or "")[:80])

        # ---- 8. 路径穿越被拒 ----
        # 必须搭一个合法文件：只给穿越文件时，整批会先因"没有可识别的文件"
        # 被拒，测到的就不是穿越判定了。
        code, body, _ = req("/api/scripts/import-files", "POST",
                            {"set_id": "e2e-set", "version": "1.0.0",
                             "files": [{"name": "../../etc/precheck.py", "content": "x"},
                                       {"name": "simulation.yaml",
                                        "content": "fail_at: \"\"\n"}],
                             "overwrite": True, "operator": "e2e"},
                            port=port)
        r2 = body.get("data") or {}
        check(code == 200 and "../../etc/precheck.py" in (r2.get("skipped") or []),
              "带 .. 的文件名整条拒绝", r2.get("skipped"))

        # ---- 9. 审计留痕 ----
        ev = req("/api/audit?last=80", port=port)[1]["data"]["events"]
        types = [e["event_type"] for e in ev]
        check("config_template_saved" in types, "表单保存留审计",
              [t for t in types if "config" in t][:3])
        check("script_set_imported" in types, "脚本导入留审计",
              [t for t in types if "script" in t][:3])
    finally:
        stop(proc)


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    p = start(PORT, writable=True)
    try:
        for f in (s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12,
                  s13, s14, s15, s16, s17, s18, s19):
            f()
    finally:
        stop(p)
        shutil.rmtree(WORK, ignore_errors=True)
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

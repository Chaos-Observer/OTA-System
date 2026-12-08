# -*- coding: utf-8 -*-
"""Web 管理接口 - 标准库 http.server，无第三方依赖。

部署形态：
  边缘侧  python -m ota.cli web --host 127.0.0.1 --port 8080 --state-root .ota-state
  服务侧  python -m ota.cli web --host 0.0.0.0 --port 8080 --token <secret>

安全：默认只读；写操作需显式 --writable；可设 token 要求 Bearer 认证。
Get 接口全只读，所有写操作都审计（经 Framework 的 _audit）。
"""

import argparse
import hmac
import json
import mimetypes
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from .auditor import as_dict
from .engine import Framework
from .models import Rollout, ScriptResult
from .storage import Store

WEB_ROOT = os.path.dirname(os.path.abspath(__file__))
WEB_UI_VERSION = "2.8"


def plain(obj: Any) -> Any:
    """领域对象递归转 JSON 结构。"""
    if hasattr(obj, "value"):
        return obj.value
    if hasattr(obj, "__dict__"):
        return {k: plain(v) for k, v in obj.__dict__.items()}
    if isinstance(obj, dict):
        return {k: plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [plain(v) for v in obj]
    return obj


class WebState:
    """Web 服务持有的框架状态。每次请求重新构造 Framework（共享同一 db/wal）。"""

    def __init__(self, state_root: str, level: int = 1, node_id: str = "",
                 token: str = "", writable: bool = False,
                 script_dir: str = "", upper_state: str = "",
                 config_root: str = "config", transport=None, notifier=None,
                 daemon=None):
        self.state_root = state_root
        self.level = level
        self.node_id = node_id
        self.token = token
        self.writable = writable
        self.script_dir = script_dir
        self.upper_state = upper_state
        self.config_root = config_root
        from .transport import InProcessTransport
        self.transport = transport or InProcessTransport()
        self.notifier = notifier
        self.daemon = daemon
        os.makedirs(state_root, exist_ok=True)

    def fw(self) -> Framework:
        from .auditor import AuditLog
        f = Framework(self.level, Store(os.path.join(self.state_root, "ota.db")),
                      AuditLog(os.path.join(self.state_root, "audit.wal")),
                      node_id=self.node_id)
        # 每次请求都是新框架实例：从持久化的子视图重算本级视图，
        # 否则仪表盘与级联上报会显示初始的 UNKNOWN。
        f.recompute_view()
        return f


class ApiError(Exception):
    def __init__(self, code: int, msg: str):
        self.code = code
        self.msg = msg
        super().__init__(msg)


class OtaHandler(BaseHTTPRequestHandler):
    server_version = "OTA-Web/1.0"
    state: WebState = None   # 由 main() 注入

    def log_message(self, fmt, *args):
        sys.stderr.write("[web] %s %s\n" % (self.address_string(), fmt % args))

    # ---------------- 基础响应 ----------------
    def _send(self, code: int, data: Any, ctype: str = "application/json") -> None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
        else:
            body = data.encode("utf-8") if isinstance(data, str) else data
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _auth(self) -> None:
        token = self.state.token
        if not token:
            return
        header = self.headers.get("Authorization", "")
        if not (header.startswith("Bearer ") and
                hmac.compare_digest(header[7:], token)):
            raise ApiError(401, "需要 Bearer token")

    def _body(self) -> Dict:
        n = int(self.headers.get("Content-Length", "0"))
        if n <= 0:
            return {}
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise ApiError(400, "非法 JSON: " + str(e))
        if not isinstance(d, dict):
            raise ApiError(400, "请求体必须是对象")
        return d

    def _require_writable(self) -> None:
        if not self.state.writable:
            raise ApiError(403, "服务为只读模式（启动时加 --writable 开启写操作）")

    def _dispatch(self, method: str) -> None:
        try:
            self._auth()
            p = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(p.path)
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(p.query).items()}
            body = self._body() if method == "POST" else {}
            if path.startswith("/api/"):
                result = self._api(method, path[5:], query, body)
                self._send(200, {"ok": True, "data": result})
            elif method == "GET" and (path == "/" or path == "/index.html"):
                self._static("index.html")
            elif method == "GET" and path == "/app.js":
                self._static("app.js")
            elif method == "GET" and path == "/style.css":
                self._static("style.css")
            elif method == "GET" and path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                raise ApiError(404, "未找到: " + path)
        except ApiError as e:
            self._send(e.code, {"ok": False, "error": e.msg})
        except Exception as e:
            self._send(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

    def _static(self, name: str) -> None:
        path = os.path.join(WEB_ROOT, "web", name)
        if not os.path.exists(path):
            raise ApiError(404, "静态文件不存在: " + name)
        with open(path, "rb") as f:
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._send(200, f.read(), ctype)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_HEAD(self):
        """HEAD 探测：按 GET 路由但不返回响应体，避免浏览器/监控拿到 501。"""
        try:
            self._auth()
            p = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(p.path)
            if path.startswith("/api/"):
                self._api("GET", path[5:], {}, {})
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except ApiError as e:
            self.send_response(e.code)
            self.send_header("Content-Length", "0")
            self.end_headers()

    # ---------------- API 路由 ----------------
    def _api(self, method: str, path: str, q: Dict, b: Dict) -> Any:
        fw = self.state.fw()
        parts = [x for x in path.split("/") if x]

        if method == "GET":
            if path == "meta":
                return {
                    "status": "ok", "version": WEB_UI_VERSION,
                    "level": fw.level, "node": fw.node_id,
                    "writable": self.state.writable,
                    "token_required": bool(self.state.token),
                    "config_root": self.state.config_root,
                    "state_root": self.state.state_root,
                    "features": {
                        "executor": bool(self.state.script_dir),
                        "daemon": bool(self.state.daemon),
                        "audit": True, "bundle": True, "simulation": True,
                    },
                }
            if path == "overview":
                return self._overview(fw)
            if path == "instances":
                return [plain(i) for i in fw.store.list_instances()]
            if len(parts) == 2 and parts[0] == "instances":
                inst = fw.store.load_instance(parts[1])
                if not inst:
                    raise ApiError(404, "实例不存在")
                return plain(inst)
            if path == "archives":
                rows = fw.store.conn.execute(
                    "SELECT version_set_id,version FROM archives").fetchall()
                return [plain(fw.store.load_archive(r["version_set_id"], r["version"]))
                        for r in rows]
            if path == "runs":
                return [self._run_brief(r) for r in fw.store.list_runs()]
            if len(parts) == 2 and parts[0] == "runs":
                run = fw.get_run(parts[1])
                if not run:
                    raise ApiError(404, "切换单不存在")
                return plain(run)
            if len(parts) == 3 and parts[0] == "runs" and parts[2] == "timeline":
                run = fw.get_run(parts[1])
                if not run:
                    raise ApiError(404, "切换单不存在")
                events = []
                task_ids = {t.task_id for t in run.tasks}
                for e in fw.audit.events():
                    payload = getattr(e, "payload", {}) or {}
                    # 任务级事件的 payload 只有 task_id，没有 run_id
                    if (payload.get("run_id") == run.run_id
                            or payload.get("task_id") in task_ids):
                        events.append(as_dict(e))
                return {"run_id": run.run_id, "count": len(events), "events": events}
            if path == "audit":
                evs = fw.audit.events(q.get("type") or None)
                actor = (q.get("actor") or "").strip()
                keyword = (q.get("q") or "").strip().lower()
                if actor:
                    evs = [e for e in evs if getattr(e, "actor", "") == actor]
                if keyword:
                    kept = []
                    for e in evs:
                        blob = json.dumps(as_dict(e), ensure_ascii=False, sort_keys=True).lower()
                        if keyword in blob:
                            kept.append(e)
                    evs = kept
                total = len(evs)
                if ("last" in q) and ("offset" not in q) and ("limit" not in q):
                    tail = evs[-int(q.get("last", "200")):]
                    return {"chain_valid": fw.audit.chain_valid(), "total": total,
                            "events": [as_dict(e) for e in tail]}
                offset = max(0, int(q.get("offset", "0")))
                limit = max(1, min(500, int(q.get("limit", "50"))))
                page = evs[offset:offset + limit]
                return {"chain_valid": fw.audit.chain_valid(), "total": total,
                        "offset": offset, "limit": limit,
                        "events": [as_dict(e) for e in page]}
            if path == "health":
                return {"status": "ok", "level": fw.level, "node": self.state.node_id,
                        "writable": self.state.writable, "config_root": self.state.config_root}
            if path == "config/rules":
                from .rules import load_rule_template
                return plain(load_rule_template(os.path.join(self.state.config_root,
                                                             "rules.schema.yaml")))
            if path == "config/types":
                from .rules import load_type_template
                d = os.path.join(self.state.config_root, "types")
                return [plain(load_type_template(os.path.join(d, f)))
                        for f in sorted(os.listdir(d)) if f.endswith(".yaml")]
            if path == "config/instances":
                from .rules import load_instance
                d = os.path.join(self.state.config_root, "instances")
                return [plain(load_instance(os.path.join(d, f)))
                        for f in sorted(os.listdir(d)) if f.endswith(".yaml")]
            if path == "config/files":
                from .config_watch import ConfigWatcher
                from .rules import config_paths
                w = ConfigWatcher(config_paths(self.state.config_root))
                return [{"path": os.path.relpath(p, self.state.config_root),
                         "size": os.path.getsize(p) if os.path.exists(p) else 0,
                         "exists": os.path.exists(p)} for p in w.paths]
            if path == "config/manifests":
                from .rules import load_archive, load_type_template, validate_archive
                d = os.path.join(self.state.config_root, "manifests")
                out = []
                for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
                    if not f.endswith(".json"):
                        continue
                    item = {"name": f, "version_set_id": "", "version": "",
                            "type_id": "", "errors": []}
                    try:
                        arc = load_archive(os.path.join(d, f))
                        item.update({"version_set_id": arc.version_set_id,
                                     "version": arc.version, "type_id": arc.type_id})
                        tt_path = os.path.join(self.state.config_root, "types",
                                               arc.type_id + ".yaml")
                        item["errors"] = (validate_archive(arc, load_type_template(tt_path))
                                          if os.path.isfile(tt_path) else ["类型模板不存在"])
                    except Exception as exc:
                        item["errors"] = [str(exc)]
                    out.append(item)
                return out
            if path == "config/plan":
                from .rules import (load_archive, load_instance, load_rule_template,
                                    load_type_template, validate_archive, validate_contract,
                                    validate_instance, validate_type_template)
                root = self.state.config_root
                rules = load_rule_template(os.path.join(root, "rules.schema.yaml"))
                contract_errors = validate_contract(rules)
                out = [{"kind": "contract", "name": "rules vs engine",
                        "errors": contract_errors}]
                tdir = os.path.join(root, "types")
                tts = {}
                for f in sorted(os.listdir(tdir)):
                    if f.endswith(".yaml"):
                        tt = load_type_template(os.path.join(tdir, f))
                        tts[tt.type_id] = tt
                        out.append({"kind": "type", "name": tt.type_id,
                                    "errors": validate_type_template(tt, rules)})
                idir = os.path.join(root, "instances")
                for f in sorted(os.listdir(idir)):
                    if f.endswith(".yaml"):
                        inst = load_instance(os.path.join(idir, f))
                        out.append({"kind": "instance", "name": inst.instance_id,
                                    "errors": validate_instance(inst, tts.get(inst.type_id), rules)
                                    if inst.type_id in tts else ["类型模板不存在"]})
                mdir = os.path.join(root, "manifests")
                for f in sorted(os.listdir(mdir)):
                    if f.endswith(".json"):
                        arc = load_archive(os.path.join(mdir, f))
                        tt = tts.get(arc.type_id)
                        out.append({"kind": "archive", "name": arc.version_set_id + "/" + arc.version,
                                    "errors": validate_archive(arc, tt) if tt else ["类型模板不存在"]})
                return {"ok": all(not x["errors"] for x in out), "items": out}
            if path == "operations":
                return {
                    "dispatchable": {r.run_id: fw.dispatchable(r.run_id)
                                     for r in fw.store.list_runs() if not r.closed},
                    "locks": {i.instance_id: i.locked_by for i in fw.store.list_instances()},
                    "leases": [{"task_id": t.task_id, "owner": t.claimed_by,
                                "until": t.lease_until} for r in fw.store.list_runs()
                               for t in r.tasks if t.claimed_by],
                    "child_views": fw.store.load_child_views_meta(),
                    "view_status": fw.view_status,
                }
            if path == "capabilities":
                from .errors import CATALOG
                from .plugin import PluginRegistry
                from .transport import InProcessTransport
                return {
                    "error_codes": [plain(i) for i in CATALOG.values()],
                    "plugins": sorted(PluginRegistry()._plugins.keys()),
                    "transport": "InProcessTransport" if isinstance(self.state.transport, InProcessTransport) else type(self.state.transport).__name__,
                    "notifier": type(self.state.notifier).__name__ if getattr(self.state, "notifier", None) else "AuditNotifier",
                    "executor": bool(self.state.script_dir),
                    "daemon": bool(self.state.daemon),
                    "audit_chain": fw.audit.chain_valid(),
                }
            if path == "versions/resolve":
                arc = fw.resolve_version(q["version_set"], q.get("policy", "latest"),
                                         q.get("version", ""), q.get("device_type", ""))
                return plain(arc) if arc else None
            if path == "audit/batch":
                return fw.export_audit_batch(int(q.get("since", "0")))
            if path == "simulation/catalog":
                from .sim_registry import SCENARIOS, scenario_info
                return [scenario_info(k, v) for k, v in SCENARIOS.items()]
            if path == "bundle/inspect":
                from .bundle import inspect_bundle
                bp = q.get("path", "")
                if not bp or not os.path.isfile(bp):
                    raise ApiError(400, "迁移包不存在")
                return inspect_bundle(bp, verify=q.get("verify") == "1")
            raise ApiError(404, "未知 GET 接口: " + path)

        if method == "POST":
            self._require_writable()
            if path == "runs":
                op = b.get("operator") or "web"
                return plain(fw.create_run(
                    b["instance_id"], op, b["target_version"],
                    b.get("target_hash", ""),
                    Rollout(**b["rollout"]) if b.get("rollout") else None))
            if len(parts) == 3 and parts[0] == "runs" and parts[2] in (
                    "approve", "reject", "execute", "abort", "rollback"):
                run_id, action = parts[1], parts[2]
                op = b.get("operator") or "web"
                if action == "approve":
                    return plain(fw.approve_run(run_id, op, int(b.get("level", 1))))
                if action == "reject":
                    return plain(fw.reject_run(run_id, op, b.get("reason", "")))
                if action == "abort":
                    return plain(fw.abort_run(run_id, op))
                if action == "rollback":
                    return plain(fw.confirm_rollback(run_id, op))
                if action == "execute":
                    from .executor import CallableRunner, Executor
                    ex = Executor(fw, script_dir=self.state.script_dir or b.get("script_dir", ""))
                    return ex.execute_ready(run_id)
            if path == "report":
                from .scripts import parse_result
                ok, msg = fw.handle_result(b["run_id"], parse_result(b["result"]))
                return {"accepted": ok, "message": msg}
            if path == "tick":
                return {"timeouts": fw.tick()}
            if path == "cascade-report":
                aggregate = fw.sync_view_from_run(b["run_id"]) if b.get("run_id") else fw.view_status
                upper = Framework(max(0, fw.level - 1),
                                  Store(os.path.join(self.state.upper_state, "ota.db")),
                                  __import__("ota").AuditLog(os.path.join(self.state.upper_state, "audit.wal")),
                                  node_id="U")
                fw.report_up(upper, aggregate)
                return {"aggregate": aggregate, "upper_view": upper.view_status}
            if path == "config/instances":
                # 创建/更新实例配置：写 YAML 前先校验，锁定实例禁止覆盖
                from .rules import (load_rule_template, load_type_template,
                                    validate_instance)
                import yaml
                iid = b.get("instance_id", "")
                if not iid or not iid.replace("-", "").replace("_", "").isalnum():
                    raise ApiError(400, "instance_id 不合法")
                root = self.state.config_root
                rules = load_rule_template(os.path.join(root, "rules.schema.yaml"))
                tt_path = os.path.join(root, "types", b.get("type_id", "") + ".yaml")
                if not os.path.isfile(tt_path):
                    raise ApiError(400, "类型模板不存在: " + b.get("type_id", ""))
                from .models import (DeviceSelector, ScriptRef, Strategy,
                                     TargetVersionPtr, Instance)
                inst = Instance(
                    instance_id=iid, device_type=b.get("device_type", ""),
                    type_id=b["type_id"],
                    target_version_ptr=TargetVersionPtr(
                        version_set=b.get("version_set", "vs-robot-mcu"),
                        version=b.get("version", "1.0.0"),
                        artifact_hash=b.get("artifact_hash", "")),
                    script_ref=ScriptRef(
                        script_set_id=b.get("script_set_id", ""),
                        script_version=b.get("script_version", "1.0.0"),
                        script_hash=b.get("script_hash", ""),
                        script_dir=b.get("script_dir", "")),
                    strategy=Strategy(**{k: v for k, v in b.get("strategy", {}).items()
                                         if k in Strategy.__dataclass_fields__}),
                    device_selector=DeviceSelector(
                        match_labels=b.get("match_labels", {}),
                        exclude_device_ids=b.get("exclude_device_ids", []),
                        member_snapshot=b.get("member_snapshot", []),
                        captured_at=b.get("captured_at", "")),
                    rule_version=rules.rule_version)
                errs = validate_instance(inst, load_type_template(tt_path), rules)
                if errs:
                    raise ApiError(400, "; ".join(errs))
                old = fw.store.load_instance(iid)
                if old and old.locked_by:
                    raise ApiError(409, "实例已锁定: " + old.locked_by)
                # 序列化为 YAML
                payload = {
                    "instance_id": inst.instance_id, "device_type": inst.device_type,
                    "type_id": inst.type_id, "rule_version": inst.rule_version,
                    "target_version_ptr": plain(inst.target_version_ptr),
                    "script_ref": plain(inst.script_ref),
                    "strategy": plain(inst.strategy),
                    "device_selector": {
                        "match_labels": inst.device_selector.match_labels,
                        "exclude_device_ids": inst.device_selector.exclude_device_ids},
                    "member_snapshot": {
                        "captured_at": inst.device_selector.captured_at,
                        "device_ids": inst.device_selector.member_snapshot},
                }
                path = os.path.join(root, "instances", iid + ".yaml")
                with open(path, "w", encoding="utf-8", newline="\n") as f:
                    yaml.safe_dump(payload, f, allow_unicode=True, sort_keys=False)
                fw.register_instance(inst)
                fw.append_audit("instance_config_saved", b.get("operator") or "web",
                                {"instance_id": iid, "path": path})
                return plain(inst)
            if path == "config/reload":
                from .config_watch import ConfigWatcher
                from .rules import (config_paths, load_instance, load_rule_template,
                                    load_type_template, validate_instance)
                root = self.state.config_root
                watcher = ConfigWatcher(config_paths(root))
                changed = watcher.changed()
                rules = load_rule_template(os.path.join(root, "rules.schema.yaml"))
                tdir = os.path.join(root, "types")
                idir = os.path.join(root, "instances")
                loaded, skipped = [], []
                for f in sorted(os.listdir(idir)):
                    if not f.endswith(".yaml"):
                        continue
                    inst = load_instance(os.path.join(idir, f))
                    old = fw.store.load_instance(inst.instance_id)
                    if old and old.locked_by:
                        skipped.append({"instance": inst.instance_id, "reason": "locked"})
                        continue
                    tt_path = os.path.join(tdir, inst.type_id + ".yaml")
                    if not os.path.exists(tt_path):
                        skipped.append({"instance": inst.instance_id, "reason": "no type template"})
                        continue
                    errs = validate_instance(inst, load_type_template(tt_path), rules)
                    if errs:
                        skipped.append({"instance": inst.instance_id, "reason": "; ".join(errs)})
                        continue
                    fw.register_instance(inst)
                    loaded.append(inst.instance_id)
                fw.append_audit("config_reloaded", b.get("operator") or "web",
                                {"changed": changed, "loaded": loaded, "skipped": skipped})
                return {"changed": changed, "loaded": loaded, "skipped": skipped}
            if len(parts) == 4 and parts[0] == "config" and parts[1] == "instances" \
                    and parts[3] == "delete":
                iid = b.get("instance_id", "")
                path = os.path.join(self.state.config_root, "instances", iid + ".yaml")
                if not os.path.isfile(path):
                    raise ApiError(404, "实例配置不存在")
                old = fw.store.load_instance(iid)
                if old and old.locked_by:
                    raise ApiError(409, "实例已锁定，不能删除: " + old.locked_by)
                os.remove(path)
                fw.append_audit("instance_config_deleted", b.get("operator") or "web",
                                {"instance_id": iid})
                return {"deleted": iid}
            if path == "versions/publish":
                from .rules import load_archive, validate_archive
                from .rules import load_type_template
                # 安全：只接受 manifests 目录下的相对文件名，拒绝绝对路径与 .. 穿越
                name = b.get("path", "")
                if not isinstance(name, str) or not name or \
                        os.path.basename(name) != name or name in (".", ".."):
                    raise ApiError(400, "path 必须是 manifests 目录下的文件名")
                base = os.path.abspath(os.path.join(self.state.config_root, "manifests"))
                target = os.path.abspath(os.path.join(base, name))
                if os.path.commonpath([base, target]) != base or not os.path.isfile(target):
                    raise ApiError(400, "版本档文件不存在或越界")
                arc = load_archive(target)
                tt_path = os.path.join(self.state.config_root, "types", arc.type_id + ".yaml")
                if os.path.exists(tt_path):
                    errs = validate_archive(arc, load_type_template(tt_path))
                    if errs:
                        raise ApiError(400, "; ".join(errs))
                fw.publish_archive(arc)
                return plain(arc)
            if path == "versions/gc":
                removed = fw.gc_versions(b["version_set"], int(b.get("retain", 5)),
                                         b.get("protect", []))
                return {"removed": removed}
            if path == "audit/import":
                ok, msg = fw.import_audit_batch(b.get("batch", {}))
                return {"accepted": ok, "message": msg}
            if path == "simulation/run":
                from .sim_registry import SCENARIOS, run_scenario
                name = b.get("scenario", "")
                if name not in SCENARIOS:
                    raise ApiError(404, "未知模拟场景: " + name)
                try:
                    return run_scenario(name, b.get("params", {}))
                except ValueError as e:
                    raise ApiError(400, "模拟场景执行失败: " + str(e))
            if path == "bundle/create":
                from .bundle import create_bundle
                out = b.get("output", "")
                if not out or not os.path.isabs(out):
                    raise ApiError(400, "output 必须是绝对路径")
                return create_bundle(b.get("instance_id", ""), self.state.config_root,
                                     out, scripts_root=b.get("scripts_root", ""),
                                     with_archives=bool(b.get("with_archives")),
                                     with_members=bool(b.get("with_members")),
                                     operator=b.get("operator") or "web")
            if path == "bundle/import":
                from .bundle import import_bundle
                bp = b.get("path", "")
                if not bp or not os.path.isfile(bp):
                    raise ApiError(400, "迁移包不存在")
                return import_bundle(bp, self.state.config_root,
                                     scripts_root=b.get("scripts_root", ""),
                                     operator=b.get("operator") or "web",
                                     force=bool(b.get("force")))
            raise ApiError(404, "未知 POST 接口: " + path)
        raise ApiError(405, "不支持的方法: " + method)

    @staticmethod
    def _run_brief(r) -> Dict:
        return {
            "run_id": r.run_id, "instance_id": r.instance_id,
            "status": r.status.value, "kind": r.kind,
            "approval_state": r.approval_state, "closed": r.closed,
            "target_version": r.target_version, "from_version": r.from_version,
            "created_at": r.created_at, "summary": r.summary,
        }

    @staticmethod
    def _overview(fw: Framework) -> Dict:
        runs = fw.store.list_runs()
        active = [r for r in runs if not r.closed]
        return {
            "instances": len(fw.store.list_instances()),
            "runs": len(runs), "active_runs": len(active),
            "archives": fw.store.conn.execute("SELECT COUNT(*) FROM archives").fetchone()[0],
            "audit_events": fw.audit.count(), "chain_valid": fw.audit.chain_valid(),
            "recent_runs": [OtaHandler._run_brief(r) for r in runs[-5:]],
            "child_views": fw.store.load_child_views(),
            "view_status": fw.view_status,
        }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="OTA Web 管理界面（标准库，无第三方依赖）")
    p.add_argument("--state-root", default=".ota-state")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--level", type=int, default=1)
    p.add_argument("--node", default="")
    p.add_argument("--token", default="", help="Bearer token；不设则无认证")
    p.add_argument("--writable", action="store_true", help="允许写操作（默认只读）")
    p.add_argument("--script-dir", default="", help="执行器脚本目录")
    p.add_argument("--upper-state", default="", help="级联上报上级状态目录")
    p.add_argument("--config-root", default="config", help="配置文件根目录")
    a = p.parse_args(argv)

    upper = a.upper_state or os.path.join(a.state_root, "upper")
    OtaHandler.state = WebState(a.state_root, a.level, a.node, a.token,
                                a.writable, a.script_dir, upper,
                                config_root=a.config_root)
    srv = ThreadingHTTPServer((a.host, a.port), OtaHandler)
    print("[web] http://%s:%d  level=%d writable=%s token=%s" %
          (a.host, a.port, a.level, a.writable, "on" if a.token else "off"), flush=True)
    try:
        srv.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n[web] 已停止", flush=True)
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

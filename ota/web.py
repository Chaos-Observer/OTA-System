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
                 script_dir: str = "", upper_state: str = ""):
        self.state_root = state_root
        self.level = level
        self.node_id = node_id
        self.token = token
        self.writable = writable
        self.script_dir = script_dir
        self.upper_state = upper_state
        os.makedirs(state_root, exist_ok=True)

    def fw(self) -> Framework:
        from .auditor import AuditLog
        return Framework(self.level, Store(os.path.join(self.state_root, "ota.db")),
                         AuditLog(os.path.join(self.state_root, "audit.wal")),
                         node_id=self.node_id)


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

    # ---------------- API 路由 ----------------
    def _api(self, method: str, path: str, q: Dict, b: Dict) -> Any:
        fw = self.state.fw()
        parts = [x for x in path.split("/") if x]

        if method == "GET":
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
            if path == "audit":
                evs = fw.audit.events(q.get("type") or None)
                return {"chain_valid": fw.audit.chain_valid(),
                        "total": len(evs), "events": [as_dict(e) for e in evs[-int(q.get("last", "200")):]]}
            if path == "health":
                return {"status": "ok", "level": fw.level, "node": fw.node_id,
                        "writable": self.state.writable}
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
    a = p.parse_args(argv)

    upper = a.upper_state or os.path.join(a.state_root, "upper")
    OtaHandler.state = WebState(a.state_root, a.level, a.node, a.token,
                                a.writable, a.script_dir, upper)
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

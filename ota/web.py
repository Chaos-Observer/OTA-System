# -*- coding: utf-8 -*-
"""Web 管理接口 - 标准库 http.server，无第三方依赖。

部署形态：
  边缘侧  python -m ota.cli web --host 127.0.0.1 --port 8080 --state-root .ota-state
  服务侧  python -m ota.cli web --host 0.0.0.0 --port 8080 --token <secret>

安全：默认只读；写操作需显式 --writable；可设 token 要求 Bearer 认证。
Get 接口全只读，所有写操作都审计（经 Framework 的 _audit）。
"""

import argparse
import base64
import hmac
import json
import mimetypes
import os
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

# 请求体上限按端点分级：默认 1MB 对普通 JSON 足够；配置文件与脚本是上限 2MB 的
# 文本，经 JSON 转义后可能接近翻倍；脚本集 zip 走 base64 还要再放大 4/3。
MAX_BODY = 1 << 20                  # 普通接口 1 MB
MAX_CONFIG_BODY = 4 << 20           # 配置 / 脚本单文件 4 MB
MAX_UPLOAD_BODY = 16 << 20          # 脚本集 zip 上传 16 MB


def body_limit(path: str) -> int:
    """按端点返回请求体上限。path 已去掉 /api/ 前缀。"""
    if path == "scripts/upload":
        return MAX_UPLOAD_BODY
    if path in ("config/file", "scripts/file", "versions/upload"):
        return MAX_CONFIG_BODY
    return MAX_BODY
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# 类型模板的 type_id 比通用 id 更严：它同时是文件名（types/<id>.yaml）
# 和实例里的引用键，大写与点号会让 Linux/Windows 上的行为不一致。
_TYPE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")


def safe_id(value: Any, what: str) -> str:
    """标识符白名单校验：只允许字母数字与 ._-，拒绝路径穿越。"""
    if not isinstance(value, str) or not _ID_RE.match(value) or ".." in value:
        raise ApiError(400, what + " 不合法")
    return value


def safe_int(value: Any, what: str, default: int = 0,
             lo: int = 0, hi: int = 10 ** 9) -> int:
    """查询参数转整数：缺省用 default，非法值报 400 而不是 500。"""
    if value is None or value == "":
        return max(lo, min(hi, default))
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, what + " 必须是整数")
    return max(lo, min(hi, n))

from .auditor import as_dict
from .config_api import ConfigApiError, _atomic_write_text
from .engine import Framework
from .errors import classify
from .models import Rollout
from .script_contract import ENTRYPOINTS
from . import settings as ota_settings
from .storage import Store

WEB_ROOT = os.path.dirname(os.path.abspath(__file__))
WEB_UI_VERSION = "2.12.8"


# 配置落盘统一走 config_api._atomic_write_text（写临时文件 + 原子替换）。
# 原先这里有一份同实现副本，但它重试分支用了 time.sleep 却没 import time ——
# 只在「Windows 上目标文件被占用（PermissionError）」这条路径上才会踩到，
# 属于平时测不出来、恰好在最需要重试的时候抛 NameError 的一类缺陷。
# 既然 config_api 已有同一份实现，就只留一处。


def _deep_merge(base: Dict, over: Dict) -> Dict:
    """递归合并：`over` 覆盖同名键，`base` 独有的键原样保留。

    表单保存时用它保住"表单没覆盖的契约字段"。只合并 dict —— 列表一律整体替换，
    因为"合并两个列表"（是追加还是覆盖？）没有唯一正确答案，猜错就是在改语义。
    """
    out = dict(base or {})
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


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
    """Web 服务持有的框架状态。整个进程复用同一个 Framework。"""

    def __init__(self, state_root: str, level: int = 1, node_id: str = "",
                 token: str = "", writable: bool = False,
                 script_dir: str = "", upper_state: str = "",
                 config_root: str = "config", transport=None, notifier=None,
                 daemon=None, settings: Optional[Dict[str, Any]] = None,
                 port: int = 0):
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
        self._fw: Optional[Framework] = None
        self._fw_lock = threading.Lock()
        # 实例配置保存是「查锁定 -> 写 YAML -> 登记」的整体，并发编辑同一实例
        # 会互相覆盖。这里用一把进程内锁串行化即可（不做乐观锁/版本号）。
        # 局限：只覆盖单个 Web 进程；两个 Web 进程同时写同一 config_root
        # 不在处理范围。
        self.config_lock = threading.Lock()
        # 运行设置（config/settings.yaml）。由 main() 读进来，之后 GET/POST
        # `settings` 接口读写它。**只存扁平化后的生效值**，不存原始文档 ——
        # 「界面显示的」和「代码实际用的」必须是同一份数据，否则就会出现
        # v2.12.4 那种「侧边栏写 2、仪表盘写 4」的分叉。
        self.port = port
        self.settings: Dict[str, Any] = dict(settings or {})
        self.operator_default: str = self.settings.get("web.operator_default") or "web"
        # 启动参数里显式给了 --writable 就以命令行为准：命令行是更强的意志，
        # 界面上把它关掉仍可关（见 apply_settings），但启动时命令行开着就开着。
        # 记住"可写是命令行给的"：设置页要能说清「为什么文件里写 false、实际却可写」，
        # 否则用户只会看到一条含糊的"有人手工改过文件？"
        self.writable_from_cli = bool(writable)
        if writable:
            self.settings["web.writable"] = True
            self.writable = True
        else:
            self.writable = bool(self.settings.get("web.writable"))
        os.makedirs(state_root, exist_ok=True)

    def bundle_dir(self) -> str:
        d = os.path.abspath(os.path.join(self.state_root, "bundles"))
        os.makedirs(d, exist_ok=True)
        return d

    def bundle_path(self, name: Any, must_exist: bool) -> str:
        """迁移包只允许放在 <state_root>/bundles/ 下，且只能给文件名。

        审查发现：旧接口接受任意绝对路径，可读取/写入服务进程权限内的任意文件。
        """
        if (not isinstance(name, str) or not name
                or os.path.basename(name) != name or name in (".", "..")):
            raise ApiError(400, "包名必须是文件名（保存在状态目录 bundles/ 下）")
        base = self.bundle_dir()
        target = os.path.abspath(os.path.join(base, name))
        if os.path.commonpath([base, target]) != base:
            raise ApiError(400, "包路径越界")
        if must_exist and not os.path.isfile(target):
            raise ApiError(404, "迁移包不存在: " + name)
        return target

    def fw(self) -> Framework:
        """返回共享的框架实例。

        审查发现：旧实现每个请求都新建 Store + AuditLog，而 AuditLog 会全量解析
        整个 audit.wal；守护循环每 5 秒写一条事件时，Web 每次请求都要重读上万行
        JSON。这里复用连接，并在每次请求前增量同步审计尾部与级联视图。
        """
        with self._fw_lock:
            if self._fw is None:
                from .auditor import AuditLog
                # 审计轮转与判死阈值都从设置来。原先这里写死 AuditLog(path)，
                # 等于 Web 进程不管设置多少都不轮转 —— 设置页上会出现「显示 200，
                # 实际不限」的假象，正是本项目反复强调要避免的那类不一致。
                mb = float(self.settings.get("audit.rotate_mb") or 0)
                ev = int(self.settings.get("audit.rotate_events") or 0)
                self._fw = Framework(
                    self.level, Store(os.path.join(self.state_root, "ota.db")),
                    AuditLog(os.path.join(self.state_root, "audit.wal"),
                             max_bytes=int(mb * 1024 * 1024) if mb else 0,
                             max_events=ev),
                    node_id=self.node_id,
                    stale_after=float(self.settings.get("executor.stale_after") or 0))
            self._fw.audit.refresh()
            self._fw.recompute_view()
            return self._fw


    def apply_settings(self, flat: Dict[str, Any]) -> List[str]:
        """把设置应用到**已经活着**的对象上，返回「需重启才生效」的键。

        为什么运行期直接改属性而不要求重启：现场单机、没有终端，重启意味着有人
        走到机器跟前。这几项都是普通属性，下一次判断就读到新值，没必要重启。

        但改完之后 `fw` 可能是 None（还没被任何请求触发过），这时只更新
        `self.settings`，等首次构造 Framework 时自然读到新值 —— 两条路径得到
        同一个结果，不需要特判。
        """
        self.settings.update(flat)
        self.writable = bool(self.settings.get("web.writable"))
        self.operator_default = self.settings.get("web.operator_default") or "web"
        mb = float(self.settings.get("audit.rotate_mb") or 0)
        ev = int(self.settings.get("audit.rotate_events") or 0)
        fw = self._fw
        if fw is not None:
            fw.stale_after = float(self.settings.get("executor.stale_after") or 0)
            fw.audit.max_bytes = int(mb * 1024 * 1024) if mb else 0
            fw.audit.max_events = ev
        return []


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
            # 不排序键：映射的**顺序本身是业务语义**。全局 sort_keys 会把
            # task_state_machine.transitions 按字母排成 CANCELLED/FAILED/PENDING…，
            # 规则表单照这个顺序渲染，"状态迁移"读起来就没有起点也没有流向
            # （实测量到，截图里 CANCELLED 排第一）。审计摘要的稳定性不依赖这里 ——
            # 它在 auditor 内部单独 sort_keys，那处保留。
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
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

    def _body(self, limit: int = MAX_BODY) -> Dict:
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            raise ApiError(400, "Content-Length 非法")
        if n > limit:
            raise ApiError(413, "请求体过大（上限 %d 字节）" % limit)
        if n <= 0:
            return {}
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise ApiError(400, "非法 JSON: " + str(e))
        if not isinstance(d, dict):
            raise ApiError(400, "请求体必须是对象")
        return d

    def _check_write_request(self) -> None:
        """写请求的跨站防护（CSRF）。

        浏览器可以在任意站点用简单请求向本服务发 POST，因此要求：
        1. Content-Type 必须是 application/json（简单请求无法伪造，会触发预检）
        2. Sec-Fetch-Site 不得是 cross-site；带 Origin 时必须与 Host 一致
        没有 Origin/Sec-Fetch-* 的命令行客户端（curl、脚本）不受影响。
        """
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "写操作要求 Content-Type: application/json")
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            raise ApiError(403, "跨站请求被拒绝")
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host", "")
            if urllib.parse.urlsplit(origin).netloc != host:
                raise ApiError(403, "跨站请求被拒绝")

    def _require_writable(self) -> None:
        if not self.state.writable:
            raise ApiError(403, "服务为只读模式（启动时加 --writable 开启写操作）")

    def _dispatch(self, method: str) -> None:
        try:
            self._auth()
            p = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(p.path)
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(p.query).items()}
            rel = path[5:] if path.startswith("/api/") else path
            body = self._body(body_limit(rel)) if method == "POST" else {}
            if method == "POST":
                self._check_write_request()
            if path.startswith("/api/"):
                result = self._api(method, path[5:], query, body)
                self._send(200, {"ok": True, "data": result})
            elif method == "GET" and (path == "/" or path == "/index.html"):
                self._static("index.html")
            elif method == "GET" and path == "/app.js":
                self._static("app.js")
            elif method == "GET" and path == "/text.js":
                self._static("text.js")
            elif method == "GET" and path == "/style.css":
                self._static("style.css")
            elif method == "GET" and path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                raise ApiError(404, "未找到: " + path)
        except ApiError as e:
            self._send(e.code, {"ok": False, "error": e.msg})
        except ConfigApiError as e:
            # config_api 自带 HTTP 语义状态码（404 / 409 / 413 / 400），直接透出
            self._send(e.code, {"ok": False, "error": e.msg})
        except (KeyError, TypeError) as e:
            # 请求体缺字段或类型不对属于客户端错误，不该是 500
            self._send(400, {"ok": False, "error": "请求参数错误: %s" % e})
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
                return [plain(a) for a in fw.store.list_archives()]
            if path == "runs":
                return [self._run_brief(r) for r in fw.store.list_runs()]
            if len(parts) == 2 and parts[0] == "runs":
                run = fw.get_run(parts[1])
                if not run:
                    raise ApiError(404, "切换单不存在")
                d = plain(run)
                # 错误码补一句人话。task.error_code 存的是脚本身报的原样值
                # （PRECHECK_REJECTED 这类自由字符串），现场拿到只能回文档查。
                # ota/errors.py 里本来就有归类表，这里顺手带上中文说明与是否可重试，
                # 前端就不必自己再维护一张映射。
                for t in d.get("tasks") or []:
                    code = (t.get("error_code") or "").strip()
                    if not code:
                        continue
                    try:
                        info = classify(code)
                        t["error_text"] = info.description
                        t["error_code_norm"] = info.code
                        t["error_retryable"] = info.retryable
                        t["error_severity"] = info.severity
                    except Exception:
                        t["error_text"] = ""
                return d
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
                # scope=all 才跨封存段扫描（成本 O(全部事件)）；默认只看活动段，
                # 但必须把"全部有多少条"一起回给前端 —— 早先只回活动段条数，
                # 轮转后界面显示"共 1 条"，而文件里有 8 条，看着像归档丢了。
                scope = (q.get("scope") or "active").strip().lower()
                if scope == "all":
                    evs = fw.audit.scan_all_events()
                else:
                    evs = fw.audit.events()
                if q.get("type"):
                    want = q.get("type")
                    evs = [e for e in evs if e.event_type == want]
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
                # 分段信息（v2.12）：轮转后 chain_valid 只覆盖当前视图，所以把段数
                # 和"活动段是否被截断"一并回给前端 —— 否则界面上的"链有效"会被
                # 误读成"全部历史都验过了"。
                seg = fw.audit.rotation_stats()
                base = {"chain_valid": fw.audit.chain_valid(), "total": total,
                        "scope": scope,
                        "total_all": fw.audit.total_events(),
                        "active_events": fw.audit.count(),
                        "sealed_segments": fw.audit.sealed_segments(),
                        "corrupted": len(fw.audit.corrupted),
                        "segments": seg["segments"], "segment": seg["segment"],
                        "audit_bytes": seg["total_bytes"],
                        "truncated": seg["truncated"]}
                if ("last" in q) and ("offset" not in q) and ("limit" not in q):
                    want = safe_int(q.get("last"), "last", 200, 1, 5000)
                    if scope == "all":
                        # 已扫描全量，直接取尾部；不再按视图截，否则封存段又丢一次。
                        tail = evs[-want:]
                        scope_out = "all"
                    elif not (q.get("type") or q.get("actor") or q.get("q")):
                        # 只取"最近 N 条"且无过滤时，从文件尾部倒着读，不整段读：
                        # 轮转刚发生时活动段只有接链事件一条，只看视图会让仪表盘的
                        # "最近审计"只剩 1 行，像是审计没在写。
                        tail = fw.audit.tail_events(want)
                        scope_out = "recent"
                    else:
                        tail = evs[-want:]
                        scope_out = "active"
                    # total 必须与本次实际返回的集合口径一致：返回了 8 条却说
                    # total=1，前端"共 1 条"而表里 8 行，又是一处自相矛盾。
                    return dict(base, scope=scope_out, total=len(tail),
                                active_events=fw.audit.count(),
                                events=[as_dict(e) for e in tail])
                offset = safe_int(q.get("offset"), "offset", 0)
                limit = safe_int(q.get("limit"), "limit", 50, 1, 500)
                page = evs[offset:offset + limit]
                return dict(base, offset=offset, limit=limit,
                            events=[as_dict(e) for e in page])
            if path == "audit/verify":
                # 跨段全链校验单独成端点：要读全部封存段，成本 O(全部事件)。不能并进
                # health / audit —— 那两个是每次请求都跑的，链长了会把界面拖死。
                res = fw.audit.verify_all()
                res["files"] = fw.audit.segments()
                return res
            if path == "health":
                # 真实探活：能读库、审计链完好才报 ok
                try:
                    fw.store.list_instances()
                    chain_ok = fw.audit.chain_valid()
                    status = "ok" if chain_ok else "degraded"
                except Exception as exc:
                    status, chain_ok = "error", False
                    return {"status": status, "error": str(exc), "level": fw.level,
                            "node": fw.node_id}
                seg = fw.audit.rotation_stats()
                return {"status": status, "level": fw.level, "node": fw.node_id,
                        "writable": self.state.writable,
                        "config_root": self.state.config_root,
                        "audit_chain": chain_ok,
                        # total_events 而不是 count()：轮转后 count() 只是活动段，
                        # 界面上写"审计事件 N"会把封存段的历史说成不存在。
                        "audit_events": fw.audit.total_events(),
                        "audit_corrupted": len(fw.audit.corrupted),
                        "audit_segments": seg["segments"],
                        "audit_bytes": seg["total_bytes"],
                        "audit_truncated": seg["truncated"]}
            if path == "config/rules":
                from .rules import load_rule_template
                return plain(load_rule_template(os.path.join(self.state.config_root,
                                                             "rules.schema.yaml")))
            if path == "config/types":
                from .rules import load_type_template
                d = os.path.join(self.state.config_root, "types")
                return [plain(load_type_template(os.path.join(d, f)))
                        for f in sorted(os.listdir(d)) if f.endswith(".yaml")]
            if path == "config/template-schema":
                return self._template_schema()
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
            if path == "config/list":
                from .config_api import list_config_files
                return list_config_files(self.state.config_root)
            if path == "config/file":
                from .config_api import read_config
                return read_config(self.state.config_root,
                                   q.get("kind") or "", q.get("name") or "")
            if path == "scripts":
                from .config_api import list_script_sets, scripts_root
                sroot = scripts_root(self.state.config_root)
                return {
                    "root": os.path.relpath(sroot, self.state.config_root).replace("\\", "/"),
                    "exists": os.path.isdir(sroot),
                    "entrypoints": list(ENTRYPOINTS),
                    "sets": list_script_sets(self.state.config_root),
                }
            if path == "scripts/file":
                from .config_api import read_script_file
                return read_script_file(self.state.config_root,
                                        q.get("set") or "", q.get("version") or "",
                                        q.get("filename") or "")
            if path == "scripts/check":
                from .config_api import check_script_set
                from .rules import load_rule_template
                rp = os.path.join(self.state.config_root, "rules.schema.yaml")
                rules = load_rule_template(rp) if os.path.isfile(rp) else None
                return check_script_set(self.state.config_root,
                                        q.get("set") or "", q.get("version") or "",
                                        rules)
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
            if path == "settings":
                return self._get_settings(fw)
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
                vs = safe_id(q.get("version_set"), "version_set")
                arc = fw.resolve_version(vs, q.get("policy", "latest"),
                                         q.get("version", ""), q.get("device_type", ""))
                return plain(arc) if arc else None
            if path == "audit/batch":
                # 默认（since=0）导出**跨段全量**：界面上的"导出批次"被当成拿走审计
                # 证据用，轮转后只给最后一段是缺证据，不是省流量。
                # 显式给 since>0 时保留旧的索引语义，但把范围写进返回体，避免误读。
                since = safe_int(q.get("since"), "since", 0)
                if since <= 0:
                    return fw.export_audit_batch_after("")
                batch = fw.export_audit_batch(since)
                batch["scope"] = "active_segment"
                return batch
            if path == "simulation/catalog":
                from .sim_registry import SCENARIOS, scenario_info
                return [scenario_info(k, v) for k, v in SCENARIOS.items()]
            if path == "bundle/inspect":
                from .bundle import inspect_bundle
                bp = self.state.bundle_path(q.get("path", ""), True)
                return inspect_bundle(bp, verify=q.get("verify") == "1")
            if path == "bundle/list":
                d = self.state.bundle_dir()
                return [{"name": f, "size": os.path.getsize(os.path.join(d, f))}
                        for f in sorted(os.listdir(d))
                        if f.endswith((".tar.gz", ".tgz"))]
            raise ApiError(404, "未知 GET 接口: " + path)

        if method == "POST":
            # settings 是唯一的例外：它是解除写门禁的**界面入口**，自己按
            # 「只读时只能解锁、且必须显式 unlock」的规则把关（见 _set_settings）。
            # 若让总门禁挡在前面，就等于"要开写必须先上机敲命令"—— 而现场是
            # 单机部署、没有终端，这正是用户提「用图形界面做设置」的原因。
            if path != "settings":
                self._require_writable()
            if path == "runs":
                op = b.get("operator") or "web"
                rollout = b.get("rollout")
                if rollout:
                    if not isinstance(rollout, dict):
                        raise ApiError(400, "rollout 必须是对象")
                    rollout = Rollout(**{k: v for k, v in rollout.items()
                                         if k in Rollout.__dataclass_fields__})
                return plain(fw.create_run(
                    safe_id(b.get("instance_id"), "instance_id"), op,
                    b.get("target_version", ""), b.get("target_hash", ""), rollout))
            if len(parts) == 3 and parts[0] == "runs" and parts[2] in (
                    "approve", "reject", "execute", "abort", "rollback"):
                run_id, action = parts[1], parts[2]
                op = b.get("operator") or "web"
                if action == "approve":
                    return plain(fw.approve_run(
                        run_id, op, safe_int(b.get("level"), "level", 1, 0, 9)))
                if action == "reject":
                    return plain(fw.reject_run(run_id, op, b.get("reason", "")))
                if action == "abort":
                    return plain(fw.abort_run(run_id, op))
                if action == "rollback":
                    return plain(fw.confirm_rollback(run_id, op))
                if action == "execute":
                    from .executor import Executor
                    ex = Executor(fw, script_dir=self.state.script_dir or b.get("script_dir", ""))
                    return ex.execute_ready(run_id)
            if path == "report":
                from .scripts import parse_result
                try:
                    result = parse_result(b.get("result") or {})
                except (ValueError, KeyError, TypeError) as e:
                    raise ApiError(400, "回传结构非法: " + str(e))
                ok, msg = fw.handle_result(b.get("run_id", ""), result)
                return {"accepted": ok, "message": msg}
            if path == "tick":
                return {"timeouts": fw.tick()}
            if path == "cascade-report":
                aggregate = fw.sync_view_from_run(b["run_id"]) if b.get("run_id") else fw.view_status
                os.makedirs(self.state.upper_state, exist_ok=True)
                from .auditor import AuditLog
                upper = Framework(max(0, fw.level - 1),
                                  Store(os.path.join(self.state.upper_state, "ota.db")),
                                  AuditLog(os.path.join(self.state.upper_state, "audit.wal")),
                                  node_id="U")
                fw.report_up(upper, aggregate)
                return {"aggregate": aggregate, "upper_view": upper.view_status}
            if path == "config/instances":
                # 创建/更新实例配置：写 YAML 前先校验，锁定实例禁止覆盖
                from .rules import (load_rule_template, load_type_template,
                                    validate_instance)
                import yaml
                iid = safe_id(b.get("instance_id"), "instance_id")
                tid = safe_id(b.get("type_id"), "type_id")
                root = self.state.config_root
                rules = load_rule_template(os.path.join(root, "rules.schema.yaml"))
                tt_path = os.path.join(root, "types", tid + ".yaml")
                if not os.path.isfile(tt_path):
                    raise ApiError(400, "类型模板不存在: " + b.get("type_id", ""))
                from .models import (DeviceSelector, ScriptRef, Strategy,
                                     TargetVersionPtr, Instance)
                inst = Instance(
                    instance_id=iid, device_type=b.get("device_type", ""),
                    type_id=tid,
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
                with self.state.config_lock:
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
                    _atomic_write_text(path, yaml.safe_dump(
                        payload, allow_unicode=True, sort_keys=False))
                    fw.register_instance(inst)
                    fw.append_audit("instance_config_saved", b.get("operator") or "web",
                                    {"instance_id": iid, "path": path})
                    return plain(inst)
            if path == "audit/rotate":
                # 手工封存审计段。归档流程的第一步：先封存，再拷走 audit-*.wal，
                # 否则要归档的那部分还在活动段里、还在被写。
                if not fw.audit.rotate_now():
                    raise ApiError(409, "未轮转：" +
                                   (fw.audit.last_rotate_reason or "原因未知"))
                st = fw.audit.rotation_stats()
                return {"rotated": True, "segments": st["segments"],
                        "segment": st["segment"],
                        "active_events": st["active_events"],
                        "total_bytes": st["total_bytes"],
                        "files": fw.audit.segments()}
            if path == "scripts/selftest":
                from .config_api import selftest_script_set
                from .rules import load_rule_template
                rp = os.path.join(self.state.config_root, "rules.schema.yaml")
                rules = load_rule_template(rp) if os.path.isfile(rp) else None
                # 七个入口各跑一次，超时按入口算；上限压到 60s/入口，
                # 避免一个卡死的脚本把 Web 线程挂到浏览器先超时。
                tmo = safe_int(b.get("timeout"), "timeout", 30, 1, 60)
                res = selftest_script_set(self.state.config_root,
                                          b.get("set_id") or "",
                                          b.get("version") or "",
                                          rules, timeout_sec=tmo)
                fw.append_audit("script_selftest_run", b.get("operator") or "web",
                                {"set_id": b.get("set_id") or "",
                                 "version": b.get("version") or "",
                                 "ok": bool(res.get("ok")),
                                 "errors": (res.get("errors") or [])[:8]})
                return res
            if path == "config/reload":
                res = self._reload_config(fw)
                fw.append_audit("config_reloaded", b.get("operator") or "web", res)
                return res
            # 两种调用形态都要支持，来自不同调用方：
            #   POST config/instances/delete        {instance_id}   前端用这种
            #   POST config/instances/<id>/delete   id 在路径里      REST 风格
            # 早先只写了 len(parts) == 4 却配 3 段路径，条件永远不成立，界面上
            # 的删除按钮必定 404 —— 功能从上线起就是坏的。两个分支写全，
            # tests/test_web_parity.py::FrontendApiRoutes 会校验前端那条能匹配上。
            if len(parts) == 3 and parts[0] == "config" \
                    and parts[1] == "instances" and parts[2] == "delete":
                return self._delete_instance(
                    fw, safe_id(b.get("instance_id"), "instance_id"),
                    b.get("operator"))
            if len(parts) == 4 and parts[0] == "config" \
                    and parts[1] == "instances" and parts[3] == "delete":
                # 兼容旧的 REST 风格调用：id 在路径里。请求体里也带 instance_id 时
                # 两者必须一致 —— 不一致说明调用方在猜，宁可 400 也不要按其中一个
                # 去删另一份配置。安全审查用例（review_v29 S11）正是拿请求体里的
                # "../../secret" 探这条路径，早先它落到了 404，看着像"也是拒绝"，
                # 其实是因为路径 id 合法、body 根本没被看。
                pid = safe_id(parts[2], "instance_id")
                if b.get("instance_id") is not None:
                    bid = safe_id(b.get("instance_id"), "instance_id")
                    if bid != pid:
                        raise ApiError(400, "路径与请求体里的 instance_id 不一致: %s / %s"
                                            % (pid, bid))
                return self._delete_instance(fw, pid, b.get("operator"))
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
                removed = fw.gc_versions(safe_id(b.get("version_set"), "version_set"),
                                         safe_int(b.get("retain"), "retain", 5, 1, 1000),
                                         b.get("protect", []))
                return {"removed": removed}
            if path == "versions/delete":
                vs = safe_id(b.get("version_set"), "version_set")
                ver = b.get("version")
                if not isinstance(ver, str) or not ver.strip():
                    raise ApiError(400, "version 不能为空")
                try:
                    res = fw.delete_archive(vs, ver.strip())
                except ValueError as e:
                    # 被引用 / 不存在都由 ValueError 出来：前者 409、后者 404。
                    raise ApiError(409 if "被引用" in str(e) else 404, str(e))
                return res
            if path == "settings":
                return self._set_settings(fw, b)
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
                out = self.state.bundle_path(b.get("output", ""), False)
                try:
                    return create_bundle(safe_id(b.get("instance_id"), "instance_id"),
                                         self.state.config_root, out,
                                         scripts_root=b.get("scripts_root", ""),
                                         with_archives=bool(b.get("with_archives")),
                                         with_members=bool(b.get("with_members")),
                                         operator=b.get("operator") or "web")
                except (ValueError, OSError) as e:
                    raise ApiError(400, "创建迁移包失败: " + str(e))
            if path == "bundle/import":
                from .bundle import import_bundle
                bp = self.state.bundle_path(b.get("path", ""), True)
                try:
                    return import_bundle(bp, self.state.config_root,
                                         scripts_root=b.get("scripts_root", ""),
                                         operator=b.get("operator") or "web",
                                         force=bool(b.get("force")))
                except (ValueError, OSError) as e:
                    raise ApiError(400, "导入迁移包失败: " + str(e))
            if path in ("config/file", "versions/upload"):
                from .config_api import resolve as resolve_path
                from .config_api import write_config
                from .rules import load_archive, load_type_template, validate_archive
                content = b.get("content")
                if not isinstance(content, str):
                    raise ApiError(400, "content 必须是字符串")
                op = b.get("operator") or "web"
                if path == "versions/upload":
                    # 上传版本档 = 写一个新 manifest 文件，可选立即发布
                    fname = b.get("filename") or ""
                    if not isinstance(fname, str) or not fname.endswith(".json"):
                        raise ApiError(400, "filename 必须是 .json 文件名")
                    name = fname[: -len(".json")]
                    res = write_config(self.state.config_root, "manifest", name, content,
                                       state_root=self.state.state_root, allow_create=True)
                    fw.append_audit("config_file_saved", op,
                                    {"kind": "manifest", "name": name,
                                     "path": res["path"], "hash": res["hash"],
                                     "created": res["created"], "source": "upload"})
                    if b.get("publish"):
                        arc = load_archive(resolve_path(self.state.config_root,
                                                        "manifest", name))
                        tt = os.path.join(self.state.config_root, "types",
                                          arc.type_id + ".yaml")
                        if os.path.isfile(tt):
                            errs = validate_archive(arc, load_type_template(tt))
                            if errs:
                                raise ApiError(400, "版本档已保存但校验未通过，未发布: "
                                               + "; ".join(errs))
                        fw.publish_archive(arc)
                        res["published"] = "%s/%s" % (arc.version_set_id, arc.version)
                    return res
                kind = b.get("kind") or ""
                name = b.get("name") or ""
                res = write_config(self.state.config_root, kind, name, content,
                                   state_root=self.state.state_root,
                                   allow_create=bool(b.get("create")))
                fw.append_audit("config_file_saved", op,
                                {"kind": kind, "name": name, "path": res["path"],
                                 "hash": res["hash"], "backup": res["backup"],
                                 "created": res["created"]})
                if kind != "manifest":
                    # 配置改完立刻生效；manifest 只是文件，要显式发布才进版本库
                    try:
                        res["reload"] = self._reload_config(fw)
                    except Exception as e:
                        res["reload"] = {"error": str(e)}
                return res
            if path == "config/file/delete":
                from .config_api import delete_config
                kind = b.get("kind") or ""
                name = b.get("name") or ""
                res = delete_config(self.state.config_root, kind, name,
                                    state_root=self.state.state_root)
                fw.append_audit("config_file_deleted", b.get("operator") or "web",
                                {"kind": kind, "name": name, "deleted": res["deleted"],
                                 "backup": res["backup"]})
                return res
            if path == "config/template":
                return self._save_template(fw, b)
            if path == "scripts/file":
                from .config_api import write_script_file
                content = b.get("content")
                if not isinstance(content, str):
                    raise ApiError(400, "content 必须是字符串")
                sid = b.get("set_id") or ""
                ver = b.get("version") or ""
                fname = b.get("filename") or ""
                res = write_script_file(self.state.config_root, sid, ver, fname, content,
                                        state_root=self.state.state_root,
                                        allow_create=bool(b.get("create")))
                fw.append_audit("script_file_saved", b.get("operator") or "web",
                                {"set_id": sid, "version": ver, "filename": fname,
                                 "hash": res["hash"], "backup": res["backup"],
                                 "created": res["created"]})
                return res
            if path == "scripts/import-files":
                from .config_api import ConfigApiError, import_script_files
                files = b.get("files")
                if not isinstance(files, list):
                    raise ApiError(400, "files 必须是数组，元素为 {name, content}")
                sid = (b.get("set_id") or "").strip()
                ver = (b.get("version") or "").strip()
                try:
                    res = import_script_files(
                        self.state.config_root, sid, ver, files,
                        state_root=self.state.state_root,
                        overwrite=bool(b.get("overwrite")))
                except ConfigApiError as e:
                    raise ApiError(getattr(e, "code", 400), e.msg)
                fw.append_audit("script_set_imported", b.get("operator") or "web",
                                {"set_id": sid, "version": ver,
                                 "written": res["written"],
                                 "rejected": res["rejected"],
                                 "source": "files"})
                return res
            if path == "scripts/create":
                from .config_api import create_script_set
                sid = b.get("set_id") or ""
                ver = b.get("version") or ""
                res = create_script_set(self.state.config_root, sid, ver,
                                        meta=b.get("meta") or "",
                                        sim=b.get("sim") or "",
                                        state_root=self.state.state_root)
                fw.append_audit("script_set_created", b.get("operator") or "web",
                                {"set_id": sid, "version": ver,
                                 "written": res["written"]})
                return res
            if path == "scripts/delete":
                from .config_api import delete_script_set
                sid = b.get("set_id") or ""
                ver = b.get("version") or ""
                res = delete_script_set(self.state.config_root, sid, ver,
                                        force=bool(b.get("force")))
                fw.append_audit("script_set_deleted", b.get("operator") or "web",
                                {"set_id": sid, "version": ver,
                                 "files": len(res.get("files") or []),
                                 "referenced_by": res.get("referenced_by") or []})
                return res
            if path == "scripts/upload":
                from .config_api import import_script_zip
                raw = b.get("zip")
                if not isinstance(raw, str) or not raw.strip():
                    raise ApiError(400, "缺少 zip（base64 编码的脚本集压缩包内容）")
                if raw.startswith("data:"):
                    raw = raw.split(",", 1)[-1]       # 兼容 FileReader 的 data URL
                raw = "".join(raw.split())            # 容忍换行与空格
                try:
                    data = base64.b64decode(raw, validate=True)
                except (ValueError, TypeError) as e:
                    raise ApiError(400, "base64 解码失败: %s" % e)
                sid = b.get("set_id") or ""
                ver = b.get("version") or ""
                res = import_script_zip(self.state.config_root, sid, ver, data,
                                        state_root=self.state.state_root,
                                        overwrite=bool(b.get("overwrite")))
                fw.append_audit("script_set_imported", b.get("operator") or "web",
                                {"set_id": sid, "version": ver,
                                 "written": res["written"], "rejected": res["rejected"]})
                return res
            raise ApiError(404, "未知 POST 接口: " + path)
        raise ApiError(405, "不支持的方法: " + method)

    def _save_template(self, fw: Framework, b: Dict) -> Dict:
        """表单 → YAML → 校验 → 落盘。

        为什么中间要过 YAML 而不是直接写结构化文件
        ----------------------------------------
        配置的**唯一真相是磁盘上的 YAML**（框架启动、迁移包、人工排障都读它）。
        表单只是它的一个编辑器。所以表单提交的结构化数据必须先还原成同样的
        YAML，再走 `write_config` 的既有校验 —— 而不是另开一条只认识 JSON 的
        写入路径。否则「界面建出来的东西」和「手写出来的东西」会变成两种东西。

        错误必须指回字段
        ----------------
        校验失败时把错误列表原样带回（`errors`），并尽力把每条错误映射到具体
        字段名（`fields`）。用户点"保存"后看到"类型模板缺少必需声明: apply_method"
        却不知道是哪个框，等于没校验。
        """
        import yaml
        from .config_api import ConfigApiError, write_config

        kind = (b.get("kind") or "").strip()
        if kind not in ("type", "rules"):
            raise ApiError(400, "kind 只能是 type 或 rules")
        name = (b.get("name") or "").strip()
        fields = b.get("fields")
        if not isinstance(fields, dict):
            raise ApiError(400, "fields 必须是对象")

        doc, name, warns = self._template_from_fields(kind, name, fields)
        # 与磁盘上已有的文件合并，而不是覆盖。
        #
        # 这道合并是必须的，不是保守：第一版是"表单字段直接重写整份文件"，
        # 实测发现规则模板里还有 create_requires / audit_event_schema /
        # manifest_semantics 三块契约声明不在表单上 —— 保存一次就把它们
        # **静默删掉**，而且校验不会报错（加载器不要求它们存在），
        # 直到某天有人查"为什么设备互斥没生效"才会发现。
        # 保留式合并让"表单没覆盖的字段"天然安全，也能容纳以后新增的契约字段。
        existing = self._read_template_doc(kind, name)
        merged = _deep_merge(existing, doc)
        text = yaml.safe_dump(merged, allow_unicode=True, sort_keys=False,
                              default_flow_style=False, width=100)
        text = self._template_header(kind, doc) + text

        try:
            res = write_config(self.state.config_root, kind, name, text,
                               state_root=self.state.state_root, allow_create=True)
        except ConfigApiError as e:
            # 把后端的校验错误转成 400 + errors 列表，前端按字段高亮。
            msg = e.msg if hasattr(e, "msg") else str(e)
            if msg.startswith("校验未通过："):
                items = [x.strip() for x in msg[len("校验未通过："):].split(";") if x.strip()]
                raise ApiError(400, "；".join(items))
            raise ApiError(e.code if hasattr(e, "code") else 400, msg)

        fw.append_audit("config_template_saved", b.get("operator") or "web",
                        {"kind": kind, "name": name, "path": res["path"],
                         "hash": res["hash"], "created": res["created"]})
        res["warnings"] = list(warns) + list(res.get("warnings") or [])
        return res

    def _read_template_doc(self, kind: str, name: str) -> Dict:
        """读磁盘上已有的模板（不存在则空）。读失败不阻断保存 —— 用户正在修它。"""
        import yaml
        from .config_api import resolve
        try:
            path = resolve(self.state.config_root, kind, name)
        except Exception:
            return {}
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = yaml.safe_load(f)
            return doc if isinstance(doc, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _template_header(kind: str, doc: Dict) -> str:
        """生成的 YAML 顶部写清来源。

        现场看到一份配置文件时，第一个问题是"这是谁建的、还能不能改"。
        表单建出来的文件如果和手写的一模一样，下次有人手改就会与表单字段脱节，
        再打开表单保存会把手工加的内容覆盖掉 —— 这句注释是唯一的提醒。
        """
        if kind == "type":
            return ("# 由界面表单保存过（类型模板）。\n"
                    "# 表单没有的字段会原样保留，手改不会被覆盖。\n")
        return ("# 由界面表单保存过（元规则模板）。\n"
                "# 这是框架级契约：状态机与回传字段写错会导致整个框架起不来。\n"
                "# 表单没有的字段（哈希链、清单语义）会原样保留。\n")

    def _template_from_fields(self, kind: str, name: str,
                              f: Dict) -> Tuple[Dict, str, List[str]]:
        """把扁平表单还原成嵌套 YAML 结构。

        返回 (doc, 文件名, 警告)。警告用于"填了但框架不读"的字段 —— 表单允许
        填，但必须当场告诉用户它没作用，而不是让他以为配上了。
        """
        warns: List[str] = []
        def s_(k, default=""):
            v = f.get(k)
            return default if v is None else str(v).strip()
        def i_(k, default=0):
            v = f.get(k)
            if v is None or v == "":
                return default
            try:
                return int(v)
            except (TypeError, ValueError):
                raise ApiError(400, "字段 %s 必须是整数：%r" % (k, v))
        def b_(k, default=False):
            v = f.get(k)
            return default if v is None else bool(v)
        def list_(k):
            v = f.get(k)
            if v is None:
                return []
            if isinstance(v, str):
                return [x.strip() for x in v.replace("，", ",").split(",") if x.strip()]
            return [str(x).strip() for x in v if str(x).strip()]

        if kind == "rules":
            name = name or "rules"
            states = list_("states")
            terminal = list_("terminal")
            doc = {
                "rule_version": s_("rule_version", "1.0.0"),
                "required_script_entrypoints": list_("required_script_entrypoints"),
                "instance_schema": {
                    "required_fields": list_("instance_required_fields"),
                },
                "type_template_schema": dict(
                    {"required_declarations": list_("required_declarations")},
                    # 与顶层 required_script_entrypoints **不是**一回事：顶层管
                    # "脚本集必须含哪些入口"，这里管"类型模板必须声明哪些入口"。
                    # 两者都读同一个表单键时会被强行绑成同一个值 —— 界面上也就
                    # 无法表达差异，属于静默耦合。表单没给这个键时**不进 doc**，
                    # 让 _deep_merge 保留磁盘上的原值，而不是用空列表覆盖掉。
                    **({"required_script_entrypoints":
                        list_("type_required_script_entrypoints")}
                       if "type_required_script_entrypoints" in f else {})),
                "task_state_machine": {
                    "states": states,
                    "terminal": terminal,
                },
                "script_result_schema": {
                    "required_fields": list_("result_required_fields"),
                    "status_enum": list_("status_enum"),
                    "success_requires": list_("success_requires"),
                    "timestamp_monotonic": b_("timestamp_monotonic", True),
                },
                "run_lifecycle": {
                    "view_status": list_("view_status"),
                    "close_when": s_("close_when", "all_tasks_terminal"),
                    "on_success_close": s_("on_success_close",
                                           "advance_target_pointer"),
                    "create_requires": list_("create_requires"),
                },
            }
            # 状态机是框架的硬契约：状态漏了、终态与状态对不上，框架起不来或
            # 任务永远关不掉。这里只做能明确判定的检查，其余交给加载校验。
            bad = [x for x in terminal if states and x not in states]
            if bad:
                raise ApiError(400, "终态必须出现在状态列表里：%s" % "、".join(bad))
            return doc, name, warns

        # ---- 类型模板 ----
        tid = s_("type_id")
        if not tid:
            raise ApiError(400, "缺少 type_id")
        if not _TYPE_ID_RE.match(tid):
            raise ApiError(400, "type_id 必须以小写字母开头，只含小写字母、数字与下划线（它是文件名）：%r" % tid)
        name = name or tid

        entrypoints = [e for e in list_("script_entrypoints")]
        rng = {}
        for key in ("timeout_sec", "retry_count", "concurrency"):
            lo = i_("range_%s_min" % key, 0)
            hi = i_("range_%s_max" % key, 0)
            de = i_("range_%s_default" % key, 0)
            if hi and lo > hi:
                raise ApiError(400, "%s 的最小值不能大于最大值（%d > %d）" % (key, lo, hi))
            if hi and not (lo <= de <= hi):
                raise ApiError(400, "%s 的默认值必须落在 [%d, %d] 内，当前 %d"
                               % (key, lo, hi, de))
            rng[key] = {"min": lo, "max": hi, "default": de}

        pre = {}
        for k in ("hardware_models", "kernel_versions", "dependency_units"):
            v = list_(k)
            if v:
                pre[k] = v
        if s_("min_current_version"):
            pre["min_current_version"] = s_("min_current_version")
        if b_("monotonic_version_required"):
            pre["monotonic_version_required"] = True

        doc = {
            "type_id": tid,
            "based_on_rule_version": s_("based_on_rule_version", "1.0.0"),
            "artifact_format": s_("artifact_format"),
            "hash_algorithm": s_("hash_algorithm", "sha256"),
            "preconditions": pre,
            "apply_method": {
                "mode": s_("apply_mode"),
                "atomic": b_("apply_atomic"),
            },
            "rollback_method": {
                "mode": s_("rollback_mode"),
                "guarantee": s_("rollback_guarantee", "best_effort"),
            },
            "self_accept_probe": {
                "type": s_("probe_type"),
                "timeout_sec": i_("probe_timeout_sec", 60),
            },
            "allowed_strategy_range": rng,
            "verification": {"method": s_("verification", "hash")},
            "script_entrypoints": entrypoints,
        }
        if not entrypoints:
            warns.append("没有勾选任何脚本入口，校验会因缺少必需入口而失败")
        return doc, name, warns

    def _template_schema(self) -> Dict:
        """类型模板 / 规则模板表单需要的全部选项与默认值。

        为什么由后端给而不是前端硬编码
        ------------------------------
        表单里的七个脚本入口、它们的执行阶段、状态机状态名，都是**框架契约**
        （`script_contract.ENTRYPOINTS` 与 `executor.STAGE_ENTRIES`）。前端复制一份
        就等于制造第二个真相源 —— 后端加一个入口，界面上的勾选框不会跟着出现，
        用户建出来的类型模板永远缺那一个。这类"两份清单"在本项目已经踩过
        （v2.12.7 的 STATUS_LABEL 三处重叠）。

        候选值只来自两处，不凭空造枚举：
          1. 代码里的常量（入口、阶段、状态）
          2. 磁盘上**已经存在**的模板里出现过的取值（工件格式、应用方式等）

        第 2 点是有意为之：这些字符串是自由文本（`artifact_format: ko_or_dtb`），
        框架不校验取值集合。给它编一个"合法取值表"会让界面撒谎 —— 用户会以为
        填表外的值会被拒。所以只提供"别人用过的"作为建议，同时允许自己填。
        """
        from .executor import ROLLBACK_STAGE_ENTRIES, STAGE_ENTRIES
        from .rules import (ENGINE_CREATE_REQUIRES, ENGINE_RESULT_STATUSES,
                            ENGINE_RUN_STATUSES, ENGINE_SUCCESS_REQUIRES,
                            ENGINE_TASK_TRANSITIONS, ENGINE_TERMINAL,
                            TYPE_DECLARATION_KEYS, load_rule_template,
                            load_type_template)
        from .script_contract import ENTRYPOINTS

        root = self.state.config_root
        rules = load_rule_template(os.path.join(root, "rules.schema.yaml"))

        # 每个入口的执行阶段与顺序：让用户在勾选时就看见"它排在哪儿"。
        stage_of = {}
        for name, stage, order in STAGE_ENTRIES:
            stage_of[name] = {"stage": stage, "order": order, "flow": "升级"}
        for name, stage, order in ROLLBACK_STAGE_ENTRIES:
            stage_of.setdefault(name, {"stage": stage, "order": order,
                                       "flow": "回退"})
        stage_of.setdefault("self_accept", {"stage": "accept", "order": 100,
                                            "flow": "两者"})
        stage_of.setdefault("precheck", {"stage": "precheck", "order": 10,
                                         "flow": "两者"})
        stage_of.setdefault("handle_failure", {"stage": "failure", "order": 90,
                                               "flow": "失败"})
        entrypoints = []
        for e in ENTRYPOINTS:
            info = stage_of.get(e, {})
            entrypoints.append({
                "name": e, "stage": info.get("stage", ""),
                "order": info.get("order", 0), "flow": info.get("flow", ""),
                "required": e in (rules.required_script_entrypoints or []),
            })
        entrypoints.sort(key=lambda x: (x["order"], x["name"]))

        # 从磁盘现有模板汇总"用过的取值"，作为输入建议（不是白名单）。
        dtypes = os.path.join(root, "types")
        seen = {"artifact_format": set(), "hash_algorithm": set(),
                "apply_mode": set(), "rollback_mode": set(),
                "probe_type": set(), "verification": set(),
                "hardware_models": set(), "kernel_versions": set(),
                "dependency_units": set()}
        existing = []
        if os.path.isdir(dtypes):
            for f in sorted(os.listdir(dtypes)):
                if not f.endswith(".yaml"):
                    continue
                try:
                    tt = load_type_template(os.path.join(dtypes, f))
                except Exception:
                    continue          # 坏文件不该让整页表单起不来
                existing.append({"type_id": tt.type_id, "name": f})
                if tt.artifact_format:
                    seen["artifact_format"].add(tt.artifact_format)
                if tt.hash_algorithm:
                    seen["hash_algorithm"].add(tt.hash_algorithm)
                am = tt.apply_method or {}
                if am.get("mode"):
                    seen["apply_mode"].add(am["mode"])
                rm = tt.rollback_method or {}
                if rm.get("mode"):
                    seen["rollback_mode"].add(rm["mode"])
                probe = tt.self_accept_probe or {}
                if probe.get("type"):
                    seen["probe_type"].add(probe["type"])
                ver = (tt.verification or {}).get("method")
                if ver:
                    seen["verification"].add(ver)
                pre = tt.preconditions or {}
                for k in ("hardware_models", "kernel_versions", "dependency_units"):
                    for v in (pre.get(k) or []):
                        seen[k].add(str(v))

        pick = lambda k: sorted(seen[k])
        return {
            "rule_version": rules.rule_version,
            "rule_versions": sorted({rules.rule_version}),   # 当前只支持单份元规则
            "entrypoints": entrypoints,
            "required_entrypoints": list(rules.required_script_entrypoints or []),
            "states": list((rules.task_state_machine or {}).get("states") or []),
            "terminal_states": list((rules.task_state_machine or {}).get("terminal") or []),
            "status_enum": list((rules.script_result_schema or {}).get("status_enum") or []),
            # 引擎常量：状态迁移表、终态、回传状态、成功条件、视图状态、建单校验。
            #
            # 这不是"可配置项"，是实现事实 —— 规则模板只能与之一致（validate_contract
            # 会逐条比对）。但界面必须把它们**显示出来**：用户改的是"与实现一致的
            # 规格说明"，看不见规格就没法判断自己改了什么。所以由后端给，前端不抄。
            "engine": {
                "transitions": {k: list(v) for k, v in ENGINE_TASK_TRANSITIONS.items()},
                "terminal": list(ENGINE_TERMINAL),
                "result_statuses": list(ENGINE_RESULT_STATUSES),
                "success_requires": list(ENGINE_SUCCESS_REQUIRES),
                "run_statuses": list(ENGINE_RUN_STATUSES),
                "create_requires": list(ENGINE_CREATE_REQUIRES),
            },
            # 类型模板八项声明的**规范名**：规则模板的勾选项只能从这里来。
            "declarations": list(TYPE_DECLARATION_KEYS),
            "existing_types": existing,
            "suggest": {k: pick(k) for k in seen},
            # 默认策略范围：取现有类型模板里最宽松的一档，作为新建时的起点。
            # 不写死数字，否则改了一处类型模板，表单默认值就与真实能力脱节。
            "strategy_defaults": self._strategy_defaults(dtypes),
        }

    def _strategy_defaults(self, dtypes: str) -> Dict:
        """新建类型时的策略范围默认值：从现有模板取中位数区间，取不到才用兜底。"""
        from .rules import load_type_template
        rows = []
        if os.path.isdir(dtypes):
            for f in sorted(os.listdir(dtypes)):
                if not f.endswith(".yaml"):
                    continue
                try:
                    tt = load_type_template(os.path.join(dtypes, f))
                except Exception:
                    continue
                rng = tt.allowed_strategy_range or {}
                if rng:
                    rows.append(rng)
        out = {}
        for key, fallback in (("timeout_sec", {"min": 30, "max": 600, "default": 180}),
                              ("retry_count", {"min": 0, "max": 2, "default": 1}),
                              ("concurrency", {"min": 0, "max": 100, "default": 1})):
            mins = [r[key]["min"] for r in rows if key in r and "min" in r[key]]
            maxs = [r[key]["max"] for r in rows if key in r and "max" in r[key]]
            defs = [r[key]["default"] for r in rows if key in r and "default" in r[key]]
            out[key] = {"min": min(mins) if mins else fallback["min"],
                        "max": max(maxs) if maxs else fallback["max"],
                        "default": defs[0] if defs else fallback["default"]}
        return out

    def _get_settings(self, fw: Framework) -> Dict:
        """设置页的数据源：能改的项 + 只能看的部署参数 + 配置文件里的问题。

        刻意把「谁在读这个键」（applied）一起返回：设置页要能回答"我改这项到底
        影响什么"。写进文件却没人读的项，本项目已经踩过不止一次。

        值的优先级：**运行态 > 磁盘文件**。有人手工改了 settings.yaml 却没重启，
        磁盘值和生效值就会不同 —— 这时界面必须显示生效的那个，同时把磁盘值也带
        出来，否则用户会以为改文件立刻生效了。
        """
        disk, problems = ota_settings.load_settings(self.state.config_root)
        live = dict(self.state.settings or {})
        values = dict(disk)
        values.update(live)
        items = []
        for d in ota_settings.describe():
            k = d["key"]
            src = ""
            if k == "web.writable" and getattr(self.state, "writable_from_cli", False):
                src = "启动参数 --writable"
            items.append(dict(d, value=values.get(k, d["default"]),
                              disk=disk.get(k, d["default"]),
                              live=k in live, source=src))
        readonly = [
            {"key": "level", "value": fw.level,
             "how": "ota web --level N（节点层级，决定级联上报关系）"},
            {"key": "node", "value": fw.node_id,
             "how": "ota web --node <ID>（同层多台时区分，缺省 L<level>）"},
            {"key": "config_root", "value": self.state.config_root,
             "how": "ota web --config-root <目录>"},
            {"key": "state_root", "value": self.state.state_root,
             "how": "ota web --state-root <目录>"},
            {"key": "port", "value": getattr(self.state, "port", 0),
             "how": "ota web --port N"},
            {"key": "token", "value": "已启用" if self.state.token else "未启用",
             "how": "ota web --token <secret>（启动参数，不可在界面改）"},
            {"key": "script_dir", "value": self.state.script_dir or "",
             "how": "ota web --script-dir <目录>（不设则界面不能执行）"},
        ]
        return {"values": values, "items": items, "problems": problems,
                "file": "config/settings.yaml", "readonly": readonly,
                "operator_default": self.state.operator_default}

    def _set_settings(self, fw: Framework, b: Dict) -> Dict:
        """保存设置并立即生效。

        只读模式下的例外：允许把 `web.writable` 打开，但必须显式 `unlock: true`。
        两边都有理由 ——
          * 不让它例外：设置页是解除写门禁的**唯一界面入口**，它自己被门禁挡住，
            就等于"要开写必须先上机敲命令"，而现场没有终端。
          * 不要求 unlock：只读模式的意义就是防误操作，随手一点就变可写，
            这道门等于不存在。所以界面上那一步是显式的、带红色警告的。
        """
        patch = b.get("values")
        if not isinstance(patch, dict) or not patch:
            raise ApiError(400, "values 必须是非空对象（点号键 → 值）")
        try:
            norm = ota_settings.normalize(patch)
        except ota_settings.SettingsError as e:
            raise ApiError(e.code, e.msg)
        before = dict(self.state.settings or {})
        # 「真正会变的项」而不是「提交了哪些字段」：设置页会把整个表单一起提交，
        # 里面绝大多数项只是原样回传。按提交字段判断的话，用户根本没法在只读状态
        # 下解锁 —— 第一次实测就是这样被拒的。
        changed = {k: v for k, v in norm.items() if before.get(k) != v}
        if not self.state.writable:
            only_unlock = (set(changed) == {"web.writable"}
                           and changed["web.writable"] is True
                           and b.get("unlock") is True)
            if not only_unlock:
                blocked = sorted(set(changed) - {"web.writable"})
                raise ApiError(403, "服务为只读模式：只能开启写操作（需 unlock=true）。"
                                    "本次还改了 %s，请先开启写操作再改。"
                                    % "、".join(blocked or ["（未带 unlock）"]))
        op = b.get("operator") or self.state.operator_default or "web"
        with self.state.config_lock:
            try:
                saved = ota_settings.save_settings(
                    self.state.config_root, norm, keep=self.state.settings)
            except ota_settings.SettingsError as e:
                raise ApiError(e.code, e.msg)
            restart = self.state.apply_settings(saved)
        changed = {k: {"from": before.get(k), "to": saved.get(k)}
                   for k in saved if before.get(k) != saved.get(k)}
        fw.append_audit("settings_updated", op,
                        {"changed": changed, "restart_required": restart})
        return {"values": saved, "changed": changed, "restart_required": restart}

    def _delete_instance(self, fw: Framework, iid: str, operator: str = "") -> Dict:
        """删除实例：配置文件 + 运行库记录 + 审计，三件一起做。

        为什么两件都要删：界面读的是运行库（store），只删 yaml 的话刷新后实例
        照样显示 —— 用户会以为"点了没反应"。反过来只删库不删文件，下次 reload
        又把它读回来。所以两者必须在同一次操作里完成。
        """
        path = os.path.join(self.state.config_root, "instances", iid + ".yaml")
        if not os.path.isfile(path):
            raise ApiError(404, "实例配置不存在")
        old = fw.store.load_instance(iid)
        if old and old.locked_by:
            # G9：执行期锁定不可被删除绕过，否则在途切换单会指向不存在的实例
            raise ApiError(409, "实例已锁定，不能删除: " + old.locked_by)
        with self.state.config_lock:
            os.remove(path)
            removed = fw.store.delete_instance(iid)
        fw.append_audit("instance_config_deleted", operator or "web",
                        {"instance_id": iid, "file_removed": True,
                         "record_removed": bool(removed)})
        return {"deleted": iid, "record_removed": bool(removed)}

    def _reload_config(self, fw: Framework) -> Dict:
        """重新加载实例配置，返回 {changed, loaded, skipped}。

        `config/reload` 接口和「写完配置文件立刻生效」共用这一段：两处各写一遍
        迟早出现「接口能重载、保存后不生效」这种说不清的不一致。
        """
        from .config_watch import ConfigWatcher
        from .rules import (config_paths, load_instance, load_rule_template,
                            load_type_template, validate_instance)
        root = self.state.config_root
        changed = ConfigWatcher(config_paths(root)).changed()
        rules = load_rule_template(os.path.join(root, "rules.schema.yaml"))
        tdir = os.path.join(root, "types")
        idir = os.path.join(root, "instances")
        loaded, skipped = [], []
        for f in (sorted(os.listdir(idir)) if os.path.isdir(idir) else []):
            if not f.endswith(".yaml"):
                continue
            try:
                inst = load_instance(os.path.join(idir, f))
            except Exception as e:
                # 外部手改坏的 YAML 不应该让整个重载失败
                skipped.append({"instance": f, "reason": "加载失败: %s" % e})
                continue
            old = fw.store.load_instance(inst.instance_id)
            if old and old.locked_by:
                skipped.append({"instance": inst.instance_id, "reason": "locked"})
                continue
            tt_path = os.path.join(tdir, inst.type_id + ".yaml")
            if not os.path.exists(tt_path):
                skipped.append({"instance": inst.instance_id,
                                "reason": "no type template"})
                continue
            errs = validate_instance(inst, load_type_template(tt_path), rules)
            if errs:
                skipped.append({"instance": inst.instance_id, "reason": "; ".join(errs)})
                continue
            fw.register_instance(inst)
            loaded.append(inst.instance_id)
        return {"changed": changed, "loaded": loaded, "skipped": skipped}

    @staticmethod
    def _run_brief(r) -> Dict:
        return {
            "run_id": r.run_id, "instance_id": r.instance_id,
            "operator": r.operator, "status": r.status.value, "kind": r.kind,
            "approval_state": r.approval_state, "approval_level": r.approval_level,
            "approver": r.approver, "closed": r.closed,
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
            "archives": len(fw.store.list_archives()),
            "audit_events": fw.audit.total_events(),
            "chain_valid": fw.audit.chain_valid(),
            "audit_active_events": fw.audit.count(),
            "audit_sealed_segments": fw.audit.sealed_segments(),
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
    # 设置从 config/settings.yaml 读。命令行显式 --writable 时以命令行为准，
    # 其余参数（判死阈值、审计轮转）全部由设置文件决定 —— 现场没有终端，
    # 这些必须能在界面上改，而界面改的就是这个文件。
    flat, problems = ota_settings.load_settings(a.config_root)
    for msg in problems:
        print("[web] 设置警告: " + msg, flush=True)
    OtaHandler.state = WebState(a.state_root, a.level, a.node, a.token,
                                a.writable, a.script_dir, upper,
                                config_root=a.config_root, settings=flat,
                                port=a.port)
    srv = ThreadingHTTPServer((a.host, a.port), OtaHandler)
    srv.daemon_threads = True     # 关停时不让在途请求线程挂住进程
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

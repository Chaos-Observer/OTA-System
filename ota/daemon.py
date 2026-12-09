# -*- coding: utf-8 -*-
"""常驻守护循环 - 补齐 v1.1 的"tick 需外部驱动"限制。

职责仅限编排层周期任务，不执行脚本、不解析版本档：
  1. tick()          —— 在途任务超时扫描
  2. scan_stale()    —— 子节点心跳过期扫描
  3. 审计批次上报    —— export_audit_batch -> upper.import_audit_batch，游标持久化

设计原则：
- 单步 step() 不 sleep、可注入时钟，便于验证；run() 才进入循环。
- 停止通过 threading.Event，跨平台（Windows/Linux），Ctrl+C 优雅退出。
- 上级框架在同进程仅作演示；真实部署可把 _upload 换成 MQTT/HTTP 传输。
"""

import json
import os
import threading
import time
from datetime import datetime, timezone
from typing import Dict, Optional

from .auditor import batch_digest
from .engine import Framework
from .transport import Transport


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Daemon:
    """编排层守护循环。

    参数：
      fw                - 本级框架
      upper             - 上级框架（可选，None 则不上传审计）
      interval          - 循环间隔秒（默认 5）
      cursor_path       - 审计上传游标文件（可选）
      audit_batch_size  - 单次最多上传事件数（0 = 不限）
      executor          - 可选执行器；提供时每轮驱动脚本执行链路
      config_watcher    - 可选配置监视器，变更时回调 on_config_change
      transport         - 可选传输层；提供时审计批次经 publish 发送
      heartbeat_every   - 空转轮次每隔多少轮写一条 daemon_step 审计；
                          0 = 每轮都写（默认，行为不变）。常驻部署可设 60 之类
                          的值，避免一天累积上万条空转事件。
    """

    def __init__(self, fw: Framework, upper: Optional[Framework] = None,
                 interval: float = 5.0, cursor_path: str = "",
                 audit_batch_size: int = 0, executor=None,
                 config_watcher=None, on_config_change=None,
                 transport: Transport = None, audit_topic: str = "ota/audit",
                 heartbeat_every: int = 0):
        self.fw = fw
        self.upper = upper
        self.interval = max(0.1, float(interval))
        self.cursor_path = cursor_path
        self.audit_batch_size = max(0, int(audit_batch_size))
        self.executor = executor
        self.config_watcher = config_watcher
        self.on_config_change = on_config_change
        self.transport = transport
        self.audit_topic = audit_topic
        self.heartbeat_every = max(0, int(heartbeat_every))
        self.cursor = self._load_cursor()
        self.rounds = 0

    def _load_cursor(self) -> str:
        """读取上报游标。游标是 event_id（如 `E128`），不是索引。

        读到旧格式（整数索引）时返回 ""：那是 v2.12 之前的写法，在审计分段轮转后
        无法安全定位（实测轮转后重启，索引 15 越界，重置后封存段里未上报的事件
        永久丢失）。返回 "" 表示从头重传 —— 上级按 batch_hash 幂等去重，重传没有
        副作用，漏传才是事故。
        """
        if not self.cursor_path or not os.path.exists(self.cursor_path):
            return ""
        try:
            with open(self.cursor_path, "r", encoding="utf-8") as f:
                raw = json.load(f).get("audit_cursor", "")
        except (ValueError, OSError, json.JSONDecodeError):
            return ""
        if isinstance(raw, bool) or isinstance(raw, int):
            return ""
        return str(raw or "")

    def _save_cursor(self) -> None:
        """原子写：先写临时文件再替换，避免断电写坏游标。

        v2.9.2 实测修正：原实现用固定 tmp 名 + 直接 `os.replace`，多进程并发时
        （12 轮 x 4 进程）触发 27 次 PermissionError，并有 1 次游标文件损坏 ——
        两个进程各自 `open(tmp, "w")` 截断同一个临时文件，内容交错后被替换进正式
        文件；Windows 上目标文件被其他进程占用时 `os.replace` 也会直接抛错。

        现改为：tmp 名带 pid 隔离 + fsync + 替换重试；仍失败则记审计并放弃本轮保存
        （游标丢失只导致重传，上级按批次摘要幂等去重），不打断守护循环。
        """
        if not self.cursor_path:
            return
        tmp = "%s.%d.tmp" % (self.cursor_path, os.getpid())
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"audit_cursor": self.cursor, "saved_at": _now()}, f)
                f.flush()
                os.fsync(f.fileno())
        except OSError as exc:
            self._drop_tmp(tmp, "write_failed", exc)
            return
        last: Optional[Exception] = None
        for _ in range(20):
            try:
                os.replace(tmp, self.cursor_path)
                return
            except PermissionError as exc:
                last = exc
                time.sleep(0.01)
            except OSError as exc:
                last = exc
                break
        self._drop_tmp(tmp, "replace_failed", last)

    def _drop_tmp(self, tmp: str, why: str, exc: Optional[Exception]) -> None:
        """临时文件清理 + 失败留痕（不留痕会让游标静默不推进）。"""
        try:
            os.remove(tmp)
        except OSError:
            pass
        try:
            self.fw.append_audit("cursor_save_failed", "daemon",
                                 {"reason": why, "error": str(exc)[:120]})
        except Exception:
            pass

    def _upload_audit(self) -> tuple:
        """审计批次上报。返回 (是否上传, 结果说明)；无上级或空批次返回 (False, 原因)。"""
        if self.upper is None and self.transport is None:
            return False, "无上级且无传输层"
        # 游标是 event_id，导出会跨封存段：轮转与重启都不会让未上报事件掉队。
        # 不要改回"count() + 索引"—— 那套在轮转后重启会静默丢掉封存段的事件。
        batch = self.fw.export_audit_batch_after(self.cursor, self.audit_batch_size)
        if batch.get("cursor_missed"):
            # 游标失效也必须留痕：从 v2.12 之前就是这样（audit_cursor_reset），
            # 改游标语义时漏掉了这一步，会让"重传"变得无声无息。
            self.fw.append_audit("audit_cursor_reset", "daemon", {
                "cursor": self.cursor,
                "reason": "游标事件已不存在（段被归档/状态重置/旧版索引游标），从头重传",
            })
            batch = self.fw.export_audit_batch_after(self.cursor, self.audit_batch_size)
        if not batch["events"]:
            return False, "无新事件"
        if self.transport is not None:
            sent = self.transport.publish(self.audit_topic, batch, qos=1)
            if sent:
                self.cursor = batch["cursor"]
                self._save_cursor()
            return sent, "transport:%s" % ("sent" if sent else "offline_queued")
        ok, msg = self.upper.import_audit_batch(batch, actor="daemon")
        if ok:
            self.cursor = batch["cursor"]
            self._save_cursor()
        return ok, msg

    def step(self) -> Dict:
        """执行一轮编排任务，返回统计（便于验证与日志）。"""
        changed = self.config_watcher.changed() if self.config_watcher else []
        if changed and self.on_config_change:
            self.fw.append_audit("config_changed", "daemon", {"paths": changed})
            self.on_config_change(changed)
        executed = self.executor.execute_ready() if self.executor else []
        timeouts = self.fw.tick()
        stale = self.fw.scan_stale()
        uploaded, upload_msg = self._upload_audit()
        self.rounds += 1
        result = {
            "round": self.rounds, "executed": executed, "timeouts": timeouts,
            "stale": stale, "audit_uploaded": uploaded, "audit_msg": upload_msg,
            "view": self.fw.view_status, "at": _now(),
        }
        # 有实质动作必记；空转轮次按 heartbeat_every 降噪
        # （审查发现：每 5 秒一条 daemon_step，一天就是 1.7 万条）。
        busy = bool(executed or timeouts or stale or uploaded or changed)
        heartbeat = (self.heartbeat_every == 0
                     or self.rounds % self.heartbeat_every == 0)
        if busy or heartbeat:
            self.fw.append_audit("daemon_step", "daemon", {
                "round": self.rounds, "executed": len(executed),
                "timeouts": len(timeouts), "stale": len(stale),
                "audit_uploaded": uploaded, "config_changed": len(changed),
                "view": result["view"]})
        return result

    def run(self, stop_event: Optional[threading.Event] = None) -> None:
        """常驻循环；stop_event 被置位后退出。Ctrl+C 亦优雅退出。"""
        stop = stop_event or threading.Event()
        print("[daemon] 启动：interval=%.1fs node=%s level=%d" %
              (self.interval, self.fw.node_id, self.fw.level), flush=True)
        try:
            while not stop.is_set():
                try:
                    r = self.step()
                    print("[daemon] round=%d view=%s exec=%d timeout=%d stale=%d audit=%s" %
                          (r["round"], r["view"], len(r["executed"]), len(r["timeouts"]),
                           len(r["stale"]), r["audit_msg"]), flush=True)
                except Exception as e:  # 单轮失败不终止守护进程
                    self.fw.append_audit("daemon_step_error", "daemon",
                                         {"error": str(e), "round": self.rounds})
                    print("[daemon] 单轮异常已记录: %s" % e, flush=True)
                stop.wait(self.interval)
        except KeyboardInterrupt:
            print("[daemon] 收到 Ctrl+C，退出", flush=True)
        finally:
            print("[daemon] 已停止，共 %d 轮" % self.rounds, flush=True)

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
    """

    def __init__(self, fw: Framework, upper: Optional[Framework] = None,
                 interval: float = 5.0, cursor_path: str = "",
                 audit_batch_size: int = 0, executor=None,
                 config_watcher=None, on_config_change=None,
                 transport: Transport = None, audit_topic: str = "ota/audit"):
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
        self.cursor = self._load_cursor()
        self.rounds = 0

    def _load_cursor(self) -> int:
        if not self.cursor_path or not os.path.exists(self.cursor_path):
            return 0
        try:
            with open(self.cursor_path, "r", encoding="utf-8") as f:
                return int(json.load(f).get("audit_cursor", 0))
        except (ValueError, OSError, json.JSONDecodeError):
            return 0

    def _save_cursor(self) -> None:
        if not self.cursor_path:
            return
        with open(self.cursor_path, "w", encoding="utf-8") as f:
            json.dump({"audit_cursor": self.cursor, "saved_at": _now()}, f)

    def _upload_audit(self) -> tuple:
        """审计批次上报。返回 (是否上传, 结果说明)；无上级或空批次返回 (False, 原因)。"""
        if self.upper is None and self.transport is None:
            return False, "无上级且无传输层"
        count = self.fw.audit.count() - self.cursor
        if count <= 0:
            return False, "无新事件"
        batch = self.fw.export_audit_batch(self.cursor)
        if self.audit_batch_size > 0 and len(batch["events"]) > self.audit_batch_size:
            events = batch["events"][:self.audit_batch_size]
            batch = {
                "from_node": batch["from_node"], "from_level": batch["from_level"],
                "events": events, "batch_hash": batch_digest(events),
                "next_index": self.cursor + len(events), "count": len(events),
            }
        if self.transport is not None:
            sent = self.transport.publish(self.audit_topic, batch, qos=1)
            if sent:
                self.cursor = batch["next_index"]
                self._save_cursor()
            return sent, "transport:%s" % ("sent" if sent else "offline_queued")
        ok, msg = self.upper.import_audit_batch(batch, actor="daemon")
        if ok:
            self.cursor = batch["next_index"]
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
        self.fw.append_audit("daemon_step", "daemon", {
            "round": self.rounds, "executed": len(executed),
            "timeouts": len(timeouts), "stale": len(stale),
            "audit_uploaded": uploaded, "view": result["view"]})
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

# -*- coding: utf-8 -*-
"""审计事件流 - append-only 本地 WAL + 哈希链（设计说明 2.7 节）。

单进程下够用；级联时通过 cascade.py 向上汇总。
哈希为确定性 FNV-1a 64 位，仅用于证据链，非密码学安全用途。
"""

import json
import os
import threading
from typing import Dict, List, Optional

from .models import AuditEvent


def fnv1a64(s: str) -> str:
    """确定性哈希，用于证据链。"""
    h = 1469598103934665603
    for b in s.encode("utf-8"):
        h ^= b
        h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return format(h, "016x")


def as_dict(e: AuditEvent) -> dict:
    """审计事件转可序列化字典（级联批次/落盘共用）。"""
    return {
        "event_id": e.event_id, "prev_hash": e.prev_hash,
        "event_type": e.event_type, "actor": e.actor,
        "target": e.target, "payload": e.payload, "timestamp": e.timestamp,
        "hash": e.hash, "origin_level": e.origin_level,
    }


def batch_digest(events: List[dict]) -> str:
    """批次摘要：对排序后的事件列表求确定性哈希，用于去重与完整性校验。"""
    return fnv1a64(json.dumps(events, sort_keys=True, ensure_ascii=False))


def event_hash(e: AuditEvent) -> str:
    """事件哈希覆盖全部语义字段（含前序哈希），用于链式防篡改校验。"""
    material = "|".join([
        e.prev_hash, e.event_type, e.actor,
        json.dumps(e.target, sort_keys=True, ensure_ascii=False),
        json.dumps(e.payload, sort_keys=True, ensure_ascii=False),
        e.timestamp, str(e.origin_level),
    ])
    return fnv1a64(material)


class AuditLog:
    """append-only 审计日志，带前序哈希。"""

    def __init__(self, wal_path: str):
        self.wal_path = wal_path
        self._lock = threading.Lock()
        self._events: List[AuditEvent] = []
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.wal_path):
            return
        with open(self.wal_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                d = json.loads(line)
                self._events.append(AuditEvent(
                    event_id=d["event_id"],
                    prev_hash=d["prev_hash"],
                    event_type=d["event_type"],
                    actor=d["actor"],
                    target=d.get("target", {}),
                    payload=d.get("payload", {}),
                    timestamp=d["timestamp"],
                    hash=d["hash"],
                    origin_level=d.get("origin_level", 1),
                ))

    def append(self, event_type: str, actor: str,
               target: Optional[Dict] = None, payload: Optional[Dict] = None,
               timestamp: str = "", origin_level: int = 1) -> AuditEvent:
        """追加事件并落盘。"""
        with self._lock:
            prev = self._events[-1].hash if self._events else "GENESIS"
            e = AuditEvent(
                event_id="E" + str(len(self._events) + 1),
                prev_hash=prev,
                event_type=event_type,
                actor=actor,
                target=target or {},
                payload=payload or {},
                timestamp=timestamp or "T",
                origin_level=origin_level,
            )
            e.hash = event_hash(e)
            self._events.append(e)
            with open(self.wal_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(as_dict(e), ensure_ascii=False, sort_keys=True) + "\n")
        return e

    def verify(self) -> int:
        """校验哈希链。返回首个异常事件的下标，全部有效返回 -1。

        v1.1 缺口修复：原先只比对 prev_hash 与上一条记录的 hash 字段，
        攻击者改 payload 不改 hash 字段即可通过。现在逐条重算哈希。
        """
        prev = "GENESIS"
        for i, e in enumerate(self._events):
            if e.prev_hash != prev or e.hash != event_hash(e):
                return i
            prev = e.hash
        return -1

    def chain_valid(self) -> bool:
        """哈希链完整（链接连续且每条内容与哈希一致）。"""
        return self.verify() == -1

    def events(self, event_type: Optional[str] = None) -> List[AuditEvent]:
        if event_type is None:
            return list(self._events)
        return [e for e in self._events if e.event_type == event_type]

    def batch_since(self, index: int) -> List[AuditEvent]:
        """取指定索引之后的事件（用于级联上报）。"""
        return list(self._events[index:])

    def export_batch(self, index: int) -> List[dict]:
        """v1.2：导出可 JSON 序列化的审计批次（保留原事件 ID 与哈希）。"""
        return [as_dict(e) for e in self._events[index:]]

    def count(self) -> int:
        return len(self._events)

# -*- coding: utf-8 -*-
"""边界与边界反馈 - 让模拟层明确报告"碰到了什么边界、证据在哪"。

设计原则：边界不是"跑完就算"，必须有可观察的结构化反馈：
  - 事件发生时立即 emit（带时间、来源、严重级别、证据）
  - 场景结束时做终态检查（未关闭、卡住、级联异常）
  - summary() 给出按类型/级别的统计，可直接用于断言
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

# 边界类型清单（INFO=正常边界，WARN=异常但可恢复，CRITICAL=需人工介入）
KINDS = {
    "DEVICE_PRECHECK_REJECT": "WARN",
    "DEVICE_OFFLINE": "WARN",
    "DEVICE_RESULT_REJECTED": "WARN",
    "DEVICE_LATE_DROP": "WARN",
    "NETWORK_PARTITION": "WARN",
    "NETWORK_HEAL": "INFO",
    "NETWORK_DROP": "WARN",
    "CASCADE_STALE": "WARN",
    "CASCADE_DEGRADED": "WARN",
    "CLOCK_LIMIT_REACHED": "WARN",
    "RUN_NOT_CLOSED": "CRITICAL",
    "TASK_STUCK": "CRITICAL",
    "MOCK_RESULT": "INFO",
}


@dataclass
class BoundaryEvent:
    t: float
    kind: str
    severity: str
    source: str
    detail: dict
    evidence: str


class BoundaryLog:
    """模拟边界反馈日志。"""

    def __init__(self, clock):
        self.clock = clock
        self.events: List[BoundaryEvent] = []

    def emit(self, kind: str, source: str, detail: Optional[dict] = None,
             severity: str = "", evidence: str = "") -> BoundaryEvent:
        e = BoundaryEvent(
            t=self.clock.t, kind=kind,
            severity=severity or KINDS.get(kind, "INFO"),
            source=source, detail=detail or {}, evidence=evidence)
        self.events.append(e)
        return e

    def query(self, kind: str = "", severity: str = "") -> List[BoundaryEvent]:
        return [e for e in self.events
                if (not kind or e.kind == kind) and (not severity or e.severity == severity)]

    def count(self, kind: str) -> int:
        return len(self.query(kind))

    def summary(self) -> dict:
        by_kind: Dict[str, int] = {}
        by_severity: Dict[str, int] = {}
        for e in self.events:
            by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
            by_severity[e.severity] = by_severity.get(e.severity, 0) + 1
        return {
            "total": len(self.events), "by_kind": by_kind,
            "by_severity": by_severity,
            "critical": by_severity.get("CRITICAL", 0),
        }

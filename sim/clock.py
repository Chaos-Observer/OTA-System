# -*- coding: utf-8 -*-
"""虚拟时钟与事件队列（离散事件模拟核心）。

所有时间单位都是"模拟秒"，事件按 (时间, 序号) 严格排序；
回调中可以安排新事件，队列为空或达到 max_time 即结束。
"""

import heapq
from datetime import datetime, timezone
from typing import Callable, List, Optional


class SimClock:
    """可注入框架与守护进程的虚拟时钟。"""

    def __init__(self, start: float = 0.0):
        self.t = start
        self._q: list = []
        self._seq = 0
        self.processed = 0
        self.boundary = None   # 由场景注入，用于"时间上限"边界反馈

    def __call__(self) -> float:
        """作为 Framework/Daemon 的 clock 参数直接传入。"""
        return self.t

    def iso(self, t: Optional[float] = None) -> str:
        """把虚拟时间转成 ISO-8601 时间戳（毫秒精度，保证单调）。"""
        sec = self.t if t is None else t
        return datetime.fromtimestamp(sec, timezone.utc).isoformat(timespec="milliseconds")

    def at(self, when: float, callback: Callable, name: str = "", *args, **kwargs) -> None:
        """在绝对时间 when 安排事件。"""
        self._seq += 1
        heapq.heappush(self._q, (when, self._seq, name, callback, args, kwargs))

    def after(self, delay: float, callback: Callable, name: str = "", *args, **kwargs) -> None:
        """在 delay 秒后安排事件。"""
        self.at(self.t + delay, callback, name, *args, **kwargs)

    def run_until(self, max_time: float, trace: Optional[List[dict]] = None) -> int:
        """按时间顺序执行事件直到队列空或超过 max_time。返回处理事件数。"""
        while self._q and self._q[0][0] <= max_time:
            when, _, name, cb, args, kwargs = heapq.heappop(self._q)
            self.t = when
            self.processed += 1
            if trace is not None:
                trace.append({"t": round(when, 3), "event": name})
            cb(*args, **kwargs)
        if self._q and self.boundary is not None:
            self.boundary.emit("CLOCK_LIMIT_REACHED", "clock",
                               {"max_time": max_time, "pending_events": len(self._q),
                                "next_event": self._q[0][2]},
                               evidence="事件队列仍有 %d 个事件未触发" % len(self._q))
        return self.processed

    def run_idle(self, max_time: float = 100000.0) -> int:
        return self.run_until(max_time)

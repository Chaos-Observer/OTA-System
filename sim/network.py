# -*- coding: utf-8 -*-
"""模拟网络 - 链路延迟、分区丢包、恢复。

不改动框架：只在级联上报的回调链路上决定是否"送达"以及何时送达。
"""

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from .clock import SimClock


@dataclass
class Link:
    up: bool = True
    delay: float = 0.2


class Network:
    def __init__(self, clock: SimClock, boundary=None):
        self.clock = clock
        self.boundary = boundary
        self.links: Dict[Tuple[str, str], Link] = {}
        self.dropped: List[dict] = []
        self.delivered: List[dict] = []

    def _key(self, src: str, dst: str) -> Tuple[str, str]:
        return (src, dst)

    def set_link(self, src: str, dst: str, up: bool = True, delay: float = 0.2) -> None:
        """单向链路配置。"""
        self.links[self._key(src, dst)] = Link(up=up, delay=delay)

    def partition(self, a: str, b: str) -> None:
        """双向分区。"""
        self.set_link(a, b, False)
        self.set_link(b, a, False)
        if self.boundary:
            self.boundary.emit("NETWORK_PARTITION", "network",
                               {"a": a, "b": b}, evidence="双向链路已断开")

    def heal(self, a: str, b: str) -> None:
        """双向恢复。"""
        self.set_link(a, b, True)
        self.set_link(b, a, True)
        if self.boundary:
            self.boundary.emit("NETWORK_HEAL", "network",
                               {"a": a, "b": b}, evidence="双向链路已恢复")

    def send(self, src: str, dst: str, payload: dict,
             on_deliver: Callable[[dict], None]) -> bool:
        """按链路状态投递；分区时丢弃并记录证据。"""
        link = self.links.get(self._key(src, dst), Link())
        if not link.up:
            self.dropped.append({"t": self.clock.t, "src": src, "dst": dst,
                                 "payload": payload})
            if self.boundary:
                self.boundary.emit("NETWORK_DROP", "network",
                                   {"src": src, "dst": dst, "status": payload.get("status")},
                                   evidence="分区期间消息丢弃，累计 %d 次" % len(self.dropped))
            return False

        def deliver():
            self.delivered.append({"t": self.clock.t, "src": src, "dst": dst,
                                   "status": payload.get("status")})
            on_deliver(payload)

        self.clock.after(link.delay, deliver, "net.%s->%s" % (src, dst))
        return True

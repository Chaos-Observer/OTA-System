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
    def __init__(self, clock: SimClock):
        self.clock = clock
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

    def heal(self, a: str, b: str) -> None:
        """双向恢复。"""
        self.set_link(a, b, True)
        self.set_link(b, a, True)

    def send(self, src: str, dst: str, payload: dict,
             on_deliver: Callable[[dict], None]) -> bool:
        """按链路状态投递；分区时丢弃并记录证据。"""
        link = self.links.get(self._key(src, dst), Link())
        if not link.up:
            self.dropped.append({"t": self.clock.t, "src": src, "dst": dst,
                                 "payload": payload})
            return False

        def deliver():
            self.delivered.append({"t": self.clock.t, "src": src, "dst": dst,
                                   "status": payload.get("status")})
            on_deliver(payload)

        self.clock.after(link.delay, deliver, "net.%s->%s" % (src, dst))
        return True

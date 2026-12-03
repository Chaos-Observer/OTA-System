# -*- coding: utf-8 -*-
"""级联节点 - 把 Framework 挂到模拟网络上，按心跳逐层上报视图。"""

from typing import Optional

from ota.engine import Framework

from .clock import SimClock
from .network import Network


class SimNode:
    def __init__(self, node_id: str, level: int, fw: Framework,
                 network: Network, clock: SimClock, upper: Optional["SimNode"] = None):
        self.node_id = node_id
        self.level = level
        self.fw = fw
        self.network = network
        self.clock = clock
        self.upper = upper
        self.beats = 0

    def set_upper(self, upper: "SimNode") -> None:
        self.upper = upper

    def report(self, status: Optional[str] = None) -> bool:
        """向上级上报当前视图（无上级则只更新本级）。"""
        aggregate = status if status is not None else self.fw.view_status
        if self.upper is None:
            return True
        payload = {"status": aggregate, "from_level": self.level,
                   "from_node": self.node_id}

        def deliver(p: dict):
            # Framework.report_up(upper) 的调用者是下级：self.fw.report_up(上级.fw)
            self.fw.report_up(self.upper.fw, p["status"])
            # 中间层收到后自动继续向上转发，不重算
            if self.upper.upper is not None:
                self.clock.after(0.01, self.upper.report,
                                 "node.%s.forward" % self.upper.node_id)

        return self.network.send(self.node_id, self.upper.node_id, payload, deliver)

    def start_heartbeat(self, interval: float = 3.0) -> None:
        """周期上报，网络恢复后下一次心跳自动送达。"""
        def beat():
            self.beats += 1
            self.report()
            self.clock.after(interval, beat, "node.%s.beat" % self.node_id)
        self.clock.after(interval, beat, "node.%s.beat" % self.node_id)

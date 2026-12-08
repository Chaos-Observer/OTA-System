# -*- coding: utf-8 -*-
"""传输抽象 - 把"审计批次/视图怎么送到上级"从引擎里解耦。

框架只调用 publish(topic, payload, qos)，不关心底层是同进程调用、
MQTT 还是 HTTP。真实部署由运维注入实现；仿真层可注入带分区/重放的传输。
"""

from abc import ABC, abstractmethod
from collections import defaultdict, deque
from typing import Callable, Dict, List


class Transport(ABC):
    @abstractmethod
    def publish(self, topic: str, payload: dict, qos: int = 0) -> bool:
        """发布消息；返回是否成功发出（不保证送达）。"""
        raise NotImplementedError

    def subscribe(self, topic: str, handler: Callable[[dict], None]) -> None:
        """可选：订阅接口（同进程实现用）。"""
        raise NotImplementedError


class InProcessTransport(Transport):
    """默认实现：同进程同步投递，保持 v1.2 的行为。"""

    def __init__(self, history: int = 1000):
        self._subs: Dict[str, List[Callable[[dict], None]]] = defaultdict(list)
        # 限制历史长度：常驻守护进程每轮都发布，不能无限累积（审查发现）
        self.sent = deque(maxlen=history)

    def subscribe(self, topic: str, handler: Callable[[dict], None]) -> None:
        self._subs[topic].append(handler)

    def publish(self, topic: str, payload: dict, qos: int = 0) -> bool:
        self.sent.append({"topic": topic, "payload": payload, "qos": qos})
        for h in list(self._subs.get(topic, [])):
            try:
                h(payload)
            except Exception:
                # 订阅者异常不影响发布方（守护循环不能被单个接收端打断）
                continue
        return True

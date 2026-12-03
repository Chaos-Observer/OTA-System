# -*- coding: utf-8 -*-
"""MQTT 传输仿真 - 主题、QoS、离线缓存、重连重放。

基于 sim/network 的延迟/分区能力，仿真客户端↔broker↔订阅者的两段链路。
不是真实 MQTT broker，只仿真编排层可观察的行为：
  QoS0 分区即丢；QoS1 分区期间缓存、重连后重放；重复消息由上层幂等处理。
"""

from collections import defaultdict
from typing import Callable, Dict, List, Tuple

from ota.transport import Transport

from .clock import SimClock
from .network import Network

BROKER = "BROKER"


class MqttTransport(Transport):
    def __init__(self, client_id: str, network: Network, clock: SimClock,
                 clean_session: bool = False, shared_subs=None):
        self.client_id = client_id
        self.network = network
        self.clock = clock
        self.clean_session = clean_session
        self.connected = True
        self.offline: List[Tuple[str, dict, int]] = []
        # broker 的订阅表由所有客户端共享；仿真中显式传入，避免"发布者看不到订阅者"
        self.subs: Dict[str, List[Tuple[str, Callable[[dict], None]]]] = (
            shared_subs if shared_subs is not None else defaultdict(list))
        self.published: List[dict] = []
        self.replayed: List[dict] = []

    def subscribe(self, topic: str, handler: Callable[[dict], None],
                  client_id: str = "") -> None:
        self.subs[topic].append((client_id or self.client_id, handler))

    def disconnect(self) -> None:
        self.connected = False

    def reconnect(self) -> int:
        """重连并重放 QoS>0 缓存，返回重放条数。"""
        self.connected = True
        if self.clean_session:
            self.offline.clear()
            return 0
        q = self.offline
        self.offline = []
        for topic, payload, qos in q:
            self.replayed.append({"t": self.clock.t, "topic": topic, "qos": qos})
            self._to_broker(topic, payload, qos)
        return len(q)

    def publish(self, topic: str, payload: dict, qos: int = 0) -> bool:
        self.published.append({"t": self.clock.t, "topic": topic, "qos": qos,
                               "payload": payload})
        if not self.connected:
            if qos > 0:
                self.offline.append((topic, payload, qos))
            return False
        sent = self._to_broker(topic, payload, qos)
        # 链路分区导致发送失败时，QoS1 同样缓存等待重连重放
        if not sent and qos > 0:
            self.offline.append((topic, payload, qos))
        return sent

    def _to_broker(self, topic: str, payload: dict, qos: int) -> bool:
        def deliver(_):
            # broker 向该主题的订阅者分发（两段链路，各自受分区影响）
            for sub_id, handler in list(self.subs.get(topic, [])):
                def to_sub(msg):
                    handler(msg)
                self.network.send(BROKER, sub_id, dict(payload), to_sub)
        return self.network.send(self.client_id, BROKER,
                                 {"topic": topic, "payload": payload, "qos": qos},
                                 lambda msg: deliver(msg))

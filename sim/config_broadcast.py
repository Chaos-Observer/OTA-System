# -*- coding: utf-8 -*-
"""跨进程配置广播仿真 - 各节点独立检测指纹，经传输层广播变更。"""

from ota.config_watch import ConfigWatcher
from ota.transport import Transport

CONFIG_TOPIC = "ota/config/change"


class ConfigBroadcaster:
    def __init__(self, node_id: str, paths, transport: Transport):
        self.node_id = node_id
        self.watcher = ConfigWatcher(paths)
        self.transport = transport
        self.received = []

    def subscribe(self) -> None:
        self.transport.subscribe(CONFIG_TOPIC, self._on_message, client_id=self.node_id)

    def _on_message(self, msg: dict) -> None:
        if msg.get("node") != self.node_id:
            self.received.append(msg)

    def tick(self) -> bool:
        changed = self.watcher.changed()
        if changed:
            return self.transport.publish(CONFIG_TOPIC, {
                "node": self.node_id, "paths": changed}, qos=1)
        return False

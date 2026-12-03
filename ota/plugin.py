# -*- coding: utf-8 -*-
"""边缘设备插件抽象 - 按类型模板路由不同设备协议。

框架不解析协议内容：插件只做两件事——探测设备身份、把脚本回传翻译成
统一结构。真实协议实现由运维/设备侧提供，仿真层可注入 mock 插件。
"""

from abc import ABC, abstractmethod
from typing import Dict, List, Optional


class DevicePlugin(ABC):
    plugin_id: str = "base"
    supported_types: List[str] = []

    def probe(self, context: Dict) -> Dict:
        """设备探测：至少返回 hw_model；可扩展其他身份字段。"""
        return {"hw_model": context.get("hw_model", "")}

    def translate(self, entrypoint: str, result: Dict) -> Dict:
        """协议差异翻译：把设备侧回传转成框架统一结构。"""
        return result


class PluginRegistry:
    """按 type_id 路由插件。未注册时返回 None，执行器走默认路径。"""

    def __init__(self):
        self._plugins: Dict[str, DevicePlugin] = {}

    def register(self, plugin: DevicePlugin) -> None:
        self._plugins[plugin.plugin_id] = plugin

    def for_type(self, type_id: str) -> Optional[DevicePlugin]:
        for p in self._plugins.values():
            if type_id in p.supported_types:
                return p
        return None

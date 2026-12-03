# -*- coding: utf-8 -*-
"""mock 设备协议插件 - 仿真串口/CAN/SSH 适配，不接触真实硬件。"""

from ota.plugin import DevicePlugin


class SerialPlugin(DevicePlugin):
    """MCU 串口适配：探测返回板卡型号，把 ACK 文本翻译成状态。"""
    plugin_id = "serial"
    supported_types = ["mcu_firmware"]

    def probe(self, context):
        return {"hw_model": "robot-mcu-v2", "transport": "serial"}

    def translate(self, entrypoint, result):
        raw = result.get("raw", "")
        if raw.startswith("ACK:"):
            result["status"] = "SUCCESS"
            result["current_version"] = raw.split(":", 1)[1]
        elif raw.startswith("NAK:"):
            result["status"] = "FAILED"
            result["error_code"] = "SERIAL_" + raw.split(":", 1)[1]
        return result


class CanPlugin(DevicePlugin):
    """驱动 CAN 适配。"""
    plugin_id = "can"
    supported_types = ["device_driver"]

    def probe(self, context):
        return {"hw_model": "robot-mcu-v2", "transport": "can"}


class SshPlugin(DevicePlugin):
    """Linux/内核 SSH 适配。"""
    plugin_id = "ssh"
    supported_types = ["linux_package", "kernel"]

    def probe(self, context):
        return {"hw_model": "linux-host", "transport": "ssh"}


class BrokenPlugin(DevicePlugin):
    """故障插件：翻译阶段抛异常，用于验证执行器隔离。"""
    plugin_id = "broken"
    supported_types = ["mcu_firmware"]

    def translate(self, entrypoint, result):
        raise RuntimeError("protocol decode failed")

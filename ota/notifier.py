# -*- coding: utf-8 -*-
"""通知通道抽象 - 把"告警发到哪里"从引擎里解耦。

默认 AuditNotifier 只写审计（离线可用）；可叠加日志、Webhook 或自定义实现。
引擎只调用 notify()，不关心传输协议。
"""

import json
import urllib.request
from typing import Dict, Iterable, List, Optional


class Notifier:
    """通知通道基类。"""

    def notify(self, event: Dict) -> bool:
        raise NotImplementedError


class AuditNotifier(Notifier):
    """默认通道：只返回 False，表示无需额外发送（引擎已写审计）。"""

    def notify(self, event: Dict) -> bool:
        return False


class LoggingNotifier(Notifier):
    """日志通道：把告警打到标准输出。"""

    def notify(self, event: Dict) -> bool:
        print("[ALERT] %s %s" % (event.get("event_type", "alert"),
                                 json.dumps(event, ensure_ascii=False)))
        return True


class WebhookNotifier(Notifier):
    """Webhook 通道：标准库 urllib，无第三方依赖。"""

    def __init__(self, url: str, timeout_sec: int = 5):
        self.url = url
        self.timeout_sec = timeout_sec

    def notify(self, event: Dict) -> bool:
        """发送告警。网络故障只返回 False，不能让异常冒泡回滚已提交的状态。"""
        try:
            req = urllib.request.Request(
                self.url, data=json.dumps(event, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                return resp.status < 300
        except Exception:
            return False


class NotifierChain(Notifier):
    """多通道组合：任一通道成功即视为已通知。"""

    def __init__(self, channels: Iterable[Notifier]):
        self.channels: List[Notifier] = list(channels)

    def notify(self, event: Dict) -> bool:
        ok = False
        for ch in self.channels:
            try:
                ok = ch.notify(event) or ok
            except Exception:
                continue  # 单通道失败不影响其他通道
        return ok

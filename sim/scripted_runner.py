# -*- coding: utf-8 -*-
"""脚本行为 runner - 让模拟走生产 Executor 的完整链路。

VirtualDevice 直接调 precheck/handle_result，验证的是另一条链路。
ScriptedRunner 实现 Executor 的 runner 协议（entrypoint, context -> dict），
由生产 Executor 按七入口顺序调用，模拟与真实执行共用同一套编排代码。
"""

import json
from typing import Dict

from .clock import SimClock
from .device import DeviceBehavior


class ScriptedRunner:
    """按 DeviceBehavior 生成脚本回传，供生产 Executor 消费。"""

    def __init__(self, clock: SimClock, behavior: DeviceBehavior,
                 calls: list = None):
        self.clock = clock
        self.b = behavior
        self.calls = calls if calls is not None else []
        self._n = 0

    def run(self, script_dir: str, entrypoint: str, context: Dict,
            timeout_sec: int = 60) -> Dict:
        self.calls.append(entrypoint)
        self._n += 1
        base = {
            "task_id": context.get("task_id", ""),
            "timestamp": self.clock.iso(),
            "nonce": "%s-%d" % (self.b.device_id, self._n),
            "current_version": context.get("target_version", {}).get("version", ""),
        }
        if entrypoint == "precheck":
            if self.b.precheck_reject:
                return dict(base, hw_model="unknown-model")
            return dict(base, hw_model=self.b.hw_model)
        # 业务描述的阶段名（fetch/apply/accept）与执行器入口名（fetch_artifacts/apply_update）不同
        stage_alias = {"fetch_artifacts": "fetch", "build_manifest": "verify",
                       "apply_update": "apply", "self_accept": "accept"}
        if entrypoint in ("fetch_artifacts", "build_manifest", "apply_update"):
            if self.b.fail_stage in (entrypoint, stage_alias.get(entrypoint, "")):
                return dict(base, status="FAILED", error_code=self.b.fail_code,
                            self_accept_result={"passed": False})
            return dict(base, status="RUNNING", log_ref="sim://%s/%s" %
                        (self.b.device_id, entrypoint))
        if entrypoint == "self_accept":
            if self.b.fail_stage in ("accept", "self_accept") or self.b.accept_fail:
                return dict(base, status="SUCCESS",
                            current_version="1.0.0" if self.b.wrong_version
                            else base["current_version"],
                            self_accept_result={"passed": False})
            if self.b.wrong_version:
                return dict(base, status="SUCCESS", current_version="1.0.0",
                            self_accept_result={"passed": True})
            return dict(base, status="SUCCESS",
                        self_accept_result={"passed": True, "probe": "virtual"})
        # handle_failure / handle_rollback：确认入口可达，返回过程帧
        return dict(base, status="RUNNING", stage=entrypoint)

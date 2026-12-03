# -*- coding: utf-8 -*-
"""虚拟设备 - 模拟运维脚本集的七个入口与阶段回传。

设备不持有框架引用，只通过两个回调与编排层交互：
  on_precheck(hw_model) -> bool   模拟框架调用 precheck
  on_result(ScriptResult)         模拟脚本回传

故障注入全部集中在一个 DeviceBehavior 里，便于场景组合与复现。
"""

from dataclasses import dataclass
from typing import Callable, Optional

from ota.models import ScriptResult

from .clock import SimClock


@dataclass
class DeviceBehavior:
    """单台设备的行为配置（故障注入点）。"""
    device_id: str
    hw_model: str = "robot-mcu-v2"
    stage_delay: float = 1.0        # 每阶段耗时（模拟秒）
    precheck_reject: bool = False   # 型号不符 -> REJECTED
    offline_until: float = -1.0     # 脚本阶段掉线到该时刻；-1 = 不掉线
    fail_stage: str = ""            # fetch / apply / accept 阶段失败
    fail_status: str = "FAILED"     # FAILED 或 RETRYING
    fail_code: str = "DEVICE_FAIL"
    accept_fail: bool = False       # 回 SUCCESS 但自验收不通过
    wrong_version: bool = False     # 回 SUCCESS 但版本与目标不符


class VirtualDevice:
    """按脚本集语义回传结果的虚拟设备。"""

    def __init__(self, clock: SimClock, behavior: DeviceBehavior,
                 on_precheck: Callable[[str], bool],
                 on_result: Callable[[ScriptResult], tuple]):
        self.clock = clock
        self.b = behavior
        self.on_precheck = on_precheck
        self.on_result = on_result
        self.started = False
        self.results: list = []
        self._nonce = 0

    def start(self, task_id: str, target_version: str) -> None:
        """脚本启动：先 precheck，通过后依次 fetch/apply/accept。"""
        if self.started:
            return
        self.started = True
        self.task_id = task_id
        self.target = target_version
        d = self.b.stage_delay
        self.clock.after(d / 2, self._do_precheck, "device.%s.precheck" % self.b.device_id)

    # ---------- 内部阶段 ----------
    def _do_precheck(self) -> None:
        passed = self.on_precheck(self.b.hw_model)
        self.results.append(("precheck", passed))
        if not passed:
            return
        self._run_stage("fetch", 20, self._do_apply)

    def _run_stage(self, stage: str, progress: int, next_step: Callable) -> None:
        def run():
            # 掉线：不回传，等到 offline_until 再继续本阶段
            if self.b.offline_until > self.clock.t:
                self.results.append(("offline", stage))
                self.clock.at(self.b.offline_until + 0.01, run,
                              "device.%s.resume" % self.b.device_id)
                return
            if self.b.fail_stage == stage:
                self._emit(self.b.fail_status, progress, error_code=self.b.fail_code)
                return  # 失败后不再走后续阶段
            self._emit("RUNNING", progress, stage=stage)
            self.clock.after(self.b.stage_delay, next_step,
                             "device.%s.%s" % (self.b.device_id, stage))
        self.clock.after(self.b.stage_delay, run, "device.%s.%s" % (self.b.device_id, stage))

    def _do_apply(self) -> None:
        self._run_stage("apply", 60, self._do_accept)

    def _do_accept(self) -> None:
        def run():
            if self.b.offline_until > self.clock.t:
                self.results.append(("offline", "accept"))
                self.clock.at(self.b.offline_until + 0.01, run,
                              "device.%s.resume" % self.b.device_id)
                return
            if self.b.fail_stage == "accept":
                self._emit(self.b.fail_status, 90, error_code=self.b.fail_code)
                return
            if self.b.accept_fail or self.b.wrong_version:
                self._emit("SUCCESS", 100, passed=False if self.b.accept_fail else True)
                return
            self._emit("SUCCESS", 100)
        self.clock.after(self.b.stage_delay, run, "device.%s.accept" % self.b.device_id)

    def _emit(self, status: str, progress: int, *, stage: str = "",
              error_code: str = "", passed: bool = True) -> None:
        self._nonce += 1
        version = "1.0.0" if self.b.wrong_version else self.target
        r = ScriptResult(
            task_id=self.task_id, status=status, current_version=version,
            self_accept_result={"passed": passed, "probe": "virtual"},
            error_code=error_code, log_ref="sim://%s/%s" % (self.b.device_id, self._nonce),
            timestamp=self.clock.iso(), nonce="%s-%d" % (self.b.device_id, self._nonce),
            stage=stage, progress=progress,
        )
        accepted, msg = self.on_result(r)
        self.results.append((status, stage or "final", accepted, msg))

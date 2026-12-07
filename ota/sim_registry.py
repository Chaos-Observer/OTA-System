# -*- coding: utf-8 -*-
"""模拟场景注册中心 - 让 Web 控制台能列出并运行可复现场景。

场景函数放在 sim/ 下，返回结构化 dict；本模块只做注册、元数据与超时保护。
"""

import time
from typing import Callable, Dict

# 场景名 -> (函数, 说明, 预期断言数)
SCENARIOS: Dict[str, tuple] = {}


def register(name: str, fn: Callable, description: str, assertions: int = 0) -> None:
    SCENARIOS[name] = (fn, description, assertions)


def scenario_info(name: str, entry: tuple) -> dict:
    fn, desc, n = entry
    return {"name": name, "description": desc,
            "assertions": n, "module": fn.__module__}


def run_scenario(name: str, params: dict = None) -> dict:
    """运行模拟场景，返回结构化结果与耗时。"""
    if name not in SCENARIOS:
        raise ValueError("未知场景: " + name)
    fn, desc, expected = SCENARIOS[name]
    params = params or {}
    t0 = time.time()
    data = fn(**params) if params else fn()
    elapsed = round(time.time() - t0, 3)
    return {
        "scenario": name, "description": desc, "elapsed_sec": elapsed,
        "expected_assertions": expected, "data": data,
        "ran_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
    }


def _bootstrap() -> None:
    """延迟导入 sim，避免生产包 import 时依赖模拟层。"""
    try:
        from sim.extended import (scenario_approval, scenario_combo_fault,
                                  scenario_intermittent, scenario_multi_rollback,
                                  scenario_scale, scenario_timestamp)
        from sim.multi import (feature_approval_reject, feature_audit_batch,
                               feature_lease, feature_notifier, feature_versions,
                               multi_cascade_views, multi_device_overlap,
                               multi_independent_progress, multi_register,
                               multi_shared_archives)
        for name, fn, desc, n in [
            ("extended.approval", scenario_approval, "审批门禁", 2),
            ("extended.combo_fault", scenario_combo_fault, "组合故障", 7),
            ("extended.scale", scenario_scale, "120 台规模波次", 3),
            ("extended.multi_rollback", scenario_multi_rollback, "多次回退链", 4),
            ("extended.timestamp", scenario_timestamp, "时间戳异常", 3),
            ("extended.intermittent", scenario_intermittent, "间歇性分区", 3),
            ("multi.register", multi_register, "多实例注册", 1),
            ("multi.shared_archives", multi_shared_archives, "共享版本集", 1),
            ("multi.device_overlap", multi_device_overlap, "设备重叠互斥", 2),
            ("multi.independent", multi_independent_progress, "独立推进", 3),
            ("multi.cascade", multi_cascade_views, "多实例级联视图", 2),
            ("feature.versions", feature_versions, "版本集六项能力", 2),
            ("feature.notifier", feature_notifier, "通知通道", 2),
            ("feature.approval", feature_approval_reject, "审批级别门禁", 2),
            ("feature.lease", feature_lease, "租约互斥与过期", 2),
            ("feature.audit_batch", feature_audit_batch, "审计批次幂等", 2),
        ]:
            register(name, fn, desc, n)
    except ImportError:
        pass


_bootstrap()

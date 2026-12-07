#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""扩展模拟场景验证：审批门禁、组合故障、规模波次、多次回退、时间戳、间歇分区。

运行：python verify/sim_extended_e2e.py
"""

import sys

ROOT = os_dir = __import__("os").path.dirname(
    __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota import Framework, Store  # noqa: E402
from sim.extended import (scenario_approval, scenario_combo_fault,  # noqa: E402
                          scenario_intermittent, scenario_multi_rollback,
                          scenario_scale, scenario_timestamp)

PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def main():
    print("===== E1 审批门禁 =====")
    r = scenario_approval()
    check(r["pending_state"] == "PENDING" and r["need_level"] == 2,
          "切换单待审批且级别 2", r["pending_state"])
    check(r["dispatch_before"] == [] and r["tasks_before"] == ["PENDING"],
          "未批准时无任务可调度", r["dispatch_before"])

    print("\n===== E2 组合故障 =====")
    r = scenario_combo_fault()
    check(r["status"] == "DEGRADED" and r["closed"], "整单 DEGRADED 并关闭", r["status"])
    check(r["states"]["OFFLINE"] == "WAIT_CONFIRM" and
          r["errors"]["OFFLINE"] == "RETRY_EXHAUSTED:TIMEOUT",
          "掉线超时重试耗尽", r["errors"]["OFFLINE"])
    check(r["states"]["ACCEPT_FAIL"] == "WAIT_CONFIRM" and
          r["errors"]["ACCEPT_FAIL"] == "SELF_ACCEPT_FAILED",
          "自验收失败被识别", r["errors"]["ACCEPT_FAIL"])
    check(r["states"]["WRONG_HW"] == "REJECTED" and
          r["errors"]["WRONG_HW"] == "PRECHECK_REJECTED",
          "型号不符进入 REJECTED（不再误判 SUCCESS）", r["states"]["WRONG_HW"])
    check(r["states"]["GOOD"] == "SUCCESS", "正常设备不受其他故障影响",
          r["states"]["GOOD"])
    check(r["summary"]["success"] == 1 and r["summary"]["wait_confirm"] == 2 and
          r["summary"]["rejected"] == 1, "汇总视图正确", r["summary"])

    print("\n===== E3 规模波次 120 台 =====")
    r = scenario_scale()
    check(r["total"] == 120 and r["waves_done"] == r["expected_waves"] == 8,
          "120 台分 8 波全部推进", "%s/%s" % (r["waves_done"], r["expected_waves"]))
    check(r["success"] == 120 and r["started"] == 120 and r["status"] == "SUCCESS",
          "全部设备成功", r["success"])
    check(r["closed"], "整单关闭", r["closed"])

    print("\n===== E4 多次回退链 =====")
    r = scenario_multi_rollback()
    check(r["chain"] == ["DEGRADED", "SUCCESS", "DEGRADED", "SUCCESS"],
          "失败→回退成功→失败→再回退成功", r["chain"])
    check(r["kinds"] == ["switch", "rollback", "switch", "rollback"],
          "切换单类型交替正确", r["kinds"])
    check(r["final_ptr"] == "1.0.0" and r["all_closed"],
          "最终目标指针回到 1.0.0 且全部关闭", r["final_ptr"])
    check(all(r["rollback_of"]), "两张回退单都有来源", r["rollback_of"])

    print("\n===== E5 时间戳异常 =====")
    r = scenario_timestamp()
    check(r["first"][0] and not r["second"][0] and "旧帧" in r["second"][1],
          "逆序旧帧被拒收", r["second"][1])
    check(r["progress"] == 20 and r["stage"] == "fetch",
          "旧帧未改写当前状态", r["stage"])
    check(r["drift_events"] == 1, "旧帧丢弃有审计证据", r["drift_events"])

    print("\n===== E6 间歇性分区 =====")
    r = scenario_intermittent()
    check(r["dropped"] == [1, 2], "两次分区各丢一条上报", r["dropped"])
    check(r["view_after_heal"] == "DEGRADED", "恢复后上级看到 DEGRADED",
          r["view_after_heal"])
    check(r["view_after_second_partition"] == "DEGRADED" and r["delivered"] == 2,
          "再次分区不回滚到旧视图", r["view_after_second_partition"])

    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

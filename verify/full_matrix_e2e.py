#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全功能矩阵模拟验证：多实例 + 引擎全部公开能力。

运行：python verify/full_matrix_e2e.py
"""

import sys

ROOT = os_dir = __import__("os").path.dirname(
    __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
sys.path.insert(0, ROOT)

from sim import multi as m  # noqa: E402

PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def main():
    print("===== M1 多实例注册与共享版本集 =====")
    r = m.multi_register()
    check(r["count"] == 2 and r["ids"] == ["inst-A", "inst-B"],
          "两个实例可共存", r["ids"])
    r = m.multi_shared_archives()
    check(r["both_created"] and r["versions"] == ["2.0.0", "2.0.0"] and
          r["archives"] == 3, "共享版本集，各自建单", r["versions"])

    print("\n===== M2 多实例设备重叠互斥 =====")
    r = m.multi_device_overlap()
    check(r["blocked"], "设备重叠时第二实例建单被拒", r["blocked"])
    check(r["after_close"] and r["devices_b"] == ["SHARED", "B2"],
          "第一单关闭后第二实例可用", r["devices_b"])

    print("\n===== M3 多实例独立推进 =====")
    r = m.multi_independent_progress()
    check(r["a_ptr"] == "2.0.0" and r["b_ptr"] == "1.0.0",
          "成功推进、失败不推进，互不影响", [r["a_ptr"], r["b_ptr"]])
    check(r["a_status"] == "SUCCESS" and r["b_status"] == "DEGRADED",
          "两单状态独立", [r["a_status"], r["b_status"]])
    check(r["a_lock"] is None and r["b_lock"] is None, "两实例均已解锁", "null")

    print("\n===== M4 多实例级联视图 =====")
    r = m.multi_cascade_views()
    check(all(v == "DEGRADED" for v in r["views"]),
          "DEGRADED 从底层逐层传到顶层", r["views"])
    check(r["l1_children"].get("L2") == "DEGRADED", "L1 记录 L2 子视图",
          r["l1_children"])

    print("\n===== M5 版本集六项能力 =====")
    r = m.feature_versions()
    check(r["latest"] == "3.0.0" and r["exact"] == "1.0.0" and
          r["compat"] == "3.0.0", "排序/解析/兼容过滤", r)
    check(r["removed"] == [] and len(r["remaining"]) == 3,
          "保护列表覆盖唯一可删版本时 GC 不删", r["remaining"])

    print("\n===== M6 通知通道 =====")
    r = m.feature_notifier()
    check(r["notified"] == 1 and r["types"] == ["wait_confirm"],
          "告警通知实际送达", r["types"])
    check(r["severities"] == ["WARN"], "通知带严重级别", r["severities"])

    print("\n===== M7 审批门禁 =====")
    r = m.feature_approval_reject()
    check(r["pending"] == "PENDING" and r["before"] == [],
          "未批准不可调度", r["pending"])
    check(r["level_ok"] and r["after_count"] == 1,
          "级别不足被拒，正确级别放行", r["after_count"])

    print("\n===== M8 任务租约 =====")
    r = m.feature_lease()
    check(r["a"] and not r["b"], "租约期内互斥", [r["a"], r["b"]])
    check(r["after_expire"] and r["after_release"], "过期与释放后可领取",
          [r["after_expire"], r["after_release"]])

    print("\n===== M9 审计批次 =====")
    r = m.feature_audit_batch()
    check(r["count"] >= 5 and r["hash_len"] == 16, "批次导出含摘要",
          [r["count"], r["hash_len"]])
    check(r["first"] and not r["second"] and "重复" in r["msg"],
          "重复导入幂等丢弃", r["msg"])

    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

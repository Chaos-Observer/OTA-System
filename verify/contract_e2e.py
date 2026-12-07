#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规则契约一致性验证：规则声明必须与引擎实际行为一致。

运行：python verify/contract_e2e.py
"""

import sys
from dataclasses import replace

ROOT = os_path = __import__("os").path.dirname(
    __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota.rules import load_rule_template, validate_contract  # noqa: E402

PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def main():
    rules = load_rule_template(ROOT + "/config/rules.schema.yaml")
    print("===== C1 当前规则与引擎一致 =====")
    errs = validate_contract(rules)
    check(errs == [], "契约校验通过", errs)

    print("\n===== C2 篡改状态机被检测 =====")
    bad = replace(rules, task_state_machine=dict(rules.task_state_machine,
        transitions={"PENDING": ["SUCCESS"]}))
    errs = validate_contract(bad)
    check(any("状态集合" in e for e in errs), "状态集合漂移被检测", errs[:1])

    bad2 = replace(rules, task_state_machine=dict(rules.task_state_machine,
        transitions=dict(rules.task_state_machine["transitions"],
                         RUNNING=["SUCCESS"])))
    errs = validate_contract(bad2)
    check(any("RUNNING" in e for e in errs), "迁移定义漂移被检测", errs[:1])

    print("\n===== C3 篡改终态与回传契约被检测 =====")
    bad3 = replace(rules, task_state_machine=dict(rules.task_state_machine,
        terminal=["SUCCESS"]))
    check(any("终态" in e for e in validate_contract(bad3)), "终态漂移被检测", 
          validate_contract(bad3)[:1])
    bad4 = replace(rules, script_result_schema=dict(rules.script_result_schema,
        status_enum=["SUCCESS"]))
    check(any("回传状态枚举" in e for e in validate_contract(bad4)),
          "回传状态漂移被检测", validate_contract(bad4)[:1])
    bad5 = replace(rules, script_result_schema=dict(rules.script_result_schema,
        success_requires=[]))
    check(any("成功条件" in e for e in validate_contract(bad5)),
          "成功条件漂移被检测", validate_contract(bad5)[:1])

    print("\n===== C4 规则文件实际内容 =====")
    sm = rules.task_state_machine
    check(len(sm["transitions"]) == 8 and
          all(sm["transitions"][s] == [] for s in ("SUCCESS", "WAIT_CONFIRM",
                                                    "REJECTED", "CANCELLED")),
          "四个终态都在规则表里声明且无出边",
          sorted(sm["transitions"].keys()))

    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

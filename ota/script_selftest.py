# -*- coding: utf-8 -*-
"""业务脚本接入自检 - 不接真实硬件就能验证脚本是否满足框架契约。

背景：框架只定义协议与回传结构，业务由脚本实现。此前业务方接入前只能靠真实
硬件跑一遍才能知道脚本合不合规。`script-check` 只校验目录结构（七个入口文件 +
script.yaml），不校验回传；`validate_result` 只校验字段与状态枚举。

本模块用 MOCK 上下文真实起子进程调用七个入口，逐项报告：

  格式合规（必须，不合规则接入会被框架拒绝）
    - 返回可解析 JSON
    - required_fields 齐全
    - status 在 status_enum 内
    - timestamp 可解析、nonce 非空
    - 时间戳不早于上下文里的 last_accepted_ts（timestamp_monotonic）

  语义提示（不是错误，框架会据此判定任务终态）
    - status=SUCCESS 但 self_accept_result.passed=false -> 框架判 SELF_ACCEPT_FAILED
    - status=SUCCESS 但 current_version != target -> 框架判 VERSION_MISMATCH
    - 非终态入口返回终态 -> 框架只接受 self_accept 的终态

⚠ 自检会真实调用入口（stdin 喂 MOCK 上下文）。请对 MOCK 脚本集或测试环境使用，
不要对生产脚本集执行 —— 入口可能真的去刷写设备。
"""

import json
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .rules import RuleTemplate
from .script_contract import ENTRYPOINTS, validate_script_dir

TERMINAL_ENTRIES = ("self_accept",)


def mock_context(task_id: str = "SELFTEST-T1", version: str = "9.9.9",
                 last_accepted_ts: str = "") -> Dict:
    """构造自检用的 MOCK 上下文（字段与 build_context 一致，不含任何硬件信息）。"""
    return {
        "instance_id": "selftest-instance",
        "run_id": "SELFTEST-RUN",
        "task_id": task_id,
        "device_id": "SELFTEST-DEV",
        "run_kind": "switch",
        "attempt": 1,
        "last_accepted_ts": last_accepted_ts,
        "target_version": {"version": version, "hash": "sha256:selftest",
                           "download_url": ""},
        "script_version": "selftest",
        "strategy": {"timeout_sec": 30, "retry_count": 0},
        "manifest": {},
        "archive": {"artifact_list": [], "compatibility": {}},
    }


def _parse_ts(v) -> Optional[datetime]:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def check_frame(raw, rules: Optional[RuleTemplate], entry: str,
               target_version: str) -> Dict:
    """校验单个回传帧。返回 {errors: [...], hints: [...]}。"""
    errors: List[str] = []
    hints: List[str] = []
    if not isinstance(raw, dict):
        return {"errors": ["回传不是 JSON 对象"], "hints": []}

    schema = (rules.script_result_schema if rules else None) or {}
    required = list(schema.get("required_fields")
                    or ["task_id", "status", "self_accept_result",
                        "timestamp", "nonce"])
    status = str(raw.get("status", "")).strip().upper()
    if status == "RUNNING" and "self_accept_result" in required:
        required.remove("self_accept_result")
    for f in required:
        if f not in raw:
            errors.append("缺少字段: %s" % f)

    allowed = schema.get("status_enum") or []
    if allowed and status and status not in allowed:
        errors.append("状态非法: %s（允许 %s）" % (status, allowed))
    if not status:
        errors.append("status 为空")

    if not raw.get("nonce"):
        errors.append("nonce 为空（幂等键缺失，框架无法去重）")
    ts = _parse_ts(raw.get("timestamp"))
    if ts is None:
        errors.append("timestamp 缺失或无法解析: %r" % raw.get("timestamp"))

    if status == "SUCCESS":
        sa = raw.get("self_accept_result")
        passed = sa.get("passed") if isinstance(sa, dict) else sa
        if not passed:
            hints.append("status=SUCCESS 但自验收未通过 -> "
                         "框架会判 SELF_ACCEPT_FAILED 并转 WAIT_CONFIRM")
        cur = raw.get("current_version", "")
        if cur != target_version:
            hints.append("status=SUCCESS 但 current_version=%s != 目标 %s -> "
                         "框架会判 VERSION_MISMATCH" % (cur, target_version))
    elif status in ("FAILED", "RETRYING") and entry not in TERMINAL_ENTRIES:
        hints.append("过程入口 %s 返回 %s：框架会立即结束本轮并按该状态推进"
                     % (entry, status))
    if entry in TERMINAL_ENTRIES and status == "RUNNING":
        hints.append("终态入口 self_accept 只返回 RUNNING：任务会一直等到超时")

    return {"errors": errors, "hints": hints}


def selftest_script_dir(script_dir: str, rules: Optional[RuleTemplate] = None,
                        timeout_sec: int = 30) -> Dict:
    """对脚本集做接入自检，返回结构化结果。

    返回 {"ok": bool, "structure": [...], "entries": {entry: {...}},
          "errors": [...], "hints": [...]}
    """
    from .scripts import invoke_script      # 延迟导入，避免循环依赖

    structure = validate_script_dir(script_dir, rules)
    result = {"ok": not structure, "structure": structure, "entries": {},
              "errors": list(structure), "hints": []}
    if structure:
        return result

    version = "9.9.9"
    for entry in ENTRYPOINTS:
        item = {"errors": [], "hints": [], "status": "", "raw_ok": False}
        raw = invoke_script(script_dir, entry, mock_context(version=version),
                            timeout_sec=timeout_sec)
        item["raw_ok"] = isinstance(raw, dict) and "error_code" not in raw
        item["status"] = str(raw.get("status", "")) if isinstance(raw, dict) else ""
        chk = check_frame(raw, rules, entry, version)
        item["errors"] = chk["errors"]
        item["hints"] = chk["hints"]
        result["entries"][entry] = item
        for e in chk["errors"]:
            result["errors"].append("%s: %s" % (entry, e))
        for h in chk["hints"]:
            result["hints"].append("%s: %s" % (entry, h))

    # 时间戳单调：把上一帧时间戳作为 last_accepted_ts 再调一次，不应倒退
    mono_err = []
    for entry in ("fetch_artifacts", "build_manifest", "apply_update",
                 "self_accept"):
        first = invoke_script(script_dir, entry, mock_context(version=version),
                              timeout_sec=timeout_sec)
        last = first.get("timestamp", "") if isinstance(first, dict) else ""
        if not last:
            continue
        second = invoke_script(script_dir, entry,
                               mock_context(version=version,
                                            last_accepted_ts=last),
                               timeout_sec=timeout_sec)
        t1, t2 = _parse_ts(last), _parse_ts(
            second.get("timestamp") if isinstance(second, dict) else "")
        if t1 and t2 and t2 < t1:
            mono_err.append("%s: 回传时间戳倒退（%s < %s），会被框架按旧帧丢弃"
                            % (entry, t2.isoformat(), t1.isoformat()))
    result["errors"].extend(mono_err)
    result["ok"] = not result["errors"]
    return result

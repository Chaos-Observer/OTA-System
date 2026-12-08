#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MOCK 脚本实现（示例脚本集共用）。

本文件**不实现任何真实 OTA 逻辑**，只做一件事：按框架的脚本接入契约
（stdin 读 JSON 上下文 / stdout 写 JSON 结果）返回合法回传帧，让编排层的
调度、状态机、重试、回退、审计链路可以被真实子进程验证。

真实部署时业务方用自己脚本替换七个入口即可，框架不解析脚本内容。

行为由同目录 simulation.yaml 描述（与框架内 ScriptedRunner 共用同一份），
因此"真实子进程 MOCK"与"进程内模拟"两条路径行为一致：

  hw_model         precheck 上报的硬件型号
  precheck_reject  true 时上报不匹配的型号（模拟前置校验不通过）
  fail_stage       命中 fetch/verify/apply/accept 时该阶段直接失败
  fail_code        失败错误码
  accept_fail      true 时自验收不通过（self_accept_result.passed=false）
  wrong_version    true 时回传版本不等于目标版本（模拟刷错版本）
  mock_status      非空时强制回传该状态（用于覆盖 RUNNING/SUCCESS/FAILED/RETRYING）
  sleep_sec        每个入口额外睡眠秒数（用于验证超时，默认 0）

只依赖标准库：simulation.yaml 优先按 JSON 解析（示例即 JSON 格式），
解析失败再尝试 YAML，YAML 不可用则退回空配置。
"""

import json
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))

# 入口名 -> (stage 字段, progress 进度)
STAGE_OF = {
    "precheck": ("precheck", 0),
    "fetch_artifacts": ("fetch", 20),
    "build_manifest": ("verify", 40),
    "apply_update": ("apply", 80),
    "handle_rollback": ("rollback", 80),
    "self_accept": ("accept", 100),
    "handle_failure": ("failure", 100),
}
# 业务描述的阶段名与执行器入口名的对应（simulation.yaml 用业务名）
ALIAS = {
    "fetch_artifacts": "fetch", "build_manifest": "verify",
    "apply_update": "apply", "self_accept": "accept",
}


def _load_sim():
    path = os.path.join(HERE, "simulation.yaml")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return {}
    try:
        d = json.loads(raw)
    except ValueError:
        try:
            import yaml
            d = yaml.safe_load(raw)
        except Exception:
            return {}
    return d if isinstance(d, dict) else {}


def _now(last_accepted_ts):
    """生成不早于已接受时间戳的 UTC 时间戳（框架要求时间戳单调）。"""
    now = datetime.now(timezone.utc)
    if last_accepted_ts:
        try:
            last = datetime.fromisoformat(str(last_accepted_ts))
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if last > now:
                now = last + timedelta(microseconds=1)
        except ValueError:
            pass
    return now.isoformat()


def _frame(ctx, entry, status, **extra):
    stage, progress = STAGE_OF.get(entry, ("", -1))
    frame = {
        "task_id": ctx.get("task_id", ""),
        "status": status,
        "timestamp": _now(ctx.get("last_accepted_ts", "")),
        "nonce": uuid.uuid4().hex,
        "current_version": (ctx.get("target_version") or {}).get("version", ""),
        "self_accept_result": {"passed": False},
        "stage": stage,
        "progress": progress,
        "log_ref": "mock://%s/%s" % (ctx.get("device_id", ""), entry),
    }
    frame.update(extra)
    return frame


def main(entry):
    """入口：读 stdin 上下文，写 stdout 回传帧。返回进程退出码。"""
    try:
        ctx = json.load(sys.stdin) if not sys.stdin.isatty() else {}
    except ValueError:
        ctx = {}
    if not isinstance(ctx, dict):
        ctx = {}

    sim = _load_sim()
    delay = float(sim.get("sleep_sec", 0) or 0)
    if delay > 0:
        time.sleep(delay)

    target = (ctx.get("target_version") or {}).get("version", "")
    forced = str(sim.get("mock_status", "") or "").strip().upper()
    fail_stage = str(sim.get("fail_stage", "") or "").strip()
    fail_code = str(sim.get("fail_code", "") or "DEVICE_FAIL")
    alias = ALIAS.get(entry, entry)

    # 1) 强制状态（用于覆盖任意入口的返回）
    if forced:
        if forced == "SUCCESS":
            return _emit(_frame(ctx, entry, "SUCCESS",
                                self_accept_result={"passed": True},
                                current_version=target))
        if forced == "FAILED":
            return _emit(_frame(ctx, entry, "FAILED", error_code=fail_code))
        return _emit(_frame(ctx, entry, forced))

    # 2) precheck：只上报硬件型号，不带终态
    if entry == "precheck":
        hw = "unknown-model" if sim.get("precheck_reject") else sim.get(
            "hw_model", "robot-mcu-v2")
        return _emit(_frame(ctx, entry, "RUNNING", hw_model=hw))

    # 3) 过程阶段：默认 RUNNING 进度帧；命中 fail_stage 直接失败
    if entry in ("fetch_artifacts", "build_manifest", "apply_update",
                 "handle_rollback"):
        if fail_stage in (entry, alias):
            return _emit(_frame(ctx, entry, "FAILED", error_code=fail_code))
        return _emit(_frame(ctx, entry, "RUNNING"))

    # 4) 自验收：唯一产生终态的入口
    if entry == "self_accept":
        if fail_stage in ("accept", "self_accept") or sim.get("accept_fail"):
            return _emit(_frame(ctx, entry, "SUCCESS",
                                self_accept_result={"passed": False}))
        if sim.get("wrong_version"):
            # 模拟刷错版本：回传版本不等于目标版本，框架据此判不通过
            return _emit(_frame(ctx, entry, "SUCCESS", current_version="1.0.0",
                                self_accept_result={"passed": True}))
        return _emit(_frame(ctx, entry, "SUCCESS",
                            self_accept_result={"passed": True,
                                                "probe": "mock"},
                            verification_result="hash:ok"))

    # 5) handle_failure：框架当前不主动调用，保留为合规入口
    if entry == "handle_failure":
        return _emit(_frame(ctx, entry, "RUNNING"))

    return _emit(_frame(ctx, entry, "FAILED", error_code="UNKNOWN_ENTRY"))


def _emit(frame):
    sys.stdout.write(json.dumps(frame, ensure_ascii=False))
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(os.path.basename(sys.argv[0])))

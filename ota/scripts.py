# -*- coding: utf-8 -*-
"""脚本集接口 - 框架与脚本的边界（设计说明 3 节）。

框架只生成调用上下文、接收结构化回传，不解析脚本内容、不提供运行环境。
脚本由运维独立维护（source=ops_maintained），不经版本档上传接口。
"""

import json
import os
import subprocess
import sys
import uuid
from typing import Dict, List, Optional

from .engine import monotonic_ts

from .models import Instance, Run, RuleTemplate, ScriptResult, VersionArchive
from .rules import validate_result


def build_context(run: Run, task_id: str, inst: Instance,
                  archive: Optional[VersionArchive],
                  manifest: Dict) -> Dict:
    """生成框架→脚本的调用上下文（设计说明 3.1 节）。"""
    task = next((t for t in run.tasks if t.task_id == task_id), None)
    return {
        "instance_id": inst.instance_id,
        "run_id": run.run_id,
        "task_id": task_id,
        "device_id": task.device_id if task else "",
        "run_kind": run.kind,          # switch / rollback：回退单走 handle_rollback
        "attempt": task.attempts if task else 0,
        "last_accepted_ts": task.last_ts if task else "",
        "target_version": {
            "version": run.target_version,
            "hash": run.target_hash,
            "download_url": "",  # 由运维脚本集自行解析存储位置
        },
        "script_version": inst.script_ref.script_version,
        "strategy": {
            "timeout_sec": inst.strategy.timeout_sec,
            "retry_count": inst.strategy.retry_count,
        },
        "manifest": manifest,
        "archive": {
            "artifact_list": archive.artifact_list if archive else [],
            "compatibility": archive.compatibility if archive else {},
        } if archive else {},
    }


def parse_result(raw: Dict, rules: RuleTemplate = None) -> ScriptResult:
    """解析脚本→框架的回传（设计说明 3.2 节 + 增强字段）。

    传入 rules 时按元规则模板校验契约；缺字段/非法状态直接拒绝。
    """
    if rules is not None:
        errors = validate_result(raw, rules)
        if errors:
            raise ValueError("; ".join(errors))
    sa = raw.get("self_accept_result")
    if isinstance(sa, bool):
        sa = {"passed": sa}
    # 状态统一大写：脚本回传 "success" 与 "SUCCESS" 语义相同，不应因大小写被拒
    status = str(raw["status"]).strip().upper()
    progress = raw.get("progress", -1)
    try:
        progress = int(progress)
    except (TypeError, ValueError):
        progress = -1
    return ScriptResult(
        task_id=raw["task_id"],
        status=status,
        current_version=raw.get("current_version", ""),
        self_accept_result=sa,
        error_code=raw.get("error_code", ""),
        log_ref=raw.get("log_ref", ""),
        timestamp=raw.get("timestamp", ""),
        nonce=raw.get("nonce", ""),
        stage=raw.get("stage", ""),
        progress=progress,
        verification_result=raw.get("verification_result", "hash:ok"),
    )


def _resolve_argv(path: str) -> List[str]:
    """把入口文件解析成可执行命令（两端统一）。

    契约要求入口是**无扩展名**文件（`validate_script_dir` 按入口名直接 isfile），
    所以框架必须自己判断该怎么起进程：

      1. 同名扩展名变体：`.exe/.cmd/.bat` 直接执行，`.py` 交给当前解释器。
      2. shebang：`#!/usr/bin/env python3` 这类声明。python 系列一律映射到
         `sys.executable` —— 否则 Windows 上没有 `python3` 会直接 FileNotFoundError
         （示例脚本集就是这种写法，实测失败）。
      3. 批处理内容：首行 `@echo off` / `rem` / `::` 时，Windows 用 `cmd /c`。
      4. 兜底：有可执行位就直接执行，否则交给当前解释器。

    （审查发现：示例脚本集七个入口都是无扩展名文件，原实现只在 Windows 上做扩展名
    探测、且 shebang 原样使用 `python3`，导致 Windows 与 Linux 都起不来。）
    """
    for ext in (".exe", ".cmd", ".bat", ".py"):
        cand = path + ext
        if os.path.isfile(cand):
            return [sys.executable, cand] if ext == ".py" else [cand]

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            first = f.readline().strip()
    except OSError:
        first = ""

    if first.startswith("#!"):
        interp = first[2:].strip().split()
        if interp and os.path.basename(interp[0]) == "env":
            interp = interp[1:]
        if interp:
            head = os.path.basename(interp[0]).lower()
            if head in ("python", "python3", "python.exe", "python3.exe",
                        "python2", "python2.exe"):
                # 统一用当前解释器：示例脚本只用标准库，换解释器没有意义，
                # 而 Windows 上通常只有 python.exe 没有 python3
                return [sys.executable] + interp[1:] + [path]
            return interp + [path]

    low = first.lower()
    if low.startswith("@echo off") or low.startswith("rem ") or low.startswith("::"):
        if os.name == "nt":
            return ["cmd", "/c", path]
        # 非 Windows 无法执行批处理，落到兜底

    if os.name != "nt" and os.access(path, os.X_OK):
        return [path]
    return [sys.executable, path]


def invoke_script(script_dir: str, entrypoint: str, context: Dict,
                  timeout_sec: int = 60) -> Dict:
    """调用脚本集入口（示例实现：执行目录下同名可执行文件/脚本）。

    框架不解释脚本内容，只把上下文以 JSON 通过 stdin 传入，
    并期望 stdout 返回 JSON 结果。真实部署可替换为任何 RPC/消息机制。
    任何调用异常（超时、无权限、进程创建失败）都转成合法失败帧，
    不让异常逸出导致任务卡在 RUNNING。
    """
    path = os.path.join(script_dir, entrypoint)

    def failure_frame(code, log=""):
        # 失败路径也必须满足回传契约，否则严格契约校验会抛异常、任务卡在 RUNNING
        return {
            "task_id": context.get("task_id", ""), "status": "FAILED",
            "current_version": "", "self_accept_result": {"passed": False},
            "error_code": code, "log_ref": log,
            # 单调时间戳：不早于任务已接受的时间戳，避免被"旧帧丢弃"拒收
            "timestamp": monotonic_ts(context.get("last_accepted_ts", "")),
            "nonce": uuid.uuid4().hex,
        }

    if not os.path.exists(path):
        # 脚本缺失是执行失败，不是 API 错误：返回合法失败帧，任务进 WAIT_CONFIRM
        return failure_frame("SCRIPT_NOT_FOUND", path)
    argv = _resolve_argv(path)
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(context, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        return failure_frame("SCRIPT_ERROR:Timeout",
                             "%s 超时 %ss" % (entrypoint, timeout_sec))
    except OSError as exc:
        return failure_frame("SCRIPT_ERROR:" + type(exc).__name__,
                             "%s: %s" % (argv[0], exc))
    if proc.returncode != 0:
        return failure_frame("SCRIPT_EXIT_" + str(proc.returncode), proc.stderr[:500])
    try:
        return json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError as e:
        return failure_frame("INVALID_JSON", str(e) + " | " + proc.stdout[:200])

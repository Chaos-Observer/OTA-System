# -*- coding: utf-8 -*-
"""脚本集接口 - 框架与脚本的边界（设计说明 3 节）。

框架只生成调用上下文、接收结构化回传，不解析脚本内容、不提供运行环境。
脚本由运维独立维护（source=ops_maintained），不经版本档上传接口。
"""

import json
import os
import subprocess
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .models import Instance, Run, RuleTemplate, ScriptResult, VersionArchive
from .rules import validate_result


def build_context(run: Run, task_id: str, inst: Instance,
                  archive: Optional[VersionArchive],
                  manifest: Dict) -> Dict:
    """生成框架→脚本的调用上下文（设计说明 3.1 节）。"""
    return {
        "instance_id": inst.instance_id,
        "run_id": run.run_id,
        "task_id": task_id,
        "device_id": next((t.device_id for t in run.tasks if t.task_id == task_id), ""),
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
    return ScriptResult(
        task_id=raw["task_id"],
        status=raw["status"],
        current_version=raw.get("current_version", ""),
        self_accept_result=sa,
        error_code=raw.get("error_code", ""),
        log_ref=raw.get("log_ref", ""),
        timestamp=raw.get("timestamp", ""),
        nonce=raw.get("nonce", ""),
        stage=raw.get("stage", ""),
        progress=raw.get("progress", -1),
        verification_result=raw.get("verification_result", "hash:ok"),
    )


def invoke_script(script_dir: str, entrypoint: str, context: Dict,
                  timeout_sec: int = 60) -> Dict:
    """调用脚本集入口（示例实现：执行目录下同名可执行文件/脚本）。

    框架不解释脚本内容，只把上下文以 JSON 通过 stdin 传入，
    并期望 stdout 返回 JSON 结果。真实部署可替换为任何 RPC/消息机制。
    """
    path = os.path.join(script_dir, entrypoint)
    if not os.path.exists(path):
        # 脚本缺失是执行失败，不是 API 错误：返回合法失败帧，任务进 WAIT_CONFIRM
        return {
            "task_id": context.get("task_id", ""), "status": "FAILED",
            "current_version": "", "self_accept_result": {"passed": False},
            "error_code": "SCRIPT_NOT_FOUND", "log_ref": path,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "nonce": uuid.uuid4().hex,
        }
    proc = subprocess.run(
        [path],
        input=json.dumps(context, ensure_ascii=False),
        text=True,
        capture_output=True,
        timeout=timeout_sec,
    )
    def failure_frame(code, log=""):
        # 失败路径也必须满足回传契约，否则严格契约校验会抛异常、任务卡在 RUNNING
        return {
            "task_id": context.get("task_id", ""), "status": "FAILED",
            "current_version": "", "self_accept_result": {"passed": False},
            "error_code": code, "log_ref": log,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "nonce": uuid.uuid4().hex,
        }
    if proc.returncode != 0:
        return failure_frame("SCRIPT_EXIT_" + str(proc.returncode), proc.stderr[:500])
    try:
        return json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError as e:
        return failure_frame("INVALID_JSON", str(e) + " | " + proc.stdout[:200])

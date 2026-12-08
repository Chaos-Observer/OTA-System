# -*- coding: utf-8 -*-
"""执行器 - 闭合"调度决策 → 脚本调用 → 结果回传"链路。

框架只回答"谁可以启动"（dispatchable）；执行器负责按类型模板的七个入口
真正驱动脚本集，并把结果回传给框架。脚本内容仍由运维维护，框架不解析。
"""

import uuid
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from .models import (Instance, Run, RuleTemplate, ScriptResult, TaskState,
                     TypeTemplate, VersionArchive)
from .plugin import PluginRegistry
from .scripts import build_context, invoke_script, parse_result
from .engine import Framework, monotonic_ts

# 过程阶段入口：这些入口只产生进度帧，终态由 self_accept 决定
STAGE_ENTRIES = [
    ("fetch_artifacts", "fetch", 20),
    ("build_manifest", "verify", 40),
    ("apply_update", "apply", 80),
]
# 回退单不重新刷写升级流程，而是调用脚本集的 handle_rollback 入口。
# （审查发现：契约声明了 handle_rollback，但框架从未调用，回退单仍走 apply_update。）
ROLLBACK_STAGE_ENTRIES = [
    ("fetch_artifacts", "fetch", 20),
    ("build_manifest", "verify", 40),
    ("handle_rollback", "rollback", 80),
]
FINAL_ENTRY = "self_accept"


class ScriptRunner:
    """默认 runner：按脚本集协议调用磁盘上的入口（stdin JSON / stdout JSON）。"""

    def run(self, script_dir: str, entrypoint: str, context: Dict,
            timeout_sec: int) -> Dict:
        return invoke_script(script_dir, entrypoint, context, timeout_sec)


class CallableRunner:
    """可注入 runner：便于验证与模拟（无需真实脚本文件）。"""

    def __init__(self, fn: Callable[[str, Dict], Dict]):
        self.fn = fn

    def run(self, script_dir: str, entrypoint: str, context: Dict,
            timeout_sec: int) -> Dict:
        return self.fn(entrypoint, context)


class Executor:
    """单进程执行器。

    参数：
      fw             - 本级框架
      script_dir     - 默认脚本目录（实例 ScriptRef.script_dir 优先）
      runner         - 脚本调用实现，默认 ScriptRunner
      owner          - 执行器 ID（租约持有者）
      lease_ttl_sec  - 任务租约时长
      type_template  - 可选，用于从前置条件推导 allowed_models
      rules          - 可选元规则模板，用于回传契约校验
      plugins        - 可选插件注册表，按 type_id 路由设备协议适配
    """

    def __init__(self, fw: Framework, script_dir: str = "", runner=None,
                 owner: str = "executor-1", lease_ttl_sec: float = 60.0,
                 type_template: Optional[TypeTemplate] = None,
                 rules: Optional[RuleTemplate] = None,
                 plugins: Optional[PluginRegistry] = None):
        self.fw = fw
        self.script_dir = script_dir
        self.runner = runner or ScriptRunner()
        self.owner = owner
        self.lease_ttl_sec = lease_ttl_sec
        self.type_template = type_template
        self.rules = rules
        self.plugins = plugins
        self.executed: List[dict] = []

    @staticmethod
    def _failed_frame(task_id: str, code: str, raw: Dict, last_ts: str = "") -> Dict:
        """构造满足回传契约的失败帧（审查发现：兜底帧缺字段会抛异常卡住任务）。

        时间戳用 monotonic_ts：不早于任务已接受的时间戳，否则会被框架的
        "旧帧丢弃"规则拒收，任务卡在 RUNNING 直到超时。
        """
        raw = raw if isinstance(raw, dict) else {}
        return {
            "task_id": task_id, "status": "FAILED", "current_version": "",
            "self_accept_result": {"passed": False}, "error_code": code,
            "log_ref": raw.get("log_ref", ""),
            "timestamp": raw.get("timestamp") or monotonic_ts(last_ts),
            "nonce": raw.get("nonce") or uuid.uuid4().hex,
        }

    def _invoke(self, script_dir: str, entry: str, ctx: Dict,
                timeout: int, tid: str, last_ts: str = "") -> Dict:
        """调用脚本入口，任何异常都转成合法失败帧。

        审查发现：runner 抛异常（超时、脚本崩溃、返回非 dict）会从 execute_ready
        逸出，任务停在 PENDING/RUNNING 直到 tick 判超时。
        """
        try:
            raw = self.runner.run(script_dir, entry, dict(ctx), timeout)
        except Exception as exc:
            return self._failed_frame(tid, "SCRIPT_ERROR:" + type(exc).__name__,
                                      {"log_ref": ("%s: %s" % (entry, exc))[:300]},
                                      last_ts)
        if not isinstance(raw, dict):
            return self._failed_frame(tid, "INVALID_RESULT", {
                "log_ref": "%s 返回非对象: %s" % (entry, type(raw).__name__)}, last_ts)
        return raw

    def _latest_ts(self, run_id: str, tid: str) -> str:
        """任务最近一次被接受的时间戳：兜底帧必须不早于它，否则会被旧帧规则拒收。"""
        fresh = self.fw.get_run(run_id)
        t = next((x for x in fresh.tasks if x.task_id == tid), None) if fresh else None
        return t.last_ts if t else ""

    def _side_effect(self, script_dir: str, entry: str, ctx: Dict,
                     timeout: int) -> None:
        """清理类入口（handle_failure）：失败不影响框架状态。"""
        try:
            self.runner.run(script_dir, entry, dict(ctx), timeout)
        except Exception:
            pass

    def _safe_parse(self, raw: Dict, last_ts: str = "") -> ScriptResult:
        """解析失败也转成合法 FAILED 帧，不让异常逸出导致任务卡在 RUNNING。"""
        try:
            return parse_result(raw, self.rules)
        except (ValueError, KeyError, TypeError):
            raw = raw if isinstance(raw, dict) else {}
            return parse_result(self._failed_frame(
                raw.get("task_id", ""), "INVALID_RESULT", raw, last_ts))

    def execute_ready(self, run_id: Optional[str] = None) -> List[dict]:
        """执行当前可调度的任务；返回每台的处置结果。"""
        runs = [self.fw.get_run(run_id)] if run_id else self.fw.store.list_runs()
        out: List[dict] = []
        for run in runs:
            if run is None or run.closed:
                continue
            inst = self.fw.store.load_instance(run.instance_id)
            if inst is None:
                continue
            archive = self.fw.store.load_archive(
                inst.target_version_ptr.version_set, run.target_version)
            for tid in self.fw.dispatchable(run.run_id):
                if not self.fw.claim_task(run.run_id, tid, self.owner, self.lease_ttl_sec):
                    continue
                try:
                    rec = self._execute_one(run, inst, archive, tid)
                finally:
                    self.fw.release_task(run.run_id, tid, self.owner)
                self.executed.append(rec)
                out.append(rec)
        return out

    def _execute_one(self, run: Run, inst: Instance,
                     archive: Optional[VersionArchive], tid: str) -> dict:
        script_dir = inst.script_ref.script_dir or self.script_dir
        timeout = inst.strategy.timeout_sec
        manifest = {
            "target_version": run.target_version,
            "artifact_list": [a.get("name", "") for a in archive.artifact_list]
            if archive else [],
            "hash": run.target_hash,
            "device_scope": [t.device_id for t in run.tasks if t.task_id == tid],
        }
        ctx = build_context(run, tid, inst, archive, manifest)
        plugin = self.plugins.for_type(inst.type_id) if self.plugins else None

        # 0) 版本档缺失（可能被 GC 回收）：编排层直接判失败，不让脚本空跑
        if archive is None:
            self.fw.fail_task(run.run_id, tid, "ARCHIVE_NOT_FOUND",
                              log_ref="版本档未发布或已被回收: %s@%s" % (
                                  inst.target_version_ptr.version_set, run.target_version))
            return {"task_id": tid, "result": "FAILED", "error_code": "ARCHIVE_NOT_FOUND"}

        # 1) precheck：脚本读硬件型号并回传；插件可覆盖探测结果。
        #    重试任务的前置校验已通过，框架直接恢复为 RUNNING，不再重复探测。
        fresh = self.fw.get_run(run.run_id)
        cur = next((t for t in fresh.tasks if t.task_id == tid), None) if fresh else None
        last_ts = cur.last_ts if cur else ""
        resuming = bool(cur and cur.state == TaskState.RETRYING and cur.precheck_passed)
        if resuming:
            self.fw.precheck(run.run_id, tid, inst.device_type, [inst.device_type])
        else:
            pre = self._invoke(script_dir, "precheck", ctx, timeout, tid,
                               self._latest_ts(run.run_id, tid))
            if plugin:
                try:
                    probe = plugin.probe(dict(ctx))
                    if probe.get("hw_model"):
                        pre["hw_model"] = probe["hw_model"]
                except Exception:
                    pre.setdefault("hw_model", inst.device_type)
            if pre.get("status") == "FAILED":
                # precheck 入口自身失败：脚本没机会回传，编排层直接判失败
                self.fw.fail_task(run.run_id, tid,
                                  pre.get("error_code") or "PRECHECK_ERROR",
                                  log_ref=pre.get("log_ref", ""))
                self._side_effect(script_dir, "handle_failure", ctx, timeout)
                return {"task_id": tid, "result": "FAILED",
                        "error_code": pre.get("error_code") or "PRECHECK_ERROR"}
            hw = pre.get("hw_model", inst.device_type)
            allowed = ((archive.compatibility or {}).get("hardware_models", [])
                       if archive else [])
            if not allowed and self.type_template:
                allowed = (self.type_template.preconditions or {}).get("hardware_models", [])
            if not allowed:
                allowed = [inst.device_type]
            try:
                passed = self.fw.precheck(run.run_id, tid, hw, allowed)
            except ValueError as exc:
                self.fw.fail_task(run.run_id, tid, "PRECHECK_ERROR",
                                  log_ref=str(exc)[:300])
                return {"task_id": tid, "result": "FAILED", "error_code": "PRECHECK_ERROR"}
            if not passed:
                return {"task_id": tid, "result": "PRECHECK_REJECTED"}

        # 2) 过程阶段：强制标记为 RUNNING 进度帧，终态由 self_accept 决定。
        #    回退单走 handle_rollback，不重复升级流程。
        stages = ROLLBACK_STAGE_ENTRIES if run.kind == "rollback" else STAGE_ENTRIES
        for entry, stage, progress in stages:
            last_ts = self._latest_ts(run.run_id, tid)   # 每阶段刷新：前序帧已推进时间戳
            raw = self._invoke(script_dir, entry, ctx, timeout, tid, last_ts)
            if plugin:
                try:
                    raw = plugin.translate(entry, raw)
                except Exception:
                    raw = self._failed_frame(tid, "PLUGIN_ERROR", raw, last_ts)
            r = self._safe_parse(raw, last_ts)
            r.stage = stage
            r.progress = progress if r.progress < 0 else r.progress
            if r.status in ("FAILED", "RETRYING"):
                # RETRYING 必须原样交给框架：过程阶段若把它改写成 RUNNING 进度帧，
                # 重试语义就被吞掉了（审查发现）。
                self.fw.handle_result(run.run_id, r)
                if r.status == "FAILED":
                    self._side_effect(script_dir, "handle_failure", ctx, timeout)
                return {"task_id": tid, "result": r.status, "stage": stage,
                        "error_code": r.error_code}
            r.status = "RUNNING"
            self.fw.handle_result(run.run_id, r)

        # 3) 自验收：唯一的终态来源
        last_ts = self._latest_ts(run.run_id, tid)
        raw = self._invoke(script_dir, FINAL_ENTRY, ctx, timeout, tid, last_ts)
        if plugin:
            try:
                raw = plugin.translate(FINAL_ENTRY, raw)
            except Exception:
                raw = self._failed_frame(tid, "PLUGIN_ERROR", raw, last_ts)
        r = self._safe_parse(raw, last_ts)
        accepted, msg = self.fw.handle_result(run.run_id, r)
        # 框架可能因自验收不通过/版本不符而拒绝，即使脚本报 SUCCESS。
        # 这种情况也要通知脚本清理，否则业务侧不知道升级已失败。
        task = next((t for t in self.fw.get_run(run.run_id).tasks
                     if t.task_id == tid), None)
        final_state = task.state.value if task else ""
        if not accepted or final_state == "WAIT_CONFIRM":
            self._side_effect(script_dir, "handle_failure", ctx, timeout)
        return {"task_id": tid, "result": msg, "accepted": accepted,
                "status": r.status, "final_state": final_state}

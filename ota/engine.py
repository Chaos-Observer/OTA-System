# -*- coding: utf-8 -*-
"""框架内核 - 管理编排层的核心逻辑（设计说明第 2、3、6 节）。

职责：切换单生命周期、任务状态机、执行期锁定、幂等去重、有限重试、
人工确认回退、并发聚合、级联上报。不解析脚本内容、不碰设备内部。
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .auditor import AuditLog
from .models import (
    AuditEvent, DeviceTask, Instance, Rollout, Run, RunStatus,
    ScriptResult, TaskState, VersionArchive,
)
from .storage import Store


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Framework:
    """单进程框架内核。

    参数：
      level - 级联层级（1 = 顶层）。上级把下级当整体设备管理。
      store - 持久化
      audit - 审计日志
    """

    def __init__(self, level: int, store: Store, audit: AuditLog):
        self.level = level
        self.store = store
        self.audit = audit
        self.child_views: Dict[int, str] = {}  # 下级层级 -> 汇总状态
        self.view_status: str = "UNKNOWN"
        self.degraded_reports: int = 0
        self._upload_cursor: int = 0  # 审计上报游标

    # ---------------- 实例与版本档 ----------------
    def register_instance(self, inst: Instance) -> None:
        self.store.save_instance(inst)
        self._audit("instance_created", "operator",
                          {"instance_id": inst.instance_id, "device_type": inst.device_type})

    def publish_archive(self, arc: VersionArchive) -> None:
        self.store.save_archive(arc)
        self._audit("archive_published", "operator",
                          {"version_set": arc.version_set_id, "version": arc.version})

    # ---------------- 切换单生命周期 ----------------
    def create_run(self, instance_id: str, operator: str,
                   target_version: str, target_hash: str,
                   rollout: Optional[Rollout] = None) -> Run:
        """创建切换单并锁定实例配置。

        执行期锁定（审查 hawkBit 后采纳）：实例有在途切换单时禁止改配置。
        """
        inst = self.store.load_instance(instance_id)
        if inst is None:
            raise ValueError("实例不存在: " + instance_id)
        if inst.locked_by is not None:
            raise ValueError("实例配置已锁定，在途切换单: " + inst.locked_by)

        direction = "upgrade" if self._is_upgrade(inst.target_version_ptr.version,
                                                   target_version) else "downgrade"
        run = Run(
            run_id="RUN-" + datetime.now().strftime("%Y%m%d%H%M%S") + "-" + instance_id[-6:],
            instance_id=instance_id,
            operator=operator,
            direction=direction,
            from_version=inst.target_version_ptr.version,
            target_version=target_version,
            target_hash=target_hash,
            created_at=_now(),
            rollout=rollout or Rollout(mode=inst.strategy.default_rollout_mode,
                                       abort_threshold=self._default_threshold(inst)),
        )
        for i, device_id in enumerate(inst.device_selector.member_snapshot, 1):
            run.tasks.append(DeviceTask(
                task_id=run.run_id + "-T" + str(i),
                device_id=device_id,
                max_retry=inst.strategy.retry_count,
            ))
        self._refresh_summary(run)

        # 锁定实例
        inst.locked_by = run.run_id
        self.store.save_instance(inst)
        self.store.save_run(run)
        self._audit("run_created", operator, {
            "run_id": run.run_id, "instance_id": instance_id,
            "target_version": target_version, "direction": direction,
        })
        self._audit("instance_locked", "framework",
                          {"instance_id": instance_id, "run_id": run.run_id})
        return run

    @staticmethod
    def _is_upgrade(old: str, new: str) -> bool:
        def parse(v: str) -> tuple:
            try:
                return tuple(int(x) for x in v.split("."))
            except ValueError:
                return (0,)
        return parse(new) >= parse(old)

    @staticmethod
    def _default_threshold(inst: Instance) -> float:
        # 全清单执行默认阈值 1.0（即不因失败中止）；灰度时调用方显式给阈值
        return 1.0 if inst.strategy.default_rollout_mode == "all" else 0.9

    def get_run(self, run_id: str) -> Optional[Run]:
        return self.store.load_run(run_id)

    # ---------------- 脚本回传 ----------------
    def handle_result(self, run_id: str, result: ScriptResult) -> Tuple[bool, str]:
        """处理脚本回传。返回 (是否接受, 说明)。

        幂等：key = timestamp ~ nonce（~ 与持久化字段分隔隔离，见验证报告 3.1）。
        """
        run = self.store.load_run(run_id)
        if run is None:
            return False, "切换单不存在: " + run_id
        task = next((t for t in run.tasks if t.task_id == result.task_id), None)
        if task is None:
            return False, "任务不存在: " + result.task_id

        key = result.timestamp + "~" + result.nonce
        if key == task.last_nonce:
            self._audit("duplicate_dropped", "framework",
                              {"task_id": result.task_id, "key": key})
            return False, "幂等丢弃"

        task.last_nonce = key
        # precheck 未通过的任务不允许进入安装
        if not task.precheck_passed:
            self._audit("result_rejected_no_precheck", "framework",
                              {"task_id": result.task_id})
            self.store.save_run(run)
            return False, "precheck 未通过"

        if result.status == "SUCCESS" and result.self_accept_result and \
                result.self_accept_result.get("passed"):
            task.state = TaskState.SUCCESS
            task.current_version = result.current_version
            task.self_accept_result = result.self_accept_result
            task.log_ref = result.log_ref
            self._audit("task_success", "script", {
                "task_id": task.task_id, "version": result.current_version,
                "verification": result.verification_result,
            })
        elif result.status == "RETRYING":
            task.attempts += 1
            if task.attempts <= task.max_retry:
                task.state = TaskState.RETRYING
                self._audit("task_retry", "script",
                                  {"task_id": task.task_id, "attempt": task.attempts})
            else:
                task.state = TaskState.FAILED
                self._to_wait_confirm(run, task, "retry_exhausted")
        elif result.status == "FAILED":
            task.state = TaskState.FAILED
            task.error_code = result.error_code
            self._to_wait_confirm(run, task, result.error_code)
        else:
            self.store.save_run(run)
            return False, "未知状态: " + result.status

        if result.stage or result.progress >= 0:
            self._audit("progress_reported", "script", {
                "task_id": task.task_id, "stage": result.stage, "progress": result.progress,
            })

        self._refresh_run(run)
        self._refresh_summary(run)  # 每次状态变更后同步汇总（集成验证发现的缺口）
        self.store.save_run(run)
        return True, "已接受"

    def _to_wait_confirm(self, run: Run, task: DeviceTask, reason: str) -> None:
        task.state = TaskState.WAIT_CONFIRM
        self._audit("wait_confirm", "framework", {
            "run_id": run.run_id, "task_id": task.task_id, "reason": reason,
        })
        self._audit("alert_raised", "framework", {
            "run_id": run.run_id, "task_id": task.task_id, "channel": "external_im",
        })

    def _refresh_run(self, run: Run) -> None:
        """全部成功才 SUCCESS；出现失败/待确认即 DEGRADED。

        集成验证发现的缺口：原先要求"无在途任务"才降级，但全清单执行下
        某台失败进入 WAIT_CONFIRM、其余仍 PENDING 时整单卡在 RUNNING，
        导致人工确认回退被拒（回退只允许 DEGRADED/ABORTED）。
        """
        states = [t.state for t in run.tasks]
        if all(s == TaskState.SUCCESS for s in states):
            run.status = RunStatus.SUCCESS
            self._audit("run_success", "framework", {"run_id": run.run_id})
            self._unlock_instance(run)
        elif any(s in (TaskState.FAILED, TaskState.WAIT_CONFIRM) for s in states):
            run.status = RunStatus.DEGRADED
            self._audit("run_degraded", "framework",
                        {"run_id": run.run_id, "reason": "task_failed"})
            self._unlock_instance(run)

    def _unlock_instance(self, run: Run) -> None:
        inst = self.store.load_instance(run.instance_id)
        if inst and inst.locked_by == run.run_id:
            inst.locked_by = None
            self.store.save_instance(inst)
            self._audit("instance_unlocked", "framework",
                              {"instance_id": inst.instance_id, "run_id": run.run_id})

    def _refresh_summary(self, run: Run) -> None:
        run.summary = {
            "total": len(run.tasks),
            "success": sum(1 for t in run.tasks if t.state == TaskState.SUCCESS),
            "failed": sum(1 for t in run.tasks if t.state == TaskState.FAILED),
            "retrying": sum(1 for t in run.tasks if t.state == TaskState.RETRYING),
            "wait_confirm": sum(1 for t in run.tasks if t.state == TaskState.WAIT_CONFIRM),
        }

    # ---------------- precheck ----------------
    def precheck(self, run_id: str, task_id: str, hw_model: str,
                 allowed_models: List[str]) -> bool:
        """安装前校验硬件型号，不匹配拒绝且任务不启动。"""
        run = self.store.load_run(run_id)
        if run is None:
            return False
        task = next((t for t in run.tasks if t.task_id == task_id), None)
        if task is None:
            return False
        passed = hw_model in allowed_models
        task.precheck_passed = passed
        if passed:
            if task.state == TaskState.PENDING:
                task.state = TaskState.RUNNING
            self._audit("precheck_passed", "script",
                              {"task_id": task_id, "hw": hw_model})
        else:
            self._audit("precheck_rejected", "script", {
                "task_id": task_id, "hw": hw_model, "allowed": allowed_models,
            })
        self.store.save_run(run)
        return passed

    # ---------------- 人工确认回退 ----------------
    def confirm_rollback(self, run_id: str, operator: str) -> Optional[Run]:
        """人工确认后发起回退切换单（切回 from_version）。"""
        run = self.store.load_run(run_id)
        if run is None:
            return None
        if run.status not in (RunStatus.DEGRADED, RunStatus.ABORTED):
            raise ValueError("仅在 DEGRADED/ABORTED 状态可回退: " + run.status.value)
        new_run = self.create_run(
            instance_id=run.instance_id,
            operator=operator,
            target_version=run.from_version,
            target_hash="",  # 回退档由调用方按版本解析
        )
        new_run.direction = "downgrade"
        self.store.save_run(new_run)
        self._audit("rollback_confirmed", operator, {
            "from_run": run_id, "to_run": new_run.run_id,
            "target_version": run.from_version,
        })
        return new_run

    # ---------------- 并发聚合（灰度） ----------------
    def evaluate_batch(self, run_id: str, batch_task_ids: List[str]) -> bool:
        """评估一批任务的失败率，超阈值则中止切换单。返回是否继续。"""
        run = self.store.load_run(run_id)
        if run is None:
            return False
        batch = [t for t in run.tasks if t.task_id in batch_task_ids]
        if not batch:
            return True
        failures = sum(1 for t in batch
                       if t.state in (TaskState.FAILED, TaskState.WAIT_CONFIRM))
        rate = failures / len(batch)
        self._audit("batch_evaluated", "framework", {
            "run_id": run_id, "size": len(batch), "fail": failures,
            "rate": round(rate, 3), "threshold": run.rollout.abort_threshold,
        })
        if rate > run.rollout.abort_threshold:
            run.status = RunStatus.ABORTED
            self._audit("run_aborted", "framework", {"run_id": run_id})
            self._unlock_instance(run)
            self.store.save_run(run)
            return False
        self.store.save_run(run)
        return True

    # ---------------- 级联上报 ----------------
    def report_up(self, upper: "Framework", aggregate: Optional[str] = None) -> None:
        """向上一级上报本级汇总状态视图。

        实测（验证报告 7.1）：不携带 run_id，中间层不重新计算，
        由调用方显式给出汇总状态（最底层从切换单算，中间层转发）。
        """
        if aggregate is None:
            aggregate = self.view_status
        upper.child_views[self.level] = aggregate
        upper.append_audit("child_status_reported", "framework", {
            "from_level": self.level, "status": aggregate,
        }, origin_level=self.level)
        if aggregate in ("DEGRADED", "ABORTED"):
            upper.degraded_reports += 1
        bad = any(v in ("DEGRADED", "ABORTED") for v in upper.child_views.values())
        upper.view_status = "DEGRADED" if bad else "SUCCESS"

    def sync_view_from_run(self, run_id: str) -> str:
        """最底层：从切换单状态计算本级视图。"""
        run = self.store.load_run(run_id)
        if run is None:
            self.view_status = "UNKNOWN"
        else:
            self.view_status = run.status.value
        return self.view_status

    def _audit(self, event_type: str, actor: str,
               detail: Dict, origin_level: int = 1) -> AuditEvent:
        """内部审计入口：事件细节统一放 payload（集成验证发现的缺口）。

        原先调用点把 dict 作为位置参数传给 AuditLog.append 的 target，
        导致 payload 全为空、审计丢失关键证据。
        """
        return self.audit.append(event_type, actor, payload=detail,
                                 timestamp=_now(), origin_level=origin_level)

    def append_audit(self, event_type: str, actor: str,
                     payload: Dict, origin_level: int = 1) -> AuditEvent:
        """级联上报用：语义同 _audit。"""
        return self._audit(event_type, actor, payload, origin_level)

# -*- coding: utf-8 -*-
"""框架内核 - 管理编排层的核心逻辑（设计说明第 2、3、6、9 节）。

职责：切换单生命周期、任务状态机、执行期锁定、幂等去重、有限重试、
超时、灰度波次、人工确认回退、级联上报。不解析脚本内容、不碰设备内部。

v1.1 语义（设计说明第 9 节，缺口编号 G1-G12）：
- 切换单"状态"与"关闭"分离：status 是当前视图（可在途 DEGRADED），
  closed 表示全部任务进入终态；只有关闭才解锁实例、才允许回退（G2）。
- precheck 拒绝 -> REJECTED 终态（G1）；终态任务不再接受回传（G3）。
- 回传时间戳单调：早于已接受时间戳的旧帧拒收（G3）。
- 建单校验：版本档必须存在且哈希一致、降级受 allow_downgrade 约束、
  设备不得同时属于两张未关闭切换单（G4/G6）。
- 成功关闭后推进实例目标版本指针（G5）。
- 级联视图按子节点 ID 区分，同层多台互不覆盖（G7）。
- 锁定期间禁止重新注册实例（G9）。
- 自验收失败或版本不符视为失败（G10/G11）。
- tick() 按 strategy.timeout_sec 判超时（G12）。
"""

import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from .auditor import AuditLog, batch_digest
from .errors import classify
from .semver import parse_ver as _parse_ver
from .notifier import AuditNotifier, Notifier
from .version_set import VersionSetService
from .models import (
    AuditEvent, DeviceTask, Instance, Rollout, Run, RunStatus,
    ScriptResult, TaskState, VersionArchive,
)
from .storage import Store


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _ts_key(ts: str):
    """把 ISO8601 时间戳转成可比较的 aware datetime；无法解析返回 None。

    审查发现：回传时间戳原先按字符串比较，"...Z"（UTC）与 "...+08:00"
    字典序不等于时间序，跨时区会误判旧帧。
    """
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:      # 无偏移按 UTC 处理，避免 naive/aware 不可比
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def monotonic_ts(last_ts: str = "") -> str:
    """生成不早于已接受时间戳的当前时间。

    框架兜底失败帧（脚本崩溃/超时/解析失败）必须用这个时间戳：若脚本时钟超前，
    按本机时钟生成的帧会被"旧帧丢弃"规则拒收，任务会一直卡到超时（审查发现）。
    """
    now = datetime.now(timezone.utc).astimezone()
    prev = _ts_key(last_ts)
    if prev is not None and now <= prev:
        now = prev + timedelta(seconds=1)
    return now.isoformat(timespec="milliseconds")


def _ts_older(new: str, last: str) -> bool:
    """new 是否早于 last；任一方无法解析时退化为字符串比较。"""
    a, b = _ts_key(new), _ts_key(last)
    if a is not None and b is not None:
        return a < b
    return new < last


class Framework:
    """单进程框架内核。

    参数：
      level   - 级联层级（1 = 顶层）
      store   - 持久化
      audit   - 审计日志
      node_id - 本节点 ID（级联上报时区分同层多个子节点），缺省 "L<level>"
      clock   - 框架时钟（epoch 秒），可注入以便验证超时
      stale_after - 子节点视图过期阈值（秒），0 = 关闭过期判定（默认）
    """

    def __init__(self, level: int, store: Store, audit: AuditLog,
                 node_id: str = "", clock: Callable[[], float] = time.time,
                 stale_after: float = 0.0,
                 notifier: Optional[Notifier] = None):
        self.level = level
        self.store = store
        self.audit = audit
        self.node_id = node_id or ("L%d" % level)
        self.clock = clock
        self.child_views: Dict[str, str] = {}  # 子节点 ID -> 汇总状态
        self.view_status: str = "UNKNOWN"
        self.degraded_reports: int = 0
        self.stale_after: float = stale_after  # v1.2：子节点心跳过期阈值
        self.versions = VersionSetService(store)   # v1.3：版本集六项能力
        self.notifier = notifier or AuditNotifier()
        self._pending_notifications: List[Dict] = []   # 事务提交后再发送

    def close(self) -> None:
        """释放框架占用的资源（幂等）。

        Windows 上必须先关 SQLite 连接才能删临时目录；审计仲裁库同样如此
        （v2.9.3 起仲裁连接复用，不再每次事务后关闭）。测试与进程收尾统一
        调这个方法，避免只关 store 漏掉 audit。
        """
        for obj in (self.audit, self.store):
            closer = getattr(obj, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass

    # ---------------- 事务与通知 ----------------
    @contextmanager
    def _atomic(self) -> Iterator[None]:
        """写路径统一入口：BEGIN IMMEDIATE 事务，提交后再发通知。

        审查发现两类缺陷：
        1. 只有 handle_result 在事务里，create_run / precheck / abort / tick /
           approve 等读-改-写裸奔，多进程下设备互斥与实例锁可被绕过。
        2. 通知在事务内发送，Webhook 阻塞或抛异常会连带回滚已落库的状态。
        """
        with self.store.transaction():
            yield
        if self._pending_notifications:
            pending, self._pending_notifications = self._pending_notifications, []
            for ev in pending:
                try:
                    self.notifier.notify(ev)
                except Exception as exc:   # 通知失败不回滚已提交状态
                    self._audit("notify_failed", "framework",
                                {"event": ev.get("event_type", ""), "error": str(exc)})

    def _notify(self, event: Dict) -> None:
        self._pending_notifications.append(event)

    # ---------------- 实例与版本档 ----------------
    def register_instance(self, inst: Instance) -> None:
        """注册/更新实例配置。锁定期间拒绝（G9：执行期锁定不可被重新注册绕过）。"""
        with self._atomic():
            self._register_instance_in_tx(inst)

    def _register_instance_in_tx(self, inst: Instance) -> None:
        old = self.store.load_instance(inst.instance_id)
        if old is not None and old.locked_by is not None:
            self._audit("instance_update_rejected", "operator", {
                "instance_id": inst.instance_id, "locked_by": old.locked_by})
            raise ValueError("实例配置已锁定，在途切换单: " + old.locked_by)
        if old is not None:
            # 目标版本指针只能由切换单推进，不能由配置文件覆盖
            inst.target_version_ptr = old.target_version_ptr
        inst.locked_by = None
        self.store.save_instance(inst)
        self._audit("instance_registered" if old else "instance_created", "operator",
                    {"instance_id": inst.instance_id, "device_type": inst.device_type,
                     "members": len(inst.device_selector.member_snapshot)})

    def publish_archive(self, arc: VersionArchive) -> None:
        """发布版本档。已存在同版本且内容哈希不同则拒绝（不可变）。"""
        with self._atomic():
            self._publish_archive_in_tx(arc)

    def _publish_archive_in_tx(self, arc: VersionArchive) -> None:
        old = self.store.load_archive(arc.version_set_id, arc.version)
        if old is not None:
            if old.manifest_hash != arc.manifest_hash:
                raise ValueError("版本档不可变，同版本哈希不同: %s %s" %
                                 (arc.version_set_id, arc.version))
            return  # 幂等重复发布
        self.store.save_archive(arc)
        self._audit("archive_published", "operator",
                    {"version_set": arc.version_set_id, "version": arc.version,
                     "manifest_hash": arc.manifest_hash})

    # ---------------- 切换单生命周期 ----------------
    def create_run(self, instance_id: str, operator: str,
                   target_version: str, target_hash: str = "",
                   rollout: Optional[Rollout] = None,
                   kind: str = "switch", rollback_of: str = "") -> Run:
        """创建切换单并锁定实例配置。

        建单前置校验（v1.1）：
          1. 实例存在且未锁定
          2. 目标版本档已发布；target_hash 为空则取版本档 manifest_hash，
             非空则必须一致（G6）
          3. 降级须 strategy.allow_downgrade，回退单（kind=rollback）豁免（G6）
          4. 成员设备不得属于其他未关闭切换单（G4：设备级互斥）

        整个"校验 → 锁定 → 落库"在一个写事务内完成：并发建单时，
        后到者会在 BEGIN IMMEDIATE 之后看到已锁定的实例并被拒绝。
        """
        with self._atomic():
            return self._create_run_in_tx(instance_id, operator, target_version,
                                           target_hash, rollout, kind, rollback_of)

    def _create_run_in_tx(self, instance_id: str, operator: str,
                          target_version: str, target_hash: str = "",
                          rollout: Optional[Rollout] = None,
                          kind: str = "switch", rollback_of: str = "",
                          from_version_override: str = "") -> Run:
        inst = self.store.load_instance(instance_id)
        if inst is None:
            raise ValueError("实例不存在: " + instance_id)
        if inst.locked_by is not None:
            raise ValueError("实例配置已锁定，在途切换单: " + inst.locked_by)

        arc = self.store.load_archive(inst.target_version_ptr.version_set, target_version)
        if arc is None:
            raise ValueError("目标版本档未发布: %s %s" %
                             (inst.target_version_ptr.version_set, target_version))
        if not target_hash:
            target_hash = arc.manifest_hash
        elif target_hash != arc.manifest_hash:
            raise ValueError("目标哈希与版本档不一致: %s vs %s" %
                             (target_hash, arc.manifest_hash))

        from_version = from_version_override or inst.target_version_ptr.version
        # v1.3：版本集策略校验（兼容性矩阵 / 依赖基线 / 安全版本号）
        problems = self.versions.check_compatibility(arc, inst)
        problems += self.versions.check_dependencies(arc)
        if kind != "rollback":   # 人工确认的回退单豁免安全版本号门禁
            problems += self.versions.check_security_version(arc, from_version)
        if problems:
            raise ValueError("; ".join(problems))
        upgrade = _parse_ver(target_version) >= _parse_ver(from_version)
        direction = "upgrade" if upgrade else "downgrade"
        if not upgrade and kind != "rollback" and not inst.strategy.allow_downgrade:
            raise ValueError("策略禁止降级: %s -> %s（allow_downgrade=false，回退请走 rollback）"
                             % (from_version, target_version))

        members = list(inst.device_selector.member_snapshot)
        excluded = set(inst.device_selector.exclude_device_ids)
        members = [d for d in members if d not in excluded]
        if not members:
            raise ValueError("实例设备清单为空，拒绝建单: " + instance_id)
        busy = self._busy_devices()
        clash = [d for d in members if d in busy]
        if clash:
            raise ValueError("设备已属于未关闭切换单: " +
                             ", ".join("%s@%s" % (d, busy[d]) for d in clash))

        seq = len(self.store.list_runs()) + 1
        run = Run(
            run_id="RUN-%s-%04d" % (datetime.now().strftime("%Y%m%d%H%M%S"), seq),
            instance_id=instance_id,
            operator=operator,
            direction=direction,
            from_version=from_version,
            target_version=target_version,
            target_hash=target_hash,
            created_at=_now(),
            rollout=rollout or Rollout(mode=inst.strategy.default_rollout_mode),
            kind=kind,
            rollback_of=rollback_of,
            approval_state="PENDING" if inst.strategy.require_approval else "APPROVED",
            approval_level=inst.strategy.approval_level,
        )
        now = self.clock()
        for i, device_id in enumerate(members, 1):
            run.tasks.append(DeviceTask(
                task_id=run.run_id + "-T" + str(i),
                device_id=device_id,
                max_retry=inst.strategy.retry_count,
                updated_at=now,
            ))
        self._refresh_summary(run)

        inst.locked_by = run.run_id
        self.store.save_instance(inst)
        self.store.save_run(run)
        self._audit("run_created", operator, {
            "run_id": run.run_id, "instance_id": instance_id, "kind": kind,
            "from_version": from_version, "target_version": target_version,
            "target_hash": target_hash, "direction": direction,
            "devices": len(run.tasks), "rollout": run.rollout.mode,
        })
        self._audit("instance_locked", "framework",
                    {"instance_id": instance_id, "run_id": run.run_id})
        return run

    def _busy_devices(self) -> Dict[str, str]:
        """未关闭切换单中尚未终态的设备 -> run_id。"""
        busy: Dict[str, str] = {}
        for r in self.store.list_runs():
            if r.closed:
                continue
            for t in r.tasks:
                if t.state not in TaskState.terminal():
                    busy[t.device_id] = r.run_id
        return busy

    def get_run(self, run_id: str) -> Optional[Run]:
        return self.store.load_run(run_id)

    # ---------------- 灰度波次与调度 ----------------
    @staticmethod
    def _chunks(items: List[int], size: int) -> List[List[int]]:
        if size <= 0:
            return [items] if items else []
        return [items[i:i + size] for i in range(0, len(items), size)]

    def waves(self, run: Run) -> List[List[str]]:
        """按 rollout 把任务划分为波次（task_id 列表）。

        all    : 一波全部
        canary : 先 canary_count 台，其余按 batch_size 分波（0 = 其余一波）
        staged : 按 batch_size 分波
        """
        idx = list(range(len(run.tasks)))
        ro = run.rollout
        if ro.mode == "canary":
            c = max(1, ro.canary_count)
            groups = [idx[:c]] + self._chunks(idx[c:], ro.batch_size)
        elif ro.mode == "staged":
            groups = self._chunks(idx, ro.batch_size)
        else:
            groups = [idx] if idx else []
        return [[run.tasks[i].task_id for i in g] for g in groups if g]

    def current_wave(self, run: Run) -> List[str]:
        ws = self.waves(run)
        return ws[run.waves_done] if run.waves_done < len(ws) else []

    def dispatchable(self, run_id: str) -> List[str]:
        """当前允许启动（可执行 precheck）的任务：本波次内 PENDING，且受并发上限约束。"""
        run = self.store.load_run(run_id)
        if run is None or run.closed or run.status == RunStatus.ABORTED:
            return []
        if run.approval_state != "APPROVED":  # v1.3：审批门禁
            return []
        inst = self.store.load_instance(run.instance_id)
        limit = inst.strategy.concurrency if inst else 0
        wave = set(self.current_wave(run))
        in_wave = [t for t in run.tasks if t.task_id in wave]
        # 重试任务继续占用自己的槽位，优先恢复；其余预算才给新的 PENDING 任务。
        # （审查发现：RETRYING 永不被调度，retry_count 在生产执行器路径下失效。）
        retry = [t.task_id for t in in_wave if t.state == TaskState.RETRYING]
        pending = [t.task_id for t in in_wave if t.state == TaskState.PENDING]
        if limit > 0:
            occupied = sum(1 for t in run.tasks if t.state == TaskState.RUNNING) + len(retry)
            pending = pending[:max(0, limit - occupied)]
        return retry + pending

    # ---------------- precheck ----------------
    def precheck(self, run_id: str, task_id: str, hw_model: str,
                 allowed_models: List[str]) -> bool:
        """安装前校验硬件型号。

        通过 -> RUNNING（占用并发槽位）；不匹配 -> REJECTED 终态（G1）。
        任务不在当前波次或并发已满时抛 ValueError（调度问题，不是设备问题）。
        """
        with self._atomic():
            return self._precheck_in_tx(run_id, task_id, hw_model, allowed_models)

    def _precheck_in_tx(self, run_id: str, task_id: str, hw_model: str,
                        allowed_models: List[str]) -> bool:
        run = self.store.load_run(run_id)
        if run is None:
            raise ValueError("切换单不存在: " + run_id)
        task = self._task(run, task_id)
        if task.state not in (TaskState.PENDING, TaskState.RETRYING):
            raise ValueError("任务不在 PENDING/RETRYING: %s %s" % (task_id, task.state.value))
        if task_id not in self.dispatchable(run_id):
            raise ValueError("任务未到调度时机（波次/并发上限）: " + task_id)
        if task.state == TaskState.RETRYING and task.precheck_passed:
            # 重试恢复：前置校验已通过，不重复探测，直接回到 RUNNING
            task.state = TaskState.RUNNING
            task.updated_at = self.clock()
            self._audit("retry_resumed", "framework",
                        {"task_id": task_id, "attempt": task.attempts})
            self._after_change(run)
            return True
        passed = hw_model in allowed_models
        task.precheck_passed = passed
        task.updated_at = self.clock()
        if passed:
            task.state = TaskState.RUNNING
            self._audit("precheck_passed", "script", {"task_id": task_id, "hw": hw_model})
        else:
            task.state = TaskState.REJECTED
            task.error_code = "PRECHECK_REJECTED"
            self._audit("precheck_rejected", "script", {
                "task_id": task_id, "hw": hw_model, "allowed": allowed_models})
        self._after_change(run)
        return passed

    def _task(self, run: Run, task_id: str) -> DeviceTask:
        task = next((t for t in run.tasks if t.task_id == task_id), None)
        if task is None:
            raise ValueError("任务不存在: " + task_id)
        return task

    # ---------------- 脚本回传 ----------------
    def handle_result(self, run_id: str, result: ScriptResult) -> Tuple[bool, str]:
        """处理脚本回传。返回 (是否接受, 说明)。

        拒收规则（按顺序）：
          1. 切换单/任务不存在
          2. 任务已终态（G3：终态不可被迟到帧改写）
          3. 幂等键重复（timestamp ~ nonce，~ 与持久化分隔隔离）
          4. 时间戳早于已接受的最新时间戳（G3：旧帧）
          5. precheck 未通过
        判定规则：
          RUNNING  过程帧：只更新阶段/进度/心跳
          SUCCESS  自验收通过且 current_version == 目标版本 才算成功，
                   否则按失败处理（G10/G11）
          RETRYING 有限重试，超限转 WAIT_CONFIRM
          FAILED   转 WAIT_CONFIRM
        """
        with self._atomic():
            return self._handle_result_in_tx(run_id, result)

    def _handle_result_in_tx(self, run_id: str, result: ScriptResult) -> Tuple[bool, str]:
        run = self.store.load_run(run_id)
        if run is None:
            return False, "切换单不存在: " + run_id
        task = next((t for t in run.tasks if t.task_id == result.task_id), None)
        if task is None:
            return False, "任务不存在: " + result.task_id

        if task.state in TaskState.terminal():
            self._audit("late_result_dropped", "framework", {
                "task_id": task.task_id, "state": task.state.value,
                "status": result.status, "timestamp": result.timestamp})
            return False, "任务已终态，丢弃: " + task.state.value

        key = result.timestamp + "~" + result.nonce
        if key == task.last_nonce:
            self._audit("duplicate_dropped", "framework",
                        {"task_id": result.task_id, "key": key})
            return False, "幂等丢弃"
        if result.timestamp and task.last_ts and _ts_older(result.timestamp, task.last_ts):
            # 旧帧一律拒收（含 FAILED）：乱序迟到的失败帧会把已恢复的任务误判失败。
            # 框架自己生成的兜底帧不会撞上这条规则，因为它们用 monotonic_ts()
            # 保证时间戳不早于任务已接受的时间戳。
            self._audit("stale_result_dropped", "framework", {
                "task_id": task.task_id, "timestamp": result.timestamp,
                "last_ts": task.last_ts})
            return False, "旧帧丢弃"
        if not task.precheck_passed:
            self._audit("result_rejected_no_precheck", "framework",
                        {"task_id": result.task_id})
            return False, "precheck 未通过"
        if result.status not in ("RUNNING", "SUCCESS", "RETRYING", "FAILED"):
            return False, "未知状态: " + result.status

        task.last_nonce = key
        if result.timestamp:
            task.last_ts = result.timestamp
        task.updated_at = self.clock()
        if result.stage:
            task.stage = result.stage
        if result.progress >= 0:
            task.progress = result.progress
        if result.log_ref:
            task.log_ref = result.log_ref
        if result.stage or result.progress >= 0:
            self._audit("progress_reported", "script", {
                "task_id": task.task_id, "stage": result.stage, "progress": result.progress})

        if result.status == "RUNNING":
            if task.state == TaskState.RETRYING:
                task.state = TaskState.RUNNING
        elif result.status == "SUCCESS":
            accepted = bool(result.self_accept_result and
                            result.self_accept_result.get("passed"))
            if not accepted:
                self._fail(run, task, "SELF_ACCEPT_FAILED", result.current_version)
            elif result.current_version != run.target_version:
                self._fail(run, task, "VERSION_MISMATCH", result.current_version)
            else:
                task.state = TaskState.SUCCESS
                task.current_version = result.current_version
                task.self_accept_result = result.self_accept_result
                self._audit("task_success", "script", {
                    "task_id": task.task_id, "version": result.current_version,
                    "verification": result.verification_result})
        elif result.status == "RETRYING":
            self._retry_or_fail(run, task, result.error_code or "RETRY")
        else:  # FAILED
            self._fail(run, task, result.error_code or "FAILED", result.current_version)

        self._after_change(run)
        return True, "已接受"

    def _fail(self, run: Run, task: DeviceTask, code: str, version: str = "") -> None:
        task.state = TaskState.FAILED
        task.error_code = code
        if version:
            task.current_version = version
        self._audit("task_failed", "framework", {"task_id": task.task_id, "error_code": code})
        self._to_wait_confirm(run, task, code)

    def _retry_or_fail(self, run: Run, task: DeviceTask, code: str) -> None:
        task.attempts += 1
        if task.attempts <= task.max_retry:
            task.state = TaskState.RETRYING
            task.error_code = code
            self._audit("task_retry", "framework", {
                "task_id": task.task_id, "attempt": task.attempts, "reason": code})
        else:
            self._fail(run, task, "RETRY_EXHAUSTED:" + code)

    def _to_wait_confirm(self, run: Run, task: DeviceTask, reason: str) -> None:
        task.state = TaskState.WAIT_CONFIRM
        self._audit("wait_confirm", "framework", {
            "run_id": run.run_id, "task_id": task.task_id, "reason": reason})
        self._audit("alert_raised", "framework", {
            "run_id": run.run_id, "task_id": task.task_id, "channel": "external_im",
            "error_code": reason})
        self._notify({"event_type": "wait_confirm", "run_id": run.run_id,
                      "task_id": task.task_id, "reason": reason,
                      "severity": classify(reason).severity})

    def fail_task(self, run_id: str, task_id: str, code: str,
                  log_ref: str = "", operator: str = "framework") -> bool:
        """编排层直接判任务失败（脚本无法回传时使用）。

        与 handle_result 的区别：不要求 precheck 已通过。用于脚本本身崩溃、
        超时或版本档缺失等"脚本没机会回传"的场景，避免任务卡在 PENDING/RUNNING
        直到 tick 超时（审查发现）。
        """
        with self._atomic():
            run = self.store.load_run(run_id)
            if run is None:
                return False
            task = next((t for t in run.tasks if t.task_id == task_id), None)
            if task is None or task.state in TaskState.terminal():
                return False
            if log_ref:
                task.log_ref = log_ref
            task.updated_at = self.clock()
            self._fail(run, task, code, task.current_version)
            self._after_change(run)
            return True

    # ---------------- 超时 ----------------
    def tick(self) -> List[str]:
        """超时扫描（G12）：在途任务超过 strategy.timeout_sec 无回传即按超时处理。

        超时等同一次 RETRYING；重试用尽转 WAIT_CONFIRM。返回超时的 task_id。
        由守护循环或 CLI 定期调用，框架时钟可注入。
        """
        hit: List[str] = []
        now = self.clock()
        # 逐单事务：既保证"读-改-写"原子，又不长时间持有全局写锁。
        for run_id in [r.run_id for r in self.store.list_runs() if not r.closed]:
            with self._atomic():
                run = self.store.load_run(run_id)
                if run is None or run.closed:
                    continue
                inst = self.store.load_instance(run.instance_id)
                limit = inst.strategy.timeout_sec if inst else 60
                changed = False
                for t in run.tasks:
                    if t.state in TaskState.active() and now - t.updated_at > limit:
                        self._audit("task_timeout", "framework", {
                            "task_id": t.task_id, "idle_sec": round(now - t.updated_at, 1),
                            "timeout_sec": limit})
                        t.updated_at = now
                        self._retry_or_fail(run, t, "TIMEOUT")
                        hit.append(t.task_id)
                        changed = True
                if changed:
                    self._after_change(run)
        return hit

    # ---------------- 状态推进：波次评估 / 视图 / 关闭 ----------------
    def _after_change(self, run: Run) -> None:
        """任何任务状态变化后统一推进：波次评估 -> 视图状态 -> 关闭 -> 落库。"""
        self._evaluate_waves(run)
        self._refresh_status(run)
        self._close_if_done(run)
        self._refresh_summary(run)
        self.store.save_run(run)
        # 必须在 save_run 之后：自动回退要建新单，而建单会做设备互斥检查。
        # 若在关闭状态落库之前调用，新单会撞上"D2 仍属于未关闭单"——即
        # 被退的那张单自己。实测撞过这个坑。
        self._maybe_auto_rollback(run)

    def _evaluate_waves(self, run: Run) -> None:
        """当前波次全部终态时评估失败率；超阈值中止，未启动任务转 CANCELLED。

        失败 = WAIT_CONFIRM（REJECTED 是设备不适用，不计入失败率，但计入整单非成功）。
        """
        if run.status == RunStatus.ABORTED:
            return
        ws = self.waves(run)
        by_id = {t.task_id: t for t in run.tasks}
        while run.waves_done < len(ws):
            wave = [by_id[i] for i in ws[run.waves_done]]
            if any(t.state not in TaskState.terminal() for t in wave):
                return
            fails = sum(1 for t in wave if t.state == TaskState.WAIT_CONFIRM)
            rate = fails / len(wave)
            last = run.waves_done == len(ws) - 1
            self._audit("wave_evaluated", "framework", {
                "run_id": run.run_id, "wave": run.waves_done + 1, "size": len(wave),
                "fail": fails, "rate": round(rate, 3),
                "threshold": run.rollout.abort_threshold})
            run.waves_done += 1
            if not last and rate > run.rollout.abort_threshold:
                self._abort(run, "wave_threshold_exceeded")
                return

    def _abort(self, run: Run, reason: str) -> None:
        cancelled = 0
        for t in run.tasks:
            if t.state == TaskState.PENDING:
                t.state = TaskState.CANCELLED
                cancelled += 1
        run.status = RunStatus.ABORTED
        self._audit("run_aborted", "framework", {
            "run_id": run.run_id, "reason": reason, "cancelled": cancelled})
        self._notify({"event_type": "run_aborted", "run_id": run.run_id,
                      "reason": reason, "cancelled": cancelled})

    def abort_run(self, run_id: str, operator: str) -> Run:
        """人工中止：未启动任务取消，在途任务继续到终态后关闭。"""
        with self._atomic():
            return self._abort_run_in_tx(run_id, operator)

    def _abort_run_in_tx(self, run_id: str, operator: str) -> Run:
        run = self.store.load_run(run_id)
        if run is None:
            raise ValueError("切换单不存在: " + run_id)
        if run.closed:
            raise ValueError("切换单已关闭: " + run_id)
        self._audit("abort_requested", operator, {"run_id": run_id})
        self._abort(run, "manual:" + operator)
        self._after_change(run)
        return run

    def _refresh_status(self, run: Run) -> None:
        """视图状态：ABORTED 保持；有失败/不适用/取消即 DEGRADED（在途也立即可见）；
        全部 SUCCESS 为 SUCCESS；其余 RUNNING。视图变化不等于关闭（G2）。"""
        if run.status == RunStatus.ABORTED:
            return
        states = [t.state for t in run.tasks]
        old = run.status
        if any(s in (TaskState.WAIT_CONFIRM, TaskState.REJECTED, TaskState.CANCELLED)
               for s in states):
            run.status = RunStatus.DEGRADED
        elif states and all(s == TaskState.SUCCESS for s in states):
            run.status = RunStatus.SUCCESS
        else:
            run.status = RunStatus.RUNNING
        if run.status != old and run.status == RunStatus.DEGRADED:
            self._audit("run_degraded", "framework", {"run_id": run.run_id})

    def _close_if_done(self, run: Run) -> None:
        """全部任务终态才关闭；关闭时解锁实例，成功则推进目标版本指针（G5）。"""
        if run.closed:
            return
        if any(t.state not in TaskState.terminal() for t in run.tasks):
            return
        if not run.tasks:
            run.status = RunStatus.SUCCESS
        run.closed = True
        self._audit("run_closed", "framework", {
            "run_id": run.run_id, "status": run.status.value})
        inst = self.store.load_instance(run.instance_id)
        if inst is None or inst.locked_by != run.run_id:
            return
        if run.status == RunStatus.SUCCESS:
            old = inst.target_version_ptr.version
            inst.target_version_ptr.version = run.target_version
            inst.target_version_ptr.artifact_hash = run.target_hash
            self._audit("target_pointer_advanced", "framework", {
                "instance_id": inst.instance_id, "from": old, "to": run.target_version})
        inst.locked_by = None
        self.store.save_instance(inst)
        self._audit("instance_unlocked", "framework",
                    {"instance_id": inst.instance_id, "run_id": run.run_id})

    def _maybe_auto_rollback(self, run: Run) -> None:
        """按实例策略 rollback_mode 决定失败后是否自动回退。

        为什么必须有这一段
        ------------------
        `Strategy.rollback_mode` 从 v1.1 就在模型里、在实例 yaml 里、在界面的
        「回退模式」下拉里（manual_confirm / auto），**但没有任何代码读它** ——
        选 auto 什么都不会发生，出事时照样得人守着点。这与 v2.12.6 修的
        settings「写进去没人读」是同一个形态，只是发生在核心链路上，而且失效的是
        一条安全策略。实测定点：`grep -rn rollback_mode ota/` 只命中 models.py。

        只在 DEGRADED 触发，不在 ABORTED 触发
        -------------------------------------
        DEGRADED 是"跑完了但没全成功"，语义正是该退回去；ABORTED 是"停下来"
        （人工中止或失败率超阈），此时自动退回去会违背发出中止的人的本意 ——
        中止常常正是为了"别再动它"。

        回退单自身失败不再回退（kind == rollback 直接返回），否则会无限递归。
        """
        if not run.closed or run.status != RunStatus.DEGRADED:
            return          # 只处理"已关闭且部分失败"的单
        inst = self.store.load_instance(run.instance_id)
        if inst is None:
            return
        if (inst.strategy.rollback_mode or "").lower() != "auto":
            return
        if run.kind == "rollback":
            return
        if not run.from_version or run.from_version == run.target_version:
            # 同版本重刷没有可退的版本，退回去是空转单。
            return
        # 幂等靠 store 反查而不是进程内标记：多进程可能同时关闭同一单，
        # 只有落库的 rollback_of 才是共享事实。
        for r in self.store.list_runs():
            if r.rollback_of == run.run_id:
                return
        try:
            new_run = self._create_run_in_tx(
                instance_id=run.instance_id, operator="framework(auto-rollback)",
                target_version=run.from_version, kind="rollback",
                rollback_of=run.run_id, from_version_override=run.target_version)
        except Exception as e:
            # 回退档已被回收、实例被别的单锁住等。**自动回退失败不许破坏关闭流程**
            # —— 关闭已经发生，这里只留一条可查的审计让人接手。
            self._audit("auto_rollback_failed", "framework", {
                "run_id": run.run_id, "reason": str(e)[:200]})
            return
        self._audit("auto_rollback_started", "framework", {
            "from_run": run.run_id, "to_run": new_run.run_id,
            "from_version": run.target_version,
            "target_version": run.from_version})

    def _refresh_summary(self, run: Run) -> None:
        count = lambda st: sum(1 for t in run.tasks if t.state == st)
        run.summary = {
            "total": len(run.tasks),
            "pending": count(TaskState.PENDING),
            "running": count(TaskState.RUNNING),
            "retrying": count(TaskState.RETRYING),
            "success": count(TaskState.SUCCESS),
            "wait_confirm": count(TaskState.WAIT_CONFIRM),
            "rejected": count(TaskState.REJECTED),
            "cancelled": count(TaskState.CANCELLED),
            "waves": "%d/%d" % (run.waves_done, len(self.waves(run))),
            "closed": run.closed,
        }

    # ---------------- 人工确认回退 ----------------
    def confirm_rollback(self, run_id: str, operator: str) -> Optional[Run]:
        """人工确认后发起回退切换单：切回原切换单的 from_version。

        仅允许对已关闭且 DEGRADED/ABORTED 的切换单回退（G2：在途不可回退）。
        回退单 kind=rollback，豁免 allow_downgrade；回退档必须已发布。
        """
        with self._atomic():
            run = self.store.load_run(run_id)
            if run is None:
                return None
            if run.status not in (RunStatus.DEGRADED, RunStatus.ABORTED):
                raise ValueError("仅在 DEGRADED/ABORTED 状态可回退: " + run.status.value)
            if not run.closed:
                raise ValueError("切换单仍有在途任务，关闭后才能回退: " + run_id)
            # 回退单是"从原单目标版本退回原单来源版本"。原单未推进实例指针，
            # 因此建单时必须显式给出 from_version，否则会建出 from==target 的空转单，
            # 且 run_created 审计记录与最终状态不一致（审查发现）。
            new_run = self._create_run_in_tx(
                instance_id=run.instance_id, operator=operator,
                target_version=run.from_version, kind="rollback", rollback_of=run_id,
                from_version_override=run.target_version)
            self._audit("rollback_confirmed", operator, {
                "from_run": run_id, "to_run": new_run.run_id,
                "from_version": run.target_version,
                "target_version": run.from_version})
            return new_run

    # ---------------- 审批门禁（v1.3） ----------------
    def approve_run(self, run_id: str, operator: str, level: int = 1) -> Run:
        """批准切换单。级别不足拒绝；批准后任务才可被调度。"""
        with self._atomic():
            return self._approve_run_in_tx(run_id, operator, level)

    def _approve_run_in_tx(self, run_id: str, operator: str, level: int = 1) -> Run:
        run = self.store.load_run(run_id)
        if run is None:
            raise ValueError("切换单不存在: " + run_id)
        if run.closed:
            raise ValueError("切换单已关闭，无需审批: " + run_id)
        if run.approval_state == "REJECTED":
            raise ValueError("切换单已被拒绝: " + run_id)
        if level < run.approval_level:
            raise ValueError("审批级别不足: %d < %d" % (level, run.approval_level))
        run.approval_state = "APPROVED"
        run.approver = operator
        self.store.save_run(run)
        self._audit("run_approved", operator, {
            "run_id": run_id, "level": level, "required": run.approval_level})
        return run

    def reject_run(self, run_id: str, operator: str, reason: str = "") -> Run:
        """拒绝切换单：不产生任何设备任务执行。"""
        with self._atomic():
            return self._reject_run_in_tx(run_id, operator, reason)

    def _reject_run_in_tx(self, run_id: str, operator: str, reason: str = "") -> Run:
        run = self.store.load_run(run_id)
        if run is None:
            raise ValueError("切换单不存在: " + run_id)
        if run.closed:
            raise ValueError("切换单已关闭，不能拒绝: " + run_id)
        if run.approval_state == "APPROVED" and run.tasks and \
                any(t.state != TaskState.PENDING for t in run.tasks):
            raise ValueError("切换单已执行，不能拒绝: " + run_id)
        run.approval_state = "REJECTED"
        run.approver = operator
        # 拒绝后必须取消任务并关闭切换单，否则实例永久锁定（审查发现）
        self._abort(run, "approval_rejected")
        self._after_change(run)
        self._audit("run_rejected", operator, {
            "run_id": run_id, "reason": reason, "closed": run.closed})
        return run

    # ---------------- 任务租约（v1.3：多执行器互斥） ----------------
    def claim_task(self, run_id: str, task_id: str, owner: str,
                   ttl_sec: float = 60.0) -> bool:
        """原子领取任务租约。返回是否领取成功。

        单条 UPDATE 做 CAS（跨进程也互斥），随后只更新该任务自己的 data JSON。
        审查发现：旧实现 CAS 之后用 save_run 整单覆盖，会把其他执行器对同一
        切换单其他任务的并发更新抹掉；且 CAS 命中后若找不到任务会留下孤儿租约。
        """
        now = self.clock()
        with self._atomic():
            cur = self.store.conn.execute(
                """UPDATE tasks SET claimed_by=?, lease_until=?
                   WHERE task_id=? AND run_id=? AND state IN ('PENDING','RETRYING')
                     AND (claimed_by='' OR claimed_by=? OR lease_until<=?)""",
                (owner, now + ttl_sec, task_id, run_id, owner, now))
            if cur.rowcount == 0:
                return False
            self.store.update_task_fields(
                task_id, {"claimed_by": owner, "lease_until": now + ttl_sec})
            self._audit("task_claimed", owner, {
                "run_id": run_id, "task_id": task_id, "ttl_sec": ttl_sec})
            return True

    def release_task(self, run_id: str, task_id: str, owner: str) -> bool:
        """释放租约。只有持有者本人能释放，重复释放返回 False。"""
        with self._atomic():
            cur = self.store.conn.execute(
                """UPDATE tasks SET claimed_by='', lease_until=0
                   WHERE task_id=? AND run_id=? AND claimed_by=?""",
                (task_id, run_id, owner))
            if cur.rowcount == 0:
                return False
            self.store.update_task_fields(
                task_id, {"claimed_by": "", "lease_until": 0.0})
            self._audit("task_released", owner, {"run_id": run_id, "task_id": task_id})
            return True

    # ---------------- 版本集服务（v1.3） ----------------
    def resolve_version(self, version_set_id: str, policy: str = "latest",
                        version: str = "", device_type: str = ""):
        return self.versions.resolve(version_set_id, policy, version, device_type)

    def list_versions(self, version_set_id: str):
        return self.versions.versions(version_set_id)

    def gc_versions(self, version_set_id: str, retain: int = 5,
                    protect: Optional[List[str]] = None) -> List[str]:
        """回收旧版本档。自动保护实例当前指针与在途切换单引用的版本。

        审查发现：GC 不看运行时引用，可能删掉在途切换单的目标档或实例当前档，
        导致执行器拿不到版本档、回退无档可退。
        """
        prot = set(protect or [])
        auto: List[str] = []
        for inst in self.store.list_instances():
            if inst.target_version_ptr.version_set == version_set_id:
                v = inst.target_version_ptr.version
                if v not in prot:
                    prot.add(v)
                    auto.append("ptr:" + v)
        for run in self.store.list_runs():
            if run.closed:
                continue
            inst = self.store.load_instance(run.instance_id)
            if not inst or inst.target_version_ptr.version_set != version_set_id:
                continue
            for v in (run.target_version, run.from_version):
                if v and v not in prot:
                    prot.add(v)
                    auto.append("run:" + v)
        removed = self.versions.gc(version_set_id, retain, sorted(prot))
        self._audit("versions_gc", "operator", {
            "version_set": version_set_id, "retain": retain, "removed": removed,
            "auto_protected": auto})
        return removed

    def delete_archive(self, version_set_id: str, version: str) -> Dict:
        """删除单个版本档。被引用则拒绝，并报出引用者。

        与 `gc_versions` 的分工：GC 是"留最近 N 个"的批量清理，它有自己的保护
        规则；这里是"我发错了一个，想把它清掉"的定点删除。两者都必须挡住
        **被引用的版本** —— 删掉实例当前指向的版本，下一次执行找不到版本档；
        删掉在途切换单的目标版本，执行到一半就断在半路。

        为什么不像脚本集那样给 force：版本档丢失没有替代物。脚本集被删还能改指向
        别的版本，版本档被删之后在途切换单只能作废重发。真要强删，先改指针、
        关掉在途单，走正常流程即可 —— 不必为省一步留一个能把现场搞坏的开关。
        """
        with self._atomic():
            arc = self.store.load_archive(version_set_id, version)
            if arc is None:
                raise ValueError("版本档不存在: %s %s" % (version_set_id, version))
            refs = self._archive_refs(version_set_id, version)
            if refs:
                raise ValueError("版本档仍被引用，不能删除：%s" % "、".join(refs))
            removed = self.store.delete_archive(version_set_id, version)
            self._audit("archive_deleted", "operator", {
                "version_set": version_set_id, "version": version,
                "manifest_hash": arc.manifest_hash, "row_removed": bool(removed)})
            return {"version_set": version_set_id, "version": version,
                    "row_removed": bool(removed), "referenced_by": refs}

    def _archive_refs(self, version_set_id: str, version: str) -> List[str]:
        """列出引用该版本档的对象：实例当前指针 + 未关闭切换单的目标/来源版本。

        来源版本也算引用：回退要把来源版本重新下发，删了就没有回退目标了。
        """
        out: List[str] = []
        for inst in self.store.list_instances():
            ptr = inst.target_version_ptr
            if ptr.version_set == version_set_id and ptr.version == version:
                out.append("实例 " + inst.instance_id)
        for run in self.store.list_runs():
            if run.closed:
                continue
            inst = self.store.load_instance(run.instance_id)
            vs = inst.target_version_ptr.version_set if inst else version_set_id
            if vs != version_set_id:
                continue
            for v in (run.target_version, run.from_version):
                if v == version:
                    out.append("切换单 " + run.run_id)
                    break
        return out

    # ---------------- 级联上报 ----------------
    def report_up(self, upper: "Framework", aggregate: Optional[str] = None) -> None:
        """向上一级上报本级汇总状态视图。

        不携带 run_id，中间层不重算（转发自己的 view_status）。
        v1.1（G7）：按 node_id 记录，同层多个子节点互不覆盖；视图持久化。
        """
        if aggregate is None:
            aggregate = self.view_status
        upper.child_views[self.node_id] = aggregate
        was_stale = bool(upper.store.load_child_views_meta().get(self.node_id, {}).get("stale"))
        upper.store.save_child_view(self.node_id, self.level, aggregate,
                                    last_seen=upper.clock(), stale=0)
        upper.append_audit("child_status_reported", "framework", {
            "from_node": self.node_id, "from_level": self.level, "status": aggregate,
            "was_stale": was_stale,
        }, origin_level=self.level)
        if was_stale:
            upper.append_audit("child_view_recovered", "framework", {
                "from_node": self.node_id, "status": aggregate}, origin_level=self.level)
        if aggregate in ("DEGRADED", "ABORTED"):
            upper.degraded_reports += 1
        upper.recompute_view()

    def scan_stale(self) -> List[str]:
        """v1.2：扫描超过 stale_after 未上报的子节点，打标并审计（只标一次）。

        心跳时间用接收方框架时钟记录，避免跨设备时钟漂移。
        """
        if self.stale_after <= 0:
            return []
        now = self.clock()
        hit: List[str] = []
        for node, meta in self.store.load_child_views_meta().items():
            if meta["stale"] or not meta["last_seen"]:
                continue
            if now - meta["last_seen"] > self.stale_after:
                self.store.mark_child_stale(node, True)
                self.append_audit("child_view_stale", "framework", {
                    "from_node": node, "from_level": meta["level"],
                    "idle_sec": round(now - meta["last_seen"], 1),
                    "stale_after": self.stale_after,
                    "last_status": meta["status"]}, origin_level=meta["level"])
                hit.append(node)
        if hit:
            self.child_views.update(self.store.load_child_views())
        return hit

    def recompute_view(self) -> str:
        """v1.2 合成规则：任一过期/DEGRADED/ABORTED -> DEGRADED；
        任一未完成 -> RUNNING；全部 SUCCESS -> SUCCESS。过期节点只影响本级视图，
        不改写子节点原状态（恢复上报后可自动回退为正常）。"""
        if self.stale_after > 0:
            self.scan_stale()
        meta = self.store.load_child_views_meta()
        views = {n: m["status"] for n, m in meta.items()}
        views.update(self.child_views)
        self.child_views = views
        vals = list(views.values())
        stale = any(m["stale"] for m in meta.values())
        if stale or any(v in ("DEGRADED", "ABORTED") for v in vals):
            self.view_status = "DEGRADED"
        elif any(v not in ("SUCCESS",) for v in vals):
            self.view_status = "RUNNING"
        elif vals:
            self.view_status = "SUCCESS"
        return self.view_status

    def sync_view_from_run(self, run_id: str) -> str:
        """最底层：从切换单状态计算本级视图。"""
        run = self.store.load_run(run_id)
        self.view_status = run.status.value if run else "UNKNOWN"
        return self.view_status

    # ---------------- 审计 ----------------
    def _audit(self, event_type: str, actor: str,
               detail: Dict, origin_level: int = 0) -> AuditEvent:
        """内部审计入口：事件细节统一放 payload。origin_level 缺省为本级。"""
        return self.audit.append(event_type, actor, payload=detail, timestamp=_now(),
                                 origin_level=origin_level or self.level)

    def append_audit(self, event_type: str, actor: str,
                     payload: Dict, origin_level: int = 0) -> AuditEvent:
        """级联上报用：语义同 _audit。"""
        return self._audit(event_type, actor, payload, origin_level)

    # ---------------- 集中审计（v1.2） ----------------
    def export_audit_batch(self, since_index: int = 0) -> Dict:
        """导出本地审计批次。索引由调用方保存（cursor），缺省从 0 开始。"""
        events = self.audit.export_batch(since_index)
        return {
            "from_node": self.node_id, "from_level": self.level,
            "next_index": since_index + len(events), "count": len(events),
            "batch_hash": batch_digest(events), "events": events,
        }

    def export_audit_batch_after(self, cursor_id: str = "",
                                 batch_size: int = 0) -> Dict:
        """按 event_id 游标导出批次（跨封存段），供守护进程上报使用。

        与 `export_audit_batch(索引)` 并存：后者是索引语义，轮转后索引在重启时会
        指向另一处，只能用于"内存视图内的一次性导出"（CLI/Web 手工导出）。
        """
        events, next_cursor, found = self.audit.export_after(cursor_id)
        if batch_size > 0 and len(events) > batch_size:
            events = events[:batch_size]
            next_cursor = events[-1]["event_id"]
        return {
            "from_node": self.node_id, "from_level": self.level,
            "events": events, "batch_hash": batch_digest(events),
            "count": len(events), "cursor": next_cursor,
            # 游标指向的事件已不存在（轮转段被归档移走、状态目录被重置、旧版整数
            # 游标转换而来）。调用方据此留痕 —— 静默从头重传没人会发现。
            "cursor_missed": bool(cursor_id) and not found,
        }

    def import_audit_batch(self, batch: Dict, actor: str = "framework") -> Tuple[bool, str]:
        """接收下级审计批次。

        上级不把下级原始事件并入本地哈希链（各层链独立），只追加一条
        audit_batch_uploaded 事件，payload 带摘要与事件 ID 列表，形成跨层证据链。
        以 batch_hash 幂等去重。
        """
        events = batch.get("events", [])
        digest = batch_digest(events)
        if batch.get("batch_hash") and batch["batch_hash"] != digest:
            return False, "批次摘要不符，拒绝接收"
        if any(e.payload.get("batch_hash") == digest
               for e in self.audit.events("audit_batch_uploaded")):
            return False, "批次重复，幂等丢弃"
        if not events:
            return False, "空批次"
        self._audit("audit_batch_uploaded", actor, {
            "from_node": batch.get("from_node", ""),
            "from_level": batch.get("from_level", 0),
            "count": len(events), "batch_hash": digest,
            "event_ids": [e.get("event_id", "") for e in events],
            "cursor": batch.get("cursor", ""),
            "next_index": batch.get("next_index", 0),
        }, origin_level=int(batch.get("from_level", 0) or 0))
        return True, digest

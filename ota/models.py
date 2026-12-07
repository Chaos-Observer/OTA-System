# -*- coding: utf-8 -*-
"""领域模型 - 对应设计说明第 2 节。

对象：元规则模板、类型模板、实例、版本集、版本档、切换单、设备任务、审计事件。
所有对象为纯数据结构，不含业务逻辑（逻辑在 engine.py）。
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class TaskState(str, Enum):
    """设备任务状态机（设计说明 2.6 节）。"""
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    RETRYING = "RETRYING"
    FAILED = "FAILED"
    WAIT_CONFIRM = "WAIT_CONFIRM"
    REJECTED = "REJECTED"    # v1.1：precheck 拒绝（设备不适用），终态
    CANCELLED = "CANCELLED"  # v1.1：中止/回退时未启动的任务被取消，终态

    @classmethod
    def terminal(cls) -> set:
        """终态：不再接受脚本回传。FAILED 是瞬态，立即转 WAIT_CONFIRM。"""
        return {cls.SUCCESS, cls.WAIT_CONFIRM, cls.REJECTED, cls.CANCELLED}

    @classmethod
    def active(cls) -> set:
        """在途：已占用调度槽位、正在由脚本执行。"""
        return {cls.RUNNING, cls.RETRYING}


class RunStatus(str, Enum):
    """切换单状态。"""
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    DEGRADED = "DEGRADED"
    ABORTED = "ABORTED"


@dataclass
class RuleTemplate:
    """元规则模板（单例、纯规则、不含实际文件）。"""
    rule_version: str
    instance_schema: Dict = field(default_factory=dict)
    type_template_schema: Dict = field(default_factory=dict)
    task_state_machine: Dict = field(default_factory=dict)
    script_result_schema: Dict = field(default_factory=dict)
    audit_event_schema: Dict = field(default_factory=dict)
    manifest_semantics: Dict = field(default_factory=dict)
    required_script_entrypoints: List[str] = field(default_factory=list)
    run_lifecycle: Dict = field(default_factory=dict)


@dataclass
class TypeTemplate:
    """类型模板 - 每种更新单元一份，由元规则模板校验。"""
    type_id: str
    based_on_rule_version: str
    artifact_format: str
    hash_algorithm: str
    preconditions: Dict = field(default_factory=dict)
    apply_method: Dict = field(default_factory=dict)
    rollback_method: Dict = field(default_factory=dict)
    self_accept_probe: Dict = field(default_factory=dict)
    allowed_strategy_range: Dict = field(default_factory=dict)
    script_entrypoints: List[str] = field(default_factory=list)
    verification: Dict = field(default_factory=dict)  # 可选增强：hash/signature


@dataclass
class VersionArchive:
    """版本档 - 不可变发布物。"""
    version_set_id: str
    version: str
    type_id: str
    immutable: bool = True
    artifact_list: List[Dict] = field(default_factory=list)
    manifest_hash: str = ""
    compatibility: Dict = field(default_factory=dict)
    dependencies: List[str] = field(default_factory=list)
    security_version: int = 0
    published_at: str = ""
    signature: Optional[Dict] = None  # 可选增强


@dataclass
class VersionSet:
    """版本集 - 按产品/型号/组件类型组织版本档。"""
    version_set_id: str
    product: str
    model: str
    component_type: str
    archives: Dict[str, VersionArchive] = field(default_factory=dict)  # version -> archive


@dataclass
class DeviceSelector:
    """设备清单 - 标签选择器 + 成员快照。"""
    match_labels: Dict[str, str] = field(default_factory=dict)
    exclude_device_ids: List[str] = field(default_factory=list)
    member_snapshot: List[str] = field(default_factory=list)
    captured_at: str = ""


@dataclass
class ScriptRef:
    """脚本集引用 - 框架只引用，不解析内容。"""
    script_set_id: str
    script_version: str
    script_hash: str
    source: str = "ops_maintained"  # 运维独立维护，不经档上传接口
    script_dir: str = ""            # 执行器定位脚本目录（相对项目根或绝对路径）


@dataclass
class Strategy:
    """实例策略 - 参数受类型模板 allowed_strategy_range 约束。"""
    timeout_sec: int = 60
    retry_count: int = 1
    concurrency: int = 0  # 0 = 全并发
    allow_downgrade: bool = False
    rollback_mode: str = "manual_confirm"
    require_approval: bool = False   # 切换单是否需要审批才能执行
    approval_level: int = 1          # 需要的审批级别
    default_rollout_mode: str = "all"  # 可选增强：all/canary/staged


@dataclass
class TargetVersionPtr:
    """实例目标版本指针 - 可切换，每次切换产生切换单。"""
    version_set: str
    version: str
    artifact_hash: str


@dataclass
class Instance:
    """OTA 实例 - 按设备类型共享，同类设备共享一份。"""
    instance_id: str
    device_type: str
    type_id: str
    target_version_ptr: TargetVersionPtr
    script_ref: ScriptRef
    strategy: Strategy
    device_selector: DeviceSelector
    rule_version: str = "1.0.0"  # 创建时遵循的规则版本
    locked_by: Optional[str] = None  # 执行期锁定：持有锁的切换单 ID


@dataclass
class DeviceTask:
    """设备任务 - 每台设备一条，状态独立。"""
    task_id: str
    device_id: str
    state: TaskState = TaskState.PENDING
    attempts: int = 0
    max_retry: int = 1
    current_version: str = ""
    last_nonce: str = ""  # 幂等键，内部用 ~ 拼接（与持久化分隔符隔离）
    precheck_passed: bool = False
    self_accept_result: Optional[Dict] = None
    error_code: str = ""
    log_ref: str = ""
    confirmed: bool = False
    last_ts: str = ""        # v1.1：最近一次被接受的回传时间戳，旧帧拒收
    updated_at: float = 0.0  # v1.1：框架时钟（epoch 秒），用于超时判定
    claimed_by: str = ""     # v1.3：执行器租约持有者
    lease_until: float = 0.0  # 租约到期时间（框架时钟）
    stage: str = ""
    progress: int = -1


@dataclass
class Rollout:
    """灰度策略 - 切换单属性，非独立领域对象（可选增强）。"""
    mode: str = "all"  # all / canary / staged
    canary_count: int = 0
    batch_size: int = 0
    abort_threshold: float = 1.0


@dataclass
class Run:
    """切换单 - 关联一次目标版本切换下的全部设备任务。"""
    run_id: str
    instance_id: str
    operator: str
    action: str = "target_version_switch"
    direction: str = "upgrade"  # upgrade / downgrade
    from_version: str = ""
    target_version: str = ""
    target_hash: str = ""
    created_at: str = ""
    status: RunStatus = RunStatus.RUNNING
    tasks: List[DeviceTask] = field(default_factory=list)
    rollout: Rollout = field(default_factory=Rollout)
    summary: Dict = field(default_factory=dict)
    kind: str = "switch"     # v1.1：switch / rollback（回退切换单豁免 allow_downgrade）
    closed: bool = False     # v1.1：全部任务进入终态才关闭；关闭才解锁实例
    rollback_of: str = ""    # v1.1：回退单指向被回退的切换单
    approval_state: str = "APPROVED"  # APPROVED / PENDING / REJECTED
    approver: str = ""
    approval_level: int = 0
    waves_done: int = 0      # v1.1：已完成并通过评估的灰度波次数


@dataclass
class ScriptResult:
    """脚本回传结果 - 对应设计说明 3.2 节 + stage/progress 增强。"""
    task_id: str
    status: str  # SUCCESS / FAILED / RETRYING / RUNNING(v1.1：过程帧，仅进度+心跳)
    current_version: str = ""
    self_accept_result: Optional[Dict] = None
    error_code: str = ""
    log_ref: str = ""
    timestamp: str = ""
    nonce: str = ""
    stage: str = ""  # 可选增强：fetch/verify/apply/reboot/accept
    progress: int = -1  # 可选增强：0-100
    verification_result: str = "hash:ok"  # 可选增强：验签结果


@dataclass
class AuditEvent:
    """审计事件 - 本地 WAL + 哈希链。"""
    event_id: str
    prev_hash: str
    event_type: str
    actor: str
    target: Dict
    payload: Dict
    timestamp: str
    hash: str = ""
    origin_level: int = 1  # 可选增强：级联来源层级

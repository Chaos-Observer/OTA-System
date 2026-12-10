# -*- coding: utf-8 -*-
"""配置加载与规则校验（设计说明 2.2/2.3、4 节）。

元规则模板校验类型模板，类型模板校验实例策略与脚本入口。
审查 SWUpdate 后强化了 precheck 必需入口：前置条件声明必须有人执行。
"""

import json
import os
from typing import Dict, List

import yaml

from .models import (
    DeviceSelector, Instance, RuleTemplate, ScriptRef, Strategy,
    TargetVersionPtr, TypeTemplate, VersionArchive,
)


class ConfigError(ValueError):
    """配置校验失败。"""


def _build(cls, raw: Dict):
    """按 dataclass 字段过滤后构造，配置文件里的未知字段不致命。

    与 storage._load_data 的旧库兼容策略保持一致（审查发现：load_instance
    遇到多出的字段直接 TypeError，而入库路径却会丢弃未知字段）。
    """
    allowed = getattr(cls, "__dataclass_fields__", {})
    if not isinstance(raw, dict):
        raise ConfigError("%s 必须是对象" % cls.__name__)
    return cls(**{k: v for k, v in raw.items() if k in allowed})


def _load_file(path: str) -> Dict:
    if not os.path.exists(path):
        raise ConfigError("配置文件不存在: " + path)
    with open(path, "r", encoding="utf-8") as f:
        if path.endswith((".yaml", ".yml")):
            return yaml.safe_load(f) or {}
        if path.endswith(".json"):
            return json.load(f)
        raise ConfigError("不支持的配置格式: " + path)


def load_rule_template(path: str) -> RuleTemplate:
    d = _load_file(path)
    return RuleTemplate(
        rule_version=d.get("rule_version", "1.0.0"),
        instance_schema=d.get("instance_schema", {}),
        type_template_schema=d.get("type_template_schema", {}),
        task_state_machine=d.get("task_state_machine", {}),
        script_result_schema=d.get("script_result_schema", {}),
        audit_event_schema=d.get("audit_event_schema", {}),
        manifest_semantics=d.get("manifest_semantics", {}),
        required_script_entrypoints=d.get("required_script_entrypoints", []),
        run_lifecycle=d.get("run_lifecycle", {}),
    )


def load_type_template(path: str) -> TypeTemplate:
    d = _load_file(path)
    return TypeTemplate(
        type_id=d["type_id"],
        based_on_rule_version=d.get("based_on_rule_version", "1.0.0"),
        artifact_format=d["artifact_format"],
        hash_algorithm=d["hash_algorithm"],
        preconditions=d.get("preconditions", {}),
        apply_method=d.get("apply_method", {}),
        rollback_method=d.get("rollback_method", {}),
        self_accept_probe=d.get("self_accept_probe", {}),
        allowed_strategy_range=d.get("allowed_strategy_range", {}),
        script_entrypoints=d.get("script_entrypoints", []),
        verification=d.get("verification", {"method": "hash"}),
    )


def load_instance(path: str) -> Instance:
    d = _load_file(path)
    return Instance(
        instance_id=d["instance_id"],
        device_type=d["device_type"],
        type_id=d["type_id"],
        target_version_ptr=_build(TargetVersionPtr, d["target_version_ptr"]),
        script_ref=_build(ScriptRef, d["script_ref"]),
        strategy=_build(Strategy, d.get("strategy", {})),
        device_selector=DeviceSelector(
            match_labels=d.get("device_selector", {}).get("match_labels", {}),
            exclude_device_ids=d.get("device_selector", {}).get("exclude_device_ids", []),
            member_snapshot=d.get("member_snapshot", {}).get("device_ids", []),
            captured_at=d.get("member_snapshot", {}).get("captured_at", ""),
        ),
        rule_version=d.get("rule_version", "1.0.0"),
    )


def load_archive(path: str) -> VersionArchive:
    d = _load_file(path)
    return VersionArchive(
        version_set_id=d["version_set_id"],
        version=d["version"],
        type_id=d["type_id"],
        artifact_list=d.get("artifact_list", []),
        manifest_hash=d.get("manifest_hash", ""),
        compatibility=d.get("compatibility", {}),
        dependencies=d.get("dependencies", []),
        security_version=d.get("security_version", 0),
        published_at=d.get("published_at", ""),
        signature=d.get("signature"),
    )


# 类型模板的八项声明。元规则模板里的 required_declarations 只能从这八项里选，
# 界面上的勾选框也必须来自这里 —— 写在界面里就是第二个真相源。
TYPE_DECLARATION_KEYS = [
    "artifact_format", "hash_algorithm", "preconditions", "apply_method",
    "rollback_method", "self_accept_probe", "allowed_strategy_range",
    "script_entrypoints",
]


def validate_type_template(tt: TypeTemplate, rules: RuleTemplate) -> List[str]:
    """元规则模板校验类型模板。返回错误列表。"""
    errors: List[str] = []
    if tt.based_on_rule_version != rules.rule_version:
        errors.append("类型模板基于的规则版本与元规则模板不一致: %s vs %s" %
                      (tt.based_on_rule_version, rules.rule_version))
    required = rules.type_template_schema.get("required_declarations", [])
    fields = {
        "artifact_format": tt.artifact_format,
        "hash_algorithm": tt.hash_algorithm,
        "preconditions": tt.preconditions,
        "apply_method": tt.apply_method,
        "rollback_method": tt.rollback_method,
        "self_accept_probe": tt.self_accept_probe,
        "allowed_strategy_range": tt.allowed_strategy_range,
        "script_entrypoints": tt.script_entrypoints,
    }
    for key in required:
        if key in fields and not fields[key]:
            errors.append("类型模板缺少必需声明: " + key)
    # 强制 precheck（审查 SWUpdate 后加入）
    for entry in rules.required_script_entrypoints:
        if entry not in tt.script_entrypoints:
            errors.append("类型模板缺少必需脚本入口: " + entry)
    return errors


def validate_instance(inst: Instance, tt: TypeTemplate, rules: RuleTemplate,
                      require_members: bool = True) -> List[str]:
    """类型模板校验实例。返回错误列表。

    require_members=False 用于迁移包导入：迁移默认清空设备成员快照
    （现场事实不迁移），此时不应因"缺少成员快照"而拒绝整包。
    """
    errors: List[str] = []
    if inst.rule_version != rules.rule_version:
        errors.append("实例记录规则版本与元规则模板不一致: %s vs %s" %
                      (inst.rule_version, rules.rule_version))
    if inst.type_id != tt.type_id:
        errors.append("实例类型与类型模板不一致: %s vs %s" %
                      (inst.type_id, tt.type_id))
    rng = tt.allowed_strategy_range
    s = inst.strategy
    for field, value in [("timeout_sec", s.timeout_sec),
                         ("retry_count", s.retry_count),
                         ("concurrency", s.concurrency)]:
        bounds = rng.get(field, {})
        if bounds:
            lo, hi = bounds.get("min"), bounds.get("max")
            # concurrency=0 表示全并发，是合法值，校验时不得因 min>0 拒绝
            if field == "concurrency" and value == 0:
                continue
            if lo is not None and value < lo:
                errors.append("策略 %s=%s 低于下限 %s" % (field, value, lo))
            if hi is not None and value > hi:
                errors.append("策略 %s=%s 高于上限 %s" % (field, value, hi))
    if require_members and not inst.device_selector.member_snapshot:
        errors.append("实例设备清单缺少成员快照")
    return errors


def validate_archive(arc: VersionArchive, tt: TypeTemplate) -> List[str]:
    """校验版本档与类型模板一致。"""
    errors: List[str] = []
    if arc.type_id != tt.type_id:
        errors.append("版本档类型与类型模板不一致")
    if not arc.manifest_hash:
        errors.append("版本档缺少 manifest 哈希")
    if tt.verification.get("method") == "signature" and arc.signature is None:
        errors.append("类型模板要求验签，但版本档无签名")
    return errors


# ---------------- v1.3：规则驱动的契约校验 ----------------
def validate_result(raw: Dict, rules: RuleTemplate) -> List[str]:
    """按元规则模板校验脚本回传，返回错误列表。

    过程帧（status=RUNNING）不要求 self_accept_result；终态帧必须完整。
    """
    errors: List[str] = []
    schema = rules.script_result_schema or {}
    required = list(schema.get("required_fields", []))
    status = raw.get("status", "")
    if status == "RUNNING" and "self_accept_result" in required:
        required.remove("self_accept_result")
    for field in required:
        if field not in raw:
            errors.append("回传缺少字段: " + field)
    allowed = schema.get("status_enum", [])
    if allowed and status and status not in allowed:
        errors.append("回传状态非法: %s（允许 %s）" % (status, allowed))
    return errors


def transition_valid(old: str, new: str, rules: RuleTemplate) -> bool:
    """校验任务状态迁移是否写在元规则模板里。"""
    table = (rules.task_state_machine or {}).get("transitions", {})
    return new in table.get(old, [])


def config_paths(root: str = "config") -> List[str]:
    """列出需要监视的配置文件。"""
    out = [os.path.join(root, "rules.schema.yaml")]
    for sub in ("types", "instances", "manifests"):
        d = os.path.join(root, sub)
        if os.path.isdir(d):
            out += [os.path.join(d, f) for f in sorted(os.listdir(d))]
    return out

# ---------------- v2.2：规则契约一致性校验 ----------------
# 基准来自引擎实际实现（engine.py 的 precheck/handle_result/_abort 等），
# 不是从规则文件读取。规则文件只是"声明"，必须与基准一致。
ENGINE_TASK_TRANSITIONS = {
    "PENDING": ["RUNNING", "REJECTED", "CANCELLED"],
    "RUNNING": ["SUCCESS", "RETRYING", "FAILED"],
    "RETRYING": ["RUNNING", "FAILED"],
    "FAILED": ["WAIT_CONFIRM"],
    "SUCCESS": [], "WAIT_CONFIRM": [], "REJECTED": [], "CANCELLED": [],
}
ENGINE_TERMINAL = ["SUCCESS", "WAIT_CONFIRM", "REJECTED", "CANCELLED"]
ENGINE_RESULT_STATUSES = ["RUNNING", "SUCCESS", "FAILED", "RETRYING"]
ENGINE_SUCCESS_REQUIRES = ["self_accept_passed", "current_version_equals_target"]
ENGINE_RUN_STATUSES = ["RUNNING", "SUCCESS", "DEGRADED", "ABORTED"]
# 建单前置校验的实际实现（_create_run_in_tx 里逐条硬编码）。规则模板声明它，
# 是为了让"我到底校验了哪几道门"成为可读、可校验的规格，而不是只存在于代码里。
ENGINE_CREATE_REQUIRES = ["archive_published", "hash_matches_archive",
                          "downgrade_allowed_or_rollback", "devices_not_in_open_run"]


def validate_contract(rules: RuleTemplate) -> List[str]:
    """校验规则声明与引擎实际行为一致。

    规则文件不是运行时配置（状态机硬编码在引擎里），因此它必须作为
    "可执行的规格说明"与实现保持一致；漂移就报错，避免死配置误导。
    """
    errors: List[str] = []
    sm = rules.task_state_machine or {}
    declared = sm.get("transitions", {})
    if set(declared.keys()) != set(ENGINE_TASK_TRANSITIONS.keys()):
        errors.append("状态集合与引擎不一致: 声明=%s 引擎=%s" %
                      (sorted(declared.keys()), sorted(ENGINE_TASK_TRANSITIONS.keys())))
    for state, allowed in ENGINE_TASK_TRANSITIONS.items():
        got = sorted(declared.get(state, []))
        if got != sorted(allowed):
            errors.append("状态 %s 迁移声明与引擎不一致: 声明=%s 引擎=%s" %
                          (state, got, allowed))
    terminal = sm.get("terminal", [])
    if sorted(terminal) != sorted(ENGINE_TERMINAL):
        errors.append("终态声明与引擎不一致: 声明=%s 引擎=%s" %
                      (sorted(terminal), ENGINE_TERMINAL))
    rs = rules.script_result_schema or {}
    statuses = rs.get("status_enum", [])
    if sorted(statuses) != sorted(ENGINE_RESULT_STATUSES):
        errors.append("回传状态枚举与引擎不一致: 声明=%s 引擎=%s" %
                      (sorted(statuses), ENGINE_RESULT_STATUSES))
    success = rs.get("success_requires", [])
    if sorted(success) != sorted(ENGINE_SUCCESS_REQUIRES):
        errors.append("成功条件声明与引擎不一致: 声明=%s 引擎=%s" %
                      (sorted(success), ENGINE_SUCCESS_REQUIRES))
    if rs.get("timestamp_monotonic") is not True:
        errors.append("时间戳单调声明缺失或为 false，引擎实际启用")
    lifecycle = getattr(rules, "run_lifecycle", {}) or {}
    if lifecycle:
        views = lifecycle.get("view_status", [])
        if sorted(views) != sorted(ENGINE_RUN_STATUSES):
            errors.append("切换单视图状态声明与引擎不一致")
        # create_requires 曾经是"声明了但没人读"：四项建单校验硬编码在引擎里，
        # 规则文件写什么都一样。这类字段比没有更糟 —— 运维改完以为改了行为。
        # 现在它是**断言**：声明必须与实现一致，漂移就在这里报出来。
        got = lifecycle.get("create_requires", [])
        if got and sorted(got) != sorted(ENGINE_CREATE_REQUIRES):
            errors.append("建单前置校验声明与引擎不一致: 声明=%s 引擎=%s"
                          % (sorted(got), sorted(ENGINE_CREATE_REQUIRES)))

    # 声明的名字必须真的存在。否则拼错的项在 validate_type_template 里
    # 走 `if key in fields` 分支被静默跳过 —— 用户以为加了一道要求，实际没有。
    declared = list((rules.type_template_schema or {}).get("required_declarations") or [])
    unknown = [k for k in declared if k not in TYPE_DECLARATION_KEYS]
    if unknown:
        errors.append("未知的类型声明项（拼写错误？）: " + "、".join(unknown))

    # 入口名同样必须是框架真有的七个之一，否则类型模板永远无法满足它。
    from .script_contract import ENTRYPOINTS
    for label, ents in (("required_script_entrypoints",
                         rules.required_script_entrypoints or []),
                        ("type_template_schema.required_script_entrypoints",
                         (rules.type_template_schema or {}).get(
                             "required_script_entrypoints") or [])):
        bad = [e for e in ents if e not in ENTRYPOINTS]
        if bad:
            errors.append("%s 含未知入口: %s（框架只有 %s）"
                          % (label, "、".join(bad), "、".join(ENTRYPOINTS)))
    return errors

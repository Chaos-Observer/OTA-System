# -*- coding: utf-8 -*-
"""统一错误码目录 - 把散落的字符串收敛为可分类的稳定编码。

设计原则：
- 框架内部判定使用枚举；脚本回传的自由字符串仍原样保留，可分类则归类
- 每个码声明严重级别与是否可重试，供策略与通知使用
- 错误码稳定，不随文案变化
"""

from dataclasses import dataclass
from enum import Enum


class ErrorCode(str, Enum):
    OK = "E0000"
    # 校验类
    PRECHECK_REJECTED = "E1001"
    COMPATIBILITY_MISMATCH = "E1002"
    DEPENDENCY_UNSATISFIED = "E1003"
    HASH_MISMATCH = "E1004"
    SIGNATURE_REQUIRED = "E1005"
    SECURITY_VERSION_VIOLATION = "E1006"
    # 执行类
    SELF_ACCEPT_FAILED = "E2001"
    VERSION_MISMATCH = "E2002"
    RETRY_EXHAUSTED = "E2003"
    TIMEOUT = "E2004"
    SCRIPT_EXIT = "E2005"
    RESULT_REJECTED = "E2006"
    SCRIPT_NOT_FOUND = "E2007"
    SCRIPT_ERROR = "E2008"
    INVALID_RESULT = "E2009"
    PLUGIN_ERROR = "E2010"
    PRECHECK_ERROR = "E2011"
    # 编排类
    ARCHIVE_NOT_FOUND = "E3001"
    DOWNGRADE_FORBIDDEN = "E3002"
    DEVICE_BUSY = "E3003"
    INSTANCE_LOCKED = "E3004"
    APPROVAL_REQUIRED = "E3005"
    APPROVAL_REJECTED = "E3006"
    TASK_CLAIMED = "E3007"
    UNKNOWN = "E9999"


@dataclass(frozen=True)
class ErrorInfo:
    code: str
    severity: str        # INFO / WARN / CRITICAL
    retryable: bool
    description: str


CATALOG = {
    ErrorCode.OK: ErrorInfo("E0000", "INFO", False, "成功"),
    ErrorCode.PRECHECK_REJECTED: ErrorInfo("E1001", "WARN", False, "设备不满足前置条件"),
    ErrorCode.COMPATIBILITY_MISMATCH: ErrorInfo("E1002", "WARN", False, "版本兼容范围不匹配"),
    ErrorCode.DEPENDENCY_UNSATISFIED: ErrorInfo("E1003", "WARN", False, "依赖单元版本不满足"),
    ErrorCode.HASH_MISMATCH: ErrorInfo("E1004", "CRITICAL", False, "目标哈希与版本档不一致"),
    ErrorCode.SIGNATURE_REQUIRED: ErrorInfo("E1005", "CRITICAL", False, "要求验签但元数据缺失"),
    ErrorCode.SECURITY_VERSION_VIOLATION: ErrorInfo("E1006", "CRITICAL", False, "安全版本号倒退"),
    ErrorCode.SELF_ACCEPT_FAILED: ErrorInfo("E2001", "WARN", True, "自验收未通过"),
    ErrorCode.VERSION_MISMATCH: ErrorInfo("E2002", "WARN", True, "回传版本与目标版本不符"),
    ErrorCode.RETRY_EXHAUSTED: ErrorInfo("E2003", "WARN", False, "重试次数用尽"),
    ErrorCode.TIMEOUT: ErrorInfo("E2004", "WARN", True, "脚本超时无回传"),
    ErrorCode.SCRIPT_EXIT: ErrorInfo("E2005", "WARN", True, "脚本非零退出"),
    ErrorCode.RESULT_REJECTED: ErrorInfo("E2006", "WARN", False, "回传被框架拒收"),
    ErrorCode.SCRIPT_NOT_FOUND: ErrorInfo("E2007", "CRITICAL", False, "脚本入口缺失"),
    ErrorCode.SCRIPT_ERROR: ErrorInfo("E2008", "WARN", True, "脚本调用异常或超时"),
    ErrorCode.INVALID_RESULT: ErrorInfo("E2009", "WARN", False, "脚本回传无法解析"),
    ErrorCode.PLUGIN_ERROR: ErrorInfo("E2010", "WARN", True, "设备插件处理异常"),
    ErrorCode.PRECHECK_ERROR: ErrorInfo("E2011", "WARN", True, "前置校验入口执行失败"),
    ErrorCode.ARCHIVE_NOT_FOUND: ErrorInfo("E3001", "CRITICAL", False, "目标版本档未发布"),
    ErrorCode.DOWNGRADE_FORBIDDEN: ErrorInfo("E3002", "WARN", False, "策略禁止降级"),
    ErrorCode.DEVICE_BUSY: ErrorInfo("E3003", "WARN", False, "设备属于其他未关闭切换单"),
    ErrorCode.INSTANCE_LOCKED: ErrorInfo("E3004", "WARN", False, "实例配置被锁定"),
    ErrorCode.APPROVAL_REQUIRED: ErrorInfo("E3005", "WARN", False, "切换单未获批准"),
    ErrorCode.APPROVAL_REJECTED: ErrorInfo("E3006", "WARN", False, "审批拒绝"),
    ErrorCode.TASK_CLAIMED: ErrorInfo("E3007", "INFO", False, "任务已被其他执行器领取"),
    ErrorCode.UNKNOWN: ErrorInfo("E9999", "WARN", False, "未分类错误（脚本自由码）"),
}

# 常见自由字符串的归类（保留原字符串作为 detail）
ALIASES = {
    "PRECHECK_REJECTED": ErrorCode.PRECHECK_REJECTED,
    "SELF_ACCEPT_FAILED": ErrorCode.SELF_ACCEPT_FAILED,
    "VERSION_MISMATCH": ErrorCode.VERSION_MISMATCH,
    "RETRY_EXHAUSTED": ErrorCode.RETRY_EXHAUSTED,
    "TIMEOUT": ErrorCode.TIMEOUT,
    "SCRIPT_NOT_FOUND": ErrorCode.SCRIPT_NOT_FOUND,
    "INVALID_JSON": ErrorCode.INVALID_RESULT,
    "INVALID_RESULT": ErrorCode.INVALID_RESULT,
    "PLUGIN_ERROR": ErrorCode.PLUGIN_ERROR,
    "PRECHECK_ERROR": ErrorCode.PRECHECK_ERROR,
    "ARCHIVE_NOT_FOUND": ErrorCode.ARCHIVE_NOT_FOUND,
}


def classify(code: str) -> ErrorInfo:
    """把错误码（枚举值、字符串或脚本自由码）归类。"""
    if isinstance(code, ErrorCode):
        return CATALOG[code]
    for ec, info in CATALOG.items():
        if ec.value == code:
            return info
    alias = ALIASES.get(code)
    if alias:
        return CATALOG[alias]
    if code.startswith("RETRY_EXHAUSTED:"):
        return CATALOG[ErrorCode.RETRY_EXHAUSTED]
    if code.startswith("SCRIPT_EXIT_"):
        return CATALOG[ErrorCode.SCRIPT_EXIT]
    if code.startswith("SCRIPT_ERROR"):
        return CATALOG[ErrorCode.SCRIPT_ERROR]
    if code.startswith("PRECHECK_ERROR"):
        return CATALOG[ErrorCode.PRECHECK_ERROR]
    return CATALOG[ErrorCode.UNKNOWN]

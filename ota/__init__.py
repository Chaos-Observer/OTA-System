# -*- coding: utf-8 -*-
"""OTA 管理框架 - 管理编排层（非设备运行时）。

职责：实例、版本档、策略、清单、切换单、任务、审计。
脚本集由运维独立维护，框架只通过引用调用，不解析脚本内容。
"""

from .bundle import create_bundle, import_bundle, inspect_bundle
from .config_watch import ConfigWatcher
from .rules import validate_contract
from .script_contract import validate_script_dir, load_simulation, simulation_to_behavior
from .daemon import Daemon
from .errors import ErrorCode, classify
from .executor import CallableRunner, Executor, ScriptRunner
from .notifier import (AuditNotifier, LoggingNotifier, Notifier, NotifierChain,
                       WebhookNotifier)
from .version_set import VersionSetService
from .plugin import DevicePlugin, PluginRegistry
from .transport import InProcessTransport, Transport
from .engine import Framework
from .auditor import AuditLog, close_gates
from .storage import Store
from .models import (
    AuditEvent,
    DeviceSelector,
    DeviceTask,
    Instance,
    Rollout,
    RuleTemplate,
    Run,
    RunStatus,
    ScriptRef,
    ScriptResult,
    Strategy,
    TaskState,
    TypeTemplate,
    VersionArchive,
    VersionSet,
)

__version__ = "2.12.1"   # 与 pyproject.toml 保持一致

__all__ = ["__version__",
    "AuditEvent", "DeviceSelector", "DeviceTask", "Instance", "Rollout",
    "RuleTemplate", "Run", "RunStatus", "ScriptRef", "ScriptResult",
    "Strategy", "TaskState", "TypeTemplate", "VersionArchive", "VersionSet",
    "Framework", "AuditLog", "Store", "Daemon", "Executor", "ScriptRunner",
    "CallableRunner", "ErrorCode", "classify", "Notifier", "AuditNotifier",
    "LoggingNotifier", "WebhookNotifier", "NotifierChain", "VersionSetService",
    "ConfigWatcher", "DevicePlugin", "PluginRegistry", "Transport",
    "create_bundle", "inspect_bundle", "import_bundle", "validate_contract",
    "validate_script_dir", "load_simulation", "simulation_to_behavior",
    "InProcessTransport",
]

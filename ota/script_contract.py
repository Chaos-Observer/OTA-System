# -*- coding: utf-8 -*-
"""业务脚本接入契约 - 脚本由业务实现，框架只定义协议与回传结构。

业务方交付物：
  scripts/<set_id>/<version>/
    precheck / fetch_artifacts / build_manifest / apply_update /
    self_accept / handle_failure / handle_rollback   （可执行入口）
    script.yaml       脚本集元信息（ID/版本/逐文件哈希，YAML）
    simulation.yaml   可选：行为模拟描述，供框架在没有真脚本时模拟（YAML）

协议：入口从 stdin 读 JSON 上下文，向 stdout 写 JSON 结果。
回传字段以 config/rules.schema.yaml 的 script_result_schema 为准。
"""

import os
from typing import Dict, List, Optional

import yaml

from .errors import ErrorCode
from .rules import RuleTemplate

ENTRYPOINTS = [
    "precheck", "fetch_artifacts", "build_manifest", "apply_update",
    "self_accept", "handle_failure", "handle_rollback",
]
STAGE_ENTRIES = ["fetch_artifacts", "build_manifest", "apply_update"]
FINAL_ENTRY = "self_accept"

CONTEXT_FIELDS = [
    "instance_id", "run_id", "task_id", "device_id", "target_version",
    "script_version", "strategy", "manifest", "archive",
]
RESULT_FIELDS = ["task_id", "status", "timestamp", "nonce"]


def _launch_declared(path: str) -> bool:
    """入口是否声明了启动方式。**只看仓库内容，不看文件系统权限位。**

    为什么不能用 os.access(X_OK) 判断（v2.10.4 实测）：
      Windows 上 git 的 `core.filemode` 默认 false，提交时统一记成 100644，
      检出到 Linux 就没有可执行位。原实现在非 Windows 上要求 X_OK，于是同一份
      仓库在 Windows 全绿、在 Linux 全红 —— CI 的「业务脚本接入契约」步骤
      七个入口全部报「脚本入口不可执行」，而本地永远复现不出来（`os.name`
      把这条检查短路掉了）。可执行位是文件系统属性，不是仓库内容，不能作为
      接入契约的一部分。

    为什么 shebang 就够了：
      `ota.scripts._resolve_argv` 对 python 系列 shebang 一律用 `sys.executable`
      起进程，本就不需要可执行位；对带可执行位的文件则直接执行。所以"有
      shebang"与"有可执行位"在运行期是等价的启动声明。

    两端行为因此一致：Windows 与 Linux 都靠 shebang 判定，Linux 额外接受
    带可执行位的二进制/脚本。
    """
    if os.name != "nt" and os.access(path, os.X_OK):
        return True
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.readline().lstrip().startswith("#!")
    except OSError:
        return False


def validate_script_dir(path: str, rules: Optional[RuleTemplate] = None) -> List[str]:
    """校验脚本目录是否满足接入契约。返回错误列表。"""
    errors: List[str] = []
    if not os.path.isdir(path):
        return ["脚本目录不存在: " + path]
    required = ENTRYPOINTS
    if rules and rules.required_script_entrypoints:
        required = list(dict.fromkeys(required + list(rules.required_script_entrypoints)))
    for entry in required:
        p = os.path.join(path, entry)
        if not os.path.isfile(p):
            errors.append("缺少脚本入口: " + entry)
        elif not _launch_declared(p):
            errors.append("脚本入口既无可执行位也无 shebang，无法确定启动方式: "
                          + entry)
    meta = os.path.join(path, "script.yaml")
    if not os.path.isfile(meta):
        errors.append("缺少 script.yaml")
    else:
        try:
            with open(meta, "r", encoding="utf-8") as f:
                d = yaml.safe_load(f) or {}
            if not isinstance(d, dict):
                errors.append("script.yaml 必须是对象")
            else:
                for k in ("script_set_id", "script_version", "script_hash", "files"):
                    if k not in d:
                        errors.append("script.yaml 缺少字段: " + k)
        except (ValueError, OSError, yaml.YAMLError) as e:
            errors.append("script.yaml 无法解析: " + str(e))
    return errors


def load_simulation(path: str) -> Dict:
    """读取 simulation.yaml（JSON 兼容），不存在返回空。"""
    sim_file = os.path.join(path, "simulation.yaml")
    if not os.path.isfile(sim_file):
        return {}
    with open(sim_file, "r", encoding="utf-8") as f:
        d = yaml.safe_load(f) or {}
    if not isinstance(d, dict):
        raise ValueError("simulation.yaml 必须是对象")
    return d


def simulation_to_behavior(device_id: str, sim: Dict):
    """把 simulation.yaml 的行为描述转成 DeviceBehavior。"""
    from sim.device import DeviceBehavior
    return DeviceBehavior(
        device_id=device_id,
        hw_model=sim.get("hw_model", "robot-mcu-v2"),
        stage_delay=float(sim.get("stage_delay", 1.0)),
        precheck_reject=bool(sim.get("precheck_reject", False)),
        offline_until=float(sim.get("offline_until", -1)),
        fail_stage=sim.get("fail_stage", ""),
        fail_status=sim.get("fail_status", "FAILED"),
        fail_code=sim.get("fail_code", ErrorCode.UNKNOWN.value),
        accept_fail=bool(sim.get("accept_fail", False)),
        wrong_version=bool(sim.get("wrong_version", False)),
        mock_status=sim.get("mock_status", ""),
    )

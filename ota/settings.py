# -*- coding: utf-8 -*-
"""系统运行设置的读写（`config/settings.yaml`）。

为什么要有这个文件
------------------
v2.12.5 之前，「系统设置」页里只有两个输入框：Bearer Token 和操作者。这两个都
只存在标签页的 sessionStorage 里，关掉浏览器就没了，也跟系统行为无关。真正决定
系统能不能写、任务多久判死、审计怎么轮转的参数，全部只能靠 `ota serve --writable
--stale-after 120` 这类命令行参数传 —— 而本项目的部署形态是**机器人主控单机、
现场没有终端**。用户就此提出「用图形界面做设置」：命令行能配的东西，界面上也得
能配，否则运维等于每次都要上机敲命令。

三条硬约束
----------
1. **只放真的被代码读取的项。** 这是本项目反复踩的坑：写进文件却没人读，就是又
   一个"看着能改、其实改了没用"（v2.12.5 的删除按钮正是这个形态 —— 有按钮、
   有确认框、点下去 404）。所以下面每个键都必须能指到读取它的那一行代码，
   见 `_KEYS` 里的 `applied` 说明。

2. **缺文件、缺字段一律回落默认值。** 现场升级时不会把新的 settings.yaml 跟
   代码一起拷上去，老目录必须能照常启动。读不到就用内置默认值，不报错、不挡启动。

3. **写入必须原子。** `临时文件 + os.replace`：写一半断电留下半截 YAML，下一次
   启动就读不到设置，只能靠人上机改 —— 恰好是最需要界面的场景失去界面。

只读参数为什么不放这里
----------------------
`level`（节点层级）、`port`、`config_root`、`state_root` 都要在框架/HTTP 服务
构造时定死，运行期改只会出现"界面显示 L2、实际按 L1 跑"这种更糟的假象。它们
在设置页**只显示、注明如何改**，不提供输入框 —— 给一个改了不生效的输入框，
比不给更坏。
"""

import io
import os
import tempfile
from typing import Any, Dict, List, Tuple

import yaml

SETTINGS_FILE = "settings.yaml"

# 每个键：默认值 + 合法区间 + 「谁在读它」。
# applied 字段不是注释摆设：tests/test_settings.py 会检查这里声明的每个键在
# 代码里都真有读取点，防止新增一个键却忘了接线。
_KEYS = {
    "web.writable": {
        "default": False,
        "kind": "bool",
        "applied": "ota/web.py: WebState.writable（写操作门禁 _require_writable）",
        "desc": "允许写操作。等价于 serve --writable。关掉后界面只能查、不能改。",
        "restart": False,
    },
    "web.operator_default": {
        "default": "web",
        "kind": "str",
        "applied": "ota/web.py: GET settings 返回的 operator_default（前端操作者缺省值）",
        "desc": "审计里缺省的操作者名。请求里带了 operator 时以请求为准。",
        "restart": False,
    },
    "executor.stale_after": {
        "default": 0,
        "kind": "num",
        "lo": 0,
        "hi": 86400,
        "applied": "ota/engine.py: Framework.stale_after（心跳过期判死阈值）",
        "desc": "任务心跳超过这么多秒没有更新就判为失效；0 表示不判死。",
        "restart": False,
    },
    "audit.rotate_mb": {
        "default": 0,
        "kind": "num",
        "lo": 0,
        "hi": 10240,
        "applied": "ota/auditor.py: AuditLog.max_bytes（append 时检查轮转）",
        "desc": "audit.wal 超过多少 MB 切一段；0 表示不按大小轮转。",
        "restart": False,
    },
    "audit.rotate_events": {
        "default": 0,
        "kind": "num",
        "lo": 0,
        "hi": 10000000,
        "applied": "ota/auditor.py: AuditLog.max_events（段内事件数上限）",
        "desc": "每段最多多少条事件就切；0 表示不按条数轮转。",
        "restart": False,
    },
}


class SettingsError(Exception):
    """设置非法。带 HTTP 状态码，Web 层直接转成响应。"""

    def __init__(self, msg: str, code: int = 400):
        self.code = code
        self.msg = msg
        super().__init__(msg)


def settings_path(config_root: str) -> str:
    return os.path.join(config_root, SETTINGS_FILE)


def _flatten(doc: Dict, prefix: str = "") -> Dict[str, Any]:
    """把嵌套文档摊平成 `web.writable` 这种点号键。

    只摊平一层：settings.yaml 的结构就是 `段.键`，不做任意深度 ——
    结构越深，界面上越难做"改哪一项"的对应关系。
    """
    out: Dict[str, Any] = {}
    for k, v in (doc or {}).items():
        key = (prefix + "." + k) if prefix else str(k)
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        else:
            out[key] = v
    return out


def _nest(flat: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, val in flat.items():
        seg = key.split(".")
        if len(seg) != 2:
            raise SettingsError("设置键必须是 段.键 形式: %s" % key)
        out.setdefault(seg[0], {})[seg[1]] = val
    return out


def _coerce(key: str, val: Any) -> Any:
    spec = _KEYS[key]
    kind = spec["kind"]
    if kind == "bool":
        if isinstance(val, bool):
            return val
        raise SettingsError("%s 必须是 true/false" % key)
    if kind == "str":
        if not isinstance(val, str) or not val.strip():
            raise SettingsError("%s 必须是非空字符串" % key)
        return val.strip()
    if kind == "num":
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise SettingsError("%s 必须是数字" % key)
        n = int(val)
        if n < spec.get("lo", 0) or n > spec.get("hi", 10 ** 9):
            raise SettingsError("%s 超出范围 %s..%s: %s"
                                % (key, spec.get("lo", 0), spec.get("hi"), n))
        return n
    raise SettingsError("未知类型: %s" % kind)


def load_settings(config_root: str) -> Tuple[Dict[str, Any], List[str]]:
    """读设置，返回 (扁平化后的生效值, 问题清单)。

    文件不存在 → 全部用默认值，问题清单为空（这是正常情况，不是错误）。
    文件存在但解析失败 / 有未知键 / 某键非法 → 该键回落默认值，并把问题写进
    清单。**读侧永远不抛异常**：一个手写错的 settings.yaml 不该让整个服务起不来，
    但也不能假装没看见 —— 问题会显示在设置页上。
    """
    eff = {k: v["default"] for k, v in _KEYS.items()}
    problems: List[str] = []
    p = settings_path(config_root)
    if not os.path.isfile(p):
        return eff, problems
    try:
        with io.open(p, encoding="utf-8") as f:
            doc = yaml.safe_load(f) or {}
    except Exception as e:                       # YAML 语法坏了
        problems.append("%s 解析失败，全部使用默认值: %s" % (SETTINGS_FILE, e))
        return eff, problems
    if not isinstance(doc, dict):
        problems.append("%s 顶层必须是映射，全部使用默认值" % SETTINGS_FILE)
        return eff, problems
    flat = _flatten(doc)
    for key, val in flat.items():
        if key not in _KEYS:
            problems.append("未知设置项被忽略: %s（可用项见设置页）" % key)
            continue
        try:
            eff[key] = _coerce(key, val)
        except SettingsError as e:
            problems.append("%s，已回落默认值" % e.msg)
    return eff, problems


def normalize(patch: Dict[str, Any]) -> Dict[str, Any]:
    """按声明校验并转换界面传来的值，返回可直接落盘的扁平字典。

    单独抽出来是因为 Web 层在写盘**之前**要拿它做判断（只读模式下只允许把
    writable 打开），而那个判断必须基于"真正会变的值"，不是"提交了哪些字段" ——
    设置页会把整个表单一起提交，里面绝大多数项只是原样回传。
    """
    out: Dict[str, Any] = {}
    for key, val in (patch or {}).items():
        if key not in _KEYS:
            raise SettingsError("未知设置项: %s。可用: %s"
                                % (key, ", ".join(sorted(_KEYS))))
        out[key] = _coerce(key, val)
    return out


def defaults() -> Dict[str, Any]:
    return {k: v["default"] for k, v in _KEYS.items()}


def save_settings(config_root: str, patch: Dict[str, Any],
                  keep: Dict[str, Any] = None) -> Dict[str, Any]:
    """校验并写入设置。返回写入后的完整生效值。

    `patch` 只需要给要改的键（点号键），没给的沿用 `keep`（通常是 load 的结果），
    都没有则用默认值 —— 这样界面只提交被用户动过的那几项也不会把别的键清空。

    未知键**拒绝**而不是忽略：界面上本该没有这个入口，出现未知键说明前后端对不上，
    静默忽略会让"我改了但没生效"再次上演。
    """
    cur = dict(keep or {})
    cur.update(normalize(patch))
    for key, spec in _KEYS.items():
        cur.setdefault(key, spec["default"])

    p = settings_path(config_root)
    d = os.path.dirname(p) or "."
    os.makedirs(d, exist_ok=True)
    text = _render(cur)

    # 原子替换：同目录建临时文件再 os.replace，避免半截文件。
    fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".yaml", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return cur


def _render(cur: Dict[str, Any]) -> str:
    """生成人可读的 YAML（带注释）。刻意不用 yaml.dump —— 现场要看这个文件、
    要能 git diff，注释比机器格式重要。"""
    buf = [
        "# OTA 系统运行设置 —— 由 Web「系统设置」页维护，也可以直接编辑。",
        "# 改完保存即可生效（界面上改会立即生效）；键名与默认值见 ota/settings.py。",
        "",
        "web:",
        "  # 允许写操作。false 时界面只能查、不能改（等价于 serve 不带 --writable）。",
        "  writable: %s" % ("true" if cur["web.writable"] else "false"),
        "  # 审计里缺省的操作者名。",
        "  operator_default: %s" % _q(cur["web.operator_default"]),
        "",
        "executor:",
        "  # 心跳超过该秒数未更新即判失效；0 = 不判死。",
        "  stale_after: %s" % cur["executor.stale_after"],
        "",
        "audit:",
        "  # audit.wal 超过多少 MB 切段、每段最多多少条事件；0 = 不限制。",
        "  rotate_mb: %s" % cur["audit.rotate_mb"],
        "  rotate_events: %s" % cur["audit.rotate_events"],
        "",
    ]
    return "\n".join(buf)


def _q(s: str) -> str:
    """YAML 双引号标量。设置项只有短字符串，转义反斜杠与引号足够。"""
    return '"%s"' % str(s).replace("\\", "\\\\").replace('"', '\\"')


def describe() -> List[Dict[str, Any]]:
    """给界面用的键说明（顺序稳定，前端按此渲染表单）。"""
    return [{"key": k, "kind": v["kind"], "default": v["default"],
             "desc": v["desc"], "applied": v["applied"],
             "restart": v["restart"],
             "lo": v.get("lo"), "hi": v.get("hi")}
            for k, v in _KEYS.items()]

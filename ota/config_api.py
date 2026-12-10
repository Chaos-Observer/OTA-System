# -*- coding: utf-8 -*-
"""配置文件与脚本集的安全读写（Web 管理用）。

为什么要独立成模块：
    管理界面要能改规则、类型模板、实例、版本档、脚本文件，这些都是**磁盘上的
    文本文件**，改错一条就是一个不可用实例甚至一个跑不起来的切换单。如果把这些
    逻辑直接摊在 `web.py` 的路由分支里，路径校验、写前校验、备份、审计四件事会
    在十几个分支里各写一遍，很容易出现"某个分支忘了校验"。

    所以这里把四件事收敛成唯一入口：

      1. **路径白名单**：调用方只给 kind + 名字，从不给路径。名字按正则校验，
         禁止分隔符与 `..`，再用 realpath 兜底确认落在配置根之内。
      2. **写前校验**：先用 `ota.rules` 的加载器 + 校验器跑一遍，不通过就拒写。
         绝不出现"先写坏再报错"。
      3. **备份**：覆盖前把旧内容存到 `<state-root>/_config_backups/`，
         带时间戳与流水号。误改可以人工回滚，不需要翻 git。
      4. **审计**：每次写入产生一条 `config_file_saved` / `script_file_saved`
         审计事件，含内容哈希，可追溯"谁在什么时候把哪个文件改成了什么。

    设计边界：框架不解析脚本业务内容（见项目约定），所以脚本入口只做
    "能不能启动"的语法级检查，不判断业务正确性。
"""

import hashlib
import io
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from typing import Dict, List, Optional, Tuple

import yaml

from .rules import (ConfigError, load_archive, load_instance, load_rule_template,
                    load_type_template, validate_archive, validate_contract,
                    validate_instance, validate_type_template)
from .script_contract import ENTRYPOINTS, validate_script_dir

# 名字白名单：字母数字开头，允许 . _ -，最长 64。中文目录名不在允许范围，
# 因为脚本入口文件名是契约的一部分（固定七个英文名），配置名也应保持 ASCII。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 脚本集内的文件名允许下划线开头：Python 辅助模块习惯用 `_mock.py` / `_util.py`
# 这类前缀，随仓库发布的示例脚本集本身就有 `_mock.py`。
_FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")

# 单文件大小上限：配置与脚本都是文本，超过这个量级说明选错了文件。
MAX_FILE_BYTES = 2 << 20          # 2 MB
MAX_BACKUPS = 200                 # 备份目录最多保留的文件数
MAX_SET_FILES = 32                # 一个脚本集最多 9 个文件，留余量
MAX_UNPACKED_BYTES = 8 << 20      # zip 解压后总体积上限


class ConfigApiError(ValueError):
    """配置读写失败。带 HTTP 语义的状态码，便于 Web 层直接映射。"""

    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.msg = msg
        self.code = code


# ---------------------------------------------------------------- 路径与名字

def _check_name(name: str, what: str = "名称") -> str:
    """标识符白名单：只允许 ASCII 字母数字与 . _ -，拒绝路径穿越。"""
    if not isinstance(name, str) or not _NAME_RE.match(name) or ".." in name:
        raise ConfigApiError("%s 不合法（只允许字母数字与 ._-）: %r" % (what, name))
    return name


def _inside(base: str, target: str) -> bool:
    """target 是否落在 base 之内（已解析符号链接与 ..）。"""
    b = os.path.realpath(base)
    t = os.path.realpath(target)
    try:
        return os.path.commonpath([b, t]) == b
    except ValueError:      # Windows 上跨盘符会抛 ValueError
        return False


def _atomic_write_text(path: str, text: str) -> None:
    """写临时文件 + 原子替换，避免半截文件。

    与 `web.py` 里的同名函数同策略：临时名带 pid，`os.replace` 遇占用重试。
    放在这里是为了让配置写入不依赖 Web 层（CLI 批量导入也能复用）。
    """
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    last: Exception = OSError("replace 未执行")
    for _ in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last = exc
            time.sleep(0.01)
        except OSError as exc:
            last = exc
            break
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise last


# ---------------------------------------------------------------- 配置种类

# kind -> (子目录, 扩展名, 说明)。扩展名为空表示文件名就是完整名。
KINDS: Dict[str, Tuple[str, str, str]] = {
    "rules":     ("", ".yaml", "元规则模板（状态机、回传契约、脚本入口要求）"),
    "type":      ("types", ".yaml", "设备类型模板（工件格式、验签、前置条件）"),
    "instance":  ("instances", ".yaml", "实例定义（目标版本指针、策略、设备选择器）"),
    "manifest":  ("manifests", ".json", "版本档清单（不可变发布物）"),
}


def _kind_dir(config_root: str, kind: str) -> str:
    if kind not in KINDS:
        raise ConfigApiError("未知配置类型: %r" % kind)
    sub = KINDS[kind][0]
    return os.path.join(config_root, sub) if sub else config_root


def resolve(config_root: str, kind: str, name: str) -> str:
    """把 (kind, name) 解析成绝对路径，越界即拒绝。

    name 可以带扩展名也可以不带：`mcu_firmware` 与 `mcu_firmware.yaml` 等价。
    rules 例外 —— 文件名固定为 `rules.schema.yaml`，只接受空 name。
    """
    if kind not in KINDS:
        raise ConfigApiError("未知配置类型: %r" % kind)
    sub, ext, _ = KINDS[kind]
    if kind == "rules":
        if name not in ("", None, "rules", "rules.schema"):
            raise ConfigApiError("规则模板文件名固定为 rules.schema.yaml")
        fname = "rules.schema.yaml"
    else:
        base = _check_name(name)
        if ext and base.endswith(ext):
            base = base[: -len(ext)]
        fname = base + ext
    base_dir = _kind_dir(config_root, kind)
    target = os.path.join(base_dir, fname)
    if not _inside(base_dir, target):
        raise ConfigApiError("路径越界: %r" % name)
    return target


def list_config_files(config_root: str) -> List[Dict]:
    """列出全部可管理的配置文件。"""
    out: List[Dict] = []
    for kind, (sub, ext, desc) in KINDS.items():
        d = _kind_dir(config_root, kind)
        if not os.path.isdir(d):
            if kind == "rules":
                out.append({"kind": kind, "name": "rules", "desc": desc,
                            "exists": False, "size": 0, "path": "rules.schema.yaml"})
            continue
        files = sorted(f for f in os.listdir(d) if f.endswith(ext))
        if kind == "rules":
            files = ["rules.schema.yaml"] if os.path.isfile(
                os.path.join(d, "rules.schema.yaml")) else []
        for f in files:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, config_root).replace("\\", "/")
            out.append({"kind": kind, "name": f[: -len(ext)] if kind != "rules" else "rules",
                        "file": f, "desc": desc, "exists": True,
                        "size": os.path.getsize(p), "path": rel,
                        "mtime": int(os.path.getmtime(p))})
    return out


def read_config(config_root: str, kind: str, name: str) -> Dict:
    """读单个配置文件内容。"""
    path = resolve(config_root, kind, name)
    if not os.path.isfile(path):
        raise ConfigApiError("配置文件不存在: " + os.path.basename(path), 404)
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ConfigApiError("文件过大（上限 %d 字节）" % MAX_FILE_BYTES, 413)
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    return {"kind": kind, "name": name, "path": os.path.relpath(path, config_root),
            "content": content, "size": os.path.getsize(path),
            "mtime": int(os.path.getmtime(path)),
            "hash": "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]}


# ---------------------------------------------------------------- 校验

def _yaml_msg(e: Exception) -> str:
    """把 YAML 异常压成一行可读文本。

    `yaml.YAMLError` 直接继承 `Exception`（不是 ValueError），所以「只 catch
    ValueError」的写法会让配置里写错一个缩进就变成 500 内部错误 —— 用户看到的是
    堆栈而不是"第几行错了"。这里统一转换，并保留行号。
    """
    mark = getattr(e, "problem_mark", None)
    problem = getattr(e, "problem", None) or str(e)
    if mark is not None:
        return "第 %d 行第 %d 列: %s" % (mark.line + 1, mark.column + 1, problem)
    return problem


def validate_content(config_root: str, kind: str, name: str,
                     content: str) -> Tuple[List[str], Optional[str], List[str]]:
    """在**不落盘**的前提下校验内容。返回 (errors, 派生标识, warnings)。

    errors 拒绝写入，warnings 只提示。为什么要把两者分开：

      * 类型模板的文件名**必须**等于 type_id —— instance 靠 `types/<type_id>.yaml`
        找模板，名字不匹配就是引用断裂，必须拦。
      * 实例与版本档的文件名与 instance_id / version 只是人为约定，框架运行时
        不看文件名（一切都是按内容里的 id 索引）。而既有部署里 `robot-mcu-v2.yaml`
        的 instance_id 就是 `inst-robot-mcu-v2` —— 把它做成硬拦截，等于界面上
        这个文件永远存不下去。所以降级为提示。

    v2.11 修正的缺陷：早先 instance 分支写成 `errors = validate_instance(...)`，
    把上一句刚 append 的命名检查结果整个覆盖掉 —— 检查代码在，但从未生效。
    这类"写了但不起作用"的检查比没有检查更危险，因为它会让人以为已经挡住了。
    现在的写法是 `errors = errors + [...]`，任何分支都不允许覆盖前序结果。

    临时文件放在系统临时目录而不是配置目录：`_reload_config` 与 `config_paths`
    都是"扫描目录里所有 .yaml"，早先放在配置目录里的 `.validate-*.yaml` 会被
    并发请求当成真实配置加载一遍。
    """
    target = resolve(config_root, kind, name)
    ext = KINDS[kind][1] or ".yaml"
    tmpdir = tempfile.mkdtemp(prefix="ota_validate_")
    tmp = os.path.join(tmpdir, "content" + ext)
    errors: List[str] = []
    warns: List[str] = []
    ident: Optional[str] = None
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        rules = load_rule_template(os.path.join(config_root, "rules.schema.yaml")) \
            if kind != "rules" else None
        if kind == "rules":
            rr = load_rule_template(tmp)
            errors = validate_contract(rr)
            ident = rr.rule_version
        elif kind == "type":
            tt = load_type_template(tmp)
            ident = tt.type_id
            if rules is not None:
                errors = validate_type_template(tt, rules)
            # 文件名必须与 type_id 一致：instance 靠 types/<type_id>.yaml 找模板
            stem = os.path.basename(target)[: -len(".yaml")]
            if tt.type_id != stem:
                errors = errors + ["type_id(%s) 与文件名(%s) 不一致"
                                   % (tt.type_id, stem)]
        elif kind == "instance":
            inst = load_instance(tmp)
            ident = inst.instance_id
            tt_path = os.path.join(config_root, "types", inst.type_id + ".yaml")
            if not os.path.isfile(tt_path):
                errors = ["类型模板不存在: " + inst.type_id]
            elif rules is not None:
                errors = validate_instance(inst, load_type_template(tt_path), rules)
            stem = os.path.basename(target)[: -len(".yaml")]
            if inst.instance_id != stem:
                warns.append("instance_id(%s) 与文件名(%s) 不一致（运行不受影响，"
                             "仅提示统一命名）" % (inst.instance_id, stem))
        elif kind == "manifest":
            arc = load_archive(tmp)
            ident = "%s/%s" % (arc.version_set_id, arc.version)
            tt_path = os.path.join(config_root, "types", arc.type_id + ".yaml")
            if not os.path.isfile(tt_path):
                errors = ["类型模板不存在: " + arc.type_id]
            else:
                errors = validate_archive(arc, load_type_template(tt_path))
            stem = os.path.basename(target)[: -len(".json")]
            if "%s-%s" % (arc.type_id, arc.version) != stem:
                warns.append("文件名(%s.json)与 type_id-version(%s-%s) 不一致"
                             % (stem, arc.type_id, arc.version))
    except ConfigError as e:
        errors = [str(e)]
    except yaml.YAMLError as e:
        errors = ["YAML 解析失败: " + _yaml_msg(e)]
    except (ValueError, KeyError, TypeError) as e:
        errors = ["解析失败: %s" % e]
    except OSError as e:
        errors = ["无法写入校验用临时文件: %s" % e]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return errors, ident, warns


# ---------------------------------------------------------------- 写入

def _backup_root(state_root: str) -> str:
    """备份目录。state_root 为空时落到系统临时目录。

    绝不回退到相对路径 `.ota-state`：那等于"相对当前工作目录"，一个忘了传
    state_root 的调用方就会在仓库根目录悄悄建出 `.ota-state/_config_backups`
    —— v2.11 就踩过这次：`create_script_set` 没把 state_root 往下传，跑一次
    网页端验证就在项目根目录多出一个状态目录。
    """
    if state_root:
        return os.path.join(state_root, "_config_backups")
    return os.path.join(tempfile.gettempdir(), "ota_config_backups")


def _backup(path: str, state_root: str, kind: str) -> Optional[str]:
    """覆盖前备份旧文件。返回备份路径（无旧文件时返回 None）。"""
    if not os.path.isfile(path):
        return None
    root = _backup_root(state_root)
    os.makedirs(root, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = "%s-%s-%s" % (stamp, kind, os.path.basename(path))
    target = os.path.join(root, base)
    n = 1
    while os.path.exists(target):
        target = os.path.join(root, "%s-%d" % (base, n))
        n += 1
    shutil.copy2(path, target)
    _prune_backups(root)
    return target


def _prune_backups(root: str) -> None:
    """备份目录按数量上限清理，避免自己变成新的膨胀源。"""
    try:
        files = [os.path.join(root, f) for f in os.listdir(root)
                 if os.path.isfile(os.path.join(root, f))]
    except OSError:
        return
    if len(files) <= MAX_BACKUPS:
        return
    files.sort(key=lambda p: os.path.getmtime(p))
    for p in files[: len(files) - MAX_BACKUPS]:
        try:
            os.remove(p)
        except OSError:
            pass


def write_config(config_root: str, kind: str, name: str, content: str,
                 state_root: str = "", allow_create: bool = False) -> Dict:
    """校验并保存配置。校验不通过直接抛错，不落盘。

    返回 {path, hash, backup, ident, created}。
    """
    if not isinstance(content, str) or not content.strip():
        raise ConfigApiError("内容为空")
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise ConfigApiError("内容过大（上限 %d 字节）" % MAX_FILE_BYTES, 413)

    target = resolve(config_root, kind, name)
    exists = os.path.isfile(target)
    if not exists and not allow_create:
        raise ConfigApiError("配置文件不存在（新建需显式允许）: "
                             + os.path.basename(target), 404)

    errors, ident, warns = validate_content(config_root, kind, name, content)
    if errors:
        raise ConfigApiError("校验未通过：" + "; ".join(errors))

    backup = _backup(target, state_root, kind)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    _atomic_write_text(target, content)
    return {
        "kind": kind, "name": name,
        "path": os.path.relpath(target, config_root).replace("\\", "/"),
        "hash": "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:16],
        "backup": os.path.basename(backup) if backup else "",
        "ident": ident or "", "created": not exists,
        "warnings": warns,
    }


def delete_config(config_root: str, kind: str, name: str,
                  state_root: str = "") -> Dict:
    """删除配置文件（先备份）。rules 不允许删除 —— 没有它整个框架起不来。"""
    if kind == "rules":
        raise ConfigApiError("元规则模板不能删除")
    target = resolve(config_root, kind, name)
    if not os.path.isfile(target):
        raise ConfigApiError("配置文件不存在", 404)
    backup = _backup(target, state_root, kind)
    os.remove(target)
    return {"deleted": os.path.basename(target),
            "backup": os.path.basename(backup) if backup else ""}


# ---------------------------------------------------------------- 脚本集

def scripts_root(config_root: str) -> str:
    """脚本集根目录。默认在 config 下，与脚本引用里的 script_dir 相对路径对应。"""
    return os.path.join(config_root, "scripts")


def _script_dir(config_root: str, set_id: str, version: str) -> str:
    _check_name(set_id, "脚本集 ID")
    _check_name(version, "脚本版本")
    base = scripts_root(config_root)
    d = os.path.join(base, set_id, version)
    if not _inside(base, d):
        raise ConfigApiError("脚本目录越界")
    return d


SCRIPT_META = "script.yaml"
SCRIPT_SIM = "simulation.yaml"


def script_file_ok(filename: str) -> bool:
    """脚本集内允许访问的文件名。

    不只七个入口。脚本集里出现 `_mock.py` 这类辅助模块是常态 —— 随仓库发布的
    示例脚本集 `config/scripts/example-mcu/1.0.0/` 本身就有 `_mock.py`，入口脚本
    还 `from _mock import main`。只放行七个入口会让「管理脚本」变成只能管一半：
    入口看得见、它依赖的模块看不见。

    安全性由命名规则保证，而不是靠列举：ASCII 字母数字开头、只允许 `. _ -`、
    禁止 `..`，最终路径永远是 `<scripts>/<set>/<version>/<合法文件名>`。
    """
    if filename in ENTRYPOINTS or filename in (SCRIPT_META, SCRIPT_SIM):
        return True
    return bool(_FILE_RE.match(filename)) and ".." not in filename


def list_script_sets(config_root: str) -> List[Dict]:
    """列出全部脚本集，并带上契约校验结果。

    目录结构固定为 `scripts/<set_id>/<version>/`。缺一层就跳过 —— 这里不猜，
    猜错会让界面上出现"看起来能用其实不能用"的条目。
    """
    base = scripts_root(config_root)
    out: List[Dict] = []
    if not os.path.isdir(base):
        return out
    for set_id in sorted(os.listdir(base)):
        sdir = os.path.join(base, set_id)
        if not os.path.isdir(sdir) or not _NAME_RE.match(set_id):
            continue
        for version in sorted(os.listdir(sdir)):
            vdir = os.path.join(sdir, version)
            if not os.path.isdir(vdir) or not _NAME_RE.match(version):
                continue
            errors = validate_script_dir(vdir)
            meta: Dict = {}
            meta_path = os.path.join(vdir, SCRIPT_META)
            if os.path.isfile(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = yaml.safe_load(f) or {}
                    if not isinstance(meta, dict):
                        meta = {}
                except (OSError, yaml.YAMLError):
                    # 元数据坏了不影响列目录 —— 界面正是要显示"这里坏了"
                    meta = {}
            entries = []
            for e in ENTRYPOINTS:
                p = os.path.join(vdir, e)
                entries.append({"name": e, "exists": os.path.isfile(p),
                                "size": os.path.getsize(p) if os.path.isfile(p) else 0})
            known = set(ENTRYPOINTS) | {SCRIPT_META, SCRIPT_SIM}
            extra = [{"name": f, "size": os.path.getsize(os.path.join(vdir, f))}
                     for f in sorted(os.listdir(vdir))
                     if f not in known and os.path.isfile(os.path.join(vdir, f))
                     and _FILE_RE.match(f)]
            out.append({
                "set_id": set_id, "version": version,
                "dir": os.path.relpath(vdir, config_root).replace("\\", "/"),
                "script_set_id": meta.get("script_set_id", ""),
                "script_version": meta.get("script_version", ""),
                "script_hash": meta.get("script_hash", ""),
                "has_meta": os.path.isfile(meta_path),
                "has_sim": os.path.isfile(os.path.join(vdir, SCRIPT_SIM)),
                "entrypoints": entries, "extra": extra,
                "errors": errors, "ok": not errors,
            })
    return out


def read_script_file(config_root: str, set_id: str, version: str,
                     filename: str) -> Dict:
    """读脚本集里的单个文件。入口、元数据与辅助模块都允许。"""
    d = _script_dir(config_root, set_id, version)
    if not script_file_ok(filename):
        raise ConfigApiError("不允许访问该文件: %r" % filename, 403)
    path = os.path.join(d, filename)
    if not _inside(d, path) or not os.path.isfile(path):
        raise ConfigApiError("文件不存在: " + filename, 404)
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ConfigApiError("文件过大", 413)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    return {"set_id": set_id, "version": version, "filename": filename,
            "content": content, "size": os.path.getsize(path),
            "hash": "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]}


def check_script_set(config_root: str, set_id: str, version: str,
                     rules=None) -> Dict:
    """按接入契约校验脚本集（静态，不执行任何脚本）。

    与 `list_script_sets` 内的校验共用 `validate_script_dir`，区别是这里**可以带
    元规则模板** —— 模板里的 `required_script_entrypoints` 会追加到必需入口清单，
    `ota script-check` 走的就是这条路。Web 的列表接口不带 rules（它要快、要能列出
    坏掉的目录），所以单开这个入口给"我要认真校验一下"的场景。
    """
    d = _script_dir(config_root, set_id, version)
    if not os.path.isdir(d):
        raise ConfigApiError("脚本集不存在: %s/%s" % (set_id, version), 404)
    errors = validate_script_dir(d, rules)
    return {"set_id": set_id, "version": version, "ok": not errors,
            "errors": errors, "rules_applied": rules is not None,
            "path": os.path.basename(os.path.dirname(d.rstrip(os.sep))) + "/" +
                    os.path.basename(d.rstrip(os.sep))}


def selftest_script_set(config_root: str, set_id: str, version: str,
                        rules=None, timeout_sec: int = 30) -> Dict:
    """真实起子进程跑七个入口，校验回传契约（`ota script-selftest` 的 Web 版）。

    安全边界说明：这会**执行**脚本集里的代码。Web 本来就能上传 zip 脚本集（等于把
    代码放进状态目录），再执行它不增加新的攻击面；因此本入口与其它写接口一样要求
    `--writable`，不额外加固。超时按入口计，调用方需把总耗时算成
    `7 x timeout_sec`。
    """
    from .script_selftest import selftest_script_dir
    d = _script_dir(config_root, set_id, version)
    if not os.path.isdir(d):
        raise ConfigApiError("脚本集不存在: %s/%s" % (set_id, version), 404)
    r = selftest_script_dir(d, rules, timeout_sec=int(timeout_sec))
    r["set_id"] = set_id
    r["version"] = version
    r["rules_applied"] = rules is not None
    return r


def _check_entry_syntax(filename: str, content: str) -> List[str]:
    """能判定为 Python 的文件做语法检查。

    判定依据有两个：扩展名是 `.py`，或首行有 `#!` 且解释器是 python 系。
    框架不判断业务逻辑，但"写进去一个缩进错的 Python"应该当场拒绝 —— 否则要等到
    真跑切换单才发现，代价是一次失败的 OTA。非 Python 的自定义入口（shell、编译
    产物）不做任何假设，原样放行。
    """
    is_py = filename.endswith(".py")
    first = content.lstrip().splitlines()[0] if content.strip() else ""
    if first.startswith("#!"):
        interp = first[2:].split()[:1]
        name = os.path.basename(interp[0]).lower() if interp else ""
        if name not in ("python", "python3", "python2", "env"):
            return []
    elif not is_py:
        return []
    try:
        compile(content, filename, "exec")
        return []
    except SyntaxError as e:
        return ["Python 语法错误: 第 %s 行 %s" % (e.lineno, e.msg)]


def write_script_file(config_root: str, set_id: str, version: str, filename: str,
                      content: str, state_root: str = "",
                      allow_create: bool = False) -> Dict:
    """保存脚本集里的单个文件，写前做语法/契约校验。"""
    d = _script_dir(config_root, set_id, version)
    if not script_file_ok(filename):
        raise ConfigApiError("不允许写入该文件: %r" % filename, 403)
    if not isinstance(content, str) or not content.strip():
        raise ConfigApiError("内容为空")
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise ConfigApiError("内容过大（上限 %d 字节）" % MAX_FILE_BYTES, 413)

    path = os.path.join(d, filename)
    if not _inside(d, path):
        raise ConfigApiError("路径越界")
    exists = os.path.isfile(path)
    if not exists and not allow_create:
        raise ConfigApiError("脚本文件不存在（新建需显式允许）: " + filename, 404)

    errors: List[str] = []
    if filename == SCRIPT_META:
        try:
            meta = yaml.safe_load(content) or {}
            if not isinstance(meta, dict):
                errors.append("script.yaml 必须是对象")
            else:
                for k in ("script_set_id", "script_version", "script_hash", "files"):
                    if k not in meta:
                        errors.append("script.yaml 缺少字段: " + k)
        except yaml.YAMLError as e:
            errors.append("script.yaml 解析失败: " + _yaml_msg(e))
    elif filename == SCRIPT_SIM:
        try:
            sim = yaml.safe_load(content) or {}
            if not isinstance(sim, dict):
                errors.append("simulation.yaml 必须是对象")
        except yaml.YAMLError as e:
            errors.append("simulation.yaml 解析失败: " + _yaml_msg(e))
    elif filename in ENTRYPOINTS or filename.endswith(".py"):
        errors = _check_entry_syntax(filename, content)
    if errors:
        raise ConfigApiError("校验未通过：" + "; ".join(errors))

    backup = _backup(path, state_root, "script-" + filename)
    os.makedirs(d, exist_ok=True)
    # 脚本集内全部是文本文件（入口、元数据、辅助模块），一律按文本原子写。
    # 早先这里按"入口/配置走文本、其余走二进制"分叉，结果 `_mock.py` 这类
    # 辅助模块落到 `open(path,"wb").write(str)` 上直接 TypeError —— 分叉的依据
    # 是文件名而不是内容类型，本来就撑不住。
    _atomic_write_text(path, content)

    # 写完再按整目录校验一次：入口齐全性只有看整目录才知道
    dir_errors = validate_script_dir(d) if filename in ENTRYPOINTS else []
    return {
        "set_id": set_id, "version": version, "filename": filename,
        "path": os.path.relpath(path, config_root).replace("\\", "/"),
        "hash": "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:16],
        "backup": os.path.basename(backup) if backup else "",
        "created": not exists,
        "dir_errors": dir_errors,
    }


def create_script_set(config_root: str, set_id: str, version: str,
                      meta: str = "", sim: str = "", state_root: str = "") -> Dict:
    """新建一个脚本集目录并写入可选元数据。入口文件由调用方逐个填。

    不预先创建七个空入口：空文件会让 "校验通过" 变得没有意义（有文件但不做事）。
    校验器会如实报告缺哪些入口，界面据此提示。
    """
    d = _script_dir(config_root, set_id, version)
    if os.path.isdir(d):
        raise ConfigApiError("脚本集已存在: %s/%s" % (set_id, version), 409)
    os.makedirs(d, exist_ok=True)
    written = []
    for filename, content in ((SCRIPT_META, meta), (SCRIPT_SIM, sim)):
        if not content:
            continue
        try:
            write_script_file(config_root, set_id, version, filename, content,
                              state_root=state_root, allow_create=True)
            written.append(filename)
        except ConfigApiError:
            shutil.rmtree(d, ignore_errors=True)
            raise
    return {"set_id": set_id, "version": version,
            "dir": os.path.relpath(d, config_root).replace("\\", "/"),
            "written": written,
            "missing": [e for e in ENTRYPOINTS
                        if not os.path.isfile(os.path.join(d, e))]}


def delete_script_set(config_root: str, set_id: str, version: str,
                      force: bool = False) -> Dict:
    """删除一个脚本集版本目录（整目录）。

    与删配置文件不同，这里**必须**先确认没有实例引用它 —— 脚本集是切换单执行的
    依据，删掉一个在用的版本，下一次执行会以 SCRIPT_NOT_FOUND 失败，而现场往往
    是几小时后才发现。所以默认拒绝，且报出引用它的实例清单，由人来决定。

    force=True 只用于"我已经把实例改指向别处"的场景，仍然会报出引用清单
    （写进返回值），不静默通过。
    """
    d = _script_dir(config_root, set_id, version)
    if not os.path.isdir(d):
        raise ConfigApiError("脚本集不存在: %s/%s" % (set_id, version), 404)
    refs = _script_refs(config_root, set_id, version)
    if refs and not force:
        raise ConfigApiError(
            "脚本集正被实例引用，不能删除：%s。改指向别的版本后重试，或确认无误后强制删除。"
            % ", ".join(refs), 409)
    # 先统计，方便审计里留下"删掉了什么"
    files = []
    for base, _dirs, names in os.walk(d):
        for n in names:
            files.append(os.path.relpath(os.path.join(base, n), d).replace("\\", "/"))
    # 不能 ignore_errors=True：它在 Windows 上会因为"目录非空/文件被占"静默失败，
    # 于是接口返回 200「已删除」而目录还在 —— 实测踩到过，用户以为删了、下次
    # 上传还撞名。删完必须复核，删不掉就如实报错。
    try:
        shutil.rmtree(d)
    except OSError as e:
        raise ConfigApiError("删除目录失败（可能有进程正在使用）: %s" % e, 409)
    if os.path.isdir(d):
        raise ConfigApiError("删除后目录仍存在: %s" % os.path.relpath(d, config_root), 500)
    # 顺手清掉空的父目录（<root>/scripts/<set_id>），否则删完版本还留个空壳，
    # 列表里看不到它，但目录树里一直有。
    parent = os.path.dirname(d)
    try:
        if os.path.isdir(parent) and not os.listdir(parent):
            os.rmdir(parent)
    except OSError:
        pass
    return {"set_id": set_id, "version": version,
            "dir": os.path.relpath(d, config_root).replace("\\", "/"),
            "files": sorted(files), "referenced_by": refs}


def _script_refs(config_root: str, set_id: str, version: str) -> List[str]:
    """扫描配置目录里引用了该脚本集的实例。只读 YAML，不依赖运行库 ——
    删除是配置层操作，不该要求状态库在线。"""
    import yaml
    out: List[str] = []
    d = os.path.join(config_root, "instances")
    if not os.path.isdir(d):
        return out
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".yaml"):
            continue
        try:
            with io.open(os.path.join(d, fn), encoding="utf-8") as f:
                doc = yaml.safe_load(f) or {}
        except Exception:
            continue
        ref = doc.get("script_ref") or {}
        if ref.get("script_set_id") == set_id and \
                str(ref.get("script_version") or "") == str(version):
            out.append(str(doc.get("instance_id") or fn[:-5]))
    return out


_SHEBANG = {".py": "#!/usr/bin/env python3", ".sh": "#!/bin/sh"}


def _canonical_entry(base: str, content: str) -> Tuple[str, str, str]:
    """把「用户手里的文件名」规范成「框架契约名」。返回 (落盘名, 内容, 说明)。

    为什么需要这一步
    ----------------
    框架的入口契约是**无扩展名**的文件名（`precheck`、`apply_update`），而
    真实工程里这些脚本几乎都叫 `precheck.py`。实测验过：直接导入 `precheck.py`
    会写进目录，但 `validate_script_dir` 逐个找 `precheck` 找不到，报"缺七个入口" ——
    用户会认为"我明明都选了"。

    第二道坎是可执行位。Windows 上没有 chmod +x 这回事，框架靠 **shebang**
    判断怎么启动（`_launch_declared`）；而一块刚从 IDE 里存出来的 `.py` 通常
    没有 shebang。所以按扩展名补一行。

    只对"扩展名去掉后正好是契约入口名"的文件生效：
      `precheck.py`  -> `precheck`（补 python shebang）
      `apply_update.sh` -> `apply_update`（补 sh shebang）
      `_helper.py`   -> 原样保留（辅助模块，不是入口）
    已经叫 `precheck` 的不动 —— 它可能本来就是带 shebang 的脚本。
    """
    for ext, line in _SHEBANG.items():
        if not base.endswith(ext):
            continue
        stem = base[:-len(ext)]
        if stem not in ENTRYPOINTS:
            return base, content, ""
        body = content if content.endswith("\n") else content + "\n"
        if body.lstrip("\ufeff").startswith("#!"):
            return stem, body, "%s → %s（已带 shebang）" % (base, stem)
        return stem, line + "\n" + body, "%s → %s（补了 %s）" % (base, stem, line)
    return base, content, ""


def import_script_files(config_root: str, set_id: str, version: str,
                        files: List[Dict], state_root: str = "",
                        overwrite: bool = False) -> Dict:
    """从"用户选中的一批文件"导入脚本集（不必先打包成 zip）。

    为什么需要这条路
    ----------------
    zip 上传要求用户先把七个入口打包 —— 在 Windows 资源管理器里做这件事是
    "全选 → 右键 → 压缩"，而压缩工具常常多套一层目录、或把隐藏文件带进去，
    于是"明明传了"却提示缺入口。用户的心智是"我有这几个脚本文件，选进来"，
    界面就该接受这个形状。

    与 zip 的关系
    -------------
    **走完全相同的白名单与落盘逻辑**（`script_file_ok` / 九个契约文件 /
    .py/.sh 辅助模块 / 体积上限 / 覆盖检查）。两条入口如果各写一套判断，
    就会出现"zip 能过、多选不能过"的荒谬差异 —— 本项目已经把"两份清单"
    踩过好几次。

    与 zip 的差别只有两处，都是"少了一层包装"带来的：
      1. 没有目录结构，所以不存在 zip-slip：文件名直接校验，路径永远由
         set_id/version + 合法文件名决定。
      2. 每个文件自带原文，不需要解压，所以没有压缩炸弹。
    """
    known = set(ENTRYPOINTS) | {SCRIPT_META, SCRIPT_SIM}
    if not isinstance(files, list) or not files:
        raise ConfigApiError("没有选中任何文件")
    if len(files) > MAX_SET_FILES:
        raise ConfigApiError("文件过多（上限 %d 个）" % MAX_SET_FILES, 413)

    d = _script_dir(config_root, set_id, version)
    picked: Dict[str, str] = {}
    skipped: List[str] = []
    renamed: List[str] = []
    total = 0
    for item in files:
        if not isinstance(item, dict):
            raise ConfigApiError("files 的每一项必须是对象")
        raw = str(item.get("name") or "").replace("\\", "/")
        parts = [x for x in raw.split("/") if x not in ("", ".")]
        # 浏览器给的 name 理论上是纯文件名，但拖拽目录上传时可能带相对路径。
        # 带 `..` 的一律整条拒绝并报告，不"取 basename 后照收"。
        if ".." in parts or raw.startswith("/") or (parts and ":" in parts[0]):
            skipped.append(raw)
            continue
        base = parts[-1] if parts else ""
        if not script_file_ok(base) or not (
                base in known or base.endswith((".py", ".sh"))):
            skipped.append(base or raw)
            continue
        content = item.get("content")
        if not isinstance(content, str):
            raise ConfigApiError("文件 %s 的内容不是文本" % base)
        # 入口名规范化：`precheck.py` -> `precheck` 并补 shebang。
        # 不做这一步，用户选了一堆脚本，框架却报"缺七个入口"。
        base, content, note = _canonical_entry(base, content)
        if note:
            renamed.append(note)
        size = len(content.encode("utf-8"))
        if size > MAX_FILE_BYTES:
            raise ConfigApiError("文件过大: " + base, 413)
        total += size
        if total > MAX_UNPACKED_BYTES:
            raise ConfigApiError("总体积超限（上限 %d 字节）" % MAX_UNPACKED_BYTES, 413)
        if base in picked:
            # 同名两份内容不同时不能默默取后者：用户不知道哪个生效。
            # 规范化之后更容易撞名（precheck 与 precheck.py 同时选中）。
            raise ConfigApiError("选中的文件里有重名（规范化后）: " + base)
        picked[base] = content

    if not picked:
        raise ConfigApiError("没有可识别的文件（需要七个入口或 "
                             "script.yaml / simulation.yaml）")

    existed = sorted(f for f in picked if os.path.isfile(os.path.join(d, f)))
    if existed and not overwrite:
        raise ConfigApiError("已存在同名文件（需显式覆盖）: " + ", ".join(existed), 409)

    created_dir = not os.path.isdir(d)
    os.makedirs(d, exist_ok=True)
    written: List[str] = []
    rejected: List[str] = []
    for fname in sorted(picked):
        try:
            write_script_file(config_root, set_id, version, fname, picked[fname],
                              state_root=state_root, allow_create=True)
        except ConfigApiError as e:
            rejected.append("%s: %s" % (fname, e.msg))
            continue
        written.append(fname)
    if not written:
        if created_dir:
            shutil.rmtree(d, ignore_errors=True)
        raise ConfigApiError("导入失败：" + "; ".join(rejected))

    return {"set_id": set_id, "version": version,
            "dir": os.path.relpath(d, config_root).replace("\\", "/"),
            "written": written, "rejected": rejected, "skipped": skipped,
            "renamed": renamed,
            "missing": [e for e in ENTRYPOINTS
                        if not os.path.isfile(os.path.join(d, e))],
            "errors": validate_script_dir(d)}


def import_script_zip(config_root: str, set_id: str, version: str, data: bytes,
                      state_root: str = "", overwrite: bool = False) -> Dict:
    """从 zip 内容导入一个脚本集目录。

    上传是这类系统里最容易被拿来做坏事的入口，所以这里的约束比其它接口更硬：

      * **不按 zip 内部路径落盘**。只取每个条目的 basename，并要求它属于
        「七入口 + script.yaml + simulation.yaml」这个固定集合。既然落盘路径
        完全由 set_id/version 与白名单文件名决定，就不存在 zip-slip
        （`../../etc/passwd` 这种条目会被 basename 取成 `passwd`，然后因为不在
        白名单里被丢掉）。
      * 拒绝符号链接条目 —— 解压出来的链接可能指向目录外。
      * 限制条目数与解压总体积，避免压缩炸弹。
      * 已存在的同名文件默认拒绝，需显式 overwrite。

    为什么支持 zip 而不是只做单文件编辑：一个脚本集有 7 个入口 + 2 个元数据，
    在网页里逐个新建粘贴是九次操作，且很容易漏掉 `handle_rollback`。
    """
    d = _script_dir(config_root, set_id, version)
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as e:
        raise ConfigApiError("不是合法的 zip 文件: %s" % e)

    known = set(ENTRYPOINTS) | {SCRIPT_META, SCRIPT_SIM}
    picked: Dict[str, bytes] = {}
    skipped: List[str] = []
    total = 0
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_SET_FILES:
            raise ConfigApiError("zip 内文件过多（上限 %d 个）" % MAX_SET_FILES, 413)
        for info in infos:
            raw = info.filename.replace("\\", "/")
            parts = [x for x in raw.split("/") if x not in ("", ".")]
            # 含 `..` 段、绝对路径或盘符的条目整条拒绝（不是"取 basename 后照收"）：
            # 取 basename 已经能防住越界写，但一个刻意写了 `../../` 的包本身就该被
            # 整条丢掉并如实报告，而不是把它的内容当正常文件放进来。
            if ".." in parts or raw.startswith("/") or ":" in parts[0]:
                skipped.append(raw)
                continue
            base = parts[-1] if parts else ""
            # 上传比手工编辑更需要收口：手工编辑时人看得见自己写的是哪个名字，
            # 上传时 zip 里可能混着 README、日志、甚至压缩包自身。这里只接受
            # 契约里的九个文件与可执行的辅助模块（.py/.sh），其余跳过并如实报告。
            if not script_file_ok(base) or not (
                    base in known or base.endswith((".py", ".sh"))):
                skipped.append(base or raw)
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ConfigApiError("zip 内含符号链接，拒绝导入: " + base)
            if info.file_size > MAX_FILE_BYTES:
                raise ConfigApiError("zip 内文件过大: " + base, 413)
            total += info.file_size
            if total > MAX_UNPACKED_BYTES:
                raise ConfigApiError("zip 解压后体积超限（上限 %d 字节）"
                                     % MAX_UNPACKED_BYTES, 413)
            picked[base] = zf.read(info)
    if not picked:
        raise ConfigApiError("zip 内没有可识别文件（需要七个入口或 "
                             "script.yaml / simulation.yaml）")

    existed = sorted(f for f in picked if os.path.isfile(os.path.join(d, f)))
    if existed and not overwrite:
        raise ConfigApiError("已存在同名文件（需显式覆盖）: " + ", ".join(existed), 409)

    created_dir = not os.path.isdir(d)
    os.makedirs(d, exist_ok=True)
    written: List[str] = []
    rejected: List[str] = []
    for fname in sorted(picked):
        try:
            text = picked[fname].decode("utf-8")
        except UnicodeDecodeError:
            rejected.append("%s: 不是 UTF-8 文本" % fname)
            continue
        try:
            write_script_file(config_root, set_id, version, fname, text,
                              state_root=state_root, allow_create=True)
        except ConfigApiError as e:
            rejected.append("%s: %s" % (fname, e.msg))
            continue
        written.append(fname)
    if not written:
        if created_dir:
            shutil.rmtree(d, ignore_errors=True)
        raise ConfigApiError("导入失败：" + "; ".join(rejected))

    return {"set_id": set_id, "version": version,
            "dir": os.path.relpath(d, config_root).replace("\\", "/"),
            "written": written, "rejected": rejected, "skipped": skipped,
            "missing": [e for e in ENTRYPOINTS
                        if not os.path.isfile(os.path.join(d, e))],
            "errors": validate_script_dir(d)}

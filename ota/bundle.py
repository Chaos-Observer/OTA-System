# -*- coding: utf-8 -*-
"""实例迁移包 - 把"定义"打包搬运，不搬运"现场事实"。

包内容：
  manifest.json          包版本、来源、逐文件哈希（含 bundle_hash）
  config/rules.schema.yaml
  config/types/*.yaml
  config/instances/<instance>.yaml
  config/manifests/*.json （可选 --with-archives）
  scripts/<set_id>/<version>/  七个入口 + script.yaml
  archives/...                  版本档实体（仅 --with-archives）

不打包：ota.db 的切换单/任务/锁/租约、audit.wal、目标指针当前值、设备成员快照。
原因：这些是现场事实，迁移后必须重新对齐。

安全：pack/unpack 都做路径白名单与逐文件哈希校验，哈希不符整包拒绝。
"""

import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import yaml

from .rules import (load_instance, load_rule_template, load_type_template,
                    validate_instance)

BUNDLE_VERSION = "1.0"
SCRIPT_ENTRYPOINTS = [
    "precheck", "fetch_artifacts", "build_manifest", "apply_update",
    "self_accept", "handle_failure", "handle_rollback",
]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def file_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _safe_rel(path: str, root: str) -> str:
    """相对路径 + 白名单前缀校验，拒绝绝对路径与 .. 穿越。"""
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    if rel.startswith("..") or os.path.isabs(rel):
        raise ValueError("路径越界: " + path)
    return rel.replace("\\", "/")


def _add(tar: tarfile.TarFile, path: str, arcname: str, entries: List[dict]) -> None:
    tar.add(path, arcname=arcname, recursive=False)
    entries.append({"path": arcname, "sha256": file_hash(path),
                    "size": os.path.getsize(path)})


def create_bundle(instance_id: str, config_root: str, output: str,
                  scripts_root: str = "", with_archives: bool = False,
                  with_members: bool = False, operator: str = "cli") -> dict:
    """创建迁移包。返回 manifest 摘要。"""
    idir = os.path.join(config_root, "instances")
    if not os.path.isdir(idir):
        raise ValueError("实例配置目录不存在: " + idir)
    candidates = [os.path.join(idir, instance_id + ".yaml")]
    # 实例 ID 与文件名可能不同（如 inst-robot-mcu-v2 vs robot-mcu-v2.yaml）
    for fn in sorted(os.listdir(idir)):
        if fn.endswith(".yaml") and fn[:-5] in instance_id:
            candidates.append(os.path.join(idir, fn))
    inst_path = next((p for p in candidates if os.path.isfile(p)), None)
    if not inst_path:
        raise ValueError("实例配置不存在: " + candidates[0])
    inst = load_instance(inst_path)
    instance_id = inst.instance_id   # 用实例 ID 作为包内标识
    rules = load_rule_template(os.path.join(config_root, "rules.schema.yaml"))
    tt_path = os.path.join(config_root, "types", inst.type_id + ".yaml")
    if not os.path.isfile(tt_path):
        raise ValueError("类型模板不存在: " + tt_path)
    load_type_template(tt_path)   # 校验可解析

    entries: List[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        # 复制配置文件到临时目录，按包内路径组织
        layout = os.path.join(tmp, "payload")
        for sub in ("rules.schema.yaml", "types", "instances", "manifests"):
            src = os.path.join(config_root, sub)
            dst = os.path.join(layout, "config", sub)
            if os.path.isdir(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                import shutil
                shutil.copytree(src, dst)
            elif os.path.isfile(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                import shutil
                shutil.copy2(src, dst)
        # 设备成员按策略裁剪：默认只保留选择器，清空快照。
        # 用 YAML 解析而不是逐行文本替换（审查发现：行首匹配对缩进/流式写法
        # 都会裁剪失败，甚至产出无法解析的文件）。
        inst_file = os.path.join(layout, "config", "instances", os.path.basename(inst_path))
        if not with_members:
            with open(inst_file, "r", encoding="utf-8") as f:
                raw_inst = yaml.safe_load(f) or {}
            raw_inst["member_snapshot"] = {"captured_at": "", "device_ids": []}
            with open(inst_file, "w", encoding="utf-8", newline="\n") as f:
                yaml.safe_dump(raw_inst, f, allow_unicode=True, sort_keys=False)

        # 脚本集：按 ScriptRef.script_dir 或 scripts_root/<id>/<version>
        script_dir = inst.script_ref.script_dir or (
            os.path.join(scripts_root, inst.script_ref.script_set_id,
                         inst.script_ref.script_version) if scripts_root else "")
        script_files = []
        if script_dir and os.path.isdir(script_dir):
            for entry in SCRIPT_ENTRYPOINTS:
                p = os.path.join(script_dir, entry)
                if os.path.isfile(p):
                    script_files.append(p)
            if not script_files:
                raise ValueError("脚本目录内没有找到入口: " + script_dir)
            arcprefix = "scripts/%s/%s" % (inst.script_ref.script_set_id,
                                           inst.script_ref.script_version)
            sd = os.path.join(layout, arcprefix)
            os.makedirs(sd, exist_ok=True)
            import shutil
            for p in script_files:
                shutil.copy2(p, os.path.join(sd, os.path.basename(p)))
            meta = {
                "script_set_id": inst.script_ref.script_set_id,
                "script_version": inst.script_ref.script_version,
                "script_hash": inst.script_ref.script_hash,
                "files": {os.path.basename(p): file_hash(p) for p in script_files},
            }
            with open(os.path.join(sd, "script.yaml"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2, sort_keys=True)

        # 遍历 payload 生成条目
        for root, _, files in os.walk(layout):
            for fn in sorted(files):
                p = os.path.join(root, fn)
                entries.append({"path": "payload/" + _safe_rel(p, layout),
                                "sha256": file_hash(p), "size": os.path.getsize(p)})

        manifest = {
            "bundle_version": BUNDLE_VERSION,
            "created_at": _now(), "created_by": operator,
            "instance_id": instance_id, "device_type": inst.device_type,
            "type_id": inst.type_id, "rule_version": rules.rule_version,
            "target_version_baseline": inst.target_version_ptr.version,
            "script_set_id": inst.script_ref.script_set_id,
            "script_version": inst.script_ref.script_version,
            "script_hash": inst.script_ref.script_hash,
            "with_archives": with_archives, "with_members": with_members,
            "entries": sorted(entries, key=lambda e: e["path"]),
        }
        manifest["bundle_hash"] = hashlib.sha256(
            json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        mf = os.path.join(tmp, "manifest.json")
        with open(mf, "w", encoding="utf-8", newline="\n") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)

        os.makedirs(os.path.dirname(os.path.abspath(output)) or ".", exist_ok=True)
        with tarfile.open(output, "w:gz") as tar:
            tar.add(mf, arcname="manifest.json")
            tar.add(layout, arcname="payload")
    return {"bundle": output, "instance_id": instance_id,
            "files": len(manifest["entries"]),
            "bundle_hash": manifest["bundle_hash"],
            "size": os.path.getsize(output)}


def _check_path(name: str) -> str:
    if name.startswith("/") or ".." in name.split("/") or "\\" in name:
        raise ValueError("包内路径非法: " + name)
    return name


def inspect_bundle(path: str, verify: bool = False) -> dict:
    """查看包内容；verify=True 时逐文件重算哈希。"""
    if not os.path.isfile(path):
        raise ValueError("迁移包不存在: " + path)
    with tarfile.open(path, "r:gz") as tar:
        names = tar.getnames()
        if "manifest.json" not in names:
            raise ValueError("迁移包缺少 manifest.json")
        data = tar.extractfile("manifest.json").read()
        manifest = json.loads(data)
        if manifest.get("bundle_version") != BUNDLE_VERSION:
            raise ValueError("不支持的包版本: " + str(manifest.get("bundle_version")))
        problems = []
        if verify:
            for e in manifest.get("entries", []):
                name = _check_path(e["path"])
                try:
                    member = tar.getmember(name)
                    if member.isfile():
                        h = "sha256:" + hashlib.sha256(
                            tar.extractfile(member).read()).hexdigest()
                        if h != e["sha256"]:
                            problems.append({"path": name, "reason": "哈希不符"})
                    else:
                        problems.append({"path": name, "reason": "非普通文件"})
                except KeyError:
                    problems.append({"path": name, "reason": "文件缺失"})
            # manifest 自身完整性
            m2 = dict(manifest)
            m2.pop("bundle_hash", None)
            calc = hashlib.sha256(json.dumps(
                m2, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if calc != manifest.get("bundle_hash"):
                problems.append({"path": "manifest.json", "reason": "摘要不符"})
        return {
            "instance_id": manifest.get("instance_id"),
            "bundle_version": manifest.get("bundle_version"),
            "created_at": manifest.get("created_at"),
            "bundle_hash": manifest.get("bundle_hash"),
            "files": len(manifest.get("entries", [])),
            "with_members": manifest.get("with_members", False),
            "valid": not problems, "problems": problems,
            "manifest": manifest if not verify else {
                k: v for k, v in manifest.items() if k != "entries"},
            "members": names,
        }


def import_bundle(path: str, config_root: str, scripts_root: str = "",
                  operator: str = "cli", force: bool = False) -> dict:
    """导入迁移包：先校验，再精准落地配置与脚本；不触碰运行时状态。

    只落地这个实例真正需要的文件（审查发现：旧实现整目录覆盖 types/manifests/
    rules，会把目标现场其他实例的类型模板和版本档一并改掉）。
    落地前用目标现场的规则模板校验实例配置，校验不过整包拒绝。
    """
    info = inspect_bundle(path, verify=True)
    if not info["valid"]:
        raise ValueError("迁移包校验失败: " + json.dumps(info["problems"], ensure_ascii=False))
    mf = info["manifest"]
    iid = mf["instance_id"]
    idir = os.path.join(config_root, "instances")

    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(path, "r:gz") as tar:
            for name in info["members"]:
                _check_path(name)
                if name.startswith("payload/"):
                    tar.extract(name, path=tmp, filter="data")
        payload = os.path.join(tmp, "payload")
        src = os.path.join(payload, "config")
        if not os.path.isdir(src):
            raise ValueError("迁移包缺少 config 目录")

        # ---- 定位包内实例文件并校验 ----
        src_idir = os.path.join(src, "instances")
        src_inst = None
        if os.path.isdir(src_idir):
            for fn in sorted(os.listdir(src_idir)):
                if not fn.endswith(".yaml"):
                    continue
                try:
                    cand = load_instance(os.path.join(src_idir, fn))
                except Exception:
                    continue
                if cand.instance_id == iid:
                    src_inst = os.path.join(src_idir, fn)
                    break
        if not src_inst:
            raise ValueError("迁移包内找不到实例配置: " + iid)
        inst = load_instance(src_inst)

        # 落地文件名沿用包内文件名；现场已有同实例的文件时复用现场名字
        inst_dest = os.path.join(idir, os.path.basename(src_inst))
        if os.path.isdir(idir):
            for fn in sorted(os.listdir(idir)):
                cand = os.path.join(idir, fn)
                if (fn.endswith(".yaml") and fn[:-5] in iid
                        and cand != inst_dest and os.path.isfile(cand)):
                    inst_dest = cand
                    break
        if os.path.exists(inst_dest) and not force:
            raise ValueError("实例配置已存在，使用 force=True 覆盖: " + inst_dest)

        dst_rules = os.path.join(config_root, "rules.schema.yaml")
        src_rules = os.path.join(src, "rules.schema.yaml")
        rules = None
        if os.path.isfile(dst_rules):
            rules = load_rule_template(dst_rules)
        elif os.path.isfile(src_rules):
            rules = load_rule_template(src_rules)
        src_tt = os.path.join(src, "types", inst.type_id + ".yaml")
        if not os.path.isfile(src_tt):
            raise ValueError("迁移包缺少类型模板: " + inst.type_id)
        tt = load_type_template(src_tt)
        # 迁移默认清空成员快照，这里不把"缺少成员快照"当错误
        errors = (validate_instance(inst, tt, rules, require_members=False)
                  if rules else [])
        if errors:
            raise ValueError("实例配置与目标规则不一致: " + "; ".join(errors))

        # ---- 精准落地 ----
        landed: List[str] = []
        skipped: List[Dict] = []

        def land(src_path: str, dst_path: str, overwrite: bool) -> None:
            rel = os.path.relpath(dst_path, config_root)
            if os.path.exists(dst_path) and not overwrite:
                skipped.append({"path": rel, "reason": "已存在，未覆盖"})
                return
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            # 原子落地：直接 copy2 中途失败会留下半截 YAML/JSON，下次加载解析失败。
            # 先复制到带 pid 的临时文件再替换；Windows 上目标被占用时重试。
            tmp = "%s.%d.tmp" % (dst_path, os.getpid())
            shutil.copy2(src_path, tmp)
            last: Exception = OSError("replace 未执行")
            done = False
            for _ in range(20):
                try:
                    os.replace(tmp, dst_path)
                    done = True
                    break
                except PermissionError as exc:
                    last = exc
                    time.sleep(0.01)
                except OSError as exc:
                    last = exc
                    break
            if not done:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise last
            landed.append(rel)

        # force 只作用于实例配置：现场的规则模板、类型模板与版本档是契约，
        # 覆盖会连带改掉其他实例的行为，默认永不覆盖（审查发现）。
        if os.path.isfile(src_rules):
            land(src_rules, dst_rules, False)
        land(src_tt, os.path.join(config_root, "types", inst.type_id + ".yaml"), False)
        land(src_inst, inst_dest, True)

        version_set = inst.target_version_ptr.version_set
        src_mdir = os.path.join(src, "manifests")
        if os.path.isdir(src_mdir):
            for fn in sorted(os.listdir(src_mdir)):
                if not fn.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(src_mdir, fn), "r", encoding="utf-8") as f:
                        meta = json.load(f)
                except (ValueError, OSError):
                    continue
                if meta.get("version_set_id") != version_set:
                    continue      # 其他版本集不导入
                land(os.path.join(src_mdir, fn),
                     os.path.join(config_root, "manifests", fn), False)

        # ---- 脚本：落到 scripts_root/<set>/<version> ----
        sc = os.path.join(payload, "scripts")
        copied = []
        if os.path.isdir(sc) and scripts_root:
            for sid in os.listdir(sc):
                for ver in os.listdir(os.path.join(sc, sid)):
                    src_dir = os.path.join(sc, sid, ver)
                    dst_dir = os.path.join(scripts_root, sid, ver)
                    os.makedirs(dst_dir, exist_ok=True)
                    for fn in os.listdir(src_dir):
                        shutil.copy2(os.path.join(src_dir, fn),
                                     os.path.join(dst_dir, fn))
                        copied.append(os.path.join(sid, ver, fn))
        return {
            "instance_id": iid, "config_root": config_root,
            "landed": landed, "skipped": skipped,
            "needs_members": not inst.device_selector.member_snapshot,
            "scripts_copied": copied, "with_members": mf.get("with_members", False),
            "validated": True,
            "note": "运行时状态未导入；请在目标现场执行 init 与配置核对",
            "operator": operator,
        }

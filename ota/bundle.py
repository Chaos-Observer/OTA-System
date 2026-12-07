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
import tarfile
import tempfile
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .rules import load_instance, load_rule_template, load_type_template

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
        # 设备成员按策略裁剪：默认只保留选择器，清空快照
        inst_file = os.path.join(layout, "config", "instances", os.path.basename(inst_path))
        if not with_members:
            with open(inst_file, "r", encoding="utf-8") as f:
                raw = f.read()
            lines = []
            in_snapshot = False
            for line in raw.splitlines():
                if line.startswith("member_snapshot:"):
                    in_snapshot = True
                    lines.append("member_snapshot:")
                    lines.append("  captured_at: \"\"")
                    lines.append("  device_ids: []")
                    continue
                if in_snapshot and line.startswith("  "):
                    continue
                if in_snapshot and not line.startswith("  "):
                    in_snapshot = False
                lines.append(line)
            with open(inst_file, "w", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(lines) + "\n")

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
    """导入迁移包：先校验，再落地配置与脚本；不触碰运行时状态。"""
    info = inspect_bundle(path, verify=True)
    if not info["valid"]:
        raise ValueError("迁移包校验失败: " + json.dumps(info["problems"], ensure_ascii=False))
    mf = info["manifest"]
    iid = mf["instance_id"]
    idir = os.path.join(config_root, "instances")
    inst_dest = os.path.join(idir, iid + ".yaml")
    if not os.path.exists(inst_dest) and os.path.isdir(idir):
        for fn in sorted(os.listdir(idir)):
            if fn.endswith(".yaml") and fn[:-5] in iid:
                inst_dest = os.path.join(idir, fn)
                break
    if os.path.exists(inst_dest) and not force:
        raise ValueError("实例配置已存在，使用 force=True 覆盖: " + inst_dest)

    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(path, "r:gz") as tar:
            for name in info["members"]:
                _check_path(name)
                if name.startswith("payload/"):
                    tar.extract(name, path=tmp, filter="data")
        payload = os.path.join(tmp, "payload")
        # 配置：rules / types / instances / manifests 整体复制
        import shutil
        src = os.path.join(payload, "config")
        if not os.path.isdir(src):
            raise ValueError("迁移包缺少 config 目录")
        for sub in ("rules.schema.yaml", "types", "instances", "manifests"):
            s = os.path.join(src, sub)
            d = os.path.join(config_root, sub)
            if os.path.isfile(s):
                os.makedirs(os.path.dirname(d), exist_ok=True)
                shutil.copy2(s, d)
            elif os.path.isdir(s):
                os.makedirs(d, exist_ok=True)
                for fn in os.listdir(s):
                    shutil.copy2(os.path.join(s, fn), os.path.join(d, fn))
        # 脚本：落到 scripts_root/<set>/<version>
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
            "scripts_copied": copied, "with_members": mf.get("with_members", False),
            "note": "运行时状态未导入；请在目标现场执行 init 与配置核对",
            "operator": operator,
        }

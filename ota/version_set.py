# -*- coding: utf-8 -*-
"""版本集服务 - 落实设计说明 2.5 的六项功能。

版本集不是"一张表"，而是围绕版本档的六个动作：
登记排序、目标版本解析、兼容性矩阵、依赖基线、生命周期 GC、哈希绑定。
哈希绑定已在 engine.create_run 实现，本模块负责其余五项。
"""

from typing import Dict, List, Optional, Tuple

from .errors import ErrorCode
from .models import Instance, TypeTemplate, VersionArchive
from .semver import parse_ver
from .storage import Store


class VersionSetService:
    def __init__(self, store: Store):
        self.store = store

    def versions(self, version_set_id: str) -> List[VersionArchive]:
        """登记与排序：按语义版本升序返回该版本集全部版本档。"""
        with self.store._lock:
            rows = self.store.conn.execute(
                "SELECT version_set_id, data FROM archives WHERE version_set_id=?",
                (version_set_id,)).fetchall()
        arcs = [self.store._load_data(r, VersionArchive) for r in rows]
        return sorted(arcs, key=lambda a: parse_ver(a.version))

    def resolve(self, version_set_id: str, policy: str = "latest",
                version: str = "", device_type: str = "") -> Optional[VersionArchive]:
        """目标版本解析：latest / exact；可选按设备类型过滤兼容范围。"""
        arcs = self.versions(version_set_id)
        if device_type:
            arcs = [a for a in arcs if self._compatible_with_device(a, device_type)]
        if policy == "exact":
            return next((a for a in arcs if a.version == version), None)
        if policy == "latest":
            return arcs[-1] if arcs else None
        raise ValueError("未知版本解析策略: " + policy)

    @staticmethod
    def _compatible_with_device(arc: VersionArchive, device_type: str) -> bool:
        allowed = (arc.compatibility or {}).get("hardware_models", [])
        return not allowed or device_type in allowed

    def check_compatibility(self, arc: VersionArchive, inst: Instance,
                            tt: Optional[TypeTemplate] = None) -> List[str]:
        """兼容性矩阵：版本档 × 实例设备类型 × 类型模板前置条件。"""
        errors: List[str] = []
        if not self._compatible_with_device(arc, inst.device_type):
            errors.append("%s 不在版本档兼容范围 %s" %
                          (inst.device_type, arc.compatibility.get("hardware_models")))
        allowed = (tt.preconditions or {}).get("hardware_models", []) if tt else []
        if allowed and inst.device_type not in allowed:
            errors.append("%s 不在类型模板允许型号 %s" % (inst.device_type, allowed))
        min_ver = (arc.compatibility or {}).get("min_current_version", "")
        if min_ver and parse_ver(inst.target_version_ptr.version) < parse_ver(min_ver):
            errors.append("当前版本低于版本档最低要求 %s" % min_ver)
        return errors

    def check_dependencies(self, arc: VersionArchive) -> List[str]:
        """依赖基线：依赖声明必须已发布。

        支持两种写法：
          <version>                      同一版本集
          <version_set_id>@<version>     显式指定版本集（左侧必须是已登记的版本集 ID）

        左侧不是已知版本集时按"同版本集"处理：<type>@<version> 里的类型名不参与
        版本集定位，跨版本集的同名版本不算依赖满足（与 v1.2 验证 F6 的口径一致）。
        """
        errors: List[str] = []
        for dep in arc.dependencies or []:
            left, ver = (dep.rsplit("@", 1) + [""])[:2] if "@" in dep else ("", dep)
            with self.store._lock:
                if not left:
                    row = self.store.conn.execute(
                        "SELECT 1 FROM archives WHERE version=? AND version_set_id=? LIMIT 1",
                        (ver, arc.version_set_id)).fetchone()
                elif self.store.conn.execute(
                        "SELECT 1 FROM archives WHERE version_set_id=? LIMIT 1",
                        (left,)).fetchone():
                    row = self.store.conn.execute(
                        "SELECT 1 FROM archives WHERE version=? AND version_set_id=? LIMIT 1",
                        (ver, left)).fetchone()
                else:   # 左侧不是已知版本集：仍限定在当前版本集
                    row = self.store.conn.execute(
                        "SELECT 1 FROM archives WHERE version=? AND version_set_id=? LIMIT 1",
                        (ver, arc.version_set_id)).fetchone()
            if not row:
                errors.append("依赖版本档未发布: " + dep)
        return errors

    def check_security_version(self, arc: VersionArchive,
                               from_version: str) -> List[str]:
        """安全版本号：单调不倒退；比语义版本更严格的防回滚门禁。"""
        if not arc.security_version:
            return []
        old = self.store.load_archive(arc.version_set_id, from_version)
        if old and old.security_version and arc.security_version < old.security_version:
            return ["安全版本号倒退: %d -> %d" %
                    (old.security_version, arc.security_version)]
        return []

    def gc(self, version_set_id: str, retain: int = 5,
           protect: Optional[List[str]] = None) -> List[str]:
        """生命周期回收：保留最近 retain 个版本与保护版本，删除其余。"""
        protect = set(protect or [])
        arcs = self.versions(version_set_id)
        keep = {a.version for a in arcs[-max(1, retain):]} | protect
        removed = []
        for a in arcs:
            if a.version not in keep:
                self.store.delete_archive(version_set_id, a.version)
                removed.append(a.version)
        return removed

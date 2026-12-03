# -*- coding: utf-8 -*-
"""SQLite 持久化 - 状态入库、幂等键、重启续跑（设计说明决策表）。

关键点（由验证报告 3.1 节实测发现）：幂等键内部用 ~ 拼接，
与数据库/文件的字段分隔隔离，避免恢复后去重失效。
"""

import json
import sqlite3
import threading
from typing import Dict, List, Optional

from .models import (
    DeviceTask, Instance, Rollout, Run, RunStatus, TaskState, VersionArchive,
)


class Store:
    """线程安全的 SQLite 存储。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS instances (
                instance_id TEXT PRIMARY KEY,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS archives (
                version_set_id TEXT NOT NULL,
                version TEXT NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (version_set_id, version)
            );
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                max_retry INTEGER NOT NULL,
                current_version TEXT,
                last_nonce TEXT,
                claimed_by TEXT NOT NULL DEFAULT '',
                lease_until REAL NOT NULL DEFAULT 0,
                data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_run ON tasks(run_id);
            CREATE TABLE IF NOT EXISTS child_views (
                node_id TEXT PRIMARY KEY,
                level INTEGER NOT NULL,
                status TEXT NOT NULL,
                last_seen REAL NOT NULL DEFAULT 0,
                stale INTEGER NOT NULL DEFAULT 0
            );
            """)
            self.conn.commit()
            self._migrate_child_views()
            self._migrate_task_lease()

    def _migrate_child_views(self) -> None:
        """v1.0 旧库升级：child_views 增加 last_seen/stale 列。"""
        with self._lock:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(child_views)")}
            if "last_seen" not in cols:
                self.conn.execute("ALTER TABLE child_views ADD COLUMN last_seen REAL NOT NULL DEFAULT 0")
            if "stale" not in cols:
                self.conn.execute("ALTER TABLE child_views ADD COLUMN stale INTEGER NOT NULL DEFAULT 0")
            self.conn.commit()

    def _migrate_task_lease(self) -> None:
        """v1.4 旧库升级：tasks 增加租约列。"""
        with self._lock:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(tasks)")}
            if "claimed_by" not in cols:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN claimed_by TEXT NOT NULL DEFAULT ''")
            if "lease_until" not in cols:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN lease_until REAL NOT NULL DEFAULT 0")
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ---- 实例 ----
    def save_instance(self, inst: Instance) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO instances(instance_id, data) VALUES(?, ?)",
                (inst.instance_id, self._dump(inst)))
            self.conn.commit()

    def load_instance(self, instance_id: str) -> Optional[Instance]:
        with self._lock:
            row = self.conn.execute(
                "SELECT data FROM instances WHERE instance_id=?", (instance_id,)).fetchone()
        return self._load_data(row, Instance) if row else None

    def list_instances(self) -> List[Instance]:
        with self._lock:
            rows = self.conn.execute("SELECT data FROM instances").fetchall()
        return [self._load_data(r, Instance) for r in rows]

    # ---- 版本档 ----
    def save_archive(self, arc: VersionArchive) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO archives(version_set_id, version, data) VALUES(?, ?, ?)",
                (arc.version_set_id, arc.version, self._dump(arc)))
            self.conn.commit()

    def delete_archive(self, version_set_id: str, version: str) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM archives WHERE version_set_id=? AND version=?",
                (version_set_id, version))
            self.conn.commit()
            return cur.rowcount > 0

    def load_archive(self, version_set_id: str, version: str) -> Optional[VersionArchive]:
        with self._lock:
            row = self.conn.execute(
                "SELECT data FROM archives WHERE version_set_id=? AND version=?",
                (version_set_id, version)).fetchone()
        return self._load_data(row, VersionArchive) if row else None

    # ---- 切换单与任务 ----
    def save_run(self, run: Run) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO runs(run_id, data, status) VALUES(?, ?, ?)",
                (run.run_id, self._dump(run), run.status.value))
            for t in run.tasks:
                self.conn.execute(
                    """INSERT OR REPLACE INTO tasks
                       (task_id, run_id, device_id, state, attempts, max_retry,
                        current_version, last_nonce, claimed_by, lease_until, data)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (t.task_id, run.run_id, t.device_id, t.state.value, t.attempts,
                     t.max_retry, t.current_version, t.last_nonce,
                     t.claimed_by, t.lease_until, self._dump(t)))
            self.conn.commit()

    def load_run(self, run_id: str) -> Optional[Run]:
        with self._lock:
            row = self.conn.execute(
                "SELECT data FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row:
                return None
            task_rows = self.conn.execute(
                "SELECT data FROM tasks WHERE run_id=? ORDER BY task_id", (run_id,)).fetchall()
        run = self._load_data(row, Run)
        run.tasks = [self._load_data(r, DeviceTask) for r in task_rows]
        return run

    def list_runs(self) -> List[Run]:
        with self._lock:
            rows = self.conn.execute("SELECT run_id FROM runs").fetchall()
        return [r for r in (self.load_run(row["run_id"]) for row in rows) if r]

    def task_by_id(self, task_id: str) -> Optional[tuple]:
        """返回 (run_id, DeviceTask)，用于脚本回传时定位。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT run_id, data FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            return None
        return row["run_id"], self._load_data(row, DeviceTask)

    # ---- 级联子视图（v1.1：按子节点 ID 持久化，同层多台互不覆盖） ----
    def save_child_view(self, node_id: str, level: int, status: str,
                        last_seen: float = 0.0, stale: int = 0) -> None:
        with self._lock:
            self.conn.execute(
                """INSERT OR REPLACE INTO child_views
                   (node_id, level, status, last_seen, stale) VALUES(?, ?, ?, ?, ?)""",
                (node_id, level, status, last_seen, stale))
            self.conn.commit()

    def load_child_views(self) -> Dict[str, str]:
        """兼容 v1.1 调用：node_id -> status。"""
        with self._lock:
            rows = self.conn.execute("SELECT node_id, status FROM child_views").fetchall()
        return {r["node_id"]: r["status"] for r in rows}

    def load_child_views_meta(self) -> Dict[str, dict]:
        """v1.2：含心跳时间与过期标记，供过期扫描使用。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT node_id, level, status, last_seen, stale FROM child_views").fetchall()
        return {r["node_id"]: {
            "level": r["level"], "status": r["status"],
            "last_seen": r["last_seen"], "stale": bool(r["stale"]),
        } for r in rows}

    def mark_child_stale(self, node_id: str, stale: bool = True) -> None:
        with self._lock:
            self.conn.execute("UPDATE child_views SET stale=? WHERE node_id=?",
                              (1 if stale else 0, node_id))
            self.conn.commit()

    # ---- 内部 ----
    @staticmethod
    def _to_plain(value):
        """递归转换为可 JSON 序列化结构。

        实测发现：实例含二级嵌套 dataclass（TargetVersionPtr/ScriptRef/
        Strategy/DeviceSelector），单层转换会 TypeError，必须递归。
        """
        if hasattr(value, "value"):          # Enum
            return value.value
        if hasattr(value, "__dict__"):       # dataclass / 普通对象
            return {k: Store._to_plain(v) for k, v in value.__dict__.items()}
        if isinstance(value, dict):
            return {k: Store._to_plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [Store._to_plain(v) for v in value]
        return value

    @staticmethod
    def _dump(obj) -> str:
        return json.dumps(Store._to_plain(obj), ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _load_data(row, cls):
        d = json.loads(row["data"])
        if cls is Run:
            d["status"] = RunStatus(d["status"])
            d["rollout"] = Rollout(**d.get("rollout", {}))
        if cls is DeviceTask:
            d["state"] = TaskState(d["state"])
        # 兼容：丢弃模型中已不存在的旧字段（旧库升级后仍可加载）
        known = getattr(cls, "__dataclass_fields__", {})
        if known:
            d = {k: v for k, v in d.items() if k in known}
        if cls is Instance:
            from .models import (
                DeviceSelector, ScriptRef, Strategy, TargetVersionPtr,
            )
            d["target_version_ptr"] = TargetVersionPtr(**d["target_version_ptr"])
            d["script_ref"] = ScriptRef(**d["script_ref"])
            d["strategy"] = Strategy(**d["strategy"])
            d["device_selector"] = DeviceSelector(**d["device_selector"])
        if cls is VersionArchive:
            pass  # 全部为基础类型
        return cls(**d)

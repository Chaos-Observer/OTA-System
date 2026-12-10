# -*- coding: utf-8 -*-
"""SQLite 持久化 - 状态入库、幂等键、重启续跑（设计说明决策表）。

关键点（由验证报告 3.1 节实测发现）：幂等键内部用 ~ 拼接，
与数据库/文件的字段分隔隔离，避免恢复后去重失效。
"""

import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Dict, List, Optional

from .models import (
    DeviceTask, Instance, Rollout, Run, RunStatus, TaskState, VersionArchive,
)


class Store:
    """线程安全的 SQLite 存储。"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        # timeout：多进程共享同一库时，写锁竞争最多等 30 秒而不是立刻抛
        # "database is locked"（审查发现默认 5 秒在守护 + Web + 执行器并存时不够）。
        self.conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._in_tx = False
        self._closed = False
        # WAL：读不阻塞写，Web 轮询与执行器回传可并发；busy_timeout 兜底跨进程等待。
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    @contextmanager
    def transaction(self):
        """跨进程写事务：BEGIN IMMEDIATE 获取 RESERVED 锁，串行化读-改-写。

        解决多执行器共享同一 db 时 load_run → 修改 → save_run 整单覆盖导致
        不同任务的更新互相丢失（审查发现的真实缺陷）。
        所有框架写路径（建单/前置校验/回传/中止/超时/审批/租约）都走这里，
        因此整单覆盖在串行化后是安全的。
        """
        with self._lock:
            if self._in_tx:      # 嵌套：复用外层事务
                yield
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._in_tx = True
            try:
                yield
            except Exception:
                self._in_tx = False
                self.conn.rollback()
                raise
            self._in_tx = False
            try:
                self.conn.commit()
            except Exception:
                # 提交失败必须回滚，否则连接会一直停在打开的事务里，
                # 后续所有写都被拒绝（审查发现）。
                self.conn.rollback()
                raise

    def _commit(self) -> None:
        """事务内由外层统一提交；否则立即提交。"""
        if not self._in_tx:
            self.conn.commit()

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
            self._commit()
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
            self._commit()

    def _migrate_task_lease(self) -> None:
        """v1.4 旧库升级：tasks 增加租约列。"""
        with self._lock:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(tasks)")}
            if "claimed_by" not in cols:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN claimed_by TEXT NOT NULL DEFAULT ''")
            if "lease_until" not in cols:
                self.conn.execute("ALTER TABLE tasks ADD COLUMN lease_until REAL NOT NULL DEFAULT 0")
            self._commit()

    def close(self) -> None:
        """关闭连接（幂等）。Windows 上不关闭连接无法删除库文件。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.conn.close()

    # ---- 实例 ----
    def save_instance(self, inst: Instance) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO instances(instance_id, data) VALUES(?, ?)",
                (inst.instance_id, self._dump(inst)))
            self._commit()

    def load_instance(self, instance_id: str) -> Optional[Instance]:
        with self._lock:
            row = self.conn.execute(
                "SELECT data FROM instances WHERE instance_id=?", (instance_id,)).fetchone()
        return self._load_data(row, Instance) if row else None

    def list_instances(self) -> List[Instance]:
        with self._lock:
            rows = self.conn.execute("SELECT data FROM instances").fetchall()
        return [self._load_data(r, Instance) for r in rows]

    def delete_instance(self, instance_id: str) -> bool:
        """删除实例记录。返回是否有行被删。

        只删运行库里的记录；配置文件由调用方（web 层）负责删，因为"删文件"
        与"删运行态"是两件事：手工改配置目录的用户可能只想清掉库里的残留。
        锁定语义不在这里判 —— 锁是业务规则，放在 Framework/Web 层，存储层只
        管一行数据。这样别的调用方（迁移包导入、清理工具）也能复用。
        """
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM instances WHERE instance_id=?", (instance_id,))
            self._commit()
            return cur.rowcount > 0

    # ---- 版本档 ----
    def save_archive(self, arc: VersionArchive) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO archives(version_set_id, version, data) VALUES(?, ?, ?)",
                (arc.version_set_id, arc.version, self._dump(arc)))
            self._commit()

    def delete_archive(self, version_set_id: str, version: str) -> bool:
        with self._lock:
            cur = self.conn.execute(
                "DELETE FROM archives WHERE version_set_id=? AND version=?",
                (version_set_id, version))
            self._commit()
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
            self._commit()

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
        """一次查询取回全部切换单与任务（避免逐单 load_run 的 N+1）。"""
        with self._lock:
            run_rows = self.conn.execute(
                "SELECT data FROM runs ORDER BY run_id").fetchall()
            task_rows = self.conn.execute(
                "SELECT run_id, data FROM tasks ORDER BY task_id").fetchall()
        tasks: Dict[str, List[DeviceTask]] = {}
        for r in task_rows:
            tasks.setdefault(r["run_id"], []).append(self._load_data(r, DeviceTask))
        out: List[Run] = []
        for row in run_rows:
            run = self._load_data(row, Run)
            run.tasks = tasks.get(run.run_id, [])
            out.append(run)
        return out

    def list_archives(self) -> List[VersionArchive]:
        """一次查询取回全部版本档。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT data FROM archives ORDER BY version_set_id, version").fetchall()
        return [self._load_data(r, VersionArchive) for r in rows]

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
            self._commit()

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
            self._commit()

    # ---- 任务字段原子更新（v1.5：跨进程回传不丢更新） ----
    def update_task_fields(self, task_id: str, fields: Dict) -> bool:
        """只更新指定任务列与 data 中的字段，不整单覆盖。

        SQLite 单条 UPDATE 在跨进程下原子；share 同一 db 文件的多个执行器
        修改同一 run 的不同任务时不会互相覆盖。
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT data FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if not row:
                return False
            data = json.loads(row["data"])
            cols = []
            vals = []
            for k, v in fields.items():
                if k == "state":
                    data["state"] = v.value if hasattr(v, "value") else v
                    cols.append("state=?")
                    vals.append(data["state"])
                elif k in ("attempts", "max_retry"):
                    data[k] = int(v)
                    cols.append(k + "=?")
                    vals.append(int(v))
                elif k in ("current_version", "last_nonce", "claimed_by", "lease_until"):
                    data[k] = v
                    cols.append(k + "=?")
                    vals.append(v)
                else:
                    data[k] = self._to_plain(v)
            cols.append("data=?")
            vals.append(json.dumps(data, ensure_ascii=False, sort_keys=True))
            vals.append(task_id)
            self.conn.execute("UPDATE tasks SET " + ",".join(cols) + " WHERE task_id=?", vals)
            self._commit()
            return True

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
            for key, sub_cls in (("target_version_ptr", TargetVersionPtr),
                                 ("script_ref", ScriptRef), ("strategy", Strategy),
                                 ("device_selector", DeviceSelector)):
                nested = d.get(key)
                if isinstance(nested, dict):
                    allowed = getattr(sub_cls, "__dataclass_fields__", {})
                    d[key] = sub_cls(**{k: v for k, v in nested.items() if k in allowed})
        if cls is VersionArchive:
            pass  # 全部为基础类型
        return cls(**d)

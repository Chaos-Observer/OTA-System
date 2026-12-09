# -*- coding: utf-8 -*-
"""审计事件流 - append-only 本地 WAL + 哈希链（设计说明 2.7 节）。

单进程下够用；级联时通过 cascade.py 向上汇总。
哈希为确定性 FNV-1a 64 位，仅用于证据链，非密码学安全用途。
"""

import json
import os
import sqlite3
import threading
import weakref
import time
from contextlib import contextmanager
from typing import Dict, Iterator, List, Optional

from .models import AuditEvent

def _gate_db_path(wal_path: str) -> str:
    """仲裁库路径：放系统临时目录，不放状态目录。

    放在状态目录有两个副作用：连接复用后会占用文件句柄，Windows 上导致状态目录
    删不掉（验证脚本的临时沙箱清理失败，残留累积）；迁移/备份时还要额外排除它。
    放临时目录后状态目录只有 ota.db 与 audit.wal，语义干净。

    按 WAL 绝对路径的哈希命名，同一台机器上多个状态目录互不冲突；同一 WAL 的
    多进程拿到同一个路径，互斥不变。临时目录被系统清理也无妨 —— 仲裁库只负责
    互斥，丢了会重建（已实测：运行期删除后继续追加，审计链仍连续）。

    局限：依赖单机共享同一临时目录。本项目定位就是主控单机部署（不跨机）。
    """
    import hashlib
    import tempfile
    key = hashlib.sha256(
        os.path.abspath(wal_path).encode("utf-8")).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), "ota-audit-gate-%s.db" % key)


class _Gate:
    """跨进程临界区：SQLite `BEGIN IMMEDIATE` 写事务。

    v2.9.1 审查实证：Windows 下多进程并发写同一文件**不可靠**，与锁的实现无关。

    实测（4 进程 x 25 条 = 100 条，`.ota-state/` 沙箱）：
      - mkdir 锁目录 + `open(path, "a")` 文本追加：100 条落盘 79/87/61 条，
        且剩余行哈希链连续、事件 ID 唯一 —— 是**字节被覆盖**，不是逻辑错误。
      - 独立 owner 文件用 `O_CREAT|O_EXCL` 抢占：直接观测到并发进入临界区
        （4 次/400 次）。原因是 Windows 目录处于 delete-pending 状态时允许
        同名重建，持有者的 `rmdir` 会误删后来者刚建的锁。
      - 文件锁 `O_CREAT|O_EXCL` + 写临时文件 + `os.replace`：目标文件被其他
        进程占用时 `os.replace` 抛 `PermissionError`，无法收敛。
      - 同一逻辑换成 4 线程（单进程）：100/100 全部正确 —— 代码逻辑本身无误。

    单进程对照全部正常（单句柄 25/25、每次重开 25/25、`os.write` 25/25），
    因此问题定位在跨进程文件系统层，而非 Python 层。

    SQLite 的 `BEGIN IMMEDIATE` 由 SQLite 自己用文件锁 + busy handler 实现，
    在两个平台上都经过充分验证，故改用它做互斥。临界区内只允许一个进程读尾部、
    算 `prev_hash`、分配 `event_id` 并落盘，串行化后不再出现覆盖或重复。

    v2.9.3 性能完善：
      - 连接复用（原先每次临界区开闭连接，实测每条 append 约 5.1ms）。
      - 仲裁库只承担互斥，不承担持久性，因此 `synchronous=OFF`：崩溃后仲裁库
        状态丢失不影响审计链（顺序由 WAL 尾部决定，仲裁库重建即可）。
      - 空闲超过 `idle_after` 自动释放连接：长期不写审计时不占文件句柄，
        Windows 上未关闭的 SQLite 连接会让临时目录删不掉。

    同一进程内多个 `AuditLog` 实例各持自己的连接即可，跨连接互斥由 SQLite 保证，
    不需要进程内共享同一个 gate。
    """

    def __init__(self, db_path: str, idle_after: float = 5.0):
        self.db_path = db_path
        self._idle_after = idle_after
        self._conn: Optional[sqlite3.Connection] = None
        self._last_used = 0.0
        self._depth = 0
        self._tl = threading.RLock()
        with _LIVE_LOCK:
            _LIVE_GATES.add(self)

    def _open(self) -> sqlite3.Connection:
        """建立（或复用）仲裁连接。

        多进程首次同时初始化同一个 gate 库时会打架：实测出现
        `attempt to write a readonly database`（并发切换 journal 模式失败）
        与 `database is locked`（并发建表）。因此：
          - 不设 WAL：journal 模式切换需要排他锁，是竞争源，gate 库很小，
            默认 rollback journal 足够。
          - 建表放进 `BEGIN IMMEDIATE` 事务内，由 SQLite 自己串行化。
          - 初始化失败则丢弃连接重试。
        """
        if self._conn is not None:
            return self._conn
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        last: Optional[Exception] = None
        for _ in range(60):
            c = None
            try:
                c = sqlite3.connect(self.db_path, timeout=30.0,
                                    isolation_level=None,
                                    check_same_thread=False)
                c.execute("PRAGMA busy_timeout=30000")
                # 仲裁库只做互斥，不需要崩溃一致性：省掉每次事务的 fsync
                c.execute("PRAGMA synchronous=OFF")
                # 不设 WAL：实测对每条 append 的耗时没有改善（3.4ms vs 3.7ms），
                # 而 journal 模式切换需要排他锁，是并发初始化竞争源。
                c.execute("BEGIN IMMEDIATE")
                c.execute("CREATE TABLE IF NOT EXISTS gate("
                          "id INTEGER PRIMARY KEY, n INTEGER)")
                c.execute("COMMIT")
                self._conn = c
                return c
            except sqlite3.Error as exc:
                last = exc
                if c is not None:
                    try:
                        c.close()
                    except sqlite3.Error:
                        pass
                time.sleep(0.02)
        raise RuntimeError("无法初始化审计仲裁库: %s (%s)"
                           % (self.db_path, last))

    def _drop(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    @contextmanager
    def critical(self) -> Iterator[None]:
        with self._tl:
            if self._depth > 0:            # 同线程重入：沿用外层事务
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            if (self._conn is not None
                    and time.time() - self._last_used > self._idle_after):
                self._drop()                # 空闲释放，不长占文件句柄
            conn = self._open()
            for _ in range(60):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError:
                    time.sleep(0.02)
            else:
                raise TimeoutError("等待审计仲裁锁超时: " + self.db_path)
            self._depth = 1
            try:
                yield
            except BaseException:
                self._depth = 0
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                self._depth = 0
                conn.execute("COMMIT")
            finally:
                self._depth = 0
                self._last_used = time.time()

    def close(self) -> None:
        """立即释放连接（进程收尾、测试清理临时目录前调用）。"""
        with self._tl:
            self._drop()


_LIVE_GATES: "weakref.WeakSet[_Gate]" = weakref.WeakSet()
_LIVE_LOCK = threading.Lock()


def close_gates() -> int:
    """关闭并清空进程内所有存活的审计仲裁器，返回实际释放的连接数。

    存在的必要性（v2.10.3 实测）：
      `AuditLog` 各自持有一个 `_Gate`（仲裁 SQLite 连接）。这些连接在进程存活
      期间不会自动释放 —— `_Gate` 只在空闲 `idle_after` 秒后自己 `_drop()`，
      而收尾动作往往发生在空闲窗口内。Windows 上未释放的 SQLite 连接会占住
      文件句柄，导致状态目录删不掉：验证脚本因此每跑一次就在 `.ota-state`
      残留一个几十 MB 的工作目录，累积到 422 个目录 / 246 MB。

    除测试收尾外，长驻进程也适用：弃用某个状态目录（实例迁移、沙箱切换）后
    先调本函数，再删目录才不会失败。

    注意：本函数只管仲裁连接；`Store` 的 `ota.db` 连接由 `Framework.close()`
    释放。只删目录而不关审计连接与库连接，Windows 上仍会失败。
    """
    with _LIVE_LOCK:
        gates = [g for g in _LIVE_GATES if g._conn is not None]  # noqa: SLF001
    released = 0
    for g in gates:
        try:
            g.close()
            released += 1
        except Exception:  # 收尾路径不应因单个连接异常中断
            pass
    return released


def _write_all(path: str, data: bytes, durable: bool = True) -> None:
    """单次系统调用追加并落盘。

    不用文本模式 `open(path, "a")`：实测多进程下既会丢行也会重复写。
    这里用 O_APPEND + os.write（必要时补齐短写），保证一条事件要么完整落盘
    要么抛错，不出现半行。

    `durable=True`（默认）额外 `os.fsync`。实测拆解（每条 append）：
      append + fsync   3.25 ms   <- 占总开销 99%
      append 无 fsync  0.50 ms
      SQLite 仲裁事务  0.03 ms   <- 互斥本身几乎免费
    所以性能瓶颈完全在 fsync，而它换来的是断电/强杀后审计事件不丢。默认开启；
    高频审计场景可关闭（见 `AuditLog(durable=False)` 与 OTA_AUDIT_FSYNC）。
    """
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]
        if durable:
            os.fsync(fd)
    finally:
        os.close(fd)


def fnv1a64(s: str) -> str:
    """确定性哈希，用于证据链。"""
    h = 1469598103934665603
    for b in s.encode("utf-8"):
        h ^= b
        h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return format(h, "016x")


def as_dict(e: AuditEvent) -> dict:
    """审计事件转可序列化字典（级联批次/落盘共用）。"""
    return {
        "event_id": e.event_id, "prev_hash": e.prev_hash,
        "event_type": e.event_type, "actor": e.actor,
        "target": e.target, "payload": e.payload, "timestamp": e.timestamp,
        "hash": e.hash, "origin_level": e.origin_level,
    }


def batch_digest(events: List[dict]) -> str:
    """批次摘要：对排序后的事件列表求确定性哈希，用于去重与完整性校验。"""
    return fnv1a64(json.dumps(events, sort_keys=True, ensure_ascii=False))


def event_hash(e: AuditEvent) -> str:
    """事件哈希覆盖全部语义字段（含前序哈希），用于链式防篡改校验。"""
    material = "|".join([
        e.prev_hash, e.event_type, e.actor,
        json.dumps(e.target, sort_keys=True, ensure_ascii=False),
        json.dumps(e.payload, sort_keys=True, ensure_ascii=False),
        e.timestamp, str(e.origin_level),
    ])
    return fnv1a64(material)


class AuditLog:
    """append-only 审计日志，带前序哈希。

    支持多进程共享同一 WAL：追加时加文件锁并先同步其他进程写入的尾部事件，
    因此 prev_hash 与 event_id 始终连续；`refresh()` 可增量读取外部新增事件。
    """

    def __init__(self, wal_path: str, durable: Optional[bool] = None):
        self.wal_path = wal_path
        self._lock = threading.RLock()
        # 落盘策略：默认 fsync（断电不丢事件）。可用环境变量 OTA_AUDIT_FSYNC=0
        # 或构造参数关闭，换取约 6 倍写入吞吐；关闭后进程崩溃可能丢最后几条事件，
        # 但单条 write 是原子的，不会写出半行或破坏哈希链。
        if durable is None:
            durable = os.environ.get("OTA_AUDIT_FSYNC", "1") not in ("0", "false", "False")
        self.durable = bool(durable)
        # 每个实例独立一条仲裁连接；跨实例/跨进程互斥由 SQLite 保证
        self._gate = _Gate(_gate_db_path(wal_path))
        self._events: List[AuditEvent] = []
        self._offset = 0            # 已读入的字节数
        self.corrupted: List[Dict] = []   # 无法解析的行（证据缺失，不静默丢弃）
        self._load()

    # ---- 读取 ----
    def _load(self) -> None:
        with self._lock:
            self._read_new_lines()

    def _read_new_lines(self) -> int:
        """增量读取 WAL 中尚未载入的完整行，返回新增事件数。"""
        if not os.path.exists(self.wal_path):
            return 0
        with open(self.wal_path, "rb") as f:
            # 用句柄 tell() 取真实末尾：os.path.getsize 走目录项元数据，
            # 并发追加期间可能返回陈旧值，导致漏读或误判截断。
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size < self._offset:        # 文件被截断或轮转：重新开始
                self._events = []
                self._offset = 0
                self.corrupted = []
            if size == self._offset:
                return 0
            f.seek(self._offset)
            data = f.read()
        parts = data.split(b"\n")
        tail = parts.pop()             # 末尾不完整行留到下次
        added = 0
        for raw in parts:
            line = raw.strip()
            if not line:
                continue
            try:
                d = json.loads(line.decode("utf-8"))
                self._events.append(AuditEvent(
                    event_id=d["event_id"],
                    prev_hash=d["prev_hash"],
                    event_type=d["event_type"],
                    actor=d["actor"],
                    target=d.get("target", {}),
                    payload=d.get("payload", {}),
                    timestamp=d["timestamp"],
                    hash=d["hash"],
                    origin_level=d.get("origin_level", 1),
                ))
                added += 1
            except (ValueError, KeyError, UnicodeDecodeError) as exc:
                # 损坏行不阻断启动，但记入 corrupted 并让 chain_valid() 报 False
                self.corrupted.append({"offset": self._offset, "error": str(exc)[:120]})
        self._offset += len(data) - len(tail)
        return added

    def refresh(self) -> int:
        """同步其他进程追加的事件，返回新增条数。"""
        with self._lock:
            return self._read_new_lines()

    # ---- 追加 ----
    def append(self, event_type: str, actor: str,
               target: Optional[Dict] = None, payload: Optional[Dict] = None,
               timestamp: str = "", origin_level: int = 1) -> AuditEvent:
        """追加事件并落盘（跨进程安全）。"""
        with self._lock:
            with self._gate.critical():
                self._read_new_lines()      # 先吃掉其他进程写入的尾部
                prev = self._events[-1].hash if self._events else "GENESIS"
                e = AuditEvent(
                    event_id="E" + str(len(self._events) + 1),
                    prev_hash=prev,
                    event_type=event_type,
                    actor=actor,
                    target=target or {},
                    payload=payload or {},
                    timestamp=timestamp or "T",
                    origin_level=origin_level,
                )
                e.hash = event_hash(e)
                line = (json.dumps(as_dict(e), ensure_ascii=False,
                                   sort_keys=True) + "\n").encode("utf-8")
                _write_all(self.wal_path, line, self.durable)
                self._events.append(e)
                self._offset += len(line)
        return e

    def close(self) -> None:
        """释放仲裁连接（进程退出或测试收尾时调用）。"""
        self._gate.close()

    def __del__(self) -> None:
        try:
            self._gate.close()
        except Exception:
            pass

    def verify(self) -> int:
        """校验哈希链。返回首个异常事件的下标，全部有效返回 -1。

        v1.1 缺口修复：原先只比对 prev_hash 与上一条记录的 hash 字段，
        攻击者改 payload 不改 hash 字段即可通过。现在逐条重算哈希。
        """
        prev = "GENESIS"
        for i, e in enumerate(self._events):
            if e.prev_hash != prev or e.hash != event_hash(e):
                return i
            prev = e.hash
        return -1

    def chain_valid(self) -> bool:
        """哈希链完整（链接连续、每条内容与哈希一致、且没有损坏行）。"""
        return not self.corrupted and self.verify() == -1

    def events(self, event_type: Optional[str] = None) -> List[AuditEvent]:
        if event_type is None:
            return list(self._events)
        return [e for e in self._events if e.event_type == event_type]

    def since(self, event_id: str) -> int:
        """返回该 event_id 之后的事件下标（用于续传游标，轮转后仍可用）。"""
        for i, e in enumerate(self._events):
            if e.event_id == event_id:
                return i + 1
        return 0

    def batch_since(self, index: int) -> List[AuditEvent]:
        """取指定索引之后的事件（用于级联上报）。"""
        return list(self._events[index:])

    def export_batch(self, index: int) -> List[dict]:
        """v1.2：导出可 JSON 序列化的审计批次（保留原事件 ID 与哈希）。"""
        return [as_dict(e) for e in self._events[index:]]

    def count(self) -> int:
        return len(self._events)

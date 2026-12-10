# -*- coding: utf-8 -*-
"""审计事件流 - append-only 本地 WAL + 哈希链（设计说明 2.7 节）。

单进程下够用；级联时通过 cascade.py 向上汇总。
哈希为确定性 FNV-1a 64 位，仅用于证据链，非密码学安全用途。
"""

import json
import os
import re
import sqlite3
import threading
import weakref
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Dict, Iterator, List, Optional, Tuple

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
    # Windows 上没有"打开失败就等一会儿"的语义，而轮转是"改名 → 建新段"两步，
    # 别的进程正好在这两步之间持有句柄时，os.open 会抛 PermissionError；
    # 改名恰在此刻完成时则是 FileNotFoundError。两者都是瞬态，重试即可。
    #
    # 实测（6 进程 × 30 条、max_events=2 的极限轮转压测）：不重试时 10 轮里有
    # 4 轮各崩 1~2 个进程，链本身没坏（criteria: verify_segments ok），但那些
    # 进程的 30 条业务事件全丢了 —— 客户端看到的是"写审计时崩了"。
    last = None
    for attempt in range(40):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            break
        except OSError as e:
            last = e
            time.sleep(0.005 * (1 + attempt // 8))
    else:
        raise last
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


def _encode_event(e: AuditEvent) -> bytes:
    """事件 -> 一行 UTF-8（含换行符）。写盘与估算长度共用，避免两处格式漂移。"""
    return (json.dumps(as_dict(e), ensure_ascii=False, sort_keys=True)
            + "\n").encode("utf-8")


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


# ---------------- 分段（轮转） ----------------
#
# 为什么要有分段：`audit.wal` 是单文件追加，守护循环每小时都能写满上千条，
# 默认参数下实测 5.4 MB/天、1.91 GB/年，单文件既不能归档也不能删。
#
# 为什么不能"到点就把旧文件挪走、新文件从头写"：那样每条链都得从 GENESIS 起，
# 文件边界上就断了，而且**看不出来** —— 每段单独校验都是完美的。
#
# 这里的做法：封存段 `audit-000001.wal`、`audit-000002.wal`…（定长编号，只增
# 不复用），新段的第一条记录是一条真实事件 `audit_segment_start`，它的
# `prev_hash` 就是上一段末条的哈希。于是"链"在文件边界上是字面连续的：按编号
# 顺序把文件串起来顺序读，就是一条完整链，不需要任何外部索引旁证。
#
# 编号必须连续（从 1 开始）：`verify_segments()` 会检查，段落被悄悄删掉会暴露。

SEGMENT_RE = re.compile(r"^audit-(\d{6})\.wal$")


def segment_path(wal_path: str, n: int) -> str:
    """第 n 段的封存路径（与活动段同目录）。"""
    return os.path.join(os.path.dirname(os.path.abspath(wal_path)),
                        "audit-%06d.wal" % n)


def list_segments(wal_path: str) -> List[Tuple[int, str]]:
    """已封存段，按序号升序返回 [(序号, 路径)]。

    只认 `audit-000001.wal` 这种定长编号，活动段 `audit.wal` 不算在内。
    不做模糊匹配：编号可解析才能证明"没有段落被悄悄删掉"。
    """
    d = os.path.dirname(os.path.abspath(wal_path))
    out: List[Tuple[int, str]] = []
    try:
        names = os.listdir(d)
    except OSError:
        # 目录不存在、无权限、只读挂载：都当作"没有封存段"。调用方会看到段数
        # 为 0 并在校验时报出具体问题，而不是整个请求 500。
        return out
    for name in names:
        m = SEGMENT_RE.match(name)
        if m:
            out.append((int(m.group(1)), os.path.join(d, name)))
    out.sort()
    return out


def _seq_of(event_id: str) -> int:
    """`E123` -> 123。非标准 ID 返回 0（调用方据此不做假设）。"""
    if isinstance(event_id, str) and event_id.startswith("E"):
        try:
            return int(event_id[1:])
        except ValueError:
            return 0
    return 0


def _event_from(d: Dict) -> AuditEvent:
    """字典 -> AuditEvent。缺字段抛 KeyError，由调用方决定是"损坏"还是"跳过"。"""
    return AuditEvent(
        event_id=d["event_id"], prev_hash=d["prev_hash"],
        event_type=d["event_type"], actor=d["actor"],
        target=d.get("target", {}), payload=d.get("payload", {}),
        timestamp=d["timestamp"], hash=d["hash"],
        origin_level=d.get("origin_level", 1))


def _scan_records(path: str) -> Tuple[List[AuditEvent], int]:
    """全量解析一个段文件，返回 (事件列表, 无法解析的行数)。

    文件不存在按空处理；其他读取错误（权限、只读挂载、被独占）向上抛，由
    `verify_segments` 转成"不可读"结论 —— 不能混进"坏行"里，那会把权限问题
    说成数据损坏。
    """
    events: List[AuditEvent] = []
    bad = 0
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return events, bad
    for raw in data.split(b"\n"):
        line = raw.strip()
        if not line:
            continue
        try:
            events.append(_event_from(json.loads(line.decode("utf-8"))))
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):
            bad += 1
    return events, bad


def _first_event(path: str) -> Optional[AuditEvent]:
    """取一个段文件的首条可解析事件（只读头部，不全量扫描）。

    `_on_shrink` 靠它区分"活动段被轮转换掉了"与"活动段被外部截断"——
    这两件事后果完全相反：前者要接上封存段继续写，后者是证据损坏。
    判据必须是链上的事实（首条的 prev_hash），而不是任何进程内计数。
    """
    try:
        with open(path, "rb") as f:
            for _ in range(64):            # 首条一般就是第一行；坏行往后让几步
                raw = f.readline()
                if not raw:
                    return None
                line = raw.strip()
                if not line:
                    continue
                try:
                    return _event_from(json.loads(line.decode("utf-8")))
                except (ValueError, KeyError, TypeError, UnicodeDecodeError):
                    continue
    except OSError:
        return None
    return None


def _last_event(path: str) -> Optional[AuditEvent]:
    """取一个段文件的末条可解析事件（从尾部反读，不全量扫描）。

    单条事件实测 326 字节，所以 64 KB 的尾部窗口一次就够；窗口内一行都没有时
    逐步放大窗口，最后退回全量扫描 —— 只有文件被外部改坏才会走到那条路上。

    末行写了一半（进程在 write 中途被杀）时 `json.loads` 失败，就退回到前一条，
    这正好是"最后一条真正落盘的事件"，接链哈希要的就是它。
    """
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            window = 65536
            while size > 0:
                start = max(0, size - window)
                f.seek(start)
                data = f.read(size - start)
                if start > 0:
                    cut = data.find(b"\n")     # 窗口首部可能是半行，丢掉
                    body = data[cut + 1:] if cut >= 0 else b""
                else:
                    body = data
                for raw in reversed(body.split(b"\n")):
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        return _event_from(json.loads(line.decode("utf-8")))
                    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
                        continue
                if start == 0:
                    return None
                window *= 4
    except OSError:
        # 不存在 / 无权限：都当作"读不出末条"。调用方（_adopt_segments /
        # _ensure_active）本来就不做假设，宁可不接链也不接错。
        return None
    return None


def segments_info(wal_path: str) -> List[Dict]:
    """分段清单（含活动段），供界面展示与运维排查。"""
    out: List[Dict] = []
    for n, p in list_segments(wal_path):
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.append({"segment": n, "file": os.path.basename(p), "active": False,
                    "bytes": st.st_size, "mtime": int(st.st_mtime)})
    try:
        st = os.stat(wal_path)
    except OSError:
        return out
    out.append({"segment": (out[-1]["segment"] + 1) if out else 1,
                "file": os.path.basename(wal_path), "active": True,
                "bytes": st.st_size, "mtime": int(st.st_mtime)})
    return out


def verify_segments(wal_path: str) -> Dict:
    """跨段校验整条链：封存段按编号升序接上活动段，逐条重算哈希。

    与 `AuditLog.verify()` 的分工：那个只看本进程内存里的视图（轮转后即活动段），
    所以能挂在每次 Web 请求上；这个要读全部封存段，成本 O(全部事件)，只在显式
    校验/运维巡检时跑。

    返回 {ok, events, segments, first_bad, file, reason}；`first_bad` 是全局下标，
    -1 表示全链有效。
    """
    seals = list_segments(wal_path)
    # 段数口径与 segments_info() 一致：含活动段，免得界面与校验各说一个数
    total_segments = len(seals) + (1 if os.path.exists(wal_path) else 0)
    for i, (n, _p) in enumerate(seals, start=1):
        if n != i:
            return {"ok": False, "events": 0, "segments": total_segments,
                    "first_bad": 0, "file": None,
                    "reason": "段编号不连续：缺少 audit-%06d.wal" % i}
    files = [(os.path.basename(p), p) for _n, p in seals]
    if os.path.exists(wal_path):
        files.append((os.path.basename(wal_path), wal_path))
    if not files:
        return {"ok": True, "events": 0, "segments": 0,
                "first_bad": -1, "file": None, "reason": ""}
    prev = "GENESIS"
    total = 0
    for name, path in files:
        try:
            events, bad = _scan_records(path)
        except OSError as exc:
            return {"ok": False, "events": total, "segments": total_segments,
                    "first_bad": total, "file": name,
                    "reason": "段文件不可读: %s (%s)" % (name, exc)}
        if total == 0 and events and events[0].event_type == "audit_segment_start" \
                and events[0].prev_hash != "GENESIS":
            # 首条就是接链事件说明它前面还有段，但一个都不是编号连续的封存段：
            # 典型原因是迁移/备份只拷了 audit.wal，漏了 audit-*.wal。
            return {"ok": False, "events": len(events),
                    "segments": total_segments, "first_bad": 0, "file": name,
                    "reason": "缺少前序封存段：%s 的首条是接链事件（prev_hash=%s），"
                              "但目录里没有更早的 audit-*.wal" %
                              (name, events[0].prev_hash[:12])}
        if bad:
            return {"ok": False, "events": total, "segments": total_segments,
                    "first_bad": total, "file": name,
                    "reason": "有 %d 行无法解析" % bad}
        for j, e in enumerate(events):
            if e.prev_hash != prev or e.hash != event_hash(e):
                return {"ok": False, "events": total + len(events),
                        "segments": total_segments, "first_bad": total + j,
                        "file": name,
                        "reason": "第 %d 条哈希断裂（%s）" % (total + j + 1, name)}
            prev = e.hash
        total += len(events)
    return {"ok": True, "events": total, "segments": total_segments,
            "first_bad": -1, "file": None, "reason": ""}


class AuditLog:
    """append-only 审计日志，带前序哈希。

    支持多进程共享同一 WAL：追加时加文件锁并先同步其他进程写入的尾部事件，
    因此 prev_hash 与 event_id 始终连续；`refresh()` 可增量读取外部新增事件。
    """

    def __init__(self, wal_path: str, durable: Optional[bool] = None,
                 max_bytes: int = 0, max_events: int = 0):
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
        # ---- 分段轮转（v2.12）----
        # 两个阈值都为 0 表示不轮转：默认行为与 v2.11 完全一致，只有显式配置
        # 才启用（`serve --audit-rotate-mb`）。库用户/测试因此不受影响。
        self.max_bytes = max(0, int(max_bytes or 0))
        self.max_events = max(0, int(max_events or 0))
        self._segment = 1            # 本进程认的活动段序号（1 = 从未轮转）
        # 活动段内的事件数。不能用 len(_events)：轮转方内存里仍留着旧段事件，
        # 用它判断 max_events 会导致"每次 append 都轮转一次"。
        self._active_events = 0
        # _events[0] 之前那条事件的哈希。重启后内存里只有活动段，校验要从这里
        # 起步才算得对；从未轮转过时它就是 GENESIS，与旧行为完全一样。
        self._base_hash = "GENESIS"
        self._last_seq = 0           # 全局事件序号，跨段单调（event_id 靠它不重号）
        self._truncated = False      # 活动段曾被外部截断（证据缺失，chain_valid 报假）
        self.rotations = 0
        # 上一次轮转被拒的具体原因。Web 要把它透给运维 —— "未轮转"三个字配上三种
        # 完全不同的成因（空段/仅接链事件/文件被占用），排查方向差得很远。
        self.last_rotate_reason = ""
        # 封存段的条数缓存：{段序号: (文件大小, 条数)}。封存段一旦写完就不再变，
        # 所以按大小做键即可安全复用；段被替换/删除时 list_segments 里就没有它了。
        # 为什么要缓存：total_events() 挂在每次 health/overview 上，256MB 的段
        # 每请求读一遍会把界面拖死，而封存段本来是不变的。
        self._seg_counts: Dict[int, Tuple[int, int]] = {}
        self._load()

    def _bump_seq(self, seq: Optional[int]) -> None:
        """抬高全局事件序号，**只增不减**。

        为什么需要这道约束：`_last_seq` 决定下一个 event_id。多处赋值点原先都是
        `if seq: self._last_seq = seq`，只要某次从**落后的视图**里读到一条旧事件
        （比如活动段已被轮转换掉、本地 offset 还指着它），序号就会往回跳，
        接下来的接链事件写成 E3 —— 实测抓到过（压测 7/10 复现：段 149 末条 E298、
        段 150 首条 E3）。

        事件序号是"跨段单调"的，实现上就必须真的单调。
        """
        if seq and seq > self._last_seq:
            self._last_seq = seq

    # ---- 读取 ----
    def _load(self) -> None:
        with self._lock:
            # 先看封存段：本进程若在轮转之后才起来，内存里只装活动段，链的起点
            # 和事件序号都从封存段末条接过来。
            self._adopt_segments()
            # 轮转中断（改名完成、新段未建）时活动段不存在。只读进程不会 append，
            # 不在这里修就会看到"0 条事件 + 链有效"——比报错更误导。
            self._ensure_active()
            self._read_new_lines()

    def _read_new_lines(self) -> int:
        """增量读取 WAL 中尚未载入的完整行，返回新增事件数。"""
        if not os.path.exists(self.wal_path):
            return 0
        # exists 与 open 之间仍有窗口：轮转方正好在这两步之间把活动段改名走
        # （FileNotFoundError），或 Windows 上文件句柄尚未释放（PermissionError）。
        # 实测（6 进程极限轮转）：不处理时 10 轮里 2 轮有进程在 __init__ 就崩。
        # 返回 0 是安全的 —— 视图落后由 _adopt_segments / _ensure_active 兜住，
        # 而 append 每次都会再读一次。
        f = None
        for attempt in range(40):
            try:
                f = open(self.wal_path, "rb")
                break
            except FileNotFoundError:
                return 0
            except OSError:
                time.sleep(0.005 * (1 + attempt // 8))
        if f is None:
            return 0
        with f:
            # 用句柄 tell() 取真实末尾：os.path.getsize 走目录项元数据，
            # 并发追加期间可能返回陈旧值，导致漏读或误判截断。
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size < self._offset:        # 文件变小：轮转（我们落后了）或被截断
                self._on_shrink()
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
                self._events.append(_event_from(json.loads(line.decode("utf-8"))))
                added += 1
            except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
                # 损坏行不阻断启动，但记入 corrupted 并让 chain_valid() 报 False
                self.corrupted.append({"offset": self._offset, "error": str(exc)[:120]})
        self._offset += len(data) - len(tail)
        self._active_events += added
        if self._events:
            # 不能直接赋：落后视图里的旧事件会把序号往回拉（见 _bump_seq）
            self._bump_seq(_seq_of(self._events[-1].event_id))
        return added

    # ---- 分段轮转 ----
    def _on_shrink(self) -> None:
        """活动段变小：要么是轮转（我们落后了），要么是被外部截断。

        两种情况偏移都失效，但语义完全不同，必须分开处理：
          - 轮转：接上封存段的哈希继续写，链仍是完整的；
          - 截断：证据被破坏。这里置 `_truncated` 让 chain_valid() 报假，而不是
            像旧实现那样静默从 GENESIS 重新起链 —— 后者会让"被删掉一段"看起来
            和正常文件一模一样，这是审计日志最不该有的行为。

        判据必须是**链上的事实**，不能是进程内的 `_segment` 计数。
        实测（6 进程 × 30 条、max_events=2 压测，10 次里 50% 复现）：
        多方同时轮转时 `_segment` 是"我上次看到的最大段号"，与"我此刻落后多少"
        不是一回事。原判据 `n + 1 <= self._segment` 会命中，把轮转误判成截断，
        于是视图 reset 到 GENESIS，接下来写的接链事件 prev_hash 落到前段之外、
        event_id 从 E1 重新编号（现场抓到的证据：段 59 末条 E118、段 60 首条 E3）。
        链从此永久断裂，而且每一段自己看都连续 —— 最难排查的那种损坏。

        现在的分类：
        判据（只看磁盘事实，不看任何进程内计数）：**是否读到了比我已知序号
        更大的事件**。轮转后新段的接链事件一定是新的全局序号；文件被截短时不
        可能凭空多出更大的序号。两处都要看，因为它们分别覆盖不同情形：

          * 封存段末条序号更大 —— 别人封存了包含我尚未见到的事件的新段；
          * 活动段首条序号更大 —— 别人封存了**恰好只含我写过的事件**的那个段，
            此时封存段末条序号与我相等，只看上一处会漏判，进而把轮转误判成
            截断（实测：slow 写 3 条、fast 用 max_events=3 轮转，正好命中）。
        """
        newer = False
        seals = list_segments(self.wal_path)
        if seals:
            last = _last_event(seals[-1][1])
            if last is not None and (_seq_of(last.event_id) or 0) > self._last_seq:
                newer = True
        if not newer:
            first = _first_event(self.wal_path)
            if first is not None and (_seq_of(first.event_id) or 0) > self._last_seq:
                newer = True
        if newer and self._adopt_segments(force=True):
            return
        # 没有更新的封存段可接
        self._events = []
        self._offset = 0
        self._active_events = 0
        self.corrupted = []
        # 不把 _base_hash 打回 GENESIS：即使真被截断，后续事件也要从**已知的
        # 上一条哈希**往后接。打回 GENESIS 等于自己动手把链接改坏一次，
        # 而 _truncated 已经足够让 chain_valid() 报假了。
        self._truncated = True
        return
        # 活动段不是我的延续、也没有更新的封存段可接：同样不 reset 到 GENESIS，
        # 保持 _base_hash 与 _last_seq，让链从这里继续（宁可留一个空洞，也不制造
        # 倒序的 event_id）。
        self._events = []
        self._offset = 0
        self._active_events = 0
        self.corrupted = []
        self._truncated = True

    def _adopt_segments(self, force: bool = False) -> bool:
        """发现比本地视图更新的封存段时，把视图切到最新段。返回是否切换过。

        判据是"封存段编号 + 1 是否超过本进程认的活动段序号"，不是"文件大小变了"：
        后者区分不了轮转与截断。段序号只增不减，所以这个判断对多次轮转、以及对
        "进程在轮转之后很久才启动"都成立。

        `force=True` 供 `_on_shrink` 使用：那里已经用链上事实确认了"活动段被换
        掉了"，此时 `_segment` 计数可能恰好等于 n+1（多方轮转下常有的情形），
        再按它拦一次就会退回 GENESIS。
        """
        seals = list_segments(self.wal_path)
        if not seals:
            return False
        n, path = seals[-1]
        if not force and n + 1 <= self._segment:
            return False
        last = _last_event(path)
        if last is None:
            # 封存段读不出末条（被改坏）：不做任何假设，交给全链校验去报
            return False
        self._events = []
        self._offset = 0
        self._active_events = 0
        self.corrupted = []
        self._base_hash = last.hash
        self._bump_seq(_seq_of(last.event_id))
        self._segment = n + 1
        self._truncated = False
        return True

    def _ensure_active(self) -> None:
        """活动段缺失但已有封存段：补出首条接链事件。

        轮转是"改名 -> 建新段"两步。若在两步之间进程被杀或掉电，活动段就不存在。
        此时直接 append 会让 prev 退回 GENESIS：每段自己看都连续，链在文件边界
        上却断了 —— 这是最难发现的一类损坏，所以写前必须先补。

        正常路径（活动段存在）只做一次 `os.path.exists` 就返回，不会碰仲裁库。
        """
        if os.path.exists(self.wal_path):
            return
        if not list_segments(self.wal_path):
            return
        with self._gate.critical():
            if os.path.exists(self.wal_path):     # 别的进程可能刚补过
                return
            seals = list_segments(self.wal_path)
            if not seals:
                return
            n, path = seals[-1]
            last = _last_event(path)
            if last is None:
                return
            self._events = []
            self._offset = 0
            self._active_events = 0
            self.corrupted = []
            self._base_hash = last.hash
            self._bump_seq(_seq_of(last.event_id))
            self._segment = n + 1
            self._truncated = False
            self._write_segment_start(n + 1, os.path.basename(path),
                                      last.hash, self._last_seq, 0)
            self._read_new_lines()

    def _write_segment_start(self, n: int, sealed: str, prev_hash: str,
                             prev_seq: int,
                             sealed_events: int) -> Tuple[AuditEvent, int]:
        """写新段首条 `audit_segment_start`，把"文件边界"钉进哈希链本身。

        为什么不用外部索引文件记录段与段的衔接：索引和数据一旦不同步，链就说不清
        是谁错。让新段第一条记录直接指向上段末条哈希，链就是字面连续的，校验只需
        按编号顺序读文件，不需要任何旁证。
        """
        e = AuditEvent(
            event_id="E%d" % (prev_seq + 1),
            prev_hash=prev_hash,
            event_type="audit_segment_start",
            actor="audit",
            target={"segment": n},
            payload={"segment": n, "sealed": sealed, "sealed_events": sealed_events},
            timestamp=datetime.now(timezone.utc).astimezone().isoformat(
                timespec="seconds"),
            origin_level=self._events[-1].origin_level if self._events else 1,
        )
        e.hash = event_hash(e)
        line = _encode_event(e)
        # 接链锚点必须落盘：它丢了，后续事件的 prev_hash 就指向不存在的记录
        _write_all(self.wal_path, line, True)
        return e, len(line)

    def _need_rotate(self) -> bool:
        if self.max_bytes and self._offset >= self.max_bytes:
            return True
        if self.max_events and self._active_events >= self.max_events:
            return True
        return False

    def _rotate(self) -> bool:
        """封存当前活动段并开启新段。必须在仲裁临界区内调用。"""
        if not os.path.exists(self.wal_path) or os.path.getsize(self.wal_path) == 0:
            self.last_rotate_reason = "活动段不存在或为空，没有可封存的内容"
            return False
        self._read_new_lines()      # 落盘前先吃掉别人的尾巴，接链哈希才准
        if not self._events:
            # 文件非空却一条都解析不出来：拿不到接链哈希。此时封存只能用 GENESIS
            # 起新段，链断在文件边界上而新段自己看着还连续 —— 比不轮转糟糕得多。
            self.last_rotate_reason = "活动段内容无法解析，拿不到接链哈希，拒绝封存"
            return False
        if (self._active_events <= 1
                and self._events[-1].event_type == "audit_segment_start"):
            # 段里除了接链事件什么都没有：再封存只会产生一个"空段"，让段数虚高、
            # 归档包里多出无内容的文件。手工连点按钮就会踩到，直接拒绝。
            self.last_rotate_reason = "当前段只有接链事件，无需再封存"
            return False
        seals = list_segments(self.wal_path)
        n = (seals[-1][0] if seals else 0) + 1
        target = segment_path(self.wal_path, n)
        while os.path.exists(target):      # 编号被历史残留占住：顺延，绝不复用
            n += 1
            target = segment_path(self.wal_path, n)
        moved = False
        for _ in range(20):
            try:
                os.replace(self.wal_path, target)
                moved = True
                break
            except OSError:
                # Windows：别的进程正好开着这个文件（它每次 append 都开-写-关）。
                # 重试一小会儿；仍失败就放弃本轮 —— 下次 append 会再试，不影响正确性。
                time.sleep(0.01)
        if not moved:
            self.last_rotate_reason = ("活动段正被其他进程占用（Windows 文件锁），"
                                       "稍后重试即可")
            return False
        # 接链基准取自**刚封存的那个文件**，不取内存视图。
        # 内存视图可能落后于本段实际内容（别的进程写过、我们没读到），
        # 那会让新段首条指向一条早就不在段尾的事件 —— 链在文件边界上断掉，
        # 而两段各自看都连续，这种损坏最难发现。磁盘末条才是事实。
        tail = _last_event(target)
        if tail is not None:
            prev_hash = tail.hash
            self._bump_seq(_seq_of(tail.event_id))
        else:
            prev_hash = self._events[-1].hash if self._events else "GENESIS"
        e, nbytes = self._write_segment_start(
            n, os.path.basename(target), prev_hash, self._last_seq,
            self._active_events)
        self._segment = n + 1
        self._events.append(e)
        self._active_events = 1
        self._offset = nbytes
        self._bump_seq(_seq_of(e.event_id))
        self.rotations += 1
        self.last_rotate_reason = ""
        return True

    def rotate_now(self) -> bool:
        """手工触发一次轮转（运维命令 / 验证用）。"""
        with self._lock:
            with self._gate.critical():
                self._read_new_lines()
                return self._rotate()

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
                self._ensure_active()       # 上次轮转中断则补出接链事件
                if self._need_rotate():
                    self._rotate()
                prev = self._events[-1].hash if self._events else "GENESIS"
                # event_id 必须用全局序号：轮转后内存视图不再是全部事件，用
                # len(_events)+1 会在重启后从 E1 重新编号，出现重号。
                nxt = self._last_seq + 1 if self._last_seq else len(self._events) + 1
                e = AuditEvent(
                    event_id="E" + str(nxt),
                    prev_hash=prev,
                    event_type=event_type,
                    actor=actor,
                    target=target or {},
                    payload=payload or {},
                    timestamp=timestamp or "T",
                    origin_level=origin_level,
                )
                e.hash = event_hash(e)
                line = _encode_event(e)
                _write_all(self.wal_path, line, self.durable)
                self._events.append(e)
                self._offset += len(line)
                self._active_events += 1
                if self._last_seq < nxt:
                    self._last_seq = nxt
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
        prev = self._base_hash
        for i, e in enumerate(self._events):
            if e.prev_hash != prev or e.hash != event_hash(e):
                return i
            prev = e.hash
        return -1

    def chain_valid(self) -> bool:
        """本视图内的链完整（链接连续、内容与哈希一致、无损坏行、无截断）。

        范围说明：只覆盖内存里的这一段（轮转后即活动段），起点取自 `_base_hash`。
        跨段全链校验用 `verify_all()` —— 它要读全部封存段，成本 O(全部事件)，
        不适合挂在每次请求上（Web 的 health 每个请求都会调 chain_valid）。
        """
        return not self.corrupted and not self._truncated and self.verify() == -1

    def verify_all(self) -> Dict:
        """跨段校验整条链（封存段 + 活动段），供显式校验与运维巡检使用。"""
        return verify_segments(self.wal_path)

    def segments(self) -> List[Dict]:
        """分段清单（含活动段），供界面展示与排查。"""
        return segments_info(self.wal_path)

    def rotation_stats(self) -> Dict:
        """轮转相关的运行状态（只读，供 health / 页面展示）。"""
        segs = segments_info(self.wal_path)
        return {"segment": self._segment, "segments": len(segs),
                "active_events": self._active_events,
                "total_bytes": sum(x["bytes"] for x in segs),
                "rotations": self.rotations,
                "max_bytes": self.max_bytes, "max_events": self.max_events,
                "truncated": self._truncated}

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
        """v1.2：导出可 JSON 序列化的审计批次（保留原事件 ID 与哈希）。

        范围是本视图（轮转后即活动段）。跨段导出用 `export_after()`。
        """
        return [as_dict(e) for e in self._events[index:]]

    def export_after(self, cursor_id: str = "") -> Tuple[List[dict], str, bool]:
        """导出一批从 `cursor_id` 之后的未上报事件（跨封存段 + 活动段）。

        返回 (事件列表, 新游标 event_id, 游标是否找到)。新游标取最后一条的
        event_id；没有新事件时原样返回入参。

        为什么游标是 event_id 而不是索引：
          `count()` / `export_batch(索引)` 都基于**内存视图**。单文件时代视图就是全部
          事件，索引成立；轮转后视图只剩活动段，重启那一刻索引就指向了另一处 ——
          实测 20 条事件轮转后重启 count=5、旧索引 15 越界，重置后只上报活动段，
          封存段里的未上报事件永久丢失。event_id 是跨段唯一的全局序号，才能当游标。

        游标找不到时（段被归档移走、状态目录被重置、旧版整数游标）**从头导出**：
        上级按 batch_hash 幂等去重，重传无副作用，漏传才是事故。

        无法解析的行按原有方式跳过（计入 `corrupted`，`chain_valid()` 会报不健康）；
        这里不因单行坏掉就卡住上报，否则守护循环每轮都会失败且问题照样存在。
        """
        if cursor_id:
            # 快路径：游标还在活动段内 —— 不碰封存段，成本与事件数无关
            for i, e in enumerate(self._events):
                if e.event_id == cursor_id:
                    tail = self._events[i + 1:]
                    return ([as_dict(x) for x in tail],
                            tail[-1].event_id if tail else cursor_id, True)
        seals = list_segments(self.wal_path)
        found = not cursor_id
        out: List[dict] = []
        for _n, path in seals:
            events, _bad = _scan_records(path)
            for e in events:
                if found:
                    out.append(as_dict(e))
                elif e.event_id == cursor_id:
                    found = True
        cursor_found = found
        if not found:
            # 游标已不在现有任何段里：从头重传，绝不留空档
            out = []
            for _n, path in seals:
                events, _bad = _scan_records(path)
                out.extend(as_dict(e) for e in events)
        out.extend(as_dict(e) for e in self._events)
        # 去重：单进程内轮转不会清理内存视图，`_events` 仍装着已封存的历史事件，
        # 于是"封存段 + 内存视图"是重叠的（实测 16 + 18 -> 34，重复 16 条）；
        # 而重启后两者互补。按 event_id（全局唯一序号）保序去重，两种情况都对。
        seen = set()
        uniq: List[dict] = []
        for d in out:
            eid = d.get("event_id")
            if eid in seen:
                continue
            seen.add(eid)
            uniq.append(d)
        new_cursor = uniq[-1]["event_id"] if uniq else (cursor_id or "")
        return uniq, new_cursor, cursor_found


    def count(self) -> int:
        """**活动段**内的事件数（本进程视图）。

        注意：轮转后这不是"总事件数"。界面上任何写"共 N 条事件"的地方都必须用
        `total_events()` —— 用这个会把封存段里的历史说成不存在。实测踩过：
        8 条事件（7 封存 + 1 活动），界面三处都显示 1 条。
        """
        return len(self._events)

    def _segment_records(self, path: str) -> int:
        """段文件里的记录条数（非空行数，不做 JSON 解析）。

        数行而不是解析事件：成本主要在 IO，解析 80 万行 JSON 是纯浪费；而
        "有多少条记录"本来就等于行数，解析失败的坏行另有 corrupted 计数单独报。
        """
        size = 0
        try:
            size = os.stat(path).st_size
        except OSError:
            return 0
        try:
            with open(path, "rb") as f:
                return sum(1 for raw in f.read().split(b"\n") if raw.strip())
        except OSError:
            return 0

    def total_events(self) -> int:
        """跨全部封存段 + 活动段的事件总数。

        成本：首次调用要读一遍每个封存段（封存段不可变，结果按段大小缓存，
        之后是 O(段数) 的 stat）。段很大的机器上第一次会有一次性延迟，这是
        "要给出真实总数"必须付的代价 —— 不缓存就得每请求重读，更不可接受。
        """
        total = self._active_events
        for n, path in list_segments(self.wal_path):
            try:
                size = os.stat(path).st_size
            except OSError:
                continue
            cached = self._seg_counts.get(n)
            if cached and cached[0] == size:
                total += cached[1]
                continue
            cnt = self._segment_records(path)
            self._seg_counts[n] = (size, cnt)
            total += cnt
        return total

    def sealed_segments(self) -> int:
        """已封存的段数（不含活动段）。"""
        return len(list_segments(self.wal_path))

    def _tail_lines(self, path: str, need: int) -> List[bytes]:
        """从文件尾部倒着读，凑够 need 条非空行。读不出来就返回已读到的部分。

        为什么不整文件读：段上限 256MB，"最近 20 条审计"为这个读 256MB 不值。
        从尾部按块回退，正常情况只碰最后 128KB。
        """
        chunk = 128 * 1024
        try:
            size = os.stat(path).st_size
        except OSError:
            return []
        data = b""
        pos = size
        while pos > 0:
            step = min(chunk, pos)
            pos -= step
            try:
                with open(path, "rb") as f:
                    f.seek(pos)
                    data = f.read(step) + data
            except OSError:
                return []
            lines = [x for x in data.split(b"\n") if x.strip()]
            # 第一块可能把首行截断（行边界不在块起点），所以要么读到文件头，
            # 要么多凑一条再丢掉最前面那条不完整的。
            if pos == 0:
                return lines[-need:] if need else lines
            if len(lines) > need:
                return lines[-(need + 1):][1:]
        return [x for x in data.split(b"\n") if x.strip()][-need:]

    def tail_events(self, n: int) -> List[AuditEvent]:
        """最近 n 条事件，必要时跨到封存段（从最新段往回凑）。

        仪表盘"最近审计"要的是**时间上最近**的几条，而轮转刚发生时活动段里
        只有接链事件一条 —— 只看视图会让"最近审计"只剩 1 行，像是审计没在写。
        成本按 n 计，不随历史总量增长。
        """
        if n <= 0:
            return []
        out: List[AuditEvent] = list(self._events)
        if len(out) >= n:
            return out[-n:]
        need = n - len(out)
        for _n, path in reversed(list_segments(self.wal_path)):
            got: List[AuditEvent] = []
            for raw in self._tail_lines(path, need):
                try:
                    got.append(_event_from(json.loads(raw.decode("utf-8"))))
                except (ValueError, KeyError, TypeError, UnicodeDecodeError):
                    continue
            out = got + out
            if len(out) >= n:
                break
            need = n - len(out)
        # 去重：同进程内轮转不清理 _events，于是"封存段 + 视图"重叠。
        # 实测 28 条会被算成 53 条（5 段 × 5 + 28）。按 event_id 保序去重。
        seen = set()
        uniq: List[AuditEvent] = []
        for e in out:
            if e.event_id in seen:
                continue
            seen.add(e.event_id)
            uniq.append(e)
        return uniq[-n:]

    def scan_all_events(self) -> List[AuditEvent]:
        """按时间顺序返回**全部**事件（封存段 + 活动段，按 event_id 去重）。

        成本 O(全部事件) —— 只在"含封存段"的显式查询里用，不要挂到每次刷新上。
        去重的理由与 export_after 相同：同进程内轮转不清理内存视图，于是
        "封存段 + 视图"在轮转过的进程里是重叠的。
        """
        out: List[AuditEvent] = []
        for _n, path in list_segments(self.wal_path):
            events, _bad = _scan_records(path)
            out.extend(events)
        out.extend(self._events)
        seen = set()
        uniq: List[AuditEvent] = []
        for e in out:
            if e.event_id in seen:
                continue
            seen.add(e.event_id)
            uniq.append(e)
        uniq.sort(key=lambda e: _seq_of(e.event_id))
        return uniq

# -*- coding: utf-8 -*-
"""验证脚本的工作目录管理。

为什么需要这个模块：
    各验证脚本原本自己拼 `.ota-state/<prefix>_<pid>`，跑完只删单用例子目录，
    从不删整个工作根。结果是每跑一次回归，就在 `.ota-state` 下留一个包含几十个
    SQLite 库与审计日志的目录；累积到 422 个目录 / 246 MB 时已经很难分辨哪些
    是真实状态、哪些是测试垃圾。

设计要点：
    1. 退出时清理（含异常退出）。用 atexit 而不是在末尾 rmtree —— 验证脚本
       中途 `sys.exit(1)` 或断言失败抛异常时，末尾代码根本走不到。
    2. Windows 上连接未关闭会占住文件句柄，rmtree 报 WinError 32。收尾时先
       关闭 Store/Framework/AuditLog 再重试删除（详见 `_release_handles`）。
    3. 清理失败**不抛异常**：验证脚本的价值在于断言结果，不能被收尾问题掩盖。
       失败时打印一行提示并保留目录，便于事后查看现场。
"""

import atexit
import gc
import os
import shutil
import tempfile
import time


def _release_handles() -> None:
    """释放进程里所有还开着的状态连接（审计仲裁 + SQLite 库）。

    Windows 上文件句柄是删除的硬门槛。验证脚本会创建大量 `Framework` /
    `Store` / `AuditLog` 对象且多半不显式 `close()`（脚本关注断言，不关注收尾）。

    为什么不能只扫 `sqlite3.Connection`：实测直接按 Connection 类型扫描抓不到
    全部句柄（`gc.get_objects()` 只返回被 GC 追踪的对象，`sqlite3.Connection`
    并不总是被追踪）。实测现象是扫描后仍报「剩余连接 1」而 97 个文件一个都删
    不掉。因此改为关闭**持有连接的上层对象**：`Store` / `Framework` / `AuditLog`
    都是普通 Python 对象，一定能被 GC 看到。

    只在进程退出时调用，不存在与运行期线程竞争的问题。
    """
    from ota.auditor import AuditLog, close_gates
    from ota.engine import Framework
    from ota.storage import Store

    close_gates()
    gc.collect()
    targets = (Store, AuditLog, Framework)
    closed = 0
    for obj in gc.get_objects():
        if isinstance(obj, targets):
            try:
                obj.close()
                closed += 1
            except Exception:  # 收尾路径不应因单个对象异常中断
                pass
    if os.environ.get("OTA_SANDBOX_DEBUG"):
        print("  [dbg] 关闭状态对象 %d 个" % closed, flush=True)
    gc.collect()


def _force_rmtree(path: str, tries: int = 5) -> None:
    """尽力删除目录；句柄未释放时重试，最终失败则保留现场并提示。"""
    for i in range(tries):
        _release_handles()
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return
        time.sleep(0.05 * (i + 1))
    print("  [提示] 工作目录未能清理（可能仍有句柄未释放）：%s" % path)


def work_dir(name: str, base: str = "") -> str:
    """返回一个干净的、退出时自动清理的工作目录。

    默认放**系统临时目录**，不放项目里的 `.ota-state`。原因（v2.10.3 实测）：
    Windows 上只要还有任一连接/线程持有句柄，目录就删不掉；验证脚本里有守护
    线程、multiprocessing 子进程、Web 服务器线程，收尾时机不可控，清理成功率
    不稳定（实测同一条脚本三次运行，两次删净、一次全留）。把沙箱放系统临时
    目录后，即使偶尔删不掉也只污染 temp，不会让项目的状态目录混入测试垃圾 ——
    这才是「`.ota-state` 里分不清哪个是真实实例状态」的根因。

    name 建议带 pid（同一台机器并行跑多份回归时互不冲突）。
    base 可显式指定（需要把沙箱放在别处时用，例如要跨进程共享固定路径）。
    """
    root = base or os.path.join(tempfile.gettempdir(), "ota_verify")
    path = os.path.join(root, name)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    atexit.register(_force_rmtree, path)
    return path

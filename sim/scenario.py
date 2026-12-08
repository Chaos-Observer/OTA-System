# -*- coding: utf-8 -*-
"""场景运行器 - 把虚拟时钟、虚拟设备、级联网络与生产框架接起来。

所有框架实例都用同一个 SimClock；模拟层只安排事件发生顺序，
不修改 ota/ 包任何代码。
"""

import atexit
import os
import shutil
import tempfile
from typing import Dict, List, Optional

from ota import AuditLog, Framework, Rollout, Store
from ota.models import Run, ScriptResult, TaskState
from ota.rules import load_archive, load_instance

from .boundary import BoundaryLog
from .clock import SimClock
from .device import DeviceBehavior, VirtualDevice
from .network import Network
from .node import SimNode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = os.path.join(ROOT, "config")


class SimScenario:
    """一次可复现的离散事件模拟。

    参数：
      name       - 场景名（用于独立状态目录）
      levels     - 级联层数，1 = 单层；设备挂在最底层
      stale_after- 子节点视图过期阈值（秒）
    """

    def __init__(self, name: str, levels: int = 1, stale_after: float = 0.0,
                 timeout_sec: Optional[float] = None):
        self.name = name
        self.timeout_sec = timeout_sec
        self.clock = SimClock()
        self.boundary = BoundaryLog(self.clock)
        self.clock.boundary = self.boundary
        self.network = Network(self.clock, self.boundary)
        # 每次运行使用独立临时目录：重复运行同一场景不会复用上一次的锁与切换单
        self.root = tempfile.mkdtemp(prefix="ota_sim_%s_" % name)
        atexit.register(shutil.rmtree, self.root, True)
        self.nodes: List[SimNode] = []
        self.trace: List[dict] = []
        for level in range(1, levels + 1):
            d = os.path.join(self.root, "L%d" % level)
            os.makedirs(d, exist_ok=True)
            fw = Framework(level, Store(os.path.join(d, "ota.db")),
                           AuditLog(os.path.join(d, "audit.wal")),
                           node_id="L%d" % level, clock=self.clock,
                           stale_after=stale_after)
            node = SimNode("L%d" % level, level, fw, self.network, self.clock)
            if self.nodes:
                node.set_upper(self.nodes[-1])   # level N -> N-1 -> ... -> 1
            self.nodes.append(node)
        self.leaf = self.nodes[-1]
        self.run: Optional[Run] = None
        self.devices: Dict[str, VirtualDevice] = {}
        self.started: set = set()
        self.daemon_count = 0
        self._synced = False
        SimScenario._open.append(self)

    _open = []

    def close(self) -> None:
        """关闭底层 SQLite 连接，便于 Windows 上删除沙箱目录。"""
        for node in self.nodes:
            try:
                node.fw.store.close()
            except Exception:
                pass

    @classmethod
    def close_all(cls) -> None:
        for sc in list(cls._open):
            sc.close()
        cls._open.clear()

    @property
    def fw(self) -> Framework:
        return self.leaf.fw

    def setup_instance(self, behaviors: List[DeviceBehavior]) -> None:
        """在最底层框架注册实例与版本档。"""
        inst = load_instance(os.path.join(CFG, "instances", "robot-mcu-v2.yaml"))
        inst.device_selector.member_snapshot = [b.device_id for b in behaviors]
        if self.timeout_sec is not None:
            inst.strategy.timeout_sec = int(self.timeout_sec)
        self.fw.register_instance(inst)
        for ver, fn in (("1.0.0", "mcu-1.0.0.json"), ("2.0.0", "mcu-2.0.0.json")):
            self.fw.publish_archive(load_archive(os.path.join(CFG, "manifests", fn)))
        arc = load_archive(os.path.join(CFG, "manifests", "mcu-2.0.0.json"))
        v3 = type(arc)(**{**arc.__dict__, "version": "3.0.0", "manifest_hash": "sha256:v3"})
        self.fw.publish_archive(v3)

    def start_run(self, target_version: str, behaviors: List[DeviceBehavior],
                  rollout: Optional[Rollout] = None) -> Run:
        """创建切换单并把每台设备接到框架回传接口。"""
        self.setup_instance(behaviors)
        self.target = target_version
        self.run = self.fw.create_run(
            self.fw.store.list_instances()[0].instance_id,
            "sim-operator", target_version, rollout=rollout)
        self._attach_devices(self.run, behaviors)
        return self.run

    def attach_run(self, run: Run, behaviors: List[DeviceBehavior]) -> None:
        """把设备接到已有切换单（如 confirm_rollback 生成的回退单）。"""
        self.target = run.target_version
        self._attach_devices(run, behaviors)

    def _attach_devices(self, run: Run, behaviors: List[DeviceBehavior]) -> None:
        self.run = run
        self._synced = False
        self.devices = {}
        self.started = set()
        by_device = {t.device_id: t.task_id for t in run.tasks}
        for b in behaviors:
            if b.device_id not in by_device:
                continue
            tid = by_device[b.device_id]
            dev = VirtualDevice(
                self.clock, b,
                on_precheck=lambda hw, tid=tid: self._precheck(tid, hw),
                on_result=lambda r: self.fw.handle_result(run.run_id, r),
                boundary=self.boundary)
            self.devices[tid] = dev
        self._dispatch_tick()

    def _precheck(self, task_id: str, hw_model: str) -> bool:
        try:
            return self.fw.precheck(self.run.run_id, task_id, hw_model,
                                    ["robot-mcu-v2", "robot-mcu-v3"])
        except ValueError as e:
            self.trace.append({"t": self.clock.t, "event": "precheck_rejected_by_scheduler",
                               "detail": str(e)})
            return False

    def _dispatch_tick(self) -> None:
        def tick():
            # 每次从存储读取最新状态（self.run 是创建时的快照，不会自动更新）
            latest = self.fw.get_run(self.run.run_id) if self.run else None
            if latest and not latest.closed:
                for tid in self.fw.dispatchable(self.run.run_id):
                    if tid not in self.started:
                        self.started.add(tid)
                        self.clock.after(0.05, self.devices[tid].start,
                                         "sim.start.%s" % tid, tid, self.target)
            elif latest and latest.closed and not self._synced:
                # 终态：本级从切换单同步视图并主动上报（模拟上报表）
                self._synced = True
                self.fw.sync_view_from_run(self.run.run_id)
                self.report()
            self.clock.after(0.5, tick, "sim.dispatch")
        self.clock.after(0.05, tick, "sim.dispatch")

    def start_daemons(self, count: int = 1, interval: float = 2.0) -> None:
        """模拟多个守护实例并发扫描（验证幂等性）。"""
        def make_tick():
            def t():
                self.fw.tick()
                for node in self.nodes:
                    node.fw.scan_stale()
                self.clock.after(interval, t, "sim.daemon")
            return t
        for i in range(count):
            self.daemon_count += 1
            self.clock.after(0.3 + i * 0.1, make_tick(), "sim.daemon%d" % i)

    def start_heartbeats(self, interval: float = 3.0) -> None:
        for node in self.nodes:
            node.start_heartbeat(interval)

    def report(self, status: Optional[str] = None) -> bool:
        return self.leaf.report(status)

    def run_until(self, max_time: float = 120.0) -> int:
        n = self.clock.run_until(max_time, self.trace)
        self._final_boundaries()
        return n

    def _final_boundaries(self) -> None:
        """终态边界检查：未关闭、卡住、级联异常都必须有反馈。"""
        if self.run is None:
            return
        r = self.fw.get_run(self.run.run_id)
        if r is None:
            return
        if not r.closed:
            self.boundary.emit("RUN_NOT_CLOSED", "scenario",
                               {"run_id": r.run_id, "status": r.status.value,
                                "summary": r.summary},
                               evidence="模拟结束时切换单仍非终态，任务可能卡住")
        stuck = [t.task_id for t in r.tasks if t.state not in TaskState.terminal()]
        if stuck:
            self.boundary.emit("TASK_STUCK", "scenario",
                               {"run_id": r.run_id, "tasks": stuck},
                               evidence="%d 个任务未进入终态" % len(stuck))
        bad = {n.node_id: n.fw.view_status for n in self.nodes
               if n.fw.view_status == "DEGRADED"}
        if bad:
            self.boundary.emit("CASCADE_DEGRADED", "scenario",
                               {"views": bad}, evidence="级联视图存在 DEGRADED")

    def boundary_report(self) -> dict:
        """边界反馈摘要 + 最近 10 条事件，可直接用于断言或日志。"""
        s = self.boundary.summary()
        s["recent"] = [{"t": e.t, "kind": e.kind, "severity": e.severity,
                        "source": e.source, "evidence": e.evidence}
                       for e in self.boundary.events[-10:]]
        return s

    def closed_run(self) -> Run:
        return self.fw.get_run(self.run.run_id)

    def event_times(self, name: str) -> List[float]:
        return [e["t"] for e in self.trace if e["event"] == name]

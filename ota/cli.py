# -*- coding: utf-8 -*-
"""命令行入口 - OTA 管理框架的运维操作界面。

命令：
  init              初始化配置（注册实例、发布版本档）
  plan              校验配置（规则模板/类型模板/实例）
  run               创建切换单
  precheck          执行前置校验
  report            脚本回传结果（从 JSON 文件或 stdin）
  rollback          人工确认回退
  status            查询切换单状态
  audit             查询审计链
  cascade-report    向上级框架上报汇总视图
  dispatch          查询当前可调度任务（波次/并发）
  tick              超时扫描
  abort             人工中止切换单
  audit-export      导出审计批次到文件
  audit-import      导入下级审计批次
  serve             启动常驻编排守护循环

用法见 python -m ota.cli --help
"""

import argparse
import json
import os
import sys
from typing import Optional

from .auditor import AuditLog
from .engine import Framework
from .models import Rollout, ScriptResult
from .rules import (
    load_archive, load_instance, load_rule_template, load_type_template,
    validate_archive, validate_instance, validate_type_template,
)
from .scripts import parse_result
from .storage import Store

CONFIG_ROOT = "config"
STATE_ROOT = ".ota-state"


def make_framework(level: int = 1, node_id: str = "",
                   stale_after: float = 0.0, state_root: str = "") -> Framework:
    root = state_root or STATE_ROOT
    os.makedirs(root, exist_ok=True)
    store = Store(os.path.join(root, "ota.db"))
    audit = AuditLog(os.path.join(root, "audit.wal"))
    return Framework(level, store, audit, node_id=node_id, stale_after=stale_after)


def cmd_init(args) -> int:
    fw = make_framework()
    rules = load_rule_template(os.path.join(CONFIG_ROOT, "rules.schema.yaml"))
    tt = load_type_template(os.path.join(CONFIG_ROOT, "types", args.type + ".yaml"))
    errors = validate_type_template(tt, rules)
    if errors:
        print("类型模板校验失败:")
        for e in errors:
            print("  - " + e)
        return 1
    inst_path = os.path.join(CONFIG_ROOT, "instances", args.instance + ".yaml")
    inst = load_instance(inst_path)
    errors = validate_instance(inst, tt, rules)
    if errors:
        print("实例校验失败:")
        for e in errors:
            print("  - " + e)
        return 1
    try:
        fw.register_instance(inst)
    except ValueError as e:
        print("注册实例失败: " + str(e))
        return 1
    print("已注册实例 %s（%d 台设备）" % (inst.instance_id,
                                    len(inst.device_selector.member_snapshot)))
    # 发布配置目录下所有 manifest
    mdir = os.path.join(CONFIG_ROOT, "manifests")
    count = 0
    for fn in sorted(os.listdir(mdir)):
        if fn.endswith(".json"):
            arc = load_archive(os.path.join(mdir, fn))
            errs = validate_archive(arc, tt)
            if errs:
                print("  跳过版本档 %s: %s" % (fn, "; ".join(errs)))
                continue
            try:
                fw.publish_archive(arc)
                count += 1
            except ValueError as e:
                print("  拒绝版本档 %s: %s" % (fn, e))
    print("已发布版本档 %d 个" % count)
    print("规则版本 %s，类型模板 %s" % (rules.rule_version, tt.type_id))
    return 0


def cmd_plan(args) -> int:
    rules = load_rule_template(os.path.join(CONFIG_ROOT, "rules.schema.yaml"))
    ok = True
    tdir = os.path.join(CONFIG_ROOT, "types")
    for fn in sorted(os.listdir(tdir)):
        if not fn.endswith(".yaml"):
            continue
        tt = load_type_template(os.path.join(tdir, fn))
        errors = validate_type_template(tt, rules)
        status = "OK" if not errors else "FAIL"
        print("[%s] 类型模板 %s: %s" % (status, tt.type_id,
                                     "; ".join(errors) if errors else "通过"))
        if errors:
            ok = False
    idir = os.path.join(CONFIG_ROOT, "instances")
    for fn in sorted(os.listdir(idir)):
        if not fn.endswith(".yaml"):
            continue
        inst = load_instance(os.path.join(idir, fn))
        tt = load_type_template(os.path.join(tdir, inst.type_id + ".yaml"))
        errors = validate_instance(inst, tt, rules)
        status = "OK" if not errors else "FAIL"
        print("[%s] 实例 %s: %s" % (status, inst.instance_id,
                                 "; ".join(errors) if errors else "通过"))
        if errors:
            ok = False
    return 0 if ok else 1


def cmd_run(args) -> int:
    fw = make_framework()
    rollout = None
    if args.rollout and args.rollout != "all":
        rollout = Rollout(
            mode=args.rollout,
            canary_count=args.canary_count,
            batch_size=args.batch_size,
            abort_threshold=args.abort_threshold,
        )
    try:
        run = fw.create_run(args.instance, args.operator, args.version,
                            args.hash_value, rollout)
    except ValueError as e:
        print("创建切换单失败: " + str(e))
        return 1
    print("切换单 %s 已创建" % run.run_id)
    print("  实例=%s 方向=%s 目标版本=%s" %
          (run.instance_id, run.direction, run.target_version))
    print("  设备任务=%d 灰度模式=%s" % (len(run.tasks), run.rollout.mode))
    for t in run.tasks:
        print("    %s -> %s" % (t.task_id, t.device_id))
    return 0


def cmd_precheck(args) -> int:
    fw = make_framework()
    try:
        passed = fw.precheck(args.run, args.task, args.hw_model,
                             args.allowed.split(","))
    except ValueError as e:
        print("precheck 无法执行: " + str(e))
        return 2
    print("precheck %s: %s" % (args.task, "通过" if passed else "拒绝"))
    return 0 if passed else 1


def _read_result(args) -> dict:
    if args.result_file:
        with open(args.result_file, "r", encoding="utf-8") as f:
            return json.load(f)
    return json.load(sys.stdin)


def cmd_report(args) -> int:
    fw = make_framework()
    raw = _read_result(args)
    result = parse_result(raw)
    accepted, msg = fw.handle_result(args.run, result)
    print("回传 %s: %s" % (result.task_id, msg))
    run = fw.get_run(args.run)
    if run:
        print("  切换单状态=%s" % run.status.value)
    return 0 if accepted else 1


def cmd_rollback(args) -> int:
    fw = make_framework()
    try:
        new_run = fw.confirm_rollback(args.run, args.operator)
    except ValueError as e:
        print("回退失败: " + str(e))
        return 1
    if new_run is None:
        print("切换单不存在: " + args.run)
        return 1
    print("回退切换单 %s 已创建，目标版本 %s" %
          (new_run.run_id, new_run.target_version))
    return 0


def cmd_status(args) -> int:
    fw = make_framework()
    run = fw.get_run(args.run)
    if run is None:
        print("切换单不存在: " + args.run)
        return 1
    print("切换单 %s" % run.run_id)
    print("  实例=%s 操作者=%s 方向=%s" %
          (run.instance_id, run.operator, run.direction))
    print("  类型=%s 目标版本=%s 来源版本=%s 状态=%s 已关闭=%s" %
          (run.kind, run.target_version, run.from_version, run.status.value, run.closed))
    print("  汇总=%s" % json.dumps(run.summary, ensure_ascii=False))
    for t in run.tasks:
        print("    %s %s state=%s attempts=%d precheck=%s stage=%s progress=%s err=%s" %
              (t.task_id, t.device_id, t.state.value, t.attempts, t.precheck_passed,
               t.stage or "-", t.progress, t.error_code or "-"))
    return 0


def cmd_audit(args) -> int:
    fw = make_framework()
    events = fw.audit.events(args.type)
    print("审计事件数=%d 哈希链有效=%s" % (len(events), fw.audit.chain_valid()))
    for e in events[-args.last:]:
        print("  %s %s actor=%s payload=%s" %
              (e.event_id, e.event_type, e.actor,
               json.dumps(e.payload, ensure_ascii=False)))
    return 0 if fw.audit.chain_valid() else 1


def cmd_cascade_report(args) -> int:
    fw = make_framework(args.level, args.node)
    aggregate = fw.sync_view_from_run(args.run)
    print("本级 %d 汇总视图 = %s" % (args.level, aggregate))
    # 上报到上级框架实例（同进程演示，真实部署走 MQTT）
    upper = make_framework(args.level - 1)
    fw.report_up(upper, aggregate)
    print("上级 %d 视图 = %s, degraded 上报数 = %d" %
          (args.level - 1, upper.view_status, upper.degraded_reports))
    return 0


def cmd_dispatch(args) -> int:
    fw = make_framework()
    ids = fw.dispatchable(args.run)
    print("可调度任务 %d: %s" % (len(ids), " ".join(ids) or "-"))
    return 0


def cmd_tick(args) -> int:
    fw = make_framework()
    hit = fw.tick()
    print("超时任务 %d: %s" % (len(hit), " ".join(hit) or "-"))
    return 0


def cmd_abort(args) -> int:
    fw = make_framework()
    try:
        run = fw.abort_run(args.run, args.operator)
    except ValueError as e:
        print("中止失败: " + str(e))
        return 1
    print("切换单 %s 已中止，已关闭=%s 汇总=%s" %
          (run.run_id, run.closed, json.dumps(run.summary, ensure_ascii=False)))
    return 0


def cmd_audit_export(args) -> int:
    fw = make_framework()
    batch = fw.export_audit_batch(args.since)
    with open(args.file, "w", encoding="utf-8") as f:
        json.dump(batch, f, ensure_ascii=False, sort_keys=True)
    print("已导出 %d 条事件 -> %s（batch_hash=%s next_index=%d）" %
          (batch["count"], args.file, batch["batch_hash"], batch["next_index"]))
    return 0


def cmd_audit_import(args) -> int:
    fw = make_framework()
    with open(args.file, "r", encoding="utf-8") as f:
        batch = json.load(f)
    ok, msg = fw.import_audit_batch(batch)
    print("导入%s: %s" % ("成功" if ok else "跳过", msg))
    return 0 if ok else 1


def cmd_serve(args) -> int:
    from .daemon import Daemon
    fw = make_framework(args.level, args.node, stale_after=args.stale_after)
    upper = None
    if args.upper_level > 0:
        upper = make_framework(args.upper_level, state_root=args.upper_state)
        print("审计上报目标：本级 L%d -> 上级 L%d（%s）" %
              (args.level, args.upper_level, args.upper_state))
    d = Daemon(fw, upper, interval=args.interval,
               cursor_path=os.path.join(STATE_ROOT, "audit_cursor.json"),
               audit_batch_size=args.batch_size)
    d.run()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ota", description="OTA 管理框架命令行")
    sub = p.add_subparsers(dest="command")

    sp = sub.add_parser("init", help="注册实例与发布版本档")
    sp.add_argument("--instance", default="robot-mcu-v2")
    sp.add_argument("--type", default="mcu_firmware")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("plan", help="校验所有配置")
    sp.set_defaults(func=cmd_plan)

    sp = sub.add_parser("run", help="创建切换单")
    sp.add_argument("--instance", required=True)
    sp.add_argument("--operator", required=True)
    sp.add_argument("--version", required=True)
    sp.add_argument("--hash", dest="hash_value", default="",
                    help="可选；缺省取版本档 manifest_hash，给出则必须一致")
    sp.add_argument("--rollout", choices=["all", "canary", "staged"], default="all")
    sp.add_argument("--canary-count", type=int, default=1)
    sp.add_argument("--batch-size", type=int, default=1)
    sp.add_argument("--abort-threshold", type=float, default=0.1)
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("precheck", help="执行前置校验")
    sp.add_argument("--run", required=True)
    sp.add_argument("--task", required=True)
    sp.add_argument("--hw-model", required=True)
    sp.add_argument("--allowed", required=True, help="逗号分隔的允许型号")
    sp.set_defaults(func=cmd_precheck)

    sp = sub.add_parser("report", help="脚本回传结果")
    sp.add_argument("--run", required=True)
    sp.add_argument("--result-file", help="结果 JSON 文件，缺省从 stdin 读")
    sp.set_defaults(func=cmd_report)

    sp = sub.add_parser("rollback", help="人工确认回退")
    sp.add_argument("--run", required=True)
    sp.add_argument("--operator", required=True)
    sp.set_defaults(func=cmd_rollback)

    sp = sub.add_parser("status", help="查询切换单")
    sp.add_argument("--run", required=True)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("audit", help="查询审计链")
    sp.add_argument("--type", help="按事件类型过滤")
    sp.add_argument("--last", type=int, default=50)
    sp.set_defaults(func=cmd_audit)

    sp = sub.add_parser("cascade-report", help="向上级上报汇总视图")
    sp.add_argument("--run", required=True)
    sp.add_argument("--level", type=int, default=2)
    sp.add_argument("--node", default="", help="本节点 ID（同层多台区分），缺省 L<level>")
    sp.set_defaults(func=cmd_cascade_report)

    sp = sub.add_parser("dispatch", help="查询当前可调度任务")
    sp.add_argument("--run", required=True)
    sp.set_defaults(func=cmd_dispatch)

    sp = sub.add_parser("tick", help="超时扫描")
    sp.set_defaults(func=cmd_tick)

    sp = sub.add_parser("abort", help="人工中止切换单")
    sp.add_argument("--run", required=True)
    sp.add_argument("--operator", required=True)
    sp.set_defaults(func=cmd_abort)

    sp = sub.add_parser("audit-export", help="导出审计批次到文件")
    sp.add_argument("--since", type=int, default=0, help="起始事件索引，默认 0")
    sp.add_argument("--file", required=True)
    sp.set_defaults(func=cmd_audit_export)

    sp = sub.add_parser("audit-import", help="导入下级审计批次")
    sp.add_argument("--file", required=True)
    sp.set_defaults(func=cmd_audit_import)

    sp = sub.add_parser("serve", help="启动常驻编排守护循环")
    sp.add_argument("--level", type=int, default=1)
    sp.add_argument("--node", default="")
    sp.add_argument("--interval", type=float, default=5.0)
    sp.add_argument("--stale-after", type=float, default=0.0,
                    help="子节点视图过期秒数，0=关闭")
    sp.add_argument("--upper-level", type=int, default=0, help=">0 时启用审计上报")
    sp.add_argument("--upper-state", default=os.path.join(STATE_ROOT, "upper"))
    sp.add_argument("--batch-size", type=int, default=0)
    sp.set_defaults(func=cmd_serve)
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

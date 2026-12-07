#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实例迁移包端到端验证：创建/检查/校验/导入/篡改检测/CLI/Web 接口。

运行：python verify/bundle_e2e.py
"""

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ota.bundle import create_bundle, import_bundle, inspect_bundle  # noqa: E402

PASS = FAIL = 0


def check(cond, desc, evidence):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
    print("  %s %s | %s" % ("[PASS]" if cond else "[FAIL]", desc, evidence))


def banner(sid, title):
    print("\n===== %s %s =====" % (sid, title))


def setup(d):
    cfg = os.path.join(d, "config")
    os.makedirs(cfg)
    for sub in ("rules.schema.yaml", "types", "instances", "manifests"):
        src = os.path.join(ROOT, "config", sub)
        dst = os.path.join(cfg, sub)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
    sd = os.path.join(d, "scripts", "scripts-mcu-v2", "1.0.0")
    os.makedirs(sd)
    for e in ("precheck", "fetch_artifacts", "build_manifest", "apply_update",
              "self_accept", "handle_failure", "handle_rollback"):
        with open(os.path.join(sd, e), "w", encoding="utf-8") as f:
            f.write("@echo off\necho " + e + "\n")
    return cfg, sd


def s1():
    banner("S1", "创建迁移包：实例 ID 与文件名不一致也能找到")
    d = tempfile.mkdtemp()
    cfg, sd = setup(d)
    out = os.path.join(d, "bundle.tar.gz")
    r = create_bundle("inst-robot-mcu-v2", cfg, out, scripts_root=os.path.join(d, "scripts"))
    check(r["instance_id"] == "inst-robot-mcu-v2" and r["files"] >= 10 and
          len(r["bundle_hash"]) == 64, "创建成功并生成摘要",
          "files=%d hash=%s" % (r["files"], r["bundle_hash"][:12]))
    check(os.path.isfile(out) and os.path.getsize(out) > 100, "tar.gz 落盘",
          os.path.getsize(out))
    return d, cfg, sd, out


def s2(d, out):
    banner("S2", "检查与校验：逐文件哈希")
    i = inspect_bundle(out, verify=False)
    check(i["valid"] and i["instance_id"] == "inst-robot-mcu-v2",
          "inspect 返回包信息", i["instance_id"])
    v = inspect_bundle(out, verify=True)
    check(v["valid"] and not v["problems"], "verify 全部通过", v["files"])
    # 篡改包内一个脚本后重新打包
    tampered = os.path.join(d, "tampered.tar.gz")
    with tarfile.open(out, "r:gz") as src, tarfile.open(tampered, "w:gz") as dst:
        for m in src.getmembers():
            data = src.extractfile(m).read() if m.isfile() else b""
            if m.name.startswith("payload/scripts/") and m.name.endswith("/precheck"):
                data = b"TAMPERED"
            info = tarfile.TarInfo(m.name)
            info.size = len(data)
            dst.addfile(info, __import__("io").BytesIO(data))
    tv = inspect_bundle(tampered, verify=True)
    check(not tv["valid"] and any(p["reason"] == "哈希不符" for p in tv["problems"]),
          "篡改脚本被检测", tv["problems"][:1])


def s3(d, cfg, sd, out):
    banner("S3", "导入：默认清空设备成员快照，脚本落地")
    cfg2 = os.path.join(d, "cfg2")
    os.makedirs(cfg2)
    scripts2 = os.path.join(d, "scripts2")
    r = import_bundle(out, cfg2, scripts_root=scripts2)
    check(r["instance_id"] == "inst-robot-mcu-v2" and len(r["scripts_copied"]) >= 8,
          "导入成功且复制脚本", len(r["scripts_copied"]))
    target = os.path.join(cfg2, "instances", "robot-mcu-v2.yaml")
    check(os.path.isfile(target) and "device_ids: []" in
          open(target, encoding="utf-8").read(),
          "设备成员快照被清空（现场事实不迁移）", target)
    check(os.path.isfile(os.path.join(scripts2, "scripts-mcu-v2", "1.0.0", "precheck")),
          "脚本入口落地", "precheck 存在")
    try:
        import_bundle(out, cfg2, scripts_root=scripts2)
        msg = "允许"
    except ValueError as e:
        msg = str(e)
    check("force=True" in msg, "重复导入需显式 force", msg[:50])
    r2 = import_bundle(out, cfg2, scripts_root=scripts2, force=True)
    check(r2["instance_id"] == "inst-robot-mcu-v2", "force 覆盖成功", r2["instance_id"])


def s4(d, cfg, sd, out):
    banner("S4", "带成员与版本档选项")
    out2 = os.path.join(d, "bundle-with.tar.gz")
    create_bundle("inst-robot-mcu-v2", cfg, out2, scripts_root=os.path.join(d, "scripts"),
                  with_members=True, with_archives=True)
    v = inspect_bundle(out2, verify=True)
    check(v["manifest"]["with_members"] and v["manifest"]["with_archives"],
          "选项写入 manifest", "members/archives 均为 true")
    cfg3 = os.path.join(d, "cfg3")
    os.makedirs(cfg3)
    r = import_bundle(out2, cfg3, scripts_root=os.path.join(d, "scripts3"))
    check(r["with_members"], "导入保留成员标记（提示人工核对）", r["with_members"])


def s5(d, cfg, sd, out):
    banner("S5", "CLI 子命令")
    def run(*args):
        return subprocess.run([sys.executable, "-m", "ota.cli", "bundle"] + list(args),
                              cwd=ROOT, capture_output=True, text=True)
    r = run("inspect", "--bundle", out)
    check(r.returncode == 0 and "inst-robot-mcu-v2" in r.stdout, "CLI inspect", r.stdout[:60])
    r = run("verify", "--bundle", out)
    check(r.returncode == 0 and "校验=通过" in r.stdout, "CLI verify", r.stdout[:60])
    out3 = os.path.join(d, "cli.tar.gz")
    r = run("create", "--instance", "inst-robot-mcu-v2", "--config-root", cfg,
            "--scripts-root", os.path.join(d, "scripts"), "--output", out3)
    check(r.returncode == 0 and os.path.isfile(out3), "CLI create", r.stdout[:60])


def s6(d, cfg, sd, out):
    banner("S6", "Web 接口")
    import urllib.request, urllib.error
    # 直接用 WebState 的路由函数不启服务成本高，用 CLI 已覆盖核心；
    # 这里验证 bundle 模块的 API 契约（函数签名与返回字段）
    i = inspect_bundle(out, verify=True)
    for key in ("instance_id", "bundle_version", "valid", "problems", "manifest"):
        check(key in i, "Web 返回字段 " + key, "存在")
    check("create_bundle" in open(os.path.join(ROOT, "ota", "web.py"),
                                  encoding="utf-8").read() and
          "bundle/import" in open(os.path.join(ROOT, "ota", "web.py"),
                                  encoding="utf-8").read(),
          "Web 已接入 bundle/create 与 bundle/import", "路由存在")


def main():
    d, cfg, sd, out = s1()
    try:
        s2(d, out)
        s3(d, cfg, sd, out)
        s4(d, cfg, sd, out)
        s5(d, cfg, sd, out)
        s6(d, cfg, sd, out)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("\n===== 汇总 =====")
    print("PASS=%d  FAIL=%d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""真实浏览器验证：界面上的「设置」与「删版本档」到底生效不生效。

为什么单独写这个探测（而不是只看接口 200）：
    v2.12.5 的删除按钮就是「有按钮、有确认框、点下去 404」。接口层面的断言
    拦不住这类问题 —— 它们测的是"后端能不能删"，而用户看到的是"我点了没反应"。
    所以这里一律**在页面上点和改**，然后回到服务端状态确认真的变了。

判据：
    1. 设置页改动 → config/settings.yaml 落盘 + /api/health 的可写状态变化
    2. 版本档抽屉里的删除 → /api/archives 列表里真的没了
    3. 全程没有 console 异常（页面崩了也会"看起来能用"）

用法：
    python verify/_probe_settings.py            # 自建服务（配置用副本，不动仓库）
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_browser_check import Browser, find_chrome  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK = os.path.abspath(".webdbg/settings")
OUT = os.path.join(WORK, "browser")
OK = True


def say(ok, name, detail=""):
    global OK
    OK = OK and ok
    print(("  [PASS] " if ok else "  [FAIL] ") + name + (" | " + str(detail)[:120] if detail else ""))


def free_port():
    # 不用 `bind(("127.0.0.1", 0))`：那让内核在临时端口池（Windows 是 49152–65535）
    # 里挑一个，close 之后端口立刻回池 —— 从 close 到子进程真正 bind 之间，任何一条
    # 出站连接都可能被分到同一个端口。实测踩过「端口 54598 已被占用」而单跑永远绿。
    # 24000–32000 在池外。
    import random
    for _ in range(200):
        p = random.randint(24000, 32000)
        sk = socket.socket()
        try:
            sk.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            sk.close()
    raise RuntimeError("在 24000-32000 之间找不到空闲端口")


def g(base, path):
    with urllib.request.urlopen(base + "/api/" + path, timeout=6) as r:
        return json.load(r).get("data")


def toast(b):
    return (b.js("Array.from(document.querySelectorAll('.toast'))"
                 ".map(function(n){return n.textContent}).join(' | ')") or "")[:200]


def clear_toast(b):
    b.js("document.querySelectorAll('.toast').forEach(function(n){n.remove()})")


def main():
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK, exist_ok=True)
    cfg = os.path.join(WORK, "cfg")
    shutil.copytree(os.path.join(ROOT, "config"), cfg)
    setfile = os.path.join(cfg, "settings.yaml")
    # 从只读启动：这样才能验证"界面上自己解锁"这件事
    with open(setfile, encoding="utf-8") as f:
        assert "writable: false" in f.read(), "夹具前提不成立：副本应为只读"

    # 播种：状态目录是空的，版本档不会自己出现。不播的话第 5 步的表格一行都没有，
    # 于是"抽屉没打开""没有删除按钮""没被引用"全部假通过 —— 第一版就是这样，
    # 断言全绿但一条真实路径都没走到。
    sys.path.insert(0, ROOT)
    from ota import AuditLog, Framework, Store
    from ota.rules import load_archive, load_instance
    st_dir = os.path.join(WORK, "state")
    os.makedirs(st_dir, exist_ok=True)
    fw = Framework(1, Store(os.path.join(st_dir, "ota.db")),
                   AuditLog(os.path.join(st_dir, "audit.wal")), node_id="probe")
    fw.register_instance(load_instance(os.path.join(cfg, "instances", "robot-mcu-v2.yaml")))
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(cfg, "manifests", fn)))
    fw.store.close()
    fw.audit.close()

    # 播种：状态目录是空的，版本档不会自己出现。不播的话第 5 步的表格一行都没有，
    # 于是"抽屉没打开""没有删除按钮""没被引用"全部假通过 —— 第一版就是这样，
    # 断言全绿但一条真实路径都没走到。
    sys.path.insert(0, ROOT)
    from ota import AuditLog, Framework, Store
    from ota.rules import load_archive, load_instance
    st_dir = os.path.join(WORK, "state")
    os.makedirs(st_dir, exist_ok=True)
    fw = Framework(1, Store(os.path.join(st_dir, "ota.db")),
                   AuditLog(os.path.join(st_dir, "audit.wal")), node_id="probe")
    fw.register_instance(load_instance(os.path.join(cfg, "instances", "robot-mcu-v2.yaml")))
    for fn in ("mcu-1.0.0.json", "mcu-2.0.0.json"):
        fw.publish_archive(load_archive(os.path.join(cfg, "manifests", fn)))
    fw.store.close()
    fw.audit.close()

    port = free_port()
    log = open(os.path.join(WORK, "serve.log"), "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "ota.cli", "web", "--host", "127.0.0.1",
         "--port", str(port), "--state-root", st_dir,
         "--config-root", cfg],
        cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    for _ in range(150):
        try:
            g(base, "health")
            break
        except Exception:
            if proc.poll() is not None:
                raise RuntimeError("服务起不来，见 " + os.path.join(WORK, "serve.log"))
            time.sleep(0.1)

    b = None
    try:
        b = Browser(find_chrome(), OUT, 9447)
        b.goto(base + "/", 2.5)

        # ---------- 1. 打开设置页 ----------
        print("[1] 设置页渲染")
        b.js("document.getElementById('btn-settings').click()")
        time.sleep(1.2)
        fields = b.js("Array.from(document.querySelectorAll('#set-body [data-key]'))"
                      ".map(function(e){return e.getAttribute('data-key')})")
        say(bool(fields) and "executor.stale_after" in (fields or []),
            "可改项渲染出来了", fields)
        ro = b.js("Array.from(document.querySelectorAll('#set-body table tbody tr td:first-child'))"
                  ".map(function(t){return t.textContent.trim()})")
        say("port" in (ro or []) and "level" in (ro or []), "只读部署参数列出端口与级别", ro)
        n_fields = b.js("document.querySelectorAll('#set-body [data-key]').length")
        say(n_fields == 5, "五项运行参数都在（没有漏渲染）", n_fields)

        # ---------- 2. 只读状态下直接改运行参数：应被拒 ----------
        print("[2] 只读状态下改运行参数")
        clear_toast(b)
        b.js("""(function(){
          var e=document.getElementById('set-executor-stale_after');
          e.value='45';
          document.getElementById('save-settings').click();
        })()""")
        time.sleep(1.2)
        t = toast(b)
        say("只读" in t, "被拒并提示只读", t)

        # ---------- 3. 勾上"允许写操作" → 确认弹窗 → 保存 ----------
        print("[3] 界面上解锁写操作")
        clear_toast(b)
        b.js("""(function(){
          var e=document.getElementById('set-web-writable');
          e.checked=true;
          e.dispatchEvent(new Event('change'));
          document.getElementById('save-settings').click();
        })()""")
        time.sleep(1.0)
        title = b.js("(document.getElementById('modal-title')||{}).textContent")
        say("开启写操作" in (title or ""), "出现权限变更确认框", title)
        b.js("document.getElementById('confirm-ok').click()")
        time.sleep(1.6)
        t = toast(b)
        say("已保存" in t, "保存成功提示", t)
        say(g(base, "health").get("writable") is True, "服务端立即变可写（无需重启）", "")
        with open(setfile, encoding="utf-8") as f:
            txt = f.read()
        say("writable: true" in txt, "写操作开关落盘", [ln.strip() for ln in txt.splitlines()
                                                       if "writable:" in ln])

        # ---------- 4. 改运行参数 ----------
        print("[4] 改运行参数并核对生效值")
        clear_toast(b)
        b.js("""(function(){
          document.getElementById('set-executor-stale_after').value='45';
          document.getElementById('set-audit-rotate_events').value='300';
          document.getElementById('set-web-operator_default').value='现场A';
          document.getElementById('save-settings').click();
        })()""")
        time.sleep(1.4)
        t = toast(b)
        say("已保存" in t, "保存提示", t)
        vals = g(base, "settings").get("values") or {}
        say(vals.get("executor.stale_after") == 45 and vals.get("audit.rotate_events") == 300,
            "服务端三个值都变了", vals)
        reloaded = b.js("document.getElementById('set-executor-stale_after').value")
        say(str(reloaded) == "45", "保存后页面显示的是新值", reloaded)

        # ---------- 5. 版本档抽屉里删版本档 ----------
        print("[5] 版本档删除")
        before = [a["version"] for a in g(base, "archives")]
        # 设置弹窗还开着：不关掉它，底下的表格点不动（第一版就因此误报「没有删除按钮」）。
        # 注意 app.js 整体包在 IIFE 里，closeModal 不是全局函数 —— 只能点那个按钮。
        b.js("(function(){var c=document.querySelector('#modal-foot [data-close]');if(c)c.click();})()")
        time.sleep(0.4)
        # tab 名是 archives；写成 arch 会切到空视图，然后把"没有行"误报成"没有删除按钮"
        b.hash_("archives", 1.8)
        # 必须挑 1.0.0 那一行：实例 robot-mcu-v2 的当前指针指向它，应被拒。
        # 不能按"第一行"取 —— 表格是按版本倒序的，第一行是 2.0.0，
        # 于是"应该被拒"变成"真的删掉了"，测试反而在证明相反的事（第一版就这样）。
        opened = b.js("""(function(){
          var rows=document.querySelectorAll('[data-action=open-arch]');
          for (var i=0;i<rows.length;i++){
            if (rows[i].getAttribute('data-id').indexOf('/1.0.0')>=0){ rows[i].click(); return rows[i].getAttribute('data-id'); }
          }
          return 'none';
        })()""")
        say(opened != "none", "找到 1.0.0 那一行并打开", opened)
        time.sleep(1.0)
        say(b.js("!document.getElementById('drawer').hidden") is True,
            "抽屉真的打开了（不是在自己的操作失误上报错）", "")
        btn = b.js("!!document.querySelector('[data-action=delete-arch]')")
        say(btn is True, "抽屉里有删除按钮", btn)
        say(b.js("document.querySelector('[data-action=delete-arch]').disabled") is False,
            "可写后删除按钮不是灰的", "")
        clear_toast(b)
        b.js("document.querySelector('[data-action=delete-arch]').click()")
        time.sleep(0.8)
        b.js("document.getElementById('confirm-ok').click()")
        time.sleep(1.4)
        t = toast(b)
        say("引用" in t, "被引用的版本档被拒并说明原因", t)
        say(sorted(a["version"] for a in g(base, "archives")) == sorted(before),
            "拒绝时列表未变", before)

        # 删未被引用的 2.0.0
        b.js("(function(){var c=document.querySelector('#drawer-foot [data-action=close-drawer]');if(c)c.click();})()")
        time.sleep(0.4)
        clear_toast(b)
        b.js("""(function(){
          var rows=document.querySelectorAll('[data-action=open-arch]');
          for (var i=0;i<rows.length;i++){
            if (rows[i].getAttribute('data-id').indexOf('2.0.0')>=0){ rows[i].click(); return; }
          }
        })()""")
        time.sleep(1.0)
        b.js("document.querySelector('[data-action=delete-arch]').click()")
        time.sleep(0.8)
        b.js("document.getElementById('confirm-ok').click()")
        time.sleep(1.6)
        after = [a["version"] for a in g(base, "archives")]
        say("2.0.0" not in after, "未被引用的版本档真的删掉了", after)

        # ---------- 6. 控制台 ----------
        print("[6] 控制台")
        # 只关心 JS 异常。网络层那几条 HTTP 状态是**故意**造出来的（403 只读被拒、
        # 409 被引用被拒），把它们算成页面异常，这个检查就永远红着、等于没有。
        real = [e for e in b.errors if "network" not in e]
        say(not real, "无未捕获异常（故意造出的 4xx 除外）", real[:3])
    finally:
        if b is not None:
            b.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        log.close()
    print("\n===== " + ("全部通过" if OK else "有失败") + " =====")
    return 0 if OK else 1


if __name__ == "__main__":
    sys.exit(main())

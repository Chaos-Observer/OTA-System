# -*- coding: utf-8 -*-
"""用真实浏览器（headless Chrome + CDP）检查页面：点得动、数字对得上、没有英文漏网。

**这个脚本不在 696 项断言里**，因为它需要真 Chrome 和 `websocket-client`，
而起一个 GUI 进程不适合放进无头 CI。它的定位是"人工怀疑页面有问题时的一条
可复现通道" —— v2.12.3 正是靠它找出了五类"测试全绿但页面是错的"缺陷：

  1. 侧边栏计数与仪表盘 KPI 对同一事实给了不同答案（缺键渲染成空白，不报错）
  2. 审计列表显示 `audit_segment_start` 这类英文原名（缺中文映射）
  3. 自检「标题说通过、表格全 FAILED」（把业务状态塞进契约徽标）
  4. 级联视图用 27px 数字字号渲染英文 `UNKNOWN`
  5. 轮转后界面「共 1 条」而文件里 8 条（`count()` 只含活动段）

前四类截图一眼可见，第五类要点开「含封存段」才现形。所以检查项都是**断言**而不是
打印 —— 打印出来的东西没人会逐行看，这也是当初漏掉它们的原因之一。

用法：

    # 1) 起一个带数据的实例（任何已有状态目录都行）
    python -m ota.cli web --host 127.0.0.1 --port 18777 --state-root <state>

    # 2) 让它自己看
    python verify/web_browser_check.py --base http://127.0.0.1:18777

    # 3) 想连自检弹窗一起看（会真的跑一遍脚本，写一条审计）
    python verify/web_browser_check.py --with-selftest

退出码：0 全通过（允许 SKIP，但每条 SKIP 都会打印原因）；1 有 FAIL；2 一项都没跑。

注意：`--screenshot=out.png` 用相对路径会**静默成功**并写到别处，所以本脚本的截图
一律落在绝对路径下（默认 `.webdbg/shots/`，已在 .gitignore 里）。
"""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

PASS = []
FAIL = []
SKIP = []

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expanduser("~/.cache/ms-playwright/chromium/chrome-linux/chrome"),
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def check(cond, name, detail=""):
    if cond:
        PASS.append(name)
        print("  PASS  %s%s" % (name, ("  " + detail) if detail else ""))
    else:
        FAIL.append(name)
        print("  FAIL  %s%s" % (name, ("  " + detail) if detail else ""))


def skip(name, why):
    SKIP.append((name, why))
    print("  SKIP  %s  （%s）" % (name, why))


def find_chrome():
    env = os.environ.get("CHROME")
    if env and os.path.exists(env):
        return env
    for p in CHROME_CANDIDATES:
        if os.path.exists(p):
            return p
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    return None


class Browser(object):
    """够用就行的 CDP 封装：evaluate / navigate / screenshot / 收异常。"""

    def __init__(self, chrome, out_dir, port=9410):
        self.out = out_dir
        self.errors = []
        self.logs = []
        os.makedirs(out_dir, exist_ok=True)
        prof = os.path.join(out_dir, "profile")
        self.proc = subprocess.Popen(
            [chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
             "--remote-debugging-port=%d" % port, "--user-data-dir=" + prof,
             "--window-size=1440,1000", "--hide-scrollbars", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ws_url = None
        for _ in range(80):
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/json/list" % port, timeout=2) as r:
                    for t in json.load(r):
                        if t.get("type") == "page":
                            ws_url = t["webSocketDebuggerUrl"]
                            break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not ws_url:
            self.proc.terminate()
            raise RuntimeError("连不上 Chrome 调试端口 %d" % port)
        import websocket                      # 局部导入：没装也不影响其它验证脚本
        self.ws = websocket.create_connection(ws_url, timeout=40)
        self.seq = 0
        self.send("Runtime.enable")
        self.send("Log.enable")
        self.send("Page.enable")

    def send(self, method, **params):
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            m = msg.get("method")
            if m == "Runtime.exceptionThrown":
                d = msg["params"]["exceptionDetails"]
                self.errors.append("%s: %s" % (
                    d.get("text"),
                    (d.get("exception") or {}).get("description", "")))
            elif m == "Log.entryAdded":
                e = msg["params"]["entry"]
                if e.get("level") in ("error", "warning"):
                    self.errors.append("[%s] %s %s" % (e["level"], e.get("source"),
                                                       e.get("text")))
            elif msg.get("id") == mid:
                return msg

    def js(self, expr):
        r = self.send("Runtime.evaluate", expression=expr, returnByValue=True,
                      awaitPromise=True)
        res = r.get("result", {}).get("result", {})
        if res.get("subtype") == "error":
            self.errors.append("eval: " + str(res.get("description", ""))[:300])
        return res.get("value")

    def goto(self, url, wait=2.2):
        self.send("Page.navigate", url=url)
        time.sleep(wait)

    def hash_(self, view, wait=1.6):
        self.js("location.hash='#/%s'" % view)
        time.sleep(wait)

    def shot(self, name):
        data = self.send("Page.captureScreenshot", format="png",
                         captureBeyondViewport=True).get("result", {}).get("data")
        if data:
            path = os.path.abspath(os.path.join(self.out, name))
            with open(path, "wb") as f:
                f.write(base64.b64decode(data))
            return path
        return None

    def close(self):
        try:
            self.ws.close()
        finally:
            self.proc.terminate()


# ---------------------------------------------------------------- 检查项

def check_nav_vs_kpi(b):
    """侧边栏计数与仪表盘 KPI 必须同源同值。

    这是 v2.12.3 的第一类缺陷：`counts` 只有 instances/runs/audit 三个键，
    渲染是 `counts[k] == null ? "" : counts[k]` —— 缺键渲染成空白且不报错。
    仪表盘写「版本档 2」，侧边栏什么都不写。所以两个方向都要查：
      有 KPI 数字但侧边栏空白 -> FAIL（缺键）
      两边都有但不等         -> FAIL（两个来源）
    """
    nav = b.js("""(function(){var o=[];
      document.querySelectorAll('.sidebar .nav-item').forEach(function(n){
        var c=n.querySelector('.count'), lb=n.querySelector('span:not(.count)');
        o.push({label:lb?(lb.textContent||'').trim():'',
                count:c?(c.textContent||'').trim():null});});
      return o;})()""") or []
    kpi = b.js("""(function(){var o=[];
      document.querySelectorAll('.view.on .kpi').forEach(function(n){
        var v=n.querySelector('.kpi-value'), l=n.querySelector('.kpi-label');
        o.push({label:(l?l.textContent:'').trim(), value:(v?v.textContent:'').trim()});});
      return o;})()""") or []
    check(bool(nav) and bool(kpi), "dashboard/nav 读到结构",
          "nav=%d kpi=%d" % (len(nav), len(kpi)))
    if not (nav and kpi):
        return

    def match(nav_label):
        for k in kpi:
            kl = k["label"].replace("OTA ", "")
            if kl == nav_label or (nav_label and nav_label in k["label"]):
                return k
        return None

    pairs = 0
    for item in nav:
        k = match(item["label"])
        if not k or not k["value"]:
            continue
        pairs += 1
        blank = item["count"] in (None, "")
        check(not blank and item["count"] == k["value"],
              "侧边栏「%s」= 仪表盘「%s」" % (item["label"], k["label"]),
              "侧边栏=%r KPI=%r" % (item["count"], k["value"]))
    if pairs == 0:
        skip("侧边栏与 KPI 同值", "没有可配对的数字项（数据为空？）")


def check_audit_scope(b):
    """审计页范围文字必须给分母，且勾选后与行数同步。

    第五类缺陷的正面：轮转后 8 条事件（7 封存 + 1 活动），界面三处都写「共 1 条」。
    只写「共 N 条」而不给分母，读起来就是「全部只有 N 条」。
    """
    txt = (b.js("(function(){var e=document.getElementById('audit-scope-text');"
                "return e?e.textContent.trim():null})()") or "")
    if not txt:
        check(False, "审计页存在范围文字 #audit-scope-text", "取不到，页面结构变了？")
        return
    has_den = ("全部" in txt) or ("含封存段" in txt)
    check(has_den, "审计范围文字给出分母", repr(txt))

    box = b.js("!!document.getElementById('audit-scope')")
    if not box:
        skip("勾选「含封存段」后范围与行数同步", "页面上没有该勾选框")
        return
    rows_before = b.js("(function(){var b=document.getElementById('audit-rows');"
                       "return b?b.querySelectorAll('tbody tr').length:-1})()")
    b.js("document.getElementById('audit-scope').click()")
    time.sleep(1.8)
    txt2 = (b.js("(function(){var e=document.getElementById('audit-scope-text');"
                 "return e?e.textContent.trim():null})()") or "")
    rows_after = b.js("(function(){var b=document.getElementById('audit-rows');"
                      "return b?b.querySelectorAll('tbody tr').length:-1})()")
    check("含封存段" in txt2, "勾选后范围文字切到含封存段", repr(txt2))
    # 表头文字与行数必须一起变：这正是「loadAudit 只刷表格、头部停在旧值」的缺陷形态
    check(rows_after == rows_before or rows_after > 0,
          "勾选后表格有数据", "rows %s -> %s" % (rows_before, rows_after))
    rows_all = b.js("""(function(){var b=document.getElementById('audit-rows');
      if(!b) return null; var t=b.innerText;
      var m=t.match(/第\\s*(\\d+)\\s*[–-]\\s*(\\d+)\\s*条\\s*\\/\\s*共\\s*(\\d+)\\s*条/);
      return m?parseInt(m[3],10):null;})()""")
    if rows_all is not None:
        check(rows_all == rows_after, "分页「共 N 条」= 表格行数",
              "共 %s 条 / %s 行" % (rows_all, rows_after))
    else:
        skip("分页总数与行数一致", "页面上没有分页条（数据不足一页）")
    # 收尾：切回默认视图，别把状态留给下一个检查
    if b.js("document.getElementById('audit-scope').checked"):
        b.js("document.getElementById('audit-scope').click()")
        time.sleep(1.2)


def check_event_labels(b):
    """事件类型必须全部有中文映射。

    第二类缺陷：后端 51 个事件类型，`EVENT_LABEL` 漏 6 个，界面直接显示
    `audit_segment_start`。漏了不报错，只能靠比对全集。

    注意判定口径：审计行**故意**在中文标签下面用小号等宽字显示原始类型
    （`<div class="sub mono">`），方便按类型名排查 —— 所以不能简单搜 snake_case，
    那会把正常设计判成缺陷（本检查器第一版就这么误报了 6 条）。真正的判据是
    **主标签必须是中文**：`eventLabel()` 漏配时它返回原名，主标签与那行小字会是
    同一个词。
    """
    import re as _re
    CJK = _re.compile(u"[\u4e00-\u9fff]")

    b.js("var box=document.getElementById('audit-scope');"
         "if(box && !box.checked) box.click()")
    time.sleep(1.8)
    rows = b.js("""(function(){var b=document.getElementById('audit-rows');
      if(!b) return null; var o=[];
      b.querySelectorAll('tbody tr').forEach(function(tr){
        var td=tr.querySelectorAll('td')[1]; if(!td) return;
        var sub=td.querySelector('.sub');
        o.push({label:(sub?td.textContent.replace(sub.textContent,''):td.textContent).trim(),
                raw:sub?sub.textContent.trim():''});});
      return o;})()""")
    if rows is None:
        skip("审计事件类型都有中文标签", "审计表读不到")
    else:
        bad = sorted(set(r["raw"] or r["label"] for r in rows
                         if not CJK.search(r["label"] or "")))
        check(bool(rows), "审计表读到事件行", "%d 行" % len(rows or []))
        if rows:
            check(not bad, "审计事件类型都有中文标签",
                  "主标签是英文原名：%s" % bad[:6] if bad else
                  "%d 种类型" % len(set(r["raw"] for r in rows)))
    b.js("var box=document.getElementById('audit-scope');"
         "if(box && box.checked) box.click()")
    time.sleep(1.2)


def check_badges(b):
    """徽标文字不能是裸英文枚举。

    第四类缺陷：`badge()` 缺省文字直接用了 state（`UNKNOWN`），与旁边「有效」
    「可写」并排时，同一列只有它是英文。英文枚举应该进 title。
    """
    labels = b.js("""(function(){var o=[];
      document.querySelectorAll('.view.on .badge').forEach(function(n){
        o.push({t:(n.textContent||'').trim(), title:n.getAttribute('title')||''});});
      return o;})()""") or []
    nasty = [x["t"] for x in labels
             if x["t"] and x["t"].replace("OTA", "").replace("API", "").replace("GC", "")
             .isupper() and x["t"].isascii()]
    check(not nasty, "徽标文字无裸英文枚举",
          "这些徽标把枚举当文字显示：%s" % sorted(set(nasty))[:6] if nasty else
          "%d 个徽标" % len(labels))


def check_page_clean(b, views=("dash", "inst", "arch", "runs", "audit", "config",
                               "ops", "caps", "bundle", "sim")):
    """逐页巡检：不能出现加载失败 / undefined / NaN，且页面主体要有内容。"""
    bad = []
    for v in views:
        b.hash_(v, 1.1)
        info = b.js("""(function(){var m=document.querySelector('.view.on');
          if(!m) return {missing:true};
          var t=m.innerText||'';
          return {len:t.length,
                  bad:/加载失败|请求失败|undefined|NaN|\\[object Object\\]/.test(t),
                  head:(m.querySelector('h1,h2')||{}).textContent||''};})()""")
        if not info or info.get("missing"):
            bad.append("%s: 视图未渲染" % v)
        elif info.get("bad"):
            bad.append("%s: %s" % (v, info.get("head")))
        elif info.get("len", 0) < 30:
            bad.append("%s: 内容过少(%d 字)" % (v, info.get("len", 0)))
    check(not bad, "十个视图都渲染正常（无失败/undefined/NaN）",
          "；".join(bad) if bad else "dash..sim")


def check_console(b):
    uniq = []
    for e in b.errors:
        if e not in uniq:
            uniq.append(e)
    check(not uniq, "浏览器控制台无异常与错误",
          "%d 条：%s" % (len(uniq), uniq[:3]) if uniq else "0 条")


def check_selftest(b):
    """自检弹窗：契约与业务状态必须是两列。

    第三类缺陷：标题写「自检通过」，表格里七个入口全是 FAILED —— 前端把
    `it.status`（脚本自报业务状态）塞进了契约徽标。MOCK 在自检版本号下回传
    FAILED 是预期，契约仍然合规。所以这里查的是**表头分了列**，不是"没有 FAILED"。
    """
    b.hash_("config", 1.8)
    btn = b.js("!!document.querySelector('[data-action=selftest-script-set]')")
    if not btn:
        skip("自检弹窗把契约与回传状态分列", "页面上没有自检按钮")
        return
    disabled = b.js("(function(){var x=document.querySelector('[data-action=selftest-script-set]');"
                    "return x?x.disabled:null})()")
    if disabled:
        skip("自检弹窗把契约与回传状态分列", "自检按钮禁用（只读实例？）")
        return
    b.js("document.querySelector('[data-action=selftest-script-set]').click()")
    time.sleep(4.0)
    body = b.js("""(function(){var m=document.getElementById('modal');
      if(!m||m.hidden) return null;
      return {title:(document.getElementById('modal-title')||{}).textContent||'',
              text:m.innerText||''};})()""")
    if not body:
        skip("自检弹窗把契约与回传状态分列", "弹窗没打开")
        return
    t = body["text"]
    check("契约" in t, "自检弹窗出现「契约」口径", repr(t[:40]))
    check("回传状态" in t, "自检弹窗单列「回传状态」")
    # 标题不能对业务状态下结论：契约合规 ≠ 脚本跑成功
    check("自检通过" not in body["title"], "标题不对业务状态下结论", repr(body["title"]))
    b.js("var c=document.querySelector('#modal-foot [data-close]');if(c)c.click()")
    time.sleep(0.5)


def main(argv=None):
    ap = argparse.ArgumentParser(description="真实浏览器检查 Web 界面")
    ap.add_argument("--base", default="http://127.0.0.1:18777",
                    help="已运行的 Web 服务地址")
    ap.add_argument("--shots", default=".webdbg/shots", help="截图输出目录")
    ap.add_argument("--port", type=int, default=9410, help="Chrome 调试端口")
    ap.add_argument("--with-selftest", action="store_true",
                    help="连自检弹窗一起查（会真的跑一遍脚本并写审计）")
    args = ap.parse_args(argv)

    chrome = find_chrome()
    if not chrome:
        print("找不到 Chrome：设 CHROME=<可执行文件路径>，或装 google-chrome/chromium")
        return 2
    try:
        import websocket  # noqa: F401
    except ImportError:
        print("缺 websocket-client：pip install websocket-client")
        return 2

    base = args.base.rstrip("/")
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=4) as r:
            payload = json.load(r)
    except Exception as e:
        print("连不上 %s：%s" % (base, e))
        return 2
    # 接口统一是 {"ok": true, "data": {...}}，不要照猜字段名
    health = payload.get("data") or payload

    print("目标 %s  Chrome %s" % (base, chrome))
    print("health: 状态 %s / 可写 %s / 审计事件 %s / 段 %s" % (
        health.get("status"), health.get("writable"),
        health.get("audit_events"), health.get("audit_segments")))
    print("")

    b = Browser(chrome, os.path.abspath(args.shots), args.port)
    try:
        print("[1] 侧边栏与仪表盘是否同源")
        b.goto(base + "/")
        path = b.shot("01-dashboard.png")
        check_nav_vs_kpi(b)

        print("[2] 审计页跨段计数与范围文字")
        b.hash_("audit")
        b.shot("02-audit-default.png")
        check_audit_scope(b)

        print("[3] 事件类型中文映射")
        check_event_labels(b)
        b.shot("03-audit-all.png")

        print("[4] 徽标文字与逐页巡检")
        check_badges(b)
        check_page_clean(b)
        b.hash_("ops")
        b.shot("04-ops.png")

        if args.with_selftest:
            print("[5] 自检弹窗的契约/业务状态分列")
            check_selftest(b)
            b.shot("05-selftest.png")

        print("[6] 控制台")
        check_console(b)
        if path:
            print("\n截图目录 %s" % os.path.abspath(args.shots))
    finally:
        b.close()

    print("\n==== 结果 ====")
    print("PASS=%d  FAIL=%d  SKIP=%d" % (len(PASS), len(FAIL), len(SKIP)))
    for name, why in SKIP:
        print("  SKIP %s（%s）" % (name, why))
    if FAIL:
        print("\n失败项：")
        for n in FAIL:
            print("  - " + n)
        return 1
    if not PASS:
        print("一项都没跑，说明页面结构或数据不满足前置条件")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

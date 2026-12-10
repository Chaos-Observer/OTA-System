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
import re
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
    # 证据字符串化：调用点传数字/布尔（行数、勾选项个数）是很自然的写法，
    # 让 helper 兜住，而不是每处都写 str() —— 漏一处就整条检查崩掉，
    # 崩溃还会盖住后面所有检查项。
    detail = "" if detail is None else str(detail)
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
                    # 带上 URL：只有"Failed to load resource"的记录等于没有信息，
                    # 排查时还得猜是哪个请求（实测踩过，最后靠 network 面板才发现）。
                    self.errors.append("[%s] %s %s%s" % (
                        e["level"], e.get("source"), e.get("text"),
                        ("  → " + e["url"]) if e.get("url") else ""))
            elif msg.get("id") == mid:
                return msg

    def js(self, expr):
        r = self.send("Runtime.evaluate", expression=expr, returnByValue=True,
                      awaitPromise=True)
        res = r.get("result", {}).get("result", {})
        if res.get("subtype") == "error":
            self.errors.append("eval: " + str(res.get("description", ""))[:300])
        return res.get("value")

    def wait_for(self, expr, limit=8.0, step=0.15):
        """等一个 JS 条件为真。

        固定 sleep 是这类脚本最脆的地方：本机快时白等，机器忙时又不够。
        切页之后审计页还要异步取数，写死 1.4 秒会时不时拿到空表，
        然后 SKIP —— 看着像"产品没数据"，其实是脚本自己的时序问题。
        """
        t0 = time.time()
        while time.time() - t0 < limit:
            if self.js(expr):
                return True
            time.sleep(step)
        return False

    def goto(self, url, wait=2.2):
        self.send("Page.navigate", url=url)
        time.sleep(wait)

    def hash_(self, view, wait=1.6):
        self.js("location.hash='#/%s'" % view)
        time.sleep(wait)

    def shot(self, name, selector=None):
        """截屏。给了 selector 就只拍那个元素的范围。

        为什么需要这个：弹窗在页面顶部，`captureBeyondViewport=True` 会连下面
        整页背景一起拍进来，弹窗只占图高的三分之一，锁定项那几行小字在图上
        不到 10 像素高 —— 图存在，但读不出"状态迁移从哪个状态开始"。给人看的
        证据必须能看清它想证明的东西。

        clip 用页面坐标（rect + scroll 偏移），不受当前滚动位置影响；弹窗内部
        滚动时只拍到当前可见的那部分，这正是需要的。
        """
        params = {"format": "png", "captureBeyondViewport": True}
        if selector:
            rect = self.js("""(function(){var e=document.querySelector(%s);
              if(!e) return null; var r=e.getBoundingClientRect();
              return {x:r.left+window.scrollX, y:r.top+window.scrollY,
                      width:r.width, height:r.height};})()""" % json.dumps(selector))
            if rect and rect.get("width") and rect.get("height"):
                params["clip"] = {"x": rect["x"], "y": rect["y"],
                                  "width": rect["width"], "height": rect["height"],
                                  "scale": 1}
        data = self.send("Page.captureScreenshot", **params).get("result", {}).get("data")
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
        # 「每页 N」在范围文字里，不在表格容器里 —— 照 #audit-rows 找必然拿不到。
        per_page = b.js("""(function(){var e=document.getElementById('audit-scope-text');
          if(!e) return 0; var m=(e.textContent||'').match(/每页\\s*(\\d+)/);
          return m?parseInt(m[1],10):0;})()""") or 0
        # 总数超过一页时，行数等于每页条数 —— 只断言"共 N 条 = 行数"会在
        # 事件数一过 50 就误报（这不是缺陷，是断言写死了不分页的前提）。
        want = min(rows_all, per_page) if per_page else rows_all
        check(rows_after == want, "分页「共 N 条」与表格行数一致",
              "共 %s 条 / 每页 %s / %s 行" % (rows_all, per_page, rows_after))
    else:
        skip("分页总数与行数一致", "页面上没有分页条（数据不足一页）")
    # 截图必须在这个**还勾着**的时刻拍。原来这张图放在 check_event_labels 之后，
    # 而那个检查收尾会把勾选取消 —— 于是文件名叫 03-audit-all.png，内容却是
    # 「本段 2 / 全部 42 条」的默认视图。看截图的人会以为「勾选没生效」，
    # 而断言明明是绿的 —— 自相矛盾的证据比没有证据更容易误导人。
    b.shot("03-audit-all.png")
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


def check_audit_summary(b):
    """审计「摘要」列必须真的能填充：不能整列空白，也不能冒出英文枚举。

    这是本轮实测踩到的：摘要列硬编码了 6 个 payload 键，而现场 42 条事件里
    出现过 38 个不同的键 —— `archive_published` 用 version/version_set，
    `wave_evaluated` 用 wave/fail/rate，于是这些行的摘要列是**空白**。
    空白比缺列更糟：看着像"这件事没被记录到"。

    断言两个方向：
      1. 填充率 —— 一条都没空
      2. 无英文 —— 摘要里的 status/direction/kind 必须是中文
         （踩过：`方向 upgrade`，因为 statusLabel 不查 direction 组）
    """
    b.hash_("audit", 1.4)
    # 先等审计页自己把表格渲染出来（切页后是异步取数），否则勾选框还不存在，
    # 会得到"审计表没有数据行"的 SKIP —— 那是自己的时序问题，不是产品缺陷。
    ok = b.wait_for("document.querySelectorAll('#audit-rows tbody tr').length > 0", 8)
    if not ok:
        skip("审计摘要列能填充（无空行）", "审计表 8 秒内没有渲染出数据行")
        return
    b.js("var c=document.getElementById('audit-scope');if(c&&!c.checked)c.click();")
    time.sleep(1.8)
    rows = b.js("""(function(){
      return Array.from(document.querySelectorAll('#audit-rows tbody tr')).map(function(tr){
        var td=tr.children;
        var ev=((td[1]||{}).innerText||'').split(String.fromCharCode(10))[0];
        return {ev:ev,
                sum:(td[3]||{}).innerText||''};});})()""") or []
    if not rows:
        skip("审计摘要列能填充（无空行）", "审计表没有数据行")
        return
    # 注意占位文字也算"空"：改造后我确实给了「（这条事件没有附加字段）」的兜底，
    # 所以第一版断言用 `not sum.strip()` 判断时会全绿 —— 占位符是非空字符串。
    # 那等于"用兜底文案掩盖了漏字段"，比空白更难看出来。这里明确排除占位符。
    PH = "这条事件没有附加字段"
    empty = [r["ev"] for r in rows if not r["sum"].strip() or PH in r["sum"]]
    check(not empty, "审计摘要列能填充（无空行）",
          "%d/%d 行摘要为空或是占位符，例如：%s" % (len(empty), len(rows), empty[:4]) if empty
          else "%d 行都有摘要" % len(rows))
    # 摘要里的英文枚举：这三个词只会来自未翻译的枚举
    raw = [r["sum"] for r in rows
           if re.search(r"\b(upgrade|downgrade|switch|manual_confirm|APPROVED|PENDING|"
                        r"SUCCESS|DEGRADED|ABORTED|staged|canary)\b", r["sum"])]
    check(not raw, "审计摘要里没有英文枚举",
          "这些摘要含英文枚举：%s" % [x[:80] for x in raw[:3]] if raw else "0 条")
    b.js("var c=document.getElementById('audit-scope');if(c&&c.checked)c.click();")
    time.sleep(1.0)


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


def check_template_forms(b):
    """表单能不能真的建出模板：新建类型 → 落盘 → 出现在列表里。

    为什么要在真浏览器里查而不是只查接口：表单的价值全在"选项齐不齐、
    保存后有没有反馈"。接口 200 但界面把 7 个入口渲染成 1 个、或者保存
    后不刷新列表，用户看到的就是"点了没反应"。
    """
    b.hash_("config", 1.8)
    opened = b.js("""(function(){
      var btn=document.querySelector('[data-action=type-form]');
      if(!btn) return 'no-button';
      if(btn.disabled) return 'disabled';
      btn.click(); return 'ok';})()""")
    if opened != "ok":
        skip("类型模板表单能打开并落盘", "新建按钮不可用（%s）" % opened)
        return
    if not b.wait_for("!document.getElementById('modal').hidden && "
                      "!!document.getElementById('t-save')", 6):
        check(False, "类型模板表单能打开", "弹窗没出现")
        return
    info = b.js("""(function(){
      var m=document.getElementById('modal');
      return {title:(document.getElementById('modal-title')||{}).textContent||'',
              secs:Array.prototype.map.call(m.querySelectorAll('.form-sec h3'),
                     function(x){return x.textContent}),
              ents:m.querySelectorAll('#t-ent input[type=checkbox]').length,
              needed:(document.getElementById('modal-body')||{}).innerText||''};})()""")
    check("类型模板" in info["title"], "标题说明在建什么", info["title"])
    for sec in ("基本声明", "前置条件", "应用与回退", "自验收探针",
                "允许的策略范围", "脚本入口"):
        check(sec in info["secs"], "表单分段：%s" % sec, "、".join(info["secs"] or []))
    # 七个入口必须全部渲染出来：少一个就等于界面在撒谎
    check(info["ents"] == 7, "七个脚本入口都渲染成勾选项", str(info["ents"]))
    check("shebang" in info["needed"] or "执行阶段" in info["needed"] or
          "阶段" in info["needed"], "入口勾选项带执行阶段说明", "")

    # 截图必须在**表单还开着且已填**的时候拍：等它关掉再拍，图里只剩卡片，
    # 看截图的人无法判断分段与勾选项是否真的渲染出来了。
    b.shot("05b-type-form.png")
    # 再拍一张弹窗特写：全页图里表单只占上面一小半，勾选项与建议值 chip
    # 在缩略图尺度上看不清，而这正是这条检查最想留证的地方。
    b.shot("05b-type-form-modal.png", selector="#modal .modal-card")

    tid = "ui_check_type"
    b.js("""(function(){
      document.getElementById('t-id').value='%s';
      document.getElementById('t-af').value='signed_bin';
      document.getElementById('t-am').value='apply_signed_bin';
      document.getElementById('t-rm').value='restore_previous_bin';
      document.getElementById('t-pt').value='boot_and_heartbeat';
      document.getElementById('t-hw-x').value='ui-board-a';
      document.getElementById('t-save').click();})()""" % tid)
    ok = b.wait_for("document.getElementById('modal').hidden", 12)
    check(ok, "保存后弹窗关闭（说明没被校验拦下）",
          "" if ok else b.js("(document.getElementById('t-msg')||{}).textContent||''"))
    listed = b.wait_for("""(function(){
      var t=document.querySelector('#v-config').innerText||'';
      return t.indexOf('%s')>=0;})()""" % tid, 8)
    check(listed, "新建的类型出现在类型模板列表里（保存后自动刷新）", tid)

    # ---- 元规则表单：锁定项要能看见，但不能改 ----
    b.js("document.querySelector('[data-action=rule-form]').click()")
    if not b.wait_for("!document.getElementById('modal').hidden && "
                      "!!document.getElementById('r-save')", 6):
        check(False, "元规则表单能打开", "弹窗没出现")
        return
    r = b.js("""(function(){
      var m=document.getElementById('modal');
      var txt=m.innerText||'';
      return {txt:txt,
              locked:m.querySelectorAll('.locked-box').length,
              tags:m.querySelectorAll('.tag-ok,.tag-bad').length,
              stateInput:!!document.getElementById('r-state')};})()""")
    check("引擎锁定项" in r["txt"], "规则表单把引擎锁定项单列出来", "")
    check(r["locked"] >= 2, "锁定块渲染出状态迁移与一致性核对", str(r["locked"]))
    check(r["tags"] >= 2, "每一项都标了与引擎是否一致", str(r["tags"]))
    check(not r["stateInput"], "状态集合没有做成可编辑输入（改了框架起不来）", "")
    check("原样保留" in r["txt"], "说明表单未覆盖的契约会原样保留", "")

    # 迁移表第一行必须是起点。曾经响应层用 sort_keys=True，把 transitions 按字母
    # 排成 CANCELLED 打头，规则表单照这个顺序渲染 —— 整张表既没有起点也没有流向，
    # 而所有接口断言都是绿的（它们只比对键值，不看顺序）。
    first_line = b.js("""(function(){var b=document.querySelector('#modal .locked-box');
      if(!b) return ''; var rows=b.querySelectorAll('div[style*=\"margin-left\"]');
      return rows.length?rows[0].innerText:'';
    })()""") or ""
    check(first_line.strip().startswith("PENDING"),
          "状态迁移从起点 PENDING 开始（不是字母序）", repr(first_line[:40]))

    # 一致性核对不能只标"一致"不给值：看不见结论的依据，等于让人相信一句话。
    vals = b.js("""(function(){var b=document.querySelectorAll('#modal .locked-box')[1];
      if(!b) return 0; return b.querySelectorAll('.mono').length;})()""") or 0
    check(vals >= 6, "六项核对都写出了实际取值", str(vals))

    b.shot("05c-rule-form.png")
    # 锁定块在弹窗下半部，整页图里只占几十像素 —— 单独滚到它，并只拍弹窗范围，
    # 否则"顺序对不对、值有没有写出来"在唯一的证据里看不清。
    # 滚到**第二个** locked-box（六项一致性核对那一块）：第一个是状态迁移表，
    # 滚到它时下面六项取值刚好被挡在滚动区外，图里只能看到一半证据。
    b.js("""(function(){var b=document.querySelectorAll('#modal .locked-box')[1];
      if(b) b.scrollIntoView({block:'center'});})()""")
    # 等上一步"类型模板已创建"的 toast 自己消失，否则它会盖住弹窗底部按钮，
    # 看图的人会以为保存按钮被什么问题挡住了。
    b.wait_for("!document.querySelector('.toast')", 6)
    b.shot("05c-rule-lock.png", selector="#modal .modal-card")
    b.js("var c=document.querySelector('#modal-foot [data-close]');if(c)c.click()")
    time.sleep(0.4)

    # ---- 脚本导入：多选入口存在 ----
    b.js("document.querySelector('[data-action=import-scripts]').click()")
    if b.wait_for("!document.getElementById('modal').hidden && "
                  "!!document.getElementById('im-files')", 6):
        multi = b.js("document.getElementById('im-files').multiple")
        check(multi is True, "脚本导入支持一次多选文件", multi)
        b.js("var c=document.querySelector('#modal-foot [data-close]');if(c)c.click()")
        time.sleep(0.3)
    else:
        check(False, "脚本导入面板能打开", "弹窗没出现")

    # 清掉这次检查建出来的类型，避免演示数据越跑越脏
    b.js("""fetch('/api/config/file/delete',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({kind:'type',name:'%s',operator:'browser-check'})})""" % tid)
    time.sleep(0.6)


def check_understandability(b):
    """可理解性三件事：术语有解释、枚举全中文、每页有引导条。

    这三样是 v2.12.7 为响应「可用性、可理解性、可维护性、可交互性、易用性太差」
    加的，而原有 14 项检查一项都没覆盖它们 —— 加功能不加检查，下一轮重构时
    就没人知道它们被破坏了。

    **必须逐页扫**：第一版只看了"当前页"，结果把 `staged` 从 text.js 里删掉之后
    仍然全绿 —— 因为仪表盘上根本没有分批的单。那种"看起来覆盖了、其实没覆盖"的
    检查比没有更危险，会让人误以为改坏了会被发现。所以这里用一个循环跑十页。
    """
    views = ("dash", "instances", "archives", "runs", "audit", "config",
             "ops", "system", "bundle", "simulation")
    terms_total = 0
    no_tip, no_why, raw, missing, no_next = [], [], [], [], []
    for v in views:
        b.hash_(v, 0.55)
        info = b.js("""(function(){
          var r={terms:[],raw:[],intro:null};
          var on=document.querySelector('.view.on');
          if(on){
            on.querySelectorAll('.term').forEach(function(n){
              r.terms.push({t:(n.textContent||'').trim(), title:n.getAttribute('title')||''});});
            on.querySelectorAll('.enum-raw').forEach(function(n){
              r.raw.push((n.textContent||'').trim());});
            var e=on.querySelector('.view-intro');
            if(e){var t=e.innerText||'';r.intro={len:t.length,hasNext:/下一步|第一次用/.test(t)};}
          }
          return r;})()""") or {}
        for x in info.get("terms") or []:
            terms_total += 1
            if len(x["title"]) < 20:
                no_tip.append(v + ":" + x["t"])
            elif "为什么" not in x["title"]:
                no_why.append(v + ":" + x["t"])
        raw += [(v + ":" + x) for x in (info.get("raw") or [])]
        it = info.get("intro")
        if not it:
            missing.append(v + ": 没有引导条")
        elif it.get("len", 0) < 20:
            missing.append(v + ": 引导条过短")
        elif not it.get("hasNext"):
            no_next.append(v)

    check(terms_total > 0, "十页共出现术语角标", "%d 个" % terms_total)
    check(not no_tip, "每个术语都带解释",
          "这些角标没有 title：%s" % no_tip[:5] if no_tip else
          "%d 个角标都有解释" % terms_total)
    check(not no_why, "术语解释回答了「为什么」",
          "这些只说了是什么：%s" % no_why[:5] if no_why else "")
    check(not raw, "十页上的枚举都有中文名",
          "这些值没翻译（text.js 的 ENUM 缺词条）：%s" % sorted(set(raw))[:8] if raw
          else "0 个未翻译值")
    check(not missing, "十个视图都有引导条", "；".join(missing) if missing else "dash..simulation")
    check(not no_next, "引导条都写了下一步", "；".join(no_next) if no_next else "")

    # 帮助面板要能打开，且包含快捷键与术语表（用户不必回文档找）
    b.js("var x=document.getElementById('btn-help-top')||document.getElementById('btn-help');"
         "if(x)x.click();")
    time.sleep(0.6)
    help_txt = b.js("""(function(){var m=document.getElementById('modal');
      if(!m||m.hidden) return '';return m.innerText||'';})()""") or ""
    check("术语" in help_txt and len(help_txt) > 200, "帮助面板能打开且含术语表",
          "%d 字" % len(help_txt))
    b.js("var c=document.querySelector('#modal-foot [data-close]');if(c)c.click();")
    time.sleep(0.3)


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

        print("[4] 徽标文字与逐页巡检")
        check_badges(b)
        check_page_clean(b)
        b.hash_("ops")
        b.shot("04-ops.png")

        print("[4a] 审计摘要列的可读性")
        check_audit_summary(b)

        print("[4b] 可理解性：术语解释 / 枚举中文 / 每页引导")
        b.hash_("dash")
        check_understandability(b)
        b.shot("04b-intro.png")

        if args.with_selftest:
            print("[5] 自检弹窗的契约/业务状态分列")
            check_selftest(b)
            b.shot("05-selftest.png")

        print("[5b] 表单建模板：类型 / 元规则 / 脚本导入")
        check_template_forms(b)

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

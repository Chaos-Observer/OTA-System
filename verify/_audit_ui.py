# -*- coding: utf-8 -*-
"""把十个视图逐个截图 + 量化，用来看"一个没见过这套系统的人，第一眼能看懂多少"。

**为什么不叫 ui_audit.py**：文件名的下划线前缀让 `verify/[!_]*.py` 的自动发现
跳过它 —— 它需要一个**已经在跑的 Web 现场**，混进无头回归只会得到一堆连接失败。
和 `web_browser_check.py` 同类：人工怀疑界面有问题时的一条可复现通道。

和 web_browser_check 的分工：
  - web_browser_check.py  断言（有没有解释、有没有英文、有没有引导）→ 退出码说话
  - _audit_ui.py          量化 + 留图（字数、可点数、列数、是否折行）→ 给人看趋势

只截图、只测量，不改任何东西。

用法：
    python verify/_demo_web.py --port 18800 &
    python verify/_audit_ui.py [--base http://127.0.0.1:18800]
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_browser_check import Browser, find_chrome  # noqa: E402

OUT = os.path.abspath(".webdbg/audit")
VIEWS = ["dash", "instances", "archives", "runs", "audit", "config",
         "ops", "system", "bundle", "simulation"]


def stats(b, view):
    return b.js("""(function(){
      var v=document.getElementById('v-%s');
      if(!v) return {missing:true};
      var txt=(v.innerText||'');
      var btns=v.querySelectorAll('button, .nav-item, a, select, input');
      var help=v.querySelectorAll('[title], .hint, .help, [data-help]');
      var tables=v.querySelectorAll('table');
      var cols=[];
      tables.forEach(function(t){ cols.push(t.querySelectorAll('thead th').length); });
      var empty=v.querySelectorAll('.empty, .faint');
      return {
        chars: txt.length,
        words: txt.replace(/\\s+/g,' ').trim().slice(0,600),
        clicks: btns.length,
        helps: help.length,
        tables: tables.length,
        cols: cols,
        emptyHints: Array.prototype.map.call(empty, function(e){return (e.innerText||'').slice(0,80);}).slice(0,6),
        hasIntro: !!v.querySelector('.view-intro, .intro, .guide'),
        scrollH: v.scrollHeight, clientH: v.clientHeight
      };
    })()""" % view)


def main(argv=None):
    ap = argparse.ArgumentParser(description="十个视图截图 + 可读性量化")
    ap.add_argument("--base", default="http://127.0.0.1:18800", help="已运行的 Web 服务地址")
    args = ap.parse_args(argv)
    chrome = find_chrome()
    if not chrome:
        print("找不到 Chrome，跳过（这不是缺陷，是环境缺 GUI）")
        return 2
    base = args.base.rstrip("/")
    b = Browser(chrome, OUT, 9451)
    try:
        b.goto(base + "/", 2.6)
        out = {}
        for v in VIEWS:
            b.hash_(v, 1.8)
            s = stats(b, v)
            out[v] = s
            b.shot("view-" + v)
            print("%-11s chars=%-5s clicks=%-3s helps=%-3s tables=%-2s cols=%-10s intro=%s" % (
                v, s.get("chars"), s.get("clicks"), s.get("helps"),
                s.get("tables"), s.get("cols"), s.get("hasIntro")))
        with open(os.path.join(OUT, "stats.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        print("\n截图:", OUT)
    finally:
        b.close()


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""Web 功能对齐（v2.12.2）：脚本契约校验、接入自检、审计手工封存。

起因：用户问「功能都在 web 可用了吗」。实测差集发现三处只有命令行能做的事：
  - `ota audit-rotate`     —— v2.12.0 新加，忘了配 Web 入口
  - `ota script-check`     —— Web 的列表校验没传 rules，比 CLI 弱
  - `ota script-selftest`  —— 完全没有 Web 入口

最后一条用例是守护断言：拿 CLI 子命令清单和 Web 路由/动作清单做差集，
新增命令却没补 Web 入口时直接失败，不用等人来问。
"""

import io
import os
import re
import shutil
import tempfile
import unittest

from ota.auditor import AuditLog, close_gates, list_segments
from ota.config_api import ConfigApiError, check_script_set, selftest_script_set
from ota.rules import load_rule_template

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ScriptCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = os.path.join(self.tmp.name, "cfg")
        shutil.copytree(os.path.join(ROOT, "config"), self.cfg)
        self.rules = load_rule_template(os.path.join(self.cfg, "rules.schema.yaml"))

    def tearDown(self):
        close_gates()
        self.tmp.cleanup()

    def mk_bad(self):
        d = os.path.join(self.cfg, "scripts", "bad", "1.0.0")
        os.makedirs(d, exist_ok=True)
        with io.open(os.path.join(d, "script.yaml"), "w", encoding="utf-8") as f:
            f.write("script_set_id: bad\n")
        return d

    def test_check_ok_applies_rules(self):
        r = check_script_set(self.cfg, "example-mcu", "1.0.0", self.rules)
        self.assertTrue(r["ok"], r["errors"])
        self.assertTrue(r["rules_applied"], "必须真的把规则模板传下去")

    def test_check_reports_missing_entrypoints(self):
        self.mk_bad()
        r = check_script_set(self.cfg, "bad", "1.0.0", self.rules)
        self.assertFalse(r["ok"])
        self.assertTrue(any("缺少脚本入口" in e for e in r["errors"]), r["errors"])

    def test_check_rejects_missing_set_and_traversal(self):
        with self.assertRaises(ConfigApiError):
            check_script_set(self.cfg, "nope", "1.0.0", self.rules)
        with self.assertRaises(ConfigApiError):
            check_script_set(self.cfg, "../..", "1.0.0", self.rules)

    def test_selftest_runs_all_entrypoints(self):
        r = selftest_script_set(self.cfg, "example-mcu", "1.0.0", self.rules,
                                timeout_sec=20)
        self.assertTrue(r["ok"], r.get("errors"))
        self.assertEqual(len(r["entries"]), 7, "七个入口都要跑一遍")

    def test_selftest_short_circuits_on_structure_failure(self):
        """结构不合规时不去执行脚本 —— 少起七个注定失败的子进程。"""
        self.mk_bad()
        r = selftest_script_set(self.cfg, "bad", "1.0.0", self.rules, timeout_sec=10)
        self.assertFalse(r["ok"])
        self.assertEqual(r["entries"], {}, "结构都不对就不该执行")


class AuditRotate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        close_gates()
        self.tmp.cleanup()

    def test_refuses_lone_segment_start(self):
        """连点封存不该产生只含接链事件的垃圾段。"""
        lg = AuditLog(os.path.join(self.tmp.name, "audit.wal"))
        lg.append("ev", "op")
        self.assertTrue(lg.rotate_now())
        self.assertFalse(lg.rotate_now(), "只有接链事件时不得再封存")
        self.assertIn("只有接链事件", lg.last_rotate_reason)
        self.assertEqual(len(list_segments(lg.wal_path)), 1)
        lg.close()

    def test_refusal_reasons_are_distinct(self):
        """三种拒绝原因要能区分 —— 都报「未轮转」会让人查错方向。"""
        lg = AuditLog(os.path.join(self.tmp.name, "audit.wal"))
        self.assertFalse(lg.rotate_now())
        self.assertIn("为空", lg.last_rotate_reason)
        self.assertNotIn("接链事件", lg.last_rotate_reason)
        lg.close()


def _read(root, *rel):
    with io.open(os.path.join(root, *rel), encoding="utf-8") as f:
        return f.read()


def cli_commands(root=ROOT):
    """`ota <cmd>` 的全部子命令名。解析 add("...") 而不是 --help，避免起子进程。"""
    return set(re.findall(r'add\("([a-z0-9-]+)"', _read(root, "ota", "cli.py")))


def web_surface(root=ROOT):
    """Web 侧可被点到的入口词表：路由路径段 + 动态路由动作名 + 前端 action 名。

    刻意不拿整份源码做子串匹配 —— 那样 `audit` 会在任意注释里命中，守护断言
    等于没写。只认这四种真实入口声明。
    """
    web = _read(root, "ota", "web.py")
    js = _read(root, "ota", "web", "app.js")
    tokens = set(re.findall(r'path == "([^"]+)"', web))          # 静态路由
    for grp in re.findall(r'parts\[\d+\] in \(([^)]*)\)', web):  # 动态路由动作名
        tokens.update(re.findall(r'"([a-z0-9/-]+)"', grp))
    tokens.update(re.findall(r'case "([a-z0-9-]+)"', js))        # 前端分派
    tokens.update(re.findall(r'data-action="([a-z0-9-]+)"', js))  # 页面按钮
    return tokens


def route_candidates(cmd):
    """把 `a-b` 形式的命令名折成可能的路由名。

    CLI 用连字符、路由用斜杠，且两边词序不一定一致（`gc-versions` → `versions/gc`），
    所以一并给出正序、倒序、复数化三种形态，命中任意一个即可。
    """
    out = {cmd, cmd.replace("-", "")}
    parts = cmd.split("-")
    slash = "/".join(parts)
    out.update({slash, "/".join(reversed(parts))})
    if len(parts) == 1:
        out.add(cmd + "s")                       # run -> runs
    else:
        out.add(parts[0] + "s/" + "/".join(parts[1:]))   # script-check -> scripts/check
    return out


def diff_commands(root=ROOT, no_web=None):
    """返回「既没有 Web 入口、又没登记白名单」的命令列表。

    抽成函数是为了让注入式用例能用同一套判定跑在临时副本上 —— 否则「守护断言
    有效」这句话没有证据。
    """
    no_web = no_web or {}
    surface = web_surface(root)
    missing = []
    for c in sorted(cli_commands(root)):
        if c in no_web:
            continue
        cands = route_candidates(c)
        # 末段相同也算命中：`reload` 对应 config/reload、`resolve` 对应 versions/resolve，
        # 这是本项目「路由 = 资源/动作」的常态。不按段边界匹配就会把整份源码当前缀用。
        if cands & surface or any(t.rsplit("/", 1)[-1] in cands for t in surface):
            continue
        missing.append(c)
    return missing


class CliWebParity(unittest.TestCase):
    """守护断言：CLI 子命令必须要么有 Web 入口，要么在白名单里写明理由。

    v2.12.0 加了 `audit-rotate` 却忘了配 Web 入口，是靠人工翻代码发现的；
    v2.12.2 补齐时又是靠人工翻代码列清单。这条路不可持续，所以把差集固化下来：
    以后新增命令没补 Web 入口，这里直接红，不用等人来问「功能都在 web 可用了吗」。
    """

    #: 路由名与命令名对不上的那几个，只能人工登记；其余一律靠 route_candidates 自动匹配
    NO_WEB = {
        "web": "启动 Web 服务本身，不是页面功能",
        "serve": "启动守护循环，不是页面操作",
        "precheck": "设备侧回调，由脚本/设备发起，不是人在页面上点的",
        "init": "页面用 config/plan + POST instances 两步完成，没有同名命令",
        "dispatch": "已由 operations 路由的 dispatchable 字段承担",
        "status": "已由 runs 列表路由承担",
        "bundle": "已拆成 bundle/create|inspect|import 三个路由",
        "audit-export": "已由 GET audit/batch 承担（跨段全量导出）",
    }

    def test_no_cli_command_silently_missing_from_web(self):
        self.assertGreater(len(cli_commands()), 20,
                           "命令清单解析失败，正则可能没跟上 CLI 写法")
        self.assertGreater(len(web_surface()), 40, "Web 入口清单解析失败")
        missing = diff_commands(ROOT, self.NO_WEB)
        self.assertEqual(missing, [],
                         "这些命令既没有 Web 入口，也没写进 NO_WEB 白名单: %s" % missing)

    def test_guard_actually_catches_a_new_unwired_command(self):
        """注入式自证：真往 CLI 里加一条没配 Web 的命令，差集必须报出来。

        只跑「当前全绿」无法证明守护断言有效 —— 也可能它压根匹配不上任何东西、
        永远返回空列表。这条用例把那种假绿堵掉。
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.makedirs(os.path.join(tmp.name, "ota", "web"))
        for rel in (("ota", "cli.py"), ("ota", "web.py"), ("ota", "web", "app.js")):
            shutil.copy(os.path.join(ROOT, *rel), os.path.join(tmp.name, *rel))

        base = diff_commands(tmp.name, self.NO_WEB)
        self.assertEqual(base, [], "副本上差集应为空，否则注入实验无意义: %s" % base)

        p = os.path.join(tmp.name, "ota", "cli.py")
        with io.open(p, encoding="utf-8") as f:
            src = f.read()
        anchor = 'sp = add("audit-rotate"'
        self.assertIn(anchor, src, "注入锚点没找到，注入没生效")
        src = src.replace(anchor, 'add("frobnicate", help="x")\n    ' + anchor, 1)
        self.assertIn('add("frobnicate"', src, "注入没生效")
        with io.open(p, "w", encoding="utf-8") as f:
            f.write(src)

        self.assertEqual(diff_commands(tmp.name, self.NO_WEB), ["frobnicate"],
                         "新增命令没配 Web 入口却没被守护断言抓到")

    def test_whitelist_entries_are_real_and_explained(self):
        """白名单不能变垃圾桶：每条都得是现存命令，且写清为什么不配 Web 入口。

        这条同时负责清理：命令改名或删除后，白名单里的死条目会让测试红，
        逼着一起改，而不是留一堆没人敢删的历史注释。
        """
        cmds = cli_commands()
        for cmd, why in self.NO_WEB.items():
            self.assertIn(cmd, cmds, "白名单里的命令已不存在: " + cmd)
            self.assertGreater(len(why.strip()), 4, "白名单条目必须写理由: " + cmd)

    def test_recently_added_commands_are_reachable(self):
        """v2.12.2 补齐的三个：路由、前端分派、页面按钮三处都要在。"""
        web = _read(ROOT, "ota", "web.py")
        js = _read(ROOT, "ota", "web", "app.js")
        for needle, where in (("audit/rotate", web), ("scripts/check", web),
                              ("scripts/selftest", web),
                              ("rotate-audit", js), ("check-script-set", js),
                              ("selftest-script-set", js)):
            self.assertIn(needle, where, "缺少 Web 入口: " + needle)
        surface = web_surface()
        for action in ("rotate-audit", "check-script-set", "selftest-script-set"):
            self.assertIn(action, surface, "按钮动作没接进分派: " + action)


if __name__ == "__main__":
    unittest.main()

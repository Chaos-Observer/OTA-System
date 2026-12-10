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


def _method_body(src, header):
    """从 `header`（含缩进的 def 行）截到下一个同级 def / 文件末尾。

    比 `src[i:i + N]` 稳：固定字符数的窗口在重构后必然过期。删除逻辑从路由分支
    抽到 `_delete_instance` 方法之后，`parts[2] == "delete"` 后面 1800 字符已经
    不含 `append_audit`，断言就红了 —— 那不是行为退化，是锚点过期。
    """
    i = src.index(header)
    indent = len(header) - len(header.lstrip())
    m = re.compile(r"\n {" + str(indent) + r"}(?:def |@)").search(src, i + len(header))
    return (src[i:m.start()] if m else src[i:]).rstrip() + "\n"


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


class EventLabels(unittest.TestCase):
    """事件类型与前端翻译表的一致性。

    起因：审计界面把 `audit_segment_start` 原样显示成英文。查下来是每次新增
    事件类型都只改了后端，忘了改 `EVENT_LABEL` —— 和"加了 CLI 命令忘了配
    Web 入口"是同一个病根：同一事实在两张表里各写一次，靠人同步必然漏。

    这里用 AST 扫后端全部事件类型（`append_audit("x")` / `_audit("x")` /
    `event_type="x"`），逐个要求前端有中文标签。漏一个直接红。
    """

    def backend_event_types(self):
        import ast
        root = os.path.join(ROOT, "ota")
        out = set()
        for fn in sorted(os.listdir(root)):
            if not fn.endswith(".py"):
                continue
            with io.open(os.path.join(root, fn), encoding="utf-8") as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fnobj = node.func
                name = (fnobj.attr if isinstance(fnobj, ast.Attribute)
                        else fnobj.id if isinstance(fnobj, ast.Name) else "")
                for kw in node.keywords:
                    if (kw.arg == "event_type" and isinstance(kw.value, ast.Constant)
                            and isinstance(kw.value.value, str)):
                        out.add(kw.value.value)
                if name in ("append_audit", "_audit", "append") and node.args:
                    a0 = node.args[0]
                    if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                        v = a0.value
                        # 只认 snake_case 形态，过滤 errors.append("人话错误")
                        if re.match(r"^[a-z][a-z0-9]*(_[a-z0-9]+)+$", v):
                            out.add(v)
        return out

    def frontend_labels(self):
        js = _read(ROOT, "ota", "web", "app.js")
        blk = re.search(r"var EVENT_LABEL = \{([\s\S]*?)\n\};", js)
        self.assertIsNotNone(blk, "EVENT_LABEL 解析失败")
        return set(re.findall(r"(\w+):\s*\"", blk.group(1)))

    def test_every_event_type_has_chinese_label(self):
        types = self.backend_event_types()
        self.assertGreater(len(types), 40, "事件类型扫描失败: %d" % len(types))
        missing = sorted(types - self.frontend_labels())
        self.assertEqual(missing, [],
                         "这些事件类型在界面上会显示英文原名，请补 EVENT_LABEL: %s" % missing)

    def test_recently_added_event_types_are_labelled(self):
        """v2.12 三个轮转/自检相关事件：确认已翻译，别被重构删掉。"""
        labels = self.frontend_labels()
        for t in ("audit_segment_start", "audit_cursor_reset", "script_selftest_run"):
            self.assertIn(t, labels, "缺事件标签: " + t)


class NavCounts(unittest.TestCase):
    """侧边栏计数必须覆盖仪表盘 KPI 里的每个实体。

    起因：仪表盘写「版本档 2」，侧边栏「版本档」后面什么都没有 —— 同一页上
    两处对同一事实给了不同答案。counts 对象漏了 archives 键，而 `span.textContent
    = counts[k] == null ? "" : counts[k]` 把"没这个键"渲染成了空白，不报错。
    """

    def test_counts_cover_entities_shown_in_kpi(self):
        js = _read(ROOT, "ota", "web", "app.js")
        blk = re.search(r"var counts = \{([\s\S]*?)\n  \};", js)
        self.assertIsNotNone(blk, "counts 字面量解析失败，结构可能改了")
        keys = set(re.findall(r"(\w+):", blk.group(1)))
        # 仪表盘 KPI 与实际有数据的页签
        need = {"instances", "archives", "runs", "audit"}
        self.assertTrue(need <= keys, "侧边栏缺计数: %s" % sorted(need - keys))

    def test_runs_count_is_total_not_open_only(self):
        """侧边栏「切换单」必须是总数，不能只数未关闭的。

        实测踩过（v2.12.3 补的第四处）：`runs: S.runs.filter(r => !r.closed)`
        在 4 个单（2 在途 2 已关闭）的现场上让侧边栏写 2、仪表盘 KPI 写 4。
        KPI 主数字是 `o.runs`（全部），只有副文本才分「在途 / 已关闭」，
        所以角标必须同口径，否则又是「同一事实两个来源」。

        不用正则匹配这一行：转义层数多，实测把可读的表达式写成了不可读的。
        按行切更直白 —— 也更容易在失败信息里看出到底抓到了什么。
        """
        js = _read(ROOT, "ota", "web", "app.js")
        start = js.find("var counts = {")
        self.assertGreater(start, -1, "counts 字面量找不到了，结构可能改了")
        end = js.find("};", start)
        self.assertGreater(end, start, "counts 字面量没闭合")
        lines = [ln.strip() for ln in js[start:end].splitlines()]
        runs = [ln for ln in lines if ln.startswith("runs:")]
        self.assertEqual(len(runs), 1, "counts.runs 应恰好一行，实际: %s" % runs)
        expr = runs[0].split(":", 1)[1].strip().rstrip(",")
        self.assertNotIn("closed", expr,
                         "侧边栏计数不能按 closed 过滤，与 KPI 主数字口径不一: %s" % expr)
        self.assertIn("S.runs.length", expr,
                      "侧边栏计数应取 S.runs.length: %s" % expr)
        # KPI 主数字必须是全部单量，否则上面这条的对照关系就不成立了
        self.assertIn('kpi(term("run", "切换单"), o.runs', js,
                      "KPI「切换单」主数字改了口径，请同步侧边栏与此断言")

    def test_every_nav_item_with_count_has_a_source(self):
        """nav-item 的 data-tab 必须能在 counts 里对上，否则显示空白。"""
        import html as _html
        idx = _read(ROOT, "ota", "web", "index.html")
        tabs = set(re.findall(r'data-tab="(\w+)"', idx))
        js = _read(ROOT, "ota", "web", "app.js")
        blk = re.search(r"var counts = \{([\s\S]*?)\n  \};", js)
        keys = set(re.findall(r"(\w+):", blk.group(1)))
        # 这些页签本身没有"计数"概念，空白是正常的
        no_count = {"dash", "config", "ops", "system", "bundle", "simulation"}
        missing = sorted((tabs & {"instances", "archives", "runs", "audit"}) - keys)
        self.assertEqual(missing, [], "页签有数据但无反栏计数: %s" % missing)
        self.assertTrue(no_count <= tabs, "页签名变了，请同步此断言")


class SelftestBadge(unittest.TestCase):
    """自检徽标不能把"业务状态"当成"契约结论"。

    起因（真实 Chrome 里点出来的）：七个入口契约全合规，后端 ok=true，
    但每个脚本回传 status=FAILED（MOCK 在 9.9.9 下预期如此）。前端写的是
    `errs.length ? badge("FAILED", it.status) : badge("SUCCESS", it.status)`
    —— errors 为空时渲染出**绿徽标 + "FAILED" 文字**，标题还写"自检通过"。
    读起来自相矛盾，而且把"契约合规"这件真实结论盖掉了。
    """

    def test_badge_text_is_contract_verdict(self):
        js = _read(ROOT, "ota", "web", "app.js")
        # 契约结论与业务状态必须是两个字段
        self.assertIn('badge("SUCCESS", "合规")', js,
                      "契约合规要用「合规」作徽标文字，不能用脚本自报的 status")
        self.assertIn('badge("FAILED", "不合规")', js,
                      "契约不合规要用「不合规」作徽标文字")
        # 收缩到 selftest 函数体里检查，避免误伤别处
        body = js[js.index("function selftestScriptSet"):]
        body = body[:body.index("\nasync function verifyAudit")]
        self.assertNotIn('badge("SUCCESS", it.status', body,
                         "徽标文字不能取 it.status —— 那是业务状态")
        self.assertNotIn('badge("FAILED", it.status', body,
                         "徽标文字不能取 it.status —— 那是业务状态")
        self.assertIn("回传状态", body, "业务状态要单独成列并标明含义")


def _enum_keys(txt, group):
    """从 text.js 里取出 ENUM.<group> 的键集合。

    手写解析而不用正则：这条断言上一版就是被 `\\w+` 的多层转义坑过的，
    可读性也差。ENUM 的分组都是纯平的 "键: \"值\"" 映射，按冒号切足够。
    """
    i = txt.find(group + ":")
    if i < 0:
        return None
    i = txt.index("{", i) + 1
    j = txt.index("}", i)
    keys = set()
    for part in txt[i:j].split(","):
        k = part.split(":")[0].strip()
        # 值两端是双引号，个别分组的键后面紧跟换行缩进，都要剥掉
        k = k.strip("'\"")
        if k:
            keys.add(k)
    return keys


class BadgeLabels(unittest.TestCase):
    """状态徽标必须显示中文，且覆盖 BADGE 里的每个枚举。

    起因（截图看出）：运行监控的四个 KPI 里三格是数字，第四格「级联视图」用
    27px 数字字号铺了一个英文 `UNKNOWN`；仪表盘「运行健康」一列里也只有它是
    英文，上下都是「有效」「可写」。

    改法：badge 缺省文字走 STATUS_LABEL 中文映射，英文枚举进 title 供排查比对。
    这条断言保证 BADGE 新增状态时不会漏翻译（否则又会出现一个英文徽标）。
    """

    def test_every_badge_state_has_chinese_label(self):
        """徽标用到的每个英文枚举，都必须在 text.js 的 ENUM 里有中文名。

        这条断言原来解析 app.js 里的 STATUS_LABEL。那张表和 text.js 的 ENUM
        三处重叠（加一个状态要记得改两张表，漏一边界面就冒英文），已合并进
        text.js，所以断言也跟着换源 —— 否则它会在「重复表被合并」这件事上报红，
        反过来逼人把重复表加回去。
        """
        js = _read(ROOT, "ota", "web", "app.js")
        txt = _read(ROOT, "ota", "web", "text.js")
        badge = re.search(r"var BADGE = \{([\s\S]*?)\n\};", js)
        self.assertIsNotNone(badge, "BADGE 解析失败")
        self.assertNotIn("var STATUS_LABEL", js,
                         "STATUS_LABEL 已合并进 text.js，不要再在 app.js 里另起一张表")
        states = set(k for k in (ln.split(":")[0].strip() for ln in
                                 badge.group(1).replace("\n", ",").split(",")) if k)
        self.assertGreater(len(states), 10, "状态枚举解析失败: %d" % len(states))
        labels = set()
        for group in ("run_status", "task_state", "approval_state",
                      "alert_level", "cascade_state"):
            keys = _enum_keys(txt, group)
            self.assertIsNotNone(keys, "text.js 的 ENUM 里找不到 %s" % group)
            labels |= keys
        missing = sorted(states - labels)
        self.assertEqual(missing, [], "这些状态会以英文显示，请补 text.js 的 ENUM: %s" % missing)

    def test_badge_uses_status_label_by_default(self):
        js = _read(ROOT, "ota", "web", "app.js")
        body = js[js.index("function badge("):]
        body = body[:body.index("\nfunction eventLabel")]
        self.assertIn("statusLabel(state)", body,
                      "badge 缺省文字必须走中文映射，不能直接用 state 原文")
        self.assertIn("title=", body, "英文枚举要放进 title，排查时才能对上")

    def test_view_status_kpi_uses_text_variant(self):
        """状态词不能用数字字号渲染 —— 27px 的英文会占满整张卡片。"""
        js = _read(ROOT, "ota", "web", "app.js")
        body = js[js.index("kpi(\"级联视图\""):]
        body = body[:body.index("+\n")]     # 该 kpi(...) 调用跨两行，取到语句结束
        self.assertIn("statusLabel(", body, "级联视图 KPI 必须用中文状态名")
        self.assertIn('"text"', body, "状态词必须用 kpi 的 text 变体（小字号）")


class CrossSegmentCounts(unittest.TestCase):
    """轮转后"总事件数"必须跨段统计。

    起因（真实 Chrome 截图看出）：文件里 8 条事件（7 条封存 + 1 条活动），
    仪表盘 KPI「审计事件」、侧边栏「审计」、审计页「共 N 条」**三处都显示 1**。
    根因是它们都读 `AuditLog.count()`，而那个方法只返回内存视图（轮转后即
    活动段）。对运维来说这等于"归档之后审计就没了"，比报错更吓人。

    与 v2.12.1 修的游标问题同源：**count 的语义没有随存储形态一起变**。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wal = os.path.join(self.tmp.name, "audit.wal")

    def tearDown(self):
        close_gates()
        self.tmp.cleanup()

    def _rotated(self, n=20, per=5):
        lg = AuditLog(self.wal, max_events=per)
        for i in range(n):
            lg.append("daemon_step", "daemon", payload={"i": i})
        return lg

    def test_total_events_counts_sealed_and_active(self):
        """注意 count() 的语义要**分开看**：
        同进程内轮转不清理内存视图，count() 仍等于总数；只有新进程（重启）
        的视图才只含活动段 —— 而恰恰是重启后的显示出过错（28 条显示 4 条）。
        所以这里对重启实例断言，而不是对轮转方断言。
        """
        lg = self._rotated(20, 5)
        self.assertGreater(lg.sealed_segments(), 0, "夹具没产生封存段，测试无意义")
        total = lg.total_events()
        self.assertEqual(lg.total_events(), total, "同进程内重复调用应稳定")
        lg.close()
        # 重启后视图缩小，总数必须不变
        lg2 = AuditLog(self.wal)
        self.assertLess(lg2.count(), total, "重启后视图应只含活动段")
        self.assertEqual(lg2.total_events(), total, "重启后总数不得变")
        lg2.close()

    def test_tail_events_crosses_into_sealed_segments(self):
        """轮转后最近 N 条必须能跨到封存段，否则仪表盘"最近审计"只剩 1 行。"""
        lg = self._rotated(20, 5)
        lg.close()
        lg = AuditLog(self.wal)
        self.assertLess(lg.count(), 10, "新进程的视图应只有活动段")
        tail = lg.tail_events(6)
        self.assertEqual(len(tail), 6, "必须凑够 6 条")
        self.assertEqual(len({e.event_id for e in tail}), 6, "不得重复")
        # 20 次 append + 4 条封存段接链事件 = 24 条，尾部即最后 6 条
        total = lg.total_events()
        self.assertEqual([e.event_id for e in tail],
                         ["E%d" % i for i in range(total - 5, total + 1)])
        lg.close()

    def test_tail_events_dedupes_within_process(self):
        """同进程内轮转不清理内存视图，"封存段 + 视图"会重叠。

        实测踩过：28 条事件 tail_events(100) 返回 53 条（5 段 × 5 + 28 重复）。
        """
        lg = self._rotated(23, 5)
        got = lg.tail_events(1000)
        self.assertEqual(len(got), lg.total_events(), "不得超出总数")
        self.assertEqual(len({e.event_id for e in got}), len(got), "不得重复")
        lg.close()

    def test_scan_all_events_is_ordered_and_complete(self):
        lg = self._rotated(20, 5)
        al = lg.scan_all_events()
        ids = [e.event_id for e in al]
        self.assertEqual(len(ids), lg.total_events())
        self.assertEqual(len(set(ids)), len(ids), "不得重复")
        self.assertEqual(ids, sorted(ids, key=lambda x: int(x[1:])), "必须按 event_id 升序")
        lg.close()

    def test_web_reports_total_not_active(self):
        """Web 的 health / overview 必须用 total_events，否则界面数字会掉。"""
        with io.open(os.path.join(ROOT, "ota", "web.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('"audit_events": fw.audit.count()', src,
                         "health/overview 不能用 count()（只含活动段）")
        self.assertGreaterEqual(src.count("total_events()"), 2,
                                "health 与 overview 都应用 total_events()")

    def test_audit_page_shows_denominator(self):
        """审计页的"共 N 条"必须带全部条数作分母，否则读起来就是"全部只有 N 条"。"""
        js = _read(ROOT, "ota", "web", "app.js")
        self.assertIn("total_all", js, "前端未使用 total_all 做分母")
        self.assertIn("含封存段", js, "轮转后无法在界面上看到封存段的历史事件")


class AuditHeadSync(unittest.TestCase):
    """切换数据范围后，卡片头部的范围文字必须跟着更新。

    起因（真实点击发现）：勾了"含封存段"，表格从 1 行变 8 行，但头部仍写
    "本段 1 / 全部 8 条"。因为 loadAudit 只重渲染表格（避免整卡重建丢输入焦点），
    头部那行是上一次数据算出来的。

    这类"局部刷新漏了某块 UI"的问题，DOM 桩测不出来 —— 它需要知道哪块跟着哪块。
    所以断言写成结构性的：头部文字必须有独立的同步入口，且 loadAudit 要调它。
    """

    def test_scope_text_extracted_and_synced(self):
        js = _read(ROOT, "ota", "web", "app.js")
        self.assertIn("function auditScopeText(", js, "范围文字必须抽成函数，避免两处各算一遍")
        self.assertIn("function syncAuditHead(", js, "头部文字需要独立同步入口")
        self.assertIn('id="audit-scope-text"', js, "头部范围文字需要可定位的节点")
        body = js[js.index("async function loadAudit"):]
        body = body[:body.index("\nfunction openEvent")]
        self.assertIn("syncAuditHead()", body,
                      "loadAudit 换了数据必须同步头部，否则范围文字停在旧值")

    def test_scope_text_has_denominator(self):
        js = _read(ROOT, "ota", "web", "app.js")
        body = js[js.index("function auditScopeText("):]
        body = body[:body.index("\nfunction syncAuditHead")]
        self.assertIn("total_all", body, "必须给出「全部 M 条」作为分母")
        self.assertIn("含封存段", body, "跨段范围要说清是含封存段的")


class FrontendApiRoutes(unittest.TestCase):
    """前端调用的每个写接口，后端都必须真有路由。

    起因（v2.12.5）：界面上「删除实例」按钮在、确认框弹得出、点确定后报
    「未知 POST 接口: config/instances/delete」—— 后端那段代码写成了
    `len(parts) == 4`，而 config/instances/delete 切出来只有 3 段，条件永远
    不成立，于是落到末尾 404。功能从上线起就是坏的，而所有断言都绿：
    它们测的是别的东西。

    这类缺陷的共同形态是「有按钮 ≠ 有实现」，所以直接比对两边：
    前端 `api("...")` 的字面量路径 vs 后端可能匹配到的路由声明。
    """

    # 前端路径 -> 允许的后端形态。只做"能不能匹配上"的判断，不校验业务语义。
    @staticmethod
    def _frontend_paths(js):
        out = set()
        for m in re.finditer(r'api\(\s*"([a-zA-Z0-9_/\-]+)', js):
            path = m.group(1)
            if path.endswith("/") or "?" in path:
                continue
            out.add(path.rstrip("/"))
        return out

    @staticmethod
    def _backend_literal_paths(src):
        """后端 `path == "x"` 的完整字面量路由。"""
        return set(re.findall(r'path == "([^"]+)"', src))

    @staticmethod
    def _backend_parts_routes(src):
        """动态路由：返回 {(段数, 末段名)}。

        形如
            if len(parts) == 3 and parts[0] == "config" \
                    and parts[1] == "instances" and parts[2] == "delete":
        解析成 (3, "delete")。**段数取自 len(parts) == N**，不是数条件里有几个
        parts 判断 —— 后者在分行续行时容易数错，而错这里正是本类要抓的。
        """
        out = set()
        for m in re.finditer(r'if len\(parts\) == (\d+)([^:]*):', src, re.S):
            n = int(m.group(1))
            cond = m.group(2)
            hit = re.findall(r'parts\[(\d+)\](?:\s+in\s+\(([^)]*)\)|\s*==\s*"([^"]+)")', cond)
            for idx, grp, lit in hit:
                if lit:
                    out.add((n, lit))
                else:
                    for name in re.findall(r'"([^"]+)"', grp):
                        out.add((n, name))
        return out

    def test_every_frontend_api_path_has_backend_route(self):
        js = _read(ROOT, "ota", "web", "app.js")
        src = _read(ROOT, "ota", "web.py")
        literals = self._backend_literal_paths(src)
        dyn = self._backend_parts_routes(src)
        # 只查写接口为主，但读接口同样该对得上；少量路径由静态资源或前端拼装
        allow = {
            # 由前端拼接查询串，字面量只到 audit 前缀
            "audit", "scripts", "runs", "instances", "archives",
            # 批次导出走 GET audit/batch，前端以 "audit/batch?since=0" 形式出现
            "audit/batch",
        }
        missing = []
        for path in sorted(self._frontend_paths(js)):
            if path in allow:
                continue
            if path in literals:
                continue
            n = len([x for x in path.split("/") if x])
            last = path.split("/")[-1]
            if (n, last) in dyn or (n, path) in dyn:
                continue
            missing.append(path)
        self.assertEqual(missing, [], "前端调用了后端没有的接口: %s" % missing)

    def test_instance_delete_route_counts_three_segments(self):
        """config/instances/delete 是 3 段，判断必须是 len(parts) == 3。

        这条是定点回归：v2.12.5 之前写成 4，条件永不成立，删除一直 404。
        段数判断写错不会报错、不会告警，只会让一个功能静默失效 —— 所以
        必须有个用例专门盯着这个数字。
        """
        src = _read(ROOT, "ota", "web.py")
        dyn = self._backend_parts_routes(src)
        # 该路由必须存在
        self.assertIn(("config", "instances", "delete") and (3, "delete"), dyn,
                      "config/instances/delete 路由不存在或段数不是 3")
        # 4 段形态（REST 风格 config/instances/<id>/delete）也允许存在 ——
        # 有调用方用它。但**前端实际调的是 3 段那一种**，它必须在。
        # 这里不断言"不能有 4 段"，只保证前端那条路走得通；
        # 两条都测试由 verify/web_e2e.py 的 S12/S17 覆盖。

    def test_delete_route_also_clears_store_record(self):
        """删配置必须同时清运行库记录，否则刷新后实例还在。

        锚点说明：删除逻辑抽到了 `_delete_instance`，不能再按 `parts[2] == "delete"`
        取窗口 —— 那两个路由分支之后只剩一次方法调用，窗口里没有 delete_instance
        也没有 append_audit，断言会以「行为退化」的样子红掉。按方法体切。
        """
        src = _read(ROOT, "ota", "web.py")
        blk = _method_body(src, "    def _delete_instance(")
        self.assertIn("os.remove(", blk, "删除实例必须真的删掉配置文件")
        self.assertIn("delete_instance", blk,
                      "只删了 yaml 文件，运行库记录还在，界面刷新后实例照样显示")
        self.assertIn("append_audit", blk, "删除必须留审计")

    def test_script_set_delete_does_not_swallow_errors(self):
        """rmtree 不能 ignore_errors=True。

        实测踩到：Windows 上 rmtree 静默失败，接口返回 200「已删除」而目录
        还在，用户以为删了、下次上传还撞名。删完必须复核并如实报错。
        """
        src = _read(ROOT, "ota", "config_api.py")
        i = src.index("def delete_script_set(")
        blk = src[i:i + 2600]
        # 只看真实调用，不看注释 —— 注释里为了说明原因必然会提到 ignore_errors，
        # 直接查子串会把"解释为什么不能用"判成"用了"（本断言第一版就误报了）。
        bad = re.search(r"shutil\.rmtree\([^)]*ignore_errors\s*=\s*True", blk)
        self.assertIsNone(bad,
                          "删除脚本集不能吞掉 rmtree 的错误，会假报成功: %s"
                          % (bad.group(0) if bad else ""))
        self.assertIn("os.path.isdir(d)", blk, "删完必须复核目录确实不存在")
        self.assertIn("referenced_by", blk, "被实例引用时必须给出引用清单")

    def test_settings_readonly_table_has_fixed_layout(self):
        """设置页的部署参数表必须用 table-layout: fixed。

        起因（v2.12.6）：这张表三列靠自动布局，「怎么改」那列只有一两个字符宽，
        `ota web --config-root <目录>` 被断成四五行的同时把行高撑到 90px，
        整页看着像排版坏了 —— 而接口层一切正常，任何断言都发现不了。
        只靠截图才能看到的问题，用一条"必须挂这个 class"的静态断言兜住：
        删掉 class 就红，不用等人再截一次图。
        """
        js = _read(ROOT, "ota", "web", "app.js")
        css = _read(ROOT, "ota", "web", "style.css")
        # app.js 里这段在双引号字符串里，所以 class 名是带反斜杠转义的形态；
        # 断言只看 class 名本身，不绑定引号风格 —— 否则换个引号就误报。
        self.assertIn('set-table', js, "部署参数表没有挂 set-table")
        self.assertIn('<col class="c-key">', js, "没有列宽定义")
        self.assertIn("table.set-table { table-layout: fixed; }", css,
                      "set-table 没有固定布局，列宽会被内容挤塌")

    def test_script_set_delete_has_ui_entry(self):
        """后端有的删除能力，界面上必须有入口 —— 反向也要对齐。"""
        js = _read(ROOT, "ota", "web", "app.js")
        self.assertIn('data-action="delete-script-set"', js, "脚本集删除没有界面入口")
        self.assertIn("function deleteScriptSet(", js, "删除脚本集没有前端处理函数")

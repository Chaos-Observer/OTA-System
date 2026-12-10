# -*- coding: utf-8 -*-
"""文案与术语的唯一来源（ota/web/text.js）：覆盖度与加载顺序。

为什么需要这组测试
------------------
text.js 自己的注释里写了两次「缺一个都由 tests/test_web_text.py 报红」。写注释
承诺一件事却不存在那个文件，比不写更糟 —— 后面的人会以为覆盖到了。

这里断言的不是"文案好看"，而是三件**可判定**的事：

1. **不漏**：后端每个枚举值在 ENUM 里都有中文名。漏了界面上就冒出英文原样值
   （上一轮实测过：manual_confirm 直接出现在实例页「策略」列）。
2. **不空**：每页有 what（这页干什么）与 next/steps 之一（下一步做什么）。
   只有标题没有解释的引导条等于没有。
3. **能加载**：text.js 必须在 index.html 里先于 app.js，且后端有 /text.js 路由 ——
   少任何一条，app.js 读到的就是空对象，术语和中文名会静默退化成英文。

枚举清单从后端源码里**解析**出来，不是手写复制。手写的话，加一个枚举值时
这里也得跟着改，那就又回到"改两处"的老问题。
"""

import io
import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with io.open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _enum_keys(txt, group):
    """取 text.js 里 ENUM.<group> 的键集合。手写解析，理由同 test_web_parity。"""
    i = txt.find(group + ":")
    if i < 0:
        return None
    i = txt.index("{", i) + 1
    j = txt.index("}", i)
    keys = set()
    for part in txt[i:j].split(","):
        k = part.split(":")[0].strip().strip("'\"")
        if k:
            keys.add(k)
    return keys


def _py_enum_values(path, cls):
    """解析 models.py 里 class X(str, Enum) 的**值**（等号右边那串）。"""
    src = _read(path)
    m = re.search(r"class %s\(str, Enum\):([\s\S]*?)\n\n" % cls, src)
    if not m:
        raise AssertionError("models.py 里找不到 %s" % cls)
    return set(re.findall(r'^\s+\w+ = "(\w+)"', m.group(1), re.M))


class EnumCoverage(unittest.TestCase):
    """后端枚举 → 中文名，一个都不能漏。"""

    def setUp(self):
        self.txt = _read("ota", "web", "text.js")

    def test_task_state_covers_backend(self):
        """TaskState 的每个值都要有中文名。

        实测漏过 RUNNING：界面上任务徽标看似正常，是因为另有一张 STATUS_LABEL
        兜着；那张表已合并进 text.js，所以这条现在是唯一防线。
        """
        values = _py_enum_values(os.path.join("ota", "models.py"), "TaskState")
        self.assertGreaterEqual(len(values), 8, "解析失败: %s" % values)
        keys = _enum_keys(self.txt, "task_state")
        self.assertEqual(sorted(values - keys), [], "这些任务状态会显示英文")

    def test_run_status_covers_backend(self):
        values = _py_enum_values(os.path.join("ota", "models.py"), "RunStatus")
        keys = _enum_keys(self.txt, "run_status")
        self.assertEqual(sorted(values - keys), [], "这些切换单状态会显示英文")

    def test_rollout_mode_covers_backend(self):
        """Rollout.mode 的取值写在注释里（all / canary / staged），没有 Enum 类。

        注释形如 `# 可选增强：all / canary / staged`，所以取全角冒号之后那一段。
        """
        src = _read("ota", "models.py")
        m = re.search(r"mode: str = \"all\"\s+#\s*(.+)", src)
        self.assertIsNotNone(m, "Rollout.mode 的取值注释找不到了，解析方式需更新")
        values = set(v.strip() for v in m.group(1).split("：")[-1].split("/"))
        keys = _enum_keys(self.txt, "rollout_mode")
        self.assertEqual(sorted(values - keys), [], "这些灰度模式会显示英文")

    def test_direction_and_stage_covered(self):
        """direction 与 stage 的取值也是注释里约定的。"""
        src = _read("ota", "models.py")
        d = re.search(r"direction: str = \"upgrade\"\s+#\s*(.+)", src)
        self.assertIsNotNone(d, "Run.direction 的取值注释找不到了")
        self.assertEqual(sorted(set(v.strip() for v in d.group(1).split("：")[-1].split("/"))
                                - _enum_keys(self.txt, "direction")), [])
        s = re.search(r"stage: str = \"\"\s+#.*?：(.+)", src)
        self.assertIsNotNone(s, "DeviceTask.stage 的取值注释找不到了")
        self.assertEqual(sorted(set(v.strip() for v in s.group(1).split("/"))
                                - _enum_keys(self.txt, "stage")), [])

    def test_rollback_mode_covered(self):
        keys = _enum_keys(self.txt, "rollback_mode")
        self.assertEqual(sorted({"manual_confirm", "auto"} - keys), [],
                         "回退方式缺中文名，实例页「策略」列会出现英文")

    def test_no_enum_group_is_empty(self):
        """空分组（写了个 key 没写内容）比漏翻更难发现。"""
        for group in ("rollout_mode", "rollback_mode", "direction", "kind",
                      "task_state", "stage", "run_status", "approval_state",
                      "alert_level", "cascade_state", "status_hint"):
            keys = _enum_keys(self.txt, group)
            self.assertIsNotNone(keys, "ENUM 里缺 %s 分组" % group)
            self.assertTrue(keys, "ENUM.%s 是空的" % group)


class ViewIntroCoverage(unittest.TestCase):
    """每页都要能回答「这页干什么」「下一步做什么」。"""

    def setUp(self):
        self.txt = _read("ota", "web", "text.js")
        self.index = _read("ota", "web", "index.html")

    def test_every_view_has_intro(self):
        # 视图清单取自前端导航，不手写 —— 新增一页时这里自动要引导条
        tabs = set(re.findall(r'class="nav-item[^"]*" data-tab="(\w+)"', self.index))
        self.assertGreaterEqual(len(tabs), 10, "导航解析失败: %s" % tabs)
        for tab in sorted(tabs):
            self.assertIn(tab + ": {", self.txt,
                          "视图 %s 没有引导文案，用户进去只能自己猜" % tab)

    def test_intro_has_what_and_next_step(self):
        """只有标题没有解释的引导条等于没有。"""
        block = self.txt[self.txt.index("var VIEW_INTRO"):]
        block = block[:block.index("\n  };")]
        # 按视图切块，逐个检查
        parts = re.findall(r"\n    (\w+): \{([\s\S]*?)\n    \}", block)
        self.assertGreaterEqual(len(parts), 10, "VIEW_INTRO 解析失败，只切到 %d 段" % len(parts))
        for name, body in parts:
            self.assertIn("what:", body, "%s 没有 what（这页是干什么的）" % name)
            self.assertTrue("next:" in body or "steps:" in body,
                            "%s 没有 next/steps（下一步做什么）" % name)


class TermDictionary(unittest.TestCase):
    """术语卡：每个词要能回答「是什么 / 为什么」。"""

    def setUp(self):
        self.txt = _read("ota", "web", "text.js")

    def test_each_term_has_what_and_why(self):
        block = self.txt[self.txt.index("var TERMS"):]
        block = block[:block.index("\n  };")]
        parts = re.findall(r"\n    (\w+): \{([\s\S]*?)\n    \}", block)
        self.assertGreaterEqual(len(parts), 10, "TERMS 解析失败，只切到 %d 段" % len(parts))
        for name, body in parts:
            self.assertIn("name:", body, "术语 %s 缺 name" % name)
            self.assertIn("what:", body, "术语 %s 缺 what" % name)
            self.assertIn("why:", body, "术语 %s 缺 why —— 只说是什么，现场不知道该拿它干什么" % name)

    def test_terms_referenced_by_ui_exist(self):
        """app.js 里 term("xxx") 用到的键必须在 TERMS 里，否则角标会退回原词。"""
        js = _read("ota", "web", "app.js")
        used = set(re.findall(r'term\("(\w+)"', js))
        self.assertGreater(len(used), 5, "没抓到 term() 调用: %s" % used)
        term_keys = set(re.findall(r"\n    (\w+): \{\n      name:", self.txt))
        missing = sorted(used - term_keys)
        self.assertEqual(missing, [], "这些术语在 TERMS 里没有词条: %s" % missing)


class Loadable(unittest.TestCase):
    """text.js 必须能真的执行完 —— 不是"语法通过"，是"执行完不抛"。

    为什么单独一组
    --------------
    改这份文案表时实测踩过：把一个编辑操作做成了误删 `var MSG = {` 那一行，
    文件变成 `/* 注释 */` 后面直接跟着 `needWritable: "..."`，**语法检查照样通过**
    （它只是个带标签的语句？不，实际是报错被吞在注释里），而浏览器里
    `window.OTA_TEXT` 是 undefined —— 因为 IIFE 在最末尾赋值，中途抛
    `MSG is not defined` 就整段没跑完。

    表现是：十个视图的引导条全消失、枚举全退回英文，但**页面不白屏、控制台
    只有一行红字**，很容易被当成"样式没生效"。所以这里用真实的 node 跑一遍。
    """

    def test_evaluates_without_throw(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("环境里没有 node，跳过执行校验（静态断言仍然有效）")
        js = os.path.join(ROOT, "ota", "web", "text.js")
        # 用 global 冒充 window：text.js 是 (function(global){...})(window) 形式，
        # 不依赖 DOM，所以能在 node 里直接跑完 —— 这正是它"只放数据"的收益。
        code = (
            "global.window = global;\n"
            "try { require(%r); } catch (e) { console.log('THROW:' + e.message); process.exit(1); }\n"
            "var k = window.OTA_TEXT ? Object.keys(window.OTA_TEXT) : [];\n"
            "console.log('KEYS:' + k.join(','));\n"
            "console.log('TERMS:' + Object.keys(window.OTA_TEXT.TERMS).length);\n"
            "console.log('INTRO:' + Object.keys(window.OTA_TEXT.VIEW_INTRO).length);\n"
            % js
        )
        r = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0,
                         "text.js 执行时抛异常，界面上会整体退回英文：\n%s\n%s"
                         % (r.stdout, r.stderr))
        out = r.stdout
        for key in ("TERMS", "ENUM", "VIEW_INTRO", "MSG"):
            self.assertIn(key, out, "OTA_TEXT 缺 %s" % key)
        self.assertIn("KEYS:", out)
        terms = int(re.search(r"TERMS:(\d+)", out).group(1))
        intro = int(re.search(r"INTRO:(\d+)", out).group(1))
        self.assertGreaterEqual(terms, 10, "术语条数异常: %d" % terms)
        self.assertGreaterEqual(intro, 10, "视图引导条数异常: %d" % intro)

    def test_helpers_return_something_for_unknown_input(self):
        """未知输入不能返回 undefined —— 界面上会出现 "undefined" 三个字。"""
        node = shutil.which("node")
        if not node:
            self.skipTest("环境里没有 node")
        js = os.path.join(ROOT, "ota", "web", "text.js")
        code = (
            "global.window = global;\n"
            "require(%r);\n"
            "var T = window.OTA_TEXT;\n"
            "console.log(JSON.stringify([\n"
            "  T.enumLabel('no_such_group','x'),\n"
            "  T.enumLabel('rollout_mode','no_such_value'),\n"
            "  T.termName('no_such_term'),\n"
            "  T.statusLabel('NO_SUCH_STATE'),\n"
            "  T.enumLabel('rollout_mode', null),\n"
            "  T.simLabel('no_dot_name','描述').label\n"
            "]));\n" % js
        )
        r = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        vals = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(vals[0], "x")
        self.assertEqual(vals[1], "no_such_value", "没中文名时要回原值，便于发现漏翻译")
        self.assertEqual(vals[2], "no_such_term")
        self.assertEqual(vals[3], "NO_SUCH_STATE")
        self.assertEqual(vals[4], "", "null 不能变成字符串 'null'")
        self.assertEqual(vals[5], "描述")


class LoadingOrder(unittest.TestCase):
    """加载顺序与路由：错一条，整套文案静默失效。"""

    def test_text_js_loads_before_app_js(self):
        idx = _read("ota", "web", "index.html")
        self.assertIn('src="/text.js"', idx, "index.html 没加载 text.js")
        self.assertLess(idx.index('src="/text.js"'), idx.index('src="/app.js"'),
                        "text.js 必须在 app.js 之前加载，否则 app.js 读到空对象")

    def test_backend_serves_text_js(self):
        web = _read("ota", "web.py")
        self.assertIn('"/text.js"', web, "后端没有 /text.js 静态路由")
        # 别把 app.js 的路由指错文件 —— 这轮中途真的写错过一次
        m = re.search(r'path == "/app\.js":\s*\n\s*self\._static\("([^"]+)"\)', web)
        self.assertIsNotNone(m, "app.js 静态路由解析失败")
        self.assertEqual(m.group(1), "app.js", "app.js 路由指到了 %s" % m.group(1))

    def test_app_js_binds_to_window_ota_text(self):
        js = _read("ota", "web", "app.js")
        self.assertIn("window.OTA_TEXT", js)
        # 取不到时必须能降级，不能抛异常把整页打死
        self.assertIn("|| {}", js)


if __name__ == "__main__":
    unittest.main()

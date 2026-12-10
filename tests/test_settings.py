# -*- coding: utf-8 -*-
"""系统设置（config/settings.yaml）的读写规则。

为什么单独一个文件：设置是"改错了会让整个服务换个行为"的东西 —— 写操作门禁、
判死阈值、审计轮转全靠它。它的三类失败都必须有断言挡住：

  1. 读侧抛异常 → 一个手写错的 YAML 让服务起不来（现场没有终端，起不来等于停机）。
  2. 写进去没人读 → 「看着能改、其实改了没用」，本项目 v2.12.5 的删除按钮就是这个形态。
  3. 写入非原子 → 写一半断电留下半截文件，下一次启动读不到设置。

第 2 条用 `test_every_declared_key_is_read_somewhere` 守：`settings._KEYS` 里声明
的每个键，都必须在代码里找得到读取点。这是防止"加了个设置项忘了接线"的定点断言。
"""

import io
import os
import re
import shutil
import tempfile
import unittest

import yaml

from ota import settings as st

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _StateDir(object):
    """临时状态目录，收尾时把 sqlite / wal 句柄关掉再删。

    Windows 上 sqlite 连接没关，TemporaryDirectory 清理会抛
    `PermissionError: [WinError 32] 另一个程序正在使用此文件` —— 这是夹具的问题，
    不是产品缺陷（同一份代码在 Linux 上能正常清理）。所以显式关。
    """

    def __init__(self):
        self.path = tempfile.mkdtemp(prefix="ota-set-")
        self.state = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.state is not None:
            fw = getattr(self.state, "_fw", None)
            if fw is not None:
                for closer in (getattr(fw, "store", None), getattr(fw, "audit", None)):
                    try:
                        if closer is not None:
                            closer.close()
                    except Exception:
                        pass
        shutil.rmtree(self.path, ignore_errors=True)
        return False


def _text(path):
    """读文本。用 with 关文件 —— 裸 io.open().read() 会留下 ResourceWarning，
    跑测试时一堆警告会盖住真正的失败信息。"""
    with io.open(path, encoding="utf-8") as f:
        return f.read()


def _write(path, text):
    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def text_at(cfg_dir):
    return _text(os.path.join(cfg_dir, st.SETTINGS_FILE))


def write_at(cfg_dir, text):
    _write(os.path.join(cfg_dir, st.SETTINGS_FILE), text)


def _read(*rel):
    with io.open(os.path.join(ROOT, *rel), encoding="utf-8") as f:
        return f.read()


class LoadDefaults(unittest.TestCase):
    def test_missing_file_returns_defaults_without_complaint(self):
        """没有 settings.yaml 是正常情况，不是错误。

        现场升级只拷代码不拷配置是常态，老目录必须能照常启动。
        """
        with tempfile.TemporaryDirectory() as d:
            eff, problems = st.load_settings(d)
        self.assertEqual(problems, [])
        self.assertEqual(eff, {k: v["default"] for k, v in st._KEYS.items()})
        self.assertIs(eff["web.writable"], False, "默认必须是只读 —— 安全兜底")

    def test_partial_file_falls_back_per_key(self):
        """只写了一个键，其余用默认值，不报错。"""
        with tempfile.TemporaryDirectory() as d:
            write_at(d, "web:\n  writable: true\n")
            eff, problems = st.load_settings(d)
        self.assertTrue(eff["web.writable"])
        self.assertEqual(eff["executor.stale_after"], 0)
        self.assertEqual(problems, [])

    def test_broken_yaml_does_not_raise(self):
        """YAML 语法坏了：回落全默认 + 问题清单，绝不抛异常。"""
        with tempfile.TemporaryDirectory() as d:
            write_at(d, "web: [unclosed\n  : :\n")
            eff, problems = st.load_settings(d)
        self.assertEqual(len(problems), 1)
        self.assertIn("解析失败", problems[0])
        self.assertFalse(eff["web.writable"])

    def test_unknown_key_is_reported_not_swallowed(self):
        """未知键要报出来。

        静默忽略会让"我明明写了却没生效"再次上演 —— 那个坑本项目踩过。
        """
        with tempfile.TemporaryDirectory() as d:
            write_at(d, "web:\n  writable: true\n  magic: 1\n")
            eff, problems = st.load_settings(d)
        self.assertTrue(eff["web.writable"])
        self.assertTrue(any("magic" in p for p in problems), problems)

    def test_bad_value_falls_back_and_reports(self):
        """类型不对/超范围：该键回落默认值，并在清单里说明。"""
        with tempfile.TemporaryDirectory() as d:
            write_at(d, "executor:\n  stale_after: 999999\n")
            eff, problems = st.load_settings(d)
        self.assertEqual(eff["executor.stale_after"], 0)
        self.assertTrue(any("超出范围" in p for p in problems), problems)

    def test_yaml_string_instead_of_bool_is_rejected(self):
        """`writable: "true"` 是字符串不是布尔。

        这一条看着吹毛求疵，但 YAML 里 `true` 与 `"true"` 肉眼几乎一样，
        而它决定的是写操作门禁 —— 宁可报错让人改，也不要猜。
        """
        with tempfile.TemporaryDirectory() as d:
            write_at(d, 'web:\n  writable: "true"\n')
            eff, problems = st.load_settings(d)
        self.assertFalse(eff["web.writable"])
        self.assertTrue(any("true/false" in p for p in problems), problems)


class Save(unittest.TestCase):
    def test_save_then_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            saved = st.save_settings(d, {"web.writable": True,
                                         "executor.stale_after": 120})
            eff, problems = st.load_settings(d)
        self.assertEqual(problems, [])
        self.assertTrue(saved["web.writable"])
        self.assertEqual(eff["executor.stale_after"], 120)

    def test_save_keeps_untouched_keys(self):
        """只提交动过的项，不能把别的键清回默认值。"""
        with tempfile.TemporaryDirectory() as d:
            st.save_settings(d, {"executor.stale_after": 300})
            st.save_settings(d, {"audit.rotate_mb": 8},
                             keep=st.load_settings(d)[0])
            eff, _ = st.load_settings(d)
        self.assertEqual(eff["executor.stale_after"], 300, "未提交的键被清掉了")
        self.assertEqual(eff["audit.rotate_mb"], 8)

    def test_unknown_key_raises(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(st.SettingsError) as ctx:
                st.save_settings(d, {"web.no_such": 1})
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("web.no_such", str(ctx.exception))

    def test_out_of_range_raises_and_leaves_file_alone(self):
        """非法值不写盘 —— 不能出现"文件已经被改坏才发现不合法"。"""
        with tempfile.TemporaryDirectory() as d:
            st.save_settings(d, {"executor.stale_after": 60})
            before = text_at(d)
            with self.assertRaises(st.SettingsError):
                st.save_settings(d, {"executor.stale_after": -1})
            after = text_at(d)
        self.assertEqual(before, after)

    def test_no_temp_files_left_behind(self):
        """原子写不能把临时文件留在配置目录里 —— 现场看到一堆 .settings-xxx 会以为坏了。"""
        with tempfile.TemporaryDirectory() as d:
            st.save_settings(d, {"executor.stale_after": 30})
            names = os.listdir(d)
        self.assertEqual(names, [st.SETTINGS_FILE], names)

    def test_written_file_is_stable_yaml(self):
        """写出来的必须是能解析的 YAML，且键顺序稳定（能 git diff）。"""
        with tempfile.TemporaryDirectory() as d:
            st.save_settings(d, {"executor.stale_after": 30})
            text = text_at(d)
        doc = yaml.safe_load(text)
        self.assertEqual(doc["executor"]["stale_after"], 30)
        self.assertIn("# 允许写操作", text, "注释丢了，现场就看不懂这个文件")


class Wired(unittest.TestCase):
    """「写进文件却没人读」的定点断言。"""

    def test_every_declared_key_is_read_somewhere(self):
        """每个声明过的键，代码里都必须有读取点。

        读取点的形态是 `settings.get("段.键")`（扁平化后就是点号键）。这里直接在
        web.py / engine.py / auditor.py 里找这个字面量 —— `_KEYS[k]["applied"]`
        里写的人话说明不算数，只认真实调用。
        """
        src = "\n".join([_read("ota", "web.py"), _read("ota", "engine.py"),
                         _read("ota", "auditor.py")])
        missing = []
        for key in st._KEYS:
            if '"%s"' % key not in src:
                missing.append(key)
        self.assertEqual(missing, [], "这些设置项没人读，等于写进去不生效: %s" % missing)

    def test_defaults_file_ships_with_repo(self):
        """仓库要带一份默认 settings.yaml：现场第一眼得能看到有哪些项。

        内容必须与代码默认值一致，否则「文件里写的」与「实际生效的」分叉，
        正好是设置页上那条 drift 提示要处理的情况。
        """
        p = os.path.join(ROOT, "config", st.SETTINGS_FILE)
        self.assertTrue(os.path.isfile(p), "config/settings.yaml 缺失")
        eff, problems = st.load_settings(os.path.join(ROOT, "config"))
        self.assertEqual(problems, [], "仓库自带的 settings.yaml 有问题: %s" % problems)
        self.assertEqual(eff, {k: v["default"] for k, v in st._KEYS.items()},
                         "仓库自带的默认值与代码默认值不一致")

    def test_web_state_applies_writable_from_settings(self):
        """WebState 启动时按设置决定可写，且命令行 --writable 优先。"""
        from ota.web import WebState
        with _StateDir() as box:
            s1 = WebState(box.path, settings={"web.writable": True})
            self.assertTrue(s1.writable, "设置里开了写，state 还是只读")
            s2 = WebState(box.path, writable=True, settings={"web.writable": False})
            self.assertTrue(s2.writable, "命令行 --writable 应优先于设置文件")
            s3 = WebState(box.path, settings={"web.writable": False})
            self.assertFalse(s3.writable)

    def test_apply_settings_moves_live_objects(self):
        """apply_settings 要把值推到已经活着的 Framework 上，不是只改字典。

        这是「改了要立即生效」的实现点：现场单机、没有终端，改完还要人上机重启
        就等于没改。
        """
        from ota.web import WebState
        with _StateDir() as box:
            s = WebState(box.path, settings={"web.writable": False})
            box.state = s
            fw = s.fw()   # fw 是方法不是属性
            self.assertEqual(fw.stale_after, 0)
            s.apply_settings({"web.writable": True, "executor.stale_after": 90,
                              "audit.rotate_mb": 2, "audit.rotate_events": 500,
                              "web.operator_default": "现场A"})
            self.assertTrue(s.writable)
            self.assertEqual(fw.stale_after, 90, "判死阈值没推到 Framework")
            self.assertEqual(fw.audit.max_bytes, 2 * 1024 * 1024)
            self.assertEqual(fw.audit.max_events, 500)
            self.assertEqual(s.operator_default, "现场A")


class ReadonlyGuard(unittest.TestCase):
    """只读模式下设置接口的边界。"""

    def test_readonly_can_only_unlock_writable(self):
        from ota.web import WebState
        import ota.web as web

        with _StateDir() as box:
            os.makedirs(os.path.join(box.path, "config"), exist_ok=True)
            s = WebState(box.path, settings={"web.writable": False},
                         config_root=os.path.join(box.path, "config"))
            box.state = s
            web.OtaHandler.state = s
            h = web.OtaHandler.__new__(web.OtaHandler)
            with self.assertRaises(web.ApiError) as ctx:
                h._set_settings(s.fw(), {"values": {"executor.stale_after": 10}})
            self.assertEqual(ctx.exception.code, 403)
            # 开写但没带 unlock：仍然拒绝
            with self.assertRaises(web.ApiError) as ctx2:
                h._set_settings(s.fw(), {"values": {"web.writable": True}})
            self.assertEqual(ctx2.exception.code, 403)
            # 带 unlock 才放行
            r = h._set_settings(s.fw(), {"values": {"web.writable": True},
                                       "unlock": True, "operator": "t"})
            self.assertTrue(r["values"]["web.writable"])
            self.assertTrue(s.writable)
            # 开写之后，其余设置就能改了
            r2 = h._set_settings(s.fw(), {"values": {"executor.stale_after": 10}})
            self.assertEqual(r2["values"]["executor.stale_after"], 10)

    def test_settings_change_is_audited(self):
        """改设置必须留审计 —— 它改的是系统行为，不是普通数据。"""
        src = _read("ota", "web.py")
        i = src.index("def _set_settings(")
        blk = src[i:i + 2400]
        self.assertIn("append_audit", blk)
        self.assertIn('"settings_updated"', blk)


if __name__ == "__main__":
    unittest.main()

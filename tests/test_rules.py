# -*- coding: utf-8 -*-
"""配置加载与规则校验。"""

import os
import tempfile
import unittest

from ota.rules import (load_archive, load_instance, load_rule_template,
                       load_type_template, validate_archive, validate_instance,
                       validate_type_template, ConfigError)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = os.path.join(ROOT, "config")


class TestRules(unittest.TestCase):
    def setUp(self):
        self.rules = load_rule_template(os.path.join(CFG, "rules.schema.yaml"))
        self.tt = load_type_template(os.path.join(CFG, "types", "mcu_firmware.yaml"))
        self.inst = load_instance(os.path.join(CFG, "instances", "robot-mcu-v2.yaml"))

    def test_valid_configs(self):
        self.assertEqual(validate_type_template(self.tt, self.rules), [])
        self.assertEqual(validate_instance(self.inst, self.tt, self.rules), [])
        arc = load_archive(os.path.join(CFG, "manifests", "mcu-2.0.0.json"))
        self.assertEqual(validate_archive(arc, self.tt), [])

    def test_precheck_required(self):
        self.tt.script_entrypoints = [e for e in self.tt.script_entrypoints if e != "precheck"]
        errs = validate_type_template(self.tt, self.rules)
        self.assertTrue(any("precheck" in e for e in errs))

    def test_concurrency_zero_allowed(self):
        self.inst.strategy.concurrency = 0
        self.assertEqual(validate_instance(self.inst, self.tt, self.rules), [])

    def test_missing_file(self):
        with self.assertRaises(ConfigError):
            load_instance(os.path.join(CFG, "instances", "not_there.yaml"))


if __name__ == "__main__":
    unittest.main()

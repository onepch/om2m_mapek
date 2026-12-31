import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from report import check_batch_consistency, verify_mode_consistency


class ModeConsistencyTest(unittest.TestCase):
    def setUp(self):
        base = dict(request_timeout_s=5, recovery_policy="original",
                    qos_normal_rtt_ms=500, qos_critical_rtt_ms=1500)
        qos = dict(base, recovery_policy="rule", qos_normal_rtt_ms=2000,
                   qos_critical_rtt_ms=4000, rf_cpu_cores=8)
        self.configs = {"baseline": base, "mapek-qos": qos, "mapek-ml": qos.copy()}

    def check_reports(self):
        with TemporaryDirectory() as root:
            paths = {}
            modes = {}
            for mode, cfg in self.configs.items():
                paths[mode] = Path(root) / mode
                paths[mode].mkdir()
                (paths[mode] / "run_config.json").write_text(json.dumps(cfg))
                modes[mode] = {"config": cfg}
            single = verify_mode_consistency(paths)
            batch = check_batch_consistency([("seed10", {"per_mode": modes})])
            return single, batch

    def test_unused_baseline_defaults(self):
        single, batch = self.check_reports()
        self.assertEqual(single["warnings"], [])
        self.assertEqual(batch, [])
        self.assertIn("recovery=rule", single["summary"])
        self.assertIn("2000/4000", single["summary"])

    def test_real_mismatches(self):
        for mode, key in (("baseline", "request_timeout_s"),
                          ("mapek-ml", "qos_normal_rtt_ms"),
                          ("mapek-ml", "qos_critical_rtt_ms"),
                          ("mapek-ml", "recovery_policy")):
            with self.subTest(key=key):
                old = self.configs[mode][key]
                self.configs[mode][key] = None
                single, batch = self.check_reports()
                self.configs[mode][key] = old
                for warnings in (single["warnings"], batch):
                    self.assertTrue(any(key in w for w in warnings))

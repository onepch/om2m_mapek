import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import config as C
from controller import Controller
from diagnose import inspect_rf_decisions
from feature_adapter import RF_FEATURES
from qos_controller import QoSController
import run_experiment as runner


class QoSThresholdsTest(unittest.TestCase):
    def test_l0_detects_queue_and_demand_overload_before_high_rtt(self):
        c = QoSController(8, 16000, 2000, 4000)
        sample = dict(
            timestamp=1,
            local_rtt_ms=1900,
            mn_real_cpu_pct=200,
            mn_real_ram_mb=500,
            local_success_rate_pct=100,
            local_throughput_rps=100,
        )
        self.assertEqual(c._classify(sample, 1.35, 0.15, 190, True), (1, "qos"))
        self.assertEqual(c._classify(sample, 0.50, 0.10, C.QUEUE_ALERT + 1, True), (1, "qos"))
        self.assertEqual(c._classify(sample, 0.50, C.UP_THRESHOLD, 0, True), (2, "qos"))
        self.assertEqual(c._classify(sample, 0.35, 0.05, 0, True), (0, "qos"))

    def test_separate_rule_quota_does_not_alter_rf_capacity(self):
        c = QoSController(12, 16000, 500, 1500, rule_cores=2, rule_memory=1000)
        sample = dict(
            timestamp=1,
            local_rtt_ms=100,
            mn_real_cpu_pct=170,  # 170/12=14.2% (normal for RF), 170/2=85% (>80% for rule)
            mn_real_ram_mb=300,
            local_success_rate_pct=100,
            local_throughput_rps=30,
        )
        self.assertEqual(c._classify(sample, 0.3, 0.05, 0, True), (2, "qos"))
        self.assertEqual(c.cores, 12)
        self.assertEqual(c.memory, 16000)


class ControllerAblationAndPenaltyTest(unittest.IsolatedAsyncioTestCase):
    def test_ablation_flags(self):
        no_win = Controller("mapek", use_window=False)
        self.assertEqual(no_win.update(0.5, 0.9, 0.1, 0), 1)

        no_hyst = Controller("mapek", use_hysteresis=False)
        for i in range(C.WINDOW):
            no_hyst.update((i + 1) * 0.5, 0.9, 0.1, 0)
        self.assertEqual(no_hyst.level, 1)
        for i in range(C.WINDOW):
            # 0.65 is inside hysteresis band [0.55, 0.75) so normal mapek stays L1,
            # but without hysteresis it downgrades after MIN_DWELL.
            lvl = no_hyst.update(10.0 + i * 0.5, 0.65, 0.05, 0)
        self.assertEqual(lvl, 0)

        no_dwell = Controller("mapek", use_dwell=False)
        for i in range(C.WINDOW):
            no_dwell.update((i + 1) * 0.5, 0.9, 0.1, 0)
        for i in range(C.WINDOW):
            lvl = no_dwell.update(3.0 + i * 0.1, 0.2, 0.05, 0)
        self.assertEqual(lvl, 0)

    async def test_switch_penalty_delays_requests_after_switch(self):
        args = SimpleNamespace(
            backend="sim", mode="naive", seed=1, recovery_policy="original",
            request_timeout=1.5, probe_timeout=0.3, progress=False,
            pool_mode="shared", pool_workers=64,
            mn_pid=None, mn_ram_mb=None, rf_cpu_cores=None,
            qos_normal_rtt_ms=500, qos_critical_rtt_ms=1500,
            no_window=False, no_hysteresis=False, no_dwell=False,
            switch_penalty_ms=50.0,
        )
        schedule = [(0.55, "peak", "high")]
        with (
            patch.object(runner, "build_schedule", return_value=schedule),
            patch.object(runner, "total_duration", return_value=1.0),
            patch.object(runner.C, "SAMPLE_INTERVAL", 0.5),
            patch.object(runner.C, "UP_THRESHOLD", 0.0),
        ):
            # Force naive switch at t=0.5s, then request at t=0.55s incurs 50ms switch penalty
            reqs, _ = await runner.run(args)
        self.assertEqual(len(reqs), 1)
        self.assertGreaterEqual(reqs[0][6], 160.0)  # 80ms cloud delay + 40ms service + 50ms penalty


class DiagnoseRFSensitivityTest(unittest.TestCase):
    def test_flip_summary_score_sensitivity_and_feature_importances(self):
        class FakeInnerModel:
            feature_importances_ = [0.05] * (len(RF_FEATURES) - 1) + [0.45]

        class FakeModel:
            model = FakeInnerModel()

            def predict(self, features):
                # Flip to 0 if timestamp is small (rel_ts) or performance_score is 0.0
                if features["timestamp"] < 1000 or features["performance_score"] == 0.0:
                    return {"prediction": 0, "inference_ms": 1.0}
                return {"prediction": 2, "inference_ms": 1.0}

        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "run_config.json").write_text(
                json.dumps({"rf_cpu_cores": 8, "mn_ram_mb": 10000}),
                encoding="utf-8",
            )
            with (run_dir / "samples.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([
                    "t", "level", "timestamp", "mn_real_cpu_pct",
                    "mn_real_ram_mb", "local_rtt_ms", "local_success_rate_pct",
                    "local_throughput_rps",
                ])
                w.writerow(["29.0", "0", "1798189650.0", "160.0", "700.0", "500.0", "85.0", "20.0"])
            with (run_dir / "rf_decisions.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([
                    "t", "decision_time", "previous_level", "symptom_encoded",
                    "performance_score", "status", "reason", "rf_prediction",
                    "inference_ms", "level", "rule_class", "trigger_reason",
                    "decision_source", "window_samples", "planned_level",
                    "cloud_probe_status", "cloud_probe_ms", "mn_probe_ok",
                ])
                w.writerow([
                    "29.0", "29.03", "0", "1", "0.005266", "ok", "", "2",
                    "12.0", "2", "2", "qos", "rf", "5", "2", "ok", "3.0", "True",
                ])

            rep = inspect_rf_decisions(run_dir, model=FakeModel())
            self.assertEqual(rep["flip_summary"]["rel_ts"]["flips"], 1)
            self.assertEqual(rep["flip_summary"]["rel_ts"]["pct"], 100.0)
            self.assertEqual(rep["flip_summary"]["score0"]["flips"], 1)
            self.assertEqual(rep["flip_summary"]["score1"]["flips"], 0)
            self.assertEqual(rep["feature_importances"][0]["feature"], "performance_score")
            self.assertAlmostEqual(rep["feature_importances"][0]["importance"], 0.45)


if __name__ == "__main__":
    unittest.main()

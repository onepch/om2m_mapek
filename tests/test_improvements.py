import asyncio
import csv
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core import config as C
from core.controller import Controller
from diagnose import build_diagnostics_payload, inspect_rf_decisions, write_diagnostics_html
from core.feature_adapter import RF_FEATURES
from core.qos_controller import QoSController
import report
import run_cse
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

    def test_overload_floor_prevents_rf_downgrade_when_enabled(self):
        class LowRF:
            def predict(self, sample):
                return {"status": "ok", "rf_level": 0, "rf_prediction": 0, "inference_ms": 1.0}

        async def ok_probe():
            return {"status": "ok", "elapsed_ms": 2.0}

        async def run_case(floor):
            ctrl = QoSController(8, 16000, 500, 1500, enforce_overload_floor=floor)
            sample = dict(
                timestamp=1, local_rtt_ms=100, mn_real_cpu_pct=100,
                mn_real_ram_mb=500, local_success_rate_pct=100,
                local_throughput_rps=30,
            )
            advisor = LowRF()
            for _ in range(5):
                res = await ctrl.decide(sample, 1.2, 0.1, 20, True, advisor=advisor, cloud_probe=ok_probe)
            return ctrl.level, res["decision_source"]

        self.assertEqual(asyncio.run(run_case(False)), (0, "rf"))
        self.assertEqual(asyncio.run(run_case(True)), (1, "overload_floor"))

    def test_overload_floor_with_rule_recovery_escalates_l1_to_l2(self):
        class ZeroRF:
            def predict(self, sample):
                return {"status": "ok", "rf_level": 0, "rf_prediction": 0, "inference_ms": 1.0}

        async def ok_probe():
            return {"status": "ok", "elapsed_ms": 2.0}

        async def run_case(policy):
            ctrl = QoSController(
                8, 16000, 500, 1500,
                recovery_policy=policy, enforce_overload_floor=True,
            )
            ctrl.level = 1
            sample = dict(
                timestamp=1, local_rtt_ms=100, mn_real_cpu_pct=100,
                mn_real_ram_mb=500, local_success_rate_pct=100,
                local_throughput_rps=30,
            )
            advisor = ZeroRF()
            for _ in range(5):
                # High-priority overload (rho_high >= UP_THRESHOLD) triggers candidate=2
                res = await ctrl.decide(sample, 1.2, 0.9, 20, True, advisor=advisor, cloud_probe=ok_probe)
            return ctrl.level, res["decision_source"]

        self.assertEqual(asyncio.run(run_case("original")), (2, "overload_floor"))
        self.assertEqual(asyncio.run(run_case("rule")), (2, "overload_floor"))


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

    def test_switch_penalty_delays_requests_after_switch_deterministically(self):
        def run_sim(penalty_ms):
            args = SimpleNamespace(
                backend="sim", mode="naive", seed=1, recovery_policy="original",
                request_timeout=1.5, probe_timeout=0.3, progress=False,
                pool_mode="shared", pool_workers=64,
                mn_pid=None, mn_ram_mb=None, rf_cpu_cores=None,
                qos_normal_rtt_ms=500, qos_critical_rtt_ms=1500,
                no_window=False, no_hysteresis=False, no_dwell=False,
                switch_penalty_ms=penalty_ms, overload_floor=False,
            )
            schedule = [(0.55, "peak", "high")]
            loop = runner.VirtualClockLoop()
            asyncio.set_event_loop(loop)
            try:
                with (
                    patch.object(runner, "build_schedule", return_value=schedule),
                    patch.object(runner, "total_duration", return_value=1.0),
                    patch.object(runner.C, "SAMPLE_INTERVAL", 0.5),
                    patch.object(runner.C, "UP_THRESHOLD", 0.0),
                ):
                    reqs, _ = loop.run_until_complete(runner.run(args))
            finally:
                loop.close()
            return reqs[0][6]

        base_rtt = run_sim(0.0)
        penalized_rtt = run_sim(200.0)
        self.assertAlmostEqual(base_rtt, 120.0, places=2)
        self.assertAlmostEqual(penalized_rtt, 320.0, places=2)

    def test_run_subdir_name_and_consistency_keys(self):
        self.assertEqual(runner.run_subdir_name("sim", 1), "sim_seed1")
        self.assertEqual(
            runner.run_subdir_name("om2m", 1, overload_floor=True),
            "om2m_seed1_floor",
        )
        self.assertEqual(
            runner.run_subdir_name("sim", 2, no_window=True, switch_penalty_ms=200.0),
            "sim_seed2_nowin_sp200ms",
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode, sp in (("baseline", 0.0), ("mapek", 200.0)):
                mdir = root / mode
                mdir.mkdir()
                (mdir / "requests.csv").write_text("t,phase,priority,route,level,status,rtt_ms\n", encoding="utf-8")
                (mdir / "run_config.json").write_text(
                    json.dumps({"seed": 1, "backend": "sim", "switch_penalty_ms": sp, "use_window": True}),
                    encoding="utf-8",
                )
            chk = report.verify_mode_consistency({"baseline": root / "baseline", "mapek": root / "mapek"})
            self.assertFalse(chk["ok"])
            self.assertTrue(any("switch_penalty_ms" in w for w in chk["warnings"]))


class DiagnoseRFSensitivityTest(unittest.TestCase):
    def test_flip_summary_uses_model_predict_baseline_and_tracks_mismatch(self):
        class FakeTree:
            node_count = 3
            feature = [RF_FEATURES.index("timestamp"), RF_FEATURES.index("ram"), RF_FEATURES.index("throughput")]
            threshold = [1723921152.0, 83.6, 1.2]

        class FakeEstimator:
            tree_ = FakeTree()

        class FakeInnerModel:
            feature_importances_ = [0.05] * (len(RF_FEATURES) - 1) + [0.45]
            estimators_ = [FakeEstimator()]

        class FakeModel:
            model = FakeInnerModel()

            def predict(self, features):
                # Reconstructed baseline returns 1, rel_ts flips to 0, score0 flips to 0
                if features["timestamp"] < 1000 or features["performance_score"] == 0.0:
                    return {"prediction": 0, "inference_ms": 1.0}
                return {"prediction": 1, "inference_ms": 1.0}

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
                # Recorded rf_prediction is 2, while FakeModel reconstructed prediction is 1
                w.writerow([
                    "29.0", "29.03", "0", "1", "0.005266", "ok", "", "2",
                    "12.0", "2", "2", "qos", "rf", "5", "2", "ok", "3.0", "True",
                ])

            rep = inspect_rf_decisions(run_dir, model=FakeModel())
            self.assertEqual(rep["recorded_mismatch"], {"mismatches": 1, "compared": 1})
            self.assertEqual(rep["flip_summary"]["rel_ts"]["flips"], 1)
            self.assertEqual(rep["flip_summary"]["score0"]["flips"], 1)
            # score1 matches reconstructed baseline (1), NOT recorded (2) -> 0 flips
            self.assertEqual(rep["flip_summary"]["score1"]["flips"], 0)
            self.assertEqual(rep["feature_importances"][0]["feature"], "performance_score")
            self.assertAlmostEqual(rep["feature_importances"][0]["importance"], 0.45)
            self.assertEqual(rep["ood_summary"]["timestamp"]["above_max"], 1)
            self.assertEqual(rep["ood_summary"]["ram"]["below_min"], 1)
            self.assertEqual(rep["ood_summary"]["throughput"]["above_max"], 1)
            ts_bound = next(b for b in rep["tree_feature_bounds"] if b["feature"] == "timestamp")
            self.assertIn("2024-08-17", ts_bound["utc_span"])

            payload, _, _ = build_diagnostics_payload(run_dir, label="mapek-ml", model=FakeModel())
            self.assertTrue(any("模型分佈外特徵 (OOD)" in v for v in payload["rf_verdicts"]))
            html_path = write_diagnostics_html([payload], run_dir / "diagnostics.html")
            html_text = html_path.read_text(encoding="utf-8")
            self.assertIn("RF 模型樹切分範圍 vs 實測輸入", html_text)
            self.assertIn("oodTable", html_text)

    def test_run_cse_ml_guardrails_enables_floor_and_rule_recovery(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            seen = []

            def fake_run_mode(args, mode, out, dirs, seed=None, log_prefix=None, subdir=None):
                seen.append((mode, args.overload_floor, args.recovery_policy, subdir))
                mdir = out / (subdir or f"om2m_seed{seed}") / mode
                mdir.mkdir(parents=True, exist_ok=True)
                (mdir / "run_config.json").write_text("{}", encoding="utf-8")

            with (
                patch.object(run_cse, "ROOT", tmp_path),
                patch.object(run_cse, "check_installation", return_value={}),
                patch.object(run_cse, "check_ports"),
                patch.object(run_cse, "model_matches", return_value=True),
                patch.object(run_cse, "run_mode", side_effect=fake_run_mode),
                patch.object(run_cse, "postprocess"),
                patch.object(
                    sys, "argv",
                    ["run_cse.py", "trio", "--seed", "1", "--trust-model", "--ml-guardrails"],
                ),
            ):
                (tmp_path / "run_experiment.py").write_text("", encoding="utf-8")
                run_cse.main()

            self.assertEqual(
                seen,
                [
                    ("baseline", True, "rule", "om2m_seed1_floor"),
                    ("mapek-qos", True, "rule", "om2m_seed1_floor"),
                    ("mapek-ml", True, "rule", "om2m_seed1_floor"),
                ],
            )


if __name__ == "__main__":
    unittest.main()

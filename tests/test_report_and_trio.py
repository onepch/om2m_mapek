import csv
import io
import json
import math
import sys
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.backends import OM2MClient
import dashboard
import report
import run_cse


def _write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


REQ_HDR = ["t", "phase", "priority", "route", "level", "status", "rtt_ms"]
SMP_HDR = ["t", "level", "local_cpu_pct", "cloud_cpu_pct", "mn_real_cpu_pct"]
DEC_HDR = [
    "t", "decision_time", "previous_level", "symptom_encoded", "performance_score",
    "status", "reason", "rf_prediction", "inference_ms", "level", "rule_class",
    "trigger_reason", "decision_source", "window_samples", "planned_level",
    "cloud_probe_status", "cloud_probe_ms", "mn_probe_ok", "decision_ms",
]


class ReportMetricsTest(unittest.TestCase):
    def test_shared_metrics_preserve_empty_defaults(self):
        self.assertEqual(report.mean([]), 0.0)
        self.assertTrue(math.isnan(report.p95([])))
        self.assertIsNone(report.mean([], empty=None))
        self.assertIsNone(report.p95([], empty=None))
        values = [30.0, 0.0, 10.0, 20.0]
        self.assertEqual(report.mean(values, empty=None), 15.0)
        self.assertEqual(report.p95(values, empty=None), 20.0)

    def test_csv_read_missing_file_is_opt_in(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.csv"
            with self.assertRaises(FileNotFoundError):
                report.read(path)
            self.assertEqual(report.read(path, missing_ok=True), [])
            _write_csv(path, ["value"], [[0], [10]])
            self.assertEqual(report.read(path, missing_ok=True), [
                {"value": "0"}, {"value": "10"},
            ])

    def test_p95_reduction_and_zero_ok_na(self):
        data = {
            "baseline": (
                [
                    {"phase": "peak", "status": "ok", "rtt_ms": "1000"},
                    {"phase": "peak", "status": "ok", "rtt_ms": "1000"},
                ],
                [],
            ),
            "mapek-qos": (
                [
                    {"phase": "peak", "status": "ok", "rtt_ms": "500"},
                    {"phase": "peak", "status": "timeout", "rtt_ms": "5000"},
                ],
                [],
            ),
            "mapek-ml": (
                [
                    {"phase": "peak", "status": "timeout", "rtt_ms": "5000"},
                ],
                [],
            ),
        }
        res = report.measure_p95_reduction(data, burst_phases=("peak",))["peak"]
        self.assertEqual(res["modes"]["mapek-qos"]["ok"], 1)
        self.assertAlmostEqual(res["modes"]["mapek-qos"]["reduction_pct"], 50.0)
        self.assertTrue(res["modes"]["mapek-qos"]["meets_30pct"])
        self.assertEqual(res["modes"]["mapek-ml"]["ok"], 0)
        self.assertTrue(math.isnan(res["modes"]["mapek-ml"]["p95_ms"]))
        self.assertTrue(math.isnan(res["modes"]["mapek-ml"]["reduction_pct"]))

    def test_offload_reaction_all_states(self):
        decisions_ok = [
            {"t": "19.5", "decision_time": "19.501", "previous_level": "0", "level": "0",
             "rule_class": "0", "trigger_reason": "qos"},
            {"t": "21.0", "decision_time": "21.001", "previous_level": "0", "level": "0",
             "rule_class": "1", "trigger_reason": "qos"},
            {"t": "21.5", "decision_time": "21.501", "previous_level": "0", "level": "0",
             "rule_class": "1", "trigger_reason": "qos"},
            {"t": "22.0", "decision_time": "22.005", "previous_level": "0", "level": "1",
             "rule_class": "1", "trigger_reason": "qos"},
        ]
        reqs_ok = [
            {"t": "21.8", "route": "local", "level": "0"},
            {"t": "22.1", "route": "local", "level": "1"},
            {"t": "22.4", "route": "cloud", "level": "1"},
        ]
        rec = report.measure_offload_reaction(
            "mapek-qos", reqs_ok, [], decisions_ok, "peak", 20.0, 40.0
        )
        self.assertEqual(rec["status"], "ok")
        self.assertAlmostEqual(rec["req_reaction_s"], 2.4)
        self.assertAlmostEqual(rec["obs_to_decision_s"], 1.005)

        rec_no_req = report.measure_offload_reaction(
            "mapek-qos", [{"t": "21.8", "route": "local", "level": "0"}],
            [], decisions_ok, "peak", 20.0, 40.0
        )
        self.assertEqual(rec_no_req["status"], "no_request_after_switch")

        rec_already = report.measure_offload_reaction(
            "mapek-qos", reqs_ok, [], decisions_ok, "peak", 23.0, 40.0
        )
        self.assertEqual(rec_already["status"], "already_offloading")

        rec_not_trig = report.measure_offload_reaction(
            "mapek-qos", reqs_ok, [], decisions_ok[:1], "peak", 20.0, 40.0
        )
        self.assertEqual(rec_not_trig["status"], "not_triggered")

    def test_recovery_partial_and_unrecovered(self):
        # Success rate recovers quickly, but L0 only holds for 4s before end -> L0 未恢復
        reqs = [
            {"t": str(75.2 + i * 0.2), "status": "ok"}
            for i in range(60)
        ]
        samples = (
            [{"t": str(75.0 + i * 0.5), "level": "1"} for i in range(42)]
            + [{"t": str(96.0 + i * 0.5), "level": "0"} for i in range(9)]  # 96.0..100.0 = 4.0s
        )
        rec = report.measure_recovery("mapek-ml", reqs, samples, [], 75.0, 100.0)
        self.assertTrue(rec["sr_recovered"])
        self.assertAlmostEqual(rec["sr_recovery_s"], 5.0)
        self.assertFalse(rec["l0_recovered"])

        # L0 starting at 95.0 through 100.0 = 5.0s -> recovered at 20.0s
        samples_ok = (
            [{"t": str(75.0 + i * 0.5), "level": "1"} for i in range(40)]
            + [{"t": str(95.0 + i * 0.5), "level": "0"} for i in range(11)]  # 95.0..100.0 = 5.0s
        )
        rec_ok = report.measure_recovery("mapek-qos", reqs, samples_ok, [], 75.0, 100.0)
        self.assertTrue(rec_ok["l0_recovered"])
        self.assertAlmostEqual(rec_ok["l0_recovery_s"], 20.0)

    def test_control_cost_with_untriggered_rf(self):
        decisions = [
            {"t": "0.5", "decision_time": "0.502", "status": "not_triggered",
             "rf_prediction": "", "inference_ms": "", "decision_source": "hold",
             "decision_ms": "1.2"},
            {"t": "1.0", "decision_time": "1.003", "status": "skipped",
             "rf_prediction": "", "inference_ms": "", "decision_source": "rule_fallback",
             "decision_ms": "2.4"},
        ]
        samples = [{"level": "0"}, {"level": "1"}]
        reqs = [{"route": "local"}, {"route": "cloud"}]
        cost = report.measure_control_cost("mapek-ml", reqs, samples, decisions)
        self.assertEqual(cost["switches"], 1)
        self.assertAlmostEqual(cost["offload_pct"], 50.0)
        self.assertFalse(cost["decision_estimated"])
        self.assertAlmostEqual(cost["decision_avg_ms"], 1.8)
        self.assertEqual(cost["rf_inferences"], 0)
        self.assertEqual(cost["rf_adopted"], 0)
        self.assertEqual(cost["rf_skipped"], 1)
        self.assertTrue(math.isnan(cost["rf_p95_ms"]))

    def test_batch_summary_and_consistency_check(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for seed, workers in ((1, 64), (2, 32)):
                for mode in ("baseline", "mapek-qos", "mapek-ml"):
                    mdir = root / f"om2m_seed{seed}" / mode
                    _write_csv(
                        mdir / "requests.csv",
                        REQ_HDR,
                        [
                            ["1.0", "warmup", "low", "local", "0", "ok", "50"],
                            ["25.0", "peak", "low", "local" if mode == "baseline" else "cloud",
                             "0" if mode == "baseline" else "1", "ok",
                             "1000" if mode == "baseline" else "400"],
                            ["76.0", "recovery", "low", "local", "0", "ok", "60"],
                        ],
                    )
                    _write_csv(
                        mdir / "samples.csv",
                        SMP_HDR,
                        [["25.0", "0" if mode == "baseline" else "1", "50", "10", "100"],
                         ["75.0", "0", "20", "0", "50"],
                         ["80.0", "0", "20", "0", "50"]],
                    )
                    (mdir / "run_config.json").write_text(
                        json.dumps({"pool_mode": "shared", "pool_workers": workers,
                                    "request_timeout_s": 5.0, "probe_timeout_s": 0.3,
                                    "recovery_policy": "original", "rf_cpu_cores": 8,
                                    "mn_ram_mb": 8192}),
                        encoding="utf-8",
                    )

            out = io.StringIO()
            with redirect_stdout(out):
                res = report.summarize_batch(root)
            self.assertEqual(len(res), 2)
            text = out.getvalue()
            self.assertIn("設定不一致 [pool_workers]", text)
            self.assertIn("跨 seed 統計摘要", text)
            self.assertTrue((root / "batch_summary.csv").is_file())


class RunCseTrioBatchTest(unittest.TestCase):
    def test_ordered_modes_rotates_by_seed(self):
        self.assertEqual(run_cse.ordered_modes("trio", 1), ("baseline", "mapek-qos", "mapek-ml"))
        self.assertEqual(run_cse.ordered_modes("trio", 2), ("mapek-qos", "mapek-ml", "baseline"))
        self.assertEqual(run_cse.ordered_modes("trio", 3), ("mapek-ml", "baseline", "mapek-qos"))
        self.assertEqual(run_cse.ordered_modes("trio", 4), ("baseline", "mapek-qos", "mapek-ml"))
        self.assertEqual(run_cse.ordered_modes("trio", 2, "fixed"), ("baseline", "mapek-qos", "mapek-ml"))
        self.assertEqual(run_cse.ordered_modes("pair", 2), ("mapek-qos", "mapek-ml"))

    def test_main_trio_multi_seed_passes_consistent_flags_and_rotates(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            calls = []

            def fake_run_mode(args, mode, out, dirs, seed=None, log_prefix=None, subdir=None):
                calls.append((seed, mode, args.recovery_policy, args.request_timeout, args.probe_timeout, log_prefix, subdir))
                mdir = out / (subdir or f"om2m_seed{seed}") / mode
                mdir.mkdir(parents=True, exist_ok=True)
                (mdir / "run_config.json").write_text("{}", encoding="utf-8")

            with (
                patch.object(run_cse, "ROOT", tmp_path),
                patch.object(run_cse, "check_installation", return_value={}),
                patch.object(run_cse, "check_ports"),
                patch.object(run_cse, "model_matches", return_value=True),
                patch.object(run_cse, "run_mode", side_effect=fake_run_mode),
                patch.object(run_cse, "postprocess") as post_mock,
                patch.object(run_cse, "postprocess_batch") as batch_mock,
                patch.object(
                    sys, "argv",
                    ["run_cse.py", "trio", "--seeds", "1", "2", "3",
                     "--trust-model", "--cores", "8", "--ram-mb", "8192",
                     "--recovery-policy", "rule", "--request-timeout", "5", "--probe-timeout", "0.3"],
                ),
            ):
                (tmp_path / "run_experiment.py").write_text("", encoding="utf-8")
                run_cse.main()

            self.assertEqual(
                [(s, m) for s, m, *_ in calls],
                [
                    (1, "baseline"), (1, "mapek-qos"), (1, "mapek-ml"),
                    (2, "mapek-qos"), (2, "mapek-ml"), (2, "baseline"),
                    (3, "mapek-ml"), (3, "baseline"), (3, "mapek-qos"),
                ],
            )
            self.assertTrue(all(c[2] == "rule" and c[3] == 5.0 and c[4] == 0.3 for c in calls))
            self.assertEqual(post_mock.call_count, 3)
            self.assertEqual(batch_mock.call_count, 1)
            batch_dir = batch_mock.call_args.args[0]
            self.assertTrue((batch_dir / "batch_meta.json").is_file())
            meta1 = json.loads((batch_dir / "om2m_seed1" / "experiment_meta.json").read_text(encoding="utf-8"))
            meta2 = json.loads((batch_dir / "om2m_seed2" / "experiment_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta1["execution_order"], ["baseline", "mapek-qos", "mapek-ml"])
            self.assertEqual(meta2["execution_order"], ["mapek-qos", "mapek-ml", "baseline"])


class DashboardAndEvidenceTest(unittest.TestCase):
    def test_timestamp_alignment_dashboard_counts_missing_and_consistency(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            qos = root / "mapek-qos"
            ml = root / "mapek-ml"
            # Sample timestamps deliberately uneven (0.5, 1.2)
            _write_csv(
                qos / "samples.csv",
                SMP_HDR + ["local_queue"],
                [
                    ["0.5", "0", "30", "0", "100", "0"],
                    ["1.2", "1", "50", "20", "120", "3"],
                ],
            )
            _write_csv(
                qos / "requests.csv",
                REQ_HDR,
                [
                    ["0.3", "warmup", "low", "local", "0", "ok", "40"],
                    ["0.8", "warmup", "low", "local", "1", "timeout", "5000"],
                    ["1.0", "warmup", "low", "cloud", "1", "error", "100"],
                ],
            )
            (qos / "run_config.json").write_text(
                json.dumps({"seed": 1, "backend": "om2m", "pool_mode": "shared",
                            "pool_workers": 64, "request_timeout_s": 5.0,
                            "recovery_policy": "original"}),
                encoding="utf-8",
            )
            _write_csv(
                ml / "samples.csv",
                SMP_HDR + ["local_queue"],
                [["0.5", "0", "30", "0", "100", "0"]],
            )
            _write_csv(
                ml / "requests.csv",
                REQ_HDR,
                [["0.3", "warmup", "low", "local", "0", "ok", "40"]],
            )
            (ml / "run_config.json").write_text(
                json.dumps({"seed": 1, "backend": "om2m", "pool_mode": "shared",
                            "pool_workers": 64, "request_timeout_s": 5.0,
                            "recovery_policy": "rule"}),
                encoding="utf-8",
            )

            rows = dashboard.load(qos)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["nl"], 1)
            self.assertEqual(rows[0]["fl"], 0)
            self.assertEqual(rows[0]["p95"], 40.0)
            # Second bucket (0.5, 1.2] has 1 local fail + 1 cloud fail, 0 ok -> p95 None
            self.assertEqual(rows[1]["fl"], 1)
            self.assertEqual(rows[1]["fc"], 1)
            self.assertIsNone(rows[1]["p95"])
            self.assertEqual(rows[1]["rc"], 120.0)
            json.dumps(rows, allow_nan=False)

            out_html = root / "dashboard.html"
            with patch.object(sys, "argv", ["dashboard.py", str(root), "-o", str(out_html)]):
                dashboard.main()
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn("模擬 CPU", html_text)
            self.assertIn("本地 vs 雲端 實際失敗筆數", html_text)
            self.assertIn("設定混用 [recovery_policy]", html_text)

    def test_om2m_client_snapshot_evidence_parses_tree_and_latest_cin(self):
        client = OM2MClient("http://127.0.0.1:8282", "mn-cse", "mn-name", 5.0)
        responses = {
            "http://127.0.0.1:8282/~/mn-cse/mn-name?rcn=5": (
                200,
                '<m2m:cb xmlns:m2m="http://www.onem2m.org/xml/protocols">'
                '<ch typ="2">/mn-cse/mn-name/LOADTEST</ch></m2m:cb>',
            ),
            "http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST?rcn=5": (
                200,
                '<m2m:ae xmlns:m2m="http://www.onem2m.org/xml/protocols"/>',
            ),
            "http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST/low?rcn=1": (
                200,
                '<m2m:cnt xmlns:m2m="http://www.onem2m.org/xml/protocols">'
                '<ri>/mn-cse/cnt-low</ri><cni>42</cni><mni>1000</mni></m2m:cnt>',
            ),
            "http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST/low/la": (
                200,
                '<m2m:cin xmlns:m2m="http://www.onem2m.org/xml/protocols">'
                '<ri>/mn-cse/cin-42</ri><ct>20261230T105500</ct><con>23.5</con></m2m:cin>',
            ),
            "http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST/high?rcn=1": (
                200,
                '<m2m:cnt xmlns:m2m="http://www.onem2m.org/xml/protocols">'
                '<ri>/mn-cse/cnt-high</ri><cni>0</cni><mni>1000</mni></m2m:cnt>',
            ),
            "http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST/high/la": (404, "not found"),
        }
        with patch.object(client, "_get_xml", side_effect=lambda url: responses[url]):
            ev = client.snapshot_evidence()

        self.assertEqual(ev["cse_http_status"], 200)
        self.assertEqual(ev["cse_children"][0]["uri"], "/mn-cse/mn-name/LOADTEST")
        self.assertEqual(ev["containers"]["low"]["cni"], "42")
        self.assertEqual(ev["containers"]["low"]["latest_cin"]["con"], "23.5")
        self.assertEqual(ev["containers"]["high"]["latest_cin"]["http_status"], 404)


if __name__ == "__main__":
    unittest.main()

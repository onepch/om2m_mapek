import argparse
import csv
import io
import json
import math
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from core.experiment_options import parse_args
from report import print_table, summarize
from reporting.results import save_results
from run_experiment import deadline_status, positive_seconds


class ExperimentOptionsTest(unittest.TestCase):
    def test_deadline_uses_unrounded_elapsed_time(self):
        self.assertEqual(deadline_status("ok", 5.0, 5.0), "ok")
        self.assertEqual(deadline_status("ok", 5.000001, 5.0), "timeout")
        self.assertEqual(deadline_status("error", 5.04, 5.0), "timeout")
        for status in ("timeout", "error", "rejected"):
            self.assertEqual(deadline_status(status, 0.1, 5.0), status)

    def test_positive_seconds(self):
        self.assertEqual(positive_seconds("5"), 5)
        self.assertEqual(positive_seconds("0.3"), 0.3)
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value):
                with self.assertRaises(argparse.ArgumentTypeError):
                    positive_seconds(value)

    def test_no_successful_rtt_is_not_zero(self):
        row = {"status": "timeout", "rtt_ms": "5000",
               "priority": "low", "route": "local", "phase": "warmup"}
        rate, average, tail = summarize([row])
        self.assertEqual(rate, 0)
        self.assertTrue(math.isnan(average))
        self.assertTrue(math.isnan(tail))
        output = io.StringIO()
        with redirect_stdout(output):
            print_table({"baseline": ([row], [])})
        self.assertIn("N/A", output.getvalue())

    def test_cli_accepts_zero_rf_inputs_and_cpu_alias(self):
        args = parse_args([
            "--mode", "mapek-ml", "--backend", "om2m", "--probe",
            "--mn-pid", "123", "--mn-ram-mb", "10000",
            "--qos-cpu-cores", "8", "--rf-model", "model.joblib",
            "--rf-symptom", "0", "--rf-score", "0",
            "--request-timeout", "5",
        ])
        self.assertEqual(args.rf_cpu_cores, 8)
        self.assertEqual(args.rf_symptom, 0)
        self.assertEqual(args.rf_score, 0.0)

    def test_cli_rejects_incompatible_modes_before_execution(self):
        cases = [
            (["--mode", "baseline", "--probe"], "--probe requires --backend om2m"),
            (["--mode", "baseline", "--pool-mode", "split", "--pool-workers", "1"],
             "--pool-mode split requires at least 2 --pool-workers"),
            (["--mode", "mapek-qos"], "QoS control requires OM2M and --probe"),
            (["--mode", "baseline", "--rf-score", "0"],
             "RF model, symptom and score require --mode mapek-ml"),
        ]
        for argv, message in cases:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    parse_args(argv)
                self.assertEqual(result.exception.code, 2)
                self.assertIn(message, err.getvalue())


class ExperimentOutputTest(unittest.TestCase):
    def test_save_results_sim_sorts_requests_and_retains_config(self):
        with TemporaryDirectory() as tmp:
            args = parse_args([
                "--mode", "mapek", "--seed", "2", "--out", tmp,
                "--no-window", "--tag", "trial",
            ])
            requests = [
                [2.0, "peak", "high", "cloud", 2, "ok", 120.0,
                 "ok", "", "", "", "ok"],
                [1.0, "peak", "low", "local", 0, "ok", 40.0,
                 "ok", "", "", "", "ok"],
            ]
            folder = save_results(args, requests, [], None, None, None, [], None)
            self.assertEqual(folder, Path(tmp) / "sim_seed2_nowin_trial/mapek")
            self.assertEqual({p.name for p in folder.iterdir()},
                             {"requests.csv", "samples.csv", "run_config.json"})
            with (folder / "requests.csv").open(newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual([r["t"] for r in rows], ["1.0", "2.0"])
            config = json.loads((folder / "run_config.json").read_text())
            self.assertFalse(config["use_window"])
            self.assertIsNone(config["mni"])
            self.assertIsNone(config["local_pool_workers"])

    def test_save_results_selects_optional_outputs_by_mode(self):
        with TemporaryDirectory() as tmp:
            for mode in ("baseline", "mapek-qos", "mapek-ml"):
                with self.subTest(mode=mode):
                    argv = [
                        "--mode", mode, "--backend", "om2m", "--probe",
                        "--mn-pid", "123", "--mn-ram-mb", "10000",
                        "--rf-cpu-cores", "8", "--out", tmp,
                        "--request-timeout", "5",
                        "--pool-mode", "split", "--pool-workers", "5",
                    ]
                    advisor = shadow = None
                    expected = {"requests.csv", "samples.csv", "run_config.json",
                                "probes.csv", "om2m_evidence.json"}
                    if mode == "mapek-ml":
                        argv += ["--rf-model", "model.joblib",
                                 "--rf-symptom", "1", "--rf-score", "0.005266"]
                        advisor = object()
                        expected.add("rf_decisions.csv")
                    elif mode == "mapek-qos":
                        expected.add("control_decisions.csv")
                    else:
                        argv += ["--shadow-model", "model.joblib",
                                 "--shadow-cpu-cores", "8", "--shadow-score", "0.005266"]
                        shadow = SimpleNamespace(rows=[{"t": 0.5, "status": "ok"}])
                        expected.add("shadow.csv")
                    args = parse_args(argv)
                    requests = [
                        [0.5, "warmup", "low", "local", 0, "ok", 50.0,
                         "ok", 0.0, 1.0, 201, "ok"],
                        [0.5, "warmup", "high", "cloud", 2, "ok", 130.0,
                         "ok", 0.0, 1.0, 201, "ok"],
                    ]
                    folder = save_results(
                        args, requests, [], [], shadow, advisor, [],
                        {"local": {"cse_name": "mn-name"}},
                    )
                    self.assertEqual({p.name for p in folder.iterdir()}, expected)
                    config = json.loads((folder / "run_config.json").read_text())
                    self.assertEqual(config["local_pool_workers"], 2)
                    self.assertEqual(config["cloud_pool_workers"], 3)
                    evidence = json.loads((folder / "om2m_evidence.json").read_text())
                    self.assertEqual(evidence["http_201_counts"], {"local": 1, "cloud": 1})

"""Verify HTTP timing/queue diagnostics, pool splitting, and diagnose.py."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import patch

from core.backends import OM2MClient
from diagnose import (
    _discover_run_dirs,
    build_diagnostics_payload,
    inspect_rf_decisions,
    summarize_http,
    write_diagnostics_html,
)
import run_cse
import run_experiment as runner


class HttpDiagnosticsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.executor = ThreadPoolExecutor(max_workers=2)
        self.client = OM2MClient(
            "http://127.0.0.1:8282",
            "mn-cse",
            "mn-name",
            1.5,
            executor=self.executor,
        )

    def tearDown(self):
        self.executor.shutdown(wait=True)

    @patch("core.backends.urllib.request.urlopen")
    async def test_write_detail_records_timing_and_status(self, urlopen):
        response = urlopen.return_value.__enter__.return_value
        response.status = 201
        trace = {}
        result = await self.client.write_detail("low", "23.5", trace=trace)
        self.assertTrue(result["ok"])
        self.assertEqual(result["http_status"], 201)
        self.assertEqual(result["reason"], "ok")
        self.assertGreaterEqual(result["queue_ms"], 0.0)
        self.assertGreaterEqual(result["http_ms"], 0.0)
        self.assertEqual(trace["http_status"], 201)

    @patch("core.backends.urllib.request.urlopen")
    async def test_write_detail_classifies_http_and_timeout_errors(self, urlopen):
        http_err = urllib.error.HTTPError(
            self.client.root, 500, "Internal Error", {}, None
        )
        urlopen.side_effect = http_err
        res_http = await self.client.write_detail("low", "23.5")
        http_err.close()
        self.assertFalse(res_http["ok"])
        self.assertEqual(res_http["http_status"], 500)
        self.assertEqual(res_http["reason"], "http_500")

        urlopen.side_effect = TimeoutError()
        res_to = await self.client.write_detail("low", "23.5")
        self.assertFalse(res_to["ok"])
        self.assertEqual(res_to["http_status"], 0)
        self.assertEqual(res_to["reason"], "socket_timeout")

    def test_pool_allocation_preserves_total_workers(self):
        self.assertEqual(runner._pool_allocation("shared", 64), (64, 64))
        self.assertEqual(runner._pool_allocation("split", 64), (32, 32))
        self.assertEqual(runner._pool_allocation("split", 5), (2, 3))

    def test_extract_http_trace_distinguishes_pool_queue_and_http_deadline(self):
        q_ms, h_ms, code, reason = runner._extract_http_trace(
            {"submitted_at": 10.0}, "timeout", "timeout", 15.0
        )
        self.assertEqual((q_ms, h_ms, code, reason), (5000.0, 0.0, "", "pool_queue_timeout"))

        q_ms, h_ms, code, reason = runner._extract_http_trace(
            {"submitted_at": 10.0, "started_at": 12.0, "queue_ms": 2000.0},
            "timeout", "timeout", 15.0
        )
        self.assertEqual((q_ms, h_ms, code, reason), (2000.0, 3000.0, "", "http_deadline_timeout"))

        q_ms, h_ms, code, reason = runner._extract_http_trace(
            {"submitted_at": 10.0, "started_at": 11.0, "queue_ms": 1000.0,
             "http_ms": 4050.0, "http_status": 201, "reason": "ok"},
            "ok", "timeout", 15.05
        )
        self.assertEqual((q_ms, h_ms, code, reason), (1000.0, 4050.0, 201, "http_deadline_timeout"))

    async def test_runner_split_pool_creates_separate_executors(self):
        created_clients = []

        class RecordingCSE:
            def __init__(self, *args):
                created_clients.append(self)

            def setup(self):
                pass

            async def write_detail(self, priority, value, trace=None):
                return {"ok": True, "http_status": 201, "queue_ms": 0.1,
                        "http_ms": 1.0, "reason": "ok"}

        args = SimpleNamespace(
            backend="om2m", mode="baseline", seed=1, recovery_policy="original",
            request_timeout=5.0, probe_timeout=0.3, progress=False,
            pool_mode="split", pool_workers=10,
            mn_url="http://mn", mn_id="mn", mn_name="mn-name",
            in_url="http://in", in_id="in", in_name="in-name",
            mn_pid=None, mn_ram_mb=None, rf_cpu_cores=None,
            qos_normal_rtt_ms=2000, qos_critical_rtt_ms=4000,
        )
        with (
            patch.object(runner, "OM2MClient", RecordingCSE),
            patch.object(runner, "build_schedule", return_value=[(0.0, "warmup", "low")]),
            patch.object(runner, "total_duration", return_value=0.05),
            patch.object(runner.C, "SAMPLE_INTERVAL", 0.02),
            patch.object(runner.C, "SERVICE_TIME", 0.001),
        ):
            requests, _ = await runner.run(args)

        self.assertEqual(len(created_clients), 2)
        self.assertIsNot(created_clients[0].executor, created_clients[1].executor)
        self.assertEqual(created_clients[0].executor._max_workers, 5)
        self.assertEqual(created_clients[1].executor._max_workers, 5)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][-1], "ok")

    def test_diagnose_summarizes_http_and_rf_decisions(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "run_config.json").write_text(
                json.dumps({"rf_cpu_cores": 8, "mn_ram_mb": 10000}),
                encoding="utf-8",
            )
            with (run_dir / "requests.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["t", "phase", "priority", "route", "level", "status",
                            "rtt_ms", "raw_status", "queue_ms", "http_ms",
                            "http_status", "detail_reason"])
                w.writerow([0.1, "recovery", "low", "local", 1, "timeout",
                            5000.0, "timeout", 4999.0, 0.0, "", "pool_queue_timeout"])
            with (run_dir / "samples.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["t", "level", "timestamp", "mn_real_cpu_pct", "mn_real_ram_mb",
                            "local_rtt_ms", "local_success_rate_pct", "local_throughput_rps"])
                w.writerow(["29.0", "0", "1798189650.0", "160.0", "700.0", "500.0", "85.0", "20.0"])
            with (run_dir / "rf_decisions.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["t", "decision_time", "previous_level", "symptom_encoded",
                            "performance_score", "status", "reason", "rf_prediction",
                            "inference_ms", "level", "rule_class", "trigger_reason",
                            "decision_source", "window_samples", "planned_level",
                            "cloud_probe_status", "cloud_probe_ms", "mn_probe_ok"])
                w.writerow(["29.0", "29.03", "0", "1", "0.005266", "ok", "", "2",
                            "12.0", "2", "2", "qos", "rf", "5", "2", "ok", "3.0", "True"])

            http_summary = summarize_http(run_dir)
            self.assertEqual(http_summary["total"], 1)
            self.assertTrue(http_summary["has_trace"])
            group = http_summary["groups"][0]
            self.assertEqual(group["reasons"], {"pool_queue_timeout": 1})
            self.assertEqual(group["queue_avg"], 4999.0)
            self.assertEqual(group["http_p95"], 0.0)
            self.assertIsNone(group["rtt_avg"])
            self.assertIsNone(group["rtt_p95"])
            self.assertEqual(http_summary["timeline"]["local"][0]["rtt_avg"], 5000.0)
            rf_report = inspect_rf_decisions(run_dir)
            self.assertEqual(rf_report["rf_pred_counts"], {"2": 1})
            self.assertEqual(rf_report["records"][0]["features"]["cpu"], 20.0)

            payload, _, _ = build_diagnostics_payload(run_dir, label="mapek-ml")
            out_html = write_diagnostics_html([payload], run_dir / "diagnostics.html")
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn("pool_queue_timeout", html_text)
            self.assertIn("mapek-ml", html_text)

    def test_diagnose_accepts_missing_optional_files(self):
        with TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            summary = summarize_http(run_dir)
            self.assertEqual(summary, {
                "total": 0, "groups": [], "timeline": {},
                "phases": [], "has_trace": False,
            })
            report = inspect_rf_decisions(run_dir)
            self.assertEqual(report["config"], {})
            self.assertEqual(report["total_polls"], 0)

    def test_diagnose_discovers_modes_in_parent_folder(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode in ("mapek-qos", "mapek-ml"):
                sub = root / mode
                sub.mkdir()
                (sub / "requests.csv").write_text(
                    "t,phase,priority,route,level,status,rtt_ms\n"
                    "0.1,warmup,low,local,0,ok,10.0\n",
                    encoding="utf-8",
                )
            discovered = _discover_run_dirs(root)
            self.assertEqual([label for label, _ in discovered], ["mapek-qos", "mapek-ml"])

    def test_run_cse_postprocess_invokes_report_dashboard_and_diagnose(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "om2m_seed1"
            with (
                patch.object(run_cse.subprocess, "run") as run_mock,
                patch.object(run_cse, "model_matches", return_value=True),
            ):
                run_cse.postprocess(folder, ("mapek-qos", "mapek-ml"), trust_model=True)

            cmds = [call.args[0] for call in run_mock.call_args_list]
            self.assertEqual(len(cmds), 3)
            self.assertEqual(cmds[0][1:], ["report.py", str(folder)])
            self.assertEqual(cmds[1][1:], ["dashboard.py", str(folder)])
            self.assertEqual(
                cmds[2][1:],
                ["diagnose.py", str(folder), "--model", str(run_cse.MODEL), "--trust-model"],
            )

            with patch.object(run_cse.subprocess, "run") as run_mock:
                run_cse.postprocess(folder, ("mapek-qos",), trust_model=False)
            diag_cmd = run_mock.call_args_list[2].args[0]
            self.assertEqual(diag_cmd[1:], ["diagnose.py", str(folder)])


if __name__ == "__main__":
    unittest.main()

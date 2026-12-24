"""Exercise the real runner with mock CSEs and RF, without Java or joblib."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import run_experiment as runner


class MockCSE:
    def __init__(self, *args):
        pass

    def setup(self):
        pass

    async def probe(self):
        return {"status": "ok", "http_status": 200, "elapsed_ms": 1}


class MockMonitor:
    def __init__(self, window_seconds):
        pass

    def snapshot(self, now):
        return {
            "completed": 1, "successful": 1, "rtt_ms": 400,
            "success_rate_pct": 100, "throughput_rps": 30,
        }


class MockAdvisor:
    symptom = 1
    score = 0.005266

    def __init__(self):
        self.calls = 0

    def predict(self, sample):
        self.calls += 1
        return {
            "status": "ok", "rf_level": 1, "rf_prediction": 1,
            "inference_ms": 1,
        }


class QoSRunTest(unittest.IsolatedAsyncioTestCase):
    async def test_runner_records_all_polls_and_triggers_rf(self):
        args = SimpleNamespace(
            backend="om2m", mode="mapek-ml", seed=1,
            recovery_policy="original",
            request_timeout=5.0, probe_timeout=0.3, progress=False,
            mn_url="http://mn", mn_id="mn", mn_name="mn-name",
            in_url="http://in", in_id="in", in_name="in-name",
            mn_pid=123, mn_ram_mb=10000, rf_cpu_cores=8,
            qos_normal_rtt_ms=200, qos_critical_rtt_ms=800,
        )
        decisions, probes = [], []
        advisor = MockAdvisor()
        with (
            patch.object(runner, "OM2MClient", MockCSE),
            patch.object(runner, "QoSMonitor", MockMonitor),
            patch.object(runner, "process_cpu_seconds", return_value=0),
            patch.object(runner, "process_ram_mb", return_value=700),
            patch.object(runner, "build_schedule", return_value=[]),
            patch.object(runner, "total_duration", return_value=0.24),
            patch.object(runner.C, "SAMPLE_INTERVAL", 0.02),
        ):
            requests, samples = await runner.run(
                args, probes, None, advisor, decisions
            )

        self.assertEqual(requests, [])
        self.assertGreaterEqual(len(samples), 5)
        self.assertEqual(len(samples), len(decisions))
        self.assertEqual(advisor.calls, 1)
        self.assertEqual(decisions[4][5], "ok")
        self.assertEqual(decisions[4][9], 1)
        self.assertTrue(all(row[5] == "not_triggered"
                            for row in decisions[:4]))


if __name__ == "__main__":
    unittest.main()

import unittest

from core import config as C
from core.controller import Controller
from core.qos_controller import QoSController


class FakeAdvisor:
    def __init__(self, level=2, status="ok"):
        self.calls = 0
        self.level = level
        self.status = status

    def predict(self, sample):
        self.calls += 1
        return {
            "status": self.status,
            "rf_level": self.level,
            "rf_prediction": self.level,
            "inference_ms": 1.0,
        }


async def healthy():
    return {"status": "ok", "elapsed_ms": 3.0}


async def unreachable():
    return {"status": "timeout", "elapsed_ms": 1500.0}


class ControllerMLTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.controller = QoSController(8, 10000, 200, 800)
        self.advisor = FakeAdvisor()
        self.normal = {
            "timestamp": 1797934017.99,
            "local_rtt_ms": 50,
            "mn_real_cpu_pct": 100,
            "mn_real_ram_mb": 700,
            "local_success_rate_pct": 100,
            "local_throughput_rps": 30,
        }
        self.moderate = dict(self.normal, local_rtt_ms=400)
        self.critical = dict(self.normal, local_success_rate_pct=80)
        self.empty = dict(
            self.normal, local_rtt_ms=None,
            local_success_rate_pct=None, local_throughput_rps=0,
        )

    async def poll(self, sample, *, n=1, advisor=True,
                   rho_total=0.3, rho_high=0.1, probe_ok=True,
                   cloud_probe=healthy):
        for _ in range(n):
            result = await self.controller.decide(
                sample, rho_total, rho_high, 0, probe_ok,
                advisor=self.advisor if advisor else None,
                cloud_probe=cloud_probe,
            )
        return result

    async def test_normal_load_does_not_call_rf(self):
        await self.poll(self.normal, n=10)
        self.assertEqual(self.advisor.calls, 0)
        self.assertEqual(self.controller.level, 0)

    async def test_sustained_qos_triggers_single_prediction(self):
        await self.poll(self.moderate, n=4)
        self.assertEqual(self.advisor.calls, 0)
        result = await self.poll(self.moderate)
        self.assertEqual(self.advisor.calls, 1)
        self.assertEqual(result["rule_class"], 1)
        self.assertEqual(result["decision_source"], "rf")
        self.assertEqual(self.controller.level, 2)
        self.assertEqual(len(self.controller.qos_window), 0)

    async def test_mixed_breaches_do_not_trigger(self):
        for sample in [self.critical, self.moderate] * 5:
            await self.poll(sample)
        self.assertEqual(self.advisor.calls, 0)
        self.assertEqual(self.controller.level, 0)

    async def test_fallback_uses_gated_rule(self):
        self.advisor = FakeAdvisor(None, "skipped")
        result = await self.poll(self.moderate, n=5)
        self.assertEqual(result["decision_source"], "rule_fallback")
        self.assertEqual(self.controller.level, 1)

    async def test_qos_only_comparator_uses_same_gate(self):
        await self.poll(self.moderate, n=4, advisor=False)
        self.assertEqual(self.controller.level, 0)
        result = await self.poll(self.moderate, advisor=False)
        self.assertEqual(result["decision_source"], "rule")
        self.assertEqual(self.controller.level, 1)

    async def test_cloud_unreachable_retains_level(self):
        result = await self.poll(
            self.critical, n=5, cloud_probe=unreachable
        )
        self.assertEqual(result["decision_source"], "cloud_unavailable")
        self.assertEqual(result["planned_level"], 2)
        self.assertEqual(self.controller.level, 0)

    async def test_standby_recovery_does_not_invent_features(self):
        await self.poll(self.critical, n=5)
        self.assertEqual(self.controller.level, 2)
        await self.poll(self.empty, n=5, probe_ok=False)
        await self.poll(self.empty, n=5, rho_high=0.9)
        self.assertEqual(self.controller.level, 2)
        await self.poll(self.empty, n=4)
        self.assertEqual(self.controller.level, 2)
        result = await self.poll(self.empty)
        self.assertEqual(result["decision_source"], "standby_recovery")
        self.assertEqual(self.controller.level, 1)
        self.assertEqual(self.advisor.calls, 1)
        self.assertEqual(len(self.controller.qos_window), 0)

    async def test_missing_observations_break_the_window(self):
        await self.poll(self.moderate, n=4)
        await self.poll(self.empty)
        await self.poll(self.moderate, n=4)
        self.assertEqual(self.advisor.calls, 0)
        await self.poll(self.moderate)
        self.assertEqual(self.advisor.calls, 1)

    async def test_zero_success_with_missing_rtt_is_critical(self):
        sample = dict(self.empty, local_success_rate_pct=0)
        result = await self.poll(sample, n=5, advisor=False)
        self.assertEqual(result["rule_class"], 2)
        self.assertEqual(self.controller.level, 2)

    async def test_partial_recovery_checks_total_demand(self):
        await self.poll(self.moderate, n=5, advisor=False)
        await self.poll(self.normal, n=5, advisor=False, rho_total=0.9)
        self.assertEqual(self.controller.level, 1)
        await self.poll(self.normal, n=5, advisor=False)
        self.assertEqual(self.controller.level, 0)

    async def test_rf_prediction_can_differ_from_rule(self):
        self.advisor = FakeAdvisor(level=0)
        result = await self.poll(self.critical, n=5)
        self.assertEqual(result["decision_source"], "rf")
        self.assertEqual(self.controller.level, 0)

    async def test_original_recovery_still_consults_rf(self):
        self.controller.level = 1
        result = await self.poll(self.normal, n=5)
        self.assertEqual(result["decision_source"], "rf")
        self.assertEqual(self.controller.level, 2)
        self.assertEqual(self.advisor.calls, 1)

    async def test_rule_recovery_waits_and_skips_rf(self):
        self.controller = QoSController(8, 10000, 200, 800, "rule")
        await self.poll(self.critical, n=5)
        self.assertEqual(self.controller.level, 2)
        result = await self.poll(self.empty, n=5)
        self.assertEqual(result["decision_source"], "standby_recovery")
        await self.poll(self.normal, n=5, rho_total=0.9)
        await self.poll(self.normal, n=4)
        self.assertEqual(self.controller.level, 1)
        result = await self.poll(self.normal)
        self.assertEqual(self.controller.level, 0)
        self.assertEqual(result["decision_source"], "rule_recovery")
        self.assertEqual(result["status"], "not_requested")
        self.assertNotIn("rf_prediction", result)
        self.assertEqual(self.advisor.calls, 1)

    async def test_rule_recovery_blocks_rf_only_downgrade(self):
        self.controller = QoSController(8, 10000, 200, 800, "rule")
        self.controller.level = 1
        self.advisor = FakeAdvisor(level=0)
        result = await self.poll(self.critical, n=5)
        self.assertEqual(result["decision_source"], "recovery_guard")
        self.assertEqual(result["rf_prediction"], 0)
        self.assertEqual(self.controller.level, 1)

    async def test_qos_comparator_retains_rule_behavior(self):
        self.controller = QoSController(8, 10000, 200, 800, "rule")
        await self.poll(self.moderate, n=5, advisor=False)
        self.assertEqual(self.controller.level, 1)
        await self.poll(self.normal, n=5, advisor=False)
        self.assertEqual(self.controller.level, 0)
        self.assertEqual(self.advisor.calls, 0)

    async def test_original_mapek_unchanged(self):
        controller = Controller("mapek")
        for i in range(C.WINDOW):
            controller.update(
                (i + 1) * C.SAMPLE_INTERVAL, 0.9, 0.1, 0
            )
        self.assertEqual(controller.level, 1)


if __name__ == "__main__":
    unittest.main()

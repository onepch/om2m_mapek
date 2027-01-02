"""Validate the gate with the locally supplied, trusted author model."""
from pathlib import Path
import unittest
from unittest.mock import patch

from core.author_rf import AuthorRF
from core.qos_controller import QoSController
from core.rf_advisor import RFAdvisor


MODEL_PATH = Path("models/random_forest_model.joblib")


async def healthy():
    return {"status": "ok", "elapsed_ms": 3.0}


@unittest.skipUnless(MODEL_PATH.is_file(), "Author model not installed")
class QoSModelTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_rf_is_called_only_after_sustained_qos_change(self):
        model = AuthorRF(MODEL_PATH, trust_model=True)
        advisor = RFAdvisor(model, 8, 11901, 1, 0.005266)
        controller = QoSController(8, 11901, 200, 800)
        normal = {
            "timestamp": 1797934017.99,
            "local_rtt_ms": 50,
            "mn_real_cpu_pct": 100,
            "mn_real_ram_mb": 700,
            "local_success_rate_pct": 100,
            "local_throughput_rps": 30,
        }
        moderate = dict(normal, local_rtt_ms=400)

        # Compare against a direct inference, not an assumed correct class.
        expected = advisor.predict(moderate)
        self.assertEqual(expected["status"], "ok")
        with patch.object(advisor, "predict", wraps=advisor.predict) as spy:
            for sample in [normal] * 5 + [moderate] * 4:
                await controller.decide(
                    sample, 0.3, 0.1, 0, True,
                    advisor=advisor, cloud_probe=healthy,
                )
            spy.assert_not_called()
            result = await controller.decide(
                moderate, 0.3, 0.1, 0, True,
                advisor=advisor, cloud_probe=healthy,
            )
            spy.assert_called_once()
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["rule_class"], 1)
            self.assertEqual(result["decision_source"], "rf")
            self.assertEqual(
                result["rf_prediction"], expected["rf_prediction"]
            )
            self.assertEqual(controller.level, expected["rf_level"])


if __name__ == "__main__":
    unittest.main()

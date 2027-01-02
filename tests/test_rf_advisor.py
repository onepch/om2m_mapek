import unittest

from core.rf_advisor import RFAdvisor


class FakeRF:
    def predict(self, features):
        return {
            "prediction": 2,
            "inference_ms": 1.0,
        }


class BrokenRF:
    def predict(self, features):
        raise RuntimeError("Inference failed")


class RFAdvisorTest(unittest.TestCase):
    def setUp(self):
        self.sample = {
            "timestamp": 1797934017.99,
            "local_rtt_ms": 50.0,
            "mn_real_cpu_pct": 100.0,
            "mn_real_ram_mb": 700.0,
            "local_success_rate_pct": 100.0,
            "local_throughput_rps": 30.0,
        }

        self.advisor = RFAdvisor(
            FakeRF(), 8, 11901, 0, 0.005266
        )

    def test_prediction(self):
        result = self.advisor.predict(self.sample)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["rf_level"], 2)
        self.assertEqual(result["inference_ms"], 1.0)

    def test_missing_metrics(self):
        self.sample["local_rtt_ms"] = None

        result = self.advisor.predict(self.sample)

        self.assertEqual(result["status"], "skipped")
        self.assertIsNone(result["rf_level"])

    def test_zero_throughput(self):
        self.sample["local_throughput_rps"] = 0

        result = self.advisor.predict(self.sample)

        self.assertEqual(result["status"], "skipped")
        self.assertIsNone(result["rf_level"])

    def test_inference_error(self):
        advisor = RFAdvisor(
            BrokenRF(), 8, 11901, 0, 0.005266
        )

        result = advisor.predict(self.sample)

        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["rf_level"])

    def test_invalid_symptom(self):
        with self.assertRaises(ValueError):
            RFAdvisor(
                FakeRF(), 8, 11901, 3, 0.005266
            )


if __name__ == "__main__":
    unittest.main()

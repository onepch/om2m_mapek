import unittest

from feature_adapter import RF_FEATURES, validate_features
from shadow_rf import build_features


class ShadowRFTest(unittest.TestCase):
    def setUp(self):
        self.metrics = {
            "timestamp": 1797934017.99,
            "rtt_ms": 50.0,
            "rtt_seconds": 0.05,
            "cpu_pct": 40.0,
            "ram_pct": 80.0,
            "success_rate_pct": 100.0,
            "throughput_rps": 20.0,
        }

    def test_feature_conversion(self):
        features = build_features(
            self.metrics, 0, 0.005266
        )

        self.assertEqual(
            tuple(features), RF_FEATURES
        )
        self.assertEqual(
            len(validate_features(features)), 12
        )
        self.assertAlmostEqual(
            features["cpu_to_ram"], 0.5
        )
        self.assertAlmostEqual(
            features["throughput_to_success_rate"],
            0.2,
        )
        self.assertAlmostEqual(
            features["latency_to_throughput"], 2.5
        )

    def test_symptom_encoding(self):
        for symptom in (0, 1, 2):
            features = build_features(
                self.metrics, symptom, 0.005266
            )
            self.assertEqual(
                features["symptom_encoded"], symptom
            )

    def test_missing_metric(self):
        self.metrics["rtt_ms"] = None

        self.assertIsNone(
            build_features(self.metrics, 0, 0.005266)
        )

    def test_zero_denominator(self):
        for name in (
            "ram_pct",
            "success_rate_pct",
            "throughput_rps",
        ):
            with self.subTest(metric=name):
                metrics = self.metrics.copy()
                metrics[name] = 0

                self.assertIsNone(
                    build_features(metrics, 0, 0.005266)
                )


if __name__ == "__main__":
    unittest.main()

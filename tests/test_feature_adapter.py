import unittest

from core.feature_adapter import (
    RF_FEATURES,
    normalize_cpu,
    normalize_ram,
    prepare_metrics,
    validate_features,
)


class FeatureAdapterTest(unittest.TestCase):

    def test_cpu_conversion(self):
        self.assertAlmostEqual(
            normalize_cpu(262, 8), 32.75
        )

    def test_ram_conversion(self):
        self.assertAlmostEqual(
            normalize_ram(512, 1024), 50.0
        )

    def test_missing_values(self):
        self.assertIsNone(normalize_cpu("", 8))
        self.assertIsNone(normalize_ram("", 11901))

    def test_invalid_capacity(self):
        with self.assertRaises(ValueError):
            normalize_cpu(100, 0)

        with self.assertRaises(ValueError):
            normalize_ram(512, 0)

    def test_prepare_metrics(self):
        sample = {
            "timestamp": "1797917123.797",
            "local_rtt_ms": "64.36",
            "mn_real_cpu_pct": "262",
            "mn_real_ram_mb": "549.30",
            "local_success_rate_pct": "100",
            "local_throughput_rps": "33.93",
        }

        metrics = prepare_metrics(sample, 8, 11901)

        self.assertAlmostEqual(
            metrics["rtt_seconds"], 0.06436
        )
        self.assertAlmostEqual(metrics["cpu_pct"], 32.75)
        self.assertAlmostEqual(metrics["ram_pct"], 4.61558,
                               places=4)
        self.assertEqual(metrics["success_rate_pct"], 100)
        self.assertEqual(metrics["throughput_rps"], 33.93)

    def test_feature_order(self):
        features = {
            name: i for i, name in enumerate(RF_FEATURES)
        }

        self.assertEqual(
            validate_features(features),
            list(range(12))
        )

    def test_incomplete_features(self):
        with self.assertRaises(ValueError):
            validate_features({"rtt": 0.5})

    def test_nonfinite_features(self):
        features = dict.fromkeys(RF_FEATURES, 1.0)
        features["rtt"] = float("nan")

        with self.assertRaises(ValueError):
            validate_features(features)


if __name__ == "__main__":
    unittest.main()

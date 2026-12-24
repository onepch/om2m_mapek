import unittest

from shadow.online_shadow import OnlineShadow


class FakeRF:
    def predict(self, features):
        return {
            "prediction": features["symptom_encoded"],
            "inference_ms": 1.0,
        }


class OnlineShadowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.shadow = OnlineShadow(
            FakeRF(), 8, 11901, 0.005266
        )

        self.sample = {
            "t": 0.5,
            "level": 0,
            "timestamp": 1797934017.99,
            "mn_real_cpu_pct": 100,
            "mn_real_ram_mb": 700,
            "local_rtt_ms": 50,
            "local_success_rate_pct": 100,
            "local_throughput_rps": 30,
        }

    async def test_predictions(self):
        self.shadow.submit(self.sample)
        await self.shadow.finish()

        rows = self.shadow.rows

        self.assertEqual(len(rows), 3)
        self.assertEqual(
            [row["rf_prediction"] for row in rows],
            [0, 1, 2],
        )

        self.assertTrue(
            all(row["status"] == "ok" for row in rows)
        )

    async def test_missing_metrics(self):
        self.sample["local_rtt_ms"] = None

        self.shadow.submit(self.sample)
        await self.shadow.finish()

        self.assertEqual(len(self.shadow.rows), 3)

        for row in self.shadow.rows:
            self.assertEqual(row["status"], "skipped")
            self.assertEqual(
                row["reason"], "incomplete_metrics"
            )

    async def test_busy_worker(self):
        self.shadow.submit(self.sample)

        second = self.sample.copy()
        second["t"] = 1.0
        self.shadow.submit(second)

        await self.shadow.finish()

        busy = [
            row for row in self.shadow.rows
            if row.get("reason") == "worker_busy"
        ]

        self.assertEqual(len(self.shadow.rows), 6)
        self.assertEqual(len(busy), 3)


if __name__ == "__main__":
    unittest.main()

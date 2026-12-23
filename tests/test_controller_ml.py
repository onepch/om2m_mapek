import unittest

import config as C
from controller import Controller


class ControllerMLTest(unittest.TestCase):
    def test_rf_can_escalate(self):
        controller = Controller("mapek-ml")

        for i in range(C.WINDOW):
            controller.update(
                (i + 1) * C.SAMPLE_INTERVAL,
                0.3, 0.1, 0,
                rf_level=2,
            )

        self.assertEqual(controller.level, 2)

    def test_single_prediction_does_not_escalate(self):
        controller = Controller("mapek-ml")

        for i in range(C.WINDOW):
            controller.update(
                (i + 1) * C.SAMPLE_INTERVAL,
                0.3, 0.1, 0,
                rf_level=2 if i == 0 else 0,
            )

        self.assertEqual(controller.level, 0)

    def test_fallback_to_rules(self):
        controller = Controller("mapek-ml")

        for i in range(C.WINDOW):
            controller.update(
                (i + 1) * C.SAMPLE_INTERVAL,
                0.9, 0.1, 0,
                rf_level=None,
            )

        self.assertEqual(controller.level, 1)

    def test_rf_cannot_override_rule_protection(self):
        controller = Controller("mapek-ml")

        for i in range(C.WINDOW):
            controller.update(
                (i + 1) * C.SAMPLE_INTERVAL,
                1.5, 0.9, 0,
                rf_level=0,
            )

        self.assertEqual(controller.level, 2)

    def test_original_mapek_ignores_rf(self):
        controller = Controller("mapek")

        for i in range(C.WINDOW):
            controller.update(
                (i + 1) * C.SAMPLE_INTERVAL,
                0.3, 0.1, 0,
                rf_level=2,
            )

        self.assertEqual(controller.level, 0)


if __name__ == "__main__":
    unittest.main()

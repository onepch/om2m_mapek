import argparse
import io
import math
import unittest
from contextlib import redirect_stdout

from report import print_table, summarize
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

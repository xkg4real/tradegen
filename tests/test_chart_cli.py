import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from chart_engine.__main__ import main
from tests.test_chart_replay import D1, D2, D3, FixtureMonitor


def invoke(monitor, end=D3):
    monitor.top_k = 1
    stdout, stderr = io.StringIO(), io.StringIO()
    argv = ["chart_engine", "paper", "--config", "example.json", "--start", str(D1),
            "--end", str(end), "--cash", "1000", "--fee-bps", "0", "--slippage-bps", "0"]
    with patch("sys.argv", argv), patch("chart_engine.__main__.ChartMonitor.from_config", return_value=monitor):
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main()
    return code, [json.loads(line) for line in stdout.getvalue().splitlines()], json.loads(stderr.getvalue())


class CliCoverageTests(unittest.TestCase):
    def test_complete_trade_and_valid_no_fill_are_distinct(self):
        code, rows, summary = invoke(FixtureMonitor())
        self.assertEqual((code, len(rows), summary["verified_sessions"]), (0, 3, 3))
        self.assertEqual(summary["outcome"], "complete_with_fills")
        self.assertAlmostEqual(summary["net_return_pct"], 9)
        too_expensive = FixtureMonitor()
        too_expensive.prices[D1]["A"] = 2000
        code, rows, summary = invoke(too_expensive, end=D2)
        self.assertFalse(rows[-1]["execution_data_gaps"])
        self.assertEqual((code, summary["outcome"], summary["net_return_pct"]),
                         (0, "complete_no_fills", 0))

    def test_never_turn_missing_evidence_into_a_flat_period_return(self):
        for no_manifest, outcome in [({D1, D2, D3}, "no_verified_sessions"), ({D2}, "partial")]:
            with self.subTest(outcome=outcome):
                monitor = FixtureMonitor()
                monitor.no_manifest = no_manifest
                code, rows, summary = invoke(monitor)
                self.assertEqual(code, 2)
                self.assertEqual(summary["outcome"], outcome)
                self.assertEqual(summary["marked_sessions"], 3)
                self.assertEqual(summary["verified_sessions"], 3 - len(no_manifest))
                self.assertIsNone(summary["net_return_pct"])

    def test_data_gaps_while_all_scores_and_nav_look_ready(self):
        for gap in ("no_decision_mark", "no_fill_mark", "no_event_proof"):
            with self.subTest(gap=gap):
                monitor = FixtureMonitor()
                if gap == "no_event_proof":
                    del monitor.events[D2]["A"]
                else:
                    del monitor.prices[D1 if gap == "no_decision_mark" else D2]["A"]
                code, rows, summary = invoke(monitor, end=D2)
                self.assertIn("A", rows[-1]["execution_data_gaps"])
                self.assertEqual((code, summary["ready_sessions"], summary["marked_sessions"]), (2, 2, 2))
                self.assertIsNone(summary["net_return_pct"])

    def test_aborted_replay_withholds_return_on_partial_output(self):
        monitor = FixtureMonitor()
        monitor.events[D3]["A"] = "split"
        code, rows, summary = invoke(monitor)
        self.assertEqual((code, len(rows), summary["expected_sessions"]), (1, 2, 3))
        self.assertEqual(summary["outcome"], "aborted")
        self.assertIn("split", summary["error"])
        self.assertIsNone(summary["net_return_pct"])

    def test_empty_range_has_no_usable_return(self):
        monitor = FixtureMonitor()
        monitor.archive_days = []
        code, rows, summary = invoke(monitor)
        self.assertEqual((code, rows, summary["outcome"]), (2, [], "no_verified_sessions"))
        self.assertIsNone(summary["net_return_pct"])

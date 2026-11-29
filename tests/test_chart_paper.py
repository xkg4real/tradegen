import json
import unittest
from datetime import date

from chart_engine.paper import PaperAccount


class PaperAccountTests(unittest.TestCase):
    def account(self, **costs):
        return PaperAccount(1000, **({"fee_bps": 0, "slippage_bps": 0} | costs))

    def test_only_next_close_executes_and_price_drop_does_not_increase_order_size(self):
        account = self.account()
        start = account.advance("2025-01-03", {"A": 30})
        account.schedule({"A": "BUY"}, next_session="2025-01-06")
        self.assertEqual(account.held, ())
        self.assertEqual(start["fills"], [])
        result = account.advance(date(2025, 1, 6), {"A": 10})
        self.assertEqual(result["positions"], {"A": 33})
        self.assertEqual(result["cash"], 670)
        fill, = result["fills"]
        self.assertEqual((fill["decision_session"], fill["session"], fill["price"]), ("2025-01-03", "2025-01-06", 10))
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_same_day_rotation_and_both_sides_costs_reconcile_to_nav(self):
        account = self.account(fee_bps=100, slippage_bps=100)
        account.advance("2025-01-06", {"A": 49})
        account.schedule({"A": "BUY"}, next_session="2025-01-07")
        first = account.advance("2025-01-07", {"A": 50, "B": 55})
        self.assertEqual(first["positions"], {"A": 19})
        self.assertAlmostEqual(first["cash"], 30.905)
        self.assertAlmostEqual(first["nav"], 980.905)
        account.schedule({"B": "BUY", "A": "SELL"}, next_session="2025-01-08")
        rotated = account.advance("2025-01-08", {"A": 51, "B": 55})
        sale, buy = rotated["fills"]
        self.assertEqual((sale["action"], buy["action"]), ("SELL", "BUY"))
        self.assertEqual((sale["quantity"], buy["quantity"]), (19, 17))
        self.assertAlmostEqual(sale["price"], 50.49)
        self.assertAlmostEqual(sale["slippage_cost"], 9.69)
        self.assertAlmostEqual(sale["fee"], 9.5931)
        self.assertAlmostEqual(rotated["cash"], 30.905 + 19 * 50.49 * 0.99 - 17 * 55 * 1.01 * 1.01)
        self.assertAlmostEqual(rotated["nav"], rotated["cash"] + 17 * 55)

    def test_equal_budget_from_decision_close_and_affordability_at_fill(self):
        account = self.account()
        account.advance("2025-01-06", {"A": 50, "B": 100})
        account.schedule({"B": "BUY", "A": "BUY"}, next_session="2025-01-07")
        result = account.advance("2025-01-07", {"A": 100, "B": 50})
        self.assertEqual(result["positions"], {"A": 5, "B": 5})
        self.assertEqual(result["cash"], 250)
        self.assertEqual([f["requested_quantity"] for f in result["fills"]], [10, 5])

    def test_missing_held_mark_preserves_shares_and_blocks_dependent_rotation(self):
        account = self.account()
        account.advance("2025-01-06", {"A": 90})
        account.schedule({"A": "BUY"}, next_session="2025-01-07")
        account.advance("2025-01-07", {"A": 90, "B": 2})
        account.schedule({"B": "BUY", "A": "SELL"}, next_session="2025-01-08")
        missing = account.advance("2025-01-08", {"A": None, "B": 2})
        self.assertIsNone(missing["nav"])
        self.assertEqual(missing["positions"], {"A": 11})
        self.assertEqual(missing["unpriced"], ["A"])
        self.assertEqual([s["reason"] for s in missing["skipped"]], ["missing_close", "exit_unfilled"])
        resumed = account.advance("2025-01-10", {"A": 100, "B": 5})
        self.assertEqual(resumed["nav"], 1110)
        self.assertEqual(resumed["fills"], [])

    def test_execution_eligibility_is_separate_from_current_position_value(self):
        account = self.account()
        account.advance("2025-01-06", {"A": 100})
        account.schedule({"A": "BUY"}, next_session="2025-01-07")
        account.advance("2025-01-07", {"A": 100})
        account.schedule({"A": "SELL"}, next_session="2025-01-08")
        halted = account.advance("2025-01-08", {"A": 98}, tradable=[])
        self.assertEqual((halted["positions"], halted["nav"]), ({"A": 10}, 980))
        self.assertEqual(halted["skipped"][0]["reason"], "ineligible")

    def test_missed_next_session_expires_and_missing_symbol_never_fills_late(self):
        for next_record, prices, reason in (
            ("2025-01-08", {"A": 30}, "missed_session"),
            ("2025-01-07", {}, "missing_close"),
        ):
            with self.subTest(reason=reason):
                account = self.account()
                account.advance("2025-01-06", {"A": 20})
                account.schedule({"A": "BUY"}, next_session="2025-01-07")
                skipped = account.advance(next_record, prices)
                self.assertEqual((skipped["nav"], skipped["positions"]), (1000, {}))
                self.assertEqual(skipped["skipped"][0]["reason"], reason)
                self.assertEqual(account.advance("2025-01-10", {"A": 10})["fills"], [])

    def test_invalid_inputs_and_duplicate_steps_are_atomic(self):
        account = self.account()
        with self.assertRaises(ValueError):
            account.schedule({}, next_session="2025-01-06")
        account.advance("2025-01-06", {"A": 10})
        with self.assertRaises(ValueError):
            account.schedule({"A": "STAR"}, next_session="2025-01-07")
        account.schedule({"A": "BUY"}, next_session="2025-01-07")
        with self.assertRaises(ValueError):
            account.schedule({}, next_session="2025-01-07")
        with self.assertRaises(ValueError):
            account.advance("2025-01-06", {"A": 1})
        for bad in (True, 0, -1, float("inf"), float("nan")):
            with self.subTest(close=bad), self.assertRaises(ValueError):
                account.advance("2025-01-07", {"A": bad})
        self.assertEqual(account.advance("2025-01-07", {"A": 10})["positions"], {"A": 100})

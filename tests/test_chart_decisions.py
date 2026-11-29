import unittest

from chart_engine.decisions import propose_actions


class ChartDecisionsTests(unittest.TestCase):
    def test_inverse_etf_is_a_long_candidate_and_rotation_is_one_account_decision(self):
        scores = {"SOXS": 91, "SOXL": 38, "MSFT": 72}
        held = {"SOXL", "MSFT"}
        expected = {"MSFT": "HOLD", "SOXL": "SELL", "SOXS": "BUY"}
        self.assertEqual(propose_actions(scores, held, top_k=2), expected)
        self.assertEqual(propose_actions(dict(reversed(scores.items())), held, top_k=2), expected)
        self.assertEqual(held, {"SOXL", "MSFT"})

    def test_flat_single_or_no_observation_keeps_existing_positions_and_cash(self):
        for scores in ({}, {"A": 99}, {"A": 99, "B": 99}):
            with self.subTest(scores=scores):
                self.assertEqual(propose_actions(scores, [], top_k=1), {})
                self.assertEqual(propose_actions(scores, ["OLD"], top_k=1), {"OLD": "HOLD"})
                self.assertEqual(propose_actions(scores, ["A"], top_k=1), {"A": "HOLD"})

    def test_no_ticker_order_tiebreak_or_churn_at_cutoff(self):
        scores = {"C": 88, "A": 88, "B": 25}
        self.assertEqual(propose_actions(scores, [], top_k=1), {})
        self.assertEqual(propose_actions(scores, ["C"], top_k=1), {"C": "HOLD"})
        self.assertEqual(propose_actions(scores, ["A", "C"], top_k=1), {"A": "HOLD", "C": "HOLD"})
        self.assertEqual(propose_actions(scores, [], top_k=2), {"A": "BUY", "C": "BUY"})

    def test_optional_minimum_is_inclusive_and_can_leave_cash(self):
        scores = {"A": 65, "B": 24}
        self.assertEqual(propose_actions(scores, ["B"], top_k=2, min_score=65), {"A": "BUY", "B": "SELL"})
        self.assertEqual(propose_actions(scores, [], top_k=2, min_score=66), {})

    def test_missing_and_locked_positions_reserve_slots_and_personal_symbols_are_excluded(self):
        scores = {"A": 20, "B": 80, "LOCKED": 5, "PERSONAL": 99}
        result = propose_actions(scores, ["LOCKED", "UNKNOWN"], top_k=3, protected=["LOCKED", "PERSONAL"])
        self.assertEqual(result, {"B": "BUY", "LOCKED": "HOLD", "UNKNOWN": "HOLD"})
        self.assertEqual(propose_actions(scores, ["OLD"], top_k=1), {"OLD": "HOLD"})

    def test_protected_scores_do_not_supply_missing_comparison_evidence(self):
        result = propose_actions({"A": 20, "OFF_LIMITS": 90}, [], top_k=1, protected=["OFF_LIMITS"])
        self.assertEqual(result, {})

    def test_invalid_inputs_are_rejected_before_decision(self):
        for score in (float("nan"), float("inf"), -1, 101, True, "17"):
            with self.subTest(score=score), self.assertRaises(ValueError):
                propose_actions({"A": score}, [], top_k=1)
            with self.subTest(min_score=score), self.assertRaises(ValueError):
                propose_actions({}, [], top_k=1, min_score=score)
        for top_k in (0, -1, True, 1.5):
            with self.subTest(top_k=top_k), self.assertRaises(ValueError):
                propose_actions({}, [], top_k=top_k)
        with self.assertRaises(ValueError):
            propose_actions({}, "AAPL", top_k=1)

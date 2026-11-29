import math
import unittest
from unittest.mock import patch

import numpy as np

from chart_engine.scoring import DEFAULT_WEIGHTS, MIN_BARS, rank_chart_features, raw_components, score_cross_section
from core.quant.history import History
from core.quant.signals import compute_signals


def sample():
    return [100 + i / 100 + math.sin(i / 4) for i in range(MIN_BARS)]


class ChartScoringTests(unittest.TestCase):
    def test_upstream_signal_values_before_cross_sectional_ranking(self):
        prices = sample()
        legacy = compute_signals(History("TEST", "TEST", (), tuple(prices)))
        actual = raw_components(prices)
        # Each source component applies a constant scale then clips to ±100.
        scales = dict(trend50=800, trend200=500, momentum=400, rsi=1, macd=20000, vol=120)
        self.assertEqual(set(actual), set(scales))
        for component in legacy.components:
            with self.subTest(component=component.key):
                expected = min(100, max(-100, actual[component.key] * scales[component.key]))
                self.assertAlmostEqual(expected, component.score, places=9)
                self.assertEqual(DEFAULT_WEIGHTS[component.key], component.weight)

    def test_tied_ranks_and_percentile_endpoints(self):
        flat = [100.0] * MIN_BARS
        self.assertEqual(raw_components(flat), dict.fromkeys(DEFAULT_WEIGHTS, 0.0))
        histories = {"UP": flat[:-1] + [101], "FLAT1": flat, "FLAT2": flat,
                     "DOWN": flat[:-1] + [99]}
        self.assertEqual(score_cross_section(histories, {"momentum": 1}),
                         {"DOWN": 0.0, "FLAT1": 50.0, "FLAT2": 50.0, "UP": 100.0})
        self.assertEqual(score_cross_section({"SOLO": flat}), {"SOLO": 50.0})
        self.assertEqual(score_cross_section({}), {})

    def test_all_feature_ranks_are_returned_with_one_evaluation_per_symbol(self):
        flat = [100.0] * MIN_BARS
        histories = {"UP": flat[:-1] + [101], "FLAT": flat, "DOWN": flat[:-1] + [99]}
        with patch("chart_engine.scoring.raw_components", wraps=raw_components) as calculate:
            scores, ranks = rank_chart_features(histories, {"momentum": 2, "rsi": 0})
        self.assertEqual(calculate.call_count, len(histories))
        self.assertEqual(list(ranks), ["DOWN", "FLAT", "UP"])
        self.assertEqual(scores, {"DOWN": 0, "FLAT": 50, "UP": 100})
        for symbol, row in ranks.items():
            self.assertEqual(set(row), set(DEFAULT_WEIGHTS))
            self.assertEqual(scores[symbol], row["momentum"])
        self.assertEqual(ranks["UP"]["rsi"], 0.0)
        self.assertEqual(ranks["UP"]["trend200"], 100.0)
        self.assertEqual(rank_chart_features({}, {"vol": 1}), ({}, {}))
        self.assertEqual(rank_chart_features({"SOLO": flat}, {"rsi": 1}),
                         ({"SOLO": 50.0}, {"SOLO": dict.fromkeys(DEFAULT_WEIGHTS, 50.0)}))

    def test_weighted_ranks_and_order_invariance(self):
        up = list(range(1, 1 + MIN_BARS))
        down = list(reversed(up))
        histories = {"DOWN": down, "UP": up}
        expected = {"DOWN": 25.0, "UP": 75.0}
        # QUANTGEN treats a loss-free trend's RSI of 100 as overbought.
        self.assertEqual(score_cross_section(histories, {"rsi": 1, "momentum": 3}), expected)
        self.assertEqual(score_cross_section({"UP": up, "DOWN": down},
                                            {"momentum": 3, "rsi": 1}), expected)

    def test_identical_relative_chart_at_different_price_levels_ties(self):
        base = sample()
        histories = {"LOW": base, "HIGH": [price * 17.1 for price in base]}
        for key in DEFAULT_WEIGHTS:
            with self.subTest(key=key):
                self.assertEqual(score_cross_section(histories, {key: 1}), {"HIGH": 50, "LOW": 50})

    def test_incomplete_or_invalid_peer_data_rejects_comparison(self):
        good = sample()
        for bad in [good[:-1], good[1:] + [0], good[1:] + [math.inf], good[1:] + [math.nan],
                    good[1:] + [True], good[1:] + ["1"]]:
            with self.subTest(last=bad[-1], length=len(bad)):
                with self.assertRaises(ValueError):
                    score_cross_section({"GOOD": good, "BAD": bad})
        with self.assertRaises(ValueError):
            score_cross_section({"SHORT": good[:-1]})
        with self.assertRaises(ValueError):
            score_cross_section({"": good})

    def test_invalid_weight_policy_is_rejected(self):
        for weights in [{}, {"macro": 1}, {"vol": -1}, {"rsi": 0},
                        {"rsi": 0.5, "vol": math.nan}, {"macd": math.inf}, {"rsi": True}]:
            with self.subTest(weights=weights), self.assertRaises(ValueError):
                score_cross_section({"ONE": sample()}, weights)

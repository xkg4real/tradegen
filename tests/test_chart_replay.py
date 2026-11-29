import unittest
from datetime import date, datetime, time, timedelta, timezone

from chart_engine.replay import run_paper


D1, D2, D3, D4 = (date(2025, 1, i) for i in (6, 7, 8, 9))


class FixtureMonitor:
    mode = "replay"

    def __init__(self):
        self.calendar = [D1, D2, D3, D4]
        self.archive_days = list(self.calendar)
        self.prices = {D1: {"A": 10, "B": 20}, D2: {"A": 11, "B": 20},
                       D3: {"A": 12, "B": 20}, D4: {"A": 13, "B": 20}}
        self.events = {day: {"A": "none", "B": "none"} for day in self.calendar}
        self.no_manifest = set()
        self.views = []
        self.blocked = set()

    def sessions(self, start, end):
        return [day for day in self.archive_days if start <= day <= end]

    def next_session(self, day):
        return self.calendar[self.calendar.index(day) + 1]

    def session_close(self, day):
        return self.execution_close(day)

    def execution_close(self, day):
        return datetime.combine(day, time(21), timezone.utc)

    def eligible_at(self, when):
        if when.date() in self.no_manifest:
            raise ValueError("no contemporaneous manifest")
        return ("A", "B")

    def replay_prices(self, day, when):
        assert when == self.session_close(day)
        return self.prices[day]

    def paper_events(self, day, when):
        assert when == self.session_close(day)
        return self.events[day]

    def snapshot_at(self, when, held=()):
        day = when.date()
        self.views.append((day, held))
        if day in self.blocked:
            return {"status": "incomplete", "reason": "missing history", "rows": []}
        selected = "A" if day == D1 else "B"
        return {"status": "ready", "rows": [
            {"symbol": s, "score": 80 if s == selected else 20,
             "action": ("HOLD" if s in held else "BUY") if s == selected
             else ("SELL" if s in held else "WATCH")} for s in ("A", "B")]}


def replay(monitor, end=D3):
    return list(run_paper(monitor, D1, end, initial_cash=1000, fee_bps=0, slippage_bps=0))


class ReplayTests(unittest.TestCase):
    def test_signals_are_observed_after_prior_fills_and_execute_next_close(self):
        monitor = FixtureMonitor()
        first, second, third = replay(monitor)
        self.assertEqual(first["fills"], [])
        self.assertEqual(first["proposals"], {"A": "BUY"})
        self.assertEqual(first["next_session"], D2.isoformat())
        self.assertEqual(second["positions"], {"A": 90})
        self.assertEqual(second["fills"][0]["price"], 11)
        self.assertEqual(second["proposals"], {"A": "SELL", "B": "BUY"})
        self.assertEqual(third["positions"], {"B": 50})
        self.assertEqual(third["nav"], 1090)
        self.assertEqual(third["next_session"], None)
        self.assertEqual(monitor.views, [(D1, ()), (D2, ("A",)), (D3, ("B",))])

    def test_missing_manifest_cancels_buy_and_prevents_new_decision(self):
        monitor = FixtureMonitor()
        monitor.no_manifest.add(D2)
        _, missing, resumed = replay(monitor)
        self.assertEqual(missing["proposals"], {})
        self.assertEqual(missing["reason"], "no contemporaneous manifest")
        self.assertEqual(missing["nav"], 1000)
        self.assertEqual(missing["skipped"][0]["reason"], "ineligible")
        self.assertEqual(resumed["fills"], [])

    def test_postclose_eligibility_cannot_fill_at_already_past_close(self):
        class DelayedPublication(FixtureMonitor):
            def session_close(self, day):
                return self.execution_close(day) + timedelta(minutes=1)

            def eligible_at(self, when):
                if when == self.execution_close(D2):
                    raise ValueError("no eligibility until after D2 close")
                return super().eligible_at(when)

        first, second, third = replay(DelayedPublication())
        self.assertEqual(first["proposals"], {"A": "BUY"})
        self.assertEqual(second["fills"], [])
        self.assertEqual(second["fill_eligibility_error"], "no eligibility until after D2 close")
        self.assertEqual(second["proposals"], {"B": "BUY"})
        self.assertEqual(third["positions"], {"B": 50})

    def test_missing_mark_does_not_value_a_holding_or_trade_through_uncertainty(self):
        monitor = FixtureMonitor()
        del monitor.prices[D3]["A"]
        _, _, missing, restored = replay(monitor, end=D4)
        self.assertIsNone(missing["nav"])
        self.assertEqual(missing["positions"], {"A": 90})
        self.assertEqual(missing["proposals"], {})
        self.assertFalse(missing["fills"])
        self.assertEqual(restored["positions"], {"A": 90})
        self.assertEqual(restored["nav"], 1180)

    def test_split_dividend_and_unknown_on_inventory_stop_before_valuation(self):
        for flag in ("split", "dividend", None):
            with self.subTest(flag=flag):
                monitor = FixtureMonitor()
                if flag is None:
                    del monitor.events[D3]["A"]
                else:
                    monitor.events[D3]["A"] = flag
                with self.assertRaisesRegex(ValueError, "corporate action for holding A"):
                    replay(monitor)

    def test_pending_order_is_canceled_if_corporate_action_is_unverified(self):
        monitor = FixtureMonitor()
        del monitor.events[D2]["A"]
        monitor.blocked.add(D2)
        _, second, last = replay(monitor)
        self.assertFalse(second["fills"])
        self.assertEqual(second["skipped"][0]["symbol"], "A")
        self.assertEqual(second["reason"], "missing history")
        self.assertFalse(last["fills"])

    def test_missing_calendar_day_never_delays_a_fill_or_skips_inventory_actions(self):
        monitor = FixtureMonitor()
        monitor.archive_days.remove(D2)
        self.assertEqual(replay(monitor)[1]["skipped"][0]["reason"], "missed_session")
        monitor = FixtureMonitor()
        monitor.archive_days.remove(D3)
        with self.assertRaisesRegex(ValueError, "missing session"):
            replay(monitor, end=D4)

    def test_live_source_and_inverted_range_rejected(self):
        monitor = FixtureMonitor()
        monitor.mode = "live"
        with self.assertRaisesRegex(ValueError, "archived"):
            replay(monitor)
        monitor.mode = "replay"
        with self.assertRaisesRegex(ValueError, "ordered session"):
            list(run_paper(monitor, D3, D1, initial_cash=10, fee_bps=1, slippage_bps=1))

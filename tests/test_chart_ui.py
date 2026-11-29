"""Desktop controls against a read-only monitor without market credentials."""
import asyncio
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ui.chart_engine_page import build_chart_page


def snapshot(mode="replay", count=1, expires_in=3600):
    now = datetime.now(UTC)
    return {
        "as_of": now.isoformat(), "valid_until": (now + timedelta(seconds=expires_in)).isoformat(),
        "universe_count": count, "scored_count": count, "mode": mode, "status": "ready",
        "message": "", "rows": [
            {"symbol": f"T{i:02}", "score": 90 - i, "action": "BUY" if i == 0 else "WATCH",
             "price": 101, "chart": [98.5, 99.5, 101], "reason": ""}
            for i in range(count)
        ],
    }


class ChartDesktopTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.dict(os.environ, {"TRADEGEN_CHART_CONFIG": "monitor.json"}):
            self.view = build_chart_page(MagicMock())
        self.monitor = MagicMock(refresh_interval=60)
        self.factory = patch("ui.chart_engine_page.ChartMonitor.from_config", return_value=self.monitor)
        self.factory.start()
        self.addCleanup(self.factory.stop)

    async def asyncSetUp(self):
        # Use an owned pool so fixture shutdown can join it without the loop.
        executor = ThreadPoolExecutor(max_workers=2)
        self.addCleanup(executor.shutdown)

        async def dispatch(fn, *args):
            return await asyncio.get_running_loop().run_in_executor(executor, fn, *args)

        offload = patch("ui.chart_engine_page.asyncio.to_thread", dispatch)
        offload.start()
        self.addCleanup(offload.stop)

    async def asyncTearDown(self):
        task = self.view._task
        if task:
            await self.view.stop.on_click(None)
            await self.until(task.done)
            await task

    async def until(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.01)

    async def test_replay_rank_pages_chart_and_refresh(self):
        first = snapshot(count=23)
        first["book_basis"] = "빈 가상 계좌"
        first["rows"][0]["indicators"] = {"rsi": 63.5, "macd": 88}
        first["rows"][0]["chart_dates"] = ["2026-11-18", "2026-11-19", "2026-11-20"]
        first["rows"][0]["price_as_of"] = first["as_of"]
        partial = snapshot()
        partial.update(status="incomplete", scored_count=0)
        self.monitor.refresh.side_effect = [first, partial]
        self.assertFalse(self.view.results.visible)
        self.assertEqual(self.view.path.value, "monitor.json")
        await self.view.start.on_click(None)
        await self.until(lambda: self.view.results.visible)
        self.assertIn("기록 재생", self.view.status.value)
        self.assertIn("T00 매수 검토", self.view.proposals.value)
        self.assertIn("빈 가상 계좌", self.view.proposals.value)
        self.assertIn("RSI 신호 63.5", self.view.indicators.value)
        self.assertIn("2026-11-18 ~ 2026-11-20", self.view.prices.value)
        self.assertIn(first["as_of"], self.view.prices.value)
        self.assertEqual(len(self.view.grid.rows), 20)
        self.assertTrue(self.view.canvas.shapes)
        await self.view.following.on_click(None)
        self.assertEqual(len(self.view.grid.rows), 3)
        button = self.view.grid.rows[0].cells[1].content
        await button.on_click(SimpleNamespace(control=button))
        self.assertIn("T20", self.view.prices.value)
        await self.view.refresh.on_click(None)
        await self.until(lambda: "불완전" in self.view.status.value)
        self.assertNotIn("매수", self.view.proposals.value)
        self.assertEqual(self.view.grid.rows[0].cells[2].content, "—")

    async def test_expired_live_snapshot_is_never_a_current_proposal(self):
        self.monitor.refresh.return_value = snapshot(mode="toss", expires_in=-1)
        await self.view.start.on_click(None)
        await self.until(lambda: "유효기간" in self.view.status.value)
        self.assertFalse(self.view.results.visible)
        self.assertFalse(self.view.proposals.value)

    async def test_price_expiry_clears_visible_proposals_before_a_slow_refresh(self):
        entered = threading.Event()
        release = threading.Event()
        original = snapshot(mode="toss", expires_in=0.25)

        def fetch():
            if self.monitor.refresh.call_count == 1:
                return original
            entered.set()
            release.wait(3)
            return snapshot(mode="toss", expires_in=-1)

        self.monitor.refresh.side_effect = fetch
        await self.view.start.on_click(None)
        await self.until(lambda: "매수 검토" in self.view.proposals.value)
        await self.until(entered.is_set)
        self.assertFalse(self.view.results.visible)
        self.assertFalse(self.view.proposals.value)
        release.set()

    async def test_stop_during_fetch_suppresses_response_and_overlapping_sessions(self):
        release = threading.Event()
        entered = threading.Event()

        def fetch():
            entered.set()
            release.wait(3)
            return snapshot()

        self.monitor.refresh.side_effect = fetch
        await self.view.start.on_click(None)
        await self.until(entered.is_set)
        task = self.view._task
        await self.view.stop.on_click(None)
        await self.view.start.on_click(None)
        self.assertIs(self.view._task, task)
        release.set()
        await self.until(task.done)
        await task
        self.assertFalse(self.view.results.visible)
        self.assertFalse(self.view.start.disabled)
        self.assertEqual(self.monitor.refresh.call_count, 1)
        self.assertFalse(self.view.proposals.value)


if __name__ == "__main__":
    unittest.main()

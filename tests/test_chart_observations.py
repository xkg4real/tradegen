import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from chart_engine.observations import read_observation, write_observation


def row(symbol, score):
    return {"symbol": symbol, "score": score, "price": 100, "chart": [95, 98, 100],
            "chart_dates": ["2025-01-02", "2025-01-03", "2025-01-06"],
            "indicators": {"rsi": 50, "momentum": score}, "action": "SECRET_INTENT",
            "owner": "PRIVATE_NAME", "price_as_of": "2025-01-06T10:00:03-05:00"}


def snapshot(mode="toss"):
    return {"as_of": "2025-01-06T15:00:04Z", "mode": mode, "status": "ready",
            "rows": [row("Z", 55), row("A", 55), row("B", 50)], "universe_count": 3,
            "scored_count": 3, "account": "PRIVATE_NUMBER", "message": "PRIVATE_MESSAGE"}


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def read(self, path):
        return read_observation(path, as_of=datetime.now(timezone.utc))

    def test_formula_weights_and_safe_quote_quality_labels(self):
        data = snapshot()
        data.update(formula_version="quantgen-cross-sectional-v1", weights={"rsi": 0, "macd": 1.25})
        data["rows"][0]["reason"] = "당일 마지막 체결 · 매매 보류"
        data["rows"][1]["reason"] = "당일 체결가 미확인"
        data["rows"][2]["reason"] = "토스 시세 API 미지원 표기"
        archived = self.read(write_observation(self.folder, data))
        self.assertEqual(archived["formula_version"], data["formula_version"])
        self.assertEqual(archived["weights"], data["weights"])
        self.assertEqual({row["reason"] for row in archived["rows"]},
                         {"last_session_trade_only", "missing_session_trade", "unsupported_query_symbol"})
        for bad in ({"rsi": -1}, {"rsi": 0}, {"private": 0.5}, {"macd": "secret"},
                    {"trend50": float("nan")}):
            with self.assertRaisesRegex(ValueError, "formula"):
                write_observation(self.folder, dict(data, weights=bad))
        with self.assertRaisesRegex(ValueError, "formula"):
            write_observation(self.folder, dict(data, formula_version="undocumented version"))

    def test_ready_allows_only_explicit_verified_new_listing_warmup(self):
        data = snapshot()
        unranked = {"symbol": "NEW", "score": None, "warmup": True,
                    "reason": "신규 상장 · 200거래일 미경과"}
        data["rows"].append(unranked)
        data["universe_count"] = 4
        archived = self.read(write_observation(self.folder, data))
        self.assertEqual((archived["warmup_count"], archived["scored_count"]), (1, 3))
        new = next(row for row in archived["rows"] if row["symbol"] == "NEW")
        self.assertIsNone(new["score"])
        self.assertIsNone(new["rank"])
        for warmup, reason in [(True, "unknown"), (False, "신규 상장 · 200거래일 미경과")]:
            unranked.update(warmup=warmup, reason=reason)
            with self.assertRaisesRegex(ValueError, "coverage"):
                write_observation(self.folder, data)

    def test_capture_uses_allowlist_and_keeps_ties_source_time_and_indicator_ranks(self):
        data = snapshot()
        data["rows"][0]["indicators"]["secret"] = "PRIVATE_TOKEN"
        path = write_observation(self.folder, data)
        observation = self.read(path)
        self.assertEqual(path.relative_to(self.folder).as_posix(), "toss/2025-01-06/150004.000000Z.jsonl")
        self.assertEqual(observation["price_kind"], "intraday_last_trade")
        by = {r["symbol"]: r for r in observation["rows"]}
        self.assertEqual([by[k]["rank"] for k in ("Z", "A", "B")], [1, 1, 3])
        self.assertEqual(by["Z"]["chart_dates"], ["2025-01-02", "2025-01-03", "2025-01-06"])
        self.assertEqual(by["Z"]["price_as_of"], "2025-01-06T15:00:03+00:00")
        self.assertEqual(by["Z"]["indicators"], {"rsi": 50, "momentum": 55})
        for private in ("PRIVATE", "SECRET", "action", "account", "message"):
            self.assertNotIn(private, path.read_text())

    def test_duplicates_are_idempotent_and_conflicts_preserve_original(self):
        data = snapshot()
        with ThreadPoolExecutor(max_workers=6) as pool:
            files = list(pool.map(lambda _: write_observation(self.folder, data), range(12)))
        self.assertEqual(len(set(files)), 1)
        path = files[0]
        old = path.read_bytes()
        data["rows"][0]["score"] = 56
        with self.assertRaises(FileExistsError):
            write_observation(self.folder, data)
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_cutoff_rejects_reconstructed_replay_until_its_actual_capture_time(self):
        live = write_observation(self.folder, snapshot())
        replay = write_observation(self.folder, snapshot("replay"))
        self.assertNotEqual(live, replay)
        self.assertEqual(self.read(replay)["price_kind"], "finalized_daily_close")
        with self.assertRaisesRegex(ValueError, "not available"):
            read_observation(replay, as_of=datetime(2025, 1, 6, 15, 1, tzinfo=timezone.utc))

    def test_incomplete_observation_redacts_future_source_and_counts_unrepresented_rows(self):
        data = snapshot()
        data.update(status="incomplete", scored_count=0, rows=[
            {"symbol": "B", "score": None, "price_as_of": "2025-01-06T15:00:05Z",
             "price": 8000, "chart": [7000], "reason": "PRIVATE_STUFF"},
            {"symbol": "Z", "score": None, "price": 123, "chart": [10],
             "reason": "최근 체결가 미확인"}])
        observation = self.read(write_observation(self.folder, data))
        self.assertEqual([observation[x] for x in ("universe_count", "reported_count", "scored_count")], [3, 2, 0])
        b, z = observation["rows"]
        self.assertEqual((b["reason"], b["chart"], b["price"], b["rank"]),
                         ("source_time_after_cutoff", [], None, None))
        self.assertEqual((z["price"], z["reason"]), (None, "missing_fresh_trade"))

    def test_missing_time_or_future_scored_row_never_published(self):
        for at in (None, "2025-01-06T15:01:00Z"):
            data = snapshot()
            data["rows"][0]["price_as_of"] = at
            with self.assertRaises(ValueError):
                write_observation(self.folder, data)
        self.assertEqual(list(self.folder.rglob("*.jsonl")), [])

    def test_future_or_misaligned_chart_dates_are_never_published(self):
        for days in (["2025-01-06"], ["2025-01-06", "2025-01-02", "2025-01-03"],
                     ["2025-01-02", "2025-01-03", "2025-01-07"]):
            data = snapshot()
            data["rows"][0]["chart_dates"] = days
            with self.assertRaisesRegex(ValueError, "chart dates"):
                write_observation(self.folder, data)
        self.assertFalse(list(self.folder.rglob("*.jsonl")))

    def test_failed_atomic_publication_removes_unfinished_file(self):
        publish = "os.rename" if os.name == "nt" else "os.link"
        with patch(publish, side_effect=OSError("disk")), self.assertRaises(OSError):
            write_observation(self.folder, snapshot())
        self.assertFalse(any(p.is_file() for p in self.folder.rglob("*")))

    def test_truncation_and_future_price_in_tampered_capture_are_rejected(self):
        path = write_observation(self.folder, snapshot())
        lines = path.read_text().splitlines()
        path.write_text("\n".join(lines[:-1]) + "\n")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.read(path)
        last = json.loads(lines[-1])
        last["price_as_of"] = "2026-01-06T15:00:04Z"
        path.write_text("\n".join([*lines[:-1], json.dumps(last)]) + "\n")
        with self.assertRaisesRegex(ValueError, "future source"):
            self.read(path)


if __name__ == "__main__":
    unittest.main()

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from chart_engine.book import read_book


class ChartBookTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "book.json"
        self.when = datetime(2026, 11, 27, 15, tzinfo=timezone.utc)
        self.book = {
            "schema_version": 1, "source": "owner reconciled local export", "complete": True,
            "observed_at": self.when.isoformat(), "expires_at": (self.when + timedelta(minutes=10)).isoformat(),
            "positions": [],
        }

    def save(self):
        self.path.write_text(json.dumps(self.book), encoding="utf-8-sig")

    @staticmethod
    def row(symbol, strategy=False, personal=False, blocked=False):
        return {"symbol": symbol, "strategy_held": strategy, "personal_held": personal, "blocked": blocked}

    def test_partitions_owned_personal_locked_mixed_and_unheld_symbols(self):
        self.book["positions"] = [
            self.row("BRK.B", True), self.row("MSFT", personal=True), self.row("SOXL", True, blocked=True),
            self.row("AAPL", True, True), self.row("SOXS", blocked=True),
        ]
        self.save()
        held, protected, expiry = read_book(self.path, self.when)
        self.assertEqual(held, {"BRK.B", "SOXL", "AAPL"})
        self.assertEqual(protected, {"MSFT", "SOXL", "AAPL", "SOXS"})
        self.assertEqual(expiry, self.when + timedelta(minutes=10))

    def test_timezone_offsets_and_explicitly_attested_empty_positions(self):
        self.book["observed_at"] = "2026-11-28T00:00:00+09:00"
        self.save()
        self.assertEqual(read_book(self.path, self.when)[:2], (set(), set()))
        for when in (self.when - timedelta(microseconds=1), self.when + timedelta(minutes=10),
                     self.when.replace(tzinfo=None)):
            with self.subTest(when=when), self.assertRaises(ValueError):
                read_book(self.path, when)

    def test_expired_inverted_naive_and_incomplete_windows_fail(self):
        for field, value in (("expires_at", self.when.isoformat()), ("expires_at", "bad"),
                             ("observed_at", "2026-11-27T10:00:00"), ("complete", 1),
                             ("source", " \t"), ("schema_version", True), ("positions", None)):
            with self.subTest(field=field, value=value):
                original = self.book[field]
                self.book[field] = value
                self.save()
                with self.assertRaises(ValueError):
                    read_book(self.path, self.when)
                self.book[field] = original

    def test_missing_or_unexpected_fields_and_duplicate_keys_or_symbols_fail(self):
        row = self.row("AAPL", True)
        for rows in [
            [row, row.copy()], [row | {"symbol": "aapl"}], [row | {"blocked": 0}],
            [{"symbol": "AAPL", "strategy_held": True}], [row | {"misspelt_lock": True}],
        ]:
            with self.subTest(rows=rows):
                self.book["positions"] = rows
                self.save()
                with self.assertRaises(ValueError):
                    read_book(self.path, self.when)
        self.book["positions"] = [row]
        self.path.write_text(json.dumps(self.book).replace('"blocked":', '"blocked": true,"blocked":'))
        with self.assertRaises(ValueError):
            read_book(self.path, self.when)
        del self.book["positions"]
        self.save()
        with self.assertRaises(ValueError):
            read_book(self.path, self.when)

    def test_missing_and_invalid_files_never_mean_empty_account(self):
        with self.assertRaises(ValueError):
            read_book(self.path, self.when)
        for raw in (b"{}", b"null", b"{", b"\xff"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.path.write_bytes(raw)
                read_book(self.path, self.when)

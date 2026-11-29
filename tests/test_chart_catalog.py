import csv
from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from chart_engine.catalog import MARKETS, _write_new, build_universe, capture_toss
from chart_engine.universe import select_universe, warming_symbols


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = datetime(2026, 11, 25, 16, tzinfo=timezone.utc)
        self.earlier = "2026-11-25T14:00:00+00:00"
        self.until = "2026-11-25T21:00:00+00:00"
        self.scope = {
            "schema_version": 1, "complete": True, "evidence": "test fixture only",
            "known_at": self.earlier, "valid_from": self.earlier, "valid_until": self.until,
            "previous_session_close": "2026-11-24T21:00:00Z", "nyse_mode": "certified_top200",
            "expected_counts": {"nasdaq100": 1, "sp500": 2, "nyse": 200, "relations": 2},
        }
        self.dump("scope", self.scope)
        self.capture = {
            "schema_version": 1, "started_at": self.earlier, "known_at": self.earlier,
            "markets": {"NYSE": ["T1", "T2"], "NASDAQ": ["CHIP"], "AMEX": [],
                        "US_ETC": ["UPETF", "DOWNETF"]},
        }
        self.dump("toss", self.capture)
        self.write("listings", ["symbol", "kind", "listing_country", "mic", "industry"], [
            *[[f"T{i}", "stock", "US", "XNYS", ""] for i in range(1, 201)],
            ["CHIP", "stock", "US", "XNAS", "chips"],
            ["UPETF", "etf", "US", "ARCX", ""], ["DOWNETF", "etf", "US", "ARCX", ""],
        ])
        self.write("nyse", ["symbol", "nyse_rank"], [[f"T{i}", i] for i in range(1, 201)])
        self.write("nasdaq100", ["symbol"], [["CHIP"]])
        self.write("sp500", ["symbol"], [["CHIP"], ["T1"]])
        self.write("relations", ["symbol", "kind", "target", "evidence"], [
            ["UPETF", "industry", "chips", "test issuer A"],
            ["DOWNETF", "industry", "chips", "test issuer B"],
        ])
        self.acct(["CHIP", "true", "false"], ["DOWNETF", "true", "false"],
                  ["T2", "true", "unknown"], ["UPETF", "true", "true"],
                  ["T4", "true", "false"])

    def dump(self, name, data):
        (self.root / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

    def write(self, name, fields, rows):
        with (self.root / f"{name}.csv").open("w", newline="", encoding="utf-8") as out:
            writer = csv.writer(out)
            writer.writerow(fields)
            writer.writerows(rows)

    def acct(self, *rows):
        self.write("account", ["symbol", "tradable", "deposit_required", "known_at", "valid_from",
                               "valid_until", "evidence"],
                   [r + [self.earlier, self.earlier, self.until, "test account confirmation"] for r in rows])

    def test_bulk_join_and_denials(self):
        manifest = build_universe(self.root, self.now)
        self.assertEqual(("CHIP", "DOWNETF"), select_universe(manifest, self.now))
        self.assertEqual(203, len(manifest["instruments"]))
        self.assertEqual(len(manifest["source_sha256"]), 8)
        self.assertEqual(["NASDAQ100", "SP500"], manifest["instruments"][0]["groups"])

    def test_expired_or_future_permission(self):
        self.write("account", ["symbol", "tradable", "deposit_required", "known_at", "valid_from",
                               "valid_until", "evidence"], [
            ["CHIP", "true", "false", "2026-11-25T17:00:00Z", self.earlier, self.until, "later"],
            ["T2", "true", "false", self.earlier, self.earlier, "2026-11-25T16:00:00Z", "expired"],
        ])
        manifest = build_universe(self.root, self.now)
        self.assertEqual((), select_universe(manifest, self.now))
        self.assertEqual(("CHIP",), select_universe(manifest, datetime(2026, 11, 25, 18, tzinfo=timezone.utc)))

    def test_capture_receipt_sets_first_possible_manifest_use(self):
        self.dump("toss", {**self.capture, "known_at": "2026-11-25T15:30:00Z"})
        manifest = build_universe(self.root, self.now)
        earlier = datetime(2026, 11, 25, 15, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            select_universe(manifest, earlier)
        self.assertEqual(("CHIP", "DOWNETF"), select_universe(manifest, self.now))

    def listing_onset(self, symbol, first, evidence):
        path = self.root / "listings.csv"
        with path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle))
        # Replace the optional columns to reuse the same master for invalid cases.
        self.write("listings", rows[0][:5] + ["first_session", "listing_evidence"],
                   [r[:5] + ([first, evidence] if r[0] == symbol else ["", ""]) for r in rows[1:]])

    def test_first_session_proof_warms_only_after_window_start(self):
        self.listing_onset("DOWNETF", "2026-11-24", "fixture/launch-release")
        manifest = build_universe(self.root, self.now)
        eligible = select_universe(manifest, self.now)
        self.assertEqual(set(eligible), {"CHIP", "DOWNETF"})
        day = self.now.date()
        self.assertEqual(warming_symbols(manifest, eligible, date(2026, 11, 23), day), {"DOWNETF"})
        self.assertEqual(warming_symbols(manifest, eligible, date(2026, 11, 24), day), set())
        self.assertEqual(warming_symbols(manifest, ["CHIP"], date(2026, 11, 23), day), set())

    def test_invalid_first_session_proof_cannot_disguise_missing_bars(self):
        for first, evidence in [("2026-11-24", ""), ("", "cert"), ("20261124", "cert"),
                                ("2026-11-27", "cert"), ("2026-11-31", "cert")]:
            with self.subTest(first=first, evidence=evidence):
                self.listing_onset("DOWNETF", first, evidence)
                with self.assertRaisesRegex(ValueError, "first_session"):
                    build_universe(self.root, self.now)
        self.listing_onset("DOWNETF", "2026-11-22", "cert")
        manifest = build_universe(self.root, self.now)
        with self.assertRaisesRegex(ValueError, "US exchange session"):
            warming_symbols(manifest, ["DOWNETF"], date(2026, 11, 20), self.now.date())

    def test_stale_or_future_broker_catalog_rejected(self):
        for day in ("24", "26"):
            with self.subTest(day=day):
                stamp = f"2026-11-{day}T14:00:00Z"
                self.dump("toss", {**self.capture, "known_at": stamp, "started_at": stamp})
                with self.assertRaisesRegex(ValueError, "Toss capture"):
                    build_universe(self.root, self.now)

    def test_partial_or_ambiguous_broker_data_rejected(self):
        for markets in ({"NYSE": ["T1"]}, {**self.capture["markets"], "NYSE": ["CHIP"]}):
            self.dump("toss", {**self.capture, "markets": markets})
            with self.assertRaisesRegex(ValueError, "Toss"):
                build_universe(self.root, self.now)

    def test_truncated_constituents_rejected(self):
        self.write("sp500", ["symbol"], [["CHIP"]])
        with self.assertRaisesRegex(ValueError, "source count"):
            build_universe(self.root, self.now)

    def test_unmappable_security_rejected(self):
        self.write("sp500", ["symbol"], [["CHIP"], ["RENAMED"]])
        with self.assertRaisesRegex(ValueError, "missing US"):
            build_universe(self.root, self.now)

    def test_before_toss_filter_all_caps_mode_validates_whole_nyse(self):
        self.scope["nyse_mode"] = "all_primary_caps"
        self.dump("scope", self.scope)
        self.write("nyse", ["symbol", "prior_cap_usd"], [[f"T{i}", i] for i in range(1, 201)])
        self.assertEqual(("CHIP", "DOWNETF"), select_universe(build_universe(self.root, self.now), self.now))
        self.write("nyse", ["symbol", "prior_cap_usd"], [[f"T{i}", i] for i in range(2, 202)])
        with self.assertRaisesRegex(ValueError, "all NYSE"):
            build_universe(self.root, self.now)

    def test_capture_all_markets_and_no_archive_overwrite(self):
        markets = self.capture["markets"]
        calls = []

        class Client:
            def active_market_symbols(self, market):
                calls.append(market)
                return markets[market]

        fresh = capture_toss(Client())
        self.assertEqual(list(MARKETS), calls)
        self.assertEqual(markets, fresh["markets"])
        dest = self.root / "new.json"
        _write_new(dest, fresh)
        with self.assertRaises(FileExistsError):
            _write_new(dest, {"replacement": True})
        self.assertEqual(fresh, json.loads(dest.read_bytes()))

"""Point-in-time universe boundary tests with synthetic listings and receipts."""
from datetime import datetime, timezone
from unittest import TestCase

from chart_engine.universe import select_universe


_AS_OF = datetime(2025, 1, 6, 15, tzinfo=timezone.utc)
_WINDOW = {"known_at": "2025-01-06T13:00:00Z", "valid_from": "2025-01-06T14:30:00Z",
           "valid_until": "2025-01-06T21:00:00Z"}
_TOSS = {**_WINDOW, "evidence": "fixture/account-eligibility", "tradable": True, "deposit_required": False}


def stock(symbol, mic="XNAS", **fields):
    return {"symbol": symbol, "kind": "stock", "listing_country": "US", "mic": mic, **fields}


def etf(symbol, relation_type, target, **fields):
    return {"symbol": symbol, "kind": "etf", "listing_country": "US", "mic": "ARCX",
            "toss": _TOSS, "relation": {"kind": relation_type, "target": target,
                                       "evidence": "fixture/product-objective"}, **fields}


def certified(*additional):
    ranks = [stock(f"N{i}", "XNYS", nyse_rank=i) for i in range(1, 201)]
    return {"schema_version": 1, "complete": True, "evidence": "fixture/scope", **_WINDOW,
            "previous_session_close": "2025-01-03T21:00:00Z", "nyse_mode": "certified_top200",
            "instruments": ranks + list(additional)}


class UniverseTests(TestCase):
    def test_indices_and_related_products_form_one_deduplicated_broker_universe(self):
        universe = certified(
            stock("DUAL", groups=["SP500"], sector="Technology", industry="Semiconductors", toss=_TOSS),
            stock("DUAL", groups=["NASDAQ100"], sector="Technology", industry="Semiconductors", toss=_TOSS),
            stock("OUTSIDE", toss=_TOSS),
            etf("SOXS", "industry", "Semiconductors", leverage=-3),
            etf("SOXL", "industry", "Semiconductors", leverage=3),
            etf("SECTOR", "sector", "Technology"),
            etf("TRACK", "stock", "N1"),
            etf("BROADX", "index", "SP500"),
            etf("OUTFUND", "stock", "OUTSIDE"),
            etf("ALIEN", "index", "KOSPI200"),
            etf("FOREIGN", "index", "SP500", listing_country="KR"),
            etf("OTCF", "index", "SP500", mic="OTCM"),
            etf("UNDOCUMENTED", "index", "SP500", relation={"kind": "index", "target": "SP500"}),
            etf("NOTAFUND", "index", "SP500", kind="etn"))
        self.assertEqual(select_universe(universe, _AS_OF),
                         ("BROADX", "DUAL", "SECTOR", "SOXL", "SOXS", "TRACK"))

    def test_previous_session_caps_not_account_access_determine_nyse_top_200(self):
        # 199 larger listings cannot be traded. Exactly tied 200th and 201st
        # listings are both available. The inverted input order cannot decide the tie.
        primary = [stock(f"BIG{i}", "XNYS", prior_cap_usd=i+2) for i in range(199)]
        primary += [stock("ZZZ", "XNYS", prior_cap_usd="1.0", toss=_TOSS),
                    stock("AAA", "XNYS", prior_cap_usd="1", toss=_TOSS)]
        universe = certified()
        universe.update(nyse_mode="all_primary_caps", instruments=primary)
        self.assertEqual(select_universe(universe, _AS_OF), ("AAA",))
        # An independent S&P membership still counts beyond the NYSE cutoff.
        primary[-2]["groups"] = ["SP500"]
        self.assertEqual(select_universe(universe, _AS_OF), ("AAA", "ZZZ"))
        primary[0].pop("prior_cap_usd")
        with self.assertRaisesRegex(ValueError, "capitalization"):
            select_universe(universe, _AS_OF)

    def test_toss_unknown_deposit_restrictions_and_evidence_window_fail_closed(self):
        rows = [stock("OK", groups=["SP500"], toss=_TOSS), stock("NOINFO", groups=["SP500"])]
        unusable = [{"tradable": False}, {"tradable": 1}, {"deposit_required": True}, {"deposit_required": 0},
                    {"known_at": "2025-01-06T15:00:01Z"}, {"valid_until": "2025-01-06T15:00:00Z"},
                    {"valid_from": "2025-01-06T15:00:01Z"}, {"known_at": "2025-01-06T14:00:00"},
                    {"evidence": " "}]
        rows.extend(stock(f"BAD{i}", groups=["SP500"], toss={**_TOSS, **change})
                    for i, change in enumerate(unusable))
        self.assertEqual(select_universe(certified(*rows), _AS_OF), ("OK",))

    def test_rejects_unusable_scope_as_a_whole(self):
        for change in [
            {"complete": False}, {"complete": 1}, {"schema_version": True}, {"evidence": ""},
            {"known_at": "2025-01-06T15:00:01Z"}, {"valid_from": "2025-01-06T15:00:01Z"},
            {"valid_until": "2025-01-06T15:00:00Z"}, {"valid_until": "2025-01-10T21:00:00Z"},
            {"previous_session_close": "2025-01-06T15:00:00Z"},
            {"previous_session_close": "2025-01-03T21:00:00"}, {"nyse_mode": "unspecified"}
        ]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                select_universe({**certified(), **change}, _AS_OF)
        with self.assertRaisesRegex(ValueError, "timezone"):
            select_universe(certified(), _AS_OF.replace(tzinfo=None))

    def test_refuses_corrupt_or_incomplete_nyse_rank_evidence(self):
        for change in [{"nyse_rank": None}, {"nyse_rank": 2}, {"nyse_rank": True},
                       {"nyse_rank": 201}, {"mic": "XNAS"}, {"kind": "etf"}]:
            universe = certified()
            universe["instruments"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                select_universe(universe, _AS_OF)
        universe = certified()
        universe["instruments"].pop()
        with self.assertRaises(ValueError):
            select_universe(universe, _AS_OF)

    def test_refuses_conflicting_same_symbol_rows(self):
        first = stock("DUAL", groups=["SP500"], toss=_TOSS)
        second = stock("DUAL", groups=["NASDAQ100"], toss={**_TOSS, "deposit_required": 0})
        with self.assertRaisesRegex(ValueError, "conflicting"):
            select_universe(certified(first, second), _AS_OF)

import io
import json
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from chart_engine.toss import Quote, TossClient, TossDataError, TossSymbolNotFound, is_request_symbol


class Reply(io.BytesIO):
    def __init__(self, payload, headers=None):
        super().__init__(json.dumps(payload).encode())
        self.headers = headers or {}


def http_error(code, headers=None):
    return HTTPError("", code, "", headers or {}, None)


def candle(day, close, offset="-05:00"):
    return {"timestamp": day + "T00:00:00" + offset, "currency": "USD", "closePrice": close}


def prices(*rows):
    return Reply({"result": list(rows)})


def price(symbol, stamp="2025-01-29T15:34:42-05:00"):
    return {"symbol": symbol, "timestamp": stamp, "currency": "USD", "lastPrice": "42.13"}


def oauth(token):
    return Reply({"access_token": token, "token_type": "Bearer", "expires_in": 3600})


class TossTests(unittest.TestCase):
    def setUp(self):
        self.client = TossClient(access_token="fixture")
        self.open = self.enterContext(patch.object(self.client._opener, "open"))
        self.sleep = self.enterContext(patch("chart_engine.toss.time.sleep"))

    @property
    def requests(self):
        return [args[0][0] for args in self.open.call_args_list]

    def query(self, index):
        return parse_qs(urlsplit(self.requests[index].full_url).query)

    def test_adjusted_us_days_and_inclusive_pagination(self):
        newest, middle, oldest = [candle(f"2025-01-{day}", close) for day, close in
                                  [(28, "101.5"), (27, "100.00"), (24, "98.25")]]
        self.open.side_effect = [
            Reply({"result": {"candles": [newest, middle], "nextBefore": middle["timestamp"]}}),
            Reply({"result": {"candles": [middle, oldest], "nextBefore": None}})]
        actual = self.client.daily_closes("BRK.B", date(2025, 1, 29), 3)
        self.assertEqual(list(actual.items()), [(date(2025, 1, 24), 98.25),
                         (date(2025, 1, 27), 100.0), (date(2025, 1, 28), 101.5)])
        self.assertEqual(self.query(0), {"symbol": ["BRK.B"], "interval": ["1d"],
                         "adjusted": ["true"], "count": ["3"], "before": ["2025-01-28T23:59:59-05:00"]})
        self.assertEqual(self.query(1)["before"], [middle["timestamp"]])
        self.assertEqual(self.query(1)["count"], ["2"])

    def test_count_cap_and_short_history(self):
        self.open.return_value = Reply({"result": {"candles": [candle("2025-07-21", 1, "-04:00")]}})
        self.assertEqual(self.client.daily_closes("NEW", date(2025, 7, 22), 300),
                         {date(2025, 7, 21): 1})
        self.assertEqual(self.query(0)["count"], ["200"])
        self.assertEqual(self.query(0)["before"], ["2025-07-21T23:59:59-04:00"])

    def test_candle_bad_time_source_order_and_adjustment_conflict(self):
        valid = candle("2025-01-28", "100")
        older = candle("2025-01-27", "99")
        for rows in ([candle("2025-01-29", 1)], [dict(valid, timestamp="2025-01-28")],
                     [dict(valid, currency="KRW")], [dict(valid, closePrice="NaN")],
                     [older, valid], [valid, valid]):
            with self.subTest(rows=rows):
                self.open.return_value = Reply({"result": {"candles": rows}})
                with self.assertRaises(TossDataError):
                    self.client.daily_closes("EX", date(2025, 1, 29), 2)
        self.open.side_effect = [
            Reply({"result": {"candles": [valid], "nextBefore": valid["timestamp"]}}),
            Reply({"result": {"candles": [dict(valid, closePrice="50"), older]}})]
        with self.assertRaisesRegex(TossDataError, "Conflicting"):
            self.client.daily_closes("EX", date(2025, 1, 29), 3)

    def test_missing_chart_can_be_distinguished_from_connection_failure(self):
        self.open.side_effect = http_error(404)
        with self.assertRaises(TossSymbolNotFound):
            self.client.daily_closes("NEW", date(2025, 1, 29), 2)
        self.open.side_effect = http_error(403)
        with self.assertRaises(TossDataError) as issue:
            self.client.daily_closes("NEW", date(2025, 1, 29), 2)
        self.assertNotIsInstance(issue.exception, TossSymbolNotFound)

    def test_pagination_must_advance(self):
        valid = candle("2025-01-28", "100")
        data = {"result": {"candles": [valid], "nextBefore": valid["timestamp"]}}
        self.open.side_effect = [Reply(data), Reply(data)]
        with self.assertRaisesRegex(TossDataError, "progress"):
            self.client.daily_closes("EX", date(2025, 1, 29), 2)

    def test_price_batches_use_source_time_and_skip_missing_times(self):
        symbols = [f"T{i}" for i in range(201)]
        self.open.side_effect = [prices(price("T0"), price("T1", None)), prices(price("T200"))]
        quotes = self.client.quotes(symbols)
        expected = Quote(42.13, datetime(2025, 1, 29, 20, 34, 42, tzinfo=timezone.utc))
        self.assertEqual(quotes, {"T0": expected, "T200": expected})
        self.assertEqual(self.query(0)["symbols"][0].split(","), symbols[:200])
        self.assertEqual(self.query(1)["symbols"], ["T200"])

    def test_malformed_quotes_block_publication(self):
        for rows in ([price("B")], [price("A", None), price("A")], [price("A", "2025-01-29")],
                     [dict(price("A"), currency="KRW")], [dict(price("A"), lastPrice="-1")]):
            with self.subTest(rows=rows):
                self.open.return_value = prices(*rows)
                with self.assertRaises(TossDataError):
                    self.client.quotes(["A"])

    def test_active_catalog_market(self):
        self.open.return_value = Reply({"result": [{"symbol": "SOXL"}, {"symbol": "SOXS"}]})
        self.assertEqual(self.client.active_market_symbols("AMEX"), ["SOXL", "SOXS"])
        self.assertEqual(self.query(0), {"market": ["AMEX"], "status": ["ACTIVE"]})
        with self.assertRaises(TossDataError):
            self.client.active_market_symbols("KOSPI")
        self.assertEqual(self.open.call_count, 1)

    def test_catalog_spelling_is_preserved_and_unsupported_query_is_not_sent(self):
        self.open.side_effect = [Reply({"result": [{"symbol": "T/A"}, {"symbol": "T.B"}]}),
                                 prices(price("T.B"))]
        offered = self.client.active_market_symbols("NYSE")
        self.assertEqual(offered, ["T/A", "T.B"])
        self.assertEqual(set(self.client.quotes([s for s in offered if is_request_symbol(s)])), {"T.B"})
        self.assertEqual(self.query(1)["symbols"], ["T.B"])
        for invalid in ("T/A", "T//A", "/A", "B/", "T.-A"):
            with self.assertRaises(TossDataError):
                self.client.quotes([invalid])
        self.assertEqual(self.open.call_count, 2)

    def test_token_auth_reissue_and_reuse_without_account_access(self):
        client = TossClient(client_id="fixture-id", client_secret="fixture-secret")
        with patch.object(client._opener, "open", side_effect=[
            oauth("first"), http_error(401), oauth("second"), prices(), prices()
        ]) as transport:
            self.assertEqual(client.quotes(["A"]), {})
            self.assertEqual(client.quotes(["B"]), {})
        requests = [call.args[0] for call in transport.call_args_list]
        self.assertEqual([urlsplit(r.full_url).path for r in requests],
                         ["/oauth2/token", "/api/v1/prices", "/oauth2/token",
                          "/api/v1/prices", "/api/v1/prices"])
        self.assertEqual([r.get_method() for r in requests], ["POST", "GET", "POST", "GET", "GET"])
        self.assertEqual(parse_qs(requests[0].data.decode()), {
            "grant_type": ["client_credentials"], "client_id": ["fixture-id"],
            "client_secret": ["fixture-secret"]})
        self.assertEqual(requests[3].get_header("Authorization"), "Bearer second")
        self.assertNotIn("X-Tossinvest-Account", dict(requests[3].header_items()))

    def test_static_token_is_never_exchanged_and_cannot_leak_on_redirect(self):
        self.open.side_effect = http_error(401)
        with self.assertRaisesRegex(TossDataError, "token"):
            self.client.quotes(["A"])
        self.assertEqual(self.open.call_count, 1)
        from chart_engine.toss import _NoRedirect
        self.assertIsNone(_NoRedirect().redirect_request(
            self.requests[0], None, 302, "", {}, "https://example.org"))

    def test_429_retry_obeys_cooldown_and_stops_on_extended_wait(self):
        self.open.side_effect = [http_error(429, {"Retry-After": "2"}), prices(price("A"))]
        self.assertIn("A", self.client.quotes(["A"]))
        self.assertGreater(self.sleep.call_args.args[0], 1.9)
        self.open.side_effect = [http_error(429, {"Retry-After": "120"})]
        with self.assertRaisesRegex(TossDataError, "cooldown"):
            self.client.quotes(["A"])
        self.assertEqual(self.open.call_count, 3)

    def test_missing_credentials_or_bad_query_inputs_fail_before_requests(self):
        with patch.dict("os.environ", {}, clear=True), self.assertRaises(TossDataError):
            TossClient.from_env()
        for symbols in (["A", "A"], ["A,B"], "XYZ"):
            with self.assertRaises(TossDataError):
                self.client.quotes(symbols)
        self.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()

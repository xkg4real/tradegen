"""Read-only US charts from the official Toss Securities Open API (REST).

The prices endpoint returns the last trade's source time, possibly null. Snapshots
are not a tick stream. Daily bars requested today reflect today's adjustment
vintage; they are not an archive of what the broker published on an earlier day.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from http.client import HTTPException
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time as day_time, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

_BASE = "https://openapi.tossinvest.com"
_NY = ZoneInfo("America/New_York")
# Conservative per-client pacing, by the official API's independent rate groups.
_INTERVAL = {"/oauth2/token": 1, "/api/v1/candles": 0.1,
             "/api/v1/prices": 0.1, "/api/v1/stocks/all": 1.1}
# Preserve exact canonical class-share spelling in the catalog. The official
# chart/price query grammar accepts dots and hyphens, but does not accept '/'.
_CATALOG_SYMBOL = re.compile(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*", re.ASCII)
_REQUEST_SYMBOL = re.compile(r"[A-Z0-9]+(?:[.-][A-Z0-9]+)*", re.ASCII)


def is_request_symbol(symbol: object) -> bool:
    return isinstance(symbol, str) and _REQUEST_SYMBOL.fullmatch(symbol) is not None


class TossDataError(ValueError):
    """An incomplete request or a response that cannot support the chart."""


@dataclass(frozen=True)
class Quote:
    price: float
    as_of: datetime


class TossSymbolNotFound(TossDataError):
    """The broker has no chart for this symbol."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _symbol(value: str) -> str:
    if not is_request_symbol(value):
        raise TossDataError("Invalid US chart symbol")
    return value


def _timestamp(value: object) -> datetime:
    try:
        if not isinstance(value, str):
            raise ValueError
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if timestamp.utcoffset() is None:
            raise ValueError
        return timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise TossDataError("Expected a timezone-aware broker timestamp") from None


def _usd_price(row: dict, field: str) -> float:
    value = row.get(field)
    if row.get("currency") != "USD" or isinstance(value, bool):
        raise TossDataError("Expected a USD-denominated price")
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        raise TossDataError("Invalid chart price") from None
    if not math.isfinite(price) or price <= 0:
        raise TossDataError("Invalid chart price")
    return price


def _rows(value: object) -> list:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise TossDataError("Invalid Toss response rows")
    return value


def _seconds(header: str | None, default: float) -> float:
    try:
        seconds = float(header)
    except (TypeError, ValueError, OverflowError):
        return default
    return seconds if math.isfinite(seconds) and seconds >= 0 else default


class TossClient:
    """One sequential market-data reader. No account or order endpoints."""

    def __init__(self, *, access_token: str = "", client_id: str = "", client_secret: str = ""):
        if not access_token and not (client_id and client_secret):
            raise TossDataError("Set TOSS_ACCESS_TOKEN or TOSS_CLIENT_ID and TOSS_CLIENT_SECRET")
        # Prefer an existing owner-managed token. Only one token may be valid per
        # client, so renewing it could invalidate another process's active token.
        self._managed = not access_token
        self._token = access_token
        self._client_id = client_id
        self._client_secret = client_secret
        self._expires = 0.0
        self._opener = build_opener(_NoRedirect())
        self._next_allowed: dict[str, float] = {}

    @classmethod
    def from_env(cls) -> TossClient:
        return cls(access_token=os.environ.get("TOSS_ACCESS_TOKEN", ""),
                   client_id=os.environ.get("TOSS_CLIENT_ID", ""),
                   client_secret=os.environ.get("TOSS_CLIENT_SECRET", ""))

    def _request(self, path: str, fields: dict, *, auth: bool = False):
        uri = _BASE + path
        headers = {"Accept": "application/json"}
        if auth:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            request = Request(uri, data=urlencode(fields).encode("ascii"), headers=headers)
        else:
            headers["Authorization"] = "Bearer " + self._token
            request = Request(uri + "?" + urlencode(fields), headers=headers)
        for attempt in range(3):
            wait = self._next_allowed.get(path, 0) - time.monotonic()
            if wait > 30:
                raise TossDataError("Toss rate limit requires a longer cooldown")
            if wait > 0:
                time.sleep(wait)
            self._next_allowed[path] = time.monotonic() + _INTERVAL[path]
            try:
                with self._opener.open(request, timeout=15) as response:
                    if response.headers.get("X-RateLimit-Remaining") == "0":
                        delay = _seconds(response.headers.get("X-RateLimit-Reset"), _INTERVAL[path])
                        self._next_allowed[path] = time.monotonic() + max(delay, _INTERVAL[path])
                    payload = json.load(response)
            except HTTPError as error:
                status = error.code
                retry_after = _seconds(error.headers.get("Retry-After"), 2 ** attempt)
                error.close()
                if status == 429:
                    self._next_allowed[path] = time.monotonic() + max(_INTERVAL[path], retry_after)
                    if attempt < 2:
                        continue
                if status == 404 and path == "/api/v1/candles":
                    raise TossSymbolNotFound("Toss chart symbol not found") from None
                if status == 401 and not auth:
                    raise _TokenRejected("Toss rejected the access token") from None
                raise TossDataError(f"Toss returned HTTP {status} for {path}") from None
            except (URLError, HTTPException, OSError, ValueError) as error:
                raise TossDataError(f"Cannot read Toss {path} ({type(error).__name__})") from None
            if not isinstance(payload, dict) or (not auth and "result" not in payload):
                raise TossDataError(f"Invalid Toss response for {path}")
            return payload if auth else payload["result"]
        raise TossDataError("Toss rate limit exhausted")

    def _issue_token(self):
        issued = time.monotonic()
        result = self._request("/oauth2/token", {
            "grant_type": "client_credentials", "client_id": self._client_id,
            "client_secret": self._client_secret,
        }, auth=True)
        token, ttl = result.get("access_token"), result.get("expires_in")
        if (not isinstance(token, str) or not token or not isinstance(ttl, int)
                or isinstance(ttl, bool) or ttl <= 0
                or str(result.get("token_type")).lower() != "bearer"):
            raise TossDataError("Invalid Toss OAuth response")
        self._token = token
        self._expires = issued + ttl - min(60, ttl / 10)

    def _get(self, path: str, fields: dict):
        if self._managed and (not self._token or time.monotonic() >= self._expires):
            self._issue_token()
        try:
            return self._request(path, fields)
        except _TokenRejected:
            if not self._managed:
                raise
            self._issue_token()
            return self._request(path, fields)

    def active_market_symbols(self, market: str) -> list[str]:
        """Today's active Toss offerings, independent of account/deposit eligibility."""
        if market not in {"NASDAQ", "NYSE", "AMEX", "US_ETC"}:
            raise TossDataError("Expected a US market")
        rows = _rows(self._get("/api/v1/stocks/all", {"market": market, "status": "ACTIVE"}))
        symbols = [row.get("symbol") for row in rows]
        if not all(isinstance(s, str) and _CATALOG_SYMBOL.fullmatch(s) for s in symbols):
            raise TossDataError("Invalid US catalog symbol")
        if len(set(symbols)) != len(symbols):
            raise TossDataError("Duplicate symbol in Toss market catalog")
        return symbols

    def daily_closes(self, symbol: str, before: date, count: int) -> dict[date, float]:
        """Up to count adjusted USD closes, oldest first, strictly before the NY date."""
        _symbol(symbol)
        if type(before) is not date or before > datetime.now(_NY).date():
            raise TossDataError("Expected a US date through today")
        if type(count) is not int or count <= 0:
            raise TossDataError("count must be a positive integer")
        # The endpoint's timestamp bound is inclusive. A 1d label is local
        # midnight, not a completed-bar observation available at that instant.
        cutoff = datetime.combine(before, day_time.min, _NY) - timedelta(seconds=1)
        cursor = cutoff.isoformat()
        closes = {}
        while len(closes) < count:
            # Reserve room for an overlapping candle at the inclusive cursor.
            page = self._get("/api/v1/candles", {
                "symbol": symbol, "interval": "1d", "adjusted": "true", "before": cursor,
                "count": min(200, count - len(closes) + bool(closes)),
            })
            if not isinstance(page, dict):
                raise TossDataError("Invalid Toss candle page")
            bound = _timestamp(cursor)
            previous = None
            for row in _rows(page.get("candles")):
                stamp = _timestamp(row.get("timestamp"))
                local = stamp.astimezone(_NY)
                if (stamp > bound or local.time() != day_time.min
                        or (previous is not None and stamp >= previous)):
                    raise TossDataError("Unexpected US daily candle timestamp or order")
                previous = stamp
                price = _usd_price(row, "closePrice")
                if local.date() in closes and closes[local.date()] != price:
                    raise TossDataError("Conflicting overlapping candles")
                closes[local.date()] = price
            next_cursor = page.get("nextBefore")
            if len(closes) >= count or next_cursor is None:
                break
            if previous is None or _timestamp(next_cursor) > previous or _timestamp(next_cursor) >= bound:
                raise TossDataError("Toss candle pagination did not progress")
            cursor = next_cursor
        return dict(sorted(closes.items())[-count:])

    def quotes(self, symbols: Sequence[str]) -> dict[str, Quote]:
        """Broker-timestamped last prices, in groups of 200. Missing times are omitted."""
        if isinstance(symbols, (str, bytes)):
            raise TossDataError("Expected a sequence of US symbols")
        symbols = [_symbol(symbol) for symbol in symbols]
        if len(set(symbols)) != len(symbols):
            raise TossDataError("Duplicate requested symbol")
        quotes = {}
        for offset in range(0, len(symbols), 200):
            batch = symbols[offset:offset + 200]
            result = self._get("/api/v1/prices", {"symbols": ",".join(batch)})
            seen = set()
            for row in _rows(result):
                symbol = _symbol(row.get("symbol"))
                if symbol not in batch or symbol in seen:
                    raise TossDataError("Unexpected or duplicate price symbol")
                seen.add(symbol)
                if row.get("timestamp") is not None:
                    quotes[symbol] = Quote(_usd_price(row, "lastPrice"), _timestamp(row["timestamp"]))
        return quotes


class _TokenRejected(TossDataError):
    pass

"""Read a local, owner-reconciled holdings snapshot for research proposals."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from chart_engine.universe import _TICKER, _time


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    row = {}
    for key, value in pairs:
        if key in row:
            raise ValueError(f"duplicate book field: {key}")
        row[key] = value
    return row


def read_book(path: str | Path, when: datetime) -> tuple[set[str], set[str], datetime]:
    """Return strategy-owned symbols, protected symbols and the UTC expiry.

    A v1 document has source, complete=true, observed_at, expires_at and
    positions. Each position declares symbol, strategy_held, personal_held and
    blocked. Blocked can also describe an unheld symbol with a pending order.
    The owner attests that the account was fully reconciled at observed_at.
    Any personal interest or restriction protects the whole symbol, including
    mixed positions. This reader has no account, network or order access.
    """
    if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("book decision time requires a UTC offset")
    try:
        book = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_fields)
    except (OSError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("unable to read the local account snapshot") from exc
    fields = {"schema_version", "source", "complete", "observed_at", "expires_at", "positions"}
    if not isinstance(book, dict) or set(book) != fields:
        raise ValueError("invalid fields for a v1 account snapshot")
    if type(book["schema_version"]) is not int or book["schema_version"] != 1:
        raise ValueError("unsupported account snapshot version")
    if book["complete"] is not True or not isinstance(book["source"], str) or not book["source"].strip():
        raise ValueError("a complete account snapshot with a source is required")
    observed = _time(book["observed_at"], "observed_at")
    expires = _time(book["expires_at"], "expires_at")
    if not observed <= when.astimezone(timezone.utc) < expires:
        raise ValueError("account snapshot is unavailable at decision time")

    if not isinstance(book["positions"], list):
        raise ValueError("positions must be a list")
    held, protected, seen = set(), set(), set()
    flags = ("strategy_held", "personal_held", "blocked")
    for row in book["positions"]:
        if not isinstance(row, dict) or set(row) != {"symbol", *flags}:
            raise ValueError("invalid account snapshot position fields")
        symbol = row["symbol"]
        if not isinstance(symbol, str) or not _TICKER.fullmatch(symbol) or symbol in seen:
            raise ValueError("positions must have unique canonical symbols")
        if any(type(row[flag]) is not bool for flag in flags):
            raise ValueError("position ownership and blocked flags must be boolean")
        seen.add(symbol)
        if row["strategy_held"]:
            held.add(symbol)
        if row["personal_held"] or row["blocked"]:
            protected.add(symbol)
    return held, protected, expires

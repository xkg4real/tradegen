"""A versioned, point-in-time archive of daily signal and execution prices."""
from __future__ import annotations

import csv
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timezone
from math import isfinite
from pathlib import Path


def timestamp(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("timestamp requires an explicit UTC offset")
    return instant.astimezone(timezone.utc)


@dataclass(frozen=True)
class Bar:
    available_at: datetime
    adjusted: float
    basis: str
    adjustment_version: str
    raw: float | None
    event: str


def positive(value: str) -> float:
    price = float(value)
    if not isfinite(price) or price <= 0:
        raise ValueError("prices must be finite and positive")
    return price


class DailyArchive:
    def __init__(self, path: Path, calendar):
        entries = {}
        session_ends = {}
        with path.open(encoding="utf-8-sig", newline="") as source:
            table = csv.DictReader(source)
            required = {"symbol", "session", "available_at", "close", "basis"}
            if not required.issubset(table.fieldnames or ()):
                raise ValueError("price archive lacks symbol, session, available_at, close or basis")
            for line, row in enumerate(table, 2):
                try:
                    symbol, day = row["symbol"], date.fromisoformat(row["session"])
                    if not row["basis"] or not symbol or symbol != symbol.strip().upper():
                        raise ValueError("symbol and adjustment basis are required")
                    at = timestamp(row["available_at"])
                    if day not in session_ends:
                        if not calendar.is_session(day):
                            raise ValueError("daily bar on a closed exchange date")
                        session_ends[day] = calendar.session_close(day).to_pydatetime()
                    if at < session_ends[day]:
                        raise ValueError("daily close recorded before the session ended")
                    key = symbol, day
                    versions = entries.setdefault(key, {})
                    if at in versions:
                        raise ValueError("ambiguous bar version")
                    versions[at] = Bar(at, positive(row["close"]), row["basis"],
                                       row.get("adjustment_version") or row["basis"],
                                       positive(row["execution_close"]) if row.get("execution_close") else None,
                                       row.get("corporate_action") or "unknown")
                except (TypeError, ValueError, KeyError) as exc:
                    raise ValueError(f"invalid daily archive line {line}: {exc}") from exc
        self._versions = {key: (sorted(rows), rows) for key, rows in entries.items()}
        self._symbols_by_day = {}
        for symbol, day in entries:
            self._symbols_by_day.setdefault(day, []).append(symbol)

    def at(self, symbol: str, day: date, as_of: datetime) -> Bar | None:
        item = self._versions.get((symbol, day))
        if item is None:
            return None
        times, rows = item
        index = bisect_right(times, as_of)
        return rows[times[index - 1]] if index else None

    def session_bars(self, day: date, when: datetime) -> dict[str, Bar]:
        return {symbol: bar for symbol in self._symbols_by_day.get(day, ())
                if (bar := self.at(symbol, day, when)) is not None}

"""Select a single session's chart universe from an as-of security master.

The manifest's evidence identifies the source snapshots for complete memberships,
US primary listings, industry classifications, related funds, and the previous
NYSE session's close. A producer supplies either the certified top 200 or caps
for *all* primary NYSE stock issues, in USD at that close. Today's directory
cannot be used as a historical snapshot. Broker evidence is separate, per
security and account. Unknown eligibility is deliberately unranked.

All evidence windows are half open [valid_from, valid_until). known_at is when
the data became available to the process producing the decision, including
publication/receipt lag. This module checks the attestations' consistency; the
source must establish their authenticity, coverage, and exchange calendar.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import re
from zoneinfo import ZoneInfo


# Primary US equities listing venues. The source may normalize Nasdaq segment
# MICs to XNAS. An OTC quote/feed MIC does not establish a US exchange listing.
_US_LISTING_MICS = {"XNYS", "XNAS", "XNGS", "XNMS", "XNCM", "XASE", "ARCX",
                    "BATS", "IEXG", "LTSE", "XCHI", "BATY", "EDGA", "EDGX"}
_INDEX_MEMBERSHIPS = {"NASDAQ100", "SP500"}
_INDEX_REFERENCES = _INDEX_MEMBERSHIPS | {"NYSE200"}
_TICKER = re.compile(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*")
_MIC = re.compile(r"[A-Z0-9]{4}")
_NEW_YORK = ZoneInfo("America/New_York")


def _time(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} requires an ISO timestamp with offset")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"invalid {name} timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} requires a UTC offset")
    return parsed.astimezone(timezone.utc)


def _has_reference(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _window(row: dict) -> tuple[datetime, datetime, datetime]:
    known = _time(row.get("known_at"), "known_at")
    start = _time(row.get("valid_from"), "valid_from")
    end = _time(row.get("valid_until"), "valid_until")
    if end <= start or end <= known:
        raise ValueError("evidence has no usable validity interval")
    return known, start, end


def _broker_eligible(row: dict, decision_time: datetime) -> bool:
    receipt = row.get("toss")
    if not isinstance(receipt, dict) or not _has_reference(receipt.get("evidence")):
        return False
    if receipt.get("tradable") is not True or receipt.get("deposit_required") is not False:
        return False
    try:
        known, start, end = _window(receipt)
    except ValueError:
        return False
    return max(known, start) <= decision_time < end


def _instruments(rows: object) -> dict[str, dict]:
    if not isinstance(rows, list):
        raise ValueError("instruments must be a complete list")
    instruments: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid instrument")
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not _TICKER.fullmatch(symbol):
            raise ValueError("invalid canonical instrument symbol")
        if not isinstance(row.get("mic"), str) or not _MIC.fullmatch(row["mic"]):
            raise ValueError(f"{symbol} requires a primary listing MIC")
        if not _has_reference(row.get("listing_country")) or not _has_reference(row.get("kind")):
            raise ValueError(f"{symbol} requires listing country and instrument kind")
        groups = row.get("groups", [])
        if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
            raise ValueError(f"{symbol} requires a list of index memberships")
        if not set(groups) <= _INDEX_MEMBERSHIPS:
            raise ValueError(f"{symbol} uses an unknown index membership")
        record = {key: value for key, value in row.items() if key != "groups"}
        existing = instruments.get(symbol)
        if existing is not None:
            existing_record = {k: v for k, v in existing.items() if k != "groups"}
            if json.dumps(record, sort_keys=True) != json.dumps(existing_record, sort_keys=True):
                raise ValueError(f"conflicting records for {symbol}")
            existing["groups"].update(groups)
        else:
            instruments[symbol] = {**record, "groups": set(groups)}
    return instruments


def _listing_onset(row: dict, day: date) -> date | None:
    """Read the actual first trading session known to the scope evidence."""
    if "first_session" not in row and "listing_evidence" not in row:
        return None
    raw = row.get("first_session")
    if not isinstance(raw, str) or not _has_reference(row.get("listing_evidence")):
        raise ValueError(f"{row['symbol']}: first_session and listing_evidence are required together")
    try:
        first = date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{row['symbol']}: invalid first_session") from None
    if raw != first.isoformat() or first > day:
        raise ValueError(f"{row['symbol']}: invalid or future first_session")
    return first


def warming_symbols(manifest: dict, symbols, start_session: date, day: date) -> set[str]:
    """Return proven new listings inside a synchronized signal window.

    Call after selecting a point-in-time manifest. Missing prices or unknown
    listing dates do not establish a warm-up exemption. A listing on the first
    session of the window has had the entire window by the decision session.
    """
    if type(day) is not date or type(start_session) is not date or start_session > day:
        raise ValueError("invalid warm-up comparison sessions")
    selected = set(symbols)
    warming = set()
    calendar = None
    for row in manifest["instruments"]:
        if row["symbol"] not in selected:
            continue
        first = _listing_onset(row, day)
        if first is not None and start_session < first:
            if calendar is None:
                import exchange_calendars as xcals

                calendar = xcals.get_calendar("XNYS")
            if not calendar.is_session(first):
                raise ValueError(f"{row['symbol']}: first_session is not a US exchange session")
            warming.add(row["symbol"])
    return warming


def _us_listed(row: dict) -> bool:
    return row["listing_country"] == "US" and row["mic"] in _US_LISTING_MICS


def _nyse_constituents(records: dict[str, dict], mode: str) -> set[str]:
    primary = {
        symbol: row for symbol, row in records.items()
        if row["kind"] == "stock" and row["listing_country"] == "US" and row["mic"] == "XNYS"
    }
    if mode == "certified_top200":
        ranks: dict[int, str] = {}
        for symbol, row in records.items():
            rank = row.get("nyse_rank")
            if rank is None:
                continue
            if symbol not in primary or type(rank) is not int or not 1 <= rank <= 200:
                raise ValueError(f"{symbol} has an invalid certified NYSE rank")
            if rank in ranks:
                raise ValueError(f"duplicate NYSE rank {rank}")
            ranks[rank] = symbol
        if len(ranks) != 200:
            raise ValueError("certified NYSE ranks 1 through 200 must all be present")
        return set(ranks.values())
    if mode != "all_primary_caps":
        raise ValueError("unknown NYSE ranking mode")
    if len(primary) < 200:
        raise ValueError("complete NYSE primary stocks and prior caps are required")
    ranked = []
    for symbol, row in primary.items():
        raw_cap = row.get("prior_cap_usd")
        if not isinstance(raw_cap, (int, float, str)) or isinstance(raw_cap, bool):
            raise ValueError(f"{symbol} lacks its previous-close USD capitalization")
        try:
            cap = Decimal(str(raw_cap))
        except InvalidOperation:
            raise ValueError(f"{symbol} has an invalid previous-close capitalization") from None
        if not cap.is_finite() or cap <= 0:
            raise ValueError(f"{symbol} requires a positive finite capitalization")
        ranked.append((cap, symbol))
    # Two stable sorts preserve canonical ticker order on an exact tie.
    ranked.sort(key=lambda item: item[1])
    ranked.sort(key=lambda item: item[0], reverse=True)
    return {symbol for _, symbol in ranked[:200]}


def select_universe(manifest: dict, as_of: datetime) -> tuple[str, ...]:
    """Return canonical, unique symbols eligible for chart analysis at as_of.

    A structurally incomplete, unavailable or expired universe raises ValueError.
    An eligible membership or ETF relation alone never establishes broker access.
    """
    if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of requires a timezone-aware datetime")
    decision_time = as_of.astimezone(timezone.utc)
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != 1):
        raise ValueError("a version 1 universe manifest is required")
    if manifest.get("complete") is not True or not _has_reference(manifest.get("evidence")):
        raise ValueError("a complete source-attested universe is required")
    known, start, end = _window(manifest)
    if end - start > timedelta(days=1):
        raise ValueError("a universe window must cover at most one session")
    if not max(known, start) <= decision_time < end:
        raise ValueError("universe unavailable at decision time")
    close = _time(manifest.get("previous_session_close"), "previous_session_close")
    if close > known or close.astimezone(_NEW_YORK).date() >= decision_time.astimezone(_NEW_YORK).date():
        raise ValueError("NYSE ranking must use the preceding trading session's close")
    records = _instruments(manifest.get("instruments"))
    day = decision_time.astimezone(_NEW_YORK).date()
    for row in records.values():
        _listing_onset(row, day)
    members = _nyse_constituents(records, manifest.get("nyse_mode"))
    members.update(symbol for symbol, row in records.items()
                   if row["kind"] == "stock" and _us_listed(row) and row["groups"])
    # A product may track a valid stock/sector even if that stock is itself
    # unavailable to this account. Establish all relations before broker filtering.
    targets = {"index": _INDEX_REFERENCES, "stock": members}
    for field in ("sector", "industry"):
        targets[field] = {records[symbol][field] for symbol in members
                          if _has_reference(records[symbol].get(field))}
    candidates = set(members)
    for symbol, row in records.items():
        if row["kind"] != "etf" or not _us_listed(row):
            continue
        relation = row.get("relation")
        if not isinstance(relation, dict) or not _has_reference(relation.get("evidence")):
            continue
        kind, target = relation.get("kind"), relation.get("target")
        if isinstance(kind, str) and _has_reference(target) and target in targets.get(kind, ()):
            candidates.add(symbol)
    return tuple(sorted(symbol for symbol in candidates if _broker_eligible(records[symbol], decision_time)))

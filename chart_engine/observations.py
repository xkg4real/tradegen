"""Local point-in-time research observations. Each JSONL starts with a coverage
record, then one market-data record per reported symbol. The source window is the
monitor's displayed chart; indicator values are cross-sectional percentiles.
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .history import timestamp

_NY = ZoneInfo("America/New_York")
_KINDS = {"toss": "intraday_last_trade", "replay": "finalized_daily_close"}
_FORMULA_VERSION = "quantgen-cross-sectional-v1"
_FEATURES = {"trend50", "trend200", "momentum", "rsi", "macd", "vol"}
_SYMBOL = re.compile(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*", re.ASCII)
_WARMUP = "신규 상장 · 200거래일 미경과"
_REASONS = {_WARMUP: "new_listing_warmup", "당일 마지막 체결 · 매매 보류": "last_session_trade_only",
            "당일 체결가 미확인": "missing_session_trade", "토스 시세 API 미지원 표기": "unsupported_query_symbol",
            "최근 체결가 미확인": "missing_fresh_trade", "일봉 자료 부족": "missing_daily_history",
            "일봉 부족 또는 조정 기준 불일치": "daily_history_or_basis_unavailable"}


def _number(value, *, price=False):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("observation requires a finite number")
    if (price and value <= 0) or (not price and not 0 <= value <= 100):
        raise ValueError("invalid price or percentile in observation")
    return value


def _market_row(source, cut):
    symbol = source["symbol"]
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ValueError("invalid observation symbol")
    source_time = source.get("price_as_of")
    at = timestamp(source_time) if source_time is not None else None
    reason = source.get("reason")
    result = dict(symbol=symbol, price_as_of=None, price=None, chart=[], chart_dates=None, score=None, rank=None,
                  indicators={}, reason=_REASONS.get(reason, "unavailable") if reason else None)
    result["warmup"] = source.get("warmup") is True and reason == _WARMUP
    if result["warmup"] and source.get("score") is not None:
        raise ValueError("warmup symbol cannot be ranked")
    if at and at > cut:
        if source.get("score") is not None:
            raise ValueError("ranked data has a source timestamp after the decision")
        result["reason"] = "source_time_after_cutoff"
        return result
    if at:
        result["price_as_of"] = at.isoformat()
    price = source.get("price")
    # An untimed price can never be an as-of quote or support a scored row.
    if source.get("score") is not None and (at is None or price is None):
        raise ValueError("ranked data needs a dated source price")
    if price is not None and at:
        result["price"] = _number(price, price=True)
    result["chart"] = [_number(value, price=True) for value in source.get("chart", ())]
    if source.get("chart_dates") is not None:
        dates = [date.fromisoformat(day) for day in source["chart_dates"]]
        if (len(dates) != len(result["chart"]) or dates != sorted(set(dates))
                or (dates and dates[-1] > cut.astimezone(_NY).date())):
            raise ValueError("chart dates do not match the observation cutoff or price window")
        result["chart_dates"] = [day.isoformat() for day in dates]
    if source.get("score") is not None:
        result["score"] = _number(source["score"])
    indicators = source.get("indicators") or {}
    result["indicators"] = {name: _number(indicators[name]) for name in sorted(_FEATURES & indicators.keys())}
    return result


def _snapshot_records(snapshot):
    cut = timestamp(snapshot["as_of"])
    mode, status = snapshot["mode"], snapshot["status"]
    if mode not in _KINDS or status not in ("ready", "incomplete"):
        raise ValueError("invalid observation mode or status")
    rows = [_market_row(row, cut) for row in snapshot["rows"]]
    known = {row["symbol"] for row in rows}
    eligible, scored = snapshot["universe_count"], snapshot["scored_count"]
    if (type(eligible) is not int or type(scored) is not int or scored < 0
            or eligible < len(rows) or len(rows) != len(known)):
        raise ValueError("invalid observation coverage or duplicate symbol")
    ranked = sorted((row for row in rows if row["score"] is not None),
                    key=lambda r: -r["score"])
    warmup = sum(row["warmup"] for row in rows)
    if (len(ranked) != scored or (status == "ready" and (not scored or scored + warmup != eligible))
            or (status == "incomplete" and scored)):
        raise ValueError("observation coverage disagrees with scores")
    last = None
    for i, row in enumerate(ranked, 1):
        if row["score"] != last:
            rank = i
        row["rank"] = rank
        last = row["score"]
    meta = {"schema": 1, "mode": mode, "price_kind": _KINDS[mode], "as_of": cut.isoformat(),
            "status": status, "universe_count": eligible, "scored_count": scored,
            "reported_count": len(rows), "warmup_count": warmup}
    if "formula_version" in snapshot or "weights" in snapshot:
        weights = snapshot.get("weights")
        if (snapshot.get("formula_version") != _FORMULA_VERSION or not isinstance(weights, dict)
                or not weights or not set(weights) <= _FEATURES
                or any(type(w) not in (int, float) or not math.isfinite(w) or w < 0
                       for w in weights.values()) or max(weights.values()) == 0):
            raise ValueError("invalid observation formula or indicator weights")
        meta.update(formula_version=_FORMULA_VERSION, weights=dict(sorted(weights.items())))
    return cut, meta, sorted(rows, key=lambda r: r["symbol"])


def _jsonl(rows):
    return "".join(json.dumps(row, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n"
                   for row in rows).encode("utf-8")


def write_observation(directory: Path | str, snapshot: dict) -> Path:
    """Publish a complete snapshot once. Equal retries are idempotent, conflicts raise."""
    cut, meta, rows = _snapshot_records(snapshot)
    now = datetime.now(timezone.utc)
    if cut > now:
        raise ValueError("observation time is in the future")
    folder = Path(directory) / meta["mode"] / cut.strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / cut.strftime("%H%M%S.%fZ.jsonl")
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(_jsonl([dict(meta, recorded_at=now.isoformat()), *rows]))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Windows rename refuses an existing destination. POSIX rename would
            # replace it, so use an atomic create-if-absent hard link there.
            if os.name == "nt":
                os.rename(temp_path, final)
            else:
                os.link(temp_path, final)
        except FileExistsError:
            with final.open("rb") as existing:
                header = json.loads(existing.readline())
                timestamp(header.pop("recorded_at"))
                if header != meta or existing.read() != _jsonl(rows):
                    raise FileExistsError("different observation already exists for this timestamp") from None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return final


def read_observation(path: Path | str, *, as_of: datetime) -> dict:
    """Load only files already recorded by as_of, including for retrospective replays."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of requires a timezone")
    with Path(path).open(encoding="utf-8") as source:
        meta = json.loads(source.readline())
        if meta.get("schema") != 1 or _KINDS.get(meta.get("mode")) != meta.get("price_kind"):
            raise ValueError("unrecognized observation schema")
        cut, recorded = timestamp(meta["as_of"]), timestamp(meta["recorded_at"])
        if not cut <= recorded <= as_of:
            raise ValueError("observation was not available by the requested cutoff")
        rows = [json.loads(line) for line in source]
    if len(rows) != meta["reported_count"]:
        raise ValueError("incomplete observation")
    if any(row["price_as_of"] and timestamp(row["price_as_of"]) > cut for row in rows):
        raise ValueError("observation contains a future source price")
    cutoff_day = cut.astimezone(_NY).date()
    for row in rows:
        dates = row.get("chart_dates")
        if dates is not None and (len(dates) != len(row["chart"])
                                  or any(date.fromisoformat(d) > cutoff_day for d in dates)):
            raise ValueError("chart dates do not match the observation cutoff or price window")
    return dict(meta, rows=rows)

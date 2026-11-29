"""Build one chart universe from point-in-time files and a Toss market capture."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import tempfile

from .universe import select_universe

MARKETS = ("NYSE", "NASDAQ", "AMEX", "US_ETC")
TABLES = {
    "listings": {"symbol", "kind", "listing_country", "mic"},
    "nasdaq100": {"symbol"},
    "sp500": {"symbol"},
    "relations": {"symbol", "kind", "target", "evidence"},
    "account": {"symbol", "tradable", "deposit_required", "known_at", "valid_from",
                "valid_until", "evidence"},
}


def _time(raw: str) -> datetime:
    try:
        moment = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        raise ValueError("expected an ISO timestamp with an explicit UTC offset") from None
    if moment.utcoffset() is None:
        raise ValueError("timestamps need a UTC offset")
    return moment.astimezone(timezone.utc)


def _table(raw: bytes, name: str, required: set[str]) -> dict[str, dict[str, str]]:
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    headers = reader.fieldnames or []
    if len(set(headers)) != len(headers) or not required.issubset(headers):
        raise ValueError(f"{name}: missing or duplicate CSV column")
    rows = {}
    for row in reader:
        if None in row or None in row.values():
            raise ValueError(f"{name}:{reader.line_num}: invalid column count")
        row = {key: value.strip() for key, value in row.items()}
        symbol = row["symbol"]
        if not symbol or symbol != symbol.upper() or symbol in rows:
            raise ValueError(f"{name}:{reader.line_num}: invalid or duplicate symbol")
        rows[symbol] = row
    return rows


def _market_symbols(archive: dict) -> set[str]:
    markets = archive.get("markets")
    if (type(archive.get("schema_version")) is not int or archive["schema_version"] != 1
            or not isinstance(markets, dict) or set(markets) != set(MARKETS)):
        raise ValueError("expected a complete four-market Toss capture")
    unique = set()
    for market, symbols in markets.items():
        if not isinstance(symbols, list) or not all(isinstance(s, str) and s.strip() for s in symbols):
            raise ValueError(f"{market}: invalid Toss catalog")
        if market in ("NYSE", "NASDAQ") and not symbols:
            raise ValueError(f"{market}: unexpectedly empty Toss catalog")
        if len(symbols) != len(set(symbols)) or not unique.isdisjoint(symbols):
            raise ValueError(f"{market}: ambiguous symbol in Toss catalog")
        unique.update(symbols)
    return unique


def capture_toss(client) -> dict:
    """Fetch the full active lists. Stamp receipt after the last response."""
    started = datetime.now(timezone.utc)
    markets = {market: client.active_market_symbols(market) for market in MARKETS}
    archive = {
        "schema_version": 1, "started_at": started.isoformat(),
        "known_at": datetime.now(timezone.utc).isoformat(), "markets": markets,
    }
    _market_symbols(archive)
    return archive


def _receipt(account: dict, catalog_known: datetime, catalog_end: datetime) -> dict | None:
    flags = {}
    for field in ("tradable", "deposit_required"):
        values = {"true": True, "false": False, "unknown": None, "": None}
        if account[field] not in values:
            raise ValueError(f"{account['symbol']}: invalid {field}")
        flags[field] = values[account[field]]
    if None in flags.values() or not account["evidence"]:
        return None
    known = _time(account["known_at"])
    start = _time(account["valid_from"])
    end = _time(account["valid_until"])
    if max(start, known) >= end:
        raise ValueError(f"{account['symbol']}: unusable account evidence interval")
    known, start, end = max(known, catalog_known), max(start, catalog_known), min(end, catalog_end)
    if max(start, known) >= end:
        return None
    return {**flags, "known_at": known.isoformat(), "valid_from": start.isoformat(),
            "valid_until": end.isoformat(), "evidence": account["evidence"]}


def build_universe(directory: Path, as_of: datetime) -> dict:
    """Join source-native lists by canonical ticker and validate the result."""
    if as_of.utcoffset() is None:
        raise ValueError("as_of needs a UTC offset")
    inputs = {path: (directory / path).read_bytes() for path in
              ("scope.json", "toss.json", *(f"{name}.csv" for name in (*TABLES, "nyse")))}
    scope, archive = (json.loads(inputs[name]) for name in ("scope.json", "toss.json"))
    if not isinstance(scope, dict) or not isinstance(archive, dict):
        raise ValueError("scope and Toss capture must be JSON objects")
    catalog_symbols = _market_symbols(archive)
    catalog_start, catalog_known = (_time(archive.get(key)) for key in ("started_at", "known_at"))
    # Toss publishes a daily catalog. Earlier capture pages cannot outlive the first read.
    catalog_end = catalog_start + timedelta(days=1)
    if not catalog_start <= catalog_known <= as_of < catalog_end:
        raise ValueError("Toss capture is invalid, unavailable or older than 24 hours")
    mode = scope.get("nyse_mode")
    if mode not in {"certified_top200", "all_primary_caps"}:
        raise ValueError("unknown NYSE ranking source")
    rank_field = "nyse_rank" if mode == "certified_top200" else "prior_cap_usd"
    columns = {**TABLES, "nyse": {"symbol", rank_field}}
    tables = {name: _table(inputs[f"{name}.csv"], name, keys) for name, keys in columns.items()}
    counts = scope.get("expected_counts")
    if not isinstance(counts, dict):
        raise ValueError("expected_counts must identify the full source coverage")
    for name in ("nasdaq100", "sp500", "nyse", "relations"):
        count = counts.get(name)
        if type(count) is not int or count != len(tables[name]) or (name != "relations" and not count):
            raise ValueError(f"{name}: source count mismatch or empty constituents")

    listings = tables["listings"]
    stocks = tables["nasdaq100"].keys() | tables["sp500"].keys() | tables["nyse"].keys()
    symbols = stocks | tables["relations"].keys()
    if mode == "all_primary_caps":
        primary = {s for s, row in listings.items() if row["mic"] == "XNYS" and
                   row["kind"] == "stock" and row["listing_country"] == "US"}
        if primary != tables["nyse"].keys():
            raise ValueError("previous-close caps do not match all NYSE primary stock listings")
    rows = []
    for symbol in sorted(symbols):
        listing = listings.get(symbol)
        if not listing or listing["listing_country"] != "US":
            raise ValueError(f"{symbol}: missing US primary listing")
        is_etf = symbol in tables["relations"]
        if (is_etf and symbol in stocks) or listing["kind"] != ("etf" if is_etf else "stock"):
            raise ValueError(f"{symbol}: conflicting security classifications")
        item = {k: listing[k] for k in ("symbol", "kind", "listing_country", "mic")}
        for key in ("industry", "sector", "first_session", "listing_evidence"):
            if listing.get(key):
                item[key] = listing[key]
        item["groups"] = [group.upper() for group in ("nasdaq100", "sp500") if symbol in tables[group]]
        if symbol in tables["nyse"]:
            value = tables["nyse"][symbol][rank_field]
            item[rank_field] = int(value) if mode == "certified_top200" else value
        if is_etf:
            relation = tables["relations"][symbol]
            if (relation["kind"] not in {"index", "stock", "sector", "industry"}
                    or not relation["target"] or not relation["evidence"]):
                raise ValueError(f"{symbol}: missing ETF relation evidence")
            item["relation"] = {k: relation[k] for k in ("kind", "target", "evidence")}
        if symbol in catalog_symbols and symbol in tables["account"]:
            receipt = _receipt(tables["account"][symbol], catalog_known, catalog_end)
            if receipt:
                item["toss"] = receipt
        rows.append(item)
    scope_keys = ("schema_version", "known_at", "valid_from", "valid_until", "complete",
                  "evidence", "previous_session_close", "nyse_mode")
    manifest = {k: scope.get(k) for k in scope_keys}
    manifest["source_sha256"] = {name: sha256(data).hexdigest() for name, data in inputs.items()}
    manifest["instruments"] = rows
    # Validate the original scope interval/ranking before intersecting the capture.
    select_universe(manifest, as_of)
    manifest["known_at"] = max(_time(manifest["known_at"]), catalog_known).isoformat()
    manifest["valid_until"] = min(_time(manifest["valid_until"]), catalog_end).isoformat()
    return manifest


def _write_new(path: Path, value: dict) -> None:
    # Publish a complete file only. Old captures may be evidence for a historical run.
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    fetch = sub.add_parser("capture-toss", help="archive the four active US Toss catalogs")
    build = sub.add_parser("build", help="join point-in-time files into a chart universe")
    for command in (fetch, build):
        command.add_argument("--output", required=True, type=Path)
    build.add_argument("--inputs", required=True, type=Path)
    build.add_argument("--as-of", required=True, help="decision time, ISO timestamp with UTC offset")
    args = parser.parse_args()
    try:
        if args.action == "capture-toss":
            from .toss import TossClient

            result = capture_toss(TossClient.from_env())
        else:
            at = _time(args.as_of)
            result = build_universe(args.inputs, at)
        _write_new(args.output, result)
        if args.action == "build":
            print(f"{len(select_universe(result, at))} eligible symbols at {at.isoformat()}")
    except (ValueError, OSError, csv.Error, RuntimeError) as exc:
        parser.exit(2, f"catalog: {exc}\n")


if __name__ == "__main__":
    main()

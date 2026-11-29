"""One point-in-time price/ranking path for Toss monitoring and historical replay."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

from .decisions import propose_actions
from .history import DailyArchive, timestamp
from .scoring import DEFAULT_WEIGHTS, MIN_BARS, rank_chart_features, score_cross_section
from .universe import select_universe, warming_symbols

NY = ZoneInfo("America/New_York")
UTC = timezone.utc


def _read(path):
    with path.open(encoding="utf-8-sig") as source:
        return json.load(source)


class ChartMonitor:
    @classmethod
    def from_config(cls, path):
        path = Path(path).expanduser().resolve()
        return cls(_read(path), path.parent)

    def __init__(self, config, folder, *, clock=None, client=None):
        self.mode = config["mode"]
        if self.mode not in ("toss", "replay"):
            raise ValueError("mode must be toss or replay")
        paths = config["manifests"]
        if not isinstance(paths, list) or not paths:
            raise ValueError("provide at least one dated manifest path")
        self.paths = [folder / path for path in paths]
        self.top_k = config.get("top_k")
        self.minimum = config.get("min_score")
        self.weights = config.get("weights")
        if self.top_k is not None:
            propose_actions({}, (), top_k=self.top_k, min_score=self.minimum)
        elif self.minimum is not None:
            raise ValueError("min_score requires top_k")
        score_cross_section({}, self.weights)
        self.refresh_interval = config.get("refresh_interval_seconds", 15)
        self.max_age = config.get("quote_max_age_seconds", 60)
        self.lag = config.get("publication_lag_seconds", 0)
        for value in [self.refresh_interval, self.max_age]:
            if type(value) is not int or value < 1:
                raise ValueError("poll interval and quote freshness must be positive seconds")
        if self.max_age > 300:
            raise ValueError("live quote freshness must be no more than 300 seconds")
        if type(self.lag) is not int or not 0 <= self.lag < 3600:
            raise ValueError("daily publication lag must be 0 through 3599 seconds")
        self.clock = clock or (lambda: datetime.now(UTC))
        self.calendar = xcals.get_calendar("XNYS")
        self.book = folder / config["book"] if "book" in config else None
        self.observations = folder / config["observations_dir"] if "observations_dir" in config else None
        self.archive = DailyArchive(folder / config["prices"], self.calendar) if self.mode == "replay" else None
        self.replay_cut = timestamp(config["as_of"]) if self.mode == "replay" and "as_of" in config else None
        self.client = client
        self._manifest_cache = {}
        self._cache_day = None
        self._past = {}

    def sessions(self, start, end):
        return [d.date() for d in self.calendar.sessions_in_range(start, end)]

    def execution_close(self, day):
        return self.calendar.session_close(day).to_pydatetime()

    def session_close(self, day):
        return self.execution_close(day) + timedelta(seconds=self.lag)

    def next_session(self, day):
        return self.calendar.next_session(day).date()

    def _manifest_at(self, when):
        if when.tzinfo is None:
            raise ValueError("decision time requires an offset")
        day = when.astimezone(NY).date()
        if not self.calendar.is_session(day):
            raise ValueError("미국 정규 거래일이 아닙니다")
        available = []
        for path in self.paths:
            stat = path.stat()
            fingerprint = stat.st_ino, stat.st_size, stat.st_mtime_ns
            cached = self._manifest_cache.get(path)
            if cached is None or cached[0] != fingerprint:
                self._manifest_cache[path] = fingerprint, _read(path)
            doc = self._manifest_cache[path][1]
            if (timestamp(doc["known_at"]) <= when and
                    timestamp(doc["valid_from"]) <= when < timestamp(doc["valid_until"])):
                available.append((timestamp(doc["known_at"]), doc))
        if not available:
            raise ValueError("해당 시점에 유효한 종목·토스 자격 자료가 없습니다")
        latest = max(at for at, _ in available)
        selected = [doc for at, doc in available if at == latest]
        if len(selected) > 1:
            raise ValueError("ambiguous simultaneous universe versions")
        doc = selected[0]
        last = self.calendar.previous_session(day)
        if timestamp(doc["previous_session_close"]) != self.calendar.session_close(last).to_pydatetime():
            raise ValueError("NYSE 순위 기준이 직전 거래일 종가 시각과 일치하지 않습니다")
        return doc, select_universe(doc, when)

    def eligible_at(self, when):
        return self._manifest_at(when)[1]

    def replay_prices(self, day, when):
        return {s: bar.raw for s, bar in self.archive.session_bars(day, when).items() if bar.raw is not None}

    def paper_events(self, day, when):
        return {s: bar.event for s, bar in self.archive.session_bars(day, when).items()}

    def _dates(self, day):
        return [d.date() for d in self.calendar.sessions_window(day, -MIN_BARS)]

    def _publish(self, when, symbols, rows, histories, held, *, invalid="", expiry=None, protected=(), book_basis="모의 계좌", allow_actions=True):
        scores, actions, indicators = {}, {}, {}
        expected = set(symbols) - {r["symbol"] for r in rows if r.get("warmup")}
        if not invalid and expected and histories.keys() == expected:
            scores, indicators = rank_chart_features(histories, self.weights)
            if self.top_k is not None and allow_actions:
                actions = propose_actions(scores, held, top_k=self.top_k, min_score=self.minimum, protected=protected)
        ready = bool(scores)
        for row in rows:
            symbol = row["symbol"]
            row["score"] = scores.get(symbol)
            row["indicators"] = indicators.get(symbol, {})
            row["action"] = actions.get(symbol, "HOLD" if symbol in held else "WATCH")
        rows.sort(key=lambda r: (r["score"] is None, -(r["score"] or 0), r["symbol"]))
        return dict(as_of=when.isoformat(), valid_until=expiry.isoformat() if ready and expiry else None,
                    mode=self.mode, status="ready" if ready else "incomplete", rows=rows,
                    formula_version="quantgen-cross-sectional-v1", weights=dict(self.weights or DEFAULT_WEIGHTS),
                    universe_count=len(symbols), scored_count=len(scores), book_basis=book_basis,
                    message=invalid or ("비교 완료" if ready else
                        f"비교 가능 {len(histories)}/{len(symbols)}종목 · 전체 순위 보류"))

    def snapshot_at(self, when, held=()):
        if self.mode != "replay":
            raise ValueError("historical snapshots require replay mode")
        doc, symbols = self._manifest_at(when)
        day = when.astimezone(NY).date()
        if when < self.session_close(day):
            raise ValueError("this session's finalized daily bar is not available yet")
        dates = self._dates(day)
        warmup = warming_symbols(doc, symbols, dates[0], day)
        rows, histories, policies = [], {}, set()
        for symbol in symbols:
            bars = [self.archive.at(symbol, d, when) for d in dates]
            present = [bar for bar in bars if bar is not None]
            prices = [bar.adjusted for bar in present]
            if symbol not in warmup and len(present) == len(dates) and len({(bar.basis, bar.adjustment_version) for bar in present}) == 1:
                histories[symbol] = prices
                policies.add(present[-1].basis)
            rows.append(dict(symbol=symbol, price=bars[-1].adjusted if bars[-1] else None,
                             price_as_of=bars[-1].available_at.isoformat() if bars[-1] else None,
                             chart_dates=[d.isoformat() for d, bar in zip(dates, bars) if bar][-60:],
                             chart=prices[-60:], warmup=symbol in warmup,
                             reason="신규 상장 · 200거래일 미경과" if symbol in warmup else
                                    ("" if symbol in histories else "일봉 부족 또는 조정 기준 불일치")))
        return self._publish(when, symbols, rows, histories, set(held),
                             invalid="종목 간 가격 조정 기준 불일치" if len(policies) > 1 else "")

    def _live(self):
        from .toss import TossClient, TossSymbolNotFound, is_request_symbol
        started = self.clock()
        day = started.astimezone(NY).date()
        if not self.calendar.is_session(day):
            return self._publish(started, (), [], {}, (), invalid="미국 정규장 휴장")
        opened = self.calendar.session_open(day).to_pydatetime()
        closed = self.calendar.session_close(day).to_pydatetime()
        if not opened <= started < closed:
            return self._publish(started, (), [], {}, (), invalid="미국 정규장 거래시간 밖입니다")
        doc, symbols = self._manifest_at(started)
        if not symbols:
            return self._publish(started, symbols, [], {}, (), invalid="토스 거래·예탁금 조건을 확인한 적격 종목이 없습니다")
        if self.client is None:
            self.client = TossClient.from_env()
        dates = self._dates(day)[:-1]
        warmup = warming_symbols(doc, symbols, dates[0], day)
        supported = tuple(s for s in symbols if is_request_symbol(s))
        if self._cache_day != day:
            self._past.clear()
            self._cache_day = day
        for symbol in supported:
            if symbol not in self._past:
                try:
                    past = self.client.daily_closes(symbol, before=day, count=len(dates))
                except TossSymbolNotFound:
                    continue
                if symbol in warmup or all(d in past for d in dates):
                    self._past[symbol] = {d: past[d] for d in dates if d in past}
        quotes = self.client.quotes(supported)
        observed = self.clock()
        if observed < started or not opened <= observed < closed:
            return self._publish(observed, symbols, [], {}, (), invalid="수집 도중 거래시간 또는 시계 변경")
        verified_doc, verified_symbols = self._manifest_at(observed)
        if verified_symbols != symbols or doc != verified_doc:
            return self._publish(observed, symbols, [], {}, (), invalid="수집 도중 종목 또는 자격 변경")
        rows, histories = [], {}
        life = timedelta(seconds=self.max_age)
        expiry = min(closed, timestamp(doc["valid_until"]), observed + timedelta(seconds=self.refresh_interval))
        eligible = set(symbols)
        for row in doc["instruments"]:
            if row["symbol"] in eligible:
                expiry = min(expiry, timestamp(row["toss"]["valid_until"]))
        stale = set()
        for symbol in symbols:
            quote = quotes.get(symbol)
            past = self._past.get(symbol, {})
            observed_trade = (quote is not None and math.isfinite(quote.price) and quote.price > 0
                              and opened <= quote.as_of <= observed)
            fresh = observed_trade and observed < quote.as_of + life
            if fresh:
                expiry = min(expiry, quote.as_of + life)
            else:
                stale.add(symbol)
            chart = list(past.values())
            chart_dates = [d.isoformat() for d in past]
            if observed_trade:
                chart.append(quote.price)
                chart_dates.append(day.isoformat())
            if symbol not in warmup and observed_trade and len(past) == len(dates):
                histories[symbol] = chart
            if symbol in warmup:
                reason = "신규 상장 · 200거래일 미경과"
            elif not is_request_symbol(symbol):
                reason = "토스 시세 API 미지원 표기"
            elif not observed_trade:
                reason = "당일 체결가 미확인"
            elif len(past) != len(dates):
                reason = "일봉 자료 부족"
            else:
                reason = "" if fresh else "당일 마지막 체결 · 매매 보류"
            rows.append(dict(symbol=symbol, price=quote.price if quote and quote.as_of <= observed else None,
                             price_as_of=quote.as_of.isoformat() if quote and quote.as_of <= observed else None,
                             chart=chart[-60:], chart_dates=chart_dates[-60:], reason=reason, warmup=symbol in warmup))
        held, protected = set(), set()
        basis, allow_actions = "빈 모의 계좌 가정", True
        if self.book is not None:
            from .book import read_book
            try:
                held, protected, book_expiry = read_book(self.book, observed)
                expiry = min(expiry, book_expiry)
                basis = "확인된 보유 내역 기준 모의 제안"
            except ValueError:
                basis, allow_actions = "보유 내역 확인 필요 · 매매 제안 보류", False
        result = self._publish(observed, symbols, rows, histories, held, expiry=expiry,
                               protected=protected | stale, book_basis=basis, allow_actions=allow_actions)
        if result["status"] == "ready" and self.clock() >= expiry:
            return self._publish(observed, symbols, rows, {}, held, invalid="계산 중 시세·자료 유효기간 경과")
        return result

    def refresh(self):
        if self.mode == "replay":
            if self.replay_cut is None:
                raise ValueError("set as_of for a single historical snapshot")
            result = self.snapshot_at(self.replay_cut)
        else:
            result = self._live()
        if self.observations is not None:
            from .observations import write_observation
            write_observation(self.observations, result)
        return result

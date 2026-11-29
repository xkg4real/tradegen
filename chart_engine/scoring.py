"""Cross-sectional ranks of chart indicators on a shared grid of daily sessions.

Indicator source: xkg4real/quantgen@4054db48d4cb0dea01a431f4db3eb41e73e954b0,
core/quant/signals.py (blob 5f1e686cd7c81935c3a058d44321ef341bc89782).
The identical local module supplies the SMA, Wilder RSI and MACD implementations.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from itertools import groupby
from numbers import Real

import numpy as np

from core.quant.signals import macd, rsi, sma


MIN_BARS = 200
# Provisional research weights inherited from QUANTGEN.
DEFAULT_WEIGHTS = dict(trend50=0.20, trend200=0.20, momentum=0.20,
                       rsi=0.15, macd=0.15, vol=0.10)


def raw_components(closes: Sequence[float]) -> dict[str, float]:
    """Return six oriented chart features. Larger values rank better.

    The caller supplies the same price-adjustment basis for the whole cohort.
    The SMA gaps, ROC and MACD histogram are fractions of price. The RSI
    transform preserves the source's overbought/oversold interpretation. A
    positive volatility feature means short-term volatility has compressed.
    """
    if len(closes) < MIN_BARS:
        raise ValueError(f"at least {MIN_BARS} aligned session prices are required")
    if any(isinstance(value, bool) or not isinstance(value, Real) for value in closes):
        raise ValueError("closes must be positive finite numbers")
    try:
        prices = np.asarray(closes, dtype=float)
    except (TypeError, OverflowError) as exc:
        raise ValueError("closes must be representable as positive finite prices") from exc
    if prices.ndim != 1 or not np.all(np.isfinite(prices) & (prices > 0)):
        raise ValueError("closes must be positive finite numbers")

    # A constant price has neither gains nor losses. Upstream RSI treats
    # any loss-free series as overbought, including this indeterminate 0/0.
    if np.all(prices == prices[0]):
        return dict.fromkeys(DEFAULT_WEIGHTS, 0.0)
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        last = prices[-1]
        strength = rsi(prices)
        if strength >= 70:
            rsi_signal = -(strength - 70) * 3.3
        elif strength <= 30:
            rsi_signal = (30 - strength) * 3.3
        else:
            rsi_signal = (strength - 50) * 1.2
        line, signal = macd(prices)
        log_returns = np.diff(np.log(prices[-101:]))
        short_vol = np.std(log_returns[-20:], ddof=1)
        long_vol = np.std(log_returns, ddof=1)
        values = {
            "trend50": last / sma(prices[-50:], 50)[-1] - 1,
            "trend200": last / sma(prices[-200:], 200)[-1] - 1,
            "momentum": last / prices[-64] - 1,
            "rsi": rsi_signal,
            "macd": (line - signal) / last,
            "vol": 1 - short_vol / long_vol if long_vol > 1e-14 else 0.0,
        }
    if not all(math.isfinite(value) for value in values.values()):
        raise ValueError("indicator calculation produced a non-finite value")
    return {key: float(value) for key, value in values.items()}


def rank_chart_features(
    histories: Mapping[str, Sequence[float]], weights: Mapping[str, float] | None = None,
) -> tuple[dict[str, float], dict[str, dict[str, float]]]:
    """Return the weighted score and each oriented indicator percentile by symbol.

    Intermediate ranks use average positions for ties. A singleton ranks at
    50. All peers must share a complete history over the same sessions. The
    timestamp-aware caller checks session identity. Invalid histories reject
    the entire comparison. Explicit weights affect the composite score only.
    All six percentile ranks are available, even for zero-weight features.
    """
    weights = DEFAULT_WEIGHTS if weights is None else weights
    if not weights or any(key not in DEFAULT_WEIGHTS for key in weights):
        raise ValueError("weights must select known chart indicators")
    if any(isinstance(w, bool) or not isinstance(w, Real) or not math.isfinite(w) or w < 0
           for w in weights.values()) or max(weights.values()) == 0:
        raise ValueError("weights must be finite, nonnegative and include a positive weight")
    if not histories:
        return {}, {}
    if any(not isinstance(symbol, str) or not symbol.strip() for symbol in histories):
        raise ValueError("histories must use non-empty symbol names")
    try:
        lengths = {len(closes) for closes in histories.values()}
    except TypeError as exc:
        raise ValueError("each history must be a sequence of daily closes") from exc
    if len(lengths) != 1:
        raise ValueError("peer histories must cover the same sessions")
    features = {symbol: raw_components(histories[symbol]) for symbol in sorted(histories)}
    if len(features) == 1:
        symbol = next(iter(features))
        return {symbol: 50.0}, {symbol: dict.fromkeys(DEFAULT_WEIGHTS, 50.0)}

    # Rescale weights before taking their mean to keep arbitrary finite inputs stable.
    max_weight = max(weights.values())
    normalized = {key: weights[key] / max_weight for key in sorted(weights) if weights[key]}
    total_weight = math.fsum(normalized.values())
    indicators: dict[str, dict[str, float]] = {symbol: {} for symbol in features}
    for key in DEFAULT_WEIGHTS:
        # Suppress floating point noise between otherwise identical, scaled price paths.
        ordered = sorted((round(row[key], 12), symbol) for symbol, row in features.items())
        start = 0
        for _, group in groupby(ordered, key=lambda pair: pair[0]):
            symbols = [symbol for _, symbol in group]
            midpoint = start + (len(symbols) - 1) / 2
            rank = 100 * midpoint / (len(features) - 1)
            for symbol in symbols:
                indicators[symbol][key] = rank
            start += len(symbols)
    scores = {
        symbol: round(math.fsum(ranks[key] * w for key, w in normalized.items()) / total_weight, 12)
        for symbol, ranks in indicators.items()
    }
    return scores, indicators


def score_cross_section(
    histories: Mapping[str, Sequence[float]], weights: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Return just the composite scores for callers that do not display individual ranks."""
    scores, _ = rank_chart_features(histories, weights)
    return scores

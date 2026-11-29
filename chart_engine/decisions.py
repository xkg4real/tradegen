"""Research intents for a single long-only account, using relative chart scores."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from itertools import groupby
from math import isfinite


def _symbols(values: Iterable[str]) -> set[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError("expected a collection of symbols")
    symbols = set(values)
    if any(not isinstance(s, str) or not s or s.strip() != s for s in symbols):
        raise ValueError("expected non-empty symbol identifiers without outer whitespace")
    return symbols


def _valid_score(value: float) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= 100 and isfinite(value))


def propose_actions(
    scores: Mapping[str, float],
    held: Iterable[str],
    *,
    top_k: int,
    min_score: float | None = None,
    protected: Iterable[str] = (),
) -> dict[str, str]:
    """Return BUY/HOLD/SELL research intents; unselected unheld names are omitted.

    Scores must come from the same eligible chart cross-section. Pass only
    strategy-owned positions in held. Exclude blocked/personal symbols from
    the decision pool or supply them as protected. Unscored or protected
    strategy holdings reserve capacity. A flat or empty cross-section cannot
    justify changing holdings. The optional minimum is inclusive.

    At a tied cutoff, prefer current holdings. If a tie among new names
    cannot fit, keep the spare slots in cash. If existing tied holdings are
    already over the cutoff, keep them all. These are symbol intents without
    sizes, prices, account mutations, or any order authority.
    """
    if type(top_k) is not int or top_k < 1:
        raise ValueError("top_k must be a positive integer")
    if min_score is not None and not _valid_score(min_score):
        raise ValueError("min_score must be a finite number between 0 and 100")

    owned = _symbols(held)
    blocked = _symbols(protected)
    eligible = _symbols(scores) - blocked
    if not all(_valid_score(score) for score in scores.values()):
        raise ValueError("all scores must be finite numbers between 0 and 100")
    if len({scores[symbol] for symbol in eligible}) < 2:
        return dict.fromkeys(sorted(owned), "HOLD")

    keep = owned - eligible
    remaining = max(0, top_k - len(keep))
    ranked = sorted(eligible, key=scores.__getitem__, reverse=True)
    for score, symbols in groupby(ranked, key=scores.__getitem__):
        if remaining == 0 or (min_score is not None and score < min_score):
            break
        group = set(symbols)
        if len(group) <= remaining:
            keep.update(group)
            remaining -= len(group)
        else:
            keep.update(group & owned)
            break

    intents = {symbol: "HOLD" if symbol in keep else "SELL" for symbol in owned}
    intents.update(dict.fromkeys(keep - owned, "BUY"))
    return dict(sorted(intents.items()))

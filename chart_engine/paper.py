"""Single-account USD paper fills at the next US session close. No broker calls."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from numbers import Real

from chart_engine.decisions import _symbols


def _day(value: date | str) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        result = date.fromisoformat(value)
        if value == result.isoformat():
            return result
    raise ValueError("expected a US session date in YYYY-MM-DD format")


def _amount(value: Real, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Real, Decimal)):
        raise ValueError(f"{name} must be a finite nonnegative amount")
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise ValueError(f"{name} must be a finite nonnegative amount")
    return result


class PaperAccount:
    """Replay consecutive exchange sessions, providing split-consistent USD closes.

    Each date must advance before scheduling its decision for the known next
    exchange session; a missing session never rolls an intent forward. Fees
    are proportional to slipped fill notional on both sides. A sale releases
    cash at the same close. New buys split cash plus estimated sale proceeds
    equally and freeze whole-share caps at the decision close. A shortfall
    at execution may reduce these quantities. A failed exit blocks its batch's
    new buys. No shorting, leverage, dividends, corporate actions, taxes or FX.
    """

    def __init__(self, initial_cash: float, *, fee_bps: float, slippage_bps: float):
        self._cash = _amount(initial_cash, "initial_cash")
        self._fee = _amount(fee_bps, "fee_bps") / 10_000
        self._slip = _amount(slippage_bps, "slippage_bps") / 10_000
        if self._fee >= 1 or self._slip >= 1:
            raise ValueError("fee_bps and slippage_bps must be below 10000")
        self._positions: dict[str, int] = {}
        self._session: date | None = None
        self._closes: dict[str, Decimal] = {}
        self._due: date | None = None
        self._plan: dict[str, tuple[str, int]] = {}

    @property
    def held(self) -> tuple[str, ...]:
        return tuple(sorted(self._positions))

    def _unit_cost(self, close: Decimal, side: str) -> Decimal:
        if side == "BUY":
            return close * (1 + self._slip) * (1 + self._fee)
        return close * (1 - self._slip) * (1 - self._fee)

    def schedule(self, actions: Mapping[str, str], *, next_session: date | str) -> None:
        due = _day(next_session)
        if self._session is None or due <= self._session or self._due is not None:
            raise ValueError("schedule once after the decision close for its next session")
        _symbols(actions)
        if any(side not in ("BUY", "SELL", "HOLD") for side in actions.values()):
            raise ValueError("unknown paper action")

        buys = sorted(s for s, side in actions.items() if side == "BUY" and s not in self._positions)
        sales = sorted(s for s, side in actions.items() if side == "SELL" and s in self._positions)
        available = self._cash + sum(
            self._positions[s] * self._unit_cost(self._closes[s], "SELL") for s in sales if s in self._closes
        )
        plan = {s: ("SELL", self._positions[s] if s in self._closes else 0) for s in sales}
        for symbol in buys:
            close = self._closes.get(symbol)
            quantity = int(available / len(buys) / self._unit_cost(close, "BUY")) if close else 0
            plan[symbol] = ("BUY", quantity)
        self._due, self._plan = due, plan

    def advance(
        self, session: date | str, closes: Mapping[str, float], *, tradable: Iterable[str] | None = None,
    ) -> dict:
        """Use only the new session's actual closes for fills and valuation.

        Missing closes should be omitted (or None). Stale prices never value
        inventory, so NAV is null when any open position cannot be marked.
        tradable limits fills independently of which positions can be marked.
        """
        today = _day(session)
        if self._session is not None and today <= self._session:
            raise ValueError("sessions must advance strictly")
        if self._due is not None and today < self._due:
            raise ValueError("advance reached a session before the declared next session")
        _symbols(closes)
        marks = {s: _amount(value, "close") for s, value in closes.items() if value is not None}
        if any(close == 0 for close in marks.values()):
            raise ValueError("a published close must be positive")
        allowed = set(marks) if tradable is None else _symbols(tradable)
        fills, skipped = [], []
        # schedule inserts exits first, then entries. All entry budgets use
        # the same cash balance after exits; skipped budgets are not reassigned.
        buy_slots = sum(side == "BUY" for side, _ in self._plan.values())
        per_buy = None
        failed_exit = False
        for symbol, (side, requested) in self._plan.items():
            if side == "BUY" and per_buy is None:
                per_buy = self._cash / buy_slots
            reason = None
            if today != self._due:
                reason = "missed_session"
            elif symbol not in marks:
                reason = "missing_close"
            elif symbol not in allowed:
                reason = "ineligible"
            elif requested == 0:
                reason = "no_decision_price_or_quantity"
            elif side == "BUY" and failed_exit:
                reason = "exit_unfilled"
            quantity = requested
            if side == "BUY" and reason is None:
                quantity = min(requested, int(per_buy / self._unit_cost(marks[symbol], "BUY")))
                if quantity == 0:
                    reason = "insufficient_cash"
            if reason:
                skipped.append({"symbol": symbol, "action": side, "reason": reason})
                failed_exit = failed_exit or side == "SELL"
                continue

            close = marks[symbol]
            buy = side == "BUY"
            price = close * (1 + self._slip if buy else 1 - self._slip)
            gross = quantity * price
            fee = gross * self._fee
            if buy:
                self._cash -= gross + fee
                self._positions[symbol] = quantity
            else:
                self._cash += gross - fee
                del self._positions[symbol]
            fills.append({
                "decision_session": self._session.isoformat(), "session": today.isoformat(),
                "symbol": symbol, "action": side, "requested_quantity": requested, "quantity": quantity,
                "close": float(close), "price": float(price), "fee": float(fee),
                "slippage_cost": float(quantity * abs(price - close)),
            })

        self._due, self._plan = None, {}
        self._session, self._closes = today, marks
        unpriced = sorted(set(self._positions) - marks.keys())
        nav = None if unpriced else float(self._cash + sum(q * marks[s] for s, q in self._positions.items()))
        return {"session": today.isoformat(), "cash": float(self._cash), "positions": dict(self._positions),
                "nav": nav, "unpriced": unpriced, "fills": fills, "skipped": skipped}

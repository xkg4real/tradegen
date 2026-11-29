"""Point-in-time, one-account daily paper replay. All prices and cash are USD."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import date

from chart_engine.paper import PaperAccount


def run_paper(monitor, start: date, end: date, *, initial_cash: float,
              fee_bps: float, slippage_bps: float) -> Iterator[dict]:
    """Score at each known close and simulate orders at the next session close.

    Signal charts and raw fill/mark prices are separate inputs. A held split,
    dividend, or missing corporate-action attestation interrupts the replay:
    the account has no event ledger for share adjustments or distributions.
    Publication cutoffs, sessions and account eligibility come from the monitor.
    """
    if monitor.mode != "replay":
        raise ValueError("paper replay requires an archived point-in-time replay source")
    if type(start) is not date or type(end) is not date or end < start:
        raise ValueError("paper replay requires an ordered session date range")
    account = PaperAccount(initial_cash, fee_bps=fee_bps, slippage_bps=slippage_bps)
    previous_day = None
    missing_plan_marks = set()
    for day in monitor.sessions(start, end):
        if not start <= day <= end or previous_day is not None and day <= previous_day:
            raise ValueError("replay calendar contains unordered or out-of-range sessions")
        # Skipping a calendar session could hide a split or distribution in inventory.
        if account.held and previous_day is not None and monitor.next_session(previous_day) != day:
            raise ValueError(f"{day}: missing session for held securities")
        previous_day = day
        when = monitor.session_close(day)
        execution_time = monitor.execution_close(day)
        events = monitor.paper_events(day, when)
        for symbol in account.held:
            event = events.get(symbol, "unknown")
            if event != "none":
                raise ValueError(f"{day}: corporate action for holding {symbol}: {event}")

        fill_eligibility_error = None
        try:
            # Permission published after the venue close cannot release a
            # queued simulated order retroactively at that close's price.
            eligible = monitor.eligible_at(execution_time)
        except (ValueError, FileNotFoundError) as exc:
            eligible = ()
            fill_eligibility_error = str(exc) or "unavailable universe"
        reason = fill_eligibility_error if when == execution_time else None
        marks = monitor.replay_prices(day, when)
        tradable = {symbol for symbol in eligible if events.get(symbol) == "none"}
        if any(marks.get(symbol) is None for symbol in account.held):
            tradable.clear()
            reason = reason or "missing raw close for a holding"
        record = account.advance(day, marks, tradable=tradable)
        execution_gaps = {}
        for skip in record["skipped"]:
            symbol, cause = skip["symbol"], skip["reason"]
            if cause in {"missing_close", "missed_session"}:
                execution_gaps[symbol] = cause
            elif cause == "no_decision_price_or_quantity" and symbol in missing_plan_marks:
                execution_gaps[symbol] = "missing_decision_close"
            elif cause == "ineligible" and events.get(symbol) not in {"none", "split", "dividend"}:
                execution_gaps[symbol] = "unverified_corporate_action"
        missing_plan_marks.clear()
        proposals = {}
        scores = {}
        status = "unavailable"
        if reason is None:
            try:
                snapshot = monitor.snapshot_at(when, held=account.held)
            except (ValueError, FileNotFoundError) as exc:
                reason = str(exc) or "unavailable snapshot"
        if reason is None:
            status = snapshot["status"]
            if status == "ready":
                for row in snapshot["rows"]:
                    if row.get("score") is not None:
                        scores[row["symbol"]] = row["score"]
                    if row["action"] != "WATCH":
                        proposals[row["symbol"]] = row["action"]
            else:
                reason = snapshot.get("reason") or snapshot.get("message") or status

        due = None
        if day < end and any(side in {"BUY", "SELL"} for side in proposals.values()):
            next_day = monitor.next_session(day)
            if next_day <= end:
                account.schedule(proposals, next_session=next_day)
                missing_plan_marks = {symbol for symbol, side in proposals.items()
                                      if side in {"BUY", "SELL"} and marks.get(symbol) is None}
                due = next_day.isoformat()
        yield {**record, "status": status, "reason": reason,
               "fill_eligibility_error": fill_eligibility_error, "execution_data_gaps": execution_gaps,
               "scores": scores,
               "proposals": proposals, "next_session": due}

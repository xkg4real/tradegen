"""Read a chart snapshot, or replay its daily decisions in a single paper account."""
import argparse
from datetime import date
import json
import sys

from .monitor import ChartMonitor
from .replay import run_paper


def _paper(monitor, args):
    if monitor.top_k is None:
        raise ValueError("paper replay requires explicit top_k")
    expected = len(monitor.sessions(args.start, args.end))
    reported = ready = valued = verified = fills = 0
    last_nav = error = None
    try:
        for row in run_paper(monitor, args.start, args.end, initial_cash=args.cash,
                             fee_bps=args.fee_bps, slippage_bps=args.slippage_bps):
            print(json.dumps(row, ensure_ascii=False, allow_nan=False))
            reported += 1
            decision_ready = row["status"] == "ready"
            last_nav = row["nav"]
            ready += decision_ready
            valued += last_nav is not None
            if (decision_ready and last_nav is not None and row["fill_eligibility_error"] is None
                    and not row["execution_data_gaps"]):
                verified += 1
            fills += len(row["fills"])
    except (ValueError, OSError, KeyError, TypeError) as exc:
        error = str(exc) or type(exc).__name__
    complete = error is None and expected > 0 and expected == reported == verified
    if error:
        outcome = "aborted"
    elif complete:
        outcome = "complete_with_fills" if fills else "complete_no_fills"
    else:
        outcome = "partial" if verified else "no_verified_sessions"
    summary = dict(type="paper_summary", outcome=outcome, expected_sessions=expected,
                   reported_sessions=reported, ready_sessions=ready, marked_sessions=valued,
                   verified_sessions=verified, fills=fills, error=error,
                   net_return_pct=(last_nav / args.cash - 1) * 100 if complete and args.cash > 0 else None)
    print(json.dumps(summary, ensure_ascii=False, allow_nan=False), file=sys.stderr)
    if error:
        return 1
    return 0 if complete else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snap = commands.add_parser("snapshot", help="one dated replay or current Toss price observation")
    paper = commands.add_parser("paper", help="chronological USD paper account (JSON lines)")
    for cmd in (snap, paper):
        cmd.add_argument("--config", required=True)
    paper.add_argument("--start", required=True, type=date.fromisoformat)
    paper.add_argument("--end", required=True, type=date.fromisoformat)
    paper.add_argument("--cash", required=True, type=float)
    paper.add_argument("--fee-bps", required=True, type=float)
    paper.add_argument("--slippage-bps", required=True, type=float)
    args = parser.parse_args()
    try:
        monitor = ChartMonitor.from_config(args.config)
        if args.command == "snapshot":
            result = monitor.refresh()
            print(json.dumps(result, ensure_ascii=False, allow_nan=False))
            return 0 if result["status"] == "ready" else 2
        return _paper(monitor, args)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"TRADEGEN: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

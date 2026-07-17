"""
run.py — entrypoint. This is PAPER-ONLY: it never places a real order, only
reads public market data via ccxt and simulates fills/fees/funding locally.

Usage:
    python run.py --backtest --months 3
    python run.py --live-paper --poll-seconds 300
    python run.py --live-paper --poll-seconds 300 --iterations 5   # for a bounded test run

Both modes print a rich dashboard at the end (backtest) or after every poll
(live-paper).
"""

from __future__ import annotations

import argparse

from rich.console import Console

import config
import ledger
import metrics
import simulator
from dashboard import build_display


def main():
    parser = argparse.ArgumentParser(description="Funding-rate-arbitrage PAPER-TRADING simulator (never trades real money).")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--backtest", action="store_true", help="Replay historical funding + prices.")
    mode.add_argument("--live-paper", action="store_true", help="Poll real market data and paper-trade forward.")

    parser.add_argument("--months", type=int, default=3, help="Backtest lookback window, in months.")
    parser.add_argument("--notional", type=float, default=config.DEFAULT_NOTIONAL_USD, help="Target notional per position (USD).")
    parser.add_argument("--leverage", type=int, default=config.DEFAULT_LEVERAGE, choices=range(1, config.MAX_LEVERAGE + 1), help="Perp short leverage (1-3x).")
    parser.add_argument("--poll-seconds", type=int, default=300, help="live-paper: seconds between polls.")
    parser.add_argument("--iterations", type=int, default=None, help="live-paper: stop after N polls (omit to run forever).")

    args = parser.parse_args()
    console = Console()

    if args.backtest:
        result = simulator.backtest(months=args.months, notional=args.notional, leverage=args.leverage, log=console.print)
        closed = result["closed"]
        console.print(build_display(open_positions=[], closed_positions=closed))
        console.print(f"\n[bold]{len(closed)} simulated trades closed.[/bold]")

    elif args.live_paper:
        try:
            state = simulator.live_paper(
                notional=args.notional, leverage=args.leverage,
                poll_seconds=args.poll_seconds, max_iterations=args.iterations,
                log=console.print,
            )
            console.print(build_display(state["open"], state["closed"]))
        except KeyboardInterrupt:
            console.print("\n[bold]Stopped. State saved to data_store/ledger.json — resume anytime with --live-paper.[/bold]")


if __name__ == "__main__":
    main()

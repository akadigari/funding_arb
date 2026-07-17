"""
dashboard.py — rich terminal view of open positions, the funding ledger,
running P&L, and alerts. Modeled after funding_scanner.py's style.
"""

from __future__ import annotations

from datetime import datetime, timezone

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

import config
import metrics
from position import Position


def build_positions_table(open_positions: list[Position]) -> Table:
    table = Table(title="Open Positions", expand=False)
    table.add_column("Symbol")
    table.add_column("Notional", justify="right")
    table.add_column("Lev", justify="right")
    table.add_column("Contracts", justify="right")
    table.add_column("Cum. Funding", justify="right")
    table.add_column("Liq Dist.", justify="right")   # NOW (latest check)
    table.add_column("Worst", justify="right")       # lifetime closest approach
    table.add_column("Held", justify="right")

    for p in open_positions:
        held_days = (datetime.now(timezone.utc).timestamp() * 1000 - p.entry_time_ms) / (1000 * 60 * 60 * 24)
        liq_style = "bold red" if p.last_liq_pct < config.LIQ_ALERT_THRESHOLD_PCT else "green"
        table.add_row(
            config.base_asset(p.symbol),
            f"${p.notional_usd:,.0f}",
            f"{p.leverage}x",
            str(p.perp_contracts),
            f"${p.cumulative_funding:+.2f}",
            Text(f"{p.last_liq_pct:.1f}%", style=liq_style),
            f"{p.closest_liq_pct:.1f}%",
            f"{held_days:.1f}d",
        )
    return table


def build_funding_ledger_table(open_positions: list[Position], last_n: int = 10) -> Table:
    table = Table(title="Funding Ledger (most recent events)", expand=False)
    table.add_column("Symbol")
    table.add_column("Time (UTC)")
    table.add_column("Rate", justify="right")
    table.add_column("Payment", justify="right")
    table.add_column("Cumulative", justify="right")

    events = []
    for p in open_positions:
        for e in p.funding_ledger[-last_n:]:
            events.append((p.symbol, e))
    events.sort(key=lambda x: x[1].timestamp_ms, reverse=True)

    for symbol, e in events[:last_n]:
        style = "green" if e.payment_usd >= 0 else "red"
        table.add_row(
            config.base_asset(symbol),
            datetime.fromtimestamp(e.timestamp_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
            f"{e.funding_rate*100:+.4f}%",
            Text(f"${e.payment_usd:+.2f}", style=style),
            f"${e.cumulative_usd:+.2f}",
        )
    return table


def build_metrics_panel(closed_positions: list[Position]) -> Panel:
    summary = metrics.summarize(closed_positions)
    v = metrics.verdict(summary)

    body = Text()
    body.append(f"Closed trades: {summary['count']}\n")
    body.append(f"Total P&L: ${summary['total_pnl']:+.2f}\n")
    body.append(f"Avg ROI: {summary['avg_roi']*100:.2f}%   "
                f"Aggregate annualized (dollar-days weighted): {summary['agg_annualized_roi']*100:.2f}%\n")
    body.append(f"Win rate: {summary['win_rate']*100:.0f}%   Avg hold: {summary['avg_holding_days']:.1f}d\n")
    body.append(f"Funding captured: ${summary['total_funding_captured']:+.2f}   "
                f"Fees paid: ${summary['total_fees_paid']:.2f}   "
                f"Basis drift: ${summary['total_basis_drift']:+.2f}\n")
    body.append(f"Closest liq approach: {summary['max_liq_proximity_low']:.1f}%   "
                f"Funding flips: {summary['total_funding_flips']}   "
                f"Liquidations: {summary['liquidation_count']}\n\n")
    body.append(v, style="bold cyan" if "REAL EDGE" in v else "bold yellow")

    return Panel(body, title="Metrics", expand=False)


def build_alerts(open_positions: list[Position]) -> Text | None:
    lines = []
    for p in open_positions:
        if p.last_liq_pct < config.LIQ_ALERT_THRESHOLD_PCT:
            lines.append(f"  ⚠ {config.base_asset(p.symbol)}: liq distance {p.last_liq_pct:.1f}% — rebalance needed")
        if p.liquidated:
            lines.append(f"  !!! {config.base_asset(p.symbol)}: LIQUIDATED")
    if not lines:
        return None
    text = Text("ALERTS\n", style="bold red")
    for l in lines:
        text.append(l + "\n", style="red")
    return text


def build_display(open_positions: list[Position], closed_positions: list[Position]) -> Group:
    header = Text()
    header.append(f"  FUNDING-ARB PAPER SIM — {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S UTC}\n", style="bold cyan")
    header.append(f"  {config.PRICE_FEED_NOTE}\n", style="italic dim")

    parts = [header, build_positions_table(open_positions)]
    if open_positions:
        parts.append(build_funding_ledger_table(open_positions))
    alerts = build_alerts(open_positions)
    if alerts:
        parts.append(alerts)
    parts.append(build_metrics_panel(closed_positions))
    return Group(*parts)

"""
metrics.py — aggregate stats across closed (and open) positions.

Section 7 of the spec: this is what "it works" looks like, or doesn't.
"""

from __future__ import annotations

from position import Position


def summarize(closed: list[Position]) -> dict:
    if not closed:
        return {
            "count": 0, "total_pnl": 0.0, "avg_roi": 0.0, "avg_annualized_roi": 0.0,
            "agg_annualized_roi": 0.0, "win_rate": 0.0, "avg_holding_days": 0.0,
            "total_funding_captured": 0.0, "total_fees_paid": 0.0, "total_basis_drift": 0.0,
            "max_liq_proximity_low": 100.0, "total_funding_flips": 0, "total_funding_events": 0,
            "liquidation_count": 0,
        }

    total_pnl = sum(p.total_pnl for p in closed)
    wins = sum(1 for p in closed if p.total_pnl > 0)
    total_funding = sum(p.cumulative_funding for p in closed)
    total_fees = sum(p.entry_cost + p.spot_exit_fee + p.perp_exit_fee + p.liquidation_fee_paid for p in closed)
    total_drift = sum(
        p.mark_to_market(p.exit_spot, p.exit_mark)["net_price_pnl"] for p in closed
    )
    holding_days = [p.holding_days for p in closed if p.holding_days is not None]

    # Aggregate annualized ROI weighted by DOLLAR-DAYS of capital deployed —
    # a plain mean of per-trade annualized figures lets one lucky 8-hour
    # trade (annualized x1095) drown out a month-long grind. This is the
    # number the verdict gates on.
    dollar_days = sum(
        p.capital_at_risk * (p.holding_days or 0.0) for p in closed
    )
    agg_annualized = (total_pnl / dollar_days) * 365.0 if dollar_days > 0 else 0.0

    return {
        "count": len(closed),
        "total_pnl": total_pnl,
        "avg_roi": sum(p.roi for p in closed) / len(closed),
        "avg_annualized_roi": sum(p.annualized_roi for p in closed) / len(closed),
        "agg_annualized_roi": agg_annualized,
        "win_rate": wins / len(closed),
        "avg_holding_days": sum(holding_days) / len(holding_days) if holding_days else 0.0,
        "total_funding_captured": total_funding,
        "total_fees_paid": total_fees,
        "total_basis_drift": total_drift,
        "max_liq_proximity_low": min(p.closest_liq_pct for p in closed),
        "total_funding_flips": sum(p.funding_flip_count for p in closed),
        "total_funding_events": sum(len(p.funding_ledger) for p in closed),
        "liquidation_count": sum(1 for p in closed if p.liquidated),
    }


def verdict(summary: dict) -> str:
    """
    Section 7's honesty rule: only call it a real edge if annualized ROI is
    clearly positive after fees, liquidation proximity stayed comfortable,
    AND funding flips (a proxy for surviving compressed/negative regimes)
    didn't dominate the ledger.
    """
    if summary["count"] == 0:
        return "NO DATA — no trades closed yet."

    reasons = []
    ok = True

    if summary["total_pnl"] <= 0:
        ok = False
        reasons.append(f"total P&L is ${summary['total_pnl']:+.2f} (not positive)")

    if summary["agg_annualized_roi"] <= 0:
        ok = False
        reasons.append(f"aggregate annualized ROI is {summary['agg_annualized_roi']*100:.1f}% (not clearly positive)")

    if summary["max_liq_proximity_low"] < 15.0:
        ok = False
        reasons.append(f"got within {summary['max_liq_proximity_low']:.1f}% of liquidation at least once")

    # Flips normalized by funding EPOCHS, not trade count — a 60-epoch trade
    # with 3 flips is healthier than three 2-epoch trades with 1 flip each.
    flip_fraction = (
        summary["total_funding_flips"] / summary["total_funding_events"]
        if summary["total_funding_events"] else 0.0
    )
    if flip_fraction > 0.15:
        ok = False
        reasons.append(f"funding flipped sign in {flip_fraction*100:.0f}% of epochs — "
                       "this may be a compressed/choppy-funding regime artifact")

    if summary["total_fees_paid"] > summary["total_funding_captured"]:
        ok = False
        reasons.append("fees paid exceeded funding captured — churn ate the edge")

    if ok:
        return (f"LOOKS LIKE A REAL EDGE: {summary['win_rate']*100:.0f}% win rate, "
                f"{summary['agg_annualized_roi']*100:.1f}% aggregate annualized ROI after fees, "
                f"liquidation proximity stayed comfortable.")
    return "NOT YET CONFIRMED: " + "; ".join(reasons)

"""
signals.py — entry and exit gates.

This is the "should I open/close a position" logic, kept separate from
position math (position.py) and execution (simulator.py) so the rules can
be read and tested on their own.
"""

from __future__ import annotations

from dataclasses import dataclass

import config


@dataclass
class EntryDecision:
    should_enter: bool
    reasons: list[str]           # why it passed, or why it was rejected
    positive_streak_days: float  # how many days funding_history has been positive+stable
    breakeven_days: float | None


def positive_streak_days(history: list[dict]) -> float:
    """
    Walk the funding history BACKWARD from the most recent entry and count
    how many consecutive days funding has stayed positive. History is a
    list of {"timestamp_ms", "funding_rate"} ordered oldest -> newest.
    """
    if not history:
        return 0.0

    streak_epochs = 0
    for entry in reversed(history):
        if entry["funding_rate"] <= 0:
            break
        streak_epochs += 1

    return streak_epochs * config.FUNDING_EPOCH_HOURS / 24.0


def is_funding_stable(history: list[dict]) -> bool:
    """
    Stability check: funding must have been positive for at least
    MIN_FUNDING_STABILITY_DAYS, i.e. the streak covers the whole lookback
    window we asked for (no negative epochs anywhere in the recent window).
    """
    streak = positive_streak_days(history)
    return streak >= config.MIN_FUNDING_STABILITY_DAYS


def breakeven_days(round_trip_cost_usd: float, funding_rate_8h: float, perp_notional: float) -> float | None:
    """
    Section 4.6: how many days of funding at the CURRENT rate does it take
    to pay back the round-trip fees? None if funding_rate_8h <= 0 (never
    breaks even by holding — funding is paying you nothing or draining you).
    """
    if funding_rate_8h <= 0 or perp_notional <= 0:
        return None
    expected_daily_funding = funding_rate_8h * config.FUNDING_EPOCHS_PER_DAY * perp_notional
    if expected_daily_funding <= 0:
        return None
    return round_trip_cost_usd / expected_daily_funding


def evaluate_entry(symbol: str, funding_now: dict, history: list[dict], notional: float,
                   mark_price: float) -> EntryDecision:
    """
    Section 5 entry gate:
      - funding positive & stable 5-7 days (via history)
      - funding_8h > ENTRY_MIN_FUNDING_8H
      - breakeven_days < the historical positive-funding streak length
    """
    reasons = []
    rate = funding_now["funding_rate"]
    streak = positive_streak_days(history)

    stable = is_funding_stable(history)
    reasons.append(
        f"{'PASS' if stable else 'FAIL'}: positive-funding streak {streak:.1f}d "
        f"(need >= {config.MIN_FUNDING_STABILITY_DAYS}d)"
    )

    rate_ok = rate > config.ENTRY_MIN_FUNDING_8H
    reasons.append(
        f"{'PASS' if rate_ok else 'FAIL'}: funding_8h {rate*100:.4f}% "
        f"(need > {config.ENTRY_MIN_FUNDING_8H*100:.4f}%)"
    )

    # Round-trip cost estimate — same contract arithmetic Position.open_new
    # uses, so the pre-trade break-even matches what the position will
    # actually pay (a hand-waved contract count here can flip the gate).
    contract_size = config.CONTRACT_SIZE.get(symbol, 1.0)
    est_contracts = max(1, round(notional / (contract_size * mark_price)))
    est_perp_notional = est_contracts * contract_size * mark_price
    est_round_trip = (
        2 * config.SPOT_FEE_PCT * est_perp_notional      # spot in + out
        + 2 * config.PERP_FEE_PER_CONTRACT * est_contracts
    )
    be_days = breakeven_days(est_round_trip, rate, est_perp_notional)

    be_ok = be_days is not None and be_days < streak
    if be_days is None:
        reasons.append("FAIL: break-even undefined (funding not positive)")
    else:
        reasons.append(
            f"{'PASS' if be_ok else 'FAIL'}: breakeven {be_days:.1f}d "
            f"< positive streak {streak:.1f}d"
        )

    should_enter = stable and rate_ok and be_ok
    return EntryDecision(should_enter, reasons, streak, be_days)


def evaluate_exit(funding_now_rate: float, basis_drift_pct: float) -> tuple[bool, str]:
    """
    Section 5 exit gate: close when funding decays below EXIT_MAX_FUNDING_8H
    (or goes negative), or basis drift exceeds the configured band.
    """
    if funding_now_rate < config.EXIT_MAX_FUNDING_8H:
        return True, f"funding decayed to {funding_now_rate*100:.4f}% (< {config.EXIT_MAX_FUNDING_8H*100:.4f}%)"
    if abs(basis_drift_pct) > config.BASIS_DRIFT_EXIT_PCT:
        return True, f"basis drift {basis_drift_pct*100:.2f}% exceeds band {config.BASIS_DRIFT_EXIT_PCT*100:.2f}%"
    return False, ""

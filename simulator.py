"""
simulator.py — the paper engine.

Two modes, both driving the SAME position math (position.py) and the SAME
entry/exit gates (signals.py):

  * backtest(months)   — replay historical funding + price data over the
                          past N months, all at once, and report what the
                          strategy would have earned. Fast, good first read.
  * live_paper(...)     — poll real funding/prices on a loop, accrue for
                          real, persist state across restarts. The honest
                          forward test (Section 8 of the spec).

Neither mode EVER places a real order — both only read market data.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import ccxt

import config
import data
import ledger
import signals
from position import Position


def _now_ms() -> int:
    return int(time.time() * 1000)


# ----------------------------------------------------------------------------
# Shared open/close helpers
# ----------------------------------------------------------------------------
def try_open(symbol: str, funding_now: dict, history: list[dict], spot_price: float,
             mark_price: float, now_ms: int, notional: float, leverage: int,
             log=print) -> Position | None:
    decision = signals.evaluate_entry(symbol, funding_now, history, notional, mark_price)

    log(f"\n--- PRE-TRADE CHECKLIST: {config.base_asset(symbol)} @ {datetime.fromtimestamp(now_ms/1000, tz=timezone.utc)} ---")
    log(f"  symbol={symbol}  notional=${notional:,.2f}  leverage={leverage}x  margin=isolated")
    log(f"  funding_8h={funding_now['funding_rate']*100:.4f}%")
    for r in decision.reasons:
        log(f"  {r}")

    if not decision.should_enter:
        log("  -> ENTRY REJECTED")
        return None

    pos = Position.open_new(symbol, notional, spot_price, mark_price, leverage, now_ms)
    log(f"  -> ENTRY OK: {pos.perp_contracts} contracts, spot_qty={pos.spot_qty:.6f}, "
        f"entry_cost=${pos.entry_cost:.2f}, perp_notional=${pos.perp_notional:,.2f}")

    overshoot = abs(pos.perp_notional - notional) / notional
    if overshoot > 0.25:
        log(f"  !! SIZING WARNING: contract rounding moved actual notional "
            f"${pos.perp_notional:,.2f} vs requested ${notional:,.2f} "
            f"({overshoot*100:.0f}% off) — contracts are coarse relative to this notional.")
    return pos


def try_close(pos: Position, funding_now_rate: float, spot_price: float, mark_price: float,
              now_ms: int, log=print, pre_close=None) -> bool:
    """
    pre_close: optional callable run once we KNOW the position is closing but
    before Position.close() — live-paper uses it to credit funding settled
    since the last full epoch, so sub-8h holds don't close with $0 funding.
    """
    if pos.liquidated:
        if pre_close:
            pre_close(pos)
        pos.close(spot_price, mark_price, now_ms, reason="liquidated")
        log(f"  -> CLOSED (liquidated @ ${pos.exit_mark:,.2f}): total_pnl=${pos.total_pnl:.2f}")
        return True

    mtm = pos.mark_to_market(spot_price, mark_price)
    should_exit, reason = signals.evaluate_exit(funding_now_rate, mtm["basis_drift_pct"])
    if not should_exit:
        return False

    if pre_close:
        pre_close(pos)
    pos.close(spot_price, mark_price, now_ms, reason=reason)
    log(f"  -> CLOSED ({reason}): total_pnl=${pos.total_pnl:.2f}  roi={pos.roi*100:.2f}%  "
        f"annualized={pos.annualized_roi*100:.2f}%  held={pos.holding_days:.1f}d")
    return True


def check_liquidation(pos: Position, price: float, log=print) -> float:
    """Update liq distance at `price`; alert / mark liquidated as needed."""
    liq_pct = pos.price_to_liquidation_pct(price)
    if liq_pct < config.LIQ_ALERT_THRESHOLD_PCT:
        log(f"  !! ALERT: {config.base_asset(pos.symbol)} liq distance {liq_pct:.1f}% "
            f"< {config.LIQ_ALERT_THRESHOLD_PCT}% — rebalance needed (move spot gains to perp margin)")
    if liq_pct <= 0 and not pos.liquidated:
        pos.mark_liquidated()
        log(f"  !!! LIQUIDATED: {config.base_asset(pos.symbol)} — ${config.LIQUIDATION_FEE:.2f} fee simulated")
    return liq_pct


def process_epoch(pos: Position, funding_rate: float, spot_price: float, mark_price: float,
                   epoch_ms: int, log=print, high_price: float | None = None):
    """
    One funding epoch for one open position: accrue funding, check liq, MTM.
    high_price (backtest): the intra-epoch mark HIGH — a spike that touched
    the liquidation price mid-epoch liquidates even if the close recovered.
    """
    event = pos.accrue_funding(funding_rate, epoch_ms, cur_mark=mark_price)

    if high_price is not None and high_price > mark_price:
        check_liquidation(pos, high_price, log=log)
    if pos.liquidated:
        liq_pct = 0.0
    else:
        liq_pct = check_liquidation(pos, mark_price, log=log)

    log(f"  [{config.base_asset(pos.symbol)}] epoch {datetime.fromtimestamp(epoch_ms/1000, tz=timezone.utc):%Y-%m-%d %H:%M} "
        f"rate={funding_rate*100:+.4f}% payment=${event.payment_usd:+.2f} "
        f"cum=${event.cumulative_usd:+.2f} liq_dist={liq_pct:.1f}%")


# ----------------------------------------------------------------------------
# Backtest mode
# ----------------------------------------------------------------------------
def backtest(months: int = 3, notional: float = None, leverage: int = None, log=print) -> dict:
    """
    Replay funding_rate_history + OHLCV closes over the past `months` for
    each symbol in the universe, running the exact same entry/exit gates
    and position math as live-paper would. Single-position-at-a-time per
    symbol (opens when the gate passes, holds until the exit gate fires).
    """
    notional = notional or config.DEFAULT_NOTIONAL_USD
    leverage = leverage or config.DEFAULT_LEVERAGE

    closed_positions: list[Position] = []

    for symbol in config.UNIVERSE:
        log(f"\n=== Backtesting {symbol} over last {months} months ===")
        since = data.get_perp_exchange().milliseconds() - months * 30 * 24 * 60 * 60 * 1000

        funding_epochs = data.fetch_funding_history(symbol, days=months * 30, limit=5000)
        if not funding_epochs:
            log(f"  no funding history returned for {symbol}, skipping")
            continue

        # Kraken's spot OHLC endpoint only serves the most recent ~720 candles
        # and IGNORES `since` beyond that — with 1h candles a "3-month" backtest
        # silently becomes a 30-day one. Pick the coarsest-necessary timeframe
        # so 720 candles actually span the requested window.
        window_days = months * 30
        if window_days <= 25:
            timeframe, tf_ms = "1h", 60 * 60 * 1000
        elif window_days <= 115:
            timeframe, tf_ms = "4h", 4 * 60 * 60 * 1000
        else:
            timeframe, tf_ms = "1d", 24 * 60 * 60 * 1000

        # Real spot AND real perp-mark candles (separately!) so basis drift
        # (4.4) is genuine, not assumed away by reusing one price series.
        spot_candles = _fetch_ohlcv_paginated(data.get_spot_exchange(), data._spot_symbol(symbol), since, timeframe=timeframe, tf_ms=tf_ms)
        mark_candles = _fetch_ohlcv_paginated(data.get_perp_exchange(), symbol, since, timeframe=timeframe, tf_ms=tf_ms)
        spot_by_ts = {c[0]: c[4] for c in spot_candles}
        mark_by_ts = {c[0]: c[4] for c in mark_candles}
        # candle HIGHS: a spike that touched the liquidation price mid-epoch
        # must liquidate even if the epoch closed lower (Section 8.4).
        mark_high_by_ts = {c[0]: c[2] for c in mark_candles}

        if not spot_by_ts or not mark_by_ts:
            log(f"  no price history returned for {symbol}, skipping")
            continue

        # No silent truncation: say out loud how much of the window we really got.
        actual_start = max(min(spot_by_ts), min(mark_by_ts))
        covered_days = (max(max(spot_by_ts), max(mark_by_ts)) - actual_start) / (24 * 60 * 60 * 1000)
        if covered_days < window_days * 0.9:
            log(f"  !! COVERAGE WARNING: price data spans only {covered_days:.0f} of the "
                f"requested {window_days} days ({timeframe} candles) — funding epochs "
                f"outside that range are skipped, so this is effectively a {covered_days:.0f}-day backtest.")
        else:
            log(f"  price coverage: {covered_days:.0f} days of {timeframe} candles for a {window_days}-day window")

        # Price-matching tolerance scales with the candle width (a funding epoch
        # must find a candle within half a candle-width to be replayed).
        tolerance_ms = max(tf_ms, 4 * 60 * 60 * 1000)

        open_pos: Position | None = None

        # NOTE on timing: epochs are stamped at their bucket END (data.py), so
        # at ts every hourly rate inside fr is already settled — the entry
        # gate below consumes only trailing data, no lookahead.
        for i, fr in enumerate(funding_epochs):
            ts = fr["timestamp_ms"]
            spot_price = _nearest_price(spot_by_ts, ts, tolerance_ms)
            mark_price = _nearest_price(mark_by_ts, ts, tolerance_ms)
            if spot_price is None or mark_price is None:
                continue

            if open_pos is None:
                history_window = funding_epochs[max(0, i - 21):i + 1]  # ~7 days of 8h epochs
                pos = try_open(symbol, fr, history_window, spot_price, mark_price, ts, notional, leverage, log=log)
                if pos:
                    open_pos = pos
                continue

            high_price = _nearest_price(mark_high_by_ts, ts, tolerance_ms)
            process_epoch(open_pos, fr["funding_rate"], spot_price, mark_price, ts, log=log,
                          high_price=high_price)
            if try_close(open_pos, fr["funding_rate"], spot_price, mark_price, ts, log=log):
                closed_positions.append(open_pos)
                open_pos = None

        if open_pos is not None:
            # force-close at the end of the backtest window for a clean report
            last_ts = funding_epochs[-1]["timestamp_ms"]
            last_spot = _nearest_price(spot_by_ts, last_ts, tolerance_ms)
            last_mark = _nearest_price(mark_by_ts, last_ts, tolerance_ms)
            open_pos.close(last_spot, last_mark, last_ts, reason="backtest window ended")
            closed_positions.append(open_pos)
            log(f"  -> force-closed at window end: total_pnl=${open_pos.total_pnl:.2f}")

    return {"closed": closed_positions}


def _fetch_ohlcv_paginated(ex, symbol: str, since_ms: int, timeframe: str = "1h",
                            tf_ms: int = 60 * 60 * 1000, limit: int = 1000) -> list:
    """
    Page forward with `since` until we reach "now", deduping by timestamp.
    NOTE: Kraken SPOT ignores `since` beyond its most-recent-720-candles cap,
    so pagination can't reach further back there — the backtest compensates
    by choosing a coarse-enough timeframe (see the caller) and reports the
    actual coverage it got.
    """
    now_ms = ex.milliseconds()
    all_candles: dict[int, list] = {}
    cursor = since_ms
    while cursor < now_ms:
        batch = ex.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor, limit=limit)
        if not batch:
            break
        for c in batch:
            all_candles[c[0]] = c
        last_ts = batch[-1][0]
        if last_ts <= cursor:
            break
        cursor = last_ts + tf_ms  # advance one candle past the last one we got
        if len(batch) < 2:
            break
    return [all_candles[t] for t in sorted(all_candles)]


def _nearest_price(price_by_ts: dict, ts: int, tolerance_ms: int = 4 * 60 * 60 * 1000):
    if ts in price_by_ts:
        return price_by_ts[ts]
    candidates = [t for t in price_by_ts if abs(t - ts) < tolerance_ms]
    if not candidates:
        return None
    nearest_ts = min(candidates, key=lambda t: abs(t - ts))
    return price_by_ts[nearest_ts]


# ----------------------------------------------------------------------------
# Live-paper mode
# ----------------------------------------------------------------------------
def _backfill_funding(pos: Position, spot_price: float, mark_price: float,
                       include_partial: bool = False, log=print):
    """
    Credit every hourly funding settlement since the position's last ledger
    event, grouped into 8-settlement epochs. This is how live-paper stays
    honest across restarts, laptop sleeps, and poll jitter: instead of one
    trailing-window guess per poll (which permanently drops any gap longer
    than 8h), we replay the venue's ACTUAL settled history.

    include_partial: also accrue a final sub-8-settlement chunk — used right
    before closing, so a position held <8h doesn't exit with $0 funding.
    """
    anchor_ms = pos.funding_ledger[-1].timestamp_ms if pos.funding_ledger else pos.entry_time_ms
    try:
        hourly = data._fetch_hourly_funding(pos.symbol, since_ms=anchor_ms)
    except (ccxt.NetworkError, ccxt.ExchangeError) as exc:
        log(f"  !! funding backfill failed for {pos.symbol}: {exc.__class__.__name__} — will retry next cycle")
        return
    rows = [h for h in hourly if h["timestamp_ms"] > anchor_ms]

    n = config.FUNDING_EPOCH_HOURS
    i = 0
    while i + n <= len(rows):
        chunk = rows[i:i + n]
        epoch_rate = sum(c["funding_rate"] for c in chunk)
        process_epoch(pos, epoch_rate, spot_price, mark_price,
                      chunk[-1]["timestamp_ms"], log=log)
        i += n

    if include_partial and i < len(rows):
        chunk = rows[i:]
        partial_rate = sum(c["funding_rate"] for c in chunk)
        event = pos.accrue_funding(partial_rate, chunk[-1]["timestamp_ms"], cur_mark=mark_price)
        log(f"  [{config.base_asset(pos.symbol)}] closing partial epoch "
            f"({len(chunk)}h settled): payment=${event.payment_usd:+.2f} "
            f"cum=${event.cumulative_usd:+.2f}")


def live_paper_step(state: dict, notional: float, leverage: int, log=print) -> dict:
    """One polling iteration across the whole universe. Mutates & returns state."""
    open_by_symbol = {p.symbol: p for p in state["open"]}

    for symbol in config.UNIVERSE:
        try:
            snap = data.fetch_snapshot(symbol)
        except (ccxt.NetworkError, ccxt.ExchangeError) as exc:
            log(f"  !! data fetch failed for {symbol}: {exc.__class__.__name__} — skipping this cycle")
            continue

        rate = snap["funding"]["funding_rate"]
        spot_price = snap["spot_price"]
        mark_price = snap["mark_price"]
        now_ms = snap["fetched_at_ms"]

        pos = open_by_symbol.get(symbol)
        if pos is None:
            history = data.fetch_funding_history(symbol, days=config.MAX_FUNDING_STABILITY_DAYS)
            new_pos = try_open(symbol, snap["funding"], history, spot_price, mark_price,
                                now_ms, notional, leverage, log=log)
            if new_pos:
                state["open"].append(new_pos)
            continue

        # Replay all fully-settled epochs since the last ledger event (zero
        # on a tight poll loop, several after downtime — nothing is dropped).
        _backfill_funding(pos, spot_price, mark_price, log=log)

        # Liquidation can't wait for the next epoch boundary: check the
        # current mark every poll (funding drain + price move together).
        if not pos.liquidated:
            check_liquidation(pos, mark_price, log=log)

        closed = try_close(
            pos, rate, spot_price, mark_price, now_ms, log=log,
            # Right before the close executes, credit whatever settled hours
            # haven't formed a full epoch yet — sub-8h holds earn their funding.
            pre_close=lambda p: _backfill_funding(p, spot_price, mark_price,
                                                   include_partial=True, log=log),
        )
        if closed:
            state["open"].remove(pos)
            state["closed"].append(pos)

    ledger.save(state["open"], state["closed"])
    return state


def live_paper(notional: float = None, leverage: int = None, poll_seconds: int = 300,
                max_iterations: int | None = None, log=print):
    notional = notional or config.DEFAULT_NOTIONAL_USD
    leverage = leverage or config.DEFAULT_LEVERAGE
    state = ledger.load()
    log(f"Loaded {len(state['open'])} open, {len(state['closed'])} closed positions from disk.")

    i = 0
    while max_iterations is None or i < max_iterations:
        log(f"\n=== live-paper poll @ {datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC ===")
        state = live_paper_step(state, notional, leverage, log=log)
        i += 1
        if max_iterations is None or i < max_iterations:
            time.sleep(poll_seconds)

    return state

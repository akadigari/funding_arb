"""
data.py — thin ccxt wrappers for prices and funding.

Everything here is READ-ONLY. No API key is used or needed; ccxt's public
endpoints are enough for funding rates, funding history, and tickers.

Two exchanges, both Kraken (see config.py for why): spot prices come from
Kraken spot, perp price + funding come from Kraken Futures. Kraken Futures
reports funding HOURLY, so this module aggregates 8 consecutive hourly
rates into one 8h epoch before handing data to the rest of the codebase —
everything downstream (position.py, signals.py) just sees "one funding
event per FUNDING_EPOCH_HOURS", exactly like the spec describes.
"""

from __future__ import annotations

import time

import ccxt

import config

_spot_exchange = None
_perp_exchange = None


def get_spot_exchange():
    global _spot_exchange
    if _spot_exchange is None:
        exchange_class = getattr(ccxt, config.SPOT_FEED_EXCHANGE)
        _spot_exchange = exchange_class({"enableRateLimit": True})
    return _spot_exchange


def get_perp_exchange():
    global _perp_exchange
    if _perp_exchange is None:
        exchange_class = getattr(ccxt, config.PERP_FEED_EXCHANGE)
        _perp_exchange = exchange_class({"enableRateLimit": True})
        _perp_exchange.load_markets()
    return _perp_exchange


def _spot_symbol(symbol: str) -> str:
    """"BTC/USD:USD" (perp) -> "BTC/USD" (spot)."""
    return symbol.split(":")[0]


def _aggregate_hourly_to_epochs(hourly: list[dict], epoch_hours: int = None) -> list[dict]:
    """
    Sum consecutive hourly funding rates into fixed-width epochs aligned to
    unix-epoch boundaries. Summing rates (rather than averaging) is correct:
    funding_payment = rate * (contracts x mark), and the contract count is
    constant across the bucket for a held position (residual error is only
    intra-bucket mark drift).

    Two subtleties this handles explicitly:
      * Each epoch is stamped at its bucket END (start + 8h) — the moment all
        of its hourly settlements are known. Stamping at the start would give
        a backtest up to 7h of future information at decision time.
      * Edge buckets (the window's first/last) usually hold fewer than 8
        hourly rows. Their sum is a per-k-hours rate, not per-8h — comparing
        it raw against 8h-calibrated thresholds understates funding. We scale
        partial buckets to an 8h equivalent and report `n_hours` so callers
        can tell full epochs from extrapolated ones.
    """
    epoch_hours = epoch_hours or config.FUNDING_EPOCH_HOURS
    if not hourly:
        return []
    bucket_ms = epoch_hours * 60 * 60 * 1000
    buckets: dict[int, list[float]] = {}
    for h in hourly:
        bucket_start = (h["timestamp_ms"] // bucket_ms) * bucket_ms
        buckets.setdefault(bucket_start, []).append(h["funding_rate"])
    return [
        {
            "timestamp_ms": start + bucket_ms,           # bucket END = fully settled
            "funding_rate": sum(rates) * epoch_hours / len(rates),  # 8h equivalent
            "n_hours": len(rates),
        }
        for start, rates in sorted(buckets.items())
    ]


def _fetch_hourly_funding(symbol: str, since_ms: int, limit: int = 1000) -> list[dict]:
    """
    Fetch ALL hourly funding settlements since `since_ms`, paginating forward.

    ccxt's krakenfutures keeps the OLDEST `limit` rows after `since` and
    silently drops the newest — so a single un-paginated call over a long
    window loses the most recent months. We page with a since-cursor until
    a batch comes back short, deduping by timestamp.
    """
    ex = get_perp_exchange()
    all_rows: dict[int, float] = {}
    cursor = since_ms
    while True:
        raw = ex.fetch_funding_rate_history(symbol, since=cursor, limit=limit)
        if not raw:
            break
        for r in raw:
            all_rows[r["timestamp"]] = float(r["fundingRate"])
        last_ts = max(r["timestamp"] for r in raw)
        if len(raw) < limit or last_ts <= cursor:
            break
        cursor = last_ts + 1
    return [
        {"timestamp_ms": ts, "funding_rate": rate}
        for ts, rate in sorted(all_rows.items())
    ]


def fetch_current_funding(symbol: str) -> dict:
    """
    Return a trailing 8h-EQUIVALENT funding rate from the most recent (up to)
    8 hourly settlements, scaled to 8h when fewer are available so a partial
    window doesn't masquerade as "funding decayed". This is what the entry/
    exit gates and the pre-trade checklist compare against
    config.ENTRY_MIN_FUNDING_8H etc.

    Returns: {"symbol", "funding_rate" (decimal per 8h), "next_funding_ms",
              "n_hours" (settlements actually observed), "partial" (bool)}
    """
    ex = get_perp_exchange()
    since = ex.milliseconds() - 9 * 60 * 60 * 1000
    hourly = _fetch_hourly_funding(symbol, since, limit=20)
    recent = hourly[-8:] if hourly else []
    n = len(recent)
    rate_8h = sum(h["funding_rate"] for h in recent) * (8 / n) if n else 0.0
    next_funding_ms = (recent[-1]["timestamp_ms"] + 60 * 60 * 1000) if recent else None
    return {
        "symbol": symbol,
        "funding_rate": rate_8h,
        "next_funding_ms": next_funding_ms,
        "n_hours": n,
        "partial": n < 8,
    }


def fetch_funding_history(symbol: str, days: int = 8, limit: int = 1000) -> list[dict]:
    """
    Return recent funding-rate history as SETTLED 8h epochs, oldest first:
    [{"timestamp_ms" (bucket end), "funding_rate" (8h equiv), "n_hours"}, ...]

    The trailing in-progress bucket (end still in the future) is dropped —
    gates should only ever see completed epochs.
    """
    ex = get_perp_exchange()
    now_ms = ex.milliseconds()
    since = now_ms - days * 24 * 60 * 60 * 1000
    hourly = _fetch_hourly_funding(symbol, since, limit=limit)
    epochs = _aggregate_hourly_to_epochs(hourly)
    return [e for e in epochs if e["timestamp_ms"] <= now_ms]


def fetch_spot_price(symbol: str) -> float:
    """Spot last price for the base asset, in USD, from Kraken spot."""
    ex = get_spot_exchange()
    ticker = ex.fetch_ticker(_spot_symbol(symbol))
    return float(ticker["last"])


def fetch_mark_price(symbol: str) -> float:
    """Perp mark price in USD (what liquidation/PnL math is based on)."""
    ex = get_perp_exchange()
    ticker = ex.fetch_ticker(symbol)
    info = ticker.get("info", {})
    mark = info.get("markPrice")
    return float(mark) if mark else float(ticker["last"])


def fetch_snapshot(symbol: str) -> dict:
    """One-shot bundle of everything the simulator's epoch loop needs."""
    return {
        "symbol": symbol,
        "spot_price": fetch_spot_price(symbol),
        "mark_price": fetch_mark_price(symbol),
        "funding": fetch_current_funding(symbol),
        "fetched_at_ms": int(time.time() * 1000),
    }

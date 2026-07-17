"""
config.py — every tunable number for the funding-arb paper simulator lives here.

Nothing in this file talks to the network or does math. It's just the
"rulebook": which coins we trade, what Kraken US actually charges, and the
risk gates from the spec (leverage caps, entry/exit thresholds, etc).
Change behavior by editing values here, not by hunting through the other
modules.
"""

# ----------------------------------------------------------------------------
# Universe — v1 is BTC and ETH only (deepest liquidity, lowest slippage).
# Symbol format matches ccxt's krakenfutures perpetual naming
# ("BTC/USD:USD" = the PF_XBTUSD perpetual).
# ----------------------------------------------------------------------------
UNIVERSE = ["BTC/USD:USD", "ETH/USD:USD"]

# Human-readable label for a symbol, e.g. "BTC/USD:USD" -> "BTC"
def base_asset(symbol: str) -> str:
    return symbol.split("/")[0]

# ----------------------------------------------------------------------------
# Data feed — where we READ prices/funding from.
#
# The spec's v1 plan was "Binance as feed, Kraken US as execution rules."
# In practice Binance's global API returns HTTP 451 (geo-blocked) for US
# IPs, and Binance.US carries no perpetual futures at all (not legal for US
# retail). So this sim reads directly from KRAKEN: spot prices from Kraken
# spot, and perp price/funding from Kraken Futures (ccxt id "krakenfutures",
# the same infra Kraken US perps run on). This sidesteps the feed/execution
# mismatch entirely — the paper numbers already match the real venue.
#
# Kraken Futures settles funding HOURLY (not in native 8h buckets like
# Binance). We sum 8 consecutive hourly rates into one 8h epoch in data.py
# so the rest of the codebase (position.py, signals.py) can treat every
# funding tick as one FUNDING_EPOCH_HOURS-long epoch, per the spec.
# ----------------------------------------------------------------------------
SPOT_FEED_EXCHANGE = "kraken"          # ccxt exchange id for spot prices
PERP_FEED_EXCHANGE = "krakenfutures"   # ccxt exchange id for perp price/funding
PRICE_FEED_NOTE = (
    "Prices & funding sourced live from Kraken spot + Kraken Futures (public, no key). "
    "Kraken settles funding hourly; this sim sums 8 consecutive hourly rates into one "
    "8h epoch to match the spec's funding cycle. Fee schedule below is Kraken US's."
)

# ----------------------------------------------------------------------------
# Kraken US fee schedule (the venue this sim pretends to execute on)
# ----------------------------------------------------------------------------
PERP_FEE_PER_CONTRACT = 0.15    # flat USD, PER SIDE (entry and exit each pay this)
SPOT_FEE_PCT = 0.0040           # 0.40% taker, low-volume tier (configurable)
LIQUIDATION_FEE = 10.0          # flat USD if a perp position gets liquidated

# Kraken US Derivatives (CFTC-regulated, launched via NinjaTrader Clearing /
# Bitnomial Exchange in 2026) is a genuinely new product — its exact contract
# specs aren't fully published yet as of this writing. Bitnomial's confirmed
# "Deci" BTC contract = 0.1 BTC/contract (support.kraken.com + bitnomial.com);
# ETH is set to the same order of magnitude by analogy, UNVERIFIED.
# VERIFY both against Kraken's live contract-specification page before
# sizing any real position — this flat-per-contract fee model only makes
# sense with a coarse denomination like this, not 1-contract-per-whole-coin.
CONTRACT_SIZE = {
    "BTC/USD:USD": 0.1,   # confirmed: Bitnomial "Deci" BTC contract
    "ETH/USD:USD": 0.1,   # UNVERIFIED assumption — check before going live
}

# ----------------------------------------------------------------------------
# Funding mechanics
# ----------------------------------------------------------------------------
FUNDING_EPOCH_HOURS = 8         # funding accrues every 8h
FUNDING_EPOCHS_PER_DAY = 24 // FUNDING_EPOCH_HOURS   # = 3
FUNDING_SETTLE_HOUR_CT = 15     # aggregated + applied as one cash adjustment @ 3pm CT

# ----------------------------------------------------------------------------
# Risk rules — hard-coded, non-negotiable (Section 5 of the spec)
# ----------------------------------------------------------------------------
MARGIN_MODE = "isolated"        # never cross margin
MAX_LEVERAGE = 3                # 1x-3x on the short, never more
DEFAULT_LEVERAGE = 2
MAINTENANCE_MARGIN_PCT = 0.005  # 0.5% maintenance margin (typical for BTC/ETH perps)
CAPITAL_SPLIT = 0.5             # 50/50: spot value == perp margin, notionally
RESERVE_PCT = 0.30              # keep 30% of capital in reserve, unallocated
LIQ_ALERT_THRESHOLD_PCT = 15.0  # alert when price_to_liq_% drops below this

# ----------------------------------------------------------------------------
# Entry / exit gates (Section 5 + 4.6)
# ----------------------------------------------------------------------------
MIN_FUNDING_STABILITY_DAYS = 5      # funding must be positive & stable this long...
MAX_FUNDING_STABILITY_DAYS = 7      # ...(5-7 day window checked via history)
ENTRY_MIN_FUNDING_8H = 0.0001       # 0.01% per 8h minimum to even consider entering
EXIT_MAX_FUNDING_8H = 0.00005       # 0.005% per 8h — below this (or negative), exit
BASIS_DRIFT_EXIT_PCT = 0.01         # exit if |net_price_pnl| / notional exceeds 1%

# ----------------------------------------------------------------------------
# Position sizing
# ----------------------------------------------------------------------------
# Needs to be large enough that rounding to whole contracts (0.1 BTC each,
# ~$6k notional at $60k BTC) doesn't overshoot the target badly. At $1,000
# a single minimum contract would be a 6x overshoot — see CONTRACT_SIZE note.
DEFAULT_NOTIONAL_USD = 10_000.0   # target notional per paper position

# ----------------------------------------------------------------------------
# Persistence — anchored to this module's directory, NOT the cwd, so
# restarting --live-paper from a different directory finds the same ledger
# instead of silently starting a fresh one (abandoning open positions).
# ----------------------------------------------------------------------------
import os as _os

DATA_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "data_store")
LEDGER_FILE = _os.path.join(DATA_DIR, "ledger.json")

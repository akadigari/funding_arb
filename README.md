# funding_arb — funding-rate arbitrage paper simulator

## What it does

Tests a "cash and carry" trade: buy a coin (BTC or ETH) on the spot market,
and at the same time short an equal dollar amount of that coin's perpetual
futures contract, using leverage. Because you own the coin AND are short the
same amount of it, the two price legs cancel out — if the price goes up,
spot gains and the short loses about the same amount, and the other way
around too. That's called being **delta-neutral**: the trade's value
shouldn't ride on which way the price moves.

The reason to do this: perpetual futures use a **funding rate** to keep
their price tied to the spot price. When more traders are long than short,
the longs pay the shorts a fee every 8 hours. If that rate stays positive,
holding the short side collects that fee over and over, while the price
risk is canceled out by holding the spot coin too. That collected funding,
after fees, is the "edge" this tool is trying to measure.

**This is a PAPER simulator only.** It never places a real order anywhere —
every function in this project only reads public market prices; there is no
code path that can send an order to an exchange.

## How it works

- Data comes from **Kraken** — both the spot price feed and the perpetual
  futures feed, through the `ccxt` library, no API key needed, read-only.
  The original plan was to read prices from Binance and only borrow
  Kraken's fee schedule for execution, but Binance's global site blocks US
  IP addresses (HTTP 451) and Binance.US doesn't offer perpetual futures to
  US retail traders at all. So this project reads live data straight from
  Kraken end to end, which actually makes the paper numbers more honest —
  there's no mismatch between where the data comes from and where a real
  trade would happen.
- Kraken pays out funding every hour, not every 8 hours like some other
  exchanges. This tool adds up 8 hours of hourly rates into one "epoch" so
  the rest of the code can treat funding as one lump sum every 8 hours,
  which is how the strategy is designed to work.
- Before opening a trade, an entry checklist (`signals.py`) has to pass:
  funding has to have been positive and steady for 5 to 7 days in a row,
  the current funding rate has to clear a minimum bar, and the round-trip
  trading fees have to pay themselves back in funding income before that
  positive streak would historically have run out.
- Once a trade is open, it's checked every epoch: funding gets added to (or,
  if the rate goes negative, subtracted from) a running total, and the tool
  tracks how close the leveraged short is to being liquidated (forced
  closed for running out of margin).
- A trade closes when the funding rate drops below a floor (or turns
  negative), or when the hedge has drifted too far out of balance (spot and
  perp prices moving apart more than expected — "basis drift").
- Two ways to run it: `--backtest` replays real historical Kraken data over
  the past N months all at once, so you get a fast first read on whether
  the idea would have worked. `--live-paper` polls live data on a loop and
  paper-trades forward in real time, saving state to disk so you can stop
  and restart without losing track of open positions.

## Quick start

```bash
cd funding_arb
python3 -m pip install -r requirements.txt

python3 run.py --backtest --months 3

python3 run.py --live-paper --poll-seconds 300 --iterations 5   # bounded test run, stops after 5 polls
python3 run.py --live-paper --poll-seconds 300                  # runs until you press Ctrl+C
```

Both modes print a table dashboard at the end (backtest) or after every poll
(live-paper): open positions, recent funding payments, running P&L, and a
plain pass/fail verdict on whether the strategy looks like a real edge.

## Files

```
config.py     every number the strategy runs on — which coins, fee schedule,
              leverage cap, entry/exit thresholds
data.py       read-only price and funding-rate fetches from Kraken
              (spot + futures), no key needed
signals.py    the entry and exit rules, kept separate so they're easy to
              read and test on their own
position.py   the math for one open trade — funding added up over time,
              mark-to-market check, distance to liquidation
simulator.py  the two run modes: backtest() and live_paper() — both call
              the same position/signals code, so the numbers mean the same
              thing either way
ledger.py     saves and loads open/closed positions to
              data_store/ledger.json, so live-paper survives being stopped
              and restarted
metrics.py    turns a batch of closed trades into a summary and a pass/fail
              verdict on whether this looks like a real edge
dashboard.py  builds the terminal tables (positions, funding ledger,
              alerts, metrics) using the `rich` library
run.py        command-line entry point; --backtest or --live-paper
```

## Requirements

- Python 3 (tested on 3.14)
- `pip install -r requirements.txt` → `ccxt`, `rich`, `pytest`
- No API key needed — Kraken's public endpoints cover everything this tool
  reads.

## Honest caveats (read before trusting any number this prints)

1. **Contract size for ETH is unverified.** Kraken US's derivatives product
   is new (launched in 2026 via NinjaTrader Clearing / Bitnomial Exchange)
   and its full contract specs aren't all published yet. The BTC contract
   size (0.1 BTC per contract — the Bitnomial "Deci" contract) is confirmed
   against Kraken's and Bitnomial's own pages. The ETH contract size in
   `config.py` is set to the same size *as a guess by analogy*, not
   confirmed. Check it against Kraken's live contract-spec page before
   sizing any position for real — the fee model (a flat fee per contract)
   only makes sense if the contract size is right.
2. **Paper only, always.** No API keys are used anywhere in this project,
   and there is no code path that can place a real order — both
   `--backtest` and `--live-paper` only read public market data and
   simulate fills, fees, and funding locally.
3. Kraken settles funding hourly instead of the 8-hour cycle this strategy
   is built around, so this tool sums 8 hourly rates into one epoch. That's
   a close match to a venue that natively pays every 8 hours, but not a
   perfect one — there's some rounding at the edges of a backtest window
   (partial first/last epochs get scaled up to a "per 8h" equivalent).
4. `metrics.verdict()` only calls it a "real edge" if total P&L is
   positive, the aggregate annualized ROI is clearly positive after fees,
   the position never got dangerously close to liquidation, funding didn't
   flip sign too often (a sign of a choppy/compressed-funding market rather
   than a stable edge), and fees paid didn't exceed funding collected.
   Anything else prints `NOT YET CONFIRMED` with the specific reason why.

## Tests

```bash
python3 -m pytest tests/ -q
```

Checks the core math: that the spot leg and the short-perp leg actually
cancel out on a price move (delta-neutral), that funding payments have the
right sign and add up correctly, that fees are calculated the way the
exchange actually charges them, and that position sizing keeps the hedge
tight after rounding to whole contracts.

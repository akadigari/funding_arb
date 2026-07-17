"""
position.py — the Position dataclass: everything about one open (or closed)
delta-neutral trade (long spot + short perp).

This is where Section 4 of the spec (the math) lives. The funding ledger
(4.3) is the product — read that method first if you're new to this file.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import config


@dataclass
class FundingEvent:
    timestamp_ms: int
    funding_rate: float      # decimal, per 8h epoch
    payment_usd: float       # signed: positive = we received, negative = we paid
    cumulative_usd: float    # running total after this event


@dataclass
class Position:
    symbol: str
    notional_usd: float
    leverage: int

    entry_spot: float
    entry_mark: float
    entry_time_ms: int

    spot_qty: float
    perp_contracts: int
    perp_notional: float          # actual notional after rounding contracts (4.1)

    spot_entry_fee: float
    perp_entry_fee: float

    funding_ledger: list[FundingEvent] = field(default_factory=list)
    cumulative_funding: float = 0.0
    funding_flip_count: int = 0     # how many times a payment's sign flipped
    _last_payment_sign: int = 0

    closest_liq_pct: float = 100.0  # closest the position EVER got to liquidation
    last_liq_pct: float = 100.0     # liquidation distance at the LAST check (current)
    liquidated: bool = False
    liquidation_fee_paid: float = 0.0

    closed: bool = False
    exit_spot: float | None = None
    exit_mark: float | None = None
    exit_time_ms: int | None = None
    spot_exit_fee: float = 0.0
    perp_exit_fee: float = 0.0
    total_pnl: float | None = None
    roi: float | None = None
    annualized_roi: float | None = None
    close_reason: str = ""

    # ------------------------------------------------------------------
    # 4.1 / 4.2 — construction helper
    # ------------------------------------------------------------------
    @classmethod
    def open_new(cls, symbol: str, notional: float, spot_price: float, mark_price: float,
                 leverage: int, entry_time_ms: int) -> "Position":
        contract_size = config.CONTRACT_SIZE.get(symbol, 1.0)

        # Round the perp side to a whole number of contracts first...
        perp_contracts = max(1, round(notional / (contract_size * mark_price)))
        perp_notional = perp_contracts * contract_size * mark_price

        # ...then re-match the spot leg to the ACTUAL perp notional so the
        # hedge is tight (spec 4.1: "re-match the spot leg... so the hedge
        # is tight").
        spot_qty = perp_notional / spot_price

        spot_entry_fee = config.SPOT_FEE_PCT * (spot_qty * spot_price)
        perp_entry_fee = config.PERP_FEE_PER_CONTRACT * perp_contracts

        return cls(
            symbol=symbol,
            notional_usd=perp_notional,
            leverage=leverage,
            entry_spot=spot_price,
            entry_mark=mark_price,
            entry_time_ms=entry_time_ms,
            spot_qty=spot_qty,
            perp_contracts=perp_contracts,
            perp_notional=perp_notional,
            spot_entry_fee=spot_entry_fee,
            perp_entry_fee=perp_entry_fee,
        )

    @property
    def entry_cost(self) -> float:
        return self.spot_entry_fee + self.perp_entry_fee

    @property
    def contract_size(self) -> float:
        return config.CONTRACT_SIZE.get(self.symbol, 1.0)

    # ------------------------------------------------------------------
    # 4.3 — funding accrual (THE core loop; this ledger is the product)
    # ------------------------------------------------------------------
    def accrue_funding(self, funding_rate: float, timestamp_ms: int,
                       cur_mark: float | None = None) -> FundingEvent:
        """
        Apply one 8h funding epoch. We are SHORT the perp, so:
          funding_rate > 0 (longs pay shorts) -> WE RECEIVE  -> payment is POSITIVE
          funding_rate < 0 (shorts pay longs)  -> WE PAY      -> payment is NEGATIVE

        Real venues charge funding on the CURRENT mark value of the position
        (contracts x contract_size x mark), not the entry-time notional — pass
        cur_mark when you have it. Falls back to entry notional if not given.
        """
        live_notional = (
            self.perp_contracts * self.contract_size * cur_mark
            if cur_mark else self.perp_notional
        )
        payment = funding_rate * live_notional
        self.cumulative_funding += payment

        sign = 1 if payment > 0 else (-1 if payment < 0 else 0)
        if sign != 0 and self._last_payment_sign != 0 and sign != self._last_payment_sign:
            self.funding_flip_count += 1
        if sign != 0:
            self._last_payment_sign = sign

        event = FundingEvent(
            timestamp_ms=timestamp_ms,
            funding_rate=funding_rate,
            payment_usd=payment,
            cumulative_usd=self.cumulative_funding,
        )
        self.funding_ledger.append(event)
        return event

    # ------------------------------------------------------------------
    # 4.4 — mark-to-market (proves delta-neutrality / catches basis drift)
    # ------------------------------------------------------------------
    def mark_to_market(self, cur_spot: float, cur_mark: float) -> dict:
        spot_pnl = self.spot_qty * (cur_spot - self.entry_spot)
        # Short: gains when price falls, loses when price rises.
        perp_pnl = -self.perp_contracts * self.contract_size * (cur_mark - self.entry_mark)
        net_price_pnl = spot_pnl + perp_pnl
        basis_drift_pct = net_price_pnl / self.notional_usd if self.notional_usd else 0.0
        return {
            "spot_pnl": spot_pnl,
            "perp_pnl": perp_pnl,
            "net_price_pnl": net_price_pnl,
            "basis_drift_pct": basis_drift_pct,
        }

    # ------------------------------------------------------------------
    # 4.7 — liquidation distance for the short leg (isolated margin)
    # ------------------------------------------------------------------
    def _funding_drain_pct(self) -> float:
        """
        Funding PAID (negative cumulative_funding) drains margin exactly like
        an adverse price move. A USD loss of F against the position's margin
        is equivalent to a price rise of F / perp_notional (isolated margin:
        equity = notional/L + funding - price_move x notional hits mm x notional).
        """
        if self.cumulative_funding >= 0 or self.perp_notional <= 0:
            return 0.0
        return (-self.cumulative_funding) / self.perp_notional

    def price_to_liquidation_pct(self, cur_mark: float) -> float:
        """
        For a short at leverage L with maintenance margin mm, liquidation
        happens roughly when price RISES by (1/L - mm) from entry.
        We express "distance remaining" as a percentage of that budget that
        hasn't been used up yet, ALSO subtracting any funding paid.
        """
        liq_budget_pct = (1.0 / self.leverage) - config.MAINTENANCE_MARGIN_PCT
        if liq_budget_pct <= 0:
            return 0.0

        price_move_pct = (cur_mark - self.entry_mark) / self.entry_mark
        used_pct = max(price_move_pct, 0.0) + self._funding_drain_pct()
        remaining = (liq_budget_pct - used_pct) / liq_budget_pct * 100.0
        remaining = max(0.0, min(100.0, remaining))

        self.last_liq_pct = remaining
        self.closest_liq_pct = min(self.closest_liq_pct, remaining)
        return remaining

    def liquidation_price(self) -> float:
        """The mark price at which the short would be liquidated, given the
        margin already eroded by any funding paid."""
        liq_budget_pct = (1.0 / self.leverage) - config.MAINTENANCE_MARGIN_PCT
        return self.entry_mark * (1.0 + max(liq_budget_pct - self._funding_drain_pct(), 0.0))

    def needs_rebalance(self, cur_mark: float) -> bool:
        """
        Delta-neutral in theory, but only stays that way if spot gains are
        moved to shore up perp margin during a rising-price squeeze on the
        short leg. Flag (educational) when we're within the alert band.
        """
        return self.price_to_liquidation_pct(cur_mark) < config.LIQ_ALERT_THRESHOLD_PCT

    def mark_liquidated(self):
        self.liquidated = True
        self.liquidation_fee_paid = config.LIQUIDATION_FEE
        self.closest_liq_pct = 0.0
        self.last_liq_pct = 0.0

    @property
    def capital_at_risk(self) -> float:
        """
        The cash the trade actually ties up: the full spot purchase PLUS the
        perp margin (notional / leverage). ROI must divide by this, not by
        the hedged notional — dividing by notional alone inflates ROI ~1.5x
        at 2x leverage.
        """
        return self.spot_qty * self.entry_spot + self.perp_notional / self.leverage

    # ------------------------------------------------------------------
    # 4.5 — exit
    # ------------------------------------------------------------------
    def close(self, cur_spot: float, cur_mark: float, exit_time_ms: int, reason: str):
        # A liquidated short is seized AT the liquidation price — isolated
        # margin caps the perp loss there. Marking it at whatever the price
        # was when we noticed would let the loss exceed the posted margin.
        # The $10 liquidation fee replaces the normal perp exit fee.
        if self.liquidated:
            cur_mark = self.liquidation_price()
            self.perp_exit_fee = 0.0
        else:
            self.perp_exit_fee = config.PERP_FEE_PER_CONTRACT * self.perp_contracts

        self.exit_spot = cur_spot
        self.exit_mark = cur_mark
        self.exit_time_ms = exit_time_ms
        self.close_reason = reason

        self.spot_exit_fee = config.SPOT_FEE_PCT * (self.spot_qty * cur_spot)

        mtm = self.mark_to_market(cur_spot, cur_mark)
        exit_cost = self.spot_exit_fee + self.perp_exit_fee

        self.total_pnl = (
            self.cumulative_funding
            + mtm["net_price_pnl"]
            - self.entry_cost
            - exit_cost
            - self.liquidation_fee_paid
        )
        base = self.capital_at_risk
        self.roi = self.total_pnl / base if base else 0.0

        # Floor at one funding epoch: annualizing a minutes-long trade x365
        # produces meaningless four-digit percentages.
        min_days = config.FUNDING_EPOCH_HOURS / 24.0
        holding_days = max((exit_time_ms - self.entry_time_ms) / (1000 * 60 * 60 * 24), min_days)
        self.annualized_roi = self.roi * (365.0 / holding_days)
        self.closed = True

    @property
    def holding_days(self) -> float | None:
        if self.exit_time_ms is None:
            return None
        return (self.exit_time_ms - self.entry_time_ms) / (1000 * 60 * 60 * 24)

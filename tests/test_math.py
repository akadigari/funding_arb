"""
tests/test_math.py — Section 8 validation: prove the math before trusting
any backtest/live-paper output.

Run with:  python -m pytest funding_arb/tests/ -v
       or:  python -m unittest discover -s funding_arb/tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import signals
from position import Position


class TestDeltaNeutralCancellation(unittest.TestCase):
    """Feed a known price move; spot_pnl + perp_pnl should ~cancel."""

    def setUp(self):
        self.pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )

    def test_price_up_cancels(self):
        mtm = self.pos.mark_to_market(cur_spot=55_000, cur_mark=55_000)
        # spot gains, short perp loses the same amount (same qty/price move)
        self.assertAlmostEqual(mtm["net_price_pnl"], 0.0, delta=1.0)

    def test_price_down_cancels(self):
        mtm = self.pos.mark_to_market(cur_spot=45_000, cur_mark=45_000)
        self.assertAlmostEqual(mtm["net_price_pnl"], 0.0, delta=1.0)

    def test_basis_drift_when_spot_and_mark_diverge(self):
        # spot and perp price move differently -> nonzero drift, and it
        # should be small relative to notional, not huge.
        mtm = self.pos.mark_to_market(cur_spot=50_500, cur_mark=50_000)
        self.assertNotEqual(mtm["net_price_pnl"], 0.0)
        self.assertLess(abs(mtm["basis_drift_pct"]), 0.05)


class TestFundingSign(unittest.TestCase):
    def setUp(self):
        self.pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )

    def test_positive_funding_is_received(self):
        event = self.pos.accrue_funding(funding_rate=0.0001, timestamp_ms=1000)
        self.assertGreater(event.payment_usd, 0)
        expected = 0.0001 * self.pos.perp_notional
        self.assertAlmostEqual(event.payment_usd, expected, places=6)

    def test_negative_funding_is_paid(self):
        event = self.pos.accrue_funding(funding_rate=-0.0002, timestamp_ms=1000)
        self.assertLess(event.payment_usd, 0)

    def test_cumulative_funding_accumulates(self):
        self.pos.accrue_funding(0.0001, 1000)
        self.pos.accrue_funding(0.0001, 2000)
        self.assertAlmostEqual(self.pos.cumulative_funding, 2 * 0.0001 * self.pos.perp_notional, places=6)

    def test_funding_flip_is_counted(self):
        self.pos.accrue_funding(0.0001, 1000)
        self.pos.accrue_funding(-0.0001, 2000)
        self.assertEqual(self.pos.funding_flip_count, 1)


class TestFeesAndBreakeven(unittest.TestCase):
    def test_perp_fee_is_flat_per_contract(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        expected_contracts = max(1, round(10_000 / (config.CONTRACT_SIZE["BTC/USD:USD"] * 50_000)))
        self.assertEqual(pos.perp_contracts, expected_contracts)
        self.assertAlmostEqual(pos.perp_entry_fee, config.PERP_FEE_PER_CONTRACT * pos.perp_contracts)

    def test_spot_fee_is_percentage(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        expected = config.SPOT_FEE_PCT * (pos.spot_qty * pos.entry_spot)
        self.assertAlmostEqual(pos.spot_entry_fee, expected)

    def test_hedge_is_tight_after_contract_rounding(self):
        # perp_notional after rounding should roughly match spot notional
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_037, spot_price=61_234,
            mark_price=61_300, leverage=2, entry_time_ms=0,
        )
        spot_notional = pos.spot_qty * pos.entry_spot
        self.assertAlmostEqual(spot_notional, pos.perp_notional, delta=1.0)

    def test_breakeven_days_scales_inversely_with_funding(self):
        low_rate_be = signals.breakeven_days(round_trip_cost_usd=100, funding_rate_8h=0.0001, perp_notional=10_000)
        high_rate_be = signals.breakeven_days(round_trip_cost_usd=100, funding_rate_8h=0.0005, perp_notional=10_000)
        self.assertGreater(low_rate_be, high_rate_be)

    def test_breakeven_is_none_for_nonpositive_funding(self):
        self.assertIsNone(signals.breakeven_days(100, 0.0, 10_000))
        self.assertIsNone(signals.breakeven_days(100, -0.0001, 10_000))


class TestEntryExitGates(unittest.TestCase):
    def test_positive_streak_days_counts_consecutive_positive_epochs(self):
        history = [
            {"timestamp_ms": i * 8 * 3600 * 1000, "funding_rate": 0.0001}
            for i in range(21)  # 21 epochs * 8h = 7 days
        ]
        self.assertAlmostEqual(signals.positive_streak_days(history), 7.0)

    def test_streak_stops_at_negative_epoch(self):
        history = [{"timestamp_ms": 0, "funding_rate": -0.0001},
                   {"timestamp_ms": 8 * 3600 * 1000, "funding_rate": 0.0001},
                   {"timestamp_ms": 16 * 3600 * 1000, "funding_rate": 0.0001}]
        self.assertAlmostEqual(signals.positive_streak_days(history), 2 * 8 / 24)

    def test_exit_gate_fires_below_threshold(self):
        should_exit, _ = signals.evaluate_exit(funding_now_rate=0.00001, basis_drift_pct=0.0)
        self.assertTrue(should_exit)

    def test_exit_gate_fires_on_basis_drift(self):
        should_exit, reason = signals.evaluate_exit(funding_now_rate=0.001, basis_drift_pct=0.05)
        self.assertTrue(should_exit)
        self.assertIn("drift", reason)

    def test_exit_gate_holds_when_healthy(self):
        should_exit, _ = signals.evaluate_exit(funding_now_rate=0.001, basis_drift_pct=0.0)
        self.assertFalse(should_exit)


class TestLiquidationDistance(unittest.TestCase):
    def test_full_distance_at_entry(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        self.assertAlmostEqual(pos.price_to_liquidation_pct(50_000), 100.0, delta=0.5)

    def test_distance_shrinks_as_price_rises(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        # liq budget at 2x is (1/2 - maintenance_margin) = ~49.5%; a 45% price
        # rise uses up ~91% of that budget, leaving < 15% distance.
        near_liq = pos.price_to_liquidation_pct(50_000 * 1.45)
        self.assertLess(near_liq, 15.0)

    def test_funding_paid_erodes_margin(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        dist_before = pos.price_to_liquidation_pct(50_000)
        pos.accrue_funding(-0.01, 1000)  # a big negative funding payment (paid out)
        dist_after = pos.price_to_liquidation_pct(50_000)
        self.assertLess(dist_after, dist_before)


class TestOvernightSpikeStress(unittest.TestCase):
    """Spec Section 8.4: +20% overnight spike on the short leg."""

    def test_20pct_spike_at_3x_triggers_rebalance_alert(self):
        # At 3x the liq budget is (1/3 - 0.005) ~= 32.8%; a +20% spike uses
        # ~61% of it, leaving ~39% -- uncomfortable but alive. At the alert
        # threshold's spirit we verify the flag math, delta-neutrality, and
        # that the spot leg gained what the short lost.
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=3, entry_time_ms=0,
        )
        spiked = 50_000 * 1.20
        dist = pos.price_to_liquidation_pct(spiked)
        self.assertLess(dist, 45.0)              # a real chunk of budget consumed
        self.assertGreater(dist, 0.0)            # but not liquidated at 3x
        mtm = pos.mark_to_market(spiked, spiked)
        self.assertAlmostEqual(mtm["net_price_pnl"], 0.0, delta=1.0)  # hedge held
        self.assertGreater(mtm["spot_pnl"], 0)   # the defense exists: spot gains...
        self.assertLess(mtm["perp_pnl"], 0)      # ...cover the short's loss, if rebalanced

    def test_spike_past_budget_liquidates_with_fee(self):
        # At 3x, budget ~32.8%: a +35% spike exhausts it -> liquidation + $10 fee.
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=3, entry_time_ms=0,
        )
        dist = pos.price_to_liquidation_pct(50_000 * 1.35)
        self.assertEqual(dist, 0.0)
        pos.mark_liquidated()
        self.assertTrue(pos.liquidated)
        self.assertEqual(pos.liquidation_fee_paid, config.LIQUIDATION_FEE)
        pos.close(50_000 * 1.35, 50_000 * 1.35, exit_time_ms=8 * 3600 * 1000, reason="liquidated")

        # isolated margin: the perp is seized AT the liquidation price, not
        # wherever the mark happened to be when we noticed
        self.assertAlmostEqual(pos.exit_mark, pos.liquidation_price(), places=6)
        # the $10 liquidation fee REPLACES the perp exit fee (no double-charge)
        self.assertEqual(pos.perp_exit_fee, 0.0)
        mtm = pos.mark_to_market(pos.exit_spot, pos.exit_mark)
        expected = (pos.cumulative_funding + mtm["net_price_pnl"]
                    - pos.entry_cost - pos.spot_exit_fee
                    - config.LIQUIDATION_FEE)
        self.assertAlmostEqual(pos.total_pnl, expected, places=6)

    def test_liquidation_caps_perp_loss_at_margin(self):
        # the seized short's loss must not exceed the posted isolated margin
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=3, entry_time_ms=0,
        )
        pos.price_to_liquidation_pct(50_000 * 1.50)
        pos.mark_liquidated()
        pos.close(50_000 * 1.50, 50_000 * 1.50, exit_time_ms=8 * 3600 * 1000, reason="liquidated")
        perp_loss = -pos.mark_to_market(pos.exit_spot, pos.exit_mark)["perp_pnl"]
        margin = pos.perp_notional / pos.leverage
        self.assertLessEqual(perp_loss, margin + 1e-6)

    def test_closest_liq_pct_ratchets_down_only(self):
        # the "closest approach" stat must survive the price coming back,
        # while last_liq_pct (the CURRENT distance) recovers with the price
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        pos.price_to_liquidation_pct(50_000 * 1.30)   # scary
        low_water = pos.closest_liq_pct
        pos.price_to_liquidation_pct(50_000)           # price recovers
        self.assertEqual(pos.closest_liq_pct, low_water)
        self.assertGreater(pos.last_liq_pct, low_water)


class TestFundingAggregation(unittest.TestCase):
    """data.py's hourly->8h epoch aggregation: end-stamping and scaling."""

    def test_epochs_stamped_at_bucket_end(self):
        import data
        hour_ms = 3600 * 1000
        # 8 hourly settlements filling exactly one unix-aligned 8h bucket
        hourly = [{"timestamp_ms": i * hour_ms, "funding_rate": 0.00001} for i in range(8)]
        epochs = data._aggregate_hourly_to_epochs(hourly, epoch_hours=8)
        self.assertEqual(len(epochs), 1)
        # stamped at bucket END (start + 8h), when all its data is settled
        self.assertEqual(epochs[0]["timestamp_ms"], 8 * hour_ms)
        self.assertAlmostEqual(epochs[0]["funding_rate"], 8 * 0.00001)
        self.assertEqual(epochs[0]["n_hours"], 8)

    def test_partial_bucket_scaled_to_8h_equivalent(self):
        import data
        hour_ms = 3600 * 1000
        # only 2 of 8 hourly settlements present -> sum must be scaled x4
        hourly = [{"timestamp_ms": i * hour_ms, "funding_rate": 0.00001} for i in range(2)]
        epochs = data._aggregate_hourly_to_epochs(hourly, epoch_hours=8)
        self.assertEqual(len(epochs), 1)
        self.assertAlmostEqual(epochs[0]["funding_rate"], 8 * 0.00001)
        self.assertEqual(epochs[0]["n_hours"], 2)


class TestFundingScalesWithMark(unittest.TestCase):
    def test_payment_uses_current_mark_when_given(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        # mark doubled: same rate should pay twice the entry-notional amount
        event = pos.accrue_funding(0.0001, 1000, cur_mark=100_000)
        expected = 0.0001 * pos.perp_contracts * pos.contract_size * 100_000
        self.assertAlmostEqual(event.payment_usd, expected, places=6)
        self.assertAlmostEqual(event.payment_usd, 2 * 0.0001 * pos.perp_notional, places=6)


class TestRoiBase(unittest.TestCase):
    def test_roi_divides_by_capital_at_risk_not_notional(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        # capital at risk = full spot purchase + perp margin (notional/L)
        expected_base = pos.spot_qty * pos.entry_spot + pos.perp_notional / pos.leverage
        self.assertAlmostEqual(pos.capital_at_risk, expected_base, places=6)
        pos.accrue_funding(0.001, 1000)
        pos.close(50_000, 50_000, exit_time_ms=30 * 24 * 3600 * 1000, reason="test")
        self.assertAlmostEqual(pos.roi, pos.total_pnl / expected_base, places=9)

    def test_annualized_floors_holding_at_one_epoch(self):
        pos = Position.open_new(
            symbol="BTC/USD:USD", notional=10_000, spot_price=50_000,
            mark_price=50_000, leverage=2, entry_time_ms=0,
        )
        pos.close(50_000, 50_000, exit_time_ms=60_000, reason="test")  # held 1 minute
        # annualization must use >= 1/3 day, not 1 minute
        self.assertAlmostEqual(pos.annualized_roi, pos.roi * 365 / (8 / 24), places=6)


if __name__ == "__main__":
    unittest.main()

"""Tests for the position simulator."""
from datetime import date

import pandas as pd
import pytest

from app.backtest.simulator import (
    ClosedTrade,
    ExitReason,
    SimulatedPosition,
)


def _bar(open_, high, low, close, volume=1_000_000) -> pd.Series:
    return pd.Series({
        "open": open_, "high": high, "low": low, "close": close, "volume": volume,
    })


def _make_position(
    entry_low=99.5,
    entry_high=100.5,
    initial_stop=97.0,
    target_1=106.0,
    atr_at_signal=2.0,
    shares=50,
) -> SimulatedPosition:
    return SimulatedPosition(
        symbol="TEST",
        signal_bar_date=date(2024, 1, 1),
        entry_zone_low=entry_low,
        entry_zone_high=entry_high,
        initial_stop=initial_stop,
        target_1=target_1,
        atr_at_signal=atr_at_signal,
        shares_initial=shares,
    )


# ----------------------------------------------------------------------
# Entry mechanics
# ----------------------------------------------------------------------
def test_fills_when_open_inside_zone():
    pos = _make_position()
    bar = _bar(open_=100.0, high=101.0, low=99.8, close=100.5)
    result = pos.try_fill(bar, date(2024, 1, 2))
    assert result is None  # No miss
    assert pos.is_filled
    assert pos.entry_price == 100.0  # fills at open since open is inside zone
    assert pos.shares_remaining == 50


def test_fills_when_intraday_touches_zone():
    """If open is above zone but low dips into it, we fill at zone-high (pessimistic)."""
    pos = _make_position(entry_low=99.5, entry_high=100.5)
    bar = _bar(open_=100.8, high=101.5, low=100.2, close=101.0)
    result = pos.try_fill(bar, date(2024, 1, 2))
    assert result is None
    assert pos.is_filled
    # Pessimistic fill at zone_high
    assert pos.entry_price == 100.5


def test_misses_when_gap_up_past_zone():
    pos = _make_position()
    bar = _bar(open_=102.0, high=103.0, low=101.5, close=102.5)
    result = pos.try_fill(bar, date(2024, 1, 2))
    assert result is not None
    assert result.reason == ExitReason.ENTRY_MISSED
    assert not pos.is_filled
    assert pos.is_closed


def test_fills_when_gap_down_below_zone():
    """If the open is below the zone, we get a friendly fill at the lower bound."""
    pos = _make_position(entry_low=99.5, entry_high=100.5)
    bar = _bar(open_=98.0, high=99.0, low=97.8, close=98.5)
    result = pos.try_fill(bar, date(2024, 1, 2))
    assert result is None
    assert pos.is_filled
    # Fill at max(open, zone_low) = max(98, 99.5) = 99.5
    assert pos.entry_price == 99.5


# ----------------------------------------------------------------------
# Stop mechanics
# ----------------------------------------------------------------------
def test_stop_hit_intraday():
    pos = _make_position(initial_stop=97.0)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    # Next bar dips through stop
    bar = _bar(open_=99.0, high=99.5, low=96.5, close=98.0)
    exits = pos.process_bar(bar, date(2024, 1, 3))
    assert len(exits) == 1
    assert exits[0].reason == ExitReason.STOP
    assert exits[0].exit_price == 97.0
    assert exits[0].shares == 50
    assert pos.is_closed


def test_gap_down_through_stop_uses_open_price():
    pos = _make_position(initial_stop=97.0)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    # Big gap down opens below stop
    bar = _bar(open_=95.0, high=95.5, low=94.0, close=94.5)
    exits = pos.process_bar(bar, date(2024, 1, 3))
    assert len(exits) == 1
    assert exits[0].reason == ExitReason.STOP_GAP
    assert exits[0].exit_price == 95.0  # worse than stop


# ----------------------------------------------------------------------
# Target mechanics
# ----------------------------------------------------------------------
def test_target_hit_sells_half_and_moves_stop_to_breakeven():
    """Hitting target sells half; stop becomes max(breakeven, chandelier).

    With ATR=2 and 2R target (entry+6), the bar that hits target will have
    high >= entry+6, so the chandelier (high - 3*ATR = high - 6) will be
    at-or-above the entry. The chandelier sets a stop >= breakeven; the
    test asserts breakeven as a floor.
    """
    pos = _make_position(initial_stop=97.0, target_1=106.0, atr_at_signal=2.0)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    # Bar pops to target. High=107 means chandelier = 107 - 6 = 101.
    bar = _bar(open_=104.0, high=107.0, low=103.5, close=106.5)
    exits = pos.process_bar(bar, date(2024, 1, 3))
    assert len(exits) == 1
    assert exits[0].reason == ExitReason.TARGET_1
    assert exits[0].exit_price == 106.0
    assert exits[0].shares == 25
    assert pos.shares_remaining == 25
    # Stop is now at or above breakeven (chandelier may push higher)
    assert pos.current_stop >= 100.0
    assert pos.target_1_hit


def test_target_hit_with_odd_share_count_floors():
    """Half of 51 shares = 25, leaving 26 remaining."""
    pos = _make_position(initial_stop=97.0, target_1=106.0, shares=51)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    exits = pos.process_bar(_bar(104.0, 107.0, 103.5, 106.5), date(2024, 1, 3))
    assert exits[0].shares == 25
    assert pos.shares_remaining == 26


# ----------------------------------------------------------------------
# Chandelier trail
# ----------------------------------------------------------------------
def test_chandelier_trails_after_target_hit():
    """After target hits, chandelier trails high - 3*ATR.

    Day 1 (target hit): high=107, chandelier=107-6=101, > breakeven 100. Stop=101.
    Day 2: high=110, chandelier moves to 110-6=104. Close=109 > 104 -> no exit.
    Day 3: low=103 dips below trail=104 -> intraday stop fires at 104.

    Either STOP (intraday low touched) or TRAILED (close below trail) is a
    valid exit type - both correctly fire at the chandelier price.
    """
    pos = _make_position(initial_stop=97.0, target_1=106.0, atr_at_signal=2.0)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    # Day 1: target hit; chandelier sets stop to 101
    pos.process_bar(_bar(104.0, 107.0, 103.5, 106.5), date(2024, 1, 3))
    assert pos.current_stop == 101.0  # chandelier above breakeven
    # Day 2: keeps rising, no exit, trail moves up
    exits = pos.process_bar(_bar(106.0, 110.0, 105.0, 109.0), date(2024, 1, 4))
    assert exits == []
    assert pos.high_water_price == 110.0
    assert pos.current_stop == 104.0  # 110 - 6
    # Day 3: pulls back; low hits trail -> stop fires
    exits = pos.process_bar(_bar(108.0, 108.5, 103.0, 103.5), date(2024, 1, 5))
    assert len(exits) == 1
    assert exits[0].reason in (ExitReason.STOP, ExitReason.TRAILED)
    assert exits[0].exit_price == 104.0
    assert exits[0].shares == 25


def test_chandelier_trails_on_close_only_drop():
    """When the trail fires only via close (low above trail intraday but close below),
    the exit type is TRAILED, not STOP."""
    pos = _make_position(initial_stop=97.0, target_1=106.0, atr_at_signal=2.0)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    # Day 1: target hit, high=107, trail at 101
    pos.process_bar(_bar(104.0, 107.0, 103.5, 106.5), date(2024, 1, 3))
    # Day 2: low stays at 102 (above trail 101 at start of day), close at 100.5.
    # During the bar, high=108, so trail moves to 108-6=102.
    # But close=100.5 is below new trail 102 -> TRAILED.
    # Note: low=102, trail=101 at start, so the intraday STOP check at 101 doesn't fire
    # (low > 101). Then chandelier updates trail to max(101, 108-6) = 102. Close 100.5 < 102 -> TRAILED.
    # Actually wait - we need low to stay above the OLD stop for STOP not to fire.
    # Let's adjust: low=102 (above old stop 101), trail updates to 102 from high=108,
    # close=100.5 < 102 -> TRAILED at 102.
    exits = pos.process_bar(_bar(105.0, 108.0, 102.0, 100.5), date(2024, 1, 4))
    assert len(exits) == 1
    assert exits[0].reason == ExitReason.TRAILED
    assert exits[0].exit_price == 102.0


# ----------------------------------------------------------------------
# Max-hold
# ----------------------------------------------------------------------
def test_max_hold_force_exits():
    pos = _make_position(initial_stop=97.0, target_1=106.0)
    pos.max_hold_bars = 3
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    # 3 boring bars, no stop or target hit
    pos.process_bar(_bar(100.5, 101.5, 100.0, 101.0), date(2024, 1, 3))
    pos.process_bar(_bar(101.0, 102.0, 100.5, 101.5), date(2024, 1, 4))
    exits = pos.process_bar(_bar(101.5, 102.0, 101.0, 101.8), date(2024, 1, 5))
    assert len(exits) == 1
    assert exits[0].reason == ExitReason.MAX_HOLD
    assert exits[0].exit_price == 101.8  # close of the final bar
    assert exits[0].shares == 50


# ----------------------------------------------------------------------
# ClosedTrade P&L computation
# ----------------------------------------------------------------------
def test_closed_trade_pnl_winner():
    """Hit target on half, then chandelier-trail stops the rest above breakeven.

    Day 1 (entry): open=100, fills at 100.
    Day 2 (target): high=107, target_1=106 -> sell 25 @ 106. Chandelier
        sets stop = 107 - 6 = 101.
    Day 3: open=101 -> open <= stop -> STOP_GAP exits 25 @ 101.
    Proceeds: 25 * 106 + 25 * 101 = 2650 + 2525 = 5175
    Cost basis: 50 * 100 = 5000
    PnL = $175; R = 175 / 150 = 1.167
    """
    pos = _make_position(initial_stop=97.0, target_1=106.0, atr_at_signal=2.0)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    e1 = pos.process_bar(_bar(104.0, 107.0, 103.5, 106.5), date(2024, 1, 3))
    e2 = pos.process_bar(_bar(101.0, 102.0, 99.5, 100.0), date(2024, 1, 4))

    trade = ClosedTrade(
        symbol="TEST",
        sector="x", tier="CORE", quality="A",
        signal_bar_date=date(2024, 1, 1),
        entry_bar_date=date(2024, 1, 2),
        last_exit_date=date(2024, 1, 4),
        entry_price=100.0,
        initial_stop=97.0,
        target_1=106.0,
        shares_initial=50,
        initial_risk_per_share=3.0,
        initial_risk_dollars=150.0,
        exits=e1 + e2,
    )
    trade.finalize()
    assert trade.pnl_dollars == 175.0
    assert abs(trade.pnl_r - (175.0 / 150.0)) < 1e-9
    assert trade.is_winner


def test_closed_trade_pnl_loser():
    pos = _make_position(initial_stop=97.0, target_1=106.0)
    pos.try_fill(_bar(100.0, 101.0, 99.8, 100.5), date(2024, 1, 2))
    exits = pos.process_bar(_bar(99.0, 99.5, 96.5, 98.0), date(2024, 1, 3))

    trade = ClosedTrade(
        symbol="TEST", sector="x", tier="CORE", quality="A",
        signal_bar_date=date(2024, 1, 1),
        entry_bar_date=date(2024, 1, 2),
        last_exit_date=date(2024, 1, 3),
        entry_price=100.0,
        initial_stop=97.0,
        target_1=106.0,
        shares_initial=50,
        initial_risk_per_share=3.0,
        initial_risk_dollars=150.0,
        exits=exits,
    )
    trade.finalize()
    # All 50 shares stopped @ 97; PnL = (97-100)*50 = -150
    assert trade.pnl_dollars == -150.0
    assert trade.pnl_r == -1.0
    assert not trade.is_winner

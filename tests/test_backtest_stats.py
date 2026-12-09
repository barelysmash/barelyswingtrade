"""Tests for backtest statistics."""
from datetime import date, timedelta

import pytest

from app.backtest.simulator import ClosedTrade
from app.backtest.stats import (
    compute_overall_stats,
    stats_by_quality,
    stats_by_sector,
    stats_by_tier,
)


def _make_trade(
    pnl_r: float,
    symbol: str = "TEST",
    sector: str = "ai_semis",
    tier: str = "CORE",
    quality: str = "A",
    days_held: int = 5,
) -> ClosedTrade:
    risk = 100.0
    pnl_dollars = pnl_r * risk
    t = ClosedTrade(
        symbol=symbol, sector=sector, tier=tier, quality=quality,
        signal_bar_date=date(2024, 1, 1),
        entry_bar_date=date(2024, 1, 2),
        last_exit_date=date(2024, 1, 2) + timedelta(days=days_held),
        entry_price=100.0,
        initial_stop=99.0,
        target_1=102.0,
        shares_initial=10,
        initial_risk_per_share=1.0,
        initial_risk_dollars=risk,
    )
    t.pnl_r = pnl_r
    t.pnl_dollars = pnl_dollars
    t.is_winner = pnl_dollars > 0
    t.bars_held = days_held
    return t


def test_overall_stats_with_no_trades():
    stats = compute_overall_stats([], [], starting_equity=25_000)
    assert stats.trade_count == 0
    assert stats.win_rate == 0.0


def test_overall_stats_classic_3_2():
    """3 winners at +2R, 2 losers at -1R: 60% win rate, +0.8R expectancy."""
    trades = [
        _make_trade(2.0), _make_trade(2.0), _make_trade(2.0),
        _make_trade(-1.0), _make_trade(-1.0),
    ]
    # Equity curve: starts at 25k, ends at 25k + (3*200 - 2*100) = 25,400
    equity_curve = [(date(2024, 1, 1) + timedelta(days=i), 25_000 + i * 80) for i in range(6)]
    stats = compute_overall_stats(trades, equity_curve, starting_equity=25_000)

    assert stats.trade_count == 5
    assert stats.win_rate == 0.6
    assert abs(stats.expectancy_r - 0.8) < 1e-9
    assert stats.avg_winner_r == 2.0
    assert stats.avg_loser_r == -1.0
    assert stats.profit_factor == 3.0  # 600 / 200


def test_overall_stats_largest_winner_and_loser():
    trades = [_make_trade(0.5), _make_trade(3.5), _make_trade(-0.8), _make_trade(-2.1)]
    stats = compute_overall_stats(trades, [], starting_equity=25_000)
    assert stats.largest_winner_r == 3.5
    assert stats.largest_loser_r == -2.1


def test_overall_stats_longest_loss_streak():
    """L W L L L W L L: longest streak = 3."""
    trades = [
        _make_trade(-1.0, days_held=1),
        _make_trade(2.0, days_held=2),
        _make_trade(-1.0, days_held=3),
        _make_trade(-1.0, days_held=4),
        _make_trade(-1.0, days_held=5),
        _make_trade(2.0, days_held=6),
        _make_trade(-1.0, days_held=7),
        _make_trade(-1.0, days_held=8),
    ]
    stats = compute_overall_stats(trades, [], starting_equity=25_000)
    assert stats.longest_loss_streak == 3


def test_drawdown_computation():
    """Equity: 25k -> 27k -> 26k -> 23k -> 24k. Peak 27k, trough 23k.
    Max DD = (27 - 23) / 27 ≈ 14.81%, $4k."""
    equity_curve = [
        (date(2024, 1, 1), 25_000),
        (date(2024, 1, 2), 27_000),
        (date(2024, 1, 3), 26_000),
        (date(2024, 1, 4), 23_000),
        (date(2024, 1, 5), 24_000),
    ]
    stats = compute_overall_stats([], equity_curve, starting_equity=25_000)
    assert abs(stats.max_drawdown_pct - (4000 / 27000 * 100)) < 0.01
    assert stats.max_drawdown_dollars == 4000.0


def test_stats_by_tier_segregates_correctly():
    trades = [
        _make_trade(2.0, tier="CORE"),
        _make_trade(2.0, tier="CORE"),
        _make_trade(-1.0, tier="CORE"),
        _make_trade(3.0, tier="THEME"),
        _make_trade(-1.5, tier="SPEC"),
    ]
    rows = stats_by_tier(trades)
    by_label = {r.label: r for r in rows}
    assert by_label["CORE"].trade_count == 3
    assert by_label["THEME"].trade_count == 1
    assert by_label["SPEC"].trade_count == 1
    assert abs(by_label["CORE"].win_rate - 2/3) < 1e-9


def test_stats_by_quality_orders_a_b_c():
    trades = [_make_trade(1.0, quality="C"), _make_trade(1.0, quality="A"),
              _make_trade(1.0, quality="B")]
    rows = stats_by_quality(trades)
    assert [r.label for r in rows] == ["A", "B", "C"]


def test_stats_by_sector_includes_all_sectors_seen():
    trades = [
        _make_trade(1.0, sector="ai_semis"),
        _make_trade(1.0, sector="ai_semis"),
        _make_trade(-1.0, sector="defense"),
    ]
    rows = stats_by_sector(trades)
    labels = {r.label for r in rows}
    assert labels == {"ai_semis", "defense"}


def test_total_pnl_aggregates():
    """Total P&L should match sum of trade P&L within a slice."""
    trades = [_make_trade(2.0), _make_trade(-1.0), _make_trade(3.0)]
    rows = stats_by_tier(trades)
    assert len(rows) == 1
    # 2R + (-1R) + 3R = 4R; each R = $100; total = $400
    assert abs(rows[0].total_pnl - 400.0) < 1e-9

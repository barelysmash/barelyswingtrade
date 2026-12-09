"""
Statistics from a backtest result.

Computes the metrics that actually matter for deciding whether a strategy
has edge:

  Overall:
    - trade count, win rate, average winner R, average loser R
    - expectancy in R (the headline number: positive = profitable)
    - total return %, final equity
    - max drawdown % and dollars
    - Sharpe ratio (annualized, from daily equity changes)
    - profit factor (gross_winners / gross_losers)
    - longest losing streak

  By dimension (tier, sector, quality grade):
    - trade count, win rate, expectancy in R, total R

Notes on Sharpe:
  We compute from daily equity *changes* (not log returns), annualized
  by sqrt(252). With ~40 trades/year this is noisy; a 2-year Sharpe of
  1.0 is solid; >1.5 is suspect (probably overfit); <0 means the strategy
  is paying you to take risk.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date

from app.backtest.simulator import ClosedTrade


@dataclass
class StatsRow:
    """A row in any sliced-stats table."""
    label: str
    trade_count: int = 0
    win_rate: float = 0.0
    expectancy_r: float = 0.0
    avg_winner_r: float = 0.0
    avg_loser_r: float = 0.0
    total_r: float = 0.0
    total_pnl: float = 0.0


@dataclass
class OverallStats:
    trade_count: int = 0
    win_rate: float = 0.0
    expectancy_r: float = 0.0
    avg_winner_r: float = 0.0
    avg_loser_r: float = 0.0
    largest_winner_r: float = 0.0
    largest_loser_r: float = 0.0
    profit_factor: float = 0.0
    longest_loss_streak: int = 0

    starting_equity: float = 0.0
    final_equity: float = 0.0
    total_return_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    max_drawdown_dollars: float = 0.0
    sharpe_annualized: float = 0.0

    # Holding period stats
    avg_bars_held: float = 0.0
    min_bars_held: int = 0
    max_bars_held: int = 0

    # Exit reason distribution
    exit_reason_counts: dict[str, int] = field(default_factory=dict)


def _compute_row(label: str, trades: list[ClosedTrade]) -> StatsRow:
    if not trades:
        return StatsRow(label=label)
    winners = [t for t in trades if t.is_winner]
    losers = [t for t in trades if not t.is_winner]
    avg_winner_r = statistics.mean(t.pnl_r for t in winners) if winners else 0.0
    avg_loser_r = statistics.mean(t.pnl_r for t in losers) if losers else 0.0
    total_r = sum(t.pnl_r for t in trades)
    total_pnl = sum(t.pnl_dollars for t in trades)
    return StatsRow(
        label=label,
        trade_count=len(trades),
        win_rate=len(winners) / len(trades),
        expectancy_r=total_r / len(trades),
        avg_winner_r=avg_winner_r,
        avg_loser_r=avg_loser_r,
        total_r=total_r,
        total_pnl=total_pnl,
    )


def _compute_drawdown(equity_curve: list[tuple[date, float]]) -> tuple[float, float]:
    """Returns (max_drawdown_pct, max_drawdown_dollars)."""
    if not equity_curve:
        return 0.0, 0.0
    peak = equity_curve[0][1]
    max_dd_pct = 0.0
    max_dd_dollars = 0.0
    for _, eq in equity_curve:
        if eq > peak:
            peak = eq
        dd_dollars = peak - eq
        dd_pct = dd_dollars / peak if peak > 0 else 0.0
        if dd_pct > max_dd_pct:
            max_dd_pct = dd_pct
            max_dd_dollars = dd_dollars
    return max_dd_pct, max_dd_dollars


def _compute_sharpe(equity_curve: list[tuple[date, float]]) -> float:
    """Annualized Sharpe from daily equity changes. Assumes ~252 trading days/year."""
    if len(equity_curve) < 2:
        return 0.0
    daily_returns: list[float] = []
    prev_eq = equity_curve[0][1]
    for _, eq in equity_curve[1:]:
        if prev_eq > 0:
            daily_returns.append((eq - prev_eq) / prev_eq)
        prev_eq = eq
    if not daily_returns:
        return 0.0
    mean_ret = statistics.mean(daily_returns)
    if len(daily_returns) < 2:
        return 0.0
    sd = statistics.pstdev(daily_returns)
    if sd == 0:
        return 0.0
    return (mean_ret / sd) * math.sqrt(252)


def _longest_loss_streak(trades: list[ClosedTrade]) -> int:
    if not trades:
        return 0
    sorted_trades = sorted(trades, key=lambda t: t.last_exit_date)
    longest = 0
    current = 0
    for t in sorted_trades:
        if t.is_winner:
            current = 0
        else:
            current += 1
            longest = max(longest, current)
    return longest


def compute_overall_stats(
    trades: list[ClosedTrade],
    equity_curve: list[tuple[date, float]],
    starting_equity: float,
) -> OverallStats:
    stats = OverallStats(starting_equity=starting_equity)
    if not trades and not equity_curve:
        return stats

    if trades:
        winners = [t for t in trades if t.is_winner]
        losers = [t for t in trades if not t.is_winner]
        stats.trade_count = len(trades)
        stats.win_rate = len(winners) / len(trades)
        total_r = sum(t.pnl_r for t in trades)
        stats.expectancy_r = total_r / len(trades)
        stats.avg_winner_r = statistics.mean(t.pnl_r for t in winners) if winners else 0.0
        stats.avg_loser_r = statistics.mean(t.pnl_r for t in losers) if losers else 0.0
        stats.largest_winner_r = max((t.pnl_r for t in trades), default=0.0)
        stats.largest_loser_r = min((t.pnl_r for t in trades), default=0.0)
        gross_w = sum(t.pnl_dollars for t in winners)
        gross_l = -sum(t.pnl_dollars for t in losers)
        stats.profit_factor = gross_w / gross_l if gross_l > 0 else (float("inf") if gross_w > 0 else 0.0)
        stats.longest_loss_streak = _longest_loss_streak(trades)
        stats.avg_bars_held = statistics.mean(t.bars_held for t in trades)
        stats.min_bars_held = min(t.bars_held for t in trades)
        stats.max_bars_held = max(t.bars_held for t in trades)
        reasons: dict[str, int] = {}
        for t in trades:
            for r in t.exit_reasons:
                reasons[r] = reasons.get(r, 0) + 1
        stats.exit_reason_counts = reasons

    if equity_curve:
        stats.final_equity = equity_curve[-1][1]
        stats.total_return_pct = (stats.final_equity - starting_equity) / starting_equity * 100
        max_dd_pct, max_dd_dollars = _compute_drawdown(equity_curve)
        stats.max_drawdown_pct = max_dd_pct * 100
        stats.max_drawdown_dollars = max_dd_dollars
        stats.sharpe_annualized = _compute_sharpe(equity_curve)

    return stats


def stats_by_tier(trades: list[ClosedTrade]) -> list[StatsRow]:
    by: dict[str, list[ClosedTrade]] = {}
    for t in trades:
        by.setdefault(t.tier, []).append(t)
    return sorted(
        (_compute_row(tier, ts) for tier, ts in by.items()),
        key=lambda r: -r.trade_count,
    )


def stats_by_sector(trades: list[ClosedTrade]) -> list[StatsRow]:
    by: dict[str, list[ClosedTrade]] = {}
    for t in trades:
        by.setdefault(t.sector, []).append(t)
    return sorted(
        (_compute_row(sector, ts) for sector, ts in by.items()),
        key=lambda r: -r.trade_count,
    )


def stats_by_quality(trades: list[ClosedTrade]) -> list[StatsRow]:
    by: dict[str, list[ClosedTrade]] = {}
    for t in trades:
        by.setdefault(t.quality, []).append(t)
    # Sort A, B, C
    order = {"A": 0, "B": 1, "C": 2}
    return sorted(
        (_compute_row(q, ts) for q, ts in by.items()),
        key=lambda r: order.get(r.label, 99),
    )


def stats_by_symbol(trades: list[ClosedTrade], top_n: int = 20) -> list[StatsRow]:
    by: dict[str, list[ClosedTrade]] = {}
    for t in trades:
        by.setdefault(t.symbol, []).append(t)
    rows = [_compute_row(sym, ts) for sym, ts in by.items()]
    return sorted(rows, key=lambda r: -r.total_r)[:top_n]

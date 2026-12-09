"""Backtest engine, position simulator, statistics, and report rendering."""
from app.backtest.engine import BacktestConfig, BacktestResult, run_backtest
from app.backtest.simulator import ClosedTrade, ExitReason, PartialExit, SimulatedPosition
from app.backtest.stats import (
    OverallStats,
    StatsRow,
    compute_overall_stats,
    stats_by_quality,
    stats_by_sector,
    stats_by_symbol,
    stats_by_tier,
)
from app.backtest.report import render_report

__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "run_backtest",
    "ClosedTrade",
    "ExitReason",
    "PartialExit",
    "SimulatedPosition",
    "OverallStats",
    "StatsRow",
    "compute_overall_stats",
    "stats_by_quality",
    "stats_by_sector",
    "stats_by_symbol",
    "stats_by_tier",
    "render_report",
]

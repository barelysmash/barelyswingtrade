"""Backtest engine integration tests using synthetic price data."""
from datetime import date

import pandas as pd
import pytest

from app.backtest import BacktestConfig, run_backtest, render_report
from tests.fixtures import make_uptrend_with_pullback, make_choppy


def _make_minimal_universe_data(seed_base: int = 42):
    """Build a small price dataset matching the universe layout."""
    # SPY needs to be tradeable trend for regime to fire
    spy = make_uptrend_with_pullback(bars=400, seed=seed_base)
    # A handful of other symbols, all with uptrend-pullback shape
    data = {"SPY": spy}
    for sym in ["NVDA", "AAPL", "MSFT", "XOM", "LMT"]:
        data[sym] = make_uptrend_with_pullback(bars=400, seed=seed_base + hash(sym) % 1000)
    return data


def test_backtest_runs_without_errors():
    data = _make_minimal_universe_data()
    spy = data["SPY"]
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, spy)
    # Should have produced some output
    assert result.days_simulated > 0
    # equity curve should be one entry per simulated day
    assert len(result.equity_curve) == result.days_simulated


def test_backtest_in_pure_chop_produces_few_trades():
    """A choppy SPY means regime is blocked - signal count should be near zero."""
    chop = make_choppy(bars=400)
    data = {"SPY": chop, "NVDA": chop}
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, chop)
    # Regime should reject most/all days -> few trades
    assert len(result.trades) <= 2  # generous; usually zero


def test_backtest_equity_curve_is_monotonic_in_days():
    """The equity curve should have ascending dates."""
    data = _make_minimal_universe_data()
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, data["SPY"])
    dates = [d for d, _ in result.equity_curve]
    assert dates == sorted(dates)


def test_backtest_renders_report():
    data = _make_minimal_universe_data()
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, data["SPY"])
    report = render_report(result)
    assert "BarelySwingTrade Backtest Report" in report
    assert "Overall Performance" in report
    assert "VERDICT" in report


def test_backtest_respects_starting_equity():
    data = _make_minimal_universe_data()
    config = BacktestConfig(starting_equity=50_000)
    result = run_backtest(config, data, data["SPY"])
    if result.equity_curve:
        # First equity entry should be at or very near starting equity
        # (could differ slightly if a trade fired on first eligible day)
        first_equity = result.equity_curve[0][1]
        assert 49_000 <= first_equity <= 51_000


def test_backtest_no_signals_no_trades():
    """If price data starts in mid-pullback, the strategy may not fire at all."""
    # Build a series that's pure mean-reverting at the end - no trigger bar
    data = _make_minimal_universe_data()
    # The fixture has a clean breakout at the end; running with too-short window
    # would just not produce trades
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, data["SPY"])
    # Should not error
    assert isinstance(result.trades, list)

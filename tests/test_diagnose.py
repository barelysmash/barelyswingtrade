"""Tests for backtest persistence and diagnostic queries."""
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from app.backtest import BacktestConfig, run_backtest
from app.backtest.diagnose import generate_diagnostic_report
from app.backtest.persist import (
    compute_holding_progression,
    compute_regime_context_at_entry,
    latest_backtest_id,
    persist_backtest_result,
)
from app.backtest.simulator import ClosedTrade, ExitReason, PartialExit
from app.data.database import connect, init_db
from tests.fixtures import make_uptrend_with_pullback


@pytest.fixture
def tmp_db(tmp_path: Path) -> Path:
    db = tmp_path / "test.db"
    init_db(db)
    return db


def _sample_trade(symbol="TEST", entry_date=date(2024, 6, 1)) -> ClosedTrade:
    exit_date = entry_date + timedelta(days=5)
    t = ClosedTrade(
        symbol=symbol, sector="ai_semis", tier="CORE", quality="A",
        signal_bar_date=entry_date - timedelta(days=1),
        entry_bar_date=entry_date,
        last_exit_date=exit_date,
        entry_price=100.0, initial_stop=97.0, target_1=106.0,
        shares_initial=50, initial_risk_per_share=3.0,
        initial_risk_dollars=150.0,
        exits=[PartialExit(symbol, exit_date, 103.0, 50, ExitReason.MAX_HOLD)],
    )
    t.finalize()
    return t


def test_compute_holding_progression():
    """Walks holding period bars and computes pnl_r at each."""
    # Use Monday-aligned dates so business-day frequency works cleanly
    df = pd.DataFrame({
        "open": [100, 101, 102, 103, 104, 105],
        "high": [101, 102, 103, 104, 105, 106],
        "low":  [ 99, 100, 101, 102, 103, 104],
        "close":[100, 102, 103, 104, 105, 106],
        "volume": [1_000_000] * 6,
    }, index=pd.date_range("2024-06-03", periods=6, freq="B"))

    # Entry on first bar (2024-06-03 Mon), exit on the last (2024-06-10 Mon)
    trade = ClosedTrade(
        symbol="TEST", sector="ai_semis", tier="CORE", quality="A",
        signal_bar_date=date(2024, 5, 31),
        entry_bar_date=date(2024, 6, 3),
        last_exit_date=date(2024, 6, 10),
        entry_price=100.0, initial_stop=97.0, target_1=106.0,
        shares_initial=50, initial_risk_per_share=3.0,
        initial_risk_dollars=150.0,
        exits=[PartialExit("TEST", date(2024, 6, 10), 106.0, 50, ExitReason.MAX_HOLD)],
    )
    trade.finalize()

    progression = compute_holding_progression(trade, df)
    # entry_price=100, risk_per_share=3
    # bar 0 close=100 -> 0
    # bar 1 close=102 -> 2/3 ≈ 0.6667
    # bar 5 close=106 -> 6/3 = 2.0
    assert len(progression) == 6
    assert progression[0] == 0.0
    assert abs(progression[1] - 0.6667) < 0.001
    assert progression[-1] == 2.0


def test_compute_holding_progression_handles_empty_df():
    trade = _sample_trade()
    empty = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    assert compute_holding_progression(trade, empty) == []


def test_compute_regime_context_at_entry():
    """Returns SPY ADX, close, EMA200 snapshot at the entry date."""
    spy = make_uptrend_with_pullback(bars=300, seed=1)
    trade = _sample_trade(entry_date=spy.index[-5].date())
    ctx = compute_regime_context_at_entry(trade, spy)
    assert "entry_spy_adx" in ctx
    assert "entry_spy_close" in ctx
    assert "entry_spy_ema200" in ctx
    assert ctx["entry_spy_adx"] >= 0


def test_compute_regime_context_insufficient_history():
    """Returns empty dict if SPY history is too short."""
    spy = make_uptrend_with_pullback(bars=50)
    trade = _sample_trade()
    ctx = compute_regime_context_at_entry(trade, spy)
    # 50 bars < 200 needed -> empty
    assert ctx == {}


def test_persist_writes_run_and_trades(tmp_db: Path):
    """End-to-end: run a backtest and persist it."""
    data = {"SPY": make_uptrend_with_pullback(bars=400, seed=1)}
    for sym in ["NVDA", "AAPL", "MSFT"]:
        data[sym] = make_uptrend_with_pullback(bars=400, seed=hash(sym) % 1000)
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, data["SPY"])

    backtest_id = persist_backtest_result(tmp_db, config, result, data, data["SPY"])
    assert backtest_id is not None
    assert backtest_id > 0

    # Verify the run row exists
    with connect(tmp_db) as conn:
        run_row = conn.execute(
            "SELECT * FROM backtest_runs WHERE backtest_id = ?",
            (backtest_id,),
        ).fetchone()
    assert run_row is not None
    assert run_row["trade_count"] == len(result.trades)
    assert run_row["starting_equity"] == 25_000

    # Verify trades persisted
    with connect(tmp_db) as conn:
        trade_count = conn.execute(
            "SELECT COUNT(*) AS n FROM backtest_trades WHERE backtest_id = ?",
            (backtest_id,),
        ).fetchone()["n"]
    assert trade_count == len(result.trades)


def test_latest_backtest_id_returns_most_recent(tmp_db: Path):
    """Returns the latest run, or None if empty."""
    assert latest_backtest_id(tmp_db) is None

    data = {"SPY": make_uptrend_with_pullback(bars=400, seed=1),
            "NVDA": make_uptrend_with_pullback(bars=400, seed=2)}
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, data["SPY"])
    id1 = persist_backtest_result(tmp_db, config, result, data, data["SPY"])
    id2 = persist_backtest_result(tmp_db, config, result, data, data["SPY"])
    assert latest_backtest_id(tmp_db) == id2
    assert id2 > id1


def test_diagnostic_report_runs_against_persisted_backtest(tmp_db: Path):
    """The full diagnostic pipeline produces a valid report."""
    data = {"SPY": make_uptrend_with_pullback(bars=400, seed=1)}
    for sym in ["NVDA", "AAPL", "MSFT", "GOOGL"]:
        data[sym] = make_uptrend_with_pullback(bars=400, seed=hash(sym) % 1000)
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, data["SPY"])
    backtest_id = persist_backtest_result(tmp_db, config, result, data, data["SPY"])

    report = generate_diagnostic_report(tmp_db, backtest_id)
    # Should contain all 6 question headings
    assert "Q1: Max-Hold Exit" in report
    assert "Q2: Losing Streak" in report
    assert "Q3: Regime Stratification" in report
    assert "Q4: Sector Concentration" in report
    assert "Q5: Days-to-Target" in report
    assert "Q6: Funnel by Tier" in report


def test_persist_works_on_database_missing_diagnostic_tables(tmp_path: Path):
    """Regression test: a database file with the older schema (no
    backtest_runs / backtest_trades tables) should be brought up to date
    automatically when persist_backtest_result is called.

    This is the bug from v0.5.1 deploy to guildenstern - existing DB files
    from v0.4.0 didn't have the new tables, and persist failed cold.
    """
    import sqlite3
    db = tmp_path / "old_schema.db"
    # Create a database with ONLY the old ohlcv table - no diagnostic tables
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE ohlcv (
                symbol TEXT NOT NULL,
                bar_date TEXT NOT NULL,
                open REAL, high REAL, low REAL, close REAL, volume REAL,
                PRIMARY KEY (symbol, bar_date)
            );
        """)
        conn.commit()

    # Now run a backtest and try to persist - should NOT raise
    data = {"SPY": make_uptrend_with_pullback(bars=400, seed=1)}
    for sym in ["NVDA", "AAPL"]:
        data[sym] = make_uptrend_with_pullback(bars=400, seed=hash(sym) % 1000)
    config = BacktestConfig(starting_equity=25_000)
    result = run_backtest(config, data, data["SPY"])

    # This used to raise sqlite3.OperationalError: no such table
    backtest_id = persist_backtest_result(db, config, result, data, data["SPY"])
    assert backtest_id is not None
    assert backtest_id > 0


def test_latest_backtest_id_safe_on_old_schema(tmp_path: Path):
    """latest_backtest_id should not crash on a db without backtest_runs."""
    import sqlite3
    db = tmp_path / "old_schema.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("CREATE TABLE ohlcv (symbol TEXT, bar_date TEXT);")
        conn.commit()
    # Should return None, not raise
    assert latest_backtest_id(db) is None


def test_diagnostic_report_handles_unknown_backtest_id(tmp_db: Path):
    report = generate_diagnostic_report(tmp_db, 9999)
    assert "not found" in report.lower()

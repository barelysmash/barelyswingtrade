"""Tests for report CLI.

The bulk of report.py is read-only SQL plus formatting, but the
drawdown/Sharpe computation has real math we want to verify.
"""
from app.scripts.report import compute_drawdown_and_sharpe


def test_drawdown_with_no_trades():
    result = compute_drawdown_and_sharpe([], 25000.0)
    assert result["max_dd_pct"] == 0.0
    assert result["sharpe"] == 0.0


def test_drawdown_with_all_winners():
    """No drawdown if every trade is positive."""
    pnls = [100.0, 200.0, 150.0, 300.0]
    result = compute_drawdown_and_sharpe(pnls, 25000.0)
    assert result["max_dd_pct"] == 0.0
    assert result["sharpe"] > 0  # positive mean returns


def test_drawdown_with_known_sequence():
    """Equity goes 25000 → 25500 → 25400 → 25600 → 25200.
    Peak: 25600. Trough after peak: 25200.
    Drawdown: (25600 - 25200) / 25600 = 1.5625%.
    """
    pnls = [500.0, -100.0, 200.0, -400.0]
    result = compute_drawdown_and_sharpe(pnls, 25000.0)
    assert abs(result["max_dd_pct"] - 1.5625) < 0.01


def test_drawdown_with_all_losers():
    """Monotonic decline = drawdown equals total loss percentage."""
    pnls = [-500.0, -500.0, -500.0]
    # 25000 → 24500 → 24000 → 23500
    # Peak = 25000, trough = 23500, DD = 6%
    result = compute_drawdown_and_sharpe(pnls, 25000.0)
    assert abs(result["max_dd_pct"] - 6.0) < 0.01


def test_drawdown_recovers_then_dips_again():
    """First dip should not overwrite a deeper second dip."""
    # 25000 → 24500 (-2%) → 25500 → 24000 (-5.88% from new peak 25500)
    pnls = [-500.0, 1000.0, -1500.0]
    result = compute_drawdown_and_sharpe(pnls, 25000.0)
    # Peak after second trade: 25500
    # Trough after third trade: 24000
    # DD = (25500 - 24000) / 25500 = 5.88%
    assert abs(result["max_dd_pct"] - 5.882) < 0.01


def test_sharpe_zero_when_no_variance():
    """If every trade has the same return, stdev is 0 and Sharpe = 0."""
    pnls = [100.0] * 5
    result = compute_drawdown_and_sharpe(pnls, 25000.0)
    assert result["sharpe"] == 0.0


def test_sharpe_positive_with_winning_strategy():
    """A consistently profitable strategy should produce positive Sharpe."""
    pnls = [200.0, -100.0, 200.0, -100.0, 200.0, -100.0]
    result = compute_drawdown_and_sharpe(pnls, 25000.0)
    assert result["sharpe"] > 0


def test_sharpe_negative_with_losing_strategy():
    pnls = [-200.0, 100.0, -200.0, 100.0, -200.0, 100.0]
    result = compute_drawdown_and_sharpe(pnls, 25000.0)
    assert result["sharpe"] < 0


def test_single_trade_sharpe_is_zero():
    """A single trade has no variance."""
    result = compute_drawdown_and_sharpe([100.0], 25000.0)
    assert result["sharpe"] == 0.0


# ---- v0.10.1: latest-close helpers ----

def test_pct_change_positive():
    from app.scripts.report import _pct_change
    assert abs(_pct_change(100.0, 110.0) - 10.0) < 0.001


def test_pct_change_negative():
    from app.scripts.report import _pct_change
    assert abs(_pct_change(100.0, 95.0) - (-5.0)) < 0.001


def test_pct_change_zero_base_returns_none():
    from app.scripts.report import _pct_change
    assert _pct_change(0.0, 100.0) is None


def test_pct_change_negative_base_returns_none():
    """Defensive: a negative "from" value would produce nonsensical math."""
    from app.scripts.report import _pct_change
    assert _pct_change(-50.0, 100.0) is None


def test_latest_close_for_missing_symbol_returns_none(tmp_path):
    """An uncached symbol should return None, not raise."""
    from app.data.database import init_db
    from app.scripts.report import _latest_close_for
    db = tmp_path / "test.db"
    init_db(db)
    # No bars in cache for "FAKE"
    assert _latest_close_for(db, "FAKE") is None


# ---- v0.10.2: quality field on positions and trades ----

def test_quality_persists_on_pending_creation(tmp_path):
    """Quality passed to create_pending_position should be readable back."""
    from datetime import date
    from app.data.database import init_db
    from app.portfolio import create_pending_position, pending_positions
    db = tmp_path / "test.db"
    init_db(db)
    pid = create_pending_position(
        db, signal_id=None, symbol="ABC",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=10, stop_loss=95.0, target_1=110.0,
        signal_bar_date=date(2024, 1, 1),
        quality="A",
    )
    assert pid is not None
    [pos] = pending_positions(db)
    assert pos.quality == "A"


def test_quality_propagates_to_paper_trade_on_close(tmp_path):
    """When a position closes, its quality should land on the paper_trade row."""
    from datetime import date
    from app.data.database import connect, init_db
    from app.portfolio import (
        create_pending_position, confirm_entry, update_position_on_bar,
    )
    db = tmp_path / "test.db"
    init_db(db)
    pid = create_pending_position(
        db, signal_id=None, symbol="XYZ",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=10, stop_loss=95.0, target_1=110.0,
        signal_bar_date=date(2024, 1, 1),
        quality="B",
    )
    confirm_entry(db, pid, fill_price=100.0, fill_date=date(2024, 1, 2))
    # Close it via stop
    update_position_on_bar(
        db, pid,
        bar_open=98.0, bar_high=98.5, bar_low=94.0, bar_close=94.5,
        bar_date=date(2024, 1, 3),
    )
    with connect(db) as conn:
        row = conn.execute(
            "SELECT quality FROM paper_trades WHERE position_id = ?", (pid,)
        ).fetchone()
    assert row is not None
    assert row["quality"] == "B"


# ---- v0.10.3: live quote helper ----

def test_live_quote_returns_none_on_alpaca_failure(monkeypatch):
    """If Alpaca isn't reachable, live_quote_for returns (None, 'cache fallback')."""
    from app.scripts.report import _live_quote_for

    def boom():
        raise RuntimeError("no client")
    monkeypatch.setattr("app.data.alpaca_client.client_from_settings", boom)
    price, src = _live_quote_for("FAKE")
    assert price is None
    assert "fallback" in src


def test_live_quote_returns_price_on_success(monkeypatch):
    """Successful fetch_latest_trade returns the price and 'live' label."""
    from unittest.mock import MagicMock
    from app.scripts.report import _live_quote_for

    mock_client = MagicMock()
    mock_client.fetch_latest_trade.return_value = {"price": 42.50, "timestamp": None}
    monkeypatch.setattr(
        "app.data.alpaca_client.client_from_settings",
        lambda: mock_client,
    )
    price, src = _live_quote_for("X")
    assert price == 42.50
    assert src == "live"

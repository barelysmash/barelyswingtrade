"""Tests for paper position lifecycle management."""
from datetime import date
from pathlib import Path

import pytest

from tests.history_binding_fixtures import finish_fixture_refresh

from app.data.database import init_db
from app.portfolio import (
    cancel_position,
    confirm_entry,
    create_pending_position,
    open_positions,
    pending_positions,
    update_position_on_bar,
)


@pytest.fixture
def tmp_db(tmp_path: Path) -> Path:
    db = tmp_path / "test.db"
    init_db(db)
    return db


def test_create_pending_position(tmp_db: Path):
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    assert pid is not None
    assert pid > 0
    pendings = pending_positions(tmp_db)
    assert len(pendings) == 1
    assert pendings[0].symbol == "NVDA"
    assert pendings[0].status == "pending"


def test_create_pending_skips_duplicate(tmp_db: Path):
    """If a symbol already has a pending position, a second create returns None
    and doesn't insert a duplicate."""
    pid1 = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    pid2 = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=100.5, entry_zone_high=101.5,
        shares=50, stop_loss=97.5, target_1=106.5,
        signal_bar_date=date(2024, 1, 2),
    )
    assert pid1 is not None
    assert pid2 is None  # duplicate, skipped
    pendings = pending_positions(tmp_db)
    assert len(pendings) == 1


def test_create_pending_skips_when_open_position_exists(tmp_db: Path):
    """If a symbol has an OPEN position (already confirmed), don't create a
    new pending for it - we don't want to stack into the same symbol."""
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    confirm_entry(tmp_db, pid, fill_price=100.5, fill_date=date(2024, 1, 2))

    # Now try to add another pending for the same symbol
    pid2 = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=110.0, entry_zone_high=111.0,
        shares=40, stop_loss=107.0, target_1=116.0,
        signal_bar_date=date(2024, 1, 5),
    )
    assert pid2 is None  # skipped because NVDA is already open
    assert len(open_positions(tmp_db)) == 1
    assert len(pending_positions(tmp_db)) == 0


def test_create_pending_works_after_cancellation(tmp_db: Path):
    """After cancelling a pending, a fresh pending for the same symbol works."""
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    cancel_position(tmp_db, pid, "test")
    # After cancellation, a new pending should work
    pid2 = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=105.0, entry_zone_high=106.0,
        shares=40, stop_loss=102.0, target_1=112.0,
        signal_bar_date=date(2024, 1, 2),
    )
    assert pid2 is not None
    assert pid2 != pid


def test_confirm_entry_changes_status(tmp_db: Path):
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="NVDA",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    confirm_entry(tmp_db, pid, fill_price=100.5, fill_date=date(2024, 1, 2))
    assert len(pending_positions(tmp_db)) == 0
    opens = open_positions(tmp_db)
    assert len(opens) == 1
    assert opens[0].entry_price == 100.5
    assert opens[0].status == "open"


def test_cancel_position(tmp_db: Path):
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="X",
        entry_zone_low=10.0, entry_zone_high=11.0,
        shares=10, stop_loss=9.0, target_1=13.0,
        signal_bar_date=date(2024, 1, 1),
    )
    cancel_position(tmp_db, pid, "gapped past zone")
    assert len(pending_positions(tmp_db)) == 0
    assert len(open_positions(tmp_db)) == 0


def test_update_on_bar_stop_hit(tmp_db: Path):
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="X",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    confirm_entry(tmp_db, pid, fill_price=100.0, fill_date=date(2024, 1, 2))
    # Next bar dips through stop
    result = update_position_on_bar(
        tmp_db, pid,
        bar_open=99.5, bar_high=99.8, bar_low=96.5, bar_close=97.5,
        bar_date=date(2024, 1, 3),
    )
    assert result is not None
    assert result["event"] == "closed"
    assert result["reason"] == "stop"
    assert len(open_positions(tmp_db)) == 0


def test_update_on_bar_gap_down_through_stop(tmp_db: Path):
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="X",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    confirm_entry(tmp_db, pid, fill_price=100.0, fill_date=date(2024, 1, 2))
    # Gap down: open below stop
    result = update_position_on_bar(
        tmp_db, pid,
        bar_open=95.0, bar_high=95.5, bar_low=94.0, bar_close=94.5,
        bar_date=date(2024, 1, 3),
    )
    assert result is not None
    assert result["reason"] == "stop_gap"
    assert result["exit_price"] == 95.0  # filled at open


def test_update_on_bar_target_hit(tmp_db: Path):
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="X",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
        atr_at_signal=2.0,
    )
    confirm_entry(tmp_db, pid, fill_price=100.0, fill_date=date(2024, 1, 2))
    # Bar pops to target
    result = update_position_on_bar(
        tmp_db, pid,
        bar_open=104.0, bar_high=107.0, bar_low=103.5, bar_close=106.5,
        bar_date=date(2024, 1, 3),
    )
    assert result is not None
    assert result["event"] == "target_1_hit"
    assert result["shares_sold"] == 25
    # The position should still be open as 'partial' (25 shares remaining)
    opens = open_positions(tmp_db)
    assert len(opens) == 1
    assert opens[0].status == "partial"
    assert opens[0].shares_remaining == 25
    assert opens[0].target_1_hit is True


def test_no_update_on_closed_position(tmp_db: Path):
    pid = create_pending_position(
        tmp_db, signal_id=None, symbol="X",
        entry_zone_low=100.0, entry_zone_high=101.0,
        shares=50, stop_loss=97.0, target_1=106.0,
        signal_bar_date=date(2024, 1, 1),
    )
    confirm_entry(tmp_db, pid, fill_price=100.0, fill_date=date(2024, 1, 2))
    # First close it via stop
    update_position_on_bar(
        tmp_db, pid,
        bar_open=98.0, bar_high=98.5, bar_low=96.0, bar_close=96.5,
        bar_date=date(2024, 1, 3),
    )
    # Second update should be a no-op (returns None)
    result = update_position_on_bar(
        tmp_db, pid,
        bar_open=110.0, bar_high=115.0, bar_low=108.0, bar_close=112.0,
        bar_date=date(2024, 1, 4),
    )
    assert result is None


# ---- v0.10.0 lifecycle additions ----

def test_bars_held_increments_each_bar(tmp_db: Path):
    """bars_held should advance by 1 each time a bar is processed."""
    pid = create_pending_position(
        tmp_db, None, "X", 100.0, 101.0, 10, 95.0, 110.0, date(2024, 1, 1),
        atr_at_signal=1.0,
    )
    confirm_entry(tmp_db, pid, 100.0, date(2024, 1, 2))

    # Process 3 quiet bars (no transitions)
    for i, d in enumerate([date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 5)]):
        update_position_on_bar(
            tmp_db, pid,
            bar_open=100.0 + i * 0.1, bar_high=101.0, bar_low=99.5, bar_close=100.5,
            bar_date=d,
        )

    pos = open_positions(tmp_db)[0]
    assert pos.bars_held == 3
    assert pos.last_bar_processed == "2024-01-05"


def test_max_hold_force_exit_at_21_bars(tmp_db: Path):
    """After 21 bars without hitting stop/target, force-exit at the close."""
    pid = create_pending_position(
        tmp_db, None, "X", 100.0, 101.0, 10, 95.0, 110.0, date(2024, 1, 1),
        atr_at_signal=1.0, max_hold_bars=21,
    )
    confirm_entry(tmp_db, pid, 100.0, date(2024, 1, 2))

    # Process 20 quiet bars (no transition)
    for i in range(20):
        bar_d = date(2024, 1, 3) + (date(2024, 1, 3) - date(2024, 1, 3))  # placeholder
        # Use sequential business-ish dates
        from datetime import timedelta
        bar_d = date(2024, 1, 3) + timedelta(days=i)
        update_position_on_bar(
            tmp_db, pid,
            bar_open=102.0, bar_high=103.0, bar_low=99.5, bar_close=102.0,
            bar_date=bar_d,
        )

    # Position should still be open after 20 bars
    pos = open_positions(tmp_db)
    assert len(pos) == 1
    assert pos[0].bars_held == 20

    # 21st bar should trigger max-hold force exit at the close
    from datetime import timedelta
    result = update_position_on_bar(
        tmp_db, pid,
        bar_open=103.0, bar_high=104.0, bar_low=102.0, bar_close=103.5,
        bar_date=date(2024, 1, 3) + timedelta(days=20),
    )
    assert result is not None
    assert result["reason"] == "max_hold_force_exit"
    assert result["exit_price"] == 103.5
    assert len(open_positions(tmp_db)) == 0


def test_idempotent_same_bar_reprocess(tmp_db: Path):
    """Processing the same bar twice should be a no-op the second time."""
    pid = create_pending_position(
        tmp_db, None, "X", 100.0, 101.0, 10, 95.0, 110.0, date(2024, 1, 1),
        atr_at_signal=1.0,
    )
    confirm_entry(tmp_db, pid, 100.0, date(2024, 1, 2))

    # First call processes bar
    update_position_on_bar(
        tmp_db, pid,
        bar_open=100.5, bar_high=101.0, bar_low=99.5, bar_close=100.8,
        bar_date=date(2024, 1, 3),
    )
    pos = open_positions(tmp_db)[0]
    assert pos.bars_held == 1

    # Second call with the same date should be a no-op
    result = update_position_on_bar(
        tmp_db, pid,
        bar_open=100.5, bar_high=101.0, bar_low=99.5, bar_close=100.8,
        bar_date=date(2024, 1, 3),
    )
    assert result is None
    pos = open_positions(tmp_db)[0]
    assert pos.bars_held == 1  # not incremented


def test_advance_open_positions_processes_each(
    tmp_db: Path, monkeypatch
):
    """advance_open_positions should process each open position's latest bar."""
    from app.data.cache import upsert_bars
    from app.portfolio import advance_open_positions
    import pandas as pd

    # Create and confirm two positions
    pid_a = create_pending_position(
        tmp_db, None, "AAA", 100.0, 101.0, 10, 95.0, 110.0, date(2024, 1, 1),
        atr_at_signal=1.0,
    )
    pid_b = create_pending_position(
        tmp_db, None, "BBB", 50.0, 51.0, 10, 47.0, 55.0, date(2024, 1, 1),
        atr_at_signal=1.0,
    )
    confirm_entry(tmp_db, pid_a, 100.0, date(2024, 1, 2))
    confirm_entry(tmp_db, pid_b, 50.0, date(2024, 1, 2))

    # Put bars in cache for both - AAA stays calm, BBB hits stop
    from app.data.database import connect
    with connect(tmp_db) as conn:
        df_a = pd.DataFrame({
            "open": [101.0], "high": [102.0], "low": [100.5], "close": [101.5],
            "volume": [1000],
        }, index=pd.DatetimeIndex([pd.Timestamp("2024-01-03")]))
        df_b = pd.DataFrame({
            "open": [49.0], "high": [49.5], "low": [46.0], "close": [46.5],
            "volume": [1000],
        }, index=pd.DatetimeIndex([pd.Timestamp("2024-01-03")]))
        upsert_bars(conn, "AAA", df_a)
        upsert_bars(conn, "BBB", df_b)

    # Establish the completed-session boundary and
    # freshness required by the guarded portfolio engine.
    from app.portfolio import position_manager
    from app.data.refresh_quality import (
        begin_refresh,
        finish_refresh,
    )

    required = date(2024, 1, 3)

    monkeypatch.setattr(
        position_manager,
        "completed_session",
        lambda *args, **kwargs: required,
    )

    for symbol in ("AAA", "BBB"):
        attempt = begin_refresh(
            tmp_db, symbol, required
        )

        finish_fixture_refresh(
            tmp_db,
            symbol,
            required,
            attempt,
            success=True,
            reason="synthetic_validated_refresh",
        )

    activity = advance_open_positions(tmp_db)

    # AAA should still be open with bars_held=1; BBB should be closed
    assert len(activity) == 1  # only BBB had a transition event
    assert activity[0]["symbol"] == "BBB"
    assert activity[0]["reason"] == "stop"

    opens = open_positions(tmp_db)
    assert len(opens) == 1
    assert opens[0].symbol == "AAA"
    assert opens[0].bars_held == 1

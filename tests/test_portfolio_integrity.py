"""Automated portfolio protection against unreliable historical data."""

import pytest

from tests.history_binding_fixtures import finish_fixture_refresh

from app.data.database import init_db, connect
from app.data.cache import upsert_bars

from app.data.reconciliation import (
    set_quality,
    hold_active_positions,
)

from app.data.refresh_quality import (
    begin_refresh,
    finish_refresh,
)

from app.portfolio import (
    create_pending_position,
    confirm_entry,
)

from app.portfolio import autoconfirm
from app.portfolio import position_manager

from tests.test_guarded_refresh import bars, END, NOW


class FixedClock:
    @staticmethod
    def now(tz=None):
        return NOW


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "portfolio-integrity.db"
    init_db(path)

    with connect(path) as conn:
        upsert_bars(conn, "TEST", bars())

    monkeypatch.setattr(
        autoconfirm, "datetime", FixedClock
    )

    monkeypatch.setattr(
        position_manager, "datetime", FixedClock
    )

    return path


def create_position(db, opened=False):
    pid = create_pending_position(
        db,
        signal_id=None,
        symbol="TEST",
        entry_zone_low=100,
        entry_zone_high=101,
        shares=10,
        stop_loss=95,
        target_1=110,
        signal_bar_date=END,
    )

    assert pid is not None

    if opened:
        confirm_entry(db, pid, 101, END)

    return pid


def mark_fresh(db):
    attempt = begin_refresh(db, "TEST", END)

    finish_fixture_refresh(
        db, "TEST", END, attempt,
        success=True,
        reason="synthetic_refresh",
    )


def quarantine(db):
    with connect(db) as conn:
        set_quality(
            conn,
            "TEST",
            "quarantined",
            "synthetic_split",
        )


def hold_position(db):
    with connect(db) as conn:
        hold_active_positions(
            conn, "TEST", "synthetic_split"
        )


def portfolio_snapshot(db):
    with connect(db) as conn:
        positions = [
            tuple(r) for r in conn.execute("""
                SELECT * FROM paper_positions
                ORDER BY position_id
            """)
        ]

        trades = [
            tuple(r) for r in conn.execute("""
                SELECT * FROM paper_trades
                ORDER BY trade_id
            """)
        ]

    return positions, trades


class ForbiddenExecutor:
    def fill(self, *args, **kwargs):
        pytest.fail("unsafe position fill attempted")


def test_quarantined_pending_unchanged(db):
    create_position(db)
    mark_fresh(db)
    quarantine(db)

    before = portfolio_snapshot(db)

    actions = autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    )

    assert actions == []
    assert portfolio_snapshot(db) == before


def test_unknown_refresh_blocks_autoconfirm(db):
    create_position(db)

    before = portfolio_snapshot(db)

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    ) == []

    assert portfolio_snapshot(db) == before


def test_failed_refresh_blocks_autoconfirm(db):
    create_position(db)

    attempt = begin_refresh(db, "TEST", END)

    finish_refresh(
        db, "TEST", END, attempt,
        success=False,
        reason="synthetic_failure",
    )

    before = portfolio_snapshot(db)

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    ) == []

    assert portfolio_snapshot(db) == before


def test_verified_history_does_not_release_pending(db):
    create_position(db)
    mark_fresh(db)
    hold_position(db)

    with connect(db) as conn:
        set_quality(
            conn, "TEST", "verified",
            "synthetic_history_repair",
        )

    before = portfolio_snapshot(db)

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    ) == []

    assert portfolio_snapshot(db) == before


def test_quarantined_open_position_unchanged(db):
    create_position(db, opened=True)
    mark_fresh(db)
    quarantine(db)

    before = portfolio_snapshot(db)

    activity = position_manager.advance_open_positions(db)

    assert len(activity) == 1
    assert activity[0]["event"] == "data_integrity_hold"
    assert portfolio_snapshot(db) == before


def test_verified_history_does_not_release_open_position(db):
    create_position(db, opened=True)
    mark_fresh(db)
    hold_position(db)

    with connect(db) as conn:
        set_quality(
            conn, "TEST", "verified",
            "synthetic_history_repair",
        )

    before = portfolio_snapshot(db)

    activity = position_manager.advance_open_positions(db)

    assert len(activity) == 1
    assert "position_basis_unresolved" in activity[0]["reason"]
    assert portfolio_snapshot(db) == before


def test_unknown_refresh_blocks_position_advancement(db):
    create_position(db, opened=True)

    before = portfolio_snapshot(db)

    activity = position_manager.advance_open_positions(db)

    assert activity[0]["event"] == "data_integrity_hold"
    assert portfolio_snapshot(db) == before


def test_fresh_position_can_advance(db, monkeypatch):
    create_position(db, opened=True)
    move_position_to_previous_session(db)
    mark_fresh(db)

    calls = []

    def recorder(**kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(
        position_manager,
        "update_position_on_bar",
        recorder,
    )

    position_manager.advance_open_positions(db)

    assert len(calls) == 1
    assert calls[0]["bar_date"] == END


def test_calendar_failure_blocks_autoconfirm(db, monkeypatch):
    create_position(db)
    mark_fresh(db)

    before = portfolio_snapshot(db)

    def unavailable(*args):
        raise RuntimeError("synthetic calendar failure")

    monkeypatch.setattr(
        autoconfirm,
        "completed_session",
        unavailable,
    )

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    ) == []

    assert portfolio_snapshot(db) == before


def test_calendar_failure_blocks_advancement(db, monkeypatch):
    create_position(db, opened=True)
    mark_fresh(db)

    before = portfolio_snapshot(db)

    def unavailable(*args):
        raise RuntimeError("synthetic calendar failure")

    monkeypatch.setattr(
        position_manager,
        "completed_session",
        unavailable,
    )

    assert position_manager.advance_open_positions(db) == []

    assert portfolio_snapshot(db) == before


def test_autoconfirm_disabled_remains_noop(db):
    create_position(db)
    mark_fresh(db)

    before = portfolio_snapshot(db)

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=False
    ) == []

    assert portfolio_snapshot(db) == before








def test_exit_transaction_rolls_back(db):
    import sqlite3
    from datetime import date

    pid = create_position(db, opened=True)
    before = portfolio_snapshot(db)

    with connect(db) as conn:
        conn.execute("""
            CREATE TRIGGER synthetic_exit_failure
            BEFORE UPDATE ON paper_positions
            WHEN NEW.status = 'closed'
            BEGIN
                SELECT RAISE(ABORT, 'synthetic failure');
            END
        """)

    with pytest.raises(
        sqlite3.IntegrityError,
        match="synthetic failure",
    ):
        position_manager.update_position_on_bar(
            db_path=db,
            position_id=pid,
            bar_open=90,
            bar_high=92,
            bar_low=89,
            bar_close=91,
            bar_date=date(2025, 3, 12),
        )

    assert portfolio_snapshot(db) == before


def test_pending_cannot_be_confirmed_twice(db):
    pid = create_position(db, opened=True)
    before = portfolio_snapshot(db)

    with pytest.raises(ValueError, match="not pending"):
        confirm_entry(db, pid, 102, END)

    assert portfolio_snapshot(db) == before


def test_open_position_cannot_be_cancelled(db):
    from app.portfolio import cancel_position

    pid = create_position(db, opened=True)
    before = portfolio_snapshot(db)

    with pytest.raises(ValueError, match="not pending"):
        cancel_position(db, pid, "synthetic cancellation")

    assert portfolio_snapshot(db) == before


@pytest.mark.parametrize("change", [
    "history",
    "quarantine",
    "refresh",
    "position",
])
def test_stale_decision_token_blocks_mutation(db, change):
    from app.data.decision_safety import (
        capture_decision_token,
        DecisionInvalidated,
    )

    pid = create_position(db, opened=True)
    mark_fresh(db)

    with connect(db) as conn:
        token = capture_decision_token(
            conn, "TEST", END, pid
        )

    with connect(db) as conn:
        if change == "history":
            conn.execute("""
                UPDATE ohlcv
                SET volume=volume+1
                WHERE symbol='TEST'
            """)
        elif change == "quarantine":
            set_quality(
                conn, "TEST", "quarantined",
                "synthetic_revision",
            )
        elif change == "position":
            conn.execute("""
                UPDATE paper_positions
                SET current_stop=current_stop+1
                WHERE position_id=?
            """, (pid,))

    if change == "refresh":
        begin_refresh(db, "TEST", END)

    before = portfolio_snapshot(db)

    with pytest.raises(DecisionInvalidated):
        position_manager.update_position_on_bar(
            db_path=db,
            position_id=pid,
            bar_open=90,
            bar_high=92,
            bar_low=89,
            bar_close=91,
            bar_date=END,
            decision_token=token,
        )

    assert portfolio_snapshot(db) == before


def test_advance_rejects_concurrent_history_change(
    db, monkeypatch
):
    create_position(db, opened=True)
    move_position_to_previous_session(db)
    mark_fresh(db)
    before = portfolio_snapshot(db)

    original = position_manager.update_position_on_bar

    def racing_update(*args, **kwargs):
        with connect(db) as conn:
            conn.execute("""
                UPDATE ohlcv
                SET volume=volume+1
                WHERE symbol='TEST'
            """)

        return original(*args, **kwargs)

    monkeypatch.setattr(
        position_manager,
        "update_position_on_bar",
        racing_update,
    )

    activity = position_manager.advance_open_positions(db)

    assert len(activity) == 1
    assert activity[0]["event"] == "data_integrity_hold"
    assert portfolio_snapshot(db) == before


def test_advance_rejects_concurrent_quarantine(
    db, monkeypatch
):
    create_position(db, opened=True)
    move_position_to_previous_session(db)
    mark_fresh(db)
    before = portfolio_snapshot(db)

    original = position_manager.update_position_on_bar

    def racing_update(*args, **kwargs):
        quarantine(db)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        position_manager,
        "update_position_on_bar",
        racing_update,
    )

    activity = position_manager.advance_open_positions(db)

    assert len(activity) == 1
    assert activity[0]["event"] == "data_integrity_hold"
    assert portfolio_snapshot(db) == before


def test_autoconfirm_rejects_concurrent_refresh(
    db, monkeypatch
):
    from types import SimpleNamespace
    from app.portfolio.execution import PaperExecutor

    create_position(db)
    move_position_to_previous_session(db)
    mark_fresh(db)
    before = portfolio_snapshot(db)

    monkeypatch.setattr(
        autoconfirm,
        "decide_entry",
        lambda **kwargs: SimpleNamespace(
            decision=autoconfirm.Decision.GO,
            fill_price=100.5,
            reason="synthetic_valid_entry",
        ),
    )

    class RacingExecutor(PaperExecutor):
        def fill(self, *args, **kwargs):
            begin_refresh(db, "TEST", END)
            return super().fill(*args, **kwargs)

    actions = autoconfirm.auto_confirm_pendings(
        db, RacingExecutor(), enabled=True
    )

    assert actions == []
    assert portfolio_snapshot(db) == before


def test_autocancel_rejects_concurrent_quarantine(
    db, monkeypatch
):
    from types import SimpleNamespace

    create_position(db)
    move_position_to_previous_session(db)
    mark_fresh(db)
    before = portfolio_snapshot(db)

    def racing_decision(**kwargs):
        quarantine(db)

        return SimpleNamespace(
            decision=autoconfirm.Decision.NOGO_CANCEL,
            reason="synthetic_invalid_entry",
        )

    monkeypatch.setattr(
        autoconfirm,
        "decide_entry",
        racing_decision,
    )

    actions = autoconfirm.auto_confirm_pendings(
        db, enabled=True
    )

    assert actions == []
    assert portfolio_snapshot(db) == before


@pytest.mark.parametrize(
    "changed_symbol", ["TEST", "SPY", "VIXY"]
)
def test_pending_rejects_changed_dependency(
    db, changed_symbol
):
    from app.data.decision_safety import (
        capture_decision_token,
        DecisionInvalidated,
    )

    for ticker in ("TEST", "SPY", "VIXY"):
        with connect(db) as conn:
            upsert_bars(conn, ticker, bars())

        attempt = begin_refresh(db, ticker, END)

        finish_fixture_refresh(
            db, ticker, END, attempt,
            success=True,
            reason="synthetic",
        )

    with connect(db) as conn:
        tokens = tuple(
            capture_decision_token(conn, ticker, END)
            for ticker in ("TEST", "SPY", "VIXY")
        )

    with connect(db) as conn:
        conn.execute(
            "UPDATE ohlcv SET volume=volume+1 "
            "WHERE symbol=?",
            (changed_symbol,),
        )

    before = portfolio_snapshot(db)

    with pytest.raises(DecisionInvalidated):
        create_pending_position(
            db_path=db,
            signal_id=None,
            symbol="TEST",
            entry_zone_low=100,
            entry_zone_high=101,
            shares=10,
            stop_loss=95,
            target_1=110,
            signal_bar_date=END,
            decision_tokens=tokens,
        )

    assert portfolio_snapshot(db) == before


@pytest.mark.parametrize("dependency_mode", [
    "valid",
    "missing_benchmark",
    "wrong_session",
])
def test_pending_dependency_contract(db, dependency_mode):
    from datetime import timedelta
    from app.data.decision_safety import (
        capture_decision_token,
        DecisionInvalidated,
    )

    for ticker in ("TEST", "SPY", "VIXY"):
        with connect(db) as conn:
            upsert_bars(conn, ticker, bars())

        attempt = begin_refresh(db, ticker, END)
        finish_fixture_refresh(
            db, ticker, END, attempt,
            success=True,
            reason="synthetic",
        )

    with connect(db) as conn:
        tokens = tuple(
            capture_decision_token(conn, ticker, END)
            for ticker in ("TEST", "SPY", "VIXY")
        )

    signal_date = END

    if dependency_mode == "missing_benchmark":
        tokens = tokens[:2]

    if dependency_mode == "wrong_session":
        signal_date = END - timedelta(days=1)

    kwargs = dict(
        db_path=db,
        signal_id=None,
        symbol="TEST",
        entry_zone_low=100,
        entry_zone_high=101,
        shares=10,
        stop_loss=95,
        target_1=110,
        signal_bar_date=signal_date,
        decision_tokens=tokens,
    )

    if dependency_mode == "valid":
        pid = create_pending_position(**kwargs)
        assert pid is not None

        assert create_pending_position(**kwargs) is None
    else:
        before = portfolio_snapshot(db)

        with pytest.raises(DecisionInvalidated):
            create_pending_position(**kwargs)

        assert portfolio_snapshot(db) == before


def test_advance_blocks_skipped_sessions(db):
    from app.data.session_integrity import expected_sessions
    from datetime import timedelta

    pid = create_position(db, opened=True)
    mark_fresh(db)

    sessions = expected_sessions(
        END - timedelta(days=14), END
    )

    assert len(sessions) >= 3
    baseline = sessions[-3].isoformat()

    with connect(db) as conn:
        conn.execute("""
            UPDATE paper_positions
            SET opened_at_bar=?,
                last_bar_processed=?
            WHERE position_id=?
        """, (baseline, baseline, pid))

    before = portfolio_snapshot(db)
    activity = position_manager.advance_open_positions(db)

    assert len(activity) == 1
    assert activity[0]["event"] == "data_integrity_hold"
    assert "unprocessed_sessions" in activity[0]["reason"]
    assert portfolio_snapshot(db) == before


def move_position_to_previous_session(db):
    from datetime import timedelta
    from app.data.session_integrity import expected_sessions

    sessions = expected_sessions(
        END - timedelta(days=14), END
    )

    assert sessions[-1] == END
    previous = sessions[-2].isoformat()

    with connect(db) as conn:
        conn.execute("""
            UPDATE paper_positions
            SET opened_at_bar=?,
                last_bar_processed=NULL
            WHERE symbol='TEST'
              AND status IN ('pending','open','partial')
        """, (previous,))



def test_pending_cannot_fill_on_signal_day(db, monkeypatch):
    create_position(db)
    mark_fresh(db)

    def forbidden(*args, **kwargs):
        pytest.fail("Signal-day entry evaluation attempted")

    monkeypatch.setattr(
        autoconfirm, "decide_entry", forbidden
    )

    before = portfolio_snapshot(db)

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    ) == []

    assert portfolio_snapshot(db) == before


def test_open_position_cannot_process_entry_day(db):
    create_position(db, opened=True)
    mark_fresh(db)

    before = portfolio_snapshot(db)

    assert position_manager.advance_open_positions(db) == []
    assert portfolio_snapshot(db) == before


@pytest.mark.parametrize("mode", [
    "quarantined", "basis_hold",
])
def test_manual_confirmation_respects_integrity(db, mode):
    pid = create_position(db)

    if mode == "quarantined":
        quarantine(db)
    else:
        hold_position(db)

    before = portfolio_snapshot(db)

    with pytest.raises(ValueError):
        confirm_entry(db, pid, 101, END)

    assert portfolio_snapshot(db) == before


@pytest.mark.parametrize("mode", [
    "quarantined", "basis_hold",
])
def test_manual_stop_respects_integrity(db, mode):
    pid = create_position(db, opened=True)

    if mode == "quarantined":
        quarantine(db)
    else:
        hold_position(db)

    before = portfolio_snapshot(db)

    with pytest.raises(ValueError):
        position_manager.adjust_stop(db, pid, 97)

    assert portfolio_snapshot(db) == before


def test_pending_blocks_missed_sessions(db):
    from datetime import timedelta
    from app.data.session_integrity import expected_sessions

    create_position(db)
    mark_fresh(db)

    sessions = expected_sessions(
        END - timedelta(days=14), END
    )

    with connect(db) as conn:
        conn.execute("""
            UPDATE paper_positions
            SET opened_at_bar=?
            WHERE symbol='TEST'
        """, (sessions[-3].isoformat(),))

    before = portfolio_snapshot(db)

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    ) == []

    assert portfolio_snapshot(db) == before


def test_wait_advances_pending_cursor(db, monkeypatch):
    from types import SimpleNamespace

    pid = create_position(db)
    move_position_to_previous_session(db)
    mark_fresh(db)

    monkeypatch.setattr(
        autoconfirm,
        "decide_entry",
        lambda **kwargs: SimpleNamespace(
            decision=autoconfirm.Decision.WAIT,
            reason="synthetic_wait",
        ),
    )

    assert autoconfirm.auto_confirm_pendings(
        db, ForbiddenExecutor(), enabled=True
    ) == []

    with connect(db) as conn:
        row = conn.execute("""
            SELECT status, last_bar_processed
            FROM paper_positions
            WHERE position_id=?
        """, (pid,)).fetchone()

    assert tuple(row) == ("pending", END.isoformat())

from types import SimpleNamespace

import pytest

from tests.history_binding_fixtures import finish_fixture_refresh

from app.api.equity_logic import (
    OpenMark, compute_equity, live_equity,
)
from app.data.database import connect
from app.data.session_integrity import completed_session
from app.data import session_integrity

from tests.test_portfolio_integrity import (
    db, create_position, mark_fresh,
    quarantine, hold_position, END,
)


def test_complete_equity():
    result = compute_equity(
        10000, 100,
        [OpenMark("TEST", 100, 10, 110)],
    )

    assert result.equity == 10200
    assert result.unrealized_pnl == 100
    assert result.valuation_complete


def test_missing_mark_is_subtotal():
    result = compute_equity(
        10000, 100,
        [OpenMark("TEST", 100, 10, None)],
    )

    assert result.equity == 10100
    assert not result.valuation_complete
    assert result.open_marks[0]["unrealized"] is None


@pytest.mark.parametrize("mode", [
    "fresh",
    "quarantined",
    "held",
    "unknown_refresh",
    "calendar_failure",
])
def test_live_equity_integrity(db, monkeypatch, mode):
    from app import config

    create_position(db, opened=True)

    monkeypatch.setattr(
        config, "get_settings",
        lambda: SimpleNamespace(account_equity=10000),
    )

    monkeypatch.setattr(
        session_integrity,
        "completed_session",
        lambda *args: END,
    )

    if mode != "unknown_refresh":
        mark_fresh(db)

    if mode == "quarantined":
        quarantine(db)

    if mode == "held":
        hold_position(db)

    if mode == "calendar_failure":
        def fail(*args):
            raise RuntimeError("calendar unavailable")

        monkeypatch.setattr(
            session_integrity,
            "completed_session", fail,
        )

    result = live_equity(db)

    assert len(result.open_marks) == 1

    if mode == "fresh":
        assert result.valuation_complete
        assert result.open_marks[0]["latest_close"] is not None
    else:
        assert not result.valuation_complete
        assert result.equity == 10000
        assert result.open_marks[0]["latest_close"] is None
        assert result.open_marks[0]["unrealized"] is None
        assert any(
            "valuation blocked" in warning
            for warning in result.warnings
        )


@pytest.mark.parametrize("mode", [
    "capacity",
    "incomplete_valuation",
])
def test_automated_admission_guard(
    db, monkeypatch, mode
):
    from app.data.cache import upsert_bars
    from app.data.refresh_quality import (
        begin_refresh, finish_refresh,
    )
    from app.data.decision_safety import (
        capture_decision_token,
        DecisionInvalidated,
    )
    from app.data import engine_settings
    from app.portfolio import create_pending_position
    from tests.test_guarded_refresh import bars
    from tests.test_portfolio_integrity import portfolio_snapshot

    create_position(db, opened=True)
    mark_fresh(db)

    if mode == "incomplete_valuation":
        quarantine(db)

    monkeypatch.setattr(
        engine_settings,
        "get_engine_settings",
        lambda *a: SimpleNamespace(
            max_open_positions=(
                1 if mode == "capacity" else 5
            )
        ),
    )

    for ticker in ("NEW", "SPY", "VIXY"):
        with connect(db) as conn:
            upsert_bars(conn, ticker, bars())

        attempt = begin_refresh(db, ticker, END)
        finish_fixture_refresh(
            db, ticker, END, attempt,
            success=True, reason="synthetic",
        )

    with connect(db) as conn:
        tokens = tuple(
            capture_decision_token(conn, ticker, END)
            for ticker in ("NEW", "SPY", "VIXY")
        )

    before = portfolio_snapshot(db)

    reason = (
        "portfolio_capacity_reached"
        if mode == "capacity"
        else "incomplete_account_valuation"
    )

    with pytest.raises(DecisionInvalidated, match=reason):
        create_pending_position(
            db_path=db,
            signal_id=None,
            symbol="NEW",
            entry_zone_low=100,
            entry_zone_high=101,
            shares=10,
            stop_loss=95,
            target_1=110,
            signal_bar_date=END,
            decision_tokens=tokens,
        )

    assert portfolio_snapshot(db) == before


def test_persisted_capacity_enforced(db):
    from app.data.engine_settings import validate_and_set
    from app.data.cache import upsert_bars
    from app.data.refresh_quality import (
        begin_refresh, finish_refresh,
    )
    from app.data.decision_safety import (
        capture_decision_token,
        DecisionInvalidated,
    )
    from app.portfolio import create_pending_position
    from tests.test_guarded_refresh import bars
    from tests.test_portfolio_integrity import portfolio_snapshot

    create_position(db, opened=True)
    mark_fresh(db)

    for ticker in ("NEW", "SPY", "VIXY"):
        with connect(db) as conn:
            upsert_bars(conn, ticker, bars())

        attempt = begin_refresh(db, ticker, END)
        finish_fixture_refresh(
            db, ticker, END, attempt,
            success=True, reason="synthetic",
        )

    with connect(db) as conn:
        tokens = tuple(
            capture_decision_token(conn, ticker, END)
            for ticker in ("NEW", "SPY", "VIXY")
        )

    kwargs = dict(
        db_path=db,
        signal_id=None,
        symbol="NEW",
        entry_zone_low=100,
        entry_zone_high=101,
        shares=10,
        stop_loss=95,
        target_1=110,
        signal_bar_date=END,
        decision_tokens=tokens,
    )

    validate_and_set(db, "max_open_positions", 1)
    before = portfolio_snapshot(db)

    with pytest.raises(
        DecisionInvalidated,
        match="portfolio_capacity_reached",
    ):
        create_pending_position(**kwargs)

    assert portfolio_snapshot(db) == before

    validate_and_set(db, "max_open_positions", 2)

    pid = create_pending_position(**kwargs)
    assert pid is not None


@pytest.mark.parametrize("mode, expected", [
    ("valid", None),
    ("excess_risk", "position_risk_budget_changed"),
    ("excess_notional", "position_notional_budget_changed"),
    ("invalid_geometry", "invalid_order_geometry"),
    ("nonfinite", "nonfinite_order_inputs"),
])
def test_atomic_risk_admission(db, monkeypatch, mode, expected):
    from app import config
    from app.data.cache import upsert_bars
    from app.data.refresh_quality import (
        begin_refresh, finish_refresh,
    )
    from app.data.decision_safety import (
        capture_decision_token,
        DecisionInvalidated,
    )
    from app.portfolio import create_pending_position
    from tests.test_guarded_refresh import bars
    from tests.test_portfolio_integrity import portfolio_snapshot

    monkeypatch.setattr(
        config, "get_settings",
        lambda: SimpleNamespace(
            account_equity=10000,
            risk_per_trade_pct=1.0,
            max_daily_loss_pct=3.0,
        ),
    )

    for ticker in ("TEST", "SPY", "VIXY"):
        with connect(db) as conn:
            upsert_bars(conn, ticker, bars())

        attempt = begin_refresh(db, ticker, END)

        finish_fixture_refresh(
            db, ticker, END, attempt,
            success=True, reason="synthetic",
        )

    with connect(db) as conn:
        tokens = tuple(
            capture_decision_token(conn, ticker, END)
            for ticker in ("TEST", "SPY", "VIXY")
        )

    kwargs = dict(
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

    if mode == "excess_risk":
        kwargs["shares"] = 20

    elif mode == "excess_notional":
        kwargs["shares"] = 30
        kwargs["stop_loss"] = 99

    elif mode == "invalid_geometry":
        kwargs["stop_loss"] = 102

    elif mode == "nonfinite":
        kwargs["entry_zone_high"] = float("nan")

    before = portfolio_snapshot(db)

    if expected is None:
        assert create_pending_position(**kwargs) is not None
    else:
        with pytest.raises(
            DecisionInvalidated, match=expected
        ):
            create_pending_position(**kwargs)

        assert portfolio_snapshot(db) == before


def test_atomic_admission_blocks_daily_loss(db, monkeypatch):
    from app import config
    from app.data.cache import upsert_bars
    from app.data.refresh_quality import (
        begin_refresh, finish_refresh,
    )
    from app.data.decision_safety import (
        capture_decision_token,
        DecisionInvalidated,
    )
    from app.portfolio import create_pending_position
    from tests.test_guarded_refresh import bars
    from tests.test_portfolio_integrity import portfolio_snapshot

    monkeypatch.setattr(
        config, "get_settings",
        lambda: SimpleNamespace(
            account_equity=10000,
            risk_per_trade_pct=1.0,
            max_daily_loss_pct=3.0,
        ),
    )

    for ticker in ("TEST", "SPY", "VIXY"):
        with connect(db) as conn:
            upsert_bars(conn, ticker, bars())

        attempt = begin_refresh(db, ticker, END)

        finish_fixture_refresh(
            db, ticker, END, attempt,
            success=True, reason="synthetic",
        )

    # Create a completed synthetic loss in a separate symbol.
    from app.portfolio import confirm_entry
    from app.portfolio.position_manager import update_position_on_bar

    pid = create_pending_position(
        db_path=db,
        signal_id=None,
        symbol="LOSS",
        entry_zone_low=99,
        entry_zone_high=100,
        shares=100,
        stop_loss=95,
        target_1=110,
        signal_bar_date=END,
    )

    confirm_entry(db, pid, 100, END)

    update_position_on_bar(
        db,
        position_id=pid,
        bar_open=95,
        bar_high=96,
        bar_low=94,
        bar_close=95,
        bar_date=END,
    )

    with connect(db) as conn:
        realized = conn.execute(
            "SELECT SUM(pnl_dollars) FROM paper_trades "
            "WHERE closed_at_bar=?",
            (END.isoformat(),),
        ).fetchone()[0]

        assert realized == -500

        tokens = tuple(
            capture_decision_token(conn, ticker, END)
            for ticker in ("TEST", "SPY", "VIXY")
        )

    before = portfolio_snapshot(db)

    with pytest.raises(
        DecisionInvalidated,
        match="daily_loss_limit_reached",
    ):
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

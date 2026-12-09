"""Automated decision integrity regression tests."""

from datetime import date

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

from app.data.decision_safety import (
    evaluate_history,
    evaluate_position,
    evaluate_regime,
)

from tests.test_guarded_refresh import bars, END


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "safety.db"
    init_db(path)

    with connect(path) as conn:
        for symbol in ("TEST", "SPY", "VIXY"):
            upsert_bars(conn, symbol, bars())

    return path


def mark_fresh(db, symbol):
    attempt = begin_refresh(db, symbol, END)

    finish_fixture_refresh(
        db, symbol, END, attempt,
        success=True,
        reason="synthetic_validated_refresh",
    )


def verify(db, symbol):
    with connect(db) as conn:
        set_quality(
            conn, symbol,
            "verified",
            "synthetic_verification",
        )


def test_unknown_refresh_blocks_decision(db):
    with connect(db) as conn:
        decision = evaluate_history(
            conn, "TEST", END
        )

    assert not decision.allowed
    assert "refresh_unknown" in decision.reasons


def test_fresh_history_allowed(db):
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        assert evaluate_history(
            conn, "TEST", END
        ).allowed


def test_strict_verification_policy(db):
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        decision = evaluate_history(
            conn, "TEST", END,
            require_verified=True,
        )

    assert not decision.allowed
    assert "history_not_verified" in decision.reasons

    verify(db, "TEST")
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        assert evaluate_history(
            conn, "TEST", END,
            require_verified=True,
        ).allowed


def test_quarantine_overrides_freshness(db):
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        set_quality(
            conn, "TEST",
            "quarantined",
            "synthetic_split",
        )

        decision = evaluate_history(
            conn, "TEST", END
        )

    assert not decision.allowed
    assert "history_quarantined" in decision.reasons


def test_failed_refresh_blocks_decision(db):
    mark_fresh(db, "TEST")

    attempt = begin_refresh(db, "TEST", END)

    finish_refresh(
        db, "TEST", END, attempt,
        success=False,
        reason="synthetic_outage",
    )

    with connect(db) as conn:
        decision = evaluate_history(
            conn, "TEST", END
        )

    assert not decision.allowed
    assert "refresh_failed" in decision.reasons


def test_in_progress_refresh_blocks_decision(db):
    mark_fresh(db, "TEST")
    begin_refresh(db, "TEST", END)

    with connect(db) as conn:
        decision = evaluate_history(
            conn, "TEST", END
        )

    assert not decision.allowed
    assert "refresh_refreshing" in decision.reasons


def test_previous_session_blocks_decision(db):
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        decision = evaluate_history(
            conn, "TEST", date(2025, 3, 12)
        )

    assert not decision.allowed
    assert "refresh_session_mismatch" in decision.reasons
    assert "cache_session_mismatch" in decision.reasons


def test_unadjusted_history_blocks_decision(db):
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        conn.execute("""
            UPDATE ohlcv SET adjusted=0
            WHERE symbol='TEST'
        """)

        decision = evaluate_history(
            conn, "TEST", END
        )

    assert not decision.allowed
    assert "unadjusted_history" in decision.reasons


def test_cache_mutation_invalidates_freshness(db):
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        conn.execute("""
            DELETE FROM ohlcv
            WHERE symbol='TEST'
              AND bar_date=?
        """, (END.isoformat(),))

        decision = evaluate_history(
            conn, "TEST", END
        )

    assert not decision.allowed
    assert "cache_session_mismatch" in decision.reasons


def test_position_hold_survives_verified_history(db):
    from app.portfolio import create_pending_position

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

    mark_fresh(db, "TEST")
    verify(db, "TEST")
    mark_fresh(db, "TEST")

    with connect(db) as conn:
        hold_active_positions(
            conn, "TEST", "split_basis_review"
        )

        assert evaluate_history(
            conn, "TEST", END
        ).allowed

        decision = evaluate_position(
            conn, "TEST", pid, END
        )

    assert not decision.allowed
    assert "position_basis_unresolved" in decision.reasons


def test_regime_requires_both_benchmarks(db):
    mark_fresh(db, "SPY")

    with connect(db) as conn:
        decision = evaluate_regime(conn, END)

    assert not decision.allowed

    assert "VIXY:refresh_unknown" in decision.reasons

    mark_fresh(db, "VIXY")

    with connect(db) as conn:
        assert evaluate_regime(conn, END).allowed


def test_benchmark_quarantine_blocks_regime(db):
    mark_fresh(db, "SPY")
    mark_fresh(db, "VIXY")

    with connect(db) as conn:
        set_quality(
            conn, "SPY",
            "quarantined",
            "synthetic_revision",
        )

        decision = evaluate_regime(conn, END)

    assert not decision.allowed
    assert "SPY:history_quarantined" in decision.reasons


def test_quarantine_is_symbol_specific(db):
    mark_fresh(db, "TEST")
    mark_fresh(db, "SPY")

    with connect(db) as conn:
        set_quality(
            conn, "TEST",
            "quarantined",
            "synthetic_revision",
        )

        assert not evaluate_history(
            conn, "TEST", END
        ).allowed

        assert evaluate_history(
            conn, "SPY", END
        ).allowed

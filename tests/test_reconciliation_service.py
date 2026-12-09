"""Provider-free transactional reconciliation tests."""

import pytest
import pandas as pd

from app.data.database import init_db, connect
from app.data.cache import load_bars, upsert_bars

from app.data.reconciliation import (
    quality_state,
    position_basis_held,
)

from app.data.reconciliation_service import (
    read_snapshot,
    reconcile_incremental,
    apply_validated_replacement,
    ConcurrentHistoryChange,
)

from tests.test_reconciliation import history, rescale


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "reconcile.db"
    init_db(path)

    with connect(path) as conn:
        upsert_bars(conn, "TEST", history(10))

    return path


def test_incremental_append(db):
    snap = read_snapshot(db, "TEST")
    incoming = history(12).iloc[5:]

    result = reconcile_incremental(
        db, snap, incoming
    )

    assert result.bars_written == 2
    assert result.state == "unknown"

    with connect(db) as conn:
        assert len(load_bars(conn, "TEST")) == 12


def test_split_quarantine_preserves_history(db):
    snap = read_snapshot(db, "TEST")

    result = reconcile_incremental(
        db,
        snap,
        rescale(history(12), 4),
    )

    assert result.state == "quarantined"
    assert result.requires_full_refresh
    assert result.bars_written == 0

    current = read_snapshot(db, "TEST")

    assert current.digest == snap.digest
    assert current.quality == "quarantined"


def test_missing_overlap_quarantines(db):
    snap = read_snapshot(db, "TEST")

    result = reconcile_incremental(
        db, snap, history(12).iloc[-2:]
    )

    assert result.state == "quarantined"
    assert result.bars_written == 0


def test_concurrent_write_aborts(db):
    snap = read_snapshot(db, "TEST")

    with connect(db) as conn:
        upsert_bars(conn, "TEST", history(11))

    with pytest.raises(ConcurrentHistoryChange):
        reconcile_incremental(
            db, snap, history(12)
        )


def quarantine(db):
    snap = read_snapshot(db, "TEST")

    reconcile_incremental(
        db, snap, rescale(history(12), 4)
    )

    return read_snapshot(db, "TEST")


def test_quarantine_cannot_clear_incrementally(db):
    snap = quarantine(db)

    result = reconcile_incremental(
        db, snap, history(12)
    )

    assert result.state == "quarantined"
    assert result.bars_written == 0


def test_validated_replacement(db):
    snap = quarantine(db)

    result = apply_validated_replacement(
        db,
        snap,
        rescale(history(12), 4),
        evidence={"fixture": "synthetic_split"},
        validator=lambda old, new, evidence: True,
    )

    assert result.state == "verified"
    assert result.bars_written == 12

    with connect(db) as conn:
        assert quality_state(conn, "TEST") == "verified"
        assert len(load_bars(conn, "TEST")) == 12


def test_replacement_requires_evidence(db):
    snap = quarantine(db)

    with pytest.raises(ValueError):
        apply_validated_replacement(
            db,
            snap,
            history(12),
            evidence={},
            validator=lambda *args: True,
        )

    assert read_snapshot(db, "TEST").quality == "quarantined"


def test_rejected_replacement_preserves_data(db):
    snap = quarantine(db)

    with pytest.raises(ValueError):
        apply_validated_replacement(
            db,
            snap,
            rescale(history(12), 4),
            evidence={"fixture": "rejected"},
            validator=lambda *args: False,
        )

    current = read_snapshot(db, "TEST")

    assert current.digest == snap.digest
    assert current.quality == "quarantined"


def test_incomplete_replacement_rejected(db):
    snap = quarantine(db)

    with pytest.raises(ValueError):
        apply_validated_replacement(
            db,
            snap,
            history(12).iloc[1:],
            evidence={"fixture": "incomplete"},
            validator=lambda *args: True,
        )


def test_replacement_requires_quarantine(db):
    snap = read_snapshot(db, "TEST")

    with pytest.raises(ValueError):
        apply_validated_replacement(
            db,
            snap,
            history(12),
            evidence={"fixture": "not_quarantined"},
            validator=lambda *args: True,
        )


def test_replacement_rollback_on_write_failure(db):
    snap = quarantine(db)

    with connect(db) as conn:
        conn.execute("""
            CREATE TRIGGER reject_repair
            BEFORE UPDATE ON ohlcv
            WHEN NEW.symbol = 'TEST'
            BEGIN
                SELECT RAISE(ABORT, 'synthetic failure');
            END
        """)

    with pytest.raises(Exception, match="synthetic failure"):
        apply_validated_replacement(
            db,
            snap,
            rescale(history(12), 4),
            evidence={"fixture": "rollback"},
            validator=lambda *args: True,
        )

    current = read_snapshot(db, "TEST")

    assert current.digest == snap.digest
    assert current.quality == "quarantined"


def test_position_hold_survives_replacement(db):
    from datetime import date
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
        signal_bar_date=date(2026, 1, 1),
    )

    snap = quarantine(db)

    apply_validated_replacement(
        db,
        snap,
        rescale(history(12), 4),
        evidence={"fixture": "synthetic_split"},
        validator=lambda *args: True,
    )

    with connect(db) as conn:
        assert position_basis_held(conn, pid)
        assert quality_state(conn, "TEST") == "verified"

        row = conn.execute("""
            SELECT shares, entry_price, status
            FROM paper_positions
            WHERE position_id=?
        """, (pid,)).fetchone()

        assert tuple(row) == (10, 101.0, "pending")

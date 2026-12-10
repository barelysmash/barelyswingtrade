import sqlite3

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from app.data.guarded_refresh import guarded_refresh
from app.data.reconciliation import ensure_schema, set_quality
from app.data.cache import upsert_bars

from app.data.reconciliation_service import (
    read_snapshot,
    reconcile_incremental,
)

from app.data.history_binding import (
    read_history_binding,
    binding_reasons,
)

from app.data.refresh_quality import (
    begin_refresh,
    read_refresh_quality,
    require_refresh_owner,
)

from app.data.session_integrity import completed_session

from app.data.volume_reconciliation import (
    plan_volume_revisions,
)


NOW = datetime(
    2026, 12, 9, 22, 0,
    tzinfo=timezone.utc,
)

REQUIRED = NOW.date()

SYMBOL = "TEST"


class Provider:

    def __init__(self, frame):
        self.frame = frame
        self.calls = []

    def fetch_daily_bars(self, symbol, start, end):

        assert symbol == SYMBOL

        self.calls.append((start, end))

        return self.frame.loc[
            str(start):str(end)
        ].copy(deep=True)


def refresh(db, frame, now=NOW):

    return guarded_refresh(
        db,
        Provider(frame),
        SYMBOL,
        frame.index[0].date(),
        now=now,
    )


def ledger(db):

    with closing(sqlite3.connect(db)) as conn:

        conn.row_factory = sqlite3.Row

        exists = conn.execute("""
            SELECT 1 FROM sqlite_master
            WHERE name='history_volume_revisions'
        """).fetchone()

        if exists is None:
            return []

        return [
            dict(row)
            for row in conn.execute("""
                SELECT *
                FROM history_volume_revisions
                ORDER BY revision_id
            """)
        ]


@pytest.fixture
def workspace(tmp_path):

    assert completed_session(NOW) == REQUIRED

    db = tmp_path / "history.db"

    frame = pd.DataFrame({
        "open": 100.0,
        "high": 102.0,
        "low": 99.0,
        "close": 101.0,
        "volume": 10000.0,
    }, index=pd.bdate_range(
        "2026-12-01",
        "2026-12-09",
        name="bar_date",
    ))

    with closing(sqlite3.connect(db)) as conn:

        conn.executescript("""
            CREATE TABLE ohlcv (
                symbol TEXT NOT NULL,
                bar_date TEXT NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                adjusted INTEGER NOT NULL,
                inserted_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(symbol, bar_date)
            );

            CREATE TABLE paper_positions (
                position_id INTEGER PRIMARY KEY,
                symbol TEXT NOT NULL,
                status TEXT NOT NULL
            );

            INSERT INTO paper_positions
            VALUES (1,'TEST','open');
        """)

        conn.execute("BEGIN")
        ensure_schema(conn)
        upsert_bars(conn, SYMBOL, frame)
        conn.commit()

    outcome = refresh(db, frame)

    assert outcome.result.bars_written == 0

    with closing(sqlite3.connect(db)) as conn:

        receipt = read_history_binding(conn, SYMBOL)

        assert receipt is not None

    return db, frame


@pytest.mark.parametrize("delta", [125.0, -125.0])
def test_bound_volume_revision(workspace, delta):

    db, old = workspace

    before = read_snapshot(db, SYMBOL)

    incoming = old.copy()

    incoming.loc[
        incoming.index[-2], "volume"
    ] += delta

    outcome = refresh(db, incoming)

    assert outcome.result.bars_written == 0
    assert outcome.result.volume_rows_revised == 1

    after = read_snapshot(db, SYMBOL)

    pd.testing.assert_frame_equal(
        after.history,
        incoming,
        check_freq=False,
    )

    records = ledger(db)

    assert len(records) == 1

    record = records[0]

    assert record["old_volume"] == 10000
    assert record["new_volume"] == 10000 + delta

    assert record["previous_history_digest"] == before.digest
    assert record["resulting_history_digest"] == after.digest

    with closing(sqlite3.connect(db)) as conn:

        receipt = read_history_binding(conn, SYMBOL)
        state = read_refresh_quality(conn, SYMBOL)

        assert receipt.history_digest == after.digest
        assert receipt.attempt_id == record["attempt_id"]
        assert not binding_reasons(conn, SYMBOL, state)

        assert conn.execute("""
            SELECT * FROM paper_positions
        """).fetchall() == [(1, "TEST", "open")]

        assert conn.execute("""
            SELECT COUNT(*) FROM position_basis_holds
        """).fetchone()[0] == 0


def test_repeat_is_idempotent(workspace):

    db, frame = workspace

    frame.loc[frame.index[-1], "volume"] += 50

    refresh(db, frame)

    outcome = refresh(db, frame)

    assert outcome.result.volume_rows_revised == 0
    assert len(ledger(db)) == 1


def test_new_bar_and_volume_revision_atomic(workspace):

    db, frame = workspace

    frame.loc[frame.index[-1], "volume"] += 50

    frame.loc[pd.Timestamp("2026-12-10")] = [
        100, 102, 99, 101, 20000
    ]

    next_now = datetime(
        2026, 12, 10, 22, 0,
        tzinfo=timezone.utc,
    )

    result = refresh(db, frame, next_now).result

    assert result.bars_written == 1
    assert result.volume_rows_revised == 1

    current = read_snapshot(db, SYMBOL)

    record = ledger(db)[0]

    assert record["resulting_history_digest"] == current.digest

    with closing(sqlite3.connect(db)) as conn:

        binding = read_history_binding(conn, SYMBOL)

        assert binding.history_digest == current.digest


def test_unguarded_refresh_preserves_overlap(workspace):

    db, frame = workspace

    snapshot = read_snapshot(db, SYMBOL)

    frame.loc[frame.index[-1], "volume"] += 50

    outcome = reconcile_incremental(
        db, snapshot, frame
    )

    assert outcome.volume_rows_revised == 0
    assert not ledger(db)

    assert read_snapshot(db, SYMBOL).digest == snapshot.digest


def test_mixed_price_volume_revision_not_applied(workspace):

    db, frame = workspace

    snapshot = read_snapshot(db, SYMBOL)

    frame.loc[frame.index[-1], "volume"] += 50

    # Small price revision within the existing
    # price-overlap tolerance.
    frame.loc[frame.index[-1], "close"] += 0.01

    outcome = refresh(db, frame)

    assert outcome.result.volume_rows_revised == 0
    assert not ledger(db)

    assert read_snapshot(db, SYMBOL).digest == snapshot.digest


def test_preexisting_hold_preserved(workspace):

    db, frame = workspace

    with closing(sqlite3.connect(db)) as conn:

        conn.execute("""
            INSERT INTO position_basis_holds
            VALUES (1,'TEST','manual_review','2026-12-09')
        """)

        conn.commit()

    frame.loc[frame.index[-1], "volume"] += 50

    refresh(db, frame)

    with closing(sqlite3.connect(db)) as conn:

        assert conn.execute("""
            SELECT * FROM position_basis_holds
        """).fetchall() == [
            (1, "TEST", "manual_review", "2026-12-09")
        ]


def test_tampered_bound_history_rejected(workspace):

    db, frame = workspace

    with closing(sqlite3.connect(db)) as conn:

        conn.execute("""
            UPDATE ohlcv
            SET volume=12345
            WHERE symbol=?
              AND bar_date=?
        """, (
            SYMBOL,
            frame.index[0].date().isoformat(),
        ))

        conn.commit()

    frame.loc[frame.index[-1], "volume"] += 50

    with pytest.raises(
        RuntimeError,
        match="history_binding_digest_mismatch",
    ):

        refresh(db, frame)

    assert not ledger(db)


def test_missing_receipt_remains_strict(workspace):

    db, frame = workspace

    with closing(sqlite3.connect(db)) as conn:

        conn.execute("""
            DELETE FROM history_bindings
            WHERE symbol=?
        """, (SYMBOL,))

        conn.commit()

    frame.loc[frame.index[-1], "volume"] += 50

    snapshot = read_snapshot(db, SYMBOL)

    attempt = begin_refresh(
        db, SYMBOL, REQUIRED
    )

    result = reconcile_incremental(
        db,
        snapshot,
        frame,
        transaction_guard=lambda conn:
            require_refresh_owner(
                conn, SYMBOL, REQUIRED, attempt
            ),
        transaction_complete=lambda conn:
            pytest.fail("Receipt must not be issued"),
    )

    assert result.state == "quarantined"
    assert not ledger(db)


def test_quarantine_not_released(workspace):

    db, frame = workspace

    with closing(sqlite3.connect(db)) as conn:

        conn.execute("BEGIN")

        set_quality(
            conn,
            SYMBOL,
            "quarantined",
            "manual_review",
        )

        conn.commit()

    snapshot = read_snapshot(db, SYMBOL)

    frame.loc[frame.index[-1], "volume"] += 50

    result = reconcile_incremental(
        db,
        snapshot,
        frame,
    )

    assert result.state == "quarantined"
    assert not ledger(db)

    assert read_snapshot(db, SYMBOL).digest == snapshot.digest


def test_receipt_failure_rolls_back_volume_and_ledger(workspace):

    db, frame = workspace

    snapshot = read_snapshot(db, SYMBOL)

    attempt = begin_refresh(
        db, SYMBOL, REQUIRED
    )

    frame.loc[frame.index[-1], "volume"] += 50

    def fail_completion(conn):

        raise RuntimeError("synthetic_receipt_failure")

    with pytest.raises(
        RuntimeError,
        match="synthetic_receipt_failure",
    ):

        reconcile_incremental(
            db,
            snapshot,
            frame,
            transaction_guard=lambda conn:
                require_refresh_owner(
                    conn, SYMBOL, REQUIRED, attempt
                ),
            transaction_complete=fail_completion,
        )

    assert read_snapshot(db, SYMBOL).digest == snapshot.digest
    assert not ledger(db)


def test_overlap_missing_session_rejected(workspace):

    db, cached = workspace

    incoming = cached.drop(
        cached.index[-2]
    ).copy()

    incoming.loc[
        incoming.index[-1], "volume"
    ] += 50

    with pytest.raises(
        ValueError,
        match="volume_revision_overlap_date_mismatch",
    ):

        plan_volume_revisions(
            cached, incoming
        )

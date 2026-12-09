"""Persistent refresh status, independent of adjustment integrity."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.data.reconciliation_service import write_transaction


@dataclass(frozen=True)
class RefreshQuality:
    symbol: str
    state: str
    required_session: str | None = None
    reason: str = "not_checked"
    attempt_id: int = 0


def ensure_refresh_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS refresh_quality (
            symbol TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK (
                state IN ('refreshing', 'fresh', 'failed')
            ),
            required_session TEXT NOT NULL,
            reason TEXT NOT NULL,
            attempt_id INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS refresh_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            state TEXT NOT NULL,
            required_session TEXT NOT NULL,
            reason TEXT NOT NULL,
            attempt_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )
    """)


def read_refresh_quality(conn, symbol):
    exists = conn.execute("""
        SELECT 1 FROM sqlite_master
        WHERE type='table'
          AND name='refresh_quality'
    """).fetchone()

    if not exists:
        return RefreshQuality(symbol, "unknown")

    row = conn.execute("""
        SELECT state, required_session,
               reason, attempt_id
        FROM refresh_quality
        WHERE symbol=?
    """, (symbol,)).fetchone()

    if row is None:
        return RefreshQuality(symbol, "unknown")

    return RefreshQuality(
        symbol, row[0], row[1], row[2], row[3]
    )


def record_event(
    conn, symbol, state, session, reason, attempt
):
    now = datetime.now(timezone.utc).isoformat()

    conn.execute("""
        INSERT INTO refresh_quality (
            symbol, state, required_session,
            reason, attempt_id, updated_at
        ) VALUES (?,?,?,?,?,?)
        ON CONFLICT(symbol) DO UPDATE SET
            state=excluded.state,
            required_session=excluded.required_session,
            reason=excluded.reason,
            attempt_id=excluded.attempt_id,
            updated_at=excluded.updated_at
    """, (symbol, state, session, reason, attempt, now))

    conn.execute("""
        INSERT INTO refresh_events (
            symbol, state, required_session,
            reason, attempt_id, created_at
        ) VALUES (?,?,?,?,?,?)
    """, (symbol, state, session, reason, attempt, now))


def begin_refresh(db_path, symbol, required_session: date):
    with write_transaction(db_path) as conn:
        ensure_refresh_schema(conn)

        previous = read_refresh_quality(conn, symbol)
        session = required_session.isoformat()

        if (
            previous.required_session
            and session < previous.required_session
        ):
            raise ValueError("refresh_session_regression")

        attempt = previous.attempt_id + 1

        record_event(
            conn, symbol, "refreshing",
            session, "refresh_started", attempt,
        )

        return attempt


def finish_refresh(
    db_path,
    symbol,
    required_session: date,
    attempt_id: int,
    *,
    success: bool,
    reason: str,
):
    with write_transaction(db_path) as conn:
        ensure_refresh_schema(conn)

        previous = read_refresh_quality(conn, symbol)

        if (
            previous.attempt_id != attempt_id
            or previous.state != "refreshing"
            or previous.required_session
                != required_session.isoformat()
        ):
            raise RuntimeError("refresh_attempt_superseded")

        if success:
            latest = conn.execute("""
                SELECT MAX(bar_date)
                FROM ohlcv
                WHERE symbol=?
            """, (symbol,)).fetchone()[0]

            if latest != required_session.isoformat():
                raise ValueError("cache_session_not_current")

            raise RuntimeError(
                "atomic_validation_required"
            )

        record_event(
            conn,
            symbol,
            "fresh" if success else "failed",
            required_session.isoformat(),
            reason,
            attempt_id,
        )


def refresh_is_current(conn, symbol, required_session):
    from app.data.history_binding import binding_reasons

    status = read_refresh_quality(conn, symbol)

    return (
        status.state == "fresh"
        and status.required_session
            == required_session.isoformat()
        and not binding_reasons(conn, symbol, status)
    )


def require_refresh_owner(
    conn, symbol, required_session, attempt_id
):
    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    current = read_refresh_quality(conn, symbol)

    if (
        current.state != "refreshing"
        or current.attempt_id != attempt_id
        or current.required_session
            != required_session.isoformat()
    ):
        raise RuntimeError("refresh_attempt_superseded")

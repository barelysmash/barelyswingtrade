"""Bind successful refreshes to the exact committed history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.data.reconciliation import (
    history_digest,
    quality_state,
)

from app.data.replacement_evidence import (
    quarantine_revision,
)

from app.data.refresh_quality import (
    record_event,
    require_refresh_owner,
)


@dataclass(frozen=True)
class HistoryBinding:
    symbol: str
    required_session: str
    attempt_id: int
    history_digest: str
    reconciliation_revision: int
    validated_at: str


def ensure_binding_schema(conn):
    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS history_bindings (
            symbol TEXT PRIMARY KEY,
            required_session TEXT NOT NULL,
            attempt_id INTEGER NOT NULL,
            history_digest TEXT NOT NULL,
            reconciliation_revision INTEGER NOT NULL,
            validated_at TEXT NOT NULL
        )
    """)


def read_history_binding(conn, symbol):
    exists = conn.execute("""
        SELECT 1
        FROM sqlite_master
        WHERE type='table'
          AND name='history_bindings'
    """).fetchone()

    if not exists:
        return None

    row = conn.execute("""
        SELECT symbol,
               required_session,
               attempt_id,
               history_digest,
               reconciliation_revision,
               validated_at
        FROM history_bindings
        WHERE symbol=?
    """, (symbol,)).fetchone()

    return HistoryBinding(*row) if row else None


def complete_validated_refresh(
    conn,
    symbol: str,
    required_session: date,
    attempt_id: int,
):
    """Complete an accepted refresh within its write transaction."""

    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    require_refresh_owner(
        conn,
        symbol,
        required_session,
        attempt_id,
    )

    if quality_state(conn, symbol) == "quarantined":
        raise ValueError("history_quarantined")

    latest, invalid = conn.execute("""
        SELECT MAX(bar_date),
               SUM(
                   CASE WHEN adjusted IS NOT 1
                   THEN 1 ELSE 0 END
               )
        FROM ohlcv
        WHERE symbol=?
    """, (symbol,)).fetchone()

    session = required_session.isoformat()

    if latest != session:
        raise ValueError("cache_session_not_current")

    if invalid:
        raise ValueError("unadjusted_history")

    ensure_binding_schema(conn)

    digest = history_digest(conn, symbol)
    revision = quarantine_revision(conn, symbol)

    now = datetime.now(timezone.utc).isoformat()

    conn.execute("""
        INSERT INTO history_bindings (
            symbol,
            required_session,
            attempt_id,
            history_digest,
            reconciliation_revision,
            validated_at
        )
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(symbol) DO UPDATE SET
            required_session=excluded.required_session,
            attempt_id=excluded.attempt_id,
            history_digest=excluded.history_digest,
            reconciliation_revision=excluded.reconciliation_revision,
            validated_at=excluded.validated_at
    """, (
        symbol,
        session,
        attempt_id,
        digest,
        revision,
        now,
    ))

    record_event(
        conn,
        symbol,
        "fresh",
        session,
        "completed_session_digest_validated",
        attempt_id,
    )

    return HistoryBinding(
        symbol,
        session,
        attempt_id,
        digest,
        revision,
        now,
    )


def binding_reasons(conn, symbol, refresh):
    """Explain why a freshness receipt cannot authorize decisions."""

    receipt = read_history_binding(conn, symbol)

    if receipt is None:
        return ("history_binding_missing",)

    reasons = []

    if receipt.required_session != refresh.required_session:
        reasons.append("history_binding_session_mismatch")

    if (
        receipt.attempt_id <= 0
        or receipt.attempt_id != refresh.attempt_id
    ):
        reasons.append("history_binding_attempt_mismatch")

    try:
        digest = history_digest(conn, symbol)
    except (ValueError, TypeError, OverflowError):
        reasons.append("history_binding_digest_unreadable")
    else:
        if receipt.history_digest != digest:
            reasons.append("history_binding_digest_mismatch")

    if receipt.reconciliation_revision != quarantine_revision(
        conn, symbol
    ):
        reasons.append("history_binding_revision_mismatch")

    return tuple(reasons)


def require_intact_history(conn, symbol):
    """Do not let incremental refresh bless altered older history."""

    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    receipt = read_history_binding(conn, symbol)

    if receipt is None:
        # The receipt-publishing reconciliation path
        # requires full-history provider equality before
        # accepting an unbound existing cache.
        return

    if receipt.history_digest != history_digest(conn, symbol):
        raise RuntimeError("history_binding_digest_mismatch")

    if receipt.reconciliation_revision != quarantine_revision(
        conn, symbol
    ):
        raise RuntimeError("history_binding_revision_mismatch")


def anchor_reviewed_replacement(conn, symbol):
    """Establish an approved replacement basis, not freshness.

    Attempt zero explicitly denotes a reviewed history that
    still requires a successful guarded refresh.
    """

    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    if quality_state(conn, symbol) != "verified":
        raise ValueError("replacement_not_verified")

    session = conn.execute("""
        SELECT MAX(bar_date) FROM ohlcv WHERE symbol=?
    """, (symbol,)).fetchone()[0]

    if session is None:
        raise ValueError("empty_replacement_history")

    ensure_binding_schema(conn)

    conn.execute("""
        INSERT INTO history_bindings (
            symbol,
            required_session,
            attempt_id,
            history_digest,
            reconciliation_revision,
            validated_at
        )
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(symbol) DO UPDATE SET
            required_session=excluded.required_session,
            attempt_id=excluded.attempt_id,
            history_digest=excluded.history_digest,
            reconciliation_revision=excluded.reconciliation_revision,
            validated_at=excluded.validated_at
    """, (
        symbol,
        session,
        0,
        history_digest(conn, symbol),
        quarantine_revision(conn, symbol),
        datetime.now(timezone.utc).isoformat(),
    ))

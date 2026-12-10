"""Reconcile provider volume revisions without changing price basis.

Used only inside guarded reconciliation transactions.
Unbound histories retain their existing strict validation policy.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pandas as pd

from app.data.reconciliation import (
    PRICE_COLUMNS,
    history_digest,
    validate_history,
)

from app.data.session_integrity import (
    validate_session_coverage,
)


def ensure_volume_revision_schema(conn):

    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS history_volume_revisions (
            revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            bar_date TEXT NOT NULL,
            old_volume REAL NOT NULL CHECK(old_volume >= 0),
            new_volume REAL NOT NULL CHECK(new_volume >= 0),
            required_session TEXT NOT NULL,
            attempt_id INTEGER NOT NULL CHECK(attempt_id > 0),
            previous_history_digest TEXT NOT NULL,
            resulting_history_digest TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            CHECK(old_volume != new_volume)
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS
            idx_history_volume_revisions_symbol
        ON history_volume_revisions (
            symbol, bar_date, revision_id
        )
    """)


def plan_volume_revisions(cached, incoming):

    if cached.empty or incoming.empty:
        return ()

    common = cached.index.intersection(incoming.index)

    if common.empty:
        return ()

    old = cached.loc[common]
    new = incoming.loc[common]

    different = old["volume"] != new["volume"]

    if not different.any():
        return ()

    # Do not mix volume corrections with price
    # revisions, even inside the old price tolerance.
    prices = list(PRICE_COLUMNS)

    if not (
        old[prices].to_numpy()
        == new[prices].to_numpy()
    ).all():
        return ()

    expected = cached.loc[
        incoming.index[0]:
    ].index

    provider_prefix = incoming.loc[
        :cached.index[-1]
    ].index

    if not expected.equals(provider_prefix):
        raise ValueError(
            "volume_revision_overlap_date_mismatch"
        )

    validate_history(cached)
    validate_history(incoming)

    return tuple(
        (
            index.date().isoformat(),
            float(old.at[index, "volume"]),
            float(new.at[index, "volume"]),
        )
        for index in common[different.to_numpy()]
    )


def apply_volume_revisions(
    conn,
    snapshot,
    incoming,
    revisions,
):
    """Persist volume revisions and evidence in the caller's transaction."""

    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    if not revisions:
        return 0

    from app.data.history_binding import read_history_binding
    from app.data.refresh_quality import (
        read_refresh_quality,
        require_refresh_owner,
    )

    symbol = snapshot.symbol

    binding = read_history_binding(conn, symbol)

    if (
        not snapshot.binding_present
        or binding is None
        or binding.history_digest != snapshot.digest
        or binding.reconciliation_revision
        != snapshot.revision
    ):
        raise RuntimeError(
            "volume_revision_requires_intact_binding"
        )

    refresh = read_refresh_quality(conn, symbol)

    required = date.fromisoformat(
        refresh.required_session
    )

    require_refresh_owner(
        conn,
        symbol,
        required,
        refresh.attempt_id,
    )

    if incoming.index[-1].date() != required:

        raise ValueError(
            "volume_revision_session_mismatch"
        )

    validate_session_coverage(
        incoming,
        incoming.index[0].date(),
        required,
        allow_initial_listing=False,
    )

    # Recompute the permitted mutation plan rather
    # than trusting supplied row-change instructions.
    expected = plan_volume_revisions(
        snapshot.history,
        incoming,
    )

    if tuple(revisions) != expected:

        raise ValueError(
            "volume_revision_plan_mismatch"
        )

    ensure_volume_revision_schema(conn)

    for session, old, new in revisions:

        result = conn.execute("""
            UPDATE ohlcv
            SET volume=?
            WHERE symbol=?
              AND bar_date=?
              AND volume=?
              AND adjusted=1
        """, (
            new,
            symbol,
            session,
            old,
        ))

        if result.rowcount != 1:

            raise RuntimeError(
                "volume_revision_row_changed"
            )

    resulting_digest = history_digest(
        conn, symbol
    )

    recorded_at = datetime.now(
        timezone.utc
    ).isoformat()

    conn.executemany("""
        INSERT INTO history_volume_revisions (
            symbol,
            bar_date,
            old_volume,
            new_volume,
            required_session,
            attempt_id,
            previous_history_digest,
            resulting_history_digest,
            recorded_at
        )
        VALUES (?,?,?,?,?,?,?,?,?)
    """, [
        (
            symbol,
            session,
            old,
            new,
            required.isoformat(),
            refresh.attempt_id,
            snapshot.digest,
            resulting_digest,
            recorded_at,
        )
        for session, old, new in revisions
    ])

    return len(revisions)

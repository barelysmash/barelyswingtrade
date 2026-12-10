"""Atomic historical cache reconciliation.

Provider retrieval occurs outside write transactions.
History repair never releases position-basis holds.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import pandas as pd

from app.data.volume_reconciliation import (
    plan_volume_revisions,
    apply_volume_revisions,
)

from app.data.replacement_evidence import quarantine_revision

from app.data.cache import load_bars, upsert_bars
from app.data.reconciliation import (
    COLUMNS,
    assess_overlap,
    ensure_schema,
    history_digest,
    hold_active_positions,
    quality_state,
    set_quality,
    validate_replacement,
)


class ConcurrentHistoryChange(RuntimeError):
    pass


@dataclass(frozen=True)
class Snapshot:
    symbol: str
    history: pd.DataFrame
    digest: str
    quality: str
    revision: int = 0
    binding_present: bool = False


@dataclass(frozen=True)
class ReconcileResult:
    symbol: str
    state: str
    reason: str
    bars_written: int = 0
    positions_held: int = 0
    requires_full_refresh: bool = False
    volume_rows_revised: int = 0


@contextmanager
def write_transaction(db_path: Path):
    conn = sqlite3.connect(
        db_path,
        timeout=30,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")

    try:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        yield conn
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def read_snapshot(
    db_path: Path,
    symbol: str,
) -> Snapshot:

    path = Path(db_path).resolve()

    conn = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )

    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        from app.data.history_binding import read_history_binding

        return Snapshot(
            symbol=symbol,
            history=load_bars(conn, symbol),
            digest=history_digest(conn, symbol),
            quality=quality_state(conn, symbol),

            revision=quarantine_revision(conn, symbol),
            binding_present=(
                read_history_binding(conn, symbol)
                is not None
            ),
        )
    finally:
        conn.close()


def require_unchanged(conn, snapshot):
    current = history_digest(conn, snapshot.symbol)

    if current != snapshot.digest:
        raise ConcurrentHistoryChange(snapshot.symbol)

    if quarantine_revision(conn, snapshot.symbol) != snapshot.revision:
        raise ConcurrentHistoryChange(
            f"{snapshot.symbol}: reconciliation revision changed"
        )

    if quality_state(conn, snapshot.symbol) != snapshot.quality:
        raise ConcurrentHistoryChange(
            f"{snapshot.symbol}: quality state changed"
        )


def reconcile_incremental(
    db_path: Path,
    snapshot: Snapshot,
    incoming: pd.DataFrame,
    *,
    transaction_guard=None,
    transaction_complete=None,
) -> ReconcileResult:

    symbol = snapshot.symbol

    assessment = assess_overlap(
        snapshot.history,
        incoming,
    )

    with write_transaction(db_path) as conn:
        if transaction_guard is not None:
            transaction_guard(conn)
        require_unchanged(conn, snapshot)

        if snapshot.quality == "quarantined":
            return ReconcileResult(
                symbol,
                "quarantined",
                "existing_quarantine",
                requires_full_refresh=True,
            )

        from app.data.history_binding import (
            read_history_binding,
            require_intact_history,
        )

        require_intact_history(conn, symbol)

        # Any reconciliation that publishes a successful
        # refresh receipt must fully validate an unbound
        # existing history. Check binding presence again
        # inside the write transaction to close the race
        # between provider retrieval and persistence.
        if (
            transaction_complete is not None
            and read_history_binding(conn, symbol) is None
            and not snapshot.history.empty
        ):
            if (
                incoming is None
                or incoming.empty
                or incoming.index[0] != snapshot.history.index[0]
            ):
                raise RuntimeError(
                    "unbound_history_requires_full_validation"
                )

            if assessment.accepted:
                provider_prefix = incoming.loc[
                    :snapshot.history.index[-1],
                    list(COLUMNS),
                ]

                try:
                    pd.testing.assert_frame_equal(
                        snapshot.history[list(COLUMNS)],
                        provider_prefix,
                        check_dtype=False,
                        check_exact=True,
                        check_freq=False,
                        check_names=False,
                    )
                except AssertionError:
                    assessment = replace(
                        assessment,
                        status="mismatch",
                        reason="unbound_history_provider_mismatch",
                        split_candidate=None,
                    )

        if assessment.status == "mismatch":
            set_quality(
                conn,
                symbol,
                "quarantined",
                assessment.reason,
                asdict(assessment),
            )

            held = hold_active_positions(
                conn,
                symbol,
                assessment.reason,
            )

            return ReconcileResult(
                symbol,
                "quarantined",
                assessment.reason,
                positions_held=held,
                requires_full_refresh=True,
            )

        if not assessment.accepted:
            set_quality(
                conn,
                symbol,
                "quarantined",
                assessment.reason,
                asdict(assessment),
            )

            return ReconcileResult(
                symbol,
                "quarantined",
                assessment.reason,
                requires_full_refresh=True,
            )

        # Preserve existing overlap prices. Only guarded
        # refreshes of bound histories may revise volume.
        volume_revisions = ()

        if (
            transaction_guard is not None
            and transaction_complete is not None
            and snapshot.binding_present
            and read_history_binding(conn, symbol) is not None
        ):
            volume_revisions = plan_volume_revisions(
                snapshot.history,
                incoming,
            )

        # Preserve existing overlap prices and timestamps.
        # Append genuinely new sessions as before.
        if snapshot.history.empty:
            new = incoming
        else:
            new = incoming.loc[
                incoming.index > snapshot.history.index[-1]
            ]

        written = upsert_bars(
            conn, symbol, new, adjusted=True
        )

        volume_rows_revised = apply_volume_revisions(
            conn,
            snapshot,
            incoming,
            volume_revisions,
        )

        # An overlap check cannot establish that all older
        # historical bars are already trustworthy.
        if snapshot.quality == "verified":
            state = "verified"
        else:
            state = "unknown"

        if transaction_complete is not None:
            transaction_complete(conn)

        return ReconcileResult(
            symbol,
            state,
            assessment.reason,
            bars_written=written,
            volume_rows_revised=volume_rows_revised,
        )


def apply_validated_replacement(
    db_path: Path,
    snapshot: Snapshot,
    replacement: pd.DataFrame,
    *,
    evidence: dict,
    validator,
    transaction_guard=None,
    transaction_complete=None,
) -> ReconcileResult:
    """Apply replacement only after an explicit evidence gate.

    The validator must return True. Structural validation
    alone is insufficient to clear quarantine.
    """

    if snapshot.quality != "quarantined":
        raise ValueError("replacement_requires_quarantine")

    if not isinstance(evidence, dict) or not evidence:
        raise ValueError("replacement_evidence_required")

    validate_replacement(
        snapshot.history,
        replacement,
    )

    if validator(
        snapshot.history.copy(deep=True),
        replacement.copy(deep=True),
        evidence,
    ) is not True:
        raise ValueError("replacement_evidence_rejected")

    symbol = snapshot.symbol

    with write_transaction(db_path) as conn:
        if transaction_guard is not None:
            transaction_guard(conn)

        require_unchanged(conn, snapshot)

        written = upsert_bars(
            conn,
            symbol,
            replacement,
            adjusted=True,
        )

        if written != len(replacement):
            raise RuntimeError("replacement_count_mismatch")

        stored = load_bars(conn, symbol)

        expected = replacement[
            ["open", "high", "low", "close", "volume"]
        ]

        pd.testing.assert_frame_equal(
            stored,
            expected,
            check_dtype=False,
            check_exact=True,
            check_freq=False,
            check_names=False,
        )

        set_quality(
            conn,
            symbol,
            "verified",
            "validated_full_history_replacement",
            evidence,
        )

        from app.data.history_binding import anchor_reviewed_replacement

        anchor_reviewed_replacement(conn, symbol)

        if transaction_complete is not None:
            transaction_complete(conn)

        return ReconcileResult(
            symbol,
            "verified",
            "validated_full_history_replacement",
            bars_written=written,
        )

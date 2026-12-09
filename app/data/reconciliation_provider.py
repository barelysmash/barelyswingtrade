"""Provider orchestration for adjustment-aware OHLCV ingestion."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd

from app.data.replacement_evidence import (
    seal_evidence,
    require_bound_evidence,
    quarantine_revision,
)

from app.data.reconciliation import (
    MIN_OVERLAP,
    assess_overlap,
    validate_replacement,
)

from app.data.reconciliation_service import (
    read_snapshot,
    reconcile_incremental,
    apply_validated_replacement,
    ConcurrentHistoryChange,
    ReconcileResult,
)


@dataclass
class RefreshOutcome:
    result: ReconcileResult
    replacement: pd.DataFrame | None = None
    evidence: dict | None = None


def refresh_start(snapshot, default_start: date) -> date:
    history = snapshot.history

    if history.empty:
        return default_start

    if snapshot.quality == "quarantined":
        return history.index[0].date()

    offset = min(MIN_OVERLAP, len(history))

    return history.index[-offset].date()


def fetch_and_reconcile(
    db_path,
    client,
    symbol: str,
    default_start: date,
    end: date,
    *,
    transaction_guard=None,
    transaction_complete=None,
) -> RefreshOutcome:

    snapshot = read_snapshot(db_path, symbol)

    start = refresh_start(snapshot, default_start)

    if (
        transaction_complete is not None
        and not snapshot.binding_present
        and not snapshot.history.empty
    ):
        start = snapshot.history.index[0].date()

    if not snapshot.history.empty:
        if end < snapshot.history.index[-1].date():
            raise ValueError("requested_end_precedes_cache")

    if start > end:
        raise ValueError("invalid_refresh_window")

    incoming = client.fetch_daily_bars(
        symbol, start, end
    )

    if incoming is None:
        incoming = pd.DataFrame()

    # Never accept a provider response containing bars
    # beyond the requested completed-session boundary.
    if not incoming.empty:
        if incoming.index.max().date() > end:
            raise ValueError("provider_returned_future_bars")

    assessment = assess_overlap(
        snapshot.history, incoming
    )

    result = reconcile_incremental(
        db_path, snapshot, incoming,
        transaction_guard=transaction_guard,
        transaction_complete=transaction_complete,
    )

    if not result.requires_full_refresh:
        return RefreshOutcome(result=result)

    current = read_snapshot(db_path, symbol)

    if current.digest != snapshot.digest:
        raise ConcurrentHistoryChange(symbol)

    if current.quality != "quarantined":
        raise ConcurrentHistoryChange(symbol)

    if current.history.empty:
        return RefreshOutcome(result=result)

    full_start = current.history.index[0].date()

    # Reuse full-history responses when already fetched.
    if start == full_start:
        replacement = incoming
    else:
        replacement = client.fetch_daily_bars(
            symbol, full_start, end
        )

    if replacement is None or replacement.empty:
        return RefreshOutcome(result=result)

    validate_replacement(
        current.history,
        replacement,
    )

    if replacement.index.max().date() > end:
        raise ValueError("replacement_future_bars")

    if not incoming.empty:
        missing = incoming.index.difference(
            replacement.index
        )

        if len(missing):
            raise ValueError(
                "replacement_missing_provider_dates"
            )

        pd.testing.assert_frame_equal(
            replacement.loc[incoming.index],
            incoming,
            check_dtype=False,
            check_exact=True,
            check_freq=False,
            check_names=False,
        )

    evidence = {
        "source": "alpaca",
        "feed": "iex",
        "adjustment": "all",
        "symbol": symbol,
        "original_digest": current.digest,
        "reason": (
            result.reason
            if result.reason == "unbound_history_provider_mismatch"
            else assessment.reason
        ),
        "price_ratio": assessment.price_ratio,
        "split_candidate": assessment.split_candidate,
        "start": full_start.isoformat(),
        "end": end.isoformat(),
        "replacement_bars": len(replacement),
    }

    evidence = seal_evidence(
        evidence, replacement, current.revision
    )

    return RefreshOutcome(
        result=result,
        replacement=replacement,
        evidence=evidence,
    )


def approve_replacement(
    db_path,
    symbol,
    outcome,
    evidence_validator,
):
    if outcome.replacement is None:
        raise ValueError("no_staged_replacement")

    if not outcome.evidence:
        raise ValueError("no_staged_evidence")

    if outcome.evidence.get("symbol") != symbol:
        raise ValueError("replacement_symbol_mismatch")

    snapshot = read_snapshot(db_path, symbol)

    if snapshot.digest != outcome.evidence["original_digest"]:
        raise ConcurrentHistoryChange(symbol)

    replacement = outcome.replacement.copy(deep=True)
    evidence = dict(outcome.evidence)

    require_bound_evidence(
        evidence,
        replacement,
        snapshot.revision,
    )

    def transaction_guard(conn):
        require_bound_evidence(
            evidence,
            replacement,
            quarantine_revision(conn, symbol),
        )

    return apply_validated_replacement(
        db_path,
        snapshot,
        replacement,
        evidence=evidence,
        validator=evidence_validator,
        transaction_guard=transaction_guard,
    )

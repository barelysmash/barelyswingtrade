"""Session-aware, fail-closed historical refresh entry point."""

from __future__ import annotations

from datetime import datetime

from app.data.reconciliation import validate_history
from app.data.history_binding import complete_validated_refresh
from app.data.reconciliation_provider import (
    fetch_and_reconcile,
)

from app.data.refresh_quality import (
    begin_refresh,
    finish_refresh,
    require_refresh_owner,
)

from app.data.session_integrity import (
    completed_session,
    validate_session_coverage,
)

from app.data.reconciliation_service import (
    read_snapshot,
)


class SessionCheckedProvider:
    """Validate provider responses before any cache mutation."""

    def __init__(self, client, snapshot, required_session):
        self.client = client
        self.snapshot = snapshot
        self.required_session = required_session

    def fetch_daily_bars(self, symbol, start, end):
        if symbol != self.snapshot.symbol:
            raise ValueError("provider_symbol_mismatch")

        if end != self.required_session:
            raise ValueError("unapproved_session_boundary")

        df = self.client.fetch_daily_bars(
            symbol, start, end
        )

        validate_history(df)

        validate_session_coverage(
            df,
            start,
            end,
            allow_initial_listing=(
                self.snapshot.history.empty
            ),
        )

        return df


def guarded_refresh(
    db_path,
    client,
    symbol,
    default_start,
    *,
    now: datetime,
):
    required = completed_session(now)

    attempt = begin_refresh(
        db_path, symbol, required
    )

    try:
        snapshot = read_snapshot(db_path, symbol)

        checked_client = SessionCheckedProvider(
            client, snapshot, required
        )

        def transaction_guard(conn):
            require_refresh_owner(
                conn, symbol, required, attempt
            )

        def transaction_complete(conn):
            complete_validated_refresh(
                conn, symbol, required, attempt
            )

        outcome = fetch_and_reconcile(
            db_path,
            checked_client,
            symbol,
            default_start,
            required,
            transaction_guard=transaction_guard,
            transaction_complete=transaction_complete,
        )

        # Quarantined histories remain unavailable.
        # Staging a replacement is not successful repair.
        if outcome.result.state == "quarantined":
            if outcome.replacement is not None:
                from app.data.reconciliation_store import stage_candidate

                stage_candidate(
                    db_path,
                    outcome,
                    transaction_guard=transaction_guard,
                )

            finish_refresh(
                db_path,
                symbol,
                required,
                attempt,
                success=False,
                reason=outcome.result.reason,
            )
            return outcome

        # The successful refresh and its digest receipt
        # were committed atomically with reconciliation.
        return outcome

    except Exception as exc:
        # Persist a bounded error classification rather
        # than provider exception text or credentials.
        try:
            finish_refresh(
                db_path,
                symbol,
                required,
                attempt,
                success=False,
                reason=type(exc).__name__,
            )
        except RuntimeError:
            # Never overwrite a newer refresh attempt.
            pass

        raise

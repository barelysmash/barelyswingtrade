"""Explicit receipt setup for synthetic portfolio test data.

This module is test-only. Production ingestion must use
guarded_refresh and its atomic reconciliation callback.
"""

from app.data.history_binding import complete_validated_refresh
from app.data.reconciliation_service import write_transaction


def finish_fixture_refresh(
    db_path,
    symbol,
    required_session,
    attempt_id,
    *,
    success,
    reason,
):
    if success is not True:
        raise ValueError("fixture_success_required")

    with write_transaction(db_path) as conn:
        complete_validated_refresh(
            conn,
            symbol,
            required_session,
            attempt_id,
        )

"""Atomic refresh receipt and rollback regression tests."""

import pytest

from app.data.database import connect
from app.data.reconciliation import history_digest
from app.data.reconciliation_service import read_snapshot
from app.data.replacement_evidence import quarantine_revision

from app.data.history_binding import (
    read_history_binding,
)

from app.data.refresh_quality import (
    begin_refresh,
    read_refresh_quality,
)

from tests.test_guarded_refresh import (
    db,
    bars,
    run,
    END,
)

from tests.test_reconciliation import rescale
from tests.test_reconciliation_provider import FakeProvider


def binding(db):
    with connect(db) as conn:
        return read_history_binding(conn, "TEST")


def test_legacy_database_has_no_binding(db):
    assert binding(db) is None


def test_success_binds_exact_persisted_history(db):
    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        receipt = read_history_binding(conn, "TEST")
        refresh = read_refresh_quality(conn, "TEST")

        assert receipt is not None
        assert receipt.symbol == "TEST"
        assert receipt.required_session == END.isoformat()
        assert receipt.attempt_id == refresh.attempt_id
        assert refresh.state == "fresh"

        assert receipt.history_digest == (
            history_digest(conn, "TEST")
        )

        assert receipt.reconciliation_revision == (
            quarantine_revision(conn, "TEST")
        )


def test_noop_refresh_updates_receipt_attempt(db):
    run(db, FakeProvider(bars()))
    first = binding(db)

    outcome = run(db, FakeProvider(bars()))
    second = binding(db)

    assert outcome.result.bars_written == 0
    assert second.attempt_id == first.attempt_id + 1
    assert second.history_digest == first.history_digest


def test_interrupted_attempt_does_not_rebind(db):
    run(db, FakeProvider(bars()))
    previous = binding(db)

    attempt = begin_refresh(db, "TEST", END)

    assert attempt == previous.attempt_id + 1
    assert binding(db) == previous

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "refreshing"


def test_failed_provider_preserves_previous_receipt(db):
    run(db, FakeProvider(bars()))
    previous = binding(db)

    class BrokenProvider:
        def fetch_daily_bars(self, *args):
            raise ConnectionError("synthetic outage")

    with pytest.raises(ConnectionError):
        run(db, BrokenProvider())

    assert binding(db) == previous

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "failed"


def test_quarantine_cannot_create_success_receipt(db):
    result = run(db, FakeProvider(rescale(bars(), 4)))

    assert result.result.state == "quarantined"
    assert binding(db) is None


def test_receipt_failure_rolls_back_history_and_freshness(
    db, monkeypatch
):
    import importlib

    module = importlib.import_module(
        "app.data.guarded_refresh"
    )

    original = module.complete_validated_refresh
    before = read_snapshot(db, "TEST")

    def fail_after_receipt(*args, **kwargs):
        original(*args, **kwargs)

        raise RuntimeError(
            "synthetic_receipt_commit_failure"
        )

    monkeypatch.setattr(
        module,
        "complete_validated_refresh",
        fail_after_receipt,
    )

    with pytest.raises(
        RuntimeError,
        match="synthetic_receipt_commit_failure",
    ):
        run(db, FakeProvider(bars()))

    assert read_snapshot(db, "TEST").digest == before.digest
    assert binding(db) is None

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "failed"

        assert conn.execute("""
            SELECT COUNT(*) FROM refresh_events
            WHERE symbol='TEST' AND state='fresh'
        """).fetchone()[0] == 0


def test_old_bar_mutation_invalidates_receipt_digest(db):
    run(db, FakeProvider(bars()))
    previous = binding(db)

    with connect(db) as conn:
        conn.execute("""
            UPDATE ohlcv
            SET volume=volume+1
            WHERE symbol='TEST'
              AND bar_date=(
                  SELECT MIN(bar_date)
                  FROM ohlcv
                  WHERE symbol='TEST'
              )
        """)

    assert binding(db) == previous

    assert read_snapshot(
        db, "TEST"
    ).digest != previous.history_digest


def test_superseded_attempt_cannot_publish_receipt(db):
    class SupersededProvider(FakeProvider):
        def fetch_daily_bars(self, *args):
            result = super().fetch_daily_bars(*args)
            begin_refresh(db, "TEST", END)
            return result

    with pytest.raises(RuntimeError, match="superseded"):
        run(db, SupersededProvider(bars()))

    assert binding(db) is None

    with connect(db) as conn:
        refresh = read_refresh_quality(conn, "TEST")
        assert refresh.attempt_id == 2
        assert refresh.state == "refreshing"


def safety(db):
    from app.data.decision_safety import evaluate_history

    with connect(db) as conn:
        return evaluate_history(conn, "TEST", END)


def mutate_old_volume(db):
    with connect(db) as conn:
        conn.execute("""
            UPDATE ohlcv
            SET volume=volume+1
            WHERE symbol='TEST'
              AND bar_date=(
                  SELECT MIN(bar_date)
                  FROM ohlcv WHERE symbol='TEST'
              )
        """)


def test_matching_receipt_authorizes_history(db):
    run(db, FakeProvider(bars()))
    assert safety(db).allowed


def test_older_mutation_blocks_decision(db):
    run(db, FakeProvider(bars()))
    mutate_old_volume(db)

    decision = safety(db)

    assert not decision.allowed
    assert "history_binding_digest_mismatch" in decision.reasons


def test_incremental_refresh_cannot_rebless_mutation(db):
    run(db, FakeProvider(bars()))

    original_receipt = binding(db)

    mutate_old_volume(db)
    altered = read_snapshot(db, "TEST")

    with pytest.raises(
        RuntimeError,
        match="history_binding_digest_mismatch",
    ):
        run(db, FakeProvider(bars()))

    assert binding(db) == original_receipt

    assert read_snapshot(
        db, "TEST"
    ).digest == altered.digest

    assert not safety(db).allowed

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "failed"


def test_revision_change_blocks_old_receipt(db):
    from app.data.reconciliation import set_quality

    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        set_quality(
            conn,
            "TEST",
            "verified",
            "synthetic_new_revision",
        )

    decision = safety(db)

    assert not decision.allowed
    assert "history_binding_revision_mismatch" in decision.reasons


def test_revision_change_cannot_rebind_incrementally(db):
    from app.data.reconciliation import set_quality

    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        set_quality(
            conn, "TEST", "verified",
            "synthetic_new_revision",
        )

    previous = binding(db)

    with pytest.raises(
        RuntimeError,
        match="history_binding_revision_mismatch",
    ):
        run(db, FakeProvider(bars()))

    assert binding(db) == previous


def test_attempt_mismatch_blocks_decision(db):
    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        conn.execute("""
            UPDATE refresh_quality
            SET attempt_id=attempt_id+1
            WHERE symbol='TEST'
        """)

    decision = safety(db)

    assert not decision.allowed
    assert "history_binding_attempt_mismatch" in decision.reasons


def test_missing_receipt_blocks_legacy_freshness(db):
    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        conn.execute("""
            DELETE FROM history_bindings
            WHERE symbol='TEST'
        """)

    decision = safety(db)

    assert not decision.allowed
    assert "history_binding_missing" in decision.reasons


def test_standalone_success_cannot_publish_freshness(db):
    from app.data.refresh_quality import finish_refresh

    run(db, FakeProvider(bars()))

    attempt = begin_refresh(db, "TEST", END)

    with pytest.raises(
        RuntimeError,
        match="atomic_validation_required",
    ):
        finish_refresh(
            db, "TEST", END, attempt,
            success=True,
            reason="unvalidated_success",
        )

    assert not safety(db).allowed


def test_refresh_current_requires_matching_digest(db):
    from app.data.refresh_quality import refresh_is_current

    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        assert refresh_is_current(conn, "TEST", END)

    mutate_old_volume(db)

    with connect(db) as conn:
        assert not refresh_is_current(conn, "TEST", END)


def test_approved_replacement_requires_new_refresh(db):
    from app.data.reconciliation_service import (
        apply_validated_replacement,
    )
    from app.data.reconciliation import set_quality

    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        set_quality(
            conn,
            "TEST",
            "quarantined",
            "synthetic_replacement_review",
        )

    replacement = rescale(bars(), 4)

    apply_validated_replacement(
        db,
        read_snapshot(db, "TEST"),
        replacement,
        evidence={"fixture": "synthetic_review"},
        validator=lambda *_: True,
    )

    reviewed = binding(db)

    assert reviewed.attempt_id == 0
    assert not safety(db).allowed

    run(db, FakeProvider(replacement))

    assert binding(db).attempt_id > 0
    assert safety(db).allowed


def test_reviewed_replacement_mutation_is_blocked(db):
    from app.data.reconciliation_service import (
        apply_validated_replacement,
    )
    from app.data.reconciliation import set_quality

    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        set_quality(
            conn, "TEST", "quarantined",
            "synthetic_review",
        )

    replacement = rescale(bars(), 4)

    apply_validated_replacement(
        db,
        read_snapshot(db, "TEST"),
        replacement,
        evidence={"fixture": "synthetic_review"},
        validator=lambda *_: True,
    )

    mutate_old_volume(db)

    with pytest.raises(
        RuntimeError,
        match="history_binding_digest_mismatch",
    ):
        run(db, FakeProvider(replacement))

    assert not safety(db).allowed


def delete_receipt(db):
    with connect(db) as conn:
        conn.execute("""
            DELETE FROM history_bindings
            WHERE symbol='TEST'
        """)


def test_legacy_cache_requires_complete_provider_history(db):
    from app.data.cache import upsert_bars

    with connect(db) as conn:
        upsert_bars(conn, "TEST", bars())

    assert binding(db) is None

    provider = FakeProvider(bars())

    outcome = run(db, provider)

    assert len(provider.calls) == 1
    assert provider.calls[0][1] == bars().index[0].date()
    assert outcome.result.bars_written == 0
    assert binding(db) is not None
    assert safety(db).allowed


def test_bound_history_uses_normal_incremental_overlap(db):
    run(db, FakeProvider(bars()))

    provider = FakeProvider(bars())

    run(db, provider)

    assert len(provider.calls) == 1
    assert provider.calls[0][1] == bars().index[-5].date()
    assert safety(db).allowed


def test_deleted_receipt_requires_complete_revalidation(db):
    run(db, FakeProvider(bars()))
    delete_receipt(db)

    assert not safety(db).allowed

    provider = FakeProvider(bars())

    run(db, provider)

    assert provider.calls[0][1] == bars().index[0].date()
    assert safety(db).allowed


def test_deleted_receipt_cannot_hide_older_volume_mutation(db):
    run(db, FakeProvider(bars()))

    delete_receipt(db)
    mutate_old_volume(db)

    before = read_snapshot(db, "TEST")

    outcome = run(db, FakeProvider(bars()))

    assert outcome.result.state == "quarantined"
    assert outcome.result.reason == (
        "unbound_history_provider_mismatch"
    )

    assert outcome.replacement is not None

    assert outcome.evidence["reason"] == (
        "unbound_history_provider_mismatch"
    )

    assert binding(db) is None

    assert read_snapshot(
        db, "TEST"
    ).digest == before.digest

    assert not safety(db).allowed


def test_unbound_price_revision_below_overlap_tolerance(db):
    from app.data.cache import upsert_bars

    modified = bars().copy()

    modified.iloc[0, :4] *= 1.001

    with connect(db) as conn:
        upsert_bars(conn, "TEST", modified)

    before = read_snapshot(db, "TEST")

    outcome = run(db, FakeProvider(bars()))

    assert outcome.result.state == "quarantined"

    assert outcome.result.reason == (
        "unbound_history_provider_mismatch"
    )

    assert read_snapshot(
        db, "TEST"
    ).digest == before.digest

    assert binding(db) is None
    assert not safety(db).allowed


def test_unbound_missing_historical_session_requires_review(db):
    run(db, FakeProvider(bars()))

    delete_receipt(db)

    missing_date = bars().index[1].date().isoformat()

    with connect(db) as conn:
        conn.execute("""
            DELETE FROM ohlcv
            WHERE symbol='TEST' AND bar_date=?
        """, (missing_date,))

    before = read_snapshot(db, "TEST")

    outcome = run(db, FakeProvider(bars()))

    assert outcome.result.state == "quarantined"
    assert outcome.replacement is not None
    assert len(outcome.replacement) == len(bars())

    assert read_snapshot(
        db, "TEST"
    ).digest == before.digest

    assert binding(db) is None


def test_receipt_deleted_during_incremental_fetch(db):
    run(db, FakeProvider(bars()))

    previous = read_snapshot(db, "TEST")

    class DeleteReceiptProvider(FakeProvider):
        def fetch_daily_bars(self, *args):
            response = super().fetch_daily_bars(*args)
            delete_receipt(db)
            return response

    with pytest.raises(
        RuntimeError,
        match="unbound_history_requires_full_validation",
    ):
        run(db, DeleteReceiptProvider(bars()))

    assert read_snapshot(
        db, "TEST"
    ).digest == previous.digest

    assert binding(db) is None
    assert not safety(db).allowed

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "failed"


def test_new_symbol_can_establish_initial_receipt(db):
    with connect(db) as conn:
        conn.execute("""
            DELETE FROM ohlcv WHERE symbol='TEST'
        """)

    assert binding(db) is None

    outcome = run(db, FakeProvider(bars()))

    assert outcome.result.bars_written == len(bars())
    assert binding(db) is not None
    assert safety(db).allowed


def test_unbound_mismatch_persists_review_candidate(db):
    from app.data.reconciliation_store import list_candidates

    run(db, FakeProvider(bars()))

    delete_receipt(db)
    mutate_old_volume(db)

    outcome = run(db, FakeProvider(bars()))

    assert outcome.result.state == "quarantined"

    pending = list_candidates(db, "pending")

    candidates = [
        row for row in pending
        if row["symbol"] == "TEST"
    ]

    assert len(candidates) == 1

    assert binding(db) is None
    assert not safety(db).allowed

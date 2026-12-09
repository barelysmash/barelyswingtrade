import pandas as pd
import pytest

from app.data.database import connect
from app.data.reconciliation import set_quality
from app.data.reconciliation_service import (
    read_snapshot,
)
from app.data.reconciliation_provider import (
    fetch_and_reconcile,
)
from app.data.reconciliation_store import (
    stage_candidate, load_candidate,
)

from tests.test_reconciliation_provider import (
    db, FakeProvider, START, END,
)
from tests.test_reconciliation import history, rescale


@pytest.fixture
def staged(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST", START, END,
    )

    candidate_id = stage_candidate(db, outcome)

    return outcome, candidate_id


def test_candidate_roundtrip(db, staged):
    outcome, candidate_id = staged

    result = load_candidate(db, candidate_id)

    assert result["status"] == "pending"
    assert result["currently_eligible"]
    assert result["evidence"] == outcome.evidence

    pd.testing.assert_frame_equal(
        result["replacement"],
        outcome.replacement,
        check_exact=True,
        check_dtype=False,
        check_freq=False,
        check_names=False,
    )


def test_candidate_staging_is_idempotent(db, staged):
    outcome, candidate_id = staged

    assert stage_candidate(db, outcome) == candidate_id

    with connect(db) as conn:
        count = conn.execute("""
            SELECT COUNT(*)
            FROM reconciliation_candidates
        """).fetchone()[0]

    assert count == 1


def test_staging_preserves_active_history(db, staged):
    outcome, candidate_id = staged

    snapshot = read_snapshot(db, "TEST")

    assert snapshot.quality == "quarantined"
    assert snapshot.digest == outcome.evidence["original_digest"]
    assert len(snapshot.history) == 10


def test_old_candidate_becomes_ineligible(db, staged):
    _, candidate_id = staged

    with connect(db) as conn:
        set_quality(
            conn, "TEST",
            "quarantined", "new_revision",
        )

    result = load_candidate(db, candidate_id)

    assert not result["currently_eligible"]


def test_tampered_payload_rejected(db, staged):
    import json

    _, candidate_id = staged

    with connect(db) as conn:
        row = conn.execute("""
            SELECT replacement_json
            FROM reconciliation_candidates
            WHERE candidate_id=?
        """, (candidate_id,)).fetchone()

        payload = json.loads(row[0])
        payload[0][-1] = float(123456).hex()

        conn.execute("""
            UPDATE reconciliation_candidates
            SET replacement_json=?
            WHERE candidate_id=?
        """, (json.dumps(payload), candidate_id))

    with pytest.raises(
        ValueError, match="replacement_digest_mismatch"
    ):
        load_candidate(db, candidate_id)


def test_persisted_approval(db, staged):
    from app.data.reconciliation_store import (
        approve_candidate,
    )
    from app.data.refresh_quality import read_refresh_quality

    _, cid = staged

    result = approve_candidate(
        db, cid,
        reviewer="synthetic_reviewer",
        reason="synthetic_verified_evidence",
        evidence_validator=lambda *a: True,
    )

    assert result.state == "verified"
    assert result.bars_written == 12

    candidate = load_candidate(db, cid)

    assert candidate["status"] == "approved"
    assert not candidate["currently_eligible"]

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "failed"


def test_rejection_preserves_quarantine(db, staged):
    from app.data.reconciliation_store import (
        reject_candidate, approve_candidate,
    )

    _, cid = staged
    before = read_snapshot(db, "TEST")

    reject_candidate(
        db, cid,
        reviewer="synthetic_reviewer",
        reason="insufficient_evidence",
    )

    assert load_candidate(db, cid)["status"] == "rejected"

    after = read_snapshot(db, "TEST")

    assert after.digest == before.digest
    assert after.quality == "quarantined"

    with pytest.raises(ValueError):
        approve_candidate(
            db, cid,
            reviewer="synthetic_reviewer",
            reason="replay",
            evidence_validator=lambda *a: True,
        )


def test_review_failure_rolls_back_replacement(db, staged):
    from app.data.reconciliation_store import (
        approve_candidate,
    )

    _, cid = staged
    before = read_snapshot(db, "TEST")

    with connect(db) as conn:
        conn.execute("""
            CREATE TRIGGER reject_approval
            BEFORE UPDATE ON reconciliation_candidates
            WHEN NEW.status='approved'
            BEGIN
                SELECT RAISE(ABORT, 'synthetic review failure');
            END
        """)

    with pytest.raises(
        Exception, match="synthetic review failure"
    ):
        approve_candidate(
            db, cid,
            reviewer="synthetic_reviewer",
            reason="rollback_test",
            evidence_validator=lambda *a: True,
        )

    after = read_snapshot(db, "TEST")

    assert before.digest == after.digest
    assert after.quality == "quarantined"
    assert load_candidate(db, cid)["status"] == "pending"


def test_review_requires_independent_validation(db, staged):
    from app.data.reconciliation_store import (
        approve_candidate,
    )

    _, cid = staged

    with pytest.raises(
        ValueError, match="replacement_evidence_rejected"
    ):
        approve_candidate(
            db, cid,
            reviewer="synthetic_reviewer",
            reason="unverified_evidence",
            evidence_validator=lambda *a: False,
        )

    assert load_candidate(db, cid)["status"] == "pending"
    assert read_snapshot(db, "TEST").quality == "quarantined"


def test_review_blocks_active_refresh(db, staged):
    from app.data.reconciliation_store import approve_candidate
    from app.data.refresh_quality import begin_refresh

    _, cid = staged
    begin_refresh(db, "TEST", END)

    before = read_snapshot(db, "TEST")

    with pytest.raises(
        ValueError, match="refresh_in_progress"
    ):
        approve_candidate(
            db, cid,
            reviewer="test_operator",
            reason="race_test",
            evidence_validator=lambda *a: True,
        )

    assert read_snapshot(db, "TEST").digest == before.digest
    assert load_candidate(db, cid)["status"] == "pending"


def test_persisted_approval_cannot_replay(db, staged):
    from app.data.reconciliation_store import approve_candidate

    _, cid = staged

    kwargs = dict(
        reviewer="test_operator",
        reason="synthetic_evidence",
        evidence_validator=lambda *a: True,
    )

    approve_candidate(db, cid, **kwargs)

    before = read_snapshot(db, "TEST")

    with pytest.raises(ValueError):
        approve_candidate(db, cid, **kwargs)

    assert read_snapshot(db, "TEST").digest == before.digest


def test_approval_preserves_position_basis_hold(db, staged):
    from app.portfolio import create_pending_position
    from app.data.reconciliation import position_basis_held
    from app.data.reconciliation_store import approve_candidate

    _, cid = staged

    pid = create_pending_position(
        db,
        signal_id=None,
        symbol="TEST",
        entry_zone_low=100,
        entry_zone_high=101,
        shares=10,
        stop_loss=95,
        target_1=110,
        signal_bar_date=END,
    )

    approve_candidate(
        db, cid,
        reviewer="test_operator",
        reason="synthetic_evidence",
        evidence_validator=lambda *a: True,
    )

    with connect(db) as conn:
        assert position_basis_held(conn, pid)


def test_operator_quarantine_inventory(db, staged):
    from app.scripts.reconciliation_review import (
        quarantine_inventory,
    )

    result = quarantine_inventory(db)

    assert len(result) == 1
    assert result[0]["symbol"] == "TEST"
    assert result[0]["state"] == "quarantined"


def test_operator_candidate_inventory(db, staged):
    from app.data.reconciliation_store import list_candidates

    _, cid = staged

    result = list_candidates(db, "pending")

    assert len(result) == 1
    assert result[0]["candidate_id"] == cid
    assert list_candidates(db, "approved") == []

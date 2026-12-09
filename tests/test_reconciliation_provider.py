"""Synthetic provider orchestration tests."""

from datetime import date

import pytest

from app.data.database import init_db, connect
from app.data.cache import upsert_bars

from app.data.reconciliation_service import (
    read_snapshot,
    ConcurrentHistoryChange,
)

from app.data.reconciliation_provider import (
    fetch_and_reconcile,
    approve_replacement,
)

from tests.test_reconciliation import history, rescale


class FakeProvider:
    def __init__(self, df):
        self.df = df
        self.calls = []

    def fetch_daily_bars(self, symbol, start, end):
        self.calls.append((symbol, start, end))

        return self.df.loc[
            start.isoformat():end.isoformat()
        ].copy()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "provider-test.db"
    init_db(path)

    with connect(path) as conn:
        upsert_bars(conn, "TEST", history(10))

    return path


START = date(2026, 1, 1)
END = history(12).index[-1].date()


def test_normal_overlap_refresh(db):
    provider = FakeProvider(history(12))

    outcome = fetch_and_reconcile(
        db, provider, "TEST", START, END
    )

    assert len(provider.calls) == 1
    assert outcome.result.bars_written == 2
    assert outcome.replacement is None

    assert provider.calls[0][1] == (
        history(10).index[-5].date()
    )


def test_split_stages_complete_history(db):
    provider = FakeProvider(
        rescale(history(12), 4)
    )

    outcome = fetch_and_reconcile(
        db, provider, "TEST", START, END
    )

    assert len(provider.calls) == 2
    assert outcome.result.state == "quarantined"
    assert len(outcome.replacement) == 12

    assert outcome.evidence["split_candidate"] == 4

    # Staging must not overwrite the old history.
    snapshot = read_snapshot(db, "TEST")
    assert len(snapshot.history) == 10
    assert snapshot.quality == "quarantined"


def test_explicit_replacement_approval(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST",
        START,
        END,
    )

    result = approve_replacement(
        db,
        "TEST",
        outcome,
        evidence_validator=lambda *args: True,
    )

    assert result.state == "verified"
    assert result.bars_written == 12


def test_rejected_evidence_preserves_quarantine(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST",
        START,
        END,
    )

    with pytest.raises(ValueError):
        approve_replacement(
            db,
            "TEST",
            outcome,
            evidence_validator=lambda *args: False,
        )

    assert read_snapshot(
        db, "TEST"
    ).quality == "quarantined"


def test_stale_replacement_cannot_apply(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST",
        START,
        END,
    )

    with connect(db) as conn:
        upsert_bars(conn, "TEST", history(11))

    with pytest.raises(ConcurrentHistoryChange):
        approve_replacement(
            db,
            "TEST",
            outcome,
            evidence_validator=lambda *args: True,
        )


def test_quarantine_reuses_full_history_request(db):
    provider = FakeProvider(
        rescale(history(12), 4)
    )

    fetch_and_reconcile(
        db, provider, "TEST", START, END
    )

    provider.calls.clear()

    outcome = fetch_and_reconcile(
        db, provider, "TEST", START, END
    )

    assert len(provider.calls) == 1
    assert len(outcome.replacement) == 12


def test_provider_failure_preserves_history(db):
    class FailedProvider:
        def fetch_daily_bars(self, *args):
            raise RuntimeError("provider unavailable")

    before = read_snapshot(db, "TEST")

    with pytest.raises(RuntimeError):
        fetch_and_reconcile(
            db,
            FailedProvider(),
            "TEST",
            START,
            END,
        )

    after = read_snapshot(db, "TEST")

    assert after.digest == before.digest


def test_incomplete_replacement_rejected(db):
    class IncompleteProvider(FakeProvider):
        def fetch_daily_bars(self, *args):
            result = super().fetch_daily_bars(*args)

            if len(self.calls) == 2:
                return result.iloc[1:]

            return result

    provider = IncompleteProvider(
        rescale(history(12), 4)
    )

    with pytest.raises(ValueError):
        fetch_and_reconcile(
            db, provider, "TEST", START, END
        )

    assert read_snapshot(
        db, "TEST"
    ).quality == "quarantined"


def test_wrong_symbol_approval_rejected(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST",
        START,
        END,
    )

    with pytest.raises(
        ValueError, match="symbol_mismatch"
    ):
        approve_replacement(
            db,
            "OTHER",
            outcome,
            evidence_validator=lambda *args: True,
        )


def test_modified_replacement_rejected(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST", START, END,
    )

    before = read_snapshot(db, "TEST")

    outcome.replacement.iloc[0, :4] *= 0.9

    with pytest.raises(
        ValueError, match="replacement_digest_mismatch"
    ):
        approve_replacement(
            db, "TEST", outcome,
            evidence_validator=lambda *args: True,
        )

    after = read_snapshot(db, "TEST")

    assert after.digest == before.digest
    assert after.quality == "quarantined"


def test_modified_evidence_rejected(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST", START, END,
    )

    outcome.evidence["split_candidate"] = 8

    with pytest.raises(
        ValueError, match="evidence_digest_mismatch"
    ):
        approve_replacement(
            db, "TEST", outcome,
            evidence_validator=lambda *args: True,
        )


def test_old_quarantine_revision_rejected(db):
    from app.data.reconciliation import set_quality

    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST", START, END,
    )

    with connect(db) as conn:
        set_quality(
            conn, "TEST", "quarantined",
            "new_review_event",
        )

    with pytest.raises(
        ValueError, match="quarantine_revision_mismatch"
    ):
        approve_replacement(
            db, "TEST", outcome,
            evidence_validator=lambda *args: True,
        )


def test_revision_change_during_validation_rejected(db):
    from app.data.reconciliation import set_quality

    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST", START, END,
    )

    before = read_snapshot(db, "TEST")

    def validator(*args):
        with connect(db) as conn:
            set_quality(
                conn, "TEST", "quarantined",
                "concurrent_review_event",
            )
        return True

    with pytest.raises(
        ValueError, match="quarantine_revision_mismatch"
    ):
        approve_replacement(
            db, "TEST", outcome,
            evidence_validator=validator,
        )

    after = read_snapshot(db, "TEST")

    assert after.digest == before.digest
    assert after.quality == "quarantined"


def test_replacement_digest_is_deterministic(db):
    from app.data.replacement_evidence import replacement_digest

    df = history(12)

    assert replacement_digest(df) == replacement_digest(
        df.copy(deep=True)
    )

    modified = df.copy()
    modified.iloc[0, 4] += 1

    assert replacement_digest(df) != replacement_digest(
        modified
    )


def test_replacement_approval_cannot_be_replayed(db):
    outcome = fetch_and_reconcile(
        db,
        FakeProvider(rescale(history(12), 4)),
        "TEST", START, END,
    )

    approve_replacement(
        db, "TEST", outcome,
        evidence_validator=lambda *args: True,
    )

    with pytest.raises(ConcurrentHistoryChange):
        approve_replacement(
            db, "TEST", outcome,
            evidence_validator=lambda *args: True,
        )

import hashlib
import sqlite3

from contextlib import closing
from datetime import date, datetime, timezone

import pytest

from app.data.corporate_action_dispatch import (
    DispatchError,
    read_jobs,
    sync_dispatch,
)
from app.data.corporate_action_store import (
    connect_registry,
)
from app.data.corporate_actions import (
    canonical_json,
    normalize_record,
)


SESSION = date(2026, 12, 8)

SCOPE = ("SPY", "UNH", "NVDA")


@pytest.fixture
def paths(tmp_path):

    return (
        tmp_path / "actions.db",
        tmp_path / "dispatch.db",
    )


def append_event(
    path,
    *,
    event_id="event-1",
    symbol="SPY",
    ex_date="2026-12-07",
    category="cash_dividends",
    revision=1,
    source="synthetic",
    related=None,
):

    record = {
        "id": event_id,
        "symbol": symbol,
        "process_date": "2026-12-08",
        "rate": float(revision),
    }

    if ex_date is not None:
        record["ex_date"] = ex_date

    if related is not None:
        record["new_symbol"] = related

    event = normalize_record(
        category, record
    ).as_dict()

    run_id = f"{event_id}-{revision}"

    now = datetime.now(timezone.utc).isoformat()

    # Direct fixture insertion isolates dispatch tests
    # from the already-tested retrieval implementation.
    conn = connect_registry(path)

    try:

        conn.execute("""
            INSERT INTO action_runs VALUES (
                ?,?,?,?,?,?
            )
        """, (
            run_id, now, now, source,
            "synthetic-fingerprint", "{}",
        ))

        conn.execute("""
            INSERT INTO action_revisions VALUES (
                ?,?,?,?,?
            )
        """, (
            event["identity"],
            revision,
            event["payload_sha256"],
            canonical_json(event),
            run_id,
        ))

        conn.execute("""
            INSERT INTO action_observations VALUES (
                ?,?,?
            )
        """, (
            run_id,
            event["identity"],
            revision,
        ))

        conn.commit()

    finally:
        conn.close()

    return event


def sync(paths, **overrides):

    options = {
        "symbols": SCOPE,
        "required_session": SESSION,
        "source": "synthetic",
    }

    options.update(overrides)

    return sync_dispatch(*paths, **options)


def test_effective_event_ready(paths):

    append_event(paths[0])

    result = sync(paths)

    assert result["eligibility_counts"] == {"ready": 1}
    assert result["dispatchable_jobs"] == 1

    assert result["replacement_authorized"] is False
    assert result["position_adjustment_authorized"] is False
    assert result["trading_authorized"] is False


def test_future_event_deferred(paths):

    append_event(
        paths[0],
        ex_date="2026-12-10",
    )

    result = sync(paths)

    assert result["eligibility_counts"] == {
        "deferred": 1
    }

    assert result["dispatchable_jobs"] == 0


def test_future_event_becomes_ready(paths):

    append_event(
        paths[0],
        ex_date="2026-12-10",
    )

    sync(paths)

    result = sync(
        paths,
        required_session=date(2026, 12, 10),
    )

    assert result["jobs"] == 1
    assert result["dispatchable_jobs"] == 1


def test_same_revision_is_deduplicated(paths):

    append_event(paths[0])

    first = sync(paths)
    second = sync(paths)

    assert first == second
    assert len(read_jobs(paths[1])) == 1


def test_completed_execution_preserved(paths):

    append_event(paths[0])
    sync(paths)

    with closing(sqlite3.connect(paths[1])) as conn:

        conn.execute("""
            UPDATE dispatch_jobs
            SET execution_state='completed',
                attempts=1
        """)

        conn.commit()

    result = sync(paths)

    assert result["dispatchable_jobs"] == 0
    assert result["results"][0]["attempts"] == 1

    assert (
        result["results"][0]["execution_state"]
        == "completed"
    )


def test_retry_execution_preserved(paths):

    append_event(paths[0])
    sync(paths)

    with closing(sqlite3.connect(paths[1])) as conn:

        conn.execute("""
            UPDATE dispatch_jobs
            SET execution_state='retry',
                attempts=2
        """)

        conn.commit()

    result = sync(paths)

    assert result["dispatchable_jobs"] == 1
    assert result["results"][0]["attempts"] == 2


def test_revision_supersedes_old_job(paths):

    append_event(paths[0])
    sync(paths)

    append_event(paths[0], revision=2)

    result = sync(paths)

    assert result["jobs"] == 2

    old, new = result["results"]

    assert old["eligibility"] == "superseded"
    assert old["superseded_by"] == 2

    assert new["revision"] == 2
    assert new["eligibility"] == "ready"
    assert new["attempts"] == 0


def test_future_revision_supersedes_ready_job(paths):

    append_event(paths[0])
    sync(paths)

    append_event(
        paths[0],
        revision=2,
        ex_date="2026-12-15",
    )

    result = sync(paths)

    assert result["eligibility_counts"] == {
        "superseded": 1,
        "deferred": 1,
    }

    assert result["dispatchable_jobs"] == 0


def test_multiple_security_legs(paths):

    append_event(
        paths[0],
        related="UNH",
    )

    result = sync(paths)

    assert {
        row["symbol"] for row in result["results"]
    } == {"SPY", "UNH"}

    assert result["dispatchable_jobs"] == 2


def test_removed_security_leg_requires_review(paths):

    append_event(
        paths[0],
        related="UNH",
    )

    # Dispatcher has not seen revision 1.
    append_event(
        paths[0],
        revision=2,
    )

    result = sync(paths)

    rows = {
        row["symbol"]: row
        for row in result["results"]
    }

    assert rows["SPY"]["eligibility"] == "ready"

    assert (
        rows["UNH"]["eligibility_reason"]
        == "removed_from_current_revision"
    )


def test_unknown_event_requires_review(paths):

    append_event(
        paths[0],
        category="unknown_event_category",
    )

    result = sync(paths)

    assert result["dispatchable_jobs"] == 0

    assert (
        result["results"][0]["eligibility_reason"]
        == "unsupported_event_type"
    )


def test_unknown_economic_date_requires_review(paths):

    append_event(
        paths[0],
        category="name_changes",
        ex_date=None,
    )

    result = sync(paths)

    assert (
        result["results"][0]["eligibility_reason"]
        == "economic_date_unknown"
    )


def test_outside_scope_requires_review(paths):

    append_event(paths[0], symbol="OUTSIDE")

    result = sync(paths)

    assert (
        result["results"][0]["eligibility_reason"]
        == "symbol_outside_audit_scope"
    )


def test_scope_expansion_enables_audit(paths):

    append_event(paths[0], symbol="OUTSIDE")

    sync(paths)

    result = sync(
        paths,
        symbols=(*SCOPE, "OUTSIDE"),
    )

    assert result["dispatchable_jobs"] == 1


def test_mixed_sources_rejected(paths):

    append_event(paths[0])

    append_event(
        paths[0],
        event_id="event-2",
        source="provider",
    )

    with pytest.raises(
        DispatchError,
        match="mixed_registry_sources",
    ):
        sync(paths)

    assert not paths[1].exists()


def test_production_mode_rejects_synthetic(paths):

    append_event(paths[0])

    with pytest.raises(
        DispatchError,
        match="mixed_registry_sources",
    ):
        sync(paths, source="provider")

    assert not paths[1].exists()


def test_session_regression_rejected(paths):

    append_event(paths[0])
    sync(paths)

    before = read_jobs(paths[1])

    with pytest.raises(
        DispatchError,
        match="dispatch_session_regressed",
    ):
        sync(
            paths,
            required_session=date(2026, 12, 7),
        )

    assert read_jobs(paths[1]) == before


def test_registry_revision_regression_rejected(paths):

    append_event(paths[0])
    append_event(paths[0], revision=2)

    sync(paths)

    before = read_jobs(paths[1])

    with closing(sqlite3.connect(paths[0])) as conn:

        conn.execute(
            "DELETE FROM action_observations "
            "WHERE revision=2"
        )

        conn.execute(
            "DELETE FROM action_revisions "
            "WHERE revision=2"
        )

        conn.commit()

    with pytest.raises(
        DispatchError,
        match="registry_revision_regressed",
    ):
        sync(paths)

    assert read_jobs(paths[1]) == before


def test_registry_path_collision_rejected(paths):

    append_event(paths[0])

    with pytest.raises(
        DispatchError,
        match="registry_dispatch_path_collision",
    ):
        sync((paths[0], paths[0]))


def test_foreign_database_preserved(paths):

    append_event(paths[0])

    with closing(sqlite3.connect(paths[1])) as conn:

        conn.execute(
            "CREATE TABLE unrelated(value TEXT)"
        )

        conn.commit()

    before = paths[1].read_bytes()

    with pytest.raises(
        DispatchError,
        match="not_dispatch_database",
    ):
        sync(paths)

    assert paths[1].read_bytes() == before


def test_registry_read_is_nonmutating(paths):

    append_event(paths[0])

    before = hashlib.sha256(
        paths[0].read_bytes()
    ).hexdigest()

    sync(paths)

    after = hashlib.sha256(
        paths[0].read_bytes()
    ).hexdigest()

    assert before == after


def test_invalid_event_evidence_rejected(paths):

    append_event(paths[0])

    with closing(sqlite3.connect(paths[0])) as conn:

        conn.execute("""
            UPDATE action_revisions
            SET payload_sha256='invalid'
        """)

        conn.commit()

    with pytest.raises(
        DispatchError,
        match="invalid_registry_event_evidence",
    ):
        sync(paths)

    assert not paths[1].exists()

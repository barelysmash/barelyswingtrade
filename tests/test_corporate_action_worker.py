import hashlib
import json
import sqlite3
import uuid

from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from app.data.corporate_action_dispatch import (
    APPLICATION_ID,
    DispatchError,
    SCHEMA,
    read_jobs,
    sync_dispatch,
)

from app.data.corporate_action_worker import (
    claim_next,
    read_attempts,
    run_worker,
    worker_lock,
)

from tests.test_corporate_action_dispatch import append_event


NOW = datetime(
    2026, 12, 9, 18, 0, tzinfo=timezone.utc
)


@pytest.fixture
def workspace(tmp_path):

    registry = tmp_path / "actions.db"
    dispatch = tmp_path / "dispatch.db"
    database = tmp_path / "history.db"
    reports = tmp_path / "reports"

    append_event(registry)

    with closing(sqlite3.connect(database)) as conn:

        conn.execute(
            "CREATE TABLE protected(value TEXT)"
        )

        conn.execute(
            "INSERT INTO protected VALUES ('unchanged')"
        )

        conn.commit()

    return registry, dispatch, database, reports


def fake_audit(
    db,
    reports,
    *,
    scope,
    requested,
    now,
    prune,
    code=0,
):

    assert scope == "explicit"
    assert len(requested) == 1
    assert prune is False

    report = {
        "exit_code": code,
        "required_session": "2026-12-08",
        "database_writes_performed": False,
        "replacement_authorized": False,
        "results": [{
            "symbol": requested[0],
            "status": {
                0: "match",
                2: "different",
                3: "provider_unavailable",
            }[code],
            "cache_session_current": code != 3,
        }],
    }

    destination = (
        reports / f"audit-{uuid.uuid4().hex}.json"
    )

    destination.write_text(
        json.dumps(report),
        encoding="utf-8",
    )

    return destination, report, code


def worker(workspace, **overrides):

    options = {
        "symbols": ("SPY", "UNH", "VIXY"),
        "source": "synthetic",
        "now": NOW,
        "audit_runner": fake_audit,
    }

    options.update(overrides)

    return run_worker(*workspace, **options)


def test_clean_audit_completed(workspace):

    result = worker(workspace)

    assert result["attempts_executed"] == 1
    assert result["results"][0]["outcome"] == "clean"

    assert (
        read_jobs(workspace[1])[0]["execution_state"]
        == "completed"
    )


def test_completed_job_not_repeated(workspace):

    worker(workspace)

    result = worker(workspace)

    assert result["attempts_executed"] == 0
    assert len(read_attempts(workspace[1])) == 1


def test_difference_completed_for_review(workspace):

    def different(*args, **kwargs):

        return fake_audit(
            *args, **kwargs, code=2
        )

    result = worker(
        workspace,
        audit_runner=different,
    )

    assert (
        result["results"][0]["outcome"]
        == "different"
    )

    assert (
        read_jobs(workspace[1])[0]["execution_state"]
        == "completed"
    )

    assert worker(workspace)["attempts_executed"] == 0


def test_inconclusive_audit_retries_after_cooldown(
    workspace,
):

    def inconclusive(*args, **kwargs):

        return fake_audit(
            *args, **kwargs, code=3
        )

    first = worker(
        workspace,
        audit_runner=inconclusive,
    )

    assert (
        first["results"][0]["outcome"]
        == "inconclusive"
    )

    early = worker(
        workspace,
        now=NOW + timedelta(minutes=59),
    )

    assert early["attempts_executed"] == 0

    later = worker(
        workspace,
        now=NOW + timedelta(hours=1),
    )

    assert later["results"][0]["attempt"] == 2

    assert [
        row["outcome"]
        for row in read_attempts(workspace[1])
    ] == ["inconclusive", "clean"]


def test_exception_remains_retryable(workspace):

    def broken(*args, **kwargs):

        raise ConnectionError("sensitive raw exception")

    result = worker(
        workspace,
        audit_runner=broken,
    )

    assert result["results"][0]["outcome"] == "error"

    attempt = read_attempts(workspace[1])[0]

    assert attempt["error_type"] == "ConnectionError"

    assert "sensitive" not in json.dumps(attempt)


def test_recover_interrupted_attempt(workspace):

    registry, dispatch, _, _ = workspace

    required = NOW.date() - timedelta(days=1)

    sync_dispatch(
        registry,
        dispatch,
        symbols=("SPY",),
        required_session=required,
        source="synthetic",
    )

    job = claim_next(
        dispatch,
        required.isoformat(),
        NOW,
    )

    assert job["attempt"] == 1

    recovered = worker(workspace)

    assert recovered[
        "interrupted_attempts_recovered"
    ] == 1

    assert recovered["attempts_executed"] == 0

    assert (
        read_attempts(dispatch)[0]["outcome"]
        == "interrupted"
    )

    later = worker(
        workspace,
        now=NOW + timedelta(hours=1),
    )

    assert later["results"][0]["attempt"] == 2


def test_budget_and_benchmark_priority(workspace):

    append_event(
        workspace[0],
        event_id="another",
        symbol="UNH",
    )

    result = worker(
        workspace,
        max_jobs=1,
    )

    assert result["attempts_executed"] == 1
    assert result["results"][0]["symbol"] == "SPY"

    result = worker(
        workspace,
        max_jobs=1,
    )

    assert result["results"][0]["symbol"] == "UNH"


def test_invalid_budget_rejected(workspace):

    with pytest.raises(
        DispatchError,
        match="invalid_worker_budget",
    ):

        worker(workspace, max_jobs=6)


def test_fixture_cannot_use_real_provider(workspace):

    with pytest.raises(
        DispatchError,
        match="fixture_worker_requires_injected_audit",
    ):

        worker(workspace, audit_runner=None)


def test_worker_lock_excludes_concurrent_worker(workspace):

    with worker_lock(workspace[1]):

        with pytest.raises(
            DispatchError,
            match="dispatch_worker_already_running",
        ):

            worker(workspace)


def test_event_revision_during_audit(workspace):

    def revise(*args, **kwargs):

        result = fake_audit(*args, **kwargs)

        append_event(
            workspace[0],
            revision=2,
        )

        return result

    result = worker(
        workspace,
        max_jobs=1,
        audit_runner=revise,
    )

    assert result["results"][0]["outcome"] == "stale"

    assert result["results"][0]["report_sha256"]

    current = worker(workspace)

    assert current["results"][0]["revision"] == 2

    assert (
        read_jobs(workspace[1])[0]["eligibility"]
        == "superseded"
    )


def test_report_symbol_mismatch_rejected(workspace):

    def wrong_symbol(*args, **kwargs):

        kwargs["requested"] = ("UNH",)

        return fake_audit(*args, **kwargs)

    result = worker(
        workspace,
        audit_runner=wrong_symbol,
    )

    assert result["results"][0]["outcome"] == "error"


def test_report_tampering_rejected(workspace):

    def tampered(*args, **kwargs):

        destination, report, code = fake_audit(
            *args, **kwargs
        )

        destination.write_text(
            "{}",
            encoding="utf-8",
        )

        return destination, report, code

    result = worker(
        workspace,
        audit_runner=tampered,
    )

    assert result["results"][0]["outcome"] == "error"


def test_report_hash_retained(workspace):

    worker(workspace)

    from pathlib import Path

    row = read_attempts(workspace[1])[0]

    actual = hashlib.sha256(
        Path(row["report_path"]).read_bytes()
    ).hexdigest()

    assert actual == row["report_sha256"]


def test_database_and_registry_unchanged(workspace):

    registry, _, database, _ = workspace

    before = (
        registry.read_bytes(),
        database.read_bytes(),
    )

    result = worker(workspace)

    assert before == (
        registry.read_bytes(),
        database.read_bytes(),
    )

    assert result["replacement_authorized"] is False

    assert (
        result["position_adjustment_authorized"]
        is False
    )

    assert result["trading_authorized"] is False


def test_worker_provenance_cannot_change(workspace):

    worker(workspace)

    changed = (
        *workspace[:3],
        workspace[3].with_name("other-reports"),
    )

    with pytest.raises(
        DispatchError,
        match="worker_provenance_changed",
    ):

        worker(changed)


def test_v1_queue_migration_preserves_jobs(workspace):

    registry, dispatch, _, _ = workspace

    with closing(sqlite3.connect(dispatch)) as conn:

        conn.execute(
            f"PRAGMA application_id={APPLICATION_ID}"
        )

        conn.execute("PRAGMA user_version=1")

        for statement in SCHEMA[:-1]:

            conn.execute(statement)

        conn.execute("""
            INSERT INTO dispatch_jobs (
                identity, revision, symbol,
                event_type, economic_date,
                payload_sha256, eligibility,
                eligibility_reason, planned_session,
                execution_state, attempts
            )
            VALUES (
                'old-event', 1, 'UNH',
                'cash_dividend', '2026-12-07',
                'old-digest', 'superseded',
                'newer_event_revision', '2026-12-08',
                'completed', 1
            )
        """)

        conn.commit()

    worker(workspace)

    with closing(sqlite3.connect(dispatch)) as conn:

        assert conn.execute(
            "PRAGMA user_version"
        ).fetchone()[0] == 2

        assert conn.execute("""
            SELECT execution_state, attempts
            FROM dispatch_jobs
            WHERE identity='old-event'
        """).fetchone() == ("completed", 1)

        assert not conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()


def test_deferred_events_not_executed(workspace):

    append_event(
        workspace[0],
        event_id="future",
        symbol="UNH",
        ex_date="2026-12-15",
    )

    result = worker(workspace)

    assert result["attempts_executed"] == 1
    assert result["results"][0]["symbol"] == "SPY"


def test_same_symbol_events_share_one_audit(workspace):

    append_event(
        workspace[0],
        event_id="second",
        symbol="SPY",
    )

    calls = []

    def runner(*args, **kwargs):

        calls.append(kwargs["requested"])

        return fake_audit(*args, **kwargs)

    result = worker(
        workspace,
        audit_runner=runner,
    )

    assert calls == [("SPY",)]

    assert result["attempts_executed"] == 2
    assert result["audit_requests_executed"] == 1
    assert result["audit_requests_saved"] == 1

    attempts = read_attempts(workspace[1])

    assert len(attempts) == 2

    assert len({a["identity"] for a in attempts}) == 2

    assert len({
        a["report_sha256"] for a in attempts
    }) == 1

    assert all(
        a["outcome"] == "clean" for a in attempts
    )

    assert worker(workspace)["audit_requests_executed"] == 0


def test_group_preserves_event_attempt_budget(workspace):

    for number in range(5):

        append_event(
            workspace[0],
            event_id=f"additional-{number}",
            symbol="SPY",
        )

    first = worker(workspace, max_jobs=5)

    assert first["attempts_executed"] == 5
    assert first["audit_requests_executed"] == 1
    assert first["audit_requests_saved"] == 4

    second = worker(workspace, max_jobs=5)

    assert second["attempts_executed"] == 1
    assert second["audit_requests_executed"] == 1

    assert len(read_attempts(workspace[1])) == 6


def test_group_excludes_future_events(workspace):

    append_event(
        workspace[0],
        event_id="future",
        symbol="SPY",
        ex_date="2026-12-10",
    )

    result = worker(workspace)

    assert result["attempts_executed"] == 1
    assert result["audit_requests_executed"] == 1

    jobs = read_jobs(workspace[1])

    assert sum(
        job["eligibility"] == "deferred"
        for job in jobs
    ) == 1


def test_group_never_shares_across_symbols(workspace):

    append_event(
        workspace[0],
        event_id="second",
        symbol="SPY",
    )

    append_event(
        workspace[0],
        event_id="ordinary",
        symbol="UNH",
    )

    calls = []

    def runner(*args, **kwargs):

        calls.append(kwargs["requested"])

        return fake_audit(*args, **kwargs)

    result = worker(
        workspace,
        audit_runner=runner,
    )

    assert calls == [("SPY",), ("UNH",)]

    assert result["attempts_executed"] == 3
    assert result["audit_requests_executed"] == 2

    attempts = read_attempts(workspace[1])

    by_symbol = {}

    for attempt in attempts:

        by_symbol.setdefault(
            attempt["symbol"], set()
        ).add(attempt["report_sha256"])

    assert len(by_symbol["SPY"]) == 1
    assert len(by_symbol["UNH"]) == 1

    assert by_symbol["SPY"].isdisjoint(
        by_symbol["UNH"]
    )


def test_revision_change_invalidates_group(workspace):

    append_event(
        workspace[0],
        event_id="second",
        symbol="SPY",
    )

    def runner(*args, **kwargs):

        result = fake_audit(*args, **kwargs)

        append_event(
            workspace[0],
            event_id="second",
            symbol="SPY",
            revision=2,
        )

        return result

    result = worker(
        workspace,
        audit_runner=runner,
        max_jobs=2,
    )

    assert result["audit_requests_executed"] == 1
    assert result["attempts_executed"] == 2

    assert {
        row["outcome"]
        for row in result["results"]
    } == {"stale"}

    assert not any(
        job["execution_state"] == "completed"
        for job in read_jobs(workspace[1])
    )


def test_group_failure_retains_retry_cooldown(workspace):

    append_event(
        workspace[0],
        event_id="second",
        symbol="SPY",
    )

    def runner(*args, **kwargs):

        raise ConnectionError("fixture failure")

    result = worker(
        workspace,
        audit_runner=runner,
    )

    assert result["attempts_executed"] == 2
    assert result["audit_requests_executed"] == 1

    assert {
        row["outcome"]
        for row in result["results"]
    } == {"error"}

    assert worker(
        workspace,
        now=NOW + timedelta(minutes=59),
    )["attempts_executed"] == 0

    later = worker(
        workspace,
        now=NOW + timedelta(hours=1),
    )

    assert later["attempts_executed"] == 2
    assert later["audit_requests_executed"] == 1

    assert all(
        row["attempt"] == 2
        for row in later["results"]
    )


def test_group_completion_failure_rolls_back_all(
    workspace,
    monkeypatch,
):

    from app.data import corporate_action_worker as module

    append_event(
        workspace[0],
        event_id="second",
        symbol="SPY",
    )

    original = module._finish_attempt
    calls = []

    def broken(*args, **kwargs):

        calls.append(1)

        result = original(*args, **kwargs)

        if len(calls) == 2:

            raise RuntimeError(
                "injected group completion failure"
            )

        return result

    monkeypatch.setattr(
        module,
        "_finish_attempt",
        broken,
    )

    with pytest.raises(
        RuntimeError,
        match="injected group completion failure",
    ):

        worker(workspace)

    attempts = read_attempts(workspace[1])

    assert len(attempts) == 2

    # Both attempts were claimed before provider access,
    # but neither completion survived the failed transaction.

    assert {
        row["outcome"] for row in attempts
    } == {"running"}

    monkeypatch.setattr(
        module,
        "_finish_attempt",
        original,
    )

    recovered = worker(workspace)

    assert recovered[
        "interrupted_attempts_recovered"
    ] == 2

    assert recovered["audit_requests_executed"] == 0

    assert {
        row["outcome"]
        for row in read_attempts(workspace[1])
    } == {"interrupted"}

    later = worker(
        workspace,
        now=NOW + timedelta(hours=1),
    )

    assert later["attempts_executed"] == 2
    assert later["audit_requests_executed"] == 1

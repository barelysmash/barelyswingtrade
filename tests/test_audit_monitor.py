import json

from datetime import datetime, timedelta, timezone

import pytest

from app.scripts.audit_monitor import (
    JOBS,
    classify,
    read_status,
    record_outcome,
)


NOW = datetime(
    2026, 12, 12, 12, 0,
    tzinfo=timezone.utc,
)


def environment(status="0", result="success", code="exited"):

    return {
        "SERVICE_RESULT": result,
        "EXIT_CODE": code,
        "EXIT_STATUS": status,
        "INVOCATION_ID": "synthetic-test",
    }


@pytest.mark.parametrize(
    "job,result,code,status,expected",
    [
        (
            "corporate-discovery", "success",
            "exited", "0", "clean",
        ),
        (
            "corporate-worker", "success",
            "exited", "2", "review_required",
        ),
        (
            "history-critical", "success",
            "exited", "3", "incomplete",
        ),
        (
            "history-all", "exit-code",
            "exited", "75", "lock_blocked",
        ),
        (
            "corporate-discovery", "success",
            "exited", "2", "failed",
        ),
        (
            "corporate-worker", "exit-code",
            "exited", "4", "failed",
        ),
        (
            "corporate-worker", "timeout",
            "killed", "TERM", "failed",
        ),
        (
            "corporate-worker", "unknown",
            "unknown", "unknown", "failed",
        ),
    ],
)
def test_classify(job, result, code, status, expected):

    assert classify(
        job, result, code, status
    ) == expected


def record_all(path, status="0"):

    for job in JOBS:

        record_outcome(
            path,
            job,
            environment=environment(status),
            now=NOW,
        )


def test_missing_monitor_state(tmp_path):

    report, code = read_status(
        tmp_path, now=NOW
    )

    assert code == 3

    assert all(
        row["status"] == "missing"
        for row in report["results"]
    )


def test_complete_clean_status(tmp_path):

    record_all(tmp_path)

    report, code = read_status(
        tmp_path, now=NOW
    )

    assert code == 0

    assert len(report["results"]) == 4

    assert all(
        row["status"] == "clean"
        for row in report["results"]
    )


def test_review_is_not_clean(tmp_path):

    record_all(tmp_path)

    record_outcome(
        tmp_path,
        "corporate-worker",
        environment=environment("2"),
        now=NOW,
    )

    _, code = read_status(
        tmp_path, now=NOW
    )

    assert code == 2


def test_incomplete_has_priority_over_review(tmp_path):

    record_all(tmp_path)

    for job, status in (
        ("corporate-worker", "2"),
        ("history-critical", "3"),
    ):

        record_outcome(
            tmp_path,
            job,
            environment=environment(status),
            now=NOW,
        )

    _, code = read_status(
        tmp_path, now=NOW
    )

    assert code == 3


def test_failure_has_priority(tmp_path):

    record_all(tmp_path)

    record_outcome(
        tmp_path,
        "history-all",
        environment=environment(
            "4", "exit-code"
        ),
        now=NOW,
    )

    _, code = read_status(
        tmp_path, now=NOW
    )

    assert code == 4


def test_expired_records(tmp_path):

    record_all(tmp_path)

    report, code = read_status(
        tmp_path,
        now=NOW + timedelta(hours=97),
    )

    assert code == 3

    assert {
        row["job"]
        for row in report["results"]
        if row["status"] == "stale"
    } == {
        "corporate-discovery",
        "corporate-worker",
        "history-critical",
    }


def test_corrupt_receipt(tmp_path):

    record_all(tmp_path)

    (
        tmp_path / "latest-corporate-worker.json"
    ).write_text("{invalid")

    report, code = read_status(
        tmp_path, now=NOW
    )

    assert code == 4

    assert any(
        row["status"] == "invalid"
        for row in report["results"]
    )


def test_archive_preserves_previous_outcome(tmp_path):

    first = record_outcome(
        tmp_path,
        "corporate-worker",
        environment=environment("3"),
        now=NOW,
    )

    second = record_outcome(
        tmp_path,
        "corporate-worker",
        environment=environment("0"),
        now=NOW + timedelta(hours=1),
    )

    assert first["record_id"] != second["record_id"]

    archives = list(
        (tmp_path / "archive").glob("*.json")
    )

    assert len(archives) == 2

    assert {
        json.loads(path.read_text())["outcome"]
        for path in archives
    } == {"incomplete", "clean"}


def test_future_receipt_rejected(tmp_path):

    record_all(tmp_path)

    _, code = read_status(
        tmp_path,
        now=NOW - timedelta(hours=1),
    )

    assert code == 4


def test_monitor_never_authorizes_trading(tmp_path):

    record = record_outcome(
        tmp_path,
        "corporate-worker",
        environment=environment(),
        now=NOW,
    )

    for key in (
        "database_writes_performed",
        "replacement_authorized",
        "position_adjustment_authorized",
        "trading_authorized",
    ):

        assert record[key] is False

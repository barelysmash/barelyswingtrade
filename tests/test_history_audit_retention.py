"""Bounded retention must never remove investigation evidence."""

import json

from datetime import datetime, timedelta, timezone

import pytest

from app.data.history_audit_retention import (
    prune_archives,
    MINIMUM_REPORTS,
)

from app.scripts import history_audit as cli

from tests.test_guarded_refresh import db, bars, NOW
from tests.test_reconciliation_provider import FakeProvider
from tests.test_history_audit_cli import registry


CLOCK = datetime(
    2026, 12, 9, 12,
    tzinfo=timezone.utc,
)


def archive(directory, scope, age_days, serial):

    stamp = CLOCK - timedelta(days=age_days)

    run_id = (
        stamp.strftime("%Y%m%dT%H%M%S%fZ")
        + f"-{serial:012x}"
    )

    report = {
        "schema_version": 1,
        "mode": "read_only_history_audit",
        "scope": scope,
        "audit_id": run_id,
    }

    path = directory / (
        f"history-audit-{scope}-{run_id}.json"
    )

    path.write_text(json.dumps(report))

    return path, report


def publish_latest(directory, scope, report):
    path = directory / f"latest-{scope}.json"
    path.write_text(json.dumps(report))
    return path


@pytest.mark.parametrize("scope", ["critical", "all"])
def test_old_archives_pruned_above_minimum(
    tmp_path, scope
):
    minimum = MINIMUM_REPORTS[scope]

    paths = []

    for i in range(minimum + 4):
        path, report = archive(
            tmp_path, scope, 100 + i, i
        )
        paths.append(path)

        if i == 0:
            latest = publish_latest(
                tmp_path, scope, report
            )

    result = prune_archives(
        tmp_path, scope, now=CLOCK
    )

    assert result["archives_removed"] == 4
    assert all(p.exists() for p in paths[:minimum])
    assert all(not p.exists() for p in paths[minimum:])
    assert latest.exists()


def test_recent_archives_are_preserved(tmp_path):

    for i in range(20):
        path, report = archive(
            tmp_path, "critical", i, i
        )

        if i == 0:
            publish_latest(
                tmp_path, "critical", report
            )

    result = prune_archives(
        tmp_path, "critical", now=CLOCK
    )

    assert result["archives_removed"] == 0


def test_retention_preserves_latest_even_if_old(tmp_path):

    for i in range(20):
        path, report = archive(
            tmp_path, "critical", 100 + i, i
        )

    # Simulate latest pointing to an older valid audit.
    protected = path

    publish_latest(
        tmp_path, "critical", report
    )

    prune_archives(
        tmp_path, "critical", now=CLOCK
    )

    assert protected.exists()


def test_retention_preserves_unrelated_evidence(tmp_path):

    path, report = archive(
        tmp_path, "critical", 0, 1
    )

    publish_latest(
        tmp_path, "critical", report
    )

    explicit, _ = archive(
        tmp_path, "explicit", 500, 2
    )

    weekly, _ = archive(
        tmp_path, "all", 500, 3
    )

    malformed = tmp_path / (
        "history-audit-critical-not-an-id.json"
    )
    malformed.write_text("not json")

    invalid, _ = archive(
        tmp_path, "critical", 500, 4
    )
    invalid.write_text("invalid json")

    target = tmp_path / "investigation-evidence.json"
    target.write_text("preserve")

    link, _ = archive(
        tmp_path, "critical", 500, 5
    )
    link.unlink()
    link.symlink_to(target)

    prune_archives(
        tmp_path, "critical", now=CLOCK
    )

    for item in (
        explicit, weekly, malformed,
        invalid, target, link,
    ):
        assert item.exists()


def test_missing_latest_archive_blocks_pruning(tmp_path):

    path, report = archive(
        tmp_path, "critical", 500, 1
    )

    publish_latest(
        tmp_path, "critical", report
    )

    path.unlink()

    other, _ = archive(
        tmp_path, "critical", 600, 2
    )

    with pytest.raises(
        ValueError, match="latest_archive_missing"
    ):
        prune_archives(
            tmp_path, "critical", now=CLOCK
        )

    assert other.exists()


def test_explicit_retention_is_prohibited(tmp_path):

    with pytest.raises(
        ValueError,
        match="unsupported_retention_scope",
    ):
        prune_archives(
            tmp_path, "explicit", now=CLOCK
        )


def test_cli_explicit_reports_cannot_be_pruned(
    db, tmp_path, registry
):
    with pytest.raises(
        ValueError,
        match="explicit_reports_are_not_pruned",
    ):
        cli.run_audit(
            db,
            tmp_path / "reports",
            scope="explicit",
            requested=["TEST"],
            now=NOW,
            client_factory=lambda: FakeProvider(bars()),
            prune=True,
        )


def test_scheduled_retention_follows_publication(
    db, tmp_path, registry, monkeypatch
):
    observed = []

    def inspect_publication(directory, scope):

        latest = json.loads(
            (directory / f"latest-{scope}.json")
            .read_text()
        )

        archive_path = directory / (
            f"history-audit-{scope}-"
            f"{latest['audit_id']}.json"
        )

        assert json.loads(
            archive_path.read_text()
        ) == latest

        # Retention must run under the same audit lock.
        with pytest.raises(cli.AuditBusy):
            with cli.audit_lock(directory):
                pass

        observed.append(scope)

        return {"archives_removed": 0}

    monkeypatch.setattr(
        cli, "prune_archives", inspect_publication
    )

    path, report, code = cli.run_audit(
        db,
        tmp_path / "reports",
        scope="all",
        now=NOW,
        client_factory=lambda: FakeProvider(bars()),
        prune=True,
    )

    assert observed == ["all"]
    assert path.exists()

    # Synthetic fixture is intentionally incomplete.
    assert code == 3

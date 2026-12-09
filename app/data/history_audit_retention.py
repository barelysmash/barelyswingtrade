"""Retention for scheduled historical audit archives only.

Never remove explicit investigation reports, latest reports,
malformed archives, symlinks, or unrelated files.

Call only while holding the audit execution lock.
"""

from __future__ import annotations

import json
import re

from datetime import datetime, timedelta, timezone
from pathlib import Path


RETENTION_DAYS = 90

MINIMUM_REPORTS = {
    "critical": 14,
    "all": 12,
}

RUN_ID_PATTERN = (
    r"(?P<stamp>\d{8}T\d{12}Z)-[0-9a-f]{12}"
)


def prune_archives(directory, scope, *, now=None):

    if scope not in MINIMUM_REPORTS:
        raise ValueError("unsupported_retention_scope")

    directory = Path(directory)

    now = now or datetime.now(timezone.utc)

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("timezone_aware_now_required")

    cutoff = now - timedelta(days=RETENTION_DAYS)

    latest_path = directory / f"latest-{scope}.json"

    if latest_path.is_symlink():
        raise ValueError("invalid_latest_report")

    latest = json.loads(
        latest_path.read_text(encoding="utf-8")
    )

    latest_id = latest.get("audit_id")

    if (
        latest.get("scope") != scope
        or not isinstance(latest_id, str)
        or not re.fullmatch(RUN_ID_PATTERN, latest_id)
    ):
        raise ValueError("invalid_latest_report")

    pattern = re.compile(
        rf"history-audit-{scope}-"
        rf"(?P<run_id>{RUN_ID_PATTERN})\.json"
    )

    valid = []

    for path in directory.glob(
        f"history-audit-{scope}-*.json"
    ):
        match = pattern.fullmatch(path.name)

        if (
            match is None
            or path.is_symlink()
            or not path.is_file()
        ):
            continue

        try:
            timestamp = datetime.strptime(
                match.group("stamp"),
                "%Y%m%dT%H%M%S%fZ",
            ).replace(tzinfo=timezone.utc)

            report = json.loads(
                path.read_text(encoding="utf-8")
            )

            if (
                not isinstance(report, dict)
                or report.get("scope") != scope
                or report.get("audit_id")
                    != match.group("run_id")
                or report.get("schema_version") != 1
                or report.get("mode")
                    != "read_only_history_audit"
            ):
                continue

        except (
            OSError,
            ValueError,
            TypeError,
            OverflowError,
        ):
            continue

        valid.append((
            timestamp,
            match.group("run_id"),
            path,
        ))

    if latest_id not in {
        run_id for _, run_id, _ in valid
    }:
        raise ValueError("latest_archive_missing")

    valid.sort(reverse=True)

    protected = {
        run_id
        for _, run_id, _ in valid[
            :MINIMUM_REPORTS[scope]
        ]
    }

    protected.add(latest_id)

    removed = []

    for timestamp, run_id, path in valid:

        if run_id in protected:
            continue

        if timestamp >= cutoff:
            continue

        path.unlink()
        removed.append(path.name)

    return {
        "scope": scope,
        "retention_days": RETENTION_DAYS,
        "minimum_reports": MINIMUM_REPORTS[scope],
        "archives_removed": len(removed),
        "removed": removed,
    }

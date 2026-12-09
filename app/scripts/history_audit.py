"""Execute a read-only provider-history audit.

Exit codes:
    0: current histories match
    2: discrepancies detected
    3: incomplete, stale, or inconclusive audit
    4: execution or configuration failure
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
import tempfile
import uuid

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.data.alpaca_client import client_from_settings
from app.data.history_audit import audit_history
from app.data.history_audit_retention import prune_archives
from app.data.session_integrity import completed_session
from app.data.universe import load_registry


class AuditBusy(RuntimeError):
    pass


@contextmanager
def audit_lock(directory):
    """Prevent overlapping audit executions in one report directory."""

    lock_path = directory / ".history-audit.lock"

    with lock_path.open("a") as lock:
        try:
            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
        except BlockingIOError as exc:
            raise AuditBusy("audit_already_running") from exc

        try:
            yield
        finally:
            fcntl.flock(
                lock.fileno(), fcntl.LOCK_UN
            )


def select_symbols(db_path, scope, requested=()):
    db_path = Path(db_path).resolve()

    if not db_path.is_file():
        raise FileNotFoundError("audit_database_missing")

    if scope == "critical":

        with closing(sqlite3.connect(
            db_path.as_uri() + "?mode=ro",
            uri=True,
            timeout=30,
        )) as conn:

            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")

            active = {
                row[0] for row in conn.execute("""
                    SELECT DISTINCT symbol
                    FROM paper_positions
                    WHERE status IN (
                        'pending', 'open', 'partial'
                    )
                """)
            }

        # Include active symbols even if they have
        # subsequently been removed from the registry.
        return (
            "SPY",
            "VIXY",
            *sorted(active - {"SPY", "VIXY"}),
        )

    known = {
        symbol.ticker
        for symbol in load_registry()
    }

    if scope == "all":
        return tuple(sorted(known))

    if scope == "explicit":
        symbols = tuple(
            symbol.strip().upper()
            for symbol in requested
        )

        if not symbols:
            raise ValueError("audit_symbols_required")

        if len(symbols) != len(set(symbols)):
            raise ValueError("duplicate_audit_symbols")

        # Active positions remain auditable even
        # after removal from the universe registry.
        if not set(symbols).issubset(known):

            allowed = known | set(
                select_symbols(db_path, "critical")
            )

            if not set(symbols).issubset(allowed):
                raise ValueError("unknown_audit_symbol")

        return symbols

    raise ValueError("invalid_audit_scope")


def corporate_action_scope(db_path):
    """Include registry, benchmarks and active positions."""

    registered = set(
        select_symbols(db_path, "all")
    )

    critical = set(
        select_symbols(db_path, "critical")
    )

    return tuple(sorted(registered | critical))


def report_exit_code(report):

    inconclusive = any(
        row["status"] not in ("match", "different")
        for row in report["results"]
    )

    if (
        inconclusive
        or not report["all_cached_sessions_current"]
    ):
        return 3

    if not report["all_histories_match"]:
        return 2

    return 0


def atomic_json(path, payload):
    """Publish complete JSON without exposing partial writes."""

    path = Path(path)

    content = (
        json.dumps(
            payload,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )

    fd, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())

        os.replace(temporary, path)

        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | os.O_DIRECTORY,
        )

        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class UnavailableProvider:

    def fetch_daily_bars(self, *args):
        raise RuntimeError("provider_unavailable")


def run_audit(
    db_path,
    report_dir,
    *,
    scope,
    requested=(),
    now=None,
    client_factory=None,
    prune=False,
):
    if prune and scope not in ("critical", "all"):
        raise ValueError("explicit_reports_are_not_pruned")

    db_path = Path(db_path).resolve()
    report_dir = Path(report_dir).resolve()

    report_dir.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    with audit_lock(report_dir):

        required = completed_session(
            now or datetime.now(timezone.utc)
        )

        symbols = select_symbols(
            db_path, scope, requested
        )

        factory = (
            client_factory or client_from_settings
        )

        initialization_error = None

        try:
            client = factory()
        except Exception as exc:
            initialization_error = type(exc).__name__
            client = UnavailableProvider()

        report = audit_history(
            db_path,
            client,
            symbols,
            required,
        )

        # Unique IDs prevent same-second reports from
        # overwriting previously retained audit artifacts.
        run_id = (
            datetime.now(timezone.utc).strftime(
                "%Y%m%dT%H%M%S%fZ"
            )
            + "-"
            + uuid.uuid4().hex[:12]
        )

        report.update({
            "audit_id": run_id,
            "scope": scope,
            "provider": {
                "source": "alpaca",
                "feed": "iex",
                "adjustment": "all",
            },
            "provider_initialization_error": (
                initialization_error
            ),
            "database_writes_performed": False,
            "replacement_authorized": False,
        })

        code = report_exit_code(report)

        if initialization_error:
            code = 3

        report["exit_code"] = code

        report["outcome"] = {
            0: "clean",
            2: "differences_detected",
            3: "inconclusive",
        }[code]

        destination = (
            report_dir
            / f"history-audit-{scope}-{run_id}.json"
        )

        atomic_json(destination, report)

        atomic_json(
            report_dir / f"latest-{scope}.json",
            report,
        )

        if prune:
            retention = prune_archives(
                report_dir, scope
            )

            print(
                "AUDIT_ARCHIVES_PRUNED="
                + str(retention["archives_removed"])
            )

        return destination, report, code


def main(argv=None):

    parser = argparse.ArgumentParser(
        description=(
            "Read-only full-history provider audit"
        )
    )

    parser.add_argument(
        "--db",
        required=True,
        type=Path,
    )

    parser.add_argument(
        "--report-dir",
        required=True,
        type=Path,
    )

    parser.add_argument(
        "--prune",
        action="store_true",
        help=(
            "Apply retention to scheduled audit "
            "archives after successful report publication"
        ),
    )

    selection = parser.add_mutually_exclusive_group(
        required=True
    )

    selection.add_argument(
        "--scope",
        choices=("all", "critical"),
    )

    selection.add_argument(
        "--symbol",
        action="append",
        dest="symbols",
    )

    args = parser.parse_args(argv)

    try:
        destination, report, code = run_audit(
            args.db,
            args.report_dir,
            scope=args.scope or "explicit",
            requested=args.symbols or (),
            prune=args.prune,
        )
    except Exception as exc:
        # Do not expose raw provider exceptions,
        # credentials, or configuration values.
        print(
            "HISTORY_AUDIT_ERROR="
            + type(exc).__name__,
            file=sys.stderr,
        )
        return 4

    print("AUDIT_ID=" + report["audit_id"])
    print("SCOPE=" + report["scope"])
    print(
        "REQUIRED_SESSION="
        + report["required_session"]
    )
    print(
        "SYMBOLS_REQUESTED="
        + str(report["symbols_requested"])
    )
    print(
        "STATUS_COUNTS="
        + json.dumps(report["status_counts"])
    )
    print(
        "CLASSIFICATION_COUNTS="
        + json.dumps(report["classification_counts"])
    )
    print(
        "REVIEW_PRIORITY_COUNTS="
        + json.dumps(report["review_priority_counts"])
    )
    print(
        "PRICE_CHANGED_ROWS="
        + str(report["total_price_changed_rows"])
    )
    print(
        "VOLUME_CHANGED_ROWS="
        + str(report["total_volume_changed_rows"])
    )
    print(
        "REVIEW_REQUIRED_SYMBOLS="
        + json.dumps(report["review_required_symbols"])
    )

    print(
        "RETRY_REQUIRED_SYMBOLS="
        + json.dumps(report["retry_required_symbols"])
    )

    print(
        "NONCURRENT_OR_UNAVAILABLE_SYMBOLS="
        + json.dumps([
            row["symbol"]
            for row in report["results"]
            if row.get("cache_session_current") is not True
        ])
    )

    print("REPORT=" + str(destination))
    print("OUTCOME=" + report["outcome"])

    return code


if __name__ == "__main__":
    raise SystemExit(main())

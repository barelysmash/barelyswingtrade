"""Bounded, read-only corporate-action audit execution.

The worker writes only independent dispatch state and
audit evidence. It never authorizes history replacement,
position adjustment, or trade execution.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.data.corporate_action_dispatch import (
    DispatchError,
    connect_dispatch,
    get_meta,
    read_registry_snapshot,
    set_meta,
    sync_dispatch,
    validate_dispatch,
)
from app.data.corporate_actions import canonical_json
from app.data.session_integrity import completed_session


MAX_JOBS = 5
RETRY_DELAY = timedelta(hours=1)

COMPLETE_OUTCOMES = {"clean", "different"}


def timestamp(value):

    if value.tzinfo is None or value.utcoffset() is None:
        raise DispatchError("timezone_aware_worker_time_required")

    return value.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )


def job_key(job):

    return (
        job["identity"],
        job["revision"],
        job["symbol"],
    )


@contextmanager
def worker_lock(dispatch_path):

    path = Path(dispatch_path).resolve()

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    lock_path = path.with_name(
        path.name + ".worker.lock"
    )

    with lock_path.open("a") as handle:

        try:

            fcntl.flock(
                handle.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )

        except BlockingIOError as exc:

            raise DispatchError(
                "dispatch_worker_already_running"
            ) from exc

        try:
            yield

        finally:

            fcntl.flock(
                handle.fileno(),
                fcntl.LOCK_UN,
            )


@contextmanager
def transaction(path):

    conn = connect_dispatch(path)

    try:

        yield conn

        conn.commit()

    except BaseException:

        if conn.in_transaction:
            conn.rollback()

        raise

    finally:

        conn.close()


def bind_worker(
    path,
    db_path,
    report_dir,
    now,
):

    provenance = canonical_json({
        "audit_database": str(db_path),
        "report_directory": str(report_dir),
    })

    with transaction(path) as conn:

        prior = get_meta(conn, "worker_provenance")

        if prior is not None and prior != provenance:

            raise DispatchError(
                "worker_provenance_changed"
            )

        set_meta(
            conn,
            "worker_provenance",
            provenance,
        )

        # This function runs under the exclusive worker
        # lock. A leftover running attempt is abandoned.
        recovered = conn.execute("""
            UPDATE dispatch_attempts
            SET outcome='interrupted',
                finished_at=?,
                error_type='worker_interrupted'
            WHERE outcome='running'
        """, (timestamp(now),)).rowcount

    return recovered


def claim_group(path, required, now, *, limit):

    if type(limit) is not int or not 1 <= limit <= MAX_JOBS:

        raise DispatchError("invalid_group_budget")

    claimed = []

    with transaction(path) as conn:

        jobs = conn.execute("""
            SELECT *
            FROM dispatch_jobs
            WHERE eligibility='ready'
              AND planned_session=?
              AND execution_state IN ('pending','retry')
            ORDER BY
                CASE symbol
                    WHEN 'SPY' THEN 0
                    WHEN 'VIXY' THEN 1
                    ELSE 2
                END,
                economic_date,
                identity,
                revision,
                symbol
        """, (required,)).fetchall()

        for candidate in jobs:

            job = dict(candidate)

            if claimed and job["symbol"] != claimed[0]["symbol"]:
                continue

            key = job_key(job)

            previous = conn.execute("""
                SELECT *
                FROM dispatch_attempts
                WHERE identity=?
                  AND revision=?
                  AND symbol=?
                ORDER BY attempt DESC
                LIMIT 1
            """, key).fetchone()

            if previous is not None:

                if previous["outcome"] == "running":

                    raise DispatchError(
                        "unexpected_running_attempt"
                    )

                last = datetime.fromisoformat(
                    previous["finished_at"]
                    or previous["started_at"]
                )

                if now < last + RETRY_DELAY:
                    continue

            attempt = job["attempts"] + 1

            conn.execute("""
                INSERT INTO dispatch_attempts (
                    identity, revision, symbol,
                    attempt, required_session,
                    started_at, outcome
                )
                VALUES (?,?,?,?,?,?,'running')
            """, (
                *key,
                attempt,
                required,
                timestamp(now),
            ))

            # Persist the attempt before provider access.
            # A process crash leaves the job retryable.
            conn.execute("""
                UPDATE dispatch_jobs
                SET execution_state='retry',
                    attempts=?
                WHERE identity=?
                  AND revision=?
                  AND symbol=?
            """, (attempt, *key))

            claimed.append({
                **job,
                "attempt": attempt,
            })

            if len(claimed) == limit:
                break

    return claimed


def claim_next(path, required, now):

    claimed = claim_group(
        path, required, now, limit=1
    )

    return claimed[0] if claimed else None


def _finish_attempt(
    conn,
    job,
    required,
    now,
    outcome,
    *,
    report_path=None,
    report_sha256=None,
    error_type=None,
):

    key = job_key(job)


    current = conn.execute("""
        SELECT eligibility, planned_session, attempts
        FROM dispatch_jobs
        WHERE identity=?
          AND revision=?
          AND symbol=?
    """, key).fetchone()

    if (
        current is None
        or current["attempts"] != job["attempt"]
    ):

        raise DispatchError("attempt_ownership_lost")

    if (
        current["eligibility"] != "ready"
        or current["planned_session"] != required
    ):

        outcome = "stale"
        error_type = "job_eligibility_changed"

    updated = conn.execute("""
        UPDATE dispatch_attempts
        SET outcome=?,
            finished_at=?,
            report_path=?,
            report_sha256=?,
            error_type=?
        WHERE identity=?
          AND revision=?
          AND symbol=?
          AND attempt=?
          AND outcome='running'
    """, (
        outcome,
        timestamp(now),
        report_path,
        report_sha256,
        error_type,
        *key,
        job["attempt"],
    )).rowcount

    if updated != 1:

        raise DispatchError(
            "attempt_completion_conflict"
        )

    conn.execute("""
        UPDATE dispatch_jobs
        SET execution_state=?
        WHERE identity=?
          AND revision=?
          AND symbol=?
    """, (
        "completed"
        if outcome in COMPLETE_OUTCOMES
        else "retry",
        *key,
    ))



    return outcome


def finish_attempt(
    path,
    job,
    required,
    now,
    outcome,
    *,
    report_path=None,
    report_sha256=None,
    error_type=None,
):

    with transaction(path) as conn:

        return _finish_attempt(
            conn,
            job,
            required,
            now,
            outcome,
            report_path=report_path,
            report_sha256=report_sha256,
            error_type=error_type,
        )


def finish_group(
    path,
    group,
    required,
    now,
    outcome,
    *,
    report_path=None,
    report_sha256=None,
    error_type=None,
):

    if (
        not group
        or len(group) > MAX_JOBS
        or len({job["symbol"] for job in group}) != 1
        or len({job_key(job) for job in group}) != len(group)
    ):

        raise DispatchError("invalid_completion_group")

    with transaction(path) as conn:

        return [
            _finish_attempt(
                conn,
                job,
                required,
                now,
                outcome,
                report_path=report_path,
                report_sha256=report_sha256,
                error_type=error_type,
            )
            for job in group
        ]



def validate_report(
    destination,
    report,
    code,
    *,
    report_dir,
    symbol,
    required,
):

    destination = Path(destination).resolve()

    if destination.parent != report_dir:

        raise DispatchError(
            "audit_report_outside_report_directory"
        )

    raw = destination.read_bytes()

    if json.loads(raw) != report:

        raise DispatchError(
            "audit_report_content_mismatch"
        )

    if (
        type(code) is not int
        or code not in (0, 2, 3)
        or report.get("exit_code") != code
        or report.get("required_session") != required
        or report.get("database_writes_performed") is not False
        or report.get("replacement_authorized") is not False
    ):

        raise DispatchError(
            "invalid_audit_report_contract"
        )

    rows = report.get("results")

    if (
        not isinstance(rows, list)
        or len(rows) != 1
        or rows[0].get("symbol") != symbol
    ):

        raise DispatchError(
            "unexpected_audit_report_symbol"
        )

    row = rows[0]

    if code in (0, 2):

        expected = (
            "match" if code == 0 else "different"
        )

        if (
            row.get("status") != expected
            or row.get("cache_session_current") is not True
        ):

            raise DispatchError(
                "invalid_completed_audit_result"
            )

    return (
        {
            0: "clean",
            2: "different",
            3: "inconclusive",
        }[code],
        str(destination),
        hashlib.sha256(raw).hexdigest(),
    )


def read_attempts(dispatch_path):

    path = Path(dispatch_path).resolve()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
    )) as conn:

        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        validate_dispatch(conn)

        return [
            dict(row)
            for row in conn.execute("""
                SELECT *
                FROM dispatch_attempts
                ORDER BY identity, revision, symbol, attempt
            """)
        ]


def run_worker(
    registry_path,
    dispatch_path,
    db_path,
    report_dir,
    *,
    symbols,
    source="provider",
    now=None,
    max_jobs=MAX_JOBS,
    audit_runner=None,
):

    if (
        type(max_jobs) is not int
        or not 1 <= max_jobs <= MAX_JOBS
    ):

        raise DispatchError("invalid_worker_budget")

    if source != "provider" and audit_runner is None:

        raise DispatchError(
            "fixture_worker_requires_injected_audit"
        )

    registry = Path(registry_path).resolve()
    dispatch = Path(dispatch_path).resolve()
    db = Path(db_path).resolve()
    reports = Path(report_dir).resolve()

    if len({registry, dispatch, db}) != 3:

        raise DispatchError("worker_database_path_collision")

    if not registry.is_file() or not db.is_file():

        raise DispatchError("worker_database_missing")

    if registry.samefile(db):

        raise DispatchError("worker_database_path_collision")

    if dispatch.exists() and (
        dispatch.samefile(db)
        or dispatch.samefile(registry)
    ):

        raise DispatchError("worker_database_path_collision")

    symbols = tuple(symbols)

    def clock():
        return now or datetime.now(timezone.utc)

    started = clock()

    timestamp(started)

    required = completed_session(started)

    if audit_runner is None:

        from app.scripts.history_audit import run_audit

        audit_runner = run_audit

    results = []
    audit_requests = 0

    with worker_lock(dispatch):

        sync_dispatch(
            registry,
            dispatch,
            symbols=symbols,
            required_session=required,
            source=source,
        )

        reports.mkdir(
            parents=True,
            exist_ok=True,
            mode=0o700,
        )

        recovered = bind_worker(
            dispatch, db, reports, started
        )

        while len(results) < max_jobs:

            # Refresh eligibility before each claim.
            # Stop rather than mix completed sessions.
            instant = clock()

            if completed_session(instant) != required:
                break

            sync_dispatch(
                registry,
                dispatch,
                symbols=symbols,
                required_session=required,
                source=source,
            )

            group = claim_group(
                dispatch,
                required.isoformat(),
                instant,
                limit=max_jobs - len(results),
            )

            if not group:
                break

            job = group[0]

            outcome = "error"
            artifact = None
            digest = None
            error_type = None

            try:

                audit_requests += 1

                destination, report, code = audit_runner(
                    db,
                    reports,
                    scope="explicit",
                    requested=(job["symbol"],),
                    now=instant,
                    prune=False,
                )

                outcome, artifact, digest = validate_report(
                    destination,
                    report,
                    code,
                    report_dir=reports,
                    symbol=job["symbol"],
                    required=required.isoformat(),
                )

                # Detect an event revision observed
                # while its audit was in progress.
                histories = read_registry_snapshot(
                    registry, source
                )

                # No shared completion if any claimed
                # event revision changed during retrieval.
                revision_changed = any(
                    histories[item["identity"]][-1]["revision"]
                    != item["revision"]
                    or histories[item["identity"]][-1]["payload_sha256"]
                    != item["payload_sha256"]
                    for item in group
                )

                if (
                    revision_changed
                    or completed_session(clock()) != required
                ):

                    outcome = "stale"
                    error_type = "event_or_session_changed"

            except Exception as exc:

                # Avoid retaining credentials or raw
                # provider exception text.
                outcome = "error"
                error_type = type(exc).__name__

            outcomes = finish_group(
                dispatch,
                group,
                required.isoformat(),
                clock(),
                outcome,
                report_path=artifact,
                report_sha256=digest,
                error_type=error_type,
            )

            for item, final_outcome in zip(group, outcomes):

                results.append({
                    "identity": item["identity"],
                    "revision": item["revision"],
                    "symbol": item["symbol"],
                    "attempt": item["attempt"],
                    "outcome": final_outcome,
                    "report_path": artifact,
                    "report_sha256": digest,
                })

    return {
        "required_session": required.isoformat(),
        "source": source,
        "interrupted_attempts_recovered": recovered,
        "attempts_executed": len(results),
        "audit_requests_executed": audit_requests,
        "audit_requests_saved": (
            len(results) - audit_requests
        ),
        "results": results,
        "replacement_authorized": False,
        "position_adjustment_authorized": False,
        "trading_authorized": False,
    }

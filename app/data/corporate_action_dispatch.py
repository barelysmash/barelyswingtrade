"""Persistent corporate-action audit eligibility.

No provider requests, trading database writes, history
replacements, position adjustments, or trade authorization.
"""

from __future__ import annotations

import json
import os
import sqlite3

from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

from app.data.corporate_action_store import (
    validate_registry,
)
from app.data.corporate_actions import (
    canonical_json,
    normalize_record,
)


APPLICATION_ID = 0x42534451
SCHEMA_VERSION = 2

SOURCES = {
    "provider",
    "verified_fixture",
    "synthetic",
}


class DispatchError(RuntimeError):
    pass


SCHEMA = (
    """
    CREATE TABLE dispatch_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE dispatch_events (
        identity TEXT PRIMARY KEY,
        revision INTEGER NOT NULL,
        payload_sha256 TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE dispatch_jobs (
        identity TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision > 0),
        symbol TEXT NOT NULL,
        event_type TEXT NOT NULL,
        economic_date TEXT,
        payload_sha256 TEXT NOT NULL,
        eligibility TEXT NOT NULL CHECK(
            eligibility IN (
                'ready', 'deferred',
                'review', 'superseded'
            )
        ),
        eligibility_reason TEXT NOT NULL,
        planned_session TEXT NOT NULL,
        execution_state TEXT NOT NULL
            DEFAULT 'pending' CHECK(
                execution_state IN (
                    'pending', 'retry', 'completed'
                )
            ),
        attempts INTEGER NOT NULL DEFAULT 0
            CHECK(attempts >= 0),
        superseded_by INTEGER,
        PRIMARY KEY(identity, revision, symbol)
    )
    """,
    """
    CREATE INDEX dispatch_eligibility_idx
    ON dispatch_jobs(eligibility, execution_state)
    """,
)


ATTEMPT_SCHEMA = """
CREATE TABLE dispatch_attempts (
    identity TEXT NOT NULL,
    revision INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    attempt INTEGER NOT NULL CHECK(attempt > 0),
    required_session TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT NOT NULL CHECK(
        outcome IN (
            'running', 'clean', 'different',
            'inconclusive', 'error',
            'interrupted', 'stale'
        )
    ),
    report_path TEXT,
    report_sha256 TEXT,
    error_type TEXT,
    PRIMARY KEY(identity, revision, symbol, attempt),
    FOREIGN KEY(identity, revision, symbol)
        REFERENCES dispatch_jobs(identity, revision, symbol)
)
"""

SCHEMA += (ATTEMPT_SCHEMA,)


def read_registry_snapshot(registry_path, source):

    if source not in SOURCES:
        raise DispatchError("invalid_registry_source")

    registry = Path(registry_path).resolve()

    with closing(sqlite3.connect(
        registry.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )) as conn:

        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        validate_registry(conn)

        sources = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT source FROM action_runs"
            )
        }

        # Never mix synthetic or rehearsal observations
        # into a provider-backed dispatch queue.
        if sources - {source}:
            raise DispatchError("mixed_registry_sources")

        events = defaultdict(list)

        rows = conn.execute("""
            SELECT identity, revision,
                   payload_sha256, event_json
            FROM action_revisions
            ORDER BY identity, revision
        """)

        for identity, revision, digest, raw in rows:

            event = json.loads(raw)

            reconstructed = normalize_record(
                event["category"],
                event["payload"],
            ).as_dict()

            if (
                reconstructed != event
                or event["identity"] != identity
                or event["payload_sha256"] != digest
            ):
                raise DispatchError(
                    "invalid_registry_event_evidence"
                )

            if revision != len(events[identity]) + 1:
                raise DispatchError(
                    "noncontiguous_event_revisions"
                )

            events[identity].append({
                **event,
                "revision": revision,
            })

        return dict(events)


def validate_dispatch(conn, version=SCHEMA_VERSION):

    if conn.execute(
        "PRAGMA application_id"
    ).fetchone()[0] != APPLICATION_ID:

        raise DispatchError("not_dispatch_database")

    if conn.execute(
        "PRAGMA user_version"
    ).fetchone()[0] != version:

        raise DispatchError("unsupported_dispatch_schema")

    tables = {
        row[0]
        for row in conn.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type='table'
              AND name NOT LIKE 'sqlite_%'
        """)
    }

    expected = {
        "dispatch_meta",
        "dispatch_events",
        "dispatch_jobs",
    }

    if version == 2:
        expected.add("dispatch_attempts")

    if tables != expected:
        raise DispatchError("unexpected_dispatch_tables")


def connect_dispatch(path):

    path = Path(path).resolve()

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    created = False

    try:
        fd = os.open(
            path,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError:
        pass
    else:
        os.close(fd)
        created = True

    conn = sqlite3.connect(
        path.as_uri() + "?mode=rw",
        uri=True,
        timeout=30,
        isolation_level=None,
    )

    conn.row_factory = sqlite3.Row

    try:

        conn.execute("PRAGMA foreign_keys=ON")

        if not created:

            # Establish database identity before
            # evaluating schema compatibility.
            application_id = conn.execute(
                "PRAGMA application_id"
            ).fetchone()[0]

            if application_id != APPLICATION_ID:

                raise DispatchError(
                    "not_dispatch_database"
                )

            version = conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]

            if version not in (1, SCHEMA_VERSION):
                raise DispatchError(
                    "unsupported_dispatch_schema"
                )

            validate_dispatch(conn, version)

        conn.execute("BEGIN IMMEDIATE")

        if not created:

            version = conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]

            validate_dispatch(conn, version)

            if version == 1:

                conn.execute(ATTEMPT_SCHEMA)

                conn.execute(
                    f"PRAGMA user_version={SCHEMA_VERSION}"
                )

            elif version != SCHEMA_VERSION:

                raise DispatchError(
                    "unsupported_dispatch_schema"
                )

        if created:

            conn.execute(
                f"PRAGMA application_id={APPLICATION_ID}"
            )

            conn.execute(
                f"PRAGMA user_version={SCHEMA_VERSION}"
            )

            for statement in SCHEMA:
                conn.execute(statement)

        validate_dispatch(conn)

        return conn

    except Exception:

        conn.close()
        raise


def get_meta(conn, key):

    row = conn.execute("""
        SELECT value FROM dispatch_meta
        WHERE key=?
    """, (key,)).fetchone()

    return None if row is None else row[0]


def set_meta(conn, key, value):

    conn.execute("""
        INSERT INTO dispatch_meta(key, value)
        VALUES (?,?)
        ON CONFLICT(key) DO UPDATE SET
            value=excluded.value
    """, (key, value))


def classify_job(event, symbol, scope, required):

    if symbol not in event["symbols"]:
        return "review", "removed_from_current_revision"

    if event["supported_type"] is not True:
        return "review", "unsupported_event_type"

    economic = event["economic_date"]

    if economic is None:
        return "review", "economic_date_unknown"

    effective = date.fromisoformat(economic)

    if symbol not in scope:
        return "review", "symbol_outside_audit_scope"

    if effective > required:
        return "deferred", "economic_date_not_reached"

    return "ready", "economic_date_reached"


def sync_dispatch(
    registry_path,
    dispatch_path,
    *,
    symbols,
    required_session,
    source="provider",
):
    """Synchronize current eligibility atomically."""

    if type(required_session) is not date:
        raise DispatchError("required_session_date_required")

    required = required_session.isoformat()

    scope = set(symbols)

    if (
        not scope
        or any(
            not isinstance(symbol, str)
            or not symbol
            or symbol != symbol.strip().upper()
            for symbol in scope
        )
    ):
        raise DispatchError("invalid_dispatch_scope")

    registry = Path(registry_path).resolve()
    destination = Path(dispatch_path).resolve()

    if registry == destination:
        raise DispatchError("registry_dispatch_path_collision")

    histories = read_registry_snapshot(registry, source)

    conn = connect_dispatch(destination)

    try:

        provenance = canonical_json({
            "registry_path": str(registry),
            "source": source,
        })

        previous_provenance = get_meta(
            conn, "registry_provenance"
        )

        if (
            previous_provenance is not None
            and previous_provenance != provenance
        ):
            raise DispatchError(
                "dispatch_registry_provenance_changed"
            )

        previous_session = get_meta(
            conn, "last_planned_session"
        )

        if (
            previous_session is not None
            and required < previous_session
        ):
            raise DispatchError(
                "dispatch_session_regressed"
            )

        # Detect restoration of an older registry or
        # conflicting evidence for an existing revision.
        previous_events = conn.execute("""
            SELECT identity, revision, payload_sha256
            FROM dispatch_events
        """).fetchall()

        for previous in previous_events:

            history = histories.get(previous["identity"])

            if (
                not history
                or len(history) < previous["revision"]
            ):
                raise DispatchError(
                    "registry_revision_regressed"
                )

            prior = history[previous["revision"] - 1]

            if (
                prior["payload_sha256"]
                != previous["payload_sha256"]
            ):
                raise DispatchError(
                    "registry_revision_conflict"
                )

        set_meta(
            conn, "registry_provenance", provenance
        )

        for identity, history in histories.items():

            event = history[-1]
            revision = event["revision"]

            # Preserve old jobs and execution states.
            # They are no longer eligible for dispatch.
            conn.execute("""
                UPDATE dispatch_jobs
                SET eligibility='superseded',
                    eligibility_reason='newer_event_revision',
                    superseded_by=?
                WHERE identity=?
                  AND revision<?
                  AND eligibility!='superseded'
            """, (revision, identity, revision))

            # Include every security leg ever observed.
            # Removed legs require review rather than
            # disappearing from the dispatch record.
            affected = {
                symbol
                for observed in history
                for symbol in observed["symbols"]
            }

            for symbol in sorted(affected):

                eligibility, reason = classify_job(
                    event,
                    symbol,
                    scope,
                    required_session,
                )

                conn.execute("""
                    INSERT INTO dispatch_jobs (
                        identity, revision, symbol,
                        event_type, economic_date,
                        payload_sha256, eligibility,
                        eligibility_reason, planned_session
                    )
                    VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(
                        identity, revision, symbol
                    ) DO UPDATE SET
                        eligibility=excluded.eligibility,
                        eligibility_reason=
                            excluded.eligibility_reason,
                        planned_session=
                            excluded.planned_session
                """, (
                    identity,
                    revision,
                    symbol,
                    event["event_type"],
                    event["economic_date"],
                    event["payload_sha256"],
                    eligibility,
                    reason,
                    required,
                ))

            conn.execute("""
                INSERT INTO dispatch_events (
                    identity, revision, payload_sha256
                )
                VALUES (?,?,?)
                ON CONFLICT(identity) DO UPDATE SET
                    revision=excluded.revision,
                    payload_sha256=excluded.payload_sha256
            """, (
                identity,
                revision,
                event["payload_sha256"],
            ))

        set_meta(
            conn, "last_planned_session", required
        )

        rows = [
            dict(row)
            for row in conn.execute("""
                SELECT * FROM dispatch_jobs
                ORDER BY identity, revision, symbol
            """)
        ]

        counts = Counter(
            row["eligibility"] for row in rows
        )

        result = {
            "schema_version": SCHEMA_VERSION,
            "required_session": required,
            "registry_source": source,
            "events": len(histories),
            "jobs": len(rows),
            "eligibility_counts": dict(counts),
            "dispatchable_jobs": sum(
                row["eligibility"] == "ready"
                and row["execution_state"] in (
                    "pending", "retry"
                )
                for row in rows
            ),
            "replacement_authorized": False,
            "position_adjustment_authorized": False,
            "trading_authorized": False,
            "results": rows,
        }

        conn.commit()

        return result

    except Exception:

        if conn.in_transaction:
            conn.rollback()

        raise

    finally:
        conn.close()


def read_jobs(dispatch_path):

    path = Path(dispatch_path).resolve()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )) as conn:

        conn.row_factory = sqlite3.Row

        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        validate_dispatch(conn)

        return [
            dict(row)
            for row in conn.execute("""
                SELECT * FROM dispatch_jobs
                ORDER BY identity, revision, symbol
            """)
        ]

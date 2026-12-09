"""Independent corporate-action observation registry.

This database stores evidence only. It must never share
a database with OHLCV, positions, trades, or engine settings.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.data.corporate_actions import (
    canonical_json,
    normalize_pages,
)


APPLICATION_ID = 0x42534341
SCHEMA_VERSION = 1


class RegistryError(RuntimeError):
    pass


SCHEMA = (
    """
    CREATE TABLE action_runs (
        run_id TEXT PRIMARY KEY,
        observed_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        source TEXT NOT NULL,
        batch_sha256 TEXT NOT NULL,
        result_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE action_revisions (
        identity TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision > 0),
        payload_sha256 TEXT NOT NULL,
        event_json TEXT NOT NULL,
        first_run_id TEXT NOT NULL,
        PRIMARY KEY(identity, revision),
        FOREIGN KEY(first_run_id)
            REFERENCES action_runs(run_id)
    )
    """,
    """
    CREATE TABLE action_observations (
        run_id TEXT NOT NULL,
        identity TEXT NOT NULL,
        revision INTEGER NOT NULL,
        PRIMARY KEY(run_id, identity),
        FOREIGN KEY(run_id)
            REFERENCES action_runs(run_id),
        FOREIGN KEY(identity, revision)
            REFERENCES action_revisions(identity, revision)
    )
    """,
    """
    CREATE INDEX action_observations_identity_idx
    ON action_observations(identity, revision)
    """,
)


def utc_timestamp(value):

    if not isinstance(value, datetime):
        raise RegistryError("datetime_required")

    if value.tzinfo is None or value.utcoffset() is None:
        raise RegistryError("timezone_aware_observation_required")

    return value.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )


def validate_registry(conn):

    application_id = conn.execute(
        "PRAGMA application_id"
    ).fetchone()[0]

    version = conn.execute(
        "PRAGMA user_version"
    ).fetchone()[0]

    if application_id != APPLICATION_ID:
        raise RegistryError("not_corporate_action_registry")

    if version != SCHEMA_VERSION:
        raise RegistryError("unsupported_registry_schema")

    tables = {
        row[0]
        for row in conn.execute("""
            SELECT name
            FROM sqlite_master
            WHERE type='table'
              AND name NOT LIKE 'sqlite_%'
        """)
    }

    if tables != {
        "action_runs",
        "action_revisions",
        "action_observations",
    }:
        raise RegistryError("unexpected_registry_tables")


def initialize_registry(conn):

    conn.execute(
        f"PRAGMA application_id={APPLICATION_ID}"
    )

    conn.execute(
        f"PRAGMA user_version={SCHEMA_VERSION}"
    )

    for statement in SCHEMA:
        conn.execute(statement)


def connect_registry(path):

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

    try:
        conn.execute("PRAGMA foreign_keys=ON")

        # Reject unrelated SQLite databases before any
        # schema changes or write transactions.
        if not created:
            validate_registry(conn)

        conn.execute("BEGIN IMMEDIATE")

        if created:
            initialize_registry(conn)

        validate_registry(conn)

        return conn

    except Exception:
        conn.close()
        raise


def ingest_pages(
    registry_path,
    pages,
    *,
    run_id,
    observed_at,
    source,
):
    """Persist one complete retrieval atomically."""

    if (
        not isinstance(run_id, str)
        or not run_id
        or len(run_id) > 128
        or any(c.isspace() or not c.isprintable()
               for c in run_id)
    ):
        raise RegistryError("invalid_run_id")

    if source not in ("provider", "verified_fixture", "synthetic"):
        raise RegistryError("invalid_observation_source")

    observed = utc_timestamp(observed_at)

    # Validate the entire retrieval before opening
    # or creating the registry database.
    pages = tuple(pages)
    events = normalize_pages(pages)

    fingerprint = hashlib.sha256(
        canonical_json({
            "pages": pages,
            "observed_at": observed,
            "source": source,
        }).encode("utf-8")
    ).hexdigest()

    conn = connect_registry(registry_path)

    try:
        previous_run = conn.execute("""
            SELECT batch_sha256, result_json
            FROM action_runs
            WHERE run_id=?
        """, (run_id,)).fetchone()

        if previous_run is not None:

            if previous_run[0] != fingerprint:
                raise RegistryError("conflicting_run_id")

            result = json.loads(previous_run[1])

            conn.commit()

            return {
                **result,
                "idempotent_replay": True,
            }

        conn.execute("""
            INSERT INTO action_runs (
                run_id, observed_at, recorded_at,
                source, batch_sha256, result_json
            )
            VALUES (?,?,?,?,?,?)
        """, (
            run_id,
            observed,
            utc_timestamp(datetime.now(timezone.utc)),
            source,
            fingerprint,
            "{}",
        ))

        result = {
            "run_id": run_id,
            "source": source,
            "observed_at": observed,
            "events_observed": len(events),
            "new_events": 0,
            "revised_events": 0,
            "unchanged_events": 0,
            "events": [],
            "replacement_authorized": False,
            "position_adjustment_authorized": False,
        }

        for event in events:

            previous = conn.execute("""
                SELECT revision, payload_sha256
                FROM action_revisions
                WHERE identity=?
                ORDER BY revision DESC
                LIMIT 1
            """, (event.identity,)).fetchone()

            last_observation = conn.execute("""
                SELECT MAX(r.observed_at)
                FROM action_observations AS o
                JOIN action_runs AS r
                  ON r.run_id=o.run_id
                WHERE o.identity=?
            """, (event.identity,)).fetchone()[0]

            if (
                last_observation is not None
                and observed < last_observation
            ):
                raise RegistryError(
                    "out_of_order_event_observation"
                )

            if previous is None:
                revision = 1
                status = "new"

            elif previous[1] == event.payload_sha256:
                revision = previous[0]
                status = "unchanged"

            else:
                if observed == last_observation:
                    raise RegistryError(
                        "conflicting_simultaneous_observation"
                    )

                revision = previous[0] + 1
                status = "revised"

            if status != "unchanged":

                conn.execute("""
                    INSERT INTO action_revisions (
                        identity, revision,
                        payload_sha256, event_json,
                        first_run_id
                    )
                    VALUES (?,?,?,?,?)
                """, (
                    event.identity,
                    revision,
                    event.payload_sha256,
                    canonical_json(event.as_dict()),
                    run_id,
                ))

            conn.execute("""
                INSERT INTO action_observations (
                    run_id, identity, revision
                )
                VALUES (?,?,?)
            """, (
                run_id,
                event.identity,
                revision,
            ))

            result[status + "_events"] += 1

            result["events"].append({
                "identity": event.identity,
                "event_type": event.event_type,
                "symbols": list(event.symbols),
                "economic_date": event.economic_date,
                "revision": revision,
                "status": status,
            })

        conn.execute("""
            UPDATE action_runs
            SET result_json=?
            WHERE run_id=?
        """, (
            canonical_json(result),
            run_id,
        ))

        conn.commit()

        return {
            **result,
            "idempotent_replay": False,
        }

    except Exception:

        if conn.in_transaction:
            conn.rollback()

        raise

    finally:
        conn.close()


def read_current_events(registry_path):
    """Read latest observed event revisions without mutation."""

    path = Path(registry_path).resolve()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )) as conn:

        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        validate_registry(conn)

        rows = conn.execute("""
            SELECT a.revision, a.event_json
            FROM action_revisions AS a
            WHERE a.revision=(
                SELECT MAX(b.revision)
                FROM action_revisions AS b
                WHERE b.identity=a.identity
            )
            ORDER BY a.identity
        """)

        return [
            {
                **json.loads(event_json),
                "revision": revision,
            }
            for revision, event_json in rows
        ]

"""Durable, content-addressed historical replacement candidates."""

import json
from datetime import datetime, timezone

import pandas as pd

from app.data.reconciliation import (
    COLUMNS, history_digest, quality_state,
    validate_history,
)
from app.data.replacement_evidence import (
    require_bound_evidence, quarantine_revision,
)
from app.data.reconciliation_service import (
    write_transaction, ConcurrentHistoryChange,
)


def ensure_candidate_schema(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reconciliation_candidates (
            candidate_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            original_digest TEXT NOT NULL,
            quarantine_revision INTEGER NOT NULL,
            evidence_json TEXT NOT NULL,
            replacement_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK (
                status IN (
                    'pending', 'approved',
                    'rejected', 'superseded'
                )
            ),
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            reviewer TEXT,
            review_reason TEXT
        )
    """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS
        idx_reconciliation_candidates_symbol
        ON reconciliation_candidates(symbol, status)
    """)


def encode_history(df):
    validate_history(df)

    return json.dumps([
        [
            timestamp.date().isoformat(),
            *(float(row[c]).hex() for c in COLUMNS),
        ]
        for timestamp, row in df[list(COLUMNS)].iterrows()
    ], separators=(",", ":"))


def decode_history(payload):
    rows = json.loads(payload)

    df = pd.DataFrame(
        [
            [float.fromhex(v) for v in row[1:]]
            for row in rows
        ],
        columns=list(COLUMNS),
        index=pd.DatetimeIndex(
            [row[0] for row in rows],
            name="bar_date",
        ),
    )

    validate_history(df)
    return df


def stage_candidate(db_path, outcome, *, transaction_guard=None):
    if outcome.result.state != "quarantined":
        raise ValueError("candidate_requires_quarantine")

    if outcome.replacement is None or not outcome.evidence:
        raise ValueError("candidate_payload_required")

    evidence = dict(outcome.evidence)
    replacement = outcome.replacement.copy(deep=True)
    symbol = outcome.result.symbol

    if evidence.get("symbol") != symbol:
        raise ValueError("candidate_symbol_mismatch")

    payload = encode_history(replacement)
    candidate_id = evidence["evidence_sha256"]
    evidence_json = json.dumps(
        evidence, sort_keys=True, allow_nan=False
    )

    with write_transaction(db_path) as conn:
        ensure_candidate_schema(conn)

        if transaction_guard is not None:
            transaction_guard(conn)

        revision = quarantine_revision(conn, symbol)

        require_bound_evidence(
            evidence, replacement, revision
        )

        if quality_state(conn, symbol) != "quarantined":
            raise ConcurrentHistoryChange(symbol)

        if history_digest(conn, symbol) != evidence["original_digest"]:
            raise ConcurrentHistoryChange(symbol)

        existing = conn.execute("""
            SELECT evidence_json, replacement_json
            FROM reconciliation_candidates
            WHERE candidate_id=?
        """, (candidate_id,)).fetchone()

        if existing is not None:
            if tuple(existing) != (evidence_json, payload):
                raise ValueError("candidate_content_conflict")
            return candidate_id

        conn.execute("""
            INSERT INTO reconciliation_candidates (
                candidate_id, symbol,
                original_digest, quarantine_revision,
                evidence_json, replacement_json,
                status, created_at
            ) VALUES (?,?,?,?,?,?,'pending',?)
        """, (
            candidate_id, symbol,
            evidence["original_digest"], revision,
            evidence_json, payload,
            datetime.now(timezone.utc).isoformat(),
        ))

    return candidate_id


def load_candidate(db_path, candidate_id):
    import sqlite3
    from pathlib import Path

    conn = sqlite3.connect(
        Path(db_path).resolve().as_uri() + "?mode=ro",
        uri=True,
    )
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        row = conn.execute("""
            SELECT *
            FROM reconciliation_candidates
            WHERE candidate_id=?
        """, (candidate_id,)).fetchone()

        if row is None:
            raise KeyError(candidate_id)

        result = dict(row)

        evidence = json.loads(
            result.pop("evidence_json")
        )

        replacement = decode_history(
            result.pop("replacement_json")
        )

        require_bound_evidence(
            evidence,
            replacement,
            result["quarantine_revision"],
        )

        if evidence["evidence_sha256"] != candidate_id:
            raise ValueError("candidate_id_mismatch")

        if evidence["symbol"] != result["symbol"]:
            raise ValueError("candidate_symbol_mismatch")

        if evidence["original_digest"] != result["original_digest"]:
            raise ValueError("candidate_original_digest_mismatch")

        result["evidence"] = evidence
        result["replacement"] = replacement

        result["currently_eligible"] = (
            result["status"] == "pending"
            and quality_state(conn, result["symbol"]) == "quarantined"
            and history_digest(conn, result["symbol"])
                == result["original_digest"]
            and quarantine_revision(conn, result["symbol"])
                == result["quarantine_revision"]
        )

        return result
    finally:
        conn.close()


def validate_review_metadata(reviewer, reason):
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("reviewer_required")

    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("review_reason_required")

    return reviewer.strip(), reason.strip()


def approve_candidate(
    db_path, candidate_id, *,
    reviewer, reason, evidence_validator,
):
    from app.data.reconciliation_service import (
        read_snapshot, apply_validated_replacement,
    )
    from app.data.reconciliation import (
        hold_active_positions,
    )
    from app.data.refresh_quality import (
        read_refresh_quality,
        ensure_refresh_schema,
        record_event,
    )

    reviewer, reason = validate_review_metadata(
        reviewer, reason
    )

    candidate = load_candidate(db_path, candidate_id)

    if not candidate["currently_eligible"]:
        raise ValueError("candidate_not_eligible")

    symbol = candidate["symbol"]
    replacement = candidate["replacement"]
    evidence = candidate["evidence"]

    snapshot = read_snapshot(db_path, symbol)

    if snapshot.digest != candidate["original_digest"]:
        raise ConcurrentHistoryChange(symbol)

    def guard(conn):
        row = conn.execute("""
            SELECT *
            FROM reconciliation_candidates
            WHERE candidate_id=?
        """, (candidate_id,)).fetchone()

        if row is None or row["status"] != "pending":
            raise ValueError("candidate_not_pending")

        if row["symbol"] != symbol:
            raise ValueError("candidate_symbol_mismatch")

        if row["original_digest"] != snapshot.digest:
            raise ConcurrentHistoryChange(symbol)

        if row["quarantine_revision"] != snapshot.revision:
            raise ConcurrentHistoryChange(symbol)

        if json.loads(row["evidence_json"]) != evidence:
            raise ValueError("candidate_evidence_changed")

        if row["replacement_json"] != encode_history(replacement):
            raise ValueError("candidate_payload_changed")

        require_bound_evidence(
            evidence, replacement,
            quarantine_revision(conn, symbol),
        )

        refresh = read_refresh_quality(conn, symbol)

        if refresh.state == "refreshing":
            raise ValueError("refresh_in_progress")

        # Existing positions must not silently inherit
        # the newly approved historical price basis.
        hold_active_positions(
            conn, symbol, "approved_history_replacement"
        )

    def complete(conn):
        now = datetime.now(timezone.utc).isoformat()

        result = conn.execute("""
            UPDATE reconciliation_candidates
            SET status='approved',
                reviewed_at=?,
                reviewer=?,
                review_reason=?
            WHERE candidate_id=?
              AND status='pending'
        """, (now, reviewer, reason, candidate_id))

        if result.rowcount != 1:
            raise ValueError("candidate_not_pending")

        conn.execute("""
            UPDATE reconciliation_candidates
            SET status='superseded',
                reviewed_at=?,
                reviewer=?,
                review_reason=?
            WHERE symbol=?
              AND candidate_id<>?
              AND status='pending'
        """, (
            now, reviewer,
            "another_candidate_approved",
            symbol, candidate_id,
        ))

        # Approval does not establish current freshness.
        ensure_refresh_schema(conn)
        previous = read_refresh_quality(conn, symbol)

        session = max(
            evidence["end"],
            previous.required_session or evidence["end"],
        )

        record_event(
            conn, symbol, "failed", session,
            "replacement_requires_fresh_refresh",
            previous.attempt_id + 1,
        )

    return apply_validated_replacement(
        db_path, snapshot, replacement,
        evidence=evidence,
        validator=evidence_validator,
        transaction_guard=guard,
        transaction_complete=complete,
    )


def reject_candidate(
    db_path, candidate_id, *, reviewer, reason
):
    reviewer, reason = validate_review_metadata(
        reviewer, reason
    )

    with write_transaction(db_path) as conn:
        ensure_candidate_schema(conn)

        result = conn.execute("""
            UPDATE reconciliation_candidates
            SET status='rejected',
                reviewed_at=?,
                reviewer=?,
                review_reason=?
            WHERE candidate_id=?
              AND status='pending'
        """, (
            datetime.now(timezone.utc).isoformat(),
            reviewer, reason, candidate_id,
        ))

        if result.rowcount != 1:
            raise ValueError("candidate_not_pending")


def list_candidates(db_path, status=None):
    from app.data.database import connect

    with connect(db_path) as conn:
        exists = conn.execute("""
            SELECT 1 FROM sqlite_master
            WHERE type='table'
              AND name='reconciliation_candidates'
        """).fetchone()

        if not exists:
            return []

        sql = """
            SELECT candidate_id, symbol,
                   original_digest, quarantine_revision,
                   status, created_at, reviewed_at,
                   reviewer, review_reason
            FROM reconciliation_candidates
        """

        params = ()

        if status is not None:
            sql += " WHERE status=?"
            params = (status,)

        sql += " ORDER BY created_at DESC, candidate_id"

        return [
            dict(row)
            for row in conn.execute(sql, params)
        ]

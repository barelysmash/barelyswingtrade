"""Content-addressed evidence for historical replacement approval."""

from __future__ import annotations

import hashlib
import json

from app.data.reconciliation import (
    COLUMNS,
    validate_history,
)


def replacement_digest(df):
    validate_history(df)

    h = hashlib.sha256()

    for timestamp, row in df[list(COLUMNS)].iterrows():
        payload = [
            timestamp.date().isoformat(),
            *(float(row[c]).hex() for c in COLUMNS),
        ]

        h.update(
            json.dumps(
                payload,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        )

        h.update(b"\n")

    return h.hexdigest()


def quarantine_revision(conn, symbol):
    exists = conn.execute("""
        SELECT 1
        FROM sqlite_master
        WHERE type='table'
          AND name='reconciliation_events'
    """).fetchone()

    if not exists:
        return 0

    return conn.execute("""
        SELECT COALESCE(MAX(event_id), 0)
        FROM reconciliation_events
        WHERE symbol=?
    """, (symbol,)).fetchone()[0]


def evidence_digest(evidence):
    payload = {
        k: v for k, v in evidence.items()
        if k != "evidence_sha256"
    }

    return hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def seal_evidence(evidence, replacement, revision):
    sealed = dict(evidence)

    sealed["replacement_sha256"] = replacement_digest(
        replacement
    )

    sealed["quarantine_revision"] = revision

    sealed["evidence_sha256"] = evidence_digest(sealed)

    return sealed


def require_bound_evidence(
    evidence, replacement, revision
):
    if evidence.get("evidence_sha256") != evidence_digest(
        evidence
    ):
        raise ValueError("evidence_digest_mismatch")

    if evidence.get("replacement_sha256") != replacement_digest(
        replacement
    ):
        raise ValueError("replacement_digest_mismatch")

    if evidence.get("quarantine_revision") != revision:
        raise ValueError("quarantine_revision_mismatch")

    if evidence.get("replacement_bars") != len(replacement):
        raise ValueError("replacement_bar_count_mismatch")

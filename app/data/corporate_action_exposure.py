"""Assess corporate-action exposure without changing accounting.

This module produces observational evidence only.
A completed audit never authorizes position adjustment,
historical replacement, hold release, or trade execution.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from collections import Counter
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from app.data.corporate_action_dispatch import (
    get_meta,
    read_registry_snapshot,
    validate_dispatch,
)


class ExposureError(RuntimeError):
    pass


def parse_bar_date(value):

    if not isinstance(value, str):
        return None

    try:
        return date.fromisoformat(value)
    except ValueError:
        pass

    try:
        return datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).date()
    except ValueError:
        return None


def read_active_positions(db_path):

    path = Path(db_path).resolve()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )) as conn:

        conn.row_factory = sqlite3.Row

        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        rows = conn.execute("""
            SELECT
                p.position_id,
                p.symbol,
                p.status,
                p.opened_at_bar,
                p.shares,
                p.shares_remaining,
                h.position_id AS hold_position_id,
                h.symbol AS hold_symbol,
                h.reason AS hold_reason,
                q.state AS history_quality_state,
                q.reason AS history_quality_reason
            FROM paper_positions AS p
            LEFT JOIN position_basis_holds AS h
                ON h.position_id=p.position_id
            LEFT JOIN history_quality AS q
                ON q.symbol=p.symbol
            WHERE p.status IN (
                'pending', 'open', 'partial'
            )
            ORDER BY p.symbol, p.position_id
        """)

        return [dict(row) for row in rows]


def read_dispatch_snapshot(path):

    path = Path(path).resolve()

    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=30,
    )) as conn:

        conn.row_factory = sqlite3.Row

        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        validate_dispatch(conn)

        registry_meta = get_meta(
            conn, "registry_provenance"
        )

        worker_meta = get_meta(
            conn, "worker_provenance"
        )

        jobs = [
            dict(row)
            for row in conn.execute("""
                SELECT *
                FROM dispatch_jobs
                ORDER BY identity, revision, symbol
            """)
        ]

        attempts = [
            dict(row)
            for row in conn.execute("""
                SELECT *
                FROM dispatch_attempts
                ORDER BY
                    identity, revision,
                    symbol, attempt
            """)
        ]

        return {
            "registry": (
                json.loads(registry_meta)
                if registry_meta else None
            ),
            "worker": (
                json.loads(worker_meta)
                if worker_meta else None
            ),
            "jobs": jobs,
            "attempts": attempts,
        }


def evidence_unavailable(reason, **details):

    return {
        "status": reason,
        "current_session": False,
        "comparison": "unavailable",
        "price_changed_rows": None,
        "volume_changed_rows": None,
        **details,
    }


def audit_evidence(
    event,
    symbol,
    jobs,
    attempts,
    report_dir,
    required,
):

    key = (
        event["identity"],
        event["revision"],
        symbol,
    )

    job = jobs.get(key)

    if job is None:
        return evidence_unavailable("not_queued")

    if (
        job["payload_sha256"]
        != event["payload_sha256"]
    ):
        return evidence_unavailable(
            "event_fingerprint_mismatch"
        )

    if job["eligibility"] == "superseded":
        return evidence_unavailable(
            "dispatch_revision_superseded"
        )

    attempt = attempts.get(key)

    if attempt is None:
        return evidence_unavailable(
            "audit_not_executed"
        )

    context = {
        "attempt": attempt["attempt"],
        "audit_session": attempt["required_session"],
        "audit_outcome": attempt["outcome"],
    }

    if (
        attempt["outcome"] not in (
            "clean", "different"
        )
        or job["execution_state"] != "completed"
        or job["attempts"] != attempt["attempt"]
    ):
        return evidence_unavailable(
            "audit_incomplete",
            **context,
        )

    if (
        report_dir is None
        or not attempt["report_path"]
        or not attempt["report_sha256"]
    ):
        return evidence_unavailable(
            "audit_artifact_missing",
            **context,
        )

    try:

        path = Path(
            attempt["report_path"]
        ).resolve()

        if path.parent != report_dir:
            raise ExposureError(
                "audit_report_path_mismatch"
            )

        raw = path.read_bytes()

        digest = hashlib.sha256(raw).hexdigest()

        if digest != attempt["report_sha256"]:
            raise ExposureError(
                "audit_report_fingerprint_mismatch"
            )

        report = json.loads(raw)

        code = (
            0
            if attempt["outcome"] == "clean"
            else 2
        )

        expected_status = (
            "match" if code == 0 else "different"
        )

        rows = report["results"]

        if (
            report.get("required_session")
            != attempt["required_session"]
            or report.get("exit_code") != code
            or report.get(
                "database_writes_performed"
            ) is not False
            or report.get(
                "replacement_authorized"
            ) is not False
            or not isinstance(rows, list)
            or len(rows) != 1
            or rows[0].get("symbol") != symbol
            or rows[0].get("status")
            != expected_status
            or rows[0].get(
                "cache_session_current"
            ) is not True
        ):

            raise ExposureError(
                "audit_report_contract_mismatch"
            )

        price = report["total_price_changed_rows"]
        volume = report["total_volume_changed_rows"]

        if (
            type(price) is not int
            or type(volume) is not int
            or price < 0
            or volume < 0
            or (code == 0 and (price or volume))
        ):

            raise ExposureError(
                "invalid_audit_change_counts"
            )

        audit_session = date.fromisoformat(
            attempt["required_session"]
        )

        if audit_session > required:
            raise ExposureError(
                "audit_session_in_future"
            )

        if code == 0:
            comparison = "exact_match"
        elif price:
            comparison = "price_discrepancy"
        elif volume:
            comparison = "volume_only_discrepancy"
        else:
            comparison = "other_discrepancy"

        current = audit_session == required

        return {
            "status": (
                "verified_report"
                if current
                else "prior_session_report"
            ),
            "current_session": current,
            "comparison": comparison,
            "price_changed_rows": price,
            "volume_changed_rows": volume,
            "report_sha256": digest,
            **context,
        }

    except Exception as exc:

        return evidence_unavailable(
            "audit_artifact_invalid",
            error_type=type(exc).__name__,
            **context,
        )


def assess_position(
    position,
    event,
    symbol,
    evidence,
    required,
):

    economic = (
        date.fromisoformat(event["economic_date"])
        if event["economic_date"]
        else None
    )

    reference = parse_bar_date(
        position["opened_at_bar"]
    )

    pending = position["status"] == "pending"

    held = (
        position["hold_position_id"] is not None
    )

    reasons = []

    if economic is None or reference is None:

        timing = "unknown"

    elif pending:

        # A pending reference bar is not a fill date.
        timing = "pending_entry_reference"

    elif economic < reference:

        timing = "before_recorded_entry"

    elif economic == reference:

        timing = "same_recorded_entry_session"

    else:

        timing = "after_recorded_entry"

    if held:

        reasons.append("existing_position_basis_hold")

        if position["hold_symbol"] != symbol:
            reasons.append("basis_hold_symbol_mismatch")

    if position["history_quality_state"] in (
        "quarantine", "quarantined"
    ):

        reasons.append("history_quarantined")

    if symbol not in event["symbols"]:

        reasons.append(
            "removed_from_current_event_revision"
        )

    if event["supported_type"] is not True:
        reasons.append("unsupported_event_type")

    if economic is None:
        reasons.append("economic_date_unknown")

    if reference is None:
        reasons.append("position_reference_date_unknown")

    if reasons:

        assessment = "review_required"

    elif economic > required:

        assessment = "monitor_future_event"

        reasons.append(
            "economic_date_not_reached"
        )

    else:

        assessment = "review_required"

        reasons.append(
            "effective_event_position_overlap"
        )

    if assessment == "review_required":

        if pending:
            reasons.append("pending_entry_assumptions")

        if timing == "before_recorded_entry":
            reasons.append(
                "pre_entry_history_may_affect_basis"
            )

        if timing in (
            "same_recorded_entry_session",
            "after_recorded_entry",
        ):
            reasons.append(
                "event_during_recorded_position_lifetime"
            )

        if evidence["comparison"] == "price_discrepancy":
            reasons.append(
                "historical_price_discrepancy_observed"
            )

        elif evidence["comparison"] == (
            "volume_only_discrepancy"
        ):
            reasons.append(
                "volume_only_discrepancy_not_basis_proof"
            )

        elif evidence["comparison"] == "exact_match":
            reasons.append(
                "exact_history_match_not_accounting_clearance"
            )

        if not evidence["current_session"]:
            reasons.append(
                "current_session_audit_not_verified"
            )

    return {
        "position_id": position["position_id"],
        "symbol": symbol,
        "position_status": position["status"],
        "recorded_reference_bar": (
            position["opened_at_bar"]
        ),
        "reference_kind": (
            "pending_entry_reference"
            if pending
            else "recorded_opened_at_bar"
        ),
        "shares": position["shares"],
        "shares_remaining": position["shares_remaining"],
        "timing": timing,
        "assessment": assessment,
        "reasons": reasons,
        "existing_basis_hold": held,
        "basis_hold_reason": position["hold_reason"],
        "history_quality_state": (
            position["history_quality_state"]
        ),
        "position_adjustment_authorized": False,
        "hold_release_authorized": False,
    }


def assess_exposure(
    registry_path,
    dispatch_path,
    db_path,
    *,
    required_session,
    source="provider",
):

    if type(required_session) is not date:

        raise ExposureError(
            "required_session_date_required"
        )

    registry = Path(registry_path).resolve()
    dispatch = Path(dispatch_path).resolve()
    database = Path(db_path).resolve()

    paths = (registry, dispatch, database)

    if any(not path.is_file() for path in paths):
        raise ExposureError("assessment_database_missing")

    for index, path in enumerate(paths):

        if any(
            path.samefile(other)
            for other in paths[index + 1:]
        ):
            raise ExposureError(
                "assessment_database_path_collision"
            )

    histories = read_registry_snapshot(
        registry, source
    )

    state = read_dispatch_snapshot(dispatch)

    if state["registry"] != {
        "registry_path": str(registry),
        "source": source,
    }:

        raise ExposureError(
            "dispatch_registry_provenance_mismatch"
        )

    report_dir = None

    if state["worker"] is not None:

        if state["worker"]["audit_database"] != str(
            database
        ):

            raise ExposureError(
                "audit_database_provenance_mismatch"
            )

        report_dir = Path(
            state["worker"]["report_directory"]
        ).resolve()

    positions = read_active_positions(database)

    jobs = {
        (
            row["identity"],
            row["revision"],
            row["symbol"],
        ): row
        for row in state["jobs"]
    }

    # Ordered attempts: keep the latest for each job.
    attempts = {
        (
            row["identity"],
            row["revision"],
            row["symbol"],
        ): row
        for row in state["attempts"]
    }

    results = []
    matched_position_ids = set()
    regime_events = set()

    for identity, history in sorted(
        histories.items()
    ):

        event = history[-1]

        # Retain security legs removed by revisions.
        affected = {
            symbol
            for revision in history
            for symbol in revision["symbols"]
        }

        for symbol in sorted(affected):

            evidence = audit_evidence(
                event,
                symbol,
                jobs,
                attempts,
                report_dir,
                required_session,
            )

            if symbol in {"SPY", "VIXY"}:
                regime_events.add(symbol)

            exposed = []

            for position in positions:

                if position["symbol"] != symbol:
                    continue

                exposed.append(
                    assess_position(
                        position,
                        event,
                        symbol,
                        evidence,
                        required_session,
                    )
                )

                matched_position_ids.add(
                    position["position_id"]
                )

            results.append({
                "identity": identity,
                "revision": event["revision"],
                "event_type": event["event_type"],
                "economic_date": event["economic_date"],
                "symbol": symbol,
                "current_security_leg": (
                    symbol in event["symbols"]
                ),
                "audit_evidence": evidence,
                "active_positions": exposed,
            })

    # Detect observable changes during the assessment.
    # These separate databases do not share a transaction.
    if (
        histories != read_registry_snapshot(
            registry, source
        )
        or state != read_dispatch_snapshot(dispatch)
        or positions != read_active_positions(database)
    ):

        raise ExposureError(
            "assessment_inputs_changed"
        )

    exposures = [
        position
        for result in results
        for position in result["active_positions"]
    ]

    return {
        "schema_version": 1,
        "mode": "read_only_corporate_action_exposure",
        "required_session": (
            required_session.isoformat()
        ),
        "registry_source": source,
        "fixture_only": source != "provider",
        "active_positions": len(positions),
        "events": len(histories),
        "event_symbol_assessments": len(results),
        "direct_event_position_pairs": len(exposures),
        "matched_active_positions": len(
            matched_position_ids
        ),
        "assessment_counts": dict(Counter(
            row["assessment"]
            for row in exposures
        )),
        "active_positions_without_event_overlap": [
            {
                "position_id": row["position_id"],
                "symbol": row["symbol"],
                "status": row["status"],
            }
            for row in positions
            if row["position_id"]
            not in matched_position_ids
        ],
        "regime_event_symbols": sorted(
            regime_events
        ),
        "results": results,
        "database_writes_performed": False,
        "replacement_authorized": False,
        "position_adjustment_authorized": False,
        "hold_release_authorized": False,
        "trading_authorized": False,
    }

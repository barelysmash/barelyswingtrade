"""Record operational audit outcomes independently of trading state.

A successful systemd service is not necessarily a clean audit.
No provider requests or trading database access are performed.
"""

from __future__ import annotations

import argparse
import json
import os
import uuid

from datetime import datetime, timezone
from pathlib import Path

from app.scripts.history_audit import atomic_json


# Conservative elapsed-time thresholds, not an exchange calendar.
JOBS = {
    "corporate-discovery": 96,
    "corporate-worker": 96,
    "history-critical": 96,
    "history-all": 192,
}

AUTHORIZATION = {
    "database_writes_performed": False,
    "replacement_authorized": False,
    "position_adjustment_authorized": False,
    "trading_authorized": False,
}


def classify(job, service_result, exit_code, exit_status):

    if job not in JOBS:
        raise ValueError("unknown_monitor_job")

    if exit_code == "exited" and exit_status == "75":
        return "lock_blocked"

    if service_result != "success" or exit_code != "exited":
        return "failed"

    if exit_status == "0":
        return "clean"

    if job != "corporate-discovery":

        if exit_status == "2":
            return "review_required"

        if exit_status == "3":
            return "incomplete"

    return "failed"


def record_outcome(state_dir, job, *, environment=None, now=None):

    env = os.environ if environment is None else environment

    instant = now or datetime.now(timezone.utc)

    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("timezone_aware_time_required")

    service_result = env.get("SERVICE_RESULT", "unknown")
    exit_code = env.get("EXIT_CODE", "unknown")
    exit_status = env.get("EXIT_STATUS", "unknown")

    outcome = classify(
        job, service_result, exit_code, exit_status
    )

    record = {
        "schema_version": 1,
        "mode": "audit_service_outcome",
        "record_id": uuid.uuid4().hex,
        "job": job,
        "recorded_at": instant.astimezone(
            timezone.utc
        ).isoformat(),
        "invocation_id": env.get("INVOCATION_ID"),
        "service_result": service_result,
        "exit_code": exit_code,
        "exit_status": exit_status,
        "outcome": outcome,
        **AUTHORIZATION,
    }

    root = Path(state_dir).resolve()
    archive = root / "archive"

    archive.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    atomic_json(
        archive / (
            f"{job}-{record['record_id']}.json"
        ),
        record,
    )

    atomic_json(
        root / f"latest-{job}.json",
        record,
    )

    # systemd interprets the priority prefix in journal output.
    level = (
        6 if outcome == "clean"
        else 3 if outcome == "failed"
        else 4
    )

    print(
        f"<{level}>AUDIT_OUTCOME "
        + json.dumps(record, sort_keys=True),
        flush=True,
    )

    return record


def read_status(state_dir, *, now=None):

    instant = now or datetime.now(timezone.utc)

    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("timezone_aware_time_required")

    root = Path(state_dir).resolve()

    results = []

    for job, max_age in JOBS.items():

        path = root / f"latest-{job}.json"

        if not path.exists():

            results.append({
                "job": job,
                "status": "missing",
            })

            continue

        try:

            if path.is_symlink():
                raise ValueError("symlink_receipt_rejected")

            record = json.loads(
                path.read_text(encoding="utf-8")
            )

            if (
                record["schema_version"] != 1
                or record["mode"] != "audit_service_outcome"
                or record["job"] != job
            ):
                raise ValueError("invalid_monitor_contract")

            if any(
                record.get(key) is not False
                for key in AUTHORIZATION
            ):
                raise ValueError("invalid_authorization_flags")

            outcome = classify(
                job,
                record["service_result"],
                record["exit_code"],
                record["exit_status"],
            )

            if outcome != record["outcome"]:
                raise ValueError("outcome_mismatch")

            recorded = datetime.fromisoformat(
                record["recorded_at"]
            )

            if (
                recorded.tzinfo is None
                or recorded.utcoffset() is None
            ):
                raise ValueError("invalid_record_time")

            age = (
                instant - recorded
            ).total_seconds() / 3600

            if age < 0:
                raise ValueError("future_record_time")

            results.append({
                **record,
                "age_hours": round(age, 3),
                "maximum_age_hours": max_age,
                "status": (
                    "stale"
                    if age > max_age
                    and outcome != "failed"
                    else outcome
                ),
            })

        except (OSError, ValueError, KeyError, TypeError):

            results.append({
                "job": job,
                "status": "invalid",
            })

    states = {
        row["status"] for row in results
    }

    if states & {"failed", "invalid"}:

        code = 4

    elif states & {
        "missing", "stale", "incomplete",
        "lock_blocked",
    }:

        code = 3

    elif "review_required" in states:

        code = 2

    else:

        code = 0

    return {
        "schema_version": 1,
        "mode": "audit_monitor_status",
        "results": results,
        "exit_code": code,
        **AUTHORIZATION,
    }, code


def main(argv=None):

    parser = argparse.ArgumentParser(
        description="Independent audit service outcome monitor"
    )

    parser.add_argument(
        "mode",
        choices=("record", "status"),
    )

    parser.add_argument(
        "--state-dir",
        required=True,
        type=Path,
    )

    parser.add_argument(
        "--job",
        choices=tuple(JOBS),
    )

    args = parser.parse_args(argv)

    if args.mode == "record":

        if args.job is None:
            parser.error("--job required in record mode")

        record_outcome(
            args.state_dir,
            args.job,
        )

        # Recording a failure is itself a successful recording.
        # Do not overwrite the original service's exit semantics.
        return 0

    if args.job is not None:
        parser.error("--job not supported in status mode")

    report, code = read_status(args.state_dir)

    print(
        json.dumps(report, indent=2, sort_keys=True)
    )

    return code


if __name__ == "__main__":
    raise SystemExit(main())

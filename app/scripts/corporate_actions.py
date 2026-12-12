"""Operational corporate-action evidence and audit pipeline.

All trading database access is read-only.
Independent evidence and dispatch databases are writable.
No repair, accounting adjustment or trade is authorized.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import sys
import uuid

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.data.corporate_actions import canonical_json

from app.data.corporate_action_dispatch import (
    read_registry_snapshot,
    sync_dispatch,
)
from app.data.corporate_action_exposure import (
    assess_exposure,
    read_dispatch_snapshot,
)
from app.data.corporate_action_provider import (
    AlpacaCorporateActionTransport,
    MAX_SYMBOLS,
    TICKER_PATTERN,
    archive_and_ingest,
    archive_batch,
    discovery_window,
    retrieve,
    validate_batch,
)
from app.data.corporate_action_worker import (
    MAX_JOBS,
    run_worker,
)
from app.data.session_integrity import completed_session

from app.scripts.history_audit import (
    atomic_json,
    corporate_action_scope,
)


MAX_BATCHES = 4
MAX_DISCOVERY_AGE = timedelta(hours=24)

AUTHORIZATION = {
    "database_writes_performed": False,
    "replacement_authorized": False,
    "position_adjustment_authorized": False,
    "hold_release_authorized": False,
    "trading_authorized": False,
}


class PipelineError(RuntimeError):
    pass


def utc_time(value):

    if (
        value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise PipelineError("timezone_aware_time_required")

    return value.astimezone(timezone.utc)


def fingerprint(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def registry_revision_fingerprint(path, source):
    """Bind discovery to normalized registry revisions."""

    snapshot = read_registry_snapshot(
        path, source
    )

    return hashlib.sha256(
        canonical_json(snapshot).encode("utf-8")
    ).hexdigest()


def split_scope(symbols):

    scope = tuple(symbols)

    if not scope:
        raise PipelineError("empty_discovery_scope")

    if any(
        not isinstance(symbol, str)
        or not TICKER_PATTERN.fullmatch(symbol)
        for symbol in scope
    ):
        raise PipelineError("invalid_discovery_symbol")

    if len(scope) != len(set(scope)):
        raise PipelineError("duplicate_discovery_symbol")

    if len(scope) > MAX_SYMBOLS * MAX_BATCHES:
        raise PipelineError("discovery_scope_budget_exceeded")

    scope = tuple(sorted(scope))

    return tuple(
        scope[offset:offset + MAX_SYMBOLS]
        for offset in range(0, len(scope), MAX_SYMBOLS)
    )


def provider_transport():

    from app.config import get_settings

    settings = get_settings()

    return AlpacaCorporateActionTransport(
        settings.alpaca_api_key,
        settings.alpaca_api_secret,
    )


@contextmanager
def pipeline_lock(directory):

    with (directory / "pipeline.lock").open("a") as lock:

        try:

            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )

        except BlockingIOError as exc:

            raise PipelineError(
                "corporate_action_pipeline_busy"
            ) from exc

        try:

            yield

        finally:

            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_UN,
            )


def state_paths(directory, database):

    paths = {
        "registry": directory / "registry.db",
        "dispatch": directory / "dispatch.db",
        "archives": directory / "evidence",
        "audits": directory / "audit-reports",
        "exposures": directory / "exposure-reports",
        "discovery": directory / "latest-discovery.json",
        "worker": directory / "latest-worker.json",
    }

    # Reject direct path and existing hard-link collisions
    # with the trading database before any state writes.
    for path in paths.values():

        if path.is_symlink():
            raise PipelineError("symlink_state_path_rejected")

        if (
            path.resolve() == database
            or (
                path.exists()
                and path.samefile(database)
            )
        ):
            raise PipelineError(
                "pipeline_database_path_collision"
            )

    registry = paths["registry"]
    dispatch = paths["dispatch"]

    if (
        registry.exists()
        and dispatch.exists()
        and registry.samefile(dispatch)
    ):
        raise PipelineError(
            "pipeline_database_path_collision"
        )

    return paths


def check_batch_conflicts(batches):

    fingerprints = {}

    for batch in batches:

        _, events = validate_batch(batch)

        for event in events:

            previous = fingerprints.get(
                event.identity
            )

            if (
                previous is not None
                and previous != event.payload_sha256
            ):
                raise PipelineError(
                    "cross_batch_event_conflict"
                )

            fingerprints[event.identity] = (
                event.payload_sha256
            )

    return len(fingerprints)


def execute_discovery(
    database,
    paths,
    *,
    source,
    scope,
    required,
    clock,
    transport_factory,
):

    started = clock()
    run_id = uuid.uuid4().hex

    base = {
        "schema_version": 1,
        "mode": "corporate_action_discovery",
        "run_id": run_id,
        "source": source,
        "fixture_only": source != "provider",
        "database": str(database),
        "required_session": required.isoformat(),
        "symbols": list(scope),
        "started_at": started.isoformat(),
        **AUTHORIZATION,
    }

    # Invalidate an older successful receipt before
    # attempting a new discovery.
    atomic_json(
        paths["discovery"],
        {
            **base,
            "status": "in_progress",
            "discovery_complete": False,
        },
    )

    persisted = []

    try:

        if paths["registry"].exists():

            read_registry_snapshot(
                paths["registry"],
                source,
            )

        chunks = split_scope(scope)

        start, end = discovery_window(started)

        transport = transport_factory()

        batches = []

        for chunk in chunks:

            batches.append(
                retrieve(
                    transport,
                    chunk,
                    start,
                    end,
                    now=clock(),
                )
            )

        unique_events = check_batch_conflicts(
            batches
        )

        # Archive all complete retrievals before
        # ingesting any batch into the registry.
        for batch in batches:

            archive_batch(
                paths["archives"],
                batch,
            )

        for batch in batches:

            persisted.append(
                archive_and_ingest(
                    paths["registry"],
                    paths["archives"],
                    batch,
                    source=source,
                )
            )

        if completed_session(clock()) != required:

            raise PipelineError(
                "completed_session_changed_during_discovery"
            )

        if corporate_action_scope(database) != scope:

            raise PipelineError(
                "audit_scope_changed_during_discovery"
            )

        dispatch = sync_dispatch(
            paths["registry"],
            paths["dispatch"],
            symbols=scope,
            required_session=required,
            source=source,
        )

        report = {
            **base,
            "status": "complete",
            "discovery_complete": True,
            "completed_at": clock().isoformat(),
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "batches": len(batches),
            "unique_events_retrieved": unique_events,
            "registry_events": dispatch["events"],
            "registry_revision_sha256": (
                registry_revision_fingerprint(
                    paths["registry"], source
                )
            ),
            "dispatch_jobs": dispatch["jobs"],
            "dispatchable_jobs": (
                dispatch["dispatchable_jobs"]
            ),
            "eligibility_counts": (
                dispatch["eligibility_counts"]
            ),
            "retrievals": persisted,
        }

        archive = paths["discovery"].parent / (
            f"discovery-{run_id}.json"
        )

        atomic_json(archive, report)
        atomic_json(paths["discovery"], report)

        return report, 0

    except Exception as exc:

        atomic_json(
            paths["discovery"],
            {
                **base,
                "status": "failed",
                "discovery_complete": False,
                "finished_at": clock().isoformat(),
                "error_type": type(exc).__name__,
                "persisted_batches": len(persisted),
                "retrievals": persisted,
            },
        )

        raise


def verify_discovery(
    database,
    paths,
    *,
    source,
    scope,
    required,
    now,
):

    if not paths["discovery"].is_file():

        raise PipelineError(
            "successful_discovery_required"
        )

    receipt = json.loads(
        paths["discovery"].read_text(
            encoding="utf-8"
        )
    )

    if (
        receipt.get("schema_version") != 1
        or receipt.get("status") != "complete"
        or receipt.get("discovery_complete") is not True
    ):
        raise PipelineError(
            "successful_discovery_required"
        )

    if (
        receipt.get("source") != source
        or receipt.get("database") != str(database)
        or receipt.get("symbols") != list(scope)
        or receipt.get("required_session")
        != required.isoformat()
    ):
        raise PipelineError(
            "discovery_scope_or_session_mismatch"
        )

    age = now - utc_time(
        datetime.fromisoformat(
            receipt["completed_at"]
        )
    )

    if not timedelta(0) <= age <= MAX_DISCOVERY_AGE:

        raise PipelineError(
            "discovery_receipt_expired"
        )

    expected_chunks = split_scope(scope)
    retrievals = receipt["retrievals"]

    if (
        len(retrievals) != len(expected_chunks)
        or receipt["batches"] != len(expected_chunks)
    ):
        raise PipelineError(
            "discovery_batch_count_mismatch"
        )

    batches = []

    for retrieval, chunk in zip(
        retrievals,
        expected_chunks,
    ):

        artifact = Path(
            retrieval["archive_path"]
        )

        if (
            artifact.is_symlink()
            or artifact.resolve().parent
            != paths["archives"].resolve()
        ):
            raise PipelineError(
                "discovery_archive_path_mismatch"
            )

        if (
            fingerprint(artifact)
            != retrieval["archive_sha256"]
        ):
            raise PipelineError(
                "discovery_archive_fingerprint_mismatch"
            )

        batch = json.loads(
            artifact.read_text(encoding="utf-8")
        )

        validate_batch(batch)

        if (
            batch["run_id"] != retrieval["run_id"]
            or tuple(batch["symbols"]) != chunk
            or batch["query"]["start"]
            != receipt["window_start"]
            or batch["query"]["end"]
            != receipt["window_end"]
        ):
            raise PipelineError(
                "discovery_archive_scope_mismatch"
            )

        batches.append(batch)

    if (
        check_batch_conflicts(batches)
        != receipt["unique_events_retrieved"]
    ):
        raise PipelineError(
            "discovery_event_count_mismatch"
        )

    actual_registry = registry_revision_fingerprint(
        paths["registry"], source
    )

    if (
        actual_registry
        != receipt.get("registry_revision_sha256")
    ):
        raise PipelineError(
            "discovery_registry_revision_mismatch"
        )

    return receipt


def execute_worker(
    database,
    paths,
    *,
    source,
    scope,
    required,
    clock,
    fixed_now,
    max_jobs,
    audit_runner,
):

    run_id = uuid.uuid4().hex

    base = {
        "schema_version": 1,
        "mode": "corporate_action_worker",
        "run_id": run_id,
        "source": source,
        "fixture_only": source != "provider",
        "database": str(database),
        "required_session": required.isoformat(),
        "started_at": clock().isoformat(),
        **AUTHORIZATION,
    }

    atomic_json(
        paths["worker"],
        {
            **base,
            "status": "in_progress",
        },
    )

    try:

        receipt = verify_discovery(
            database,
            paths,
            source=source,
            scope=scope,
            required=required,
            now=clock(),
        )

        execution = run_worker(
            paths["registry"],
            paths["dispatch"],
            database,
            paths["audits"],
            symbols=scope,
            source=source,
            now=fixed_now,
            max_jobs=max_jobs,
            audit_runner=audit_runner,
        )

        if (
            completed_session(clock()) != required
            or corporate_action_scope(database) != scope
        ):
            raise PipelineError(
                "worker_scope_or_session_changed"
            )

        if (
            registry_revision_fingerprint(
                paths["registry"], source
            )
            != receipt["registry_revision_sha256"]
        ):
            raise PipelineError(
                "registry_changed_during_worker"
            )

        dispatch_before = read_dispatch_snapshot(
            paths["dispatch"]
        )

        exposure = assess_exposure(
            paths["registry"],
            paths["dispatch"],
            database,
            required_session=required,
            source=source,
        )

        dispatch_after = read_dispatch_snapshot(
            paths["dispatch"]
        )

        if dispatch_before != dispatch_after:

            raise PipelineError(
                "dispatch_changed_during_evidence_assessment"
            )

        if (
            completed_session(clock()) != required
            or corporate_action_scope(database) != scope
        ):

            raise PipelineError(
                "scope_or_session_changed_during_assessment"
            )

        if (
            registry_revision_fingerprint(
                paths["registry"], source
            )
            != receipt["registry_revision_sha256"]
        ):

            raise PipelineError(
                "registry_changed_during_assessment"
            )

        paths["exposures"].mkdir(
            parents=True,
            exist_ok=True,
            mode=0o700,
        )

        exposure_path = paths["exposures"] / (
            f"position-exposure-{run_id}.json"
        )

        atomic_json(exposure_path, exposure)

        jobs = dispatch_after["jobs"]

        ready_remaining = sum(
            job["eligibility"] == "ready"
            and job["execution_state"] != "completed"
            for job in jobs
        )

        review_jobs = sum(
            job["eligibility"] == "review"
            for job in jobs
        )

        completed_ready = {
            (
                job["identity"],
                job["revision"],
                job["symbol"],
            )
            for job in jobs
            if job["eligibility"] == "ready"
            and job["execution_state"] == "completed"
        }

        # Index every assessed event/security revision.
        # A duplicate result is an inconsistent assessment.
        assessed = {}

        for result in exposure["results"]:

            key = (
                result["identity"],
                result["revision"],
                result["symbol"],
            )

            if key in assessed:

                raise PipelineError(
                    "duplicate_exposure_result"
                )

            assessed[key] = result

        # Iterate over completed jobs, not just returned
        # assessments. An omitted result must fail closed.
        invalid_completed_evidence = []

        intact_completed_evidence = 0

        for key in sorted(completed_ready):

            identity, revision, symbol = key

            result = assessed.get(key)

            if result is None:

                reason = "completed_job_missing_exposure"

            else:

                reason = result["audit_evidence"]["status"]

                if reason in (
                    "verified_report",
                    "prior_session_report",
                ):

                    # Prior reports are intact historical
                    # evidence, not proof of current freshness.
                    intact_completed_evidence += 1
                    continue

            invalid_completed_evidence.append({
                "identity": identity,
                "revision": revision,
                "symbol": symbol,
                "reason": reason,
            })

        assert (
            intact_completed_evidence
            + len(invalid_completed_evidence)
            == len(completed_ready)
        )

        outcomes = {
            result["outcome"]
            for result in execution["results"]
        }

        comparisons = {
            result["audit_evidence"]["comparison"]
            for result in exposure["results"]
        }

        # A bounded run may finish normally while
        # additional eligible jobs remain queued.
        # Surface that fact rather than claiming
        # all investigation work is complete.
        if (
            outcomes - {"clean", "different"}
            or ready_remaining
            or invalid_completed_evidence
        ):
            code = 3

        elif (
            "different" in outcomes
            or comparisons.intersection({
                "price_discrepancy",
                "volume_only_discrepancy",
                "other_discrepancy",
            })
            or review_jobs
            or exposure["assessment_counts"].get(
                "review_required", 0
            )
        ):
            code = 2

        else:
            code = 0

        report = {
            **base,
            "status": "complete",
            "completed_at": clock().isoformat(),
            "discovery_run_id": receipt["run_id"],
            "worker_execution": execution,
            "ready_jobs_remaining": ready_remaining,
            "manual_review_jobs": review_jobs,
            "completed_ready_jobs": len(completed_ready),
            "intact_completed_evidence": (
                intact_completed_evidence
            ),
            "invalid_completed_evidence": (
                invalid_completed_evidence
            ),
            "exposure_report": str(exposure_path),
            "exposure_sha256": fingerprint(exposure_path),
            "matched_active_positions": (
                exposure["matched_active_positions"]
            ),
            "assessment_counts": (
                exposure["assessment_counts"]
            ),
            "exit_code": code,
        }

        archive = paths["worker"].parent / (
            f"worker-{run_id}.json"
        )

        atomic_json(archive, report)
        atomic_json(paths["worker"], report)

        return report, code

    except Exception as exc:

        atomic_json(
            paths["worker"],
            {
                **base,
                "status": "failed",
                "error_type": type(exc).__name__,
                "finished_at": clock().isoformat(),
            },
        )

        raise


def run_pipeline(
    db_path,
    state_dir,
    *,
    mode,
    source="provider",
    now=None,
    max_jobs=MAX_JOBS,
    transport_factory=None,
    audit_runner=None,
):

    if mode not in {"discover", "worker"}:

        raise PipelineError("invalid_pipeline_mode")

    if source not in {
        "provider", "verified_fixture", "synthetic"
    }:
        raise PipelineError("invalid_pipeline_source")

    if (
        type(max_jobs) is not int
        or not 1 <= max_jobs <= MAX_JOBS
    ):
        raise PipelineError("invalid_worker_budget")

    if source != "provider":

        if (
            mode == "discover"
            and transport_factory is None
        ):
            raise PipelineError(
                "fixture_transport_required"
            )

        if (
            mode == "worker"
            and audit_runner is None
        ):
            raise PipelineError(
                "fixture_audit_runner_required"
            )

    database = Path(db_path).resolve()
    directory = Path(state_dir).resolve()

    if not database.is_file():

        raise PipelineError("history_database_missing")

    paths = state_paths(directory, database)

    def clock():

        return utc_time(
            now or datetime.now(timezone.utc)
        )

    required = completed_session(clock())

    directory.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    with pipeline_lock(directory):

        scope = corporate_action_scope(database)

        split_scope(scope)

        if mode == "discover":

            return execute_discovery(
                database,
                paths,
                source=source,
                scope=scope,
                required=required,
                clock=clock,
                transport_factory=(
                    transport_factory or provider_transport
                ),
            )

        return execute_worker(
            database,
            paths,
            source=source,
            scope=scope,
            required=required,
            clock=clock,
            fixed_now=now,
            max_jobs=max_jobs,
            audit_runner=audit_runner,
        )


def main(argv=None):

    parser = argparse.ArgumentParser(
        description=(
            "Read-only corporate-action discovery "
            "and targeted historical auditing"
        )
    )

    parser.add_argument(
        "mode",
        choices=("discover", "worker"),
    )

    parser.add_argument(
        "--db",
        required=True,
        type=Path,
    )

    parser.add_argument(
        "--state-dir",
        required=True,
        type=Path,
    )

    parser.add_argument(
        "--max-jobs",
        type=int,
        choices=range(1, MAX_JOBS + 1),
        default=MAX_JOBS,
    )

    args = parser.parse_args(argv)

    try:

        report, code = run_pipeline(
            args.db,
            args.state_dir,
            mode=args.mode,
            max_jobs=args.max_jobs,
        )

    except Exception as exc:

        # Never expose raw provider exception messages.
        print(
            "CORPORATE_ACTION_PIPELINE_ERROR="
            + type(exc).__name__,
            file=sys.stderr,
        )

        return 4

    print("MODE=" + args.mode)
    print("RUN_ID=" + report["run_id"])
    print("REQUIRED_SESSION=" + report["required_session"])
    print("STATUS=" + report["status"])

    if args.mode == "discover":

        print("SYMBOLS=" + str(len(report["symbols"])))
        print("BATCHES=" + str(report["batches"]))
        print(
            "EVENTS="
            + str(report["unique_events_retrieved"])
        )
        print(
            "DISPATCHABLE_JOBS="
            + str(report["dispatchable_jobs"])
        )

    else:

        print(
            "ATTEMPTS_EXECUTED="
            + str(
                report["worker_execution"][
                    "attempts_executed"
                ]
            )
        )

        print(
            "AUDIT_REQUESTS_EXECUTED="
            + str(report["worker_execution"]["audit_requests_executed"])
        )

        print(
            "AUDIT_REQUESTS_SAVED="
            + str(report["worker_execution"]["audit_requests_saved"])
        )

        print(
            "READY_JOBS_REMAINING="
            + str(report["ready_jobs_remaining"])
        )

        print(
            "MANUAL_REVIEW_JOBS="
            + str(report["manual_review_jobs"])
        )

        print(
            "INVALID_COMPLETED_EVIDENCE="
            + str(len(report["invalid_completed_evidence"]))
        )

        print(
            "EXPOSURE_REPORT="
            + report["exposure_report"]
        )

    print("EXIT_CODE=" + str(code))

    print("HISTORY_REPLACEMENT_AUTHORIZED=false")
    print("POSITION_ADJUSTMENT_AUTHORIZED=false")
    print("TRADING_AUTHORIZED=false")

    return code


if __name__ == "__main__":
    raise SystemExit(main())

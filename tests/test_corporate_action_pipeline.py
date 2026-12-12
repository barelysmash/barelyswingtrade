import json
import sqlite3

from contextlib import closing
from datetime import timedelta

import pytest

from app.scripts import corporate_actions as pipeline

from tests.test_corporate_action_worker import NOW


@pytest.fixture
def workspace(tmp_path, monkeypatch):

    database = tmp_path / "history.db"
    state = tmp_path / "state"

    with closing(sqlite3.connect(database)) as conn:

        conn.executescript("""
            CREATE TABLE paper_positions (
                position_id INTEGER PRIMARY KEY,
                symbol TEXT,
                status TEXT,
                opened_at_bar TEXT,
                shares INTEGER,
                shares_remaining INTEGER
            );

            CREATE TABLE position_basis_holds (
                position_id INTEGER PRIMARY KEY,
                symbol TEXT,
                reason TEXT
            );

            CREATE TABLE history_quality (
                symbol TEXT PRIMARY KEY,
                state TEXT,
                reason TEXT
            );
        """)

        conn.commit()

    monkeypatch.setattr(
        pipeline,
        "corporate_action_scope",
        lambda db: ("SPY", "UNH"),
    )

    return database, state


def empty_transport(params):

    return json.dumps({
        "corporate_actions": {},
        "next_page_token": None,
    }).encode("utf-8")


def discover(workspace, **overrides):

    options = {
        "mode": "discover",
        "source": "synthetic",
        "now": NOW,
        "transport_factory": lambda: empty_transport,
    }

    options.update(overrides)

    return pipeline.run_pipeline(
        *workspace,
        **options,
    )


def worker(workspace, **overrides):

    def unexpected_audit(*args, **kwargs):

        pytest.fail("No jobs should be executed")

    options = {
        "mode": "worker",
        "source": "synthetic",
        "now": NOW,
        "audit_runner": unexpected_audit,
    }

    options.update(overrides)

    return pipeline.run_pipeline(
        *workspace,
        **options,
    )


def test_deterministic_scope_batching():

    scope = [
        f"T{i:03d}"
        for i in range(205)
    ]

    chunks = pipeline.split_scope(
        reversed(scope)
    )

    assert list(map(len, chunks)) == [100, 100, 5]

    assert [
        symbol
        for chunk in chunks
        for symbol in chunk
    ] == scope


def test_scope_budget_rejected():

    with pytest.raises(
        pipeline.PipelineError,
        match="discovery_scope_budget_exceeded",
    ):

        pipeline.split_scope(
            f"T{i:03d}"
            for i in range(401)
        )


def test_duplicate_scope_rejected():

    with pytest.raises(
        pipeline.PipelineError,
        match="duplicate_discovery_symbol",
    ):

        pipeline.split_scope(("SPY", "SPY"))


def test_empty_discovery_and_worker(workspace):

    before = workspace[0].read_bytes()

    receipt, code = discover(workspace)

    assert code == 0
    assert receipt["discovery_complete"] is True
    assert receipt["unique_events_retrieved"] == 0

    report, code = worker(workspace)

    assert code == 0

    assert (
        report["worker_execution"]["attempts_executed"]
        == 0
    )

    assert report["ready_jobs_remaining"] == 0

    assert workspace[0].read_bytes() == before

    assert report["replacement_authorized"] is False

    assert (
        report["position_adjustment_authorized"]
        is False
    )

    assert report["trading_authorized"] is False


def test_worker_requires_successful_discovery(workspace):

    with pytest.raises(
        pipeline.PipelineError,
        match="successful_discovery_required",
    ):

        worker(workspace)


def test_failed_discovery_invalidates_receipt(workspace):

    discover(workspace)

    def broken(params):

        raise RuntimeError("synthetic failure")

    with pytest.raises(RuntimeError):

        discover(
            workspace,
            transport_factory=lambda: broken,
        )

    receipt = json.loads(
        (workspace[1] / "latest-discovery.json")
        .read_text()
    )

    assert receipt["status"] == "failed"
    assert receipt["discovery_complete"] is False

    with pytest.raises(
        pipeline.PipelineError,
        match="successful_discovery_required",
    ):

        worker(workspace)


def test_scope_change_rejects_worker(
    workspace,
    monkeypatch,
):

    discover(workspace)

    monkeypatch.setattr(
        pipeline,
        "corporate_action_scope",
        lambda db: ("NVDA", "SPY", "UNH"),
    )

    with pytest.raises(
        pipeline.PipelineError,
        match="discovery_scope_or_session_mismatch",
    ):

        worker(workspace)


def test_new_session_rejects_worker(workspace):

    discover(workspace)

    with pytest.raises(
        pipeline.PipelineError,
        match="discovery_scope_or_session_mismatch",
    ):

        worker(
            workspace,
            now=NOW + timedelta(days=1),
        )


def test_tampered_archive_rejects_worker(workspace):

    receipt, _ = discover(workspace)

    from pathlib import Path

    archive = Path(
        receipt["retrievals"][0]["archive_path"]
    )

    archive.write_text("{}")

    with pytest.raises(
        pipeline.PipelineError,
        match="discovery_archive_fingerprint_mismatch",
    ):

        worker(workspace)


def test_pipeline_lock_prevents_overlap(workspace):

    workspace[1].mkdir()

    with pipeline.pipeline_lock(workspace[1]):

        with pytest.raises(
            pipeline.PipelineError,
            match="corporate_action_pipeline_busy",
        ):

            discover(workspace)


def test_fixture_discovery_cannot_use_live_transport(
    workspace,
):

    with pytest.raises(
        pipeline.PipelineError,
        match="fixture_transport_required",
    ):

        discover(
            workspace,
            transport_factory=None,
        )


def test_fixture_worker_cannot_use_live_audit(
    workspace,
):

    with pytest.raises(
        pipeline.PipelineError,
        match="fixture_audit_runner_required",
    ):

        worker(
            workspace,
            audit_runner=None,
        )


def test_later_batch_failure_prevents_ingestion(
    workspace,
    monkeypatch,
):

    monkeypatch.setattr(
        pipeline,
        "corporate_action_scope",
        lambda db: tuple(
            f"T{i:03d}"
            for i in range(101)
        ),
    )

    calls = []

    def transport(params):

        calls.append(params)

        if len(calls) == 2:
            raise RuntimeError("second batch failed")

        return empty_transport(params)

    with pytest.raises(RuntimeError):

        discover(
            workspace,
            transport_factory=lambda: transport,
        )

    assert len(calls) == 2

    assert not (
        workspace[1] / "registry.db"
    ).exists()

    assert not (
        workspace[1] / "dispatch.db"
    ).exists()


def test_discovery_database_collision_rejected(
    workspace,
):

    import os

    workspace[1].mkdir()

    os.link(
        workspace[0],
        workspace[1] / "registry.db",
    )

    before = workspace[0].read_bytes()

    with pytest.raises(
        pipeline.PipelineError,
        match="pipeline_database_path_collision",
    ):

        discover(workspace)

    assert workspace[0].read_bytes() == before


def test_registry_revision_change_rejects_worker(
    workspace,
):

    from tests.test_corporate_action_dispatch import (
        append_event,
    )

    receipt, _ = discover(workspace)

    assert len(
        receipt["registry_revision_sha256"]
    ) == 64

    append_event(
        workspace[1] / "registry.db",
        symbol="SPY",
        source="synthetic",
    )

    with pytest.raises(
        pipeline.PipelineError,
        match="discovery_registry_revision_mismatch",
    ):

        worker(workspace)


def test_receipt_without_registry_binding_rejected(
    workspace,
):

    discover(workspace)

    path = workspace[1] / "latest-discovery.json"

    receipt = json.loads(path.read_text())

    del receipt["registry_revision_sha256"]

    path.write_text(json.dumps(receipt))

    with pytest.raises(
        pipeline.PipelineError,
        match="discovery_registry_revision_mismatch",
    ):

        worker(workspace)


def test_missing_completed_report_is_inconclusive(
    workspace,
):

    from pathlib import Path

    from tests.test_corporate_action_worker import (
        fake_audit,
    )

    def transport(params):

        return json.dumps({
            "corporate_actions": {
                "cash_dividends": [{
                    "id": "missing-report-test",
                    "symbol": "SPY",
                    "process_date": "2026-12-08",
                    "ex_date": "2026-12-07",
                    "rate": 1.0,
                }],
            },
            "next_page_token": None,
        }).encode("utf-8")

    discover(
        workspace,
        transport_factory=lambda: transport,
    )

    def runner(*args, **kwargs):

        destination, report, code = fake_audit(
            *args,
            **kwargs,
        )

        report["total_price_changed_rows"] = 0
        report["total_volume_changed_rows"] = 0

        destination.write_text(
            json.dumps(report)
        )

        return destination, report, code

    first, code = worker(
        workspace,
        audit_runner=runner,
    )

    assert code == 0

    result = first["worker_execution"]["results"][0]

    Path(result["report_path"]).unlink()

    second, code = worker(workspace)

    assert code == 3

    assert second[
        "worker_execution"
    ]["attempts_executed"] == 0

    assert len(
        second["invalid_completed_evidence"]
    ) == 1

    assert second[
        "invalid_completed_evidence"
    ][0]["symbol"] == "SPY"

    assert second[
        "position_adjustment_authorized"
    ] is False


def complete_ordinary_event(workspace, *, price_changes=0):
    """Complete a UNH audit without any active position."""

    from tests.test_corporate_action_worker import fake_audit

    before = workspace[0].read_bytes()

    def transport(params):

        return json.dumps({
            "corporate_actions": {
                "cash_dividends": [{
                    "id": "ordinary-symbol-evidence",
                    "symbol": "UNH",
                    "process_date": "2026-12-08",
                    "ex_date": "2026-12-07",
                    "rate": 1.0,
                }],
            },
            "next_page_token": None,
        }).encode("utf-8")

    discover(
        workspace,
        transport_factory=lambda: transport,
    )

    def runner(*args, **kwargs):

        destination, report, code = fake_audit(
            *args,
            **kwargs,
            code=2 if price_changes else 0,
        )

        report["total_price_changed_rows"] = price_changes
        report["total_volume_changed_rows"] = 0

        destination.write_text(
            json.dumps(report),
            encoding="utf-8",
        )

        return destination, report, code

    first, code = worker(
        workspace,
        audit_runner=runner,
    )

    assert code == (2 if price_changes else 0)

    assert first["matched_active_positions"] == 0

    assert first["completed_ready_jobs"] == 1
    assert first["intact_completed_evidence"] == 1
    assert first["invalid_completed_evidence"] == []

    result = first["worker_execution"]["results"][0]

    assert result["symbol"] == "UNH"
    assert workspace[0].read_bytes() == before

    return result


@pytest.mark.parametrize("damage", [
    "missing",
    "corrupt",
])
def test_ordinary_completed_evidence_damage_persists(
    workspace,
    damage,
):

    from pathlib import Path

    result = complete_ordinary_event(workspace)

    before = workspace[0].read_bytes()
    artifact = Path(result["report_path"])

    if damage == "missing":

        artifact.unlink()

    else:

        artifact.write_text(
            '{"corrupted": true}',
            encoding="utf-8",
        )

    # No new audit request may hide the missing artifact.
    for _ in range(2):

        report, code = worker(workspace)

        assert code == 3

        assert report["completed_ready_jobs"] == 1
        assert report["intact_completed_evidence"] == 0

        assert report["worker_execution"][
            "attempts_executed"
        ] == 0

        invalid = report["invalid_completed_evidence"]

        assert len(invalid) == 1

        assert invalid[0]["symbol"] == "UNH"

        assert invalid[0]["reason"] == (
            "audit_artifact_invalid"
        )

        assert report["replacement_authorized"] is False
        assert report["position_adjustment_authorized"] is False

    assert workspace[0].read_bytes() == before


def test_completed_job_missing_exposure_fails_closed(
    workspace,
    monkeypatch,
):

    complete_ordinary_event(workspace)

    original = pipeline.assess_exposure

    def incomplete(*args, **kwargs):

        report = original(*args, **kwargs)

        report["results"] = [
            row for row in report["results"]
            if row["symbol"] != "UNH"
        ]

        return report

    monkeypatch.setattr(
        pipeline,
        "assess_exposure",
        incomplete,
    )

    for _ in range(2):

        report, code = worker(workspace)

        assert code == 3
        assert report["completed_ready_jobs"] == 1
        assert report["intact_completed_evidence"] == 0

        invalid = report["invalid_completed_evidence"]

        assert len(invalid) == 1
        assert invalid[0]["symbol"] == "UNH"

        assert invalid[0]["reason"] == (
            "completed_job_missing_exposure"
        )

        assert report["worker_execution"][
            "attempts_executed"
        ] == 0


def test_duplicate_exposure_result_rejected(
    workspace,
    monkeypatch,
):

    complete_ordinary_event(workspace)

    original = pipeline.assess_exposure

    def duplicate(*args, **kwargs):

        report = original(*args, **kwargs)

        report["results"].append(
            dict(report["results"][0])
        )

        return report

    monkeypatch.setattr(
        pipeline,
        "assess_exposure",
        duplicate,
    )

    with pytest.raises(
        pipeline.PipelineError,
        match="duplicate_exposure_result",
    ):

        worker(workspace)

    latest = json.loads(
        (workspace[1] / "latest-worker.json").read_text()
    )

    assert latest["status"] == "failed"
    assert latest["trading_authorized"] is False


def test_dispatch_change_during_assessment_rejected(
    workspace,
    monkeypatch,
):

    complete_ordinary_event(workspace)

    original = pipeline.read_dispatch_snapshot

    calls = []

    def changed_snapshot(*args, **kwargs):

        state = original(*args, **kwargs)

        calls.append(1)

        if len(calls) == 2:

            state["jobs"][0]["attempts"] += 1

        return state

    monkeypatch.setattr(
        pipeline,
        "read_dispatch_snapshot",
        changed_snapshot,
    )

    with pytest.raises(
        pipeline.PipelineError,
        match="dispatch_changed_during_evidence_assessment",
    ):

        worker(workspace)

    latest = json.loads(
        (workspace[1] / "latest-worker.json").read_text()
    )

    assert latest["status"] == "failed"


def test_ordinary_price_discrepancy_remains_reported(
    workspace,
):

    complete_ordinary_event(
        workspace,
        price_changes=25,
    )

    for _ in range(2):

        report, code = worker(workspace)

        assert code == 2

        assert report["worker_execution"][
            "attempts_executed"
        ] == 0

        assert report["completed_ready_jobs"] == 1
        assert report["intact_completed_evidence"] == 1
        assert report["invalid_completed_evidence"] == []

        assert report["trading_authorized"] is False
        assert report["replacement_authorized"] is False

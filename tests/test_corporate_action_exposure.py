import hashlib
import json
import sqlite3

from contextlib import closing
from datetime import date

import pytest

from app.data.corporate_action_dispatch import (
    sync_dispatch,
)
from app.data.corporate_action_exposure import (
    ExposureError,
    assess_exposure,
)
from app.data.corporate_action_worker import (
    read_attempts,
    run_worker,
)

from tests.test_corporate_action_dispatch import (
    append_event,
)
from tests.test_corporate_action_worker import (
    NOW,
    fake_audit,
)


SESSION = date(2026, 12, 8)
SCOPE = ("SPY", "UNH", "PLTR", "CIBR")


@pytest.fixture
def workspace(tmp_path):

    registry = tmp_path / "actions.db"
    dispatch = tmp_path / "dispatch.db"
    database = tmp_path / "history.db"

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

    return registry, dispatch, database


def position(
    workspace,
    symbol="UNH",
    status="open",
    opened="2026-12-04",
    position_id=1,
):

    with closing(sqlite3.connect(
        workspace[2]
    )) as conn:

        conn.execute("""
            INSERT INTO paper_positions
            VALUES (?,?,?,?,?,?)
        """, (
            position_id,
            symbol,
            status,
            opened,
            10,
            5 if status == "partial" else 10,
        ))

        conn.commit()


def prepare(workspace, **event_options):

    event_options.setdefault("symbol", "UNH")

    append_event(
        workspace[0],
        **event_options,
    )

    sync_dispatch(
        workspace[0],
        workspace[1],
        symbols=SCOPE,
        required_session=SESSION,
        source="synthetic",
    )


def assess(workspace, **overrides):

    options = {
        "required_session": SESSION,
        "source": "synthetic",
    }

    options.update(overrides)

    return assess_exposure(
        *workspace,
        **options,
    )


def first_exposure(report):

    return report["results"][0][
        "active_positions"
    ][0]


def execute_audit(workspace, price=0, volume=0):

    reports = workspace[1].parent / "reports"

    def runner(*args, **kwargs):

        destination, report, code = fake_audit(
            *args,
            **kwargs,
            code=2 if price or volume else 0,
        )

        report["total_price_changed_rows"] = price

        report["total_volume_changed_rows"] = volume

        destination.write_text(
            json.dumps(report),
            encoding="utf-8",
        )

        return destination, report, code

    result = run_worker(
        *workspace,
        reports,
        symbols=SCOPE,
        source="synthetic",
        now=NOW,
        audit_runner=runner,
    )

    assert result["attempts_executed"] == 1


def test_no_direct_overlap(workspace):

    prepare(workspace)

    position(workspace, symbol="PLTR")
    position(
        workspace,
        symbol="CIBR",
        position_id=2,
    )

    result = assess(workspace)

    assert result["active_positions"] == 2

    assert result[
        "direct_event_position_pairs"
    ] == 0

    assert len(result[
        "active_positions_without_event_overlap"
    ]) == 2


def test_effective_event_during_position(workspace):

    prepare(workspace)
    position(workspace)

    row = first_exposure(assess(workspace))

    assert row["timing"] == "after_recorded_entry"
    assert row["assessment"] == "review_required"


def test_event_before_entry_still_reviewed(workspace):

    prepare(workspace, ex_date="2026-12-01")
    position(workspace)

    row = first_exposure(assess(workspace))

    assert row["timing"] == "before_recorded_entry"

    assert (
        "pre_entry_history_may_affect_basis"
        in row["reasons"]
    )


def test_same_entry_session(workspace):

    prepare(workspace, ex_date="2026-12-04")
    position(workspace)

    row = first_exposure(assess(workspace))

    assert (
        row["timing"]
        == "same_recorded_entry_session"
    )


def test_future_event_monitor(workspace):

    prepare(workspace, ex_date="2026-12-15")
    position(workspace)

    row = first_exposure(assess(workspace))

    assert (
        row["assessment"]
        == "monitor_future_event"
    )


def test_pending_position_not_treated_as_fill(workspace):

    prepare(workspace)
    position(workspace, status="pending")

    row = first_exposure(assess(workspace))

    assert row["timing"] == "pending_entry_reference"

    assert "pending_entry_assumptions" in row["reasons"]


def test_partial_position_included(workspace):

    prepare(workspace)
    position(workspace, status="partial")

    row = first_exposure(assess(workspace))

    assert row["position_status"] == "partial"
    assert row["shares_remaining"] == 5


def test_closed_position_excluded(workspace):

    prepare(workspace)
    position(workspace, status="closed")

    assert assess(workspace)["active_positions"] == 0


def test_existing_hold_preserved(workspace):

    prepare(workspace, ex_date="2026-12-15")
    position(workspace)

    with closing(sqlite3.connect(
        workspace[2]
    )) as conn:

        conn.execute("""
            INSERT INTO position_basis_holds
            VALUES (1,'UNH','existing_hold')
        """)

        conn.commit()

    row = first_exposure(assess(workspace))

    assert row["existing_basis_hold"] is True
    assert row["assessment"] == "review_required"
    assert row["hold_release_authorized"] is False


def test_unknown_economic_date(workspace):

    prepare(
        workspace,
        category="name_changes",
        ex_date=None,
    )

    position(workspace)

    row = first_exposure(assess(workspace))

    assert row["timing"] == "unknown"
    assert row["assessment"] == "review_required"

    assert "economic_date_unknown" in row["reasons"]


def test_invalid_position_reference(workspace):

    prepare(workspace)
    position(workspace, opened="invalid")

    row = first_exposure(assess(workspace))

    assert row["timing"] == "unknown"
    assert row["assessment"] == "review_required"


def test_removed_security_leg_preserved(workspace):

    append_event(
        workspace[0],
        symbol="SPY",
        related="UNH",
    )

    prepare(
        workspace,
        symbol="SPY",
        revision=2,
    )

    position(workspace)

    report = assess(workspace)

    row = next(
        result
        for result in report["results"]
        if result["symbol"] == "UNH"
    )

    assert row["current_security_leg"] is False

    assert (
        "removed_from_current_event_revision"
        in row["active_positions"][0]["reasons"]
    )


def test_missing_audit_does_not_clear_position(workspace):

    prepare(workspace)
    position(workspace)

    report = assess(workspace)

    assert (
        report["results"][0]["audit_evidence"]["status"]
        == "audit_not_executed"
    )

    assert (
        first_exposure(report)["assessment"]
        == "review_required"
    )


def test_clean_audit_not_accounting_clearance(workspace):

    prepare(workspace)
    position(workspace)

    execute_audit(workspace)

    report = assess(workspace)

    evidence = report["results"][0]["audit_evidence"]

    assert evidence["comparison"] == "exact_match"
    assert evidence["current_session"] is True

    row = first_exposure(report)

    assert row["assessment"] == "review_required"

    assert (
        "exact_history_match_not_accounting_clearance"
        in row["reasons"]
    )


def test_volume_only_discrepancy(workspace):

    prepare(workspace)
    position(workspace)

    execute_audit(workspace, volume=1)

    report = assess(workspace)

    evidence = report["results"][0]["audit_evidence"]

    assert (
        evidence["comparison"]
        == "volume_only_discrepancy"
    )

    assert evidence["price_changed_rows"] == 0

    assert (
        first_exposure(report)[
            "position_adjustment_authorized"
        ] is False
    )


def test_price_discrepancy(workspace):

    prepare(workspace)
    position(workspace)

    execute_audit(workspace, price=5)

    report = assess(workspace)

    evidence = report["results"][0]["audit_evidence"]

    assert evidence["comparison"] == "price_discrepancy"

    assert evidence["price_changed_rows"] == 5

    assert (
        "historical_price_discrepancy_observed"
        in first_exposure(report)["reasons"]
    )


def test_tampered_report_rejected(workspace):

    from pathlib import Path

    prepare(workspace)
    position(workspace)

    execute_audit(workspace)

    attempt = read_attempts(workspace[1])[0]

    Path(attempt["report_path"]).write_text(
        "{}",
        encoding="utf-8",
    )

    report = assess(workspace)

    evidence = report["results"][0]["audit_evidence"]

    assert evidence["status"] == "audit_artifact_invalid"

    assert evidence["current_session"] is False


def test_prior_session_audit_identified(workspace):

    prepare(workspace)
    position(workspace)

    execute_audit(workspace)

    report = assess(
        workspace,
        required_session=date(2026, 12, 9),
    )

    evidence = report["results"][0]["audit_evidence"]

    assert evidence["status"] == "prior_session_report"
    assert evidence["current_session"] is False


def test_benchmark_event_reported_without_position(workspace):

    prepare(workspace, symbol="SPY")

    report = assess(workspace)

    assert report["regime_event_symbols"] == ["SPY"]

    assert report[
        "direct_event_position_pairs"
    ] == 0


def test_provenance_mismatch_rejected(workspace):

    prepare(workspace)

    with closing(sqlite3.connect(
        workspace[1]
    )) as conn:

        conn.execute("""
            UPDATE dispatch_meta
            SET value='{}'
            WHERE key='registry_provenance'
        """)

        conn.commit()

    with pytest.raises(
        ExposureError,
        match="dispatch_registry_provenance_mismatch",
    ):
        assess(workspace)


def test_read_only_authorization_boundaries(workspace):

    prepare(workspace)
    position(workspace)

    before = [
        hashlib.sha256(path.read_bytes()).hexdigest()
        for path in workspace
    ]

    result = assess(workspace)

    after = [
        hashlib.sha256(path.read_bytes()).hexdigest()
        for path in workspace
    ]

    assert before == after

    for field in (
        "database_writes_performed",
        "replacement_authorized",
        "position_adjustment_authorized",
        "hold_release_authorized",
        "trading_authorized",
    ):

        assert result[field] is False

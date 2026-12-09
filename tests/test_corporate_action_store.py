"""Corporate-action registry isolation and revision tests."""

import sqlite3

from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from app.data.corporate_action_store import (
    RegistryError,
    ingest_pages,
    read_current_events,
)

from app.data.corporate_actions import CorporateActionError

from tests.test_corporate_actions import dividend, page


CLOCK = datetime(
    2026, 12, 9, 12,
    tzinfo=timezone.utc,
)


@pytest.fixture
def registry(tmp_path):
    return tmp_path / "corporate-actions.db"


def ingest(
    registry,
    run_id,
    *,
    records=None,
    offset=0,
):
    return ingest_pages(
        registry,
        [page(
            [dividend()]
            if records is None else records
        )],
        run_id=run_id,
        observed_at=CLOCK + timedelta(minutes=offset),
        source="synthetic",
    )


def counts(registry):

    with closing(sqlite3.connect(registry)) as conn:

        return tuple(
            conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
            for table in (
                "action_runs",
                "action_revisions",
                "action_observations",
            )
        )


def contents(registry):

    with closing(sqlite3.connect(registry)) as conn:
        return tuple(conn.iterdump())


def test_new_event(registry):

    result = ingest(registry, "run-1")

    assert result["new_events"] == 1
    assert result["revised_events"] == 0
    assert result["events"][0]["revision"] == 1

    assert counts(registry) == (1, 1, 1)

    event = read_current_events(registry)[0]

    assert event["revision"] == 1
    assert event["payload"] == dividend()
    assert event["replacement_authorized"] is False


def test_repeated_observation_not_duplicate_revision(
    registry,
):
    ingest(registry, "run-1")

    result = ingest(
        registry, "run-2", offset=1
    )

    assert result["unchanged_events"] == 1
    assert counts(registry) == (2, 1, 2)


def test_same_run_is_idempotent(registry):

    first = ingest(registry, "run-1")
    before = contents(registry)

    second = ingest(registry, "run-1")

    assert not first["idempotent_replay"]
    assert second["idempotent_replay"]

    assert contents(registry) == before


def test_conflicting_run_id_rejected(registry):

    ingest(registry, "run-1")
    before = contents(registry)

    with pytest.raises(
        RegistryError, match="conflicting_run_id"
    ):
        ingest(
            registry,
            "run-1",
            records=[dividend(rate=0.33)],
        )

    assert contents(registry) == before


def test_changed_terms_append_revision(registry):

    ingest(registry, "run-1")

    result = ingest(
        registry,
        "run-2",
        records=[dividend(rate=0.33)],
        offset=1,
    )

    assert result["revised_events"] == 1
    assert result["events"][0]["revision"] == 2

    assert counts(registry) == (2, 2, 2)

    current = read_current_events(registry)[0]

    assert current["revision"] == 2
    assert current["payload"]["rate"] == 0.33


def test_reverted_terms_are_another_revision(registry):

    ingest(registry, "run-1")

    ingest(
        registry,
        "run-2",
        records=[dividend(rate=0.33)],
        offset=1,
    )

    result = ingest(
        registry,
        "run-3",
        records=[dividend()],
        offset=2,
    )

    assert result["revised_events"] == 1
    assert result["events"][0]["revision"] == 3

    assert counts(registry) == (3, 3, 3)

    assert (
        read_current_events(registry)[0]["payload"]
        == dividend()
    )


def test_absence_does_not_imply_cancellation(registry):

    ingest(registry, "run-1")

    result = ingest(
        registry, "run-2",
        records=[],
        offset=1,
    )

    assert result["events_observed"] == 0
    assert counts(registry) == (2, 1, 1)
    assert len(read_current_events(registry)) == 1


def test_older_observation_rejected_atomically(registry):

    ingest(registry, "run-new", offset=5)

    before = contents(registry)

    with pytest.raises(
        RegistryError,
        match="out_of_order_event_observation",
    ):
        ingest(
            registry,
            "run-old",
            records=[
                dividend(id="aaa-other-event"),
                dividend(rate=0.31),
            ],
            offset=1,
        )

    # Includes rollback of the other event in this batch.
    assert contents(registry) == before


def test_same_timestamp_conflicting_terms_rejected(
    registry,
):
    ingest(registry, "run-1")

    before = contents(registry)

    with pytest.raises(
        RegistryError,
        match="conflicting_simultaneous_observation",
    ):
        ingest(
            registry,
            "run-2",
            records=[dividend(rate=0.33)],
        )

    assert contents(registry) == before


def test_conflicting_provider_records_create_no_registry(
    registry,
):
    with pytest.raises(
        CorporateActionError,
        match="conflicting_provider_event",
    ):
        ingest(
            registry,
            "invalid-run",
            records=[
                dividend(),
                dividend(rate=0.33),
            ],
        )

    assert not registry.exists()


def test_incomplete_retrieval_creates_no_registry(registry):

    with pytest.raises(
        CorporateActionError,
        match="incomplete_pagination",
    ):
        ingest_pages(
            registry,
            [page([dividend()], "next-page")],
            run_id="incomplete",
            observed_at=CLOCK,
            source="synthetic",
        )

    assert not registry.exists()


def test_foreign_database_is_not_modified(tmp_path):

    from app.data.database import init_db

    foreign = tmp_path / "synthetic-trading.db"

    init_db(foreign)

    before = foreign.read_bytes()

    with pytest.raises(
        RegistryError,
        match="not_corporate_action_registry",
    ):
        ingest(foreign, "run-1")

    assert foreign.read_bytes() == before


def test_registry_read_is_nonmutating(registry):

    ingest(registry, "run-1")

    before = contents(registry)

    assert len(read_current_events(registry)) == 1

    assert contents(registry) == before


def test_unknown_event_is_preserved(registry):

    payload = {
        "corporate_actions": {
            "future_event_category": [{
                "id": "unknown-1",
                "symbol": "TEST",
                "process_date": "2026-12-09",
                "unrecognized_term": 123,
            }]
        },
        "next_page_token": None,
    }

    ingest_pages(
        registry,
        [payload],
        run_id="unknown-event",
        observed_at=CLOCK,
        source="synthetic",
    )

    event = read_current_events(registry)[0]

    assert event["supported_type"] is False
    assert event["economic_date"] is None
    assert event["payload"]["unrecognized_term"] == 123


def test_foreign_key_integrity(registry):

    ingest(registry, "run-1")

    with closing(sqlite3.connect(registry)) as conn:

        assert conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0] == "ok"

        assert conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall() == []

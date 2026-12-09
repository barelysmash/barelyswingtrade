"""Guarded scheduled-ingestion integration tests."""

from types import SimpleNamespace

import pytest

from app.data.database import init_db, connect
from app.data.cache import upsert_bars
from app.data.refresh_quality import read_refresh_quality
from app.data.reconciliation_service import read_snapshot

from app.scan import revalidation

from tests.test_guarded_refresh import bars, NOW
from tests.test_reconciliation import rescale
from tests.test_reconciliation_provider import FakeProvider


class FixedClock:
    @staticmethod
    def now(tz=None):
        return NOW


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "ingestion.db"
    init_db(path)

    with connect(path) as conn:
        upsert_bars(
            conn, "TEST", bars().iloc[:5]
        )

    monkeypatch.setattr(
        revalidation, "datetime", FixedClock
    )

    monkeypatch.setattr(
        revalidation,
        "all_symbols",
        lambda: [SimpleNamespace(ticker="TEST")],
    )

    return path


def test_scheduled_ingestion_success(db, monkeypatch):
    monkeypatch.setattr(
        revalidation,
        "client_from_settings",
        lambda: FakeProvider(bars()),
    )

    updated, warnings = revalidation.refresh_cache_today(db)

    assert updated
    assert not warnings
    assert len(read_snapshot(db, "TEST").history) == 7

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "fresh"


def test_scheduled_ingestion_split(db, monkeypatch):
    before = read_snapshot(db, "TEST")

    monkeypatch.setattr(
        revalidation,
        "client_from_settings",
        lambda: FakeProvider(rescale(bars(), 4)),
    )

    updated, warnings = revalidation.refresh_cache_today(db)

    assert not updated
    assert any("quarantined" in w for w in warnings)

    after = read_snapshot(db, "TEST")

    assert after.digest == before.digest
    assert after.quality == "quarantined"


def test_scheduled_ingestion_incomplete(db, monkeypatch):
    before = read_snapshot(db, "TEST")

    monkeypatch.setattr(
        revalidation,
        "client_from_settings",
        lambda: FakeProvider(bars().iloc[:-1]),
    )

    updated, warnings = revalidation.refresh_cache_today(db)

    assert not updated
    assert warnings
    assert read_snapshot(db, "TEST").digest == before.digest

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "failed"


def test_client_construction_failure(db, monkeypatch):
    def unavailable():
        raise RuntimeError("synthetic client failure")

    monkeypatch.setattr(
        revalidation,
        "client_from_settings",
        unavailable,
    )

    updated, warnings = revalidation.refresh_cache_today(db)

    assert not updated
    assert warnings

    with connect(db) as conn:
        assert read_refresh_quality(
            conn, "TEST"
        ).state == "failed"


def test_calendar_failure_preserves_cache(db, monkeypatch):
    before = read_snapshot(db, "TEST")

    def unavailable(*args):
        raise RuntimeError("synthetic calendar failure")

    monkeypatch.setattr(
        revalidation,
        "completed_session",
        unavailable,
    )

    updated, warnings = revalidation.refresh_cache_today(db)

    assert not updated
    assert warnings
    assert read_snapshot(db, "TEST").digest == before.digest

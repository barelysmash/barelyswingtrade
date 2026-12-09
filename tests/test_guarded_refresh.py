"""Freshness and guarded ingestion integration tests."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.data.database import init_db, connect
from app.data.cache import upsert_bars

from app.data.guarded_refresh import guarded_refresh

from app.data.refresh_quality import (
    begin_refresh,
    finish_refresh,
    read_refresh_quality,
    refresh_is_current,
)

from app.data.reconciliation_service import read_snapshot
from app.data.session_integrity import SessionIntegrityError

from tests.test_reconciliation import history, rescale
from tests.test_reconciliation_provider import FakeProvider


START = date(2025, 3, 3)
END = date(2025, 3, 11)

NOW = datetime(
    2025, 3, 11, 17,
    tzinfo=ZoneInfo("America/New_York"),
)


def bars():
    df = history(7)
    df.index = pd.bdate_range(
        "2025-03-03", periods=7
    )
    return df


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "guarded.db"
    init_db(path)

    with connect(path) as conn:
        upsert_bars(conn, "TEST", bars().iloc[:5])

    return path


def status(db):
    with connect(db) as conn:
        return read_refresh_quality(conn, "TEST")


def run(db, provider):
    return guarded_refresh(
        db, provider, "TEST", START, now=NOW
    )


def test_successful_refresh(db):
    outcome = run(db, FakeProvider(bars()))

    assert outcome.result.bars_written == 2
    assert status(db).state == "fresh"

    with connect(db) as conn:
        assert refresh_is_current(conn, "TEST", END)


def test_provider_outage(db):
    class BrokenProvider:
        def fetch_daily_bars(self, *args):
            raise ConnectionError("synthetic outage")

    before = read_snapshot(db, "TEST")

    with pytest.raises(ConnectionError):
        run(db, BrokenProvider())

    assert status(db).state == "failed"

    after = read_snapshot(db, "TEST")
    assert before.digest == after.digest


def test_outage_recovers(db):
    class BrokenProvider:
        def fetch_daily_bars(self, *args):
            raise ConnectionError("synthetic outage")

    with pytest.raises(ConnectionError):
        run(db, BrokenProvider())

    run(db, FakeProvider(bars()))

    assert status(db).state == "fresh"
    assert status(db).attempt_id == 2


def test_missing_latest_session(db):
    before = read_snapshot(db, "TEST")

    with pytest.raises(SessionIntegrityError):
        run(db, FakeProvider(bars().iloc[:-1]))

    assert status(db).state == "failed"

    assert read_snapshot(
        db, "TEST"
    ).digest == before.digest


def test_missing_middle_session(db):
    before = read_snapshot(db, "TEST")

    incomplete = bars().drop(
        pd.Timestamp("2025-03-10")
    )

    with pytest.raises(SessionIntegrityError):
        run(db, FakeProvider(incomplete))

    assert status(db).state == "failed"

    assert read_snapshot(
        db, "TEST"
    ).digest == before.digest


def test_split_stays_quarantined(db):
    before = read_snapshot(db, "TEST")

    outcome = run(
        db, FakeProvider(rescale(bars(), 4))
    )

    assert outcome.result.state == "quarantined"
    assert outcome.replacement is not None
    assert status(db).state == "failed"

    after = read_snapshot(db, "TEST")

    assert after.quality == "quarantined"
    assert after.digest == before.digest


def test_interrupted_refresh_not_fresh(db):
    begin_refresh(db, "TEST", END)

    with connect(db) as conn:
        assert not refresh_is_current(
            conn, "TEST", END
        )

    assert status(db).state == "refreshing"


def test_superseded_attempt_rejected(db):
    first = begin_refresh(db, "TEST", END)
    second = begin_refresh(db, "TEST", END)

    assert second == first + 1

    with pytest.raises(
        RuntimeError, match="superseded"
    ):
        finish_refresh(
            db, "TEST", END, first,
            success=False,
            reason="old_attempt",
        )

    assert status(db).attempt_id == second
    assert status(db).state == "refreshing"


def test_cannot_mark_stale_cache_fresh(db):
    attempt = begin_refresh(db, "TEST", END)

    with pytest.raises(
        ValueError, match="cache_session_not_current"
    ):
        finish_refresh(
            db, "TEST", END, attempt,
            success=True,
            reason="invalid_success",
        )

    assert status(db).state != "fresh"


def test_previous_session_not_current(db):
    run(db, FakeProvider(bars()))

    with connect(db) as conn:
        assert not refresh_is_current(
            conn, "TEST", date(2025, 3, 12)
        )


def test_session_regression_rejected(db):
    begin_refresh(db, "TEST", END)

    with pytest.raises(
        ValueError, match="session_regression"
    ):
        begin_refresh(
            db, "TEST", date(2025, 3, 10)
        )


def test_superseded_refresh_cannot_write_bars(db):
    before = read_snapshot(db, "TEST")

    class SupersededProvider(FakeProvider):
        def fetch_daily_bars(self, *args):
            result = super().fetch_daily_bars(*args)

            begin_refresh(db, "TEST", END)

            return result

    with pytest.raises(
        RuntimeError, match="superseded"
    ):
        run(db, SupersededProvider(bars()))

    after = read_snapshot(db, "TEST")

    assert after.digest == before.digest
    assert status(db).attempt_id == 2
    assert status(db).state == "refreshing"


def test_superseded_refresh_cannot_quarantine(db):
    before = read_snapshot(db, "TEST")

    class SupersededProvider(FakeProvider):
        def fetch_daily_bars(self, *args):
            result = super().fetch_daily_bars(*args)

            begin_refresh(db, "TEST", END)

            return result

    with pytest.raises(
        RuntimeError, match="superseded"
    ):
        run(
            db,
            SupersededProvider(rescale(bars(), 4))
        )

    after = read_snapshot(db, "TEST")

    assert after.digest == before.digest
    assert after.quality == before.quality
    assert status(db).attempt_id == 2


def test_new_owner_can_complete_refresh(db):
    begin_refresh(db, "TEST", END)

    outcome = run(db, FakeProvider(bars()))

    assert outcome.result.bars_written == 2
    assert status(db).attempt_id == 2
    assert status(db).state == "fresh"

"""Strict trading-session and freshness regression tests."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.data import calendar as exchange

from app.data.session_integrity import (
    CalendarUnavailable,
    SessionIntegrityError,
    completed_session,
    expected_sessions,
    is_history_fresh,
    strict_schedule,
    validate_session_coverage,
)


ET = ZoneInfo("America/New_York")


def frame(*dates):
    return pd.DataFrame(
        {"close": [100.0] * len(dates)},
        index=pd.to_datetime(list(dates)),
    )


def at(y, m, d, hour, minute=0):
    return datetime(y, m, d, hour, minute, tzinfo=ET)


def test_normal_close_before_settlement():
    assert completed_session(
        at(2025, 3, 4, 16, 10)
    ) == date(2025, 3, 3)


def test_normal_close_after_settlement():
    assert completed_session(
        at(2025, 3, 4, 16, 15)
    ) == date(2025, 3, 4)


def test_market_hours_exclude_today():
    assert completed_session(
        at(2025, 3, 4, 12)
    ) == date(2025, 3, 3)


def test_weekend():
    assert completed_session(
        at(2025, 3, 8, 12)
    ) == date(2025, 3, 7)


def test_holiday():
    assert completed_session(
        at(2025, 12, 25, 17)
    ) == date(2025, 12, 24)


def test_early_close_before_settlement():
    assert completed_session(
        at(2025, 11, 28, 13, 10)
    ) == date(2025, 11, 26)


def test_early_close_after_settlement():
    assert completed_session(
        at(2025, 11, 28, 13, 15)
    ) == date(2025, 11, 28)


def test_daylight_saving_close():
    assert completed_session(
        at(2025, 7, 7, 16, 15)
    ) == date(2025, 7, 7)


def test_national_day_of_mourning():
    sessions = expected_sessions(
        date(2025, 1, 8),
        date(2025, 1, 10),
    )

    assert sessions == (
        date(2025, 1, 8),
        date(2025, 1, 10),
    )


def test_naive_time_rejected():
    with pytest.raises(ValueError):
        completed_session(
            datetime(2025, 3, 4, 17)
        )


def test_negative_buffer_rejected():
    with pytest.raises(ValueError):
        completed_session(
            at(2025, 3, 4, 17),
            settlement_minutes=-1,
        )


def test_complete_history():
    validate_session_coverage(
        frame("2025-11-26", "2025-11-28"),
        date(2025, 11, 26),
        date(2025, 11, 28),
    )


def test_missing_middle_session():
    with pytest.raises(
        SessionIntegrityError,
        match="missing_sessions",
    ):
        validate_session_coverage(
            frame("2025-03-03", "2025-03-05"),
            date(2025, 3, 3),
            date(2025, 3, 5),
        )


def test_missing_latest_session():
    with pytest.raises(
        SessionIntegrityError,
        match="missing_sessions",
    ):
        validate_session_coverage(
            frame("2025-03-03"),
            date(2025, 3, 3),
            date(2025, 3, 4),
        )


def test_holiday_bar_rejected():
    with pytest.raises(
        SessionIntegrityError,
        match="unexpected_sessions",
    ):
        validate_session_coverage(
            frame(
                "2025-11-26",
                "2025-11-27",
                "2025-11-28",
            ),
            date(2025, 11, 26),
            date(2025, 11, 28),
        )


def test_future_bar_rejected():
    with pytest.raises(
        SessionIntegrityError,
        match="outside_requested_range",
    ):
        validate_session_coverage(
            frame("2025-03-03", "2025-03-04"),
            date(2025, 3, 3),
            date(2025, 3, 3),
        )


def test_initial_listing_allowed():
    validate_session_coverage(
        frame("2025-03-05", "2025-03-06"),
        date(2025, 3, 3),
        date(2025, 3, 6),
        allow_initial_listing=True,
    )


def test_initial_listing_internal_gap_rejected():
    with pytest.raises(SessionIntegrityError):
        validate_session_coverage(
            frame("2025-03-04", "2025-03-06"),
            date(2025, 3, 3),
            date(2025, 3, 6),
            allow_initial_listing=True,
        )


def test_empty_response_rejected():
    with pytest.raises(SessionIntegrityError):
        validate_session_coverage(
            frame(),
            date(2025, 3, 3),
            date(2025, 3, 4),
        )


def test_duplicate_session_rejected():
    with pytest.raises(SessionIntegrityError):
        validate_session_coverage(
            frame("2025-03-03", "2025-03-03"),
            date(2025, 3, 3),
            date(2025, 3, 3),
        )


def test_freshness():
    df = frame("2025-03-03", "2025-03-04")

    assert is_history_fresh(df, date(2025, 3, 4))
    assert not is_history_fresh(df, date(2025, 3, 5))
    assert not is_history_fresh(df, date(2025, 3, 3))


def test_calendar_unavailable_fails_closed(monkeypatch):
    strict_schedule.cache_clear()

    monkeypatch.setattr(exchange, "_CAL", None)

    try:
        with pytest.raises(CalendarUnavailable):
            expected_sessions(
                date(2025, 3, 3),
                date(2025, 3, 4),
            )
    finally:
        strict_schedule.cache_clear()


def test_calendar_failure_fails_closed(monkeypatch):
    class BrokenCalendar:
        def schedule(self, **kwargs):
            raise RuntimeError("synthetic calendar failure")

    strict_schedule.cache_clear()

    monkeypatch.setattr(
        exchange, "_CAL", BrokenCalendar()
    )

    try:
        with pytest.raises(CalendarUnavailable):
            expected_sessions(
                date(2025, 3, 3),
                date(2025, 3, 4),
            )
    finally:
        strict_schedule.cache_clear()

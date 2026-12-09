"""Strict exchange-session validation for historical ingestion.

Unlike the general scheduling calendar, this module does
not fall back to approximate holiday information.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd

from app.data import calendar as exchange


EXCHANGE_TZ = ZoneInfo("America/New_York")

# Verified exceptional NYSE closures.
# Source: ICE official announcement, December 30, 2024.
# National Day of Mourning honoring President Jimmy Carter.
VERIFIED_EXCEPTIONAL_CLOSURES = {
    date(2025, 1, 9): "National Day of Mourning",
}


# Allow daily bars time to settle after the regular close.
DEFAULT_SETTLEMENT_MINUTES = 15


class CalendarUnavailable(RuntimeError):
    pass


class SessionIntegrityError(ValueError):
    pass


@lru_cache(maxsize=128)
def strict_schedule(start: date, end: date):
    if start > end:
        raise SessionIntegrityError("inverted_session_range")

    if exchange._CAL is None:
        raise CalendarUnavailable("authoritative_calendar_missing")

    try:
        schedule = exchange._CAL.schedule(
            start_date=start,
            end_date=end,
        )
    except Exception as exc:
        raise CalendarUnavailable(
            "authoritative_calendar_failed"
        ) from exc

    if "market_close" not in schedule.columns:
        raise CalendarUnavailable("market_close_missing")

    if not schedule.index.is_unique:
        raise CalendarUnavailable("duplicate_calendar_sessions")

    if not schedule.index.is_monotonic_increasing:
        raise CalendarUnavailable("unsorted_calendar_sessions")

    return tuple(
        (
            pd.Timestamp(session).date(),
            pd.Timestamp(row["market_close"]),
        )
        for session, row in schedule.iterrows()
        if pd.Timestamp(session).date()
        not in VERIFIED_EXCEPTIONAL_CLOSURES
    )


def completed_session(
    now: datetime,
    settlement_minutes: int = DEFAULT_SETTLEMENT_MINUTES,
) -> date:
    """Latest session whose scheduled close plus buffer has passed."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("timezone_aware_now_required")

    if settlement_minutes < 0:
        raise ValueError("negative_settlement_buffer")

    local_date = now.astimezone(EXCHANGE_TZ).date()

    schedule = strict_schedule(
        local_date - timedelta(days=30),
        local_date,
    )

    cutoff = pd.Timestamp(now)

    completed = [
        session
        for session, close in schedule
        if close + pd.Timedelta(
            minutes=settlement_minutes
        ) <= cutoff
    ]

    if not completed:
        raise CalendarUnavailable("no_completed_session")

    return completed[-1]


def expected_sessions(start: date, end: date) -> tuple[date, ...]:
    return tuple(
        session
        for session, _ in strict_schedule(start, end)
    )


def validate_session_coverage(
    df: pd.DataFrame,
    start: date,
    end: date,
    *,
    allow_initial_listing: bool = False,
) -> None:
    """Require all expected exchange sessions in the requested range.

    Newly listed securities may begin after the requested
    start, but must have continuous coverage from their first
    returned session through the requested end.
    """

    if start > end:
        raise SessionIntegrityError("inverted_session_range")

    if df is None or df.empty:
        raise SessionIntegrityError("empty_session_history")

    if not isinstance(df.index, pd.DatetimeIndex):
        raise SessionIntegrityError("invalid_session_index")

    if df.index.hasnans or not df.index.is_unique:
        raise SessionIntegrityError("invalid_or_duplicate_sessions")

    if not df.index.is_monotonic_increasing:
        raise SessionIntegrityError("unsorted_sessions")

    if df.index.tz is not None:
        raise SessionIntegrityError("timezone_aware_bar_dates")

    if not df.index.equals(df.index.normalize()):
        raise SessionIntegrityError("non_daily_sessions")

    actual = tuple(ts.date() for ts in df.index)

    if actual[0] < start or actual[-1] > end:
        raise SessionIntegrityError("bars_outside_requested_range")

    effective_start = (
        actual[0] if allow_initial_listing else start
    )

    expected = set(
        expected_sessions(effective_start, end)
    )

    observed = set(actual)

    unexpected = sorted(observed - expected)

    if unexpected:
        raise SessionIntegrityError(
            f"unexpected_sessions:{unexpected}"
        )

    missing = sorted(expected - observed)

    if missing:
        raise SessionIntegrityError(
            f"missing_sessions:{missing}"
        )


def is_history_fresh(
    df: pd.DataFrame,
    required_session: date,
) -> bool:
    if df is None or df.empty:
        return False

    if not isinstance(df.index, pd.DatetimeIndex):
        return False

    if df.index.hasnans:
        return False

    if not df.index.is_unique:
        return False

    if not df.index.is_monotonic_increasing:
        return False

    return df.index[-1].date() == required_session

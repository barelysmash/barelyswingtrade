"""
NYSE exchange calendar.

Uses pandas_market_calendars for accurate holidays and early closes.
Includes a hand-rolled fallback list so the calendar still works if
the dependency is missing or broken.

API:
  - is_market_open(date) -> bool
  - is_early_close(date) -> bool
  - next_trading_day(date) -> date
  - previous_trading_day(date) -> date
  - trading_days_between(start, end) -> list[date]
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from functools import lru_cache

log = logging.getLogger("barelyswingtrade.calendar")


# Hand-rolled fallback. Covers 2024-2027 NYSE full closures.
# Source: NYSE official calendar (nyse.com/markets/hours-calendars).
# These don't include weekends or early closes; the calling code filters
# weekends separately. Used only when pandas_market_calendars is unavailable.
_FALLBACK_HOLIDAYS_FULL_CLOSE: set[date] = {
    # 2024
    date(2024, 1, 1),   # New Year's Day
    date(2024, 1, 15),  # MLK Day
    date(2024, 2, 19),  # Presidents Day
    date(2024, 3, 29),  # Good Friday
    date(2024, 5, 27),  # Memorial Day
    date(2024, 6, 19),  # Juneteenth
    date(2024, 7, 4),   # Independence Day
    date(2024, 9, 2),   # Labor Day
    date(2024, 11, 28), # Thanksgiving
    date(2024, 12, 25), # Christmas
    # 2025
    date(2025, 1, 1),
    date(2025, 1, 9),   # National Day of Mourning (Jimmy Carter)
    date(2025, 1, 20),  # MLK Day
    date(2025, 2, 17),
    date(2025, 4, 18),
    date(2025, 5, 26),
    date(2025, 6, 19),
    date(2025, 7, 4),
    date(2025, 9, 1),
    date(2025, 11, 27),
    date(2025, 12, 25),
    # 2026
    date(2026, 1, 1),
    date(2026, 1, 19),
    date(2026, 2, 16),
    date(2026, 4, 3),
    date(2026, 5, 25),
    date(2026, 6, 19),
    date(2026, 7, 3),   # July 4 falls Saturday; observed Friday
    date(2026, 9, 7),
    date(2026, 11, 26),
    date(2026, 12, 25),
    # 2027
    date(2027, 1, 1),
    date(2027, 1, 18),
    date(2027, 2, 15),
    date(2027, 3, 26),
    date(2027, 5, 31),
    date(2027, 6, 18),  # June 19 falls Saturday; observed Friday
    date(2027, 7, 5),   # July 4 falls Sunday; observed Monday
    date(2027, 9, 6),
    date(2027, 11, 25),
    date(2027, 12, 24), # Christmas Day Friday; observed
}


def _try_pmc():
    """Return a pandas_market_calendars 'NYSE' calendar instance, or None."""
    try:
        import pandas_market_calendars as mcal
        return mcal.get_calendar("NYSE")
    except Exception as exc:  # noqa: BLE001
        log.warning("pandas_market_calendars unavailable, using fallback: %s", exc)
        return None


_CAL = _try_pmc()


def is_market_open(d: date) -> bool:
    """True if NYSE is open for full or partial session on date d."""
    if d.weekday() >= 5:  # Sat, Sun
        return False
    if _CAL is not None:
        try:
            sched = _CAL.schedule(start_date=d, end_date=d)
            return len(sched) > 0
        except Exception as exc:  # noqa: BLE001
            log.warning("pandas_market_calendars failure, falling back: %s", exc)
    # Fallback
    return d not in _FALLBACK_HOLIDAYS_FULL_CLOSE


def is_early_close(d: date) -> bool:
    """True if NYSE closes early on date d (typically 1pm ET).

    Returns False if the calendar dependency is unavailable - we can't
    detect early closes from the fallback. This isn't critical for swing
    trading on daily bars but matters when premarket/midday scans want to
    know how to interpret the "regular market" window.
    """
    if not is_market_open(d):
        return False
    if _CAL is None:
        return False
    try:
        sched = _CAL.schedule(start_date=d, end_date=d)
        if sched.empty:
            return False
        # An early close means market_close < 4pm ET (20:00 UTC).
        market_close = sched.iloc[0]["market_close"]
        # market_close is a tz-aware Timestamp in UTC
        return market_close.hour < 20
    except Exception:  # noqa: BLE001
        return False


@lru_cache(maxsize=4096)
def next_trading_day(d: date) -> date:
    """Next trading day strictly after d."""
    cur = d + timedelta(days=1)
    # Cap the search at ~14 days to avoid infinite loops on bad data
    for _ in range(14):
        if is_market_open(cur):
            return cur
        cur += timedelta(days=1)
    raise RuntimeError(f"no trading day found within 14 days after {d}")


@lru_cache(maxsize=4096)
def previous_trading_day(d: date) -> date:
    """Previous trading day strictly before d."""
    cur = d - timedelta(days=1)
    for _ in range(14):
        if is_market_open(cur):
            return cur
        cur -= timedelta(days=1)
    raise RuntimeError(f"no trading day found within 14 days before {d}")


def trading_days_between(start: date, end: date) -> list[date]:
    """All trading days in [start, end] inclusive."""
    if start > end:
        return []
    out = []
    cur = start
    while cur <= end:
        if is_market_open(cur):
            out.append(cur)
        cur += timedelta(days=1)
    return out
# ============================================================
# ADD THIS to app/data/calendar.py  (after previous_trading_day,
# before trading_days_between — anywhere at module level is fine).
# It reuses next_trading_day() and is_market_open() already defined
# above it, so it inherits the pandas_market_calendars accuracy and
# the hand-rolled fallback automatically.
# ============================================================

def is_sunday_before_trading_week(d: date) -> bool:
    """True if d is a Sunday and a trading day falls within the next 3 days.

    Used to gate the Sunday-evening 'week ahead' alert: we only want it to
    fire when there's an actual trading week to plan for. We deliberately do
    NOT require Monday specifically — if Monday is a holiday (e.g. MLK,
    Presidents' Day) but Tuesday trades, we still want the alert. The 3-day
    window covers Mon/Tue/Wed, which is comfortably enough for any real
    holiday configuration on the NYSE calendar.
    """
    if d.weekday() != 6:  # Monday=0 ... Sunday=6
        return False
    next_day = next_trading_day(d)
    return (next_day - d).days <= 3

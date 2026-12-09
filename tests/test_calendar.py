"""Tests for NYSE calendar behavior."""
from datetime import date

from app.data.calendar import (
    is_market_open,
    next_trading_day,
    previous_trading_day,
    trading_days_between,
)


def test_weekends_closed():
    # 2025-01-04 is a Saturday, 2025-01-05 is a Sunday
    assert not is_market_open(date(2025, 1, 4))
    assert not is_market_open(date(2025, 1, 5))


def test_known_holidays_closed():
    # New Year's Day 2025 (Wed)
    assert not is_market_open(date(2025, 1, 1))
    # Christmas 2025 (Thu)
    assert not is_market_open(date(2025, 12, 25))
    # Independence Day 2025 (Fri)
    assert not is_market_open(date(2025, 7, 4))


def test_normal_trading_days_open():
    # Mon Jan 6 2025 - first Monday of normal trading
    assert is_market_open(date(2025, 1, 6))
    # Tuesday Mar 4 2025
    assert is_market_open(date(2025, 3, 4))


def test_next_trading_day_skips_weekend():
    # Friday -> Monday
    friday = date(2025, 1, 10)
    assert next_trading_day(friday) == date(2025, 1, 13)


def test_next_trading_day_skips_holiday():
    # Dec 24, 2024 (Tue) -> next is Dec 26 (Thu); Dec 25 is Christmas
    assert next_trading_day(date(2024, 12, 24)) == date(2024, 12, 26)


def test_previous_trading_day_skips_weekend():
    # Monday -> Friday
    monday = date(2025, 1, 13)
    assert previous_trading_day(monday) == date(2025, 1, 10)


def test_trading_days_between_normal_week():
    # Mon Mar 3 - Fri Mar 7, 2025: 5 days (no holidays)
    days = trading_days_between(date(2025, 3, 3), date(2025, 3, 7))
    assert len(days) == 5


def test_trading_days_between_with_holiday():
    # Jan 16-22, 2025: Thu Fri (Mon = MLK holiday) Tue Wed = 4 days
    days = trading_days_between(date(2025, 1, 16), date(2025, 1, 22))
    assert len(days) == 4
    assert date(2025, 1, 20) not in days  # MLK Day


def test_trading_days_between_inverted_range():
    days = trading_days_between(date(2025, 1, 10), date(2025, 1, 6))
    assert days == []

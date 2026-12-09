from datetime import date, timedelta

import pytest

from app.data.market_performance import (
    calculate_performance,
    valid_price,
)


@pytest.fixture
def sample():
    sessions = []
    day = date(2025, 9, 1)

    while len(sessions) < 100:
        if day.weekday() < 5:
            sessions.append(day.isoformat())
        day += timedelta(days=1)

    bars = {
        d: {"close": 100.0 + i, "adjusted": 1}
        for i, d in enumerate(sessions)
    }

    return bars, sessions


@pytest.mark.parametrize("period,offset", [
    ("1d", 1),
    ("5d", 5),
    ("1m", 21),
    ("3m", 63),
])
def test_period_returns(sample, period, offset):
    bars, sessions = sample
    result = calculate_performance(bars, sessions)

    expected = (199 / (199 - offset) - 1) * 100

    assert result["returns"][period] == pytest.approx(
        expected, abs=0.0001
    )


def test_ytd(sample):
    bars, sessions = sample
    result = calculate_performance(bars, sessions)

    previous = max(d for d in sessions if d < "2026-01-01")
    expected = (199 / bars[previous]["close"] - 1) * 100

    assert result["returns"]["ytd"] == pytest.approx(
        expected, abs=0.0001
    )


def test_recent_ipo(sample):
    bars, sessions = sample
    bars = {d: bars[d] for d in sessions[-11:]}

    result = calculate_performance(bars, sessions)

    assert result["returns"]["1d"] is not None
    assert result["returns"]["5d"] is not None
    assert result["returns"]["1m"] is None
    assert result["returns"]["3m"] is None
    assert result["returns"]["ytd"] is None


def test_missing_latest_session(sample):
    bars, sessions = sample
    del bars[sessions[-1]]

    result = calculate_performance(bars, sessions)

    assert result["price"] is None
    assert all(v is None for v in result["returns"].values())
    assert "missing_latest_session" in result["quality_flags"]


def test_missing_intermediate_session(sample):
    bars, sessions = sample
    del bars[sessions[-4]]

    result = calculate_performance(bars, sessions)

    assert result["returns"]["1d"] is not None
    assert result["returns"]["5d"] is None


def test_adjustment_mismatch(sample):
    bars, sessions = sample
    bars[sessions[-3]]["adjusted"] = 0

    result = calculate_performance(bars, sessions)

    assert result["returns"]["1d"] is not None
    assert result["returns"]["5d"] is None
    assert "5d_adjustment_mismatch" in result["quality_flags"]


def test_latest_adjustment_mismatch(sample):
    bars, sessions = sample
    bars[sessions[-1]]["adjusted"] = 0

    result = calculate_performance(bars, sessions)

    assert result["price"] is None
    assert all(v is None for v in result["returns"].values())


@pytest.mark.parametrize("value", [
    None, 0, -1, float("nan"),
    float("inf"), float("-inf"),
])
def test_invalid_price(value):
    assert not valid_price(value)


def test_invalid_historical_price(sample):
    bars, sessions = sample
    bars[sessions[-3]]["close"] = 0

    result = calculate_performance(bars, sessions)

    assert result["returns"]["1d"] is not None
    assert result["returns"]["5d"] is None


def test_empty_sessions():
    result = calculate_performance({}, [])

    assert result["price"] is None
    assert "no_sessions" in result["quality_flags"]


def test_unsorted_sessions(sample):
    bars, sessions = sample

    with pytest.raises(ValueError):
        calculate_performance(bars, sessions[::-1])


def test_duplicate_sessions(sample):
    bars, sessions = sample

    with pytest.raises(ValueError):
        calculate_performance(
            bars, sessions + [sessions[-1]]
        )


def test_negative_return(sample):
    bars, sessions = sample
    bars[sessions[-1]]["close"] = 100.0

    result = calculate_performance(bars, sessions)

    assert result["returns"]["1d"] < 0


def test_flat_return(sample):
    bars, sessions = sample
    bars[sessions[-1]]["close"] = bars[sessions[-2]]["close"]

    result = calculate_performance(bars, sessions)

    assert result["returns"]["1d"] == 0.0

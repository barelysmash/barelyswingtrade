"""Tests for OHLCV cache operations."""
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from app.data.cache import (
    all_cached_symbols,
    bar_count,
    cache_summary,
    latest_bar_date,
    load_bars,
    upsert_bars,
)
from app.data.database import connect, init_db


@pytest.fixture
def tmp_db(tmp_path: Path) -> Path:
    db = tmp_path / "test.db"
    init_db(db)
    return db


def _sample_df(dates: list[str]) -> pd.DataFrame:
    n = len(dates)
    return pd.DataFrame(
        {
            "open":   [100.0 + i for i in range(n)],
            "high":   [101.0 + i for i in range(n)],
            "low":    [ 99.0 + i for i in range(n)],
            "close":  [100.5 + i for i in range(n)],
            "volume": [1_000_000 + i * 1000 for i in range(n)],
        },
        index=pd.to_datetime(dates),
    )


def test_upsert_inserts_new_bars(tmp_db: Path):
    df = _sample_df(["2024-01-02", "2024-01-03", "2024-01-04"])
    with connect(tmp_db) as conn:
        n = upsert_bars(conn, "TEST", df)
    assert n == 3
    with connect(tmp_db) as conn:
        assert bar_count(conn, "TEST") == 3


def test_upsert_replaces_existing_bars(tmp_db: Path):
    """Upsert is idempotent and overwrites on conflict."""
    df1 = _sample_df(["2024-01-02"])
    with connect(tmp_db) as conn:
        upsert_bars(conn, "TEST", df1)

    # Same date, different values
    df2 = pd.DataFrame(
        {"open": [200.0], "high": [201.0], "low": [199.0],
         "close": [200.5], "volume": [2_000_000]},
        index=pd.to_datetime(["2024-01-02"]),
    )
    with connect(tmp_db) as conn:
        upsert_bars(conn, "TEST", df2)
        loaded = load_bars(conn, "TEST")

    assert len(loaded) == 1
    assert loaded["close"].iloc[0] == 200.5


def test_upsert_rejects_df_missing_columns(tmp_db: Path):
    bad = pd.DataFrame({"close": [100.0]}, index=pd.to_datetime(["2024-01-02"]))
    with connect(tmp_db) as conn:
        with pytest.raises(ValueError):
            upsert_bars(conn, "TEST", bad)


def test_upsert_empty_df_is_noop(tmp_db: Path):
    empty = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    with connect(tmp_db) as conn:
        n = upsert_bars(conn, "TEST", empty)
    assert n == 0


def test_load_bars_returns_sorted_dataframe(tmp_db: Path):
    df = _sample_df(["2024-01-04", "2024-01-02", "2024-01-03"])  # out of order
    with connect(tmp_db) as conn:
        upsert_bars(conn, "TEST", df)
        loaded = load_bars(conn, "TEST")
    assert loaded.index.is_monotonic_increasing
    assert list(loaded.columns) == ["open", "high", "low", "close", "volume"]


def test_load_bars_filters_by_date_range(tmp_db: Path):
    df = _sample_df(["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"])
    with connect(tmp_db) as conn:
        upsert_bars(conn, "TEST", df)
        partial = load_bars(conn, "TEST", start="2024-01-03", end="2024-01-04")
    assert len(partial) == 2


def test_load_bars_empty_returns_correct_shape(tmp_db: Path):
    with connect(tmp_db) as conn:
        result = load_bars(conn, "NEVER_INSERTED")
    assert result.empty
    assert list(result.columns) == ["open", "high", "low", "close", "volume"]


def test_latest_bar_date(tmp_db: Path):
    df = _sample_df(["2024-01-02", "2024-01-03"])
    with connect(tmp_db) as conn:
        upsert_bars(conn, "TEST", df)
        assert latest_bar_date(conn, "TEST") == "2024-01-03"
        assert latest_bar_date(conn, "NEVER") is None


def test_all_cached_symbols(tmp_db: Path):
    df = _sample_df(["2024-01-02"])
    with connect(tmp_db) as conn:
        upsert_bars(conn, "AAA", df)
        upsert_bars(conn, "BBB", df)
        upsert_bars(conn, "CCC", df)
        assert all_cached_symbols(conn) == ["AAA", "BBB", "CCC"]


def test_cache_summary(tmp_db: Path):
    df1 = _sample_df(["2024-01-02", "2024-01-03"])
    df2 = _sample_df(["2024-02-01"])
    with connect(tmp_db) as conn:
        upsert_bars(conn, "AAA", df1)
        upsert_bars(conn, "BBB", df2)
        summary = cache_summary(conn)
    assert summary["total_bars"] == 3
    assert summary["symbols_with_data"] == 2
    assert summary["date_range"] == ("2024-01-02", "2024-02-01")


def test_load_bars_accepts_date_objects(tmp_db: Path):
    """start/end can be date objects, not just strings."""
    df = _sample_df(["2024-01-02", "2024-01-03", "2024-01-04"])
    with connect(tmp_db) as conn:
        upsert_bars(conn, "TEST", df)
        result = load_bars(conn, "TEST", start=date(2024, 1, 3), end=date(2024, 1, 4))
    assert len(result) == 2

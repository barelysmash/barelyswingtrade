"""Tests for the SQLite schema and connection helpers."""
import sqlite3
from pathlib import Path

import pytest

from app.data.database import connect, init_db, json_decode, json_encode


@pytest.fixture
def tmp_db(tmp_path: Path) -> Path:
    db = tmp_path / "test.db"
    init_db(db)
    return db


def test_init_db_creates_all_tables(tmp_db: Path):
    expected_tables = {
        "ohlcv", "vix_history", "scan_runs",
        "signals", "paper_positions", "paper_trades",
    }
    with sqlite3.connect(tmp_db) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    found = {r[0] for r in rows}
    assert expected_tables.issubset(found), \
        f"missing: {expected_tables - found}"


def test_init_db_idempotent(tmp_db: Path):
    # Running init_db a second time should not error
    init_db(tmp_db)
    init_db(tmp_db)
    # Verify we still have one ohlcv table, not duplicates
    with sqlite3.connect(tmp_db) as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='ohlcv'"
        ).fetchone()[0]
    assert n == 1


def test_connect_commits_on_success(tmp_db: Path):
    with connect(tmp_db) as conn:
        conn.execute(
            "INSERT INTO ohlcv (symbol, bar_date, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("TEST", "2024-01-02", 100.0, 101.0, 99.0, 100.5, 1_000_000),
        )
    # After context exit, the row should be visible
    with connect(tmp_db) as conn:
        row = conn.execute("SELECT * FROM ohlcv WHERE symbol='TEST'").fetchone()
    assert row is not None
    assert row["close"] == 100.5


def test_connect_rolls_back_on_exception(tmp_db: Path):
    with pytest.raises(RuntimeError):
        with connect(tmp_db) as conn:
            conn.execute(
                "INSERT INTO ohlcv (symbol, bar_date, open, high, low, close, volume) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("ROLLBACK", "2024-01-02", 100.0, 101.0, 99.0, 100.5, 1_000_000),
            )
            raise RuntimeError("simulated failure")
    with connect(tmp_db) as conn:
        row = conn.execute("SELECT * FROM ohlcv WHERE symbol='ROLLBACK'").fetchone()
    assert row is None


def test_ohlcv_primary_key_prevents_duplicates(tmp_db: Path):
    """Inserting same (symbol, bar_date) twice with INSERT should fail."""
    with connect(tmp_db) as conn:
        conn.execute(
            "INSERT INTO ohlcv (symbol, bar_date, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("DUP", "2024-01-02", 100.0, 101.0, 99.0, 100.5, 1_000_000),
        )
    with pytest.raises(sqlite3.IntegrityError):
        with connect(tmp_db) as conn:
            conn.execute(
                "INSERT INTO ohlcv (symbol, bar_date, open, high, low, close, volume) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("DUP", "2024-01-02", 200.0, 201.0, 199.0, 200.5, 2_000_000),
            )


def test_json_encode_decode_roundtrip():
    original = {"key": "value", "list": [1, 2, 3], "nested": {"a": "b"}}
    encoded = json_encode(original)
    decoded = json_decode(encoded)
    assert decoded == original


def test_json_decode_handles_none_and_empty():
    assert json_decode(None) is None
    assert json_decode("") is None

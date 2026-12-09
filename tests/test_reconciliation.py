"""Provider-free reconciliation tests."""

import sqlite3

import numpy as np
import pandas as pd
import pytest

from app.data.reconciliation import (
    assess_overlap,
    validate_history,
    validate_replacement,
    detect_split_candidate,
    ensure_schema,
    set_quality,
    quality_state,
    hold_active_positions,
    position_basis_held,
)


def history(n=10):
    x = np.arange(n, dtype=float) + 100

    return pd.DataFrame({
        "open": x,
        "high": x + 2,
        "low": x - 2,
        "close": x + 1,
        "volume": np.full(n, 10000.0),
    }, index=pd.bdate_range("2026-01-01", periods=n))


def rescale(df, ratio):
    out = df.copy()
    cols = ["open", "high", "low", "close"]
    out[cols] = out[cols] / ratio
    out["volume"] *= ratio
    return out


def test_normal_incremental_overlap():
    full = history(12)
    result = assess_overlap(full.iloc[:10], full.iloc[5:])
    assert result.accepted
    assert result.status == "consistent"


@pytest.mark.parametrize("ratio", [2, 3, 4, 8, 10])
def test_forward_split(ratio):
    cached = history()
    incoming = rescale(cached, ratio)
    result = assess_overlap(cached, incoming)
    assert result.requires_refresh
    assert result.split_candidate == ratio


@pytest.mark.parametrize("ratio", [0.5, 0.2, 0.1])
def test_reverse_split(ratio):
    cached = history()
    incoming = rescale(cached, ratio)
    result = assess_overlap(cached, incoming)
    assert result.requires_refresh
    assert result.split_candidate == ratio


def test_dividend_like_revision():
    cached = history()
    incoming = rescale(cached, 1.02)
    result = assess_overlap(cached, incoming)
    assert result.requires_refresh
    assert result.split_candidate is None


def test_nonuniform_revision():
    cached = history()
    incoming = cached.copy()
    incoming.iloc[5:, :4] *= 0.9
    result = assess_overlap(cached, incoming)
    assert result.requires_refresh
    assert result.reason == "nonuniform_historical_revision"


def test_genuine_large_market_move():
    cached = history(10)
    incoming = history(11)
    incoming.iloc[-1, :4] *= 0.5
    result = assess_overlap(cached, incoming)
    assert result.accepted


def test_missing_overlap():
    cached = history(10)
    incoming = history(11).iloc[-3:]
    assert assess_overlap(cached, incoming).status == "unresolved"


def test_empty_response():
    cached = history()
    assert assess_overlap(
        cached, cached.iloc[:0]
    ).status == "unresolved"


def test_initial_history():
    df = history()
    assert assess_overlap(df.iloc[:0], df).status == "initial"


def test_provider_regression():
    cached = history()
    assert assess_overlap(
        cached, cached.iloc[:-1]
    ).status == "unresolved"


def test_nan_rejected():
    df = history()
    df.iloc[0, 0] = np.nan
    with pytest.raises(ValueError):
        validate_history(df)


def test_invalid_high_rejected():
    df = history()
    df.iloc[0, 1] = 1
    with pytest.raises(ValueError):
        validate_history(df)


def test_duplicate_dates_rejected():
    df = history()
    with pytest.raises(ValueError):
        validate_history(pd.concat([df, df]))


def test_missing_replacement_dates():
    df = history()
    with pytest.raises(ValueError):
        validate_replacement(df, df.iloc[1:])


def test_complete_replacement():
    validate_replacement(history(10), history(12))


def test_split_candidates():
    assert detect_split_candidate(8.001) == 8
    assert detect_split_candidate(0.2001) == 0.2
    assert detect_split_candidate(1.02) is None


def test_quality_persists(tmp_path):
    path = tmp_path / "quality.db"

    with sqlite3.connect(path) as conn:
        ensure_schema(conn)
        assert quality_state(conn, "TEST") == "unknown"
        conn.execute("BEGIN")
        set_quality(conn, "TEST", "quarantined", "split")

    with sqlite3.connect(path) as conn:
        assert quality_state(conn, "TEST") == "quarantined"


def test_quality_rollback():
    conn = sqlite3.connect(":memory:")
    ensure_schema(conn)

    conn.execute("BEGIN")
    set_quality(conn, "TEST", "quarantined", "split")
    conn.rollback()

    assert quality_state(conn, "TEST") == "unknown"


def test_position_hold_survives_history_repair():
    conn = sqlite3.connect(":memory:")

    conn.execute("""
        CREATE TABLE paper_positions (
            position_id INTEGER PRIMARY KEY,
            symbol TEXT,
            status TEXT
        )
    """)

    conn.executemany(
        "INSERT INTO paper_positions VALUES (?,?,?)",
        [
            (1, "TEST", "pending"),
            (2, "TEST", "open"),
            (3, "TEST", "partial"),
            (4, "TEST", "closed"),
            (5, "OTHER", "open"),
        ],
    )

    conn.commit()
    conn.execute("BEGIN")

    set_quality(conn, "TEST", "quarantined", "split")
    assert hold_active_positions(conn, "TEST", "split") == 3

    set_quality(conn, "TEST", "verified", "history_repaired")
    conn.commit()

    assert quality_state(conn, "TEST") == "verified"

    for pid in (1, 2, 3):
        assert position_basis_held(conn, pid)

    for pid in (4, 5):
        assert not position_basis_held(conn, pid)


def test_position_hold_idempotent():
    conn = sqlite3.connect(":memory:")

    conn.execute("""
        CREATE TABLE paper_positions (
            position_id INTEGER PRIMARY KEY,
            symbol TEXT,
            status TEXT
        )
    """)

    conn.execute("""
        INSERT INTO paper_positions VALUES (1,'TEST','open')
    """)

    assert hold_active_positions(conn, "TEST", "split") == 1
    assert hold_active_positions(conn, "TEST", "split") == 0

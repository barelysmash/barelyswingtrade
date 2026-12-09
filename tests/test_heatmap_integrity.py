import json
from types import SimpleNamespace

import pandas as pd
import pytest

from app.data.database import connect, init_db
from app.data.cache import upsert_bars
from app.data.reconciliation import set_quality
from app.data.market_heatmap import build_heatmap


def symbol(ticker):
    return SimpleNamespace(
        ticker=ticker,
        sector=SimpleNamespace(value="technology"),
        tier=SimpleNamespace(value="core"),
        is_etf=False,
        enabled=True,
        is_tradeable=True,
    )


@pytest.fixture
def setup_heatmap(tmp_path):
    db = tmp_path / "heatmap.db"
    init_db(db)

    idx = pd.bdate_range(
        "2025-01-01", periods=250
    )

    close = [
        100.0 + i / 10 for i in range(len(idx))
    ]

    history = pd.DataFrame({
        "open": close,
        "high": [v + 1 for v in close],
        "low": [v - 1 for v in close],
        "close": close,
        "volume": [1000000.0] * len(idx),
    }, index=idx)

    history.index.name = "bar_date"

    with connect(db) as conn:
        for ticker in ("SPY", "TEST"):
            upsert_bars(conn, ticker, history)

    from app.data.refresh_quality import begin_refresh
    from tests.history_binding_fixtures import finish_fixture_refresh

    required = idx[-1].date()

    for ticker in ("SPY", "TEST"):
        attempt = begin_refresh(db, ticker, required)

        finish_fixture_refresh(
            db, ticker, required, attempt,
            success=True,
            reason="synthetic_validated_history",
        )

    caps = tmp_path / "caps.json"
    caps.write_text(json.dumps({"caps": {}}))

    return db, caps


@pytest.mark.parametrize("mode", [
    "normal",
    "symbol_quarantine",
    "benchmark_quarantine",
    "reported_cap",
])
def test_heatmap_integrity(setup_heatmap, mode):
    db, caps = setup_heatmap

    if mode != "normal":
        ticker = (
            "SPY" if mode == "benchmark_quarantine"
            else "TEST"
        )

        with connect(db) as conn:
            set_quality(
                conn, ticker,
                "quarantined", "synthetic_split",
            )

    if mode == "reported_cap":
        caps.write_text(json.dumps({
            "caps": {
                "TEST": {
                    "cap": 1000000000,
                    "source": "marketCap",
                }
            }
        }))

    result = build_heatmap(
        db, [symbol("TEST")], caps,
        required_session=pd.bdate_range(
            "2025-01-01", periods=250
        )[-1].date(),
    )

    assert result["schema_version"] == 2
    assert result["count"] == 1

    row = result["symbols"][0]

    if mode == "normal":
        assert row["price"] is not None
        assert row["returns"]["1d"] is not None
        assert row["cap_source"] == "dollar_volume_20d_proxy"
        return

    assert all(
        value is None
        for value in row["returns"].values()
    )

    assert all(
        value == 0
        for value in result["coverage"].values()
    )

    if mode == "benchmark_quarantine":
        assert "benchmark_quarantined" in row["quality_flags"]
        return

    assert row["price"] is None
    assert "history_quarantined" in row["quality_flags"]

    if mode == "reported_cap":
        assert row["cap"] == 1000000000
        assert row["cap_source"] == "reported_market_cap"
    else:
        assert row["cap"] is None
        assert row["cap_source"] == "unavailable"


def required_session():
    return pd.bdate_range(
        "2025-01-01", periods=250
    )[-1].date()


def read_heatmap(db, caps, required=None):
    return build_heatmap(
        db,
        [symbol("TEST")],
        caps,
        required_session=required or required_session(),
    )


def mutate_history(db, ticker):
    with connect(db) as conn:
        conn.execute("""
            UPDATE ohlcv
            SET volume=volume+1
            WHERE symbol=?
              AND bar_date=(
                  SELECT MIN(bar_date)
                  FROM ohlcv WHERE symbol=?
              )
        """, (ticker, ticker))


def test_bound_heatmap_reports_integrity(setup_heatmap):
    db, caps = setup_heatmap

    result = read_heatmap(db, caps)

    assert result["benchmark_integrity_ok"]
    assert result["integrity_coverage"] == 1

    row = result["symbols"][0]

    assert row["history_integrity_ok"]
    assert row["history_integrity_reasons"] == []
    assert row["returns"]["1d"] is not None


def test_mutated_symbol_history_is_suppressed(setup_heatmap):
    db, caps = setup_heatmap

    mutate_history(db, "TEST")

    result = read_heatmap(db, caps)
    row = result["symbols"][0]

    assert not row["history_integrity_ok"]
    assert "history_binding_digest_mismatch" in (
        row["quality_flags"]
    )
    assert row["price"] is None
    assert row["cap"] is None
    assert all(v is None for v in row["returns"].values())
    assert result["integrity_coverage"] == 0


def test_mutated_benchmark_suppresses_returns(setup_heatmap):
    db, caps = setup_heatmap

    mutate_history(db, "SPY")

    result = read_heatmap(db, caps)
    row = result["symbols"][0]

    assert not result["benchmark_integrity_ok"]
    assert result["as_of"] is None
    assert row["history_integrity_ok"]
    assert row["price"] is not None
    assert row["cap"] is None

    assert "benchmark_history_binding_digest_mismatch" in (
        row["quality_flags"]
    )

    assert all(v is None for v in row["returns"].values())


def test_missing_receipt_suppresses_history(setup_heatmap):
    db, caps = setup_heatmap

    with connect(db) as conn:
        conn.execute("""
            DELETE FROM history_bindings
            WHERE symbol='TEST'
        """)

    row = read_heatmap(db, caps)["symbols"][0]

    assert not row["history_integrity_ok"]
    assert "history_binding_missing" in row["quality_flags"]
    assert row["price"] is None


def test_refreshing_history_is_suppressed(setup_heatmap):
    from app.data.refresh_quality import begin_refresh

    db, caps = setup_heatmap

    begin_refresh(db, "TEST", required_session())

    row = read_heatmap(db, caps)["symbols"][0]

    assert not row["history_integrity_ok"]
    assert "refresh_refreshing" in row["quality_flags"]
    assert row["price"] is None


def test_stale_session_is_suppressed(setup_heatmap):
    from datetime import timedelta

    db, caps = setup_heatmap

    result = read_heatmap(
        db,
        caps,
        required_session() + timedelta(days=1),
    )

    row = result["symbols"][0]

    assert not result["benchmark_integrity_ok"]
    assert not row["history_integrity_ok"]
    assert row["price"] is None
    assert all(v is None for v in row["returns"].values())


def test_reported_cap_survives_digest_mismatch(setup_heatmap):
    db, caps = setup_heatmap

    caps.write_text(json.dumps({
        "caps": {
            "TEST": {
                "cap": 1000000000,
                "source": "marketCap",
            }
        }
    }))

    mutate_history(db, "TEST")

    row = read_heatmap(db, caps)["symbols"][0]

    assert not row["history_integrity_ok"]
    assert row["price"] is None
    assert row["cap"] == 1000000000
    assert row["cap_source"] == "reported_market_cap"


def test_heatmap_does_not_mutate_database(setup_heatmap):
    db, caps = setup_heatmap

    def snapshot():
        with connect(db) as conn:
            return tuple(conn.iterdump())

    before = snapshot()

    read_heatmap(db, caps)

    assert snapshot() == before

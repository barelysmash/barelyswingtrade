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
        db, [symbol("TEST")], caps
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

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.data import alpaca_client, alpaca_quotes
from app.data.database import connect, init_db
from app.data.cache import upsert_bars
from app.data.reconciliation import set_quality
from app.scan import premarket, midday
from app.scan.revalidation import ScanContext

from tests.test_guarded_refresh import bars, END, NOW
from tests.test_portfolio_integrity import (
    create_position, mark_fresh, portfolio_snapshot,
)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "intraday.db"
    init_db(path)
    with connect(path) as conn:
        upsert_bars(conn, "TEST", bars())

    for module in (premarket, midday):
        monkeypatch.setattr(
            module, "completed_session", lambda *a: END
        )
        monkeypatch.setattr(
            module, "run_signal_scan",
            lambda *a, **kw: ScanContext(
                scan_type="synthetic", as_of=END
            ),
        )
    return path


def quote(price, stale=False):
    return alpaca_quotes.Quote(
        symbol="TEST", price=price,
        source="alpaca_iex", timestamp=NOW,
        previous_close=100.0, day_change_pct=None,
        is_stale=stale, notes=[],
    )


@pytest.mark.parametrize("price", [25.0, 150.0, 95.0])
def test_premarket_advisory(db, monkeypatch, price):
    create_position(db)
    mark_fresh(db)
    monkeypatch.setattr(
        premarket, "fetch_quotes",
        lambda *a: {"TEST": quote(price)},
    )
    before = portfolio_snapshot(db)
    _, briefing = premarket.run_premarket(db, "late")
    assert portfolio_snapshot(db) == before
    assert "advisory-only" in briefing.lower()
    assert "## Cancellations" not in briefing


@pytest.mark.parametrize("stale", [False, True])
def test_premarket_wait(db, monkeypatch, stale):
    create_position(db)
    mark_fresh(db)
    if not stale:
        with connect(db) as conn:
            set_quality(
                conn, "TEST", "quarantined", "split"
            )
    monkeypatch.setattr(
        premarket, "fetch_quotes",
        lambda *a: {"TEST": quote(100, stale)},
    )
    before = portfolio_snapshot(db)
    _, briefing = premarket.run_premarket(db, "late")
    assert portfolio_snapshot(db) == before
    assert "WAIT" in briefing
    assert "ADVISORY: GO" not in briefing


@pytest.mark.parametrize("stale", [False, True])
def test_midday_integrity(db, monkeypatch, stale):
    create_position(db, opened=True)
    mark_fresh(db)
    if not stale:
        with connect(db) as conn:
            set_quality(
                conn, "TEST", "quarantined", "split"
            )
    monkeypatch.setattr(
        midday, "fetch_quotes",
        lambda *a: {"TEST": quote(25, stale)},
    )
    before = portfolio_snapshot(db)
    _, briefing = midday.run_midday(db)
    assert portfolio_snapshot(db) == before
    if stale:
        assert briefing is None
    else:
        assert "Data integrity hold" in briefing
        assert "within" not in briefing


@pytest.mark.parametrize("timestamp", [
    None, "invalid",
    datetime(2025, 3, 11, 12),
    NOW + timedelta(hours=1),
])
def test_invalid_timestamp(monkeypatch, timestamp):
    monkeypatch.setattr(
        alpaca_quotes, "_now_utc", lambda: NOW
    )
    monkeypatch.setattr(
        alpaca_client, "client_from_settings",
        lambda: SimpleNamespace(
            fetch_latest_trade=lambda *a: {
                "price": 100, "timestamp": timestamp,
            }
        ),
    )
    assert alpaca_quotes.fetch_quote("TEST") is None


@pytest.mark.parametrize("price", [
    float("nan"), float("inf"), -1, 0, None, "invalid",
])
def test_invalid_price(monkeypatch, price):
    monkeypatch.setattr(
        alpaca_client, "client_from_settings",
        lambda: SimpleNamespace(
            fetch_latest_trade=lambda *a: {
                "price": price, "timestamp": NOW,
            }
        ),
    )
    assert alpaca_quotes.fetch_quote("TEST") is None


def test_valid_quote(monkeypatch):
    monkeypatch.setattr(
        alpaca_quotes, "_now_utc", lambda: NOW
    )
    monkeypatch.setattr(
        alpaca_quotes, "_load_previous_close", lambda *a: 99
    )
    monkeypatch.setattr(
        alpaca_client, "client_from_settings",
        lambda: SimpleNamespace(
            fetch_latest_trade=lambda *a: {
                "price": 100, "timestamp": NOW,
            }
        ),
    )
    result = alpaca_quotes.fetch_quote("TEST")
    assert result is not None
    assert result.price == 100
    assert not result.is_stale

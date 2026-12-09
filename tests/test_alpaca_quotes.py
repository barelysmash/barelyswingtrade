"""Tests for Alpaca-based quote fetcher."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.data.alpaca_quotes import (
    Quote,
    circuit_breaker_state,
    fetch_quote,
    fetch_quotes,
    quote_summary_line,
    reset_circuit_breaker,
)


def test_quote_dataclass_shape():
    q = Quote(
        symbol="NVDA",
        price=150.0,
        source="alpaca_iex",
        timestamp=datetime.now(timezone.utc),
        previous_close=148.0,
        day_change_pct=1.35,
        is_stale=False,
        notes=[],
    )
    assert q.symbol == "NVDA"
    assert q.price == 150.0
    assert q.source == "alpaca_iex"


def test_reset_breaker_is_noop():
    """The breaker functions exist for API compatibility but are no-ops."""
    reset_circuit_breaker()
    state = circuit_breaker_state()
    assert state["tripped"] is False
    assert state["consecutive_failures"] == 0


def test_fetch_quote_returns_none_when_client_unavailable():
    """If Alpaca client construction fails, fetch_quote returns None."""
    with patch("app.data.alpaca_client.client_from_settings",
               side_effect=Exception("no auth")):
        result = fetch_quote("NVDA")
    assert result is None


def test_fetch_quote_returns_none_when_no_trade_data():
    """If Alpaca returns no trade, fetch_quote returns None."""
    mock_client = MagicMock()
    mock_client.fetch_latest_trade.return_value = None
    with patch("app.data.alpaca_client.client_from_settings",
               return_value=mock_client):
        result = fetch_quote("FAKE")
    assert result is None


def test_fetch_quote_returns_quote_on_success():
    """A successful Alpaca fetch should produce a populated Quote."""
    fake_ts = datetime.now(timezone.utc)
    mock_client = MagicMock()
    mock_client.fetch_latest_trade.return_value = {
        "price": 150.25,
        "timestamp": fake_ts,
    }
    # Mock the previous-close lookup to return None (no cache hit in tests)
    with patch("app.data.alpaca_client.client_from_settings",
               return_value=mock_client), \
         patch("app.data.alpaca_quotes._load_previous_close",
               return_value=148.0):
        q = fetch_quote("NVDA")
    assert q is not None
    assert q.price == 150.25
    assert q.source == "alpaca_iex"
    assert q.previous_close == 148.0
    assert q.day_change_pct is not None
    assert abs(q.day_change_pct - 1.52) < 0.01


def test_fetch_quote_marks_stale_for_old_trade():
    """A trade more than 60 minutes old should be flagged stale."""
    old_ts = datetime.now(timezone.utc) - timedelta(hours=3)
    mock_client = MagicMock()
    mock_client.fetch_latest_trade.return_value = {
        "price": 100.0,
        "timestamp": old_ts,
    }
    with patch("app.data.alpaca_client.client_from_settings",
               return_value=mock_client), \
         patch("app.data.alpaca_quotes._load_previous_close",
               return_value=99.0):
        q = fetch_quote("STALE_NAME")
    assert q is not None
    assert q.is_stale is True
    assert any("min old" in n for n in q.notes)


def test_fetch_quote_handles_exception_gracefully():
    mock_client = MagicMock()
    mock_client.fetch_latest_trade.side_effect = Exception("alpaca borked")
    with patch("app.data.alpaca_client.client_from_settings",
               return_value=mock_client):
        result = fetch_quote("ERROR")
    assert result is None


def test_fetch_quote_rejects_zero_price():
    mock_client = MagicMock()
    mock_client.fetch_latest_trade.return_value = {"price": 0.0,
                                                    "timestamp": datetime.now(timezone.utc)}
    with patch("app.data.alpaca_client.client_from_settings",
               return_value=mock_client):
        result = fetch_quote("ZERO")
    assert result is None


def test_fetch_quotes_returns_dict():
    """Multi-symbol fetch returns a dict keyed by symbol."""
    fake_ts = datetime.now(timezone.utc)
    def mock_trade(sym):
        if sym == "GOOD":
            return {"price": 100.0, "timestamp": fake_ts}
        return None

    mock_client = MagicMock()
    mock_client.fetch_latest_trade.side_effect = mock_trade
    with patch("app.data.alpaca_client.client_from_settings",
               return_value=mock_client), \
         patch("app.data.alpaca_quotes._load_previous_close",
               return_value=98.0):
        result = fetch_quotes(["GOOD", "BAD"])
    assert "GOOD" in result and result["GOOD"] is not None
    assert "BAD" in result and result["BAD"] is None


def test_quote_summary_line_none_handled():
    line = quote_summary_line(None)
    assert "no quote" in line.lower()


def test_quote_summary_line_includes_details():
    q = Quote(symbol="X", price=150.25, source="alpaca_iex",
              timestamp=datetime.now(timezone.utc),
              previous_close=148.0, day_change_pct=1.5,
              is_stale=False, notes=[])
    line = quote_summary_line(q)
    assert "150.25" in line
    assert "+1.50%" in line
    assert "alpaca_iex" in line


def test_quote_summary_line_flags_stale():
    q = Quote(symbol="X", price=100.0, source="alpaca_iex",
              timestamp=datetime.now(timezone.utc) - timedelta(hours=5),
              previous_close=100.0, day_change_pct=0.0,
              is_stale=True, notes=["latest trade is 300 min old"])
    line = quote_summary_line(q)
    assert "STALE" in line

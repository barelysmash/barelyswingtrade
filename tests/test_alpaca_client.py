"""Tests for the Alpaca client - mocked, no live API calls."""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from app.data.alpaca_client import AlpacaAuthError, AlpacaClient


def test_init_rejects_missing_credentials():
    with pytest.raises(AlpacaAuthError):
        AlpacaClient("", "")
    with pytest.raises(AlpacaAuthError):
        AlpacaClient("key", "")
    with pytest.raises(AlpacaAuthError):
        AlpacaClient("", "secret")


def _make_mock_bar(ts: datetime, close: float = 100.0):
    """Build a mock Alpaca Bar object."""
    bar = MagicMock()
    bar.timestamp = ts
    bar.open = close - 0.5
    bar.high = close + 1.0
    bar.low = close - 1.0
    bar.close = close
    bar.volume = 1_000_000
    return bar


def _make_mock_bars_response(symbol_to_bars: dict):
    """Build a mock get_stock_bars response."""
    resp = MagicMock()
    resp.data = symbol_to_bars
    return resp


def test_fetch_daily_bars_returns_correct_df_shape():
    """A successful fetch returns a properly-shaped DataFrame."""
    with patch("alpaca.data.historical.StockHistoricalDataClient") as MockClient:
        instance = MagicMock()
        MockClient.return_value = instance
        instance.get_stock_bars.return_value = _make_mock_bars_response({
            "NVDA": [
                _make_mock_bar(datetime(2024, 1, 2, tzinfo=timezone.utc), 100.0),
                _make_mock_bar(datetime(2024, 1, 3, tzinfo=timezone.utc), 101.0),
                _make_mock_bar(datetime(2024, 1, 4, tzinfo=timezone.utc), 102.0),
            ],
        })

        client = AlpacaClient("test_key", "test_secret")
        df = client.fetch_daily_bars("NVDA", date(2024, 1, 1), date(2024, 1, 5))

    assert len(df) == 3
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]
    assert df.index.name == "bar_date"
    assert df.index.is_monotonic_increasing


def test_fetch_daily_bars_empty_response_returns_empty_df():
    with patch("alpaca.data.historical.StockHistoricalDataClient") as MockClient:
        instance = MagicMock()
        MockClient.return_value = instance
        instance.get_stock_bars.return_value = _make_mock_bars_response({"FAKE": []})

        client = AlpacaClient("test_key", "test_secret")
        df = client.fetch_daily_bars("FAKE", date(2024, 1, 1))

    assert df.empty
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]


def test_fetch_daily_bars_batch_returns_per_symbol_dfs():
    with patch("alpaca.data.historical.StockHistoricalDataClient") as MockClient:
        instance = MagicMock()
        MockClient.return_value = instance
        instance.get_stock_bars.return_value = _make_mock_bars_response({
            "AAA": [_make_mock_bar(datetime(2024, 1, 2, tzinfo=timezone.utc), 100.0)],
            "BBB": [
                _make_mock_bar(datetime(2024, 1, 2, tzinfo=timezone.utc), 200.0),
                _make_mock_bar(datetime(2024, 1, 3, tzinfo=timezone.utc), 201.0),
            ],
        })

        client = AlpacaClient("test_key", "test_secret")
        result = client.fetch_daily_bars_batch(["AAA", "BBB"], date(2024, 1, 1))

    assert set(result.keys()) == {"AAA", "BBB"}
    assert len(result["AAA"]) == 1
    assert len(result["BBB"]) == 2


def test_auth_errors_are_re_raised_immediately():
    """401/403 errors don't get retried, they fail fast."""
    with patch("alpaca.data.historical.StockHistoricalDataClient") as MockClient:
        instance = MagicMock()
        MockClient.return_value = instance
        instance.get_stock_bars.side_effect = Exception("401 Unauthorized")

        client = AlpacaClient("bad_key", "bad_secret")
        # Should raise AlpacaAuthError on first call, not after retries
        with pytest.raises(AlpacaAuthError):
            client.fetch_daily_bars("NVDA", date(2024, 1, 1))


def test_transient_errors_get_retried():
    """Non-auth errors should retry."""
    with patch("alpaca.data.historical.StockHistoricalDataClient") as MockClient:
        instance = MagicMock()
        MockClient.return_value = instance
        # First two calls fail with a non-auth error, third succeeds
        instance.get_stock_bars.side_effect = [
            Exception("timeout"),
            Exception("server error"),
            _make_mock_bars_response({
                "NVDA": [_make_mock_bar(datetime(2024, 1, 2, tzinfo=timezone.utc), 100.0)],
            }),
        ]
        # Patch sleep so the test doesn't actually wait through backoff
        with patch("app.data.alpaca_client.time.sleep"):
            client = AlpacaClient("test_key", "test_secret")
            df = client.fetch_daily_bars("NVDA", date(2024, 1, 1))
        assert len(df) == 1
        assert instance.get_stock_bars.call_count == 3


def test_persistent_failures_raise_after_max_retries():
    from app.data.alpaca_client import AlpacaDataError

    with patch("alpaca.data.historical.StockHistoricalDataClient") as MockClient:
        instance = MagicMock()
        MockClient.return_value = instance
        instance.get_stock_bars.side_effect = Exception("server error")
        with patch("app.data.alpaca_client.time.sleep"):
            client = AlpacaClient("test_key", "test_secret")
            with pytest.raises(AlpacaDataError):
                client.fetch_daily_bars("NVDA", date(2024, 1, 1))

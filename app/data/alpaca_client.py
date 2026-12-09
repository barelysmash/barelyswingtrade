"""
Alpaca data client - thin wrapper around alpaca-py.

Responsibilities:
  - Authenticate with paper-trading keys from .env
  - Fetch daily OHLCV bars for a symbol or list of symbols
  - Fetch latest trade / quote for premarket revalidation
  - Handle retries on transient failures with exponential backoff
  - Respect free-tier rate limits (200 requests/minute)

Design notes:
  - We only use the data API; never the trading API. The system is decision-
    support, not execution.
  - The free tier returns IEX-only data (no SIP). For daily bars on liquid
    names this is fine; IEX volume is a fraction of total but EOD prices
    track within fractions of a percent of consolidated.
  - All methods return pandas DataFrames matching the cache layer's schema:
    DatetimeIndex 'bar_date', columns: open, high, low, close, volume.
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

import pandas as pd

log = logging.getLogger("barelyswingtrade.alpaca")

# Rate-limiting: free tier is 200 req/min. We pace ourselves at ~3 per second
# with a small jitter, well under the limit and gentle on the API.
_REQUEST_PACE_SECONDS = 0.35

# Retries: transient failures (timeouts, 5xx) get retried up to this many times
# with exponential backoff. Auth and 4xx errors fail fast.
_MAX_RETRIES = 3
_BACKOFF_BASE_SECONDS = 1.0


class AlpacaAuthError(RuntimeError):
    """Raised when credentials are missing or invalid."""


class AlpacaDataError(RuntimeError):
    """Raised on persistent data fetch failures."""


class AlpacaClient:
    """Thin Alpaca data client. Holds an alpaca-py StockHistoricalDataClient."""

    def __init__(self, api_key: str, api_secret: str):
        if not api_key or not api_secret:
            raise AlpacaAuthError(
                "Alpaca API key/secret not set. "
                "Edit backend/.env and set ALPACA_API_KEY and ALPACA_API_SECRET."
            )
        # Lazy-import alpaca-py so unit tests can run without it installed.
        from alpaca.data.historical import StockHistoricalDataClient

        self._client = StockHistoricalDataClient(api_key, api_secret)
        self._last_request_at = 0.0

    # --------------------------------------------------------------
    # Rate limiting + retry helpers
    # --------------------------------------------------------------
    def _pace(self) -> None:
        """Sleep just enough to keep us under the free-tier rate limit."""
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < _REQUEST_PACE_SECONDS:
            time.sleep(_REQUEST_PACE_SECONDS - elapsed)
        self._last_request_at = time.monotonic()

    def _retry(self, op_name: str, fn, *args, **kwargs):
        last_exc = None
        for attempt in range(_MAX_RETRIES):
            try:
                self._pace()
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - we re-categorize below
                msg = str(exc).lower()
                # Auth / permission failures - don't retry, raise clearly
                if any(s in msg for s in ("unauthorized", "forbidden", "invalid api key", "403", "401")):
                    raise AlpacaAuthError(f"{op_name} failed: {exc}") from exc
                last_exc = exc
                if attempt < _MAX_RETRIES - 1:
                    sleep_for = _BACKOFF_BASE_SECONDS * (2 ** attempt)
                    log.warning(
                        "%s attempt %d failed (%s), retrying in %.1fs",
                        op_name, attempt + 1, exc, sleep_for,
                    )
                    time.sleep(sleep_for)
        raise AlpacaDataError(f"{op_name} failed after {_MAX_RETRIES} retries: {last_exc}")

    # --------------------------------------------------------------
    # Daily bars
    # --------------------------------------------------------------
    def fetch_daily_bars(
        self,
        symbol: str,
        start: date,
        end: date | None = None,
    ) -> pd.DataFrame:
        """
        Fetch daily OHLCV bars for one symbol.

        `start` and `end` are date objects. `end` defaults to yesterday
        (to avoid SIP-restricted recent data on the free tier).
        Returns DataFrame with DatetimeIndex 'bar_date' and OHLCV columns.
        Returns empty DataFrame (not an error) if no bars available -
        common for recent IPOs or non-existent tickers.
        """
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        if end is None:
            # The free IEX tier cannot serve "today" until end-of-day; using
            # yesterday as the default end is both compatible and gives us
            # only fully-closed daily bars (which is all the strategy uses).
            end = date.today() - timedelta(days=1)

        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame.Day,
            start=datetime.combine(start, datetime.min.time()).replace(tzinfo=timezone.utc),
            end=datetime.combine(end, datetime.max.time()).replace(tzinfo=timezone.utc),
            adjustment="all",   # split + dividend adjusted
            feed=DataFeed.IEX,  # free tier: IEX feed only
        )

        bars = self._retry(
            f"fetch_daily_bars({symbol})",
            self._client.get_stock_bars,
            req,
        )
        return self._bars_to_df(bars, symbol)

    def fetch_daily_bars_batch(
        self,
        symbols: Iterable[str],
        start: date,
        end: date | None = None,
    ) -> dict[str, pd.DataFrame]:
        """
        Fetch daily bars for multiple symbols in one API call where possible.

        alpaca-py supports multi-symbol requests; we use that to cut request
        count substantially when seeding the cache.

        Returns dict mapping symbol -> DataFrame (empty DF for symbols with no data).
        """
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        symbols = list(symbols)
        if not symbols:
            return {}
        if end is None:
            end = date.today() - timedelta(days=1)

        req = StockBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=TimeFrame.Day,
            start=datetime.combine(start, datetime.min.time()).replace(tzinfo=timezone.utc),
            end=datetime.combine(end, datetime.max.time()).replace(tzinfo=timezone.utc),
            adjustment="all",
            feed=DataFeed.IEX,
        )
        bars = self._retry(
            f"fetch_daily_bars_batch(n={len(symbols)})",
            self._client.get_stock_bars,
            req,
        )

        result: dict[str, pd.DataFrame] = {}
        for sym in symbols:
            result[sym] = self._bars_to_df(bars, sym)
        return result

    # --------------------------------------------------------------
    # Latest quote (for premarket/midday revalidation)
    # --------------------------------------------------------------
    def fetch_latest_trade(self, symbol: str) -> dict | None:
        """
        Most recent trade for a symbol.

        Returns {'price': float, 'timestamp': datetime} or None if unavailable
        (e.g. extended hours when nothing has traded yet).
        """
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockLatestTradeRequest

        req = StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
        try:
            trades = self._retry(
                f"fetch_latest_trade({symbol})",
                self._client.get_stock_latest_trade,
                req,
            )
        except AlpacaDataError as exc:
            log.warning("latest trade unavailable for %s: %s", symbol, exc)
            return None
        trade = trades.get(symbol)
        if trade is None:
            return None
        return {
            "price": float(trade.price),
            "timestamp": trade.timestamp,
        }

    # --------------------------------------------------------------
    # Helpers
    # --------------------------------------------------------------
    @staticmethod
    def _bars_to_df(bars_response, symbol: str) -> pd.DataFrame:
        """Convert alpaca-py BarSet response to our standard DataFrame shape."""
        # alpaca-py returns either a dict {symbol: [Bar...]} or a similar wrapper
        bars_for_symbol = None
        if hasattr(bars_response, "data"):
            bars_for_symbol = bars_response.data.get(symbol, [])
        elif isinstance(bars_response, dict):
            bars_for_symbol = bars_response.get(symbol, [])
        else:
            bars_for_symbol = []

        if not bars_for_symbol:
            return pd.DataFrame(
                columns=["open", "high", "low", "close", "volume"],
                index=pd.DatetimeIndex([], name="bar_date"),
            )

        rows = []
        for bar in bars_for_symbol:
            ts = bar.timestamp
            # Normalize to date (drop time-of-day on daily bars)
            if hasattr(ts, "date"):
                ts = ts.date()
            rows.append({
                "bar_date": pd.Timestamp(ts),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": float(bar.volume),
            })
        df = pd.DataFrame(rows).set_index("bar_date").sort_index()
        # Deduplicate any same-date bars (shouldn't happen but be safe)
        df = df[~df.index.duplicated(keep="last")]
        return df


def client_from_settings() -> AlpacaClient:
    """Construct an AlpacaClient using the app config."""
    from app.config import get_settings

    settings = get_settings()
    return AlpacaClient(settings.alpaca_api_key, settings.alpaca_api_secret)

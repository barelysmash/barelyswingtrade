"""
Alpaca-sourced latest-trade quotes, with the same `Quote` interface
as the (now-removed) yfinance_quotes module.

Why this exists: the previous design used yfinance to get premarket
quotes, but Yahoo durably rate-limits our cloud-provider IP, making
yfinance unreliable. Alpaca's IEX feed provides recent trades via
`fetch_latest_trade` - the same API we already use for daily bars,
no new dependencies, no rate-limit drama.

What we lose vs the original yfinance design:
  - IEX volume is ~2-3% of consolidated US equity volume; on thinly-
    traded names there may be no recent IEX trade. We treat that
    as "no fresh quote, fall back to last close".
  - We don't get a true "premarket" classification from Alpaca's
    free IEX feed during premarket hours (the IEX exchange doesn't
    typically trade premarket on most names). The "source" field
    in our Quote object will say "regular" or "previous_close"
    rather than "premarket". This is honest about what we actually
    have: the most recent IEX-listed trade.

What we gain:
  - Reliability. Same auth path as all other Alpaca calls.
  - No external dependency on yfinance / Yahoo.
  - No need for circuit breakers or rate-limit handling.

API matches the old yfinance_quotes module so callers don't change:
  fetch_quote(symbol) -> Quote | None
  fetch_quotes(symbols) -> dict[symbol, Quote | None]
  reset_circuit_breaker() -> noop, for API compatibility
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

log = logging.getLogger("barelyswingtrade.alpaca_quotes")

# Staleness threshold: a trade older than this is flagged.
# IEX trades on liquid names happen many times per minute during regular
# hours; a 60-minute-old trade means either the symbol is illiquid or we're
# looking at end-of-prior-session data. Either way, flag it.
_STALE_MINUTES = 60


@dataclass
class Quote:
    """A single price point with provenance.

    Same shape as the old yfinance Quote so the premarket scan code
    doesn't need to change.
    """
    symbol: str
    price: float
    source: str            # 'alpaca_iex' | 'previous_close' | 'unknown'
    timestamp: datetime    # tz-aware UTC
    previous_close: float | None
    day_change_pct: float | None
    is_stale: bool
    notes: list[str]


def reset_circuit_breaker() -> None:
    """No-op. Kept for API compatibility with the old yfinance module."""
    return None


def circuit_breaker_state() -> dict:
    """No-op. Kept for API compatibility."""
    return {"tripped": False, "trip_reason": "", "consecutive_failures": 0}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _load_previous_close(symbol: str) -> float | None:
    """Load the previous close from the SQLite cache for change% calculation."""
    try:
        from pathlib import Path
        from app.config import get_settings
        from app.data.cache import load_bars
        from app.data.database import connect

        settings = get_settings()
        db_path = Path(settings.database_url.split("///", 1)[1]).resolve()
        with connect(db_path) as conn:
            df = load_bars(conn, symbol)
        if df.empty:
            return None
        return float(df["close"].iloc[-1])
    except Exception as exc:  # noqa: BLE001
        log.debug("could not load previous close for %s: %s", symbol, exc)
        return None


def fetch_quote(symbol: str) -> Quote | None:
    """
    Fetch the most recent Alpaca IEX trade for the symbol.

    Returns None if Alpaca returns nothing usable (auth failure, symbol
    has no recent trade, etc). Callers MUST handle None as fallback-to-cache.
    """
    try:
        from app.data.alpaca_client import client_from_settings
        client = client_from_settings()
    except Exception as exc:  # noqa: BLE001
        log.warning("Alpaca client unavailable: %s", exc)
        return None

    try:
        trade = client.fetch_latest_trade(symbol)
    except Exception as exc:  # noqa: BLE001
        log.warning("Alpaca latest trade fetch failed for %s: %s", symbol, exc)
        return None

    if trade is None:
        return None

    try:
        price = float(trade["price"])
    except (KeyError, TypeError, ValueError):
        return None

    if not math.isfinite(price) or price <= 0:
        return None

    timestamp = trade.get("timestamp")
    if not isinstance(timestamp, datetime):
        # Best-effort conversion; alpaca-py usually returns tz-aware datetime
        try:
            timestamp = datetime.fromisoformat(str(timestamp))
        except Exception:  # noqa: BLE001
            return None
    # Ensure tz-aware
    if timestamp.tzinfo is None:
        return None

    # Staleness check: is the trade more than _STALE_MINUTES old?
    age = _now_utc() - timestamp
    if age < -timedelta(seconds=5):
        return None

    is_stale = age > timedelta(minutes=_STALE_MINUTES)
    notes: list[str] = []
    if is_stale:
        notes.append(f"latest trade is {int(age.total_seconds() / 60)} min old")

    prev_close = _load_previous_close(symbol)
    day_change_pct = None
    if prev_close and prev_close > 0:
        day_change_pct = (price - prev_close) / prev_close * 100

    return Quote(
        symbol=symbol,
        price=price,
        source="alpaca_iex",
        timestamp=timestamp,
        previous_close=prev_close,
        day_change_pct=day_change_pct,
        is_stale=is_stale,
        notes=notes,
    )


def fetch_quotes(symbols: Iterable[str]) -> dict[str, Quote | None]:
    """Fetch quotes for multiple symbols. Returns dict with None for failures."""
    result: dict[str, Quote | None] = {}
    for sym in symbols:
        result[sym] = fetch_quote(sym)
    return result


def quote_summary_line(q: Quote | None) -> str:
    """Render a single quote as a one-line summary for scan output."""
    if q is None:
        return "  (no quote available - using last close)"
    parts = [f"  ${q.price:.2f}"]
    if q.day_change_pct is not None:
        parts.append(f"({q.day_change_pct:+.2f}%)")
    parts.append(f"[{q.source}]")
    if q.is_stale:
        parts.append("STALE")
    if q.notes:
        parts.append("- " + "; ".join(q.notes))
    return " ".join(parts)

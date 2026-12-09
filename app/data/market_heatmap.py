"""Shared read-only SwingMap historical performance feed."""

import sqlite3
import json
import os
from pathlib import Path
from datetime import datetime, timezone

from app.data.market_performance import calculate_performance
from app.data.reconciliation import quality_state
from app.data.refresh_quality import read_refresh_quality

from app.data.market_cap_quality import resolve_cap, positive_number


def build_heatmap(db_path, universe, caps_path=None):
    caps_path = Path(caps_path or os.environ.get(
        "JARVIS_HEATMAP_CAPS",
        str(Path.home() / "jarvis-data/heatmap/market_caps.json"),
    )).expanduser()

    cache_flags = []
    caps_fetched_at = None

    try:
        cache = json.loads(caps_path.read_text())
        caps = cache["caps"]

        if not isinstance(caps, dict):
            raise ValueError("Invalid capitalization cache")

        stamp = cache.get("_fetched_at")

        if positive_number(stamp):
            caps_fetched_at = datetime.fromtimestamp(
                stamp, timezone.utc
            ).isoformat()

            age = datetime.now(timezone.utc).timestamp() - stamp

            if age > 8 * 86400:
                cache_flags.append("cap_cache_stale")
            elif age < -300:
                cache_flags.append("cap_cache_future_timestamp")
        else:
            cache_flags.append("cap_cache_timestamp_missing")

    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        caps = {}
        cache_flags.append("cap_cache_unavailable")

    db_path = Path(db_path).resolve()

    conn = sqlite3.connect(
        db_path.as_uri() + "?mode=ro",
        uri=True,
        timeout=5,
    )
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")

        sessions = [
            r["bar_date"]
            for r in conn.execute("""
                SELECT bar_date
                FROM ohlcv
                WHERE symbol = 'SPY'
                ORDER BY bar_date
            """)
        ]

        benchmark_quarantined = (
            quality_state(conn, "SPY") == "quarantined"
        )

        rows = []

        for symbol in universe:
            if symbol.sector.value == "regime_only":
                continue

            ticker = symbol.ticker

            bars = {
                r["bar_date"]: dict(r)
                for r in conn.execute("""
                    SELECT bar_date, close, volume, adjusted
                    FROM ohlcv
                    WHERE symbol = ?
                    ORDER BY bar_date
                """, (ticker,))
            }

            performance = calculate_performance(
                bars, sessions
            )

            quality = quality_state(conn, ticker)
            refresh = read_refresh_quality(conn, ticker)

            flags = performance["quality_flags"]

            if quality == "quarantined":
                flags.append("history_quarantined")

            if benchmark_quarantined:
                flags.append("benchmark_quarantined")

            if quality == "unknown":
                flags.append("history_not_verified")

            if refresh.state in ("failed", "refreshing"):
                flags.append(
                    "refresh_" + refresh.state
                )

            if quality == "quarantined" or benchmark_quarantined:
                performance["returns"] = dict.fromkeys(
                    performance["returns"]
                )

            if quality == "quarantined":
                performance["price"] = None

            entry = caps.get(ticker)

            sizing = resolve_cap(
                ticker,
                symbol.is_etf,
                entry if isinstance(entry, dict) else {},
                (
                    {}
                    if quality == "quarantined"
                    or benchmark_quarantined
                    else bars
                ),
                sessions,
            )

            rows.append({
                **sizing,
                "ticker": ticker,
                "tier": symbol.tier.value,
                "sector": symbol.sector.value,
                "is_etf": symbol.is_etf,
                "enabled": symbol.enabled,
                "is_tradeable": symbol.is_tradeable,
                "history_ready": len(bars) >= 200,
                "history_bars": len(bars),
                **performance,
            })

        rows.sort(key=lambda r: r["ticker"])

        coverage = {
            period: sum(
                r["returns"][period] is not None
                for r in rows
            )
            for period in ("1d", "5d", "1m", "3m", "ytd")
        }

        return {
            "schema_version": 2,
            "caps_fetched_at": caps_fetched_at,
            "cap_cache_flags": cache_flags,
            "sizing_coverage": {
                "reported_market_cap": sum(
                    r["cap_source"] == "reported_market_cap"
                    for r in rows
                ),
                "reported_aum": sum(
                    r["cap_source"] == "reported_aum"
                    for r in rows
                ),
                "proxy": sum(
                    r["cap_source"] == "dollar_volume_20d_proxy"
                    for r in rows
                ),
                "unavailable": sum(
                    r["cap_source"] == "unavailable"
                    for r in rows
                ),
            },
            "source": "barelyswingtrade_ohlcv",
            "price_basis": "adjusted_close",
            "mode": "completed_session_cache",
            "session_calendar": "cached_spy",
            "as_of": sessions[-1] if sessions else None,
            "generated_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "count": len(rows),
            "coverage": coverage,
            "symbols": rows,
        }

    finally:
        conn.close()

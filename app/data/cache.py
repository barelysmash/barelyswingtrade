"""
OHLCV cache: SQLite-backed daily bar storage.

API:
  - upsert_bars(conn, symbol, df) : write a DataFrame of bars; idempotent on (symbol, bar_date)
  - load_bars(conn, symbol, start, end) -> DataFrame
  - latest_bar_date(conn, symbol) -> 'YYYY-MM-DD' or None
  - bar_count(conn, symbol) -> int

DataFrames in/out have:
  index: DatetimeIndex named 'bar_date'
  columns: open, high, low, close, volume (lowercase, matching indicator library)
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime

import pandas as pd

log = logging.getLogger("barelyswingtrade.cache")


_OHLCV_COLS = ("open", "high", "low", "close", "volume")


def upsert_bars(
    conn: sqlite3.Connection,
    symbol: str,
    df: pd.DataFrame,
    adjusted: bool = True,
) -> int:
    """
    Insert or replace daily bars for a symbol.

    `df` must have a DatetimeIndex and columns: open, high, low, close, volume.
    Returns count of rows written.
    """
    if df is None or df.empty:
        return 0
    missing = [c for c in _OHLCV_COLS if c not in df.columns]
    if missing:
        raise ValueError(f"DataFrame missing columns: {missing}")

    rows = []
    for ts, row in df.iterrows():
        if isinstance(ts, datetime):
            bar_date_str = ts.date().isoformat()
        elif isinstance(ts, date):
            bar_date_str = ts.isoformat()
        else:
            # Fall back to pandas Timestamp -> ISO date
            bar_date_str = pd.Timestamp(ts).date().isoformat()
        rows.append((
            symbol,
            bar_date_str,
            float(row["open"]),
            float(row["high"]),
            float(row["low"]),
            float(row["close"]),
            float(row["volume"]),
            1 if adjusted else 0,
        ))

    conn.executemany(
        """
        INSERT INTO ohlcv (symbol, bar_date, open, high, low, close, volume, adjusted)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, bar_date) DO UPDATE SET
            open=excluded.open,
            high=excluded.high,
            low=excluded.low,
            close=excluded.close,
            volume=excluded.volume,
            adjusted=excluded.adjusted,
            inserted_at=datetime('now')
        """,
        rows,
    )
    log.debug("upserted %d bars for %s", len(rows), symbol)
    return len(rows)


def load_bars(
    conn: sqlite3.Connection,
    symbol: str,
    start: str | date | None = None,
    end: str | date | None = None,
) -> pd.DataFrame:
    """
    Load bars for a symbol as a DataFrame.

    start/end as ISO strings 'YYYY-MM-DD' or date objects.
    Returns DataFrame with DatetimeIndex named 'bar_date' and OHLCV columns.
    Returns empty DataFrame with correct schema if no rows.
    """
    sql = "SELECT bar_date, open, high, low, close, volume FROM ohlcv WHERE symbol = ?"
    params: list = [symbol]
    if start is not None:
        sql += " AND bar_date >= ?"
        params.append(start.isoformat() if isinstance(start, date) else start)
    if end is not None:
        sql += " AND bar_date <= ?"
        params.append(end.isoformat() if isinstance(end, date) else end)
    sql += " ORDER BY bar_date ASC"

    cursor = conn.execute(sql, params)
    rows = cursor.fetchall()

    if not rows:
        return pd.DataFrame(columns=list(_OHLCV_COLS),
                            index=pd.DatetimeIndex([], name="bar_date"))

    df = pd.DataFrame([dict(r) for r in rows])
    df["bar_date"] = pd.to_datetime(df["bar_date"])
    df = df.set_index("bar_date").sort_index()
    return df[list(_OHLCV_COLS)]


def latest_bar_date(conn: sqlite3.Connection, symbol: str) -> str | None:
    """Return the most recent cached bar_date for a symbol, or None if no bars."""
    row = conn.execute(
        "SELECT MAX(bar_date) AS last FROM ohlcv WHERE symbol = ?",
        (symbol,),
    ).fetchone()
    return row["last"] if row and row["last"] else None


def bar_count(conn: sqlite3.Connection, symbol: str) -> int:
    """Number of cached bars for a symbol."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM ohlcv WHERE symbol = ?",
        (symbol,),
    ).fetchone()
    return int(row["n"]) if row else 0


def all_cached_symbols(conn: sqlite3.Connection) -> list[str]:
    """Return all symbols with at least one cached bar."""
    cursor = conn.execute(
        "SELECT DISTINCT symbol FROM ohlcv ORDER BY symbol"
    )
    return [r["symbol"] for r in cursor.fetchall()]


def cache_summary(conn: sqlite3.Connection) -> dict:
    """Quick summary for diagnostic output."""
    total = conn.execute("SELECT COUNT(*) AS n FROM ohlcv").fetchone()["n"]
    symbols = conn.execute(
        "SELECT COUNT(DISTINCT symbol) AS n FROM ohlcv"
    ).fetchone()["n"]
    oldest = conn.execute(
        "SELECT MIN(bar_date) AS d FROM ohlcv"
    ).fetchone()["d"]
    newest = conn.execute(
        "SELECT MAX(bar_date) AS d FROM ohlcv"
    ).fetchone()["d"]
    return {
        "total_bars": int(total),
        "symbols_with_data": int(symbols),
        "date_range": (oldest, newest),
    }

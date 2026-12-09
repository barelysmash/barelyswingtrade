"""Corporate-action reconciliation and persistent data-quality state."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
import pandas as pd


PRICE_COLUMNS = ("open", "high", "low", "close")
COLUMNS = (*PRICE_COLUMNS, "volume")

MIN_OVERLAP = 5
PRICE_TOLERANCE = 0.005

SPLIT_RATIOS = (
    1.5, 2, 3, 4, 5, 6, 7, 8,
    10, 15, 20, 25, 30, 50, 100,
)


@dataclass(frozen=True)
class Assessment:
    status: str
    reason: str
    overlap: int = 0
    price_ratio: float | None = None
    split_candidate: float | None = None

    @property
    def requires_refresh(self) -> bool:
        return self.status == "mismatch"

    @property
    def accepted(self) -> bool:
        return self.status in ("consistent", "initial")


def validate_history(df: pd.DataFrame) -> None:
    if df is None or df.empty:
        raise ValueError("empty_history")

    if any(c not in df.columns for c in COLUMNS):
        raise ValueError("missing_columns")

    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError("invalid_date_index")

    if df.index.hasnans:
        raise ValueError("invalid_dates")

    if not df.index.is_unique:
        raise ValueError("duplicate_dates")

    if not df.index.is_monotonic_increasing:
        raise ValueError("unsorted_dates")

    if not df.index.equals(df.index.normalize()):
        raise ValueError("non_daily_dates")

    if df.index.tz is not None:
        raise ValueError("timezone_aware_dates")

    values = df[list(COLUMNS)].to_numpy(dtype=float)

    if not np.isfinite(values).all():
        raise ValueError("nonfinite_values")

    if not (df[list(PRICE_COLUMNS)] > 0).all().all():
        raise ValueError("nonpositive_prices")

    if not (df["volume"] >= 0).all():
        raise ValueError("negative_volume")

    if not (
        df["high"] >= df[["open", "close", "low"]].max(axis=1)
    ).all():
        raise ValueError("invalid_high")

    if not (
        df["low"] <= df[["open", "close", "high"]].min(axis=1)
    ).all():
        raise ValueError("invalid_low")


def detect_split_candidate(ratio: float) -> float | None:
    if not np.isfinite(ratio) or ratio <= 0:
        return None

    candidates = [
        *SPLIT_RATIOS,
        *(1 / r for r in SPLIT_RATIOS),
    ]

    nearest = min(
        candidates,
        key=lambda r: abs(ratio / r - 1),
    )

    if abs(ratio / nearest - 1) <= 0.03:
        return float(nearest)

    return None


def assess_overlap(
    cached: pd.DataFrame,
    incoming: pd.DataFrame,
    min_overlap: int = MIN_OVERLAP,
    tolerance: float = PRICE_TOLERANCE,
) -> Assessment:

    try:
        validate_history(incoming)
    except (ValueError, TypeError) as exc:
        return Assessment("unresolved", str(exc))

    if cached is None or cached.empty:
        return Assessment("initial", "no_cached_history")

    try:
        validate_history(cached)
    except (ValueError, TypeError) as exc:
        return Assessment("unresolved", str(exc))

    required = min(min_overlap, len(cached))
    expected = cached.index[-required:]

    common = cached.index.intersection(incoming.index)

    if not expected.isin(common).all():
        return Assessment(
            "unresolved",
            "missing_recent_overlap",
            len(common),
        )

    if incoming.index[-1] < cached.index[-1]:
        return Assessment(
            "unresolved",
            "provider_history_regressed",
            len(common),
        )

    old = cached.loc[common, list(PRICE_COLUMNS)]
    new = incoming.loc[common, list(PRICE_COLUMNS)]

    ratios = old.to_numpy() / new.to_numpy()

    median = float(np.median(ratios))

    if np.max(np.abs(ratios - 1)) <= tolerance:
        return Assessment(
            "consistent",
            "overlap_matches",
            len(common),
            median,
        )

    uniform = (
        np.max(np.abs(ratios / median - 1)) <= tolerance
    )

    split = (
        detect_split_candidate(median)
        if uniform else None
    )

    reason = (
        "split_like_revision" if split is not None
        else "uniform_price_basis_revision" if uniform
        else "nonuniform_historical_revision"
    )

    return Assessment(
        "mismatch",
        reason,
        len(common),
        median,
        split,
    )


def validate_replacement(
    cached: pd.DataFrame,
    replacement: pd.DataFrame,
) -> None:
    validate_history(replacement)

    if cached is None or cached.empty:
        return

    missing = cached.index.difference(replacement.index)

    if len(missing):
        raise ValueError("replacement_missing_cached_dates")

    if replacement.index[-1] < cached.index[-1]:
        raise ValueError("replacement_history_regressed")


def history_digest(conn: sqlite3.Connection, symbol: str) -> str:
    """Fingerprint exact cached data, including ingestion timestamps."""

    h = hashlib.sha256()

    for row in conn.execute("""
        SELECT bar_date, open, high, low, close,
               volume, adjusted, inserted_at
        FROM ohlcv
        WHERE symbol=?
        ORDER BY bar_date
    """, (symbol,)):
        h.update(
            json.dumps(
                tuple(row),
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        )
        h.update(b"\n")

    return h.hexdigest()


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create additive tables without implicitly committing."""

    conn.execute("""
        CREATE TABLE IF NOT EXISTS history_quality (
            symbol TEXT PRIMARY KEY,
            state TEXT NOT NULL
                CHECK(state IN ('verified','quarantined')),
            reason TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS reconciliation_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            state TEXT NOT NULL,
            reason TEXT NOT NULL,
            details_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS position_basis_holds (
            position_id INTEGER PRIMARY KEY,
            symbol TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)


def set_quality(
    conn: sqlite3.Connection,
    symbol: str,
    state: str,
    reason: str,
    details: dict | None = None,
) -> None:

    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    if state not in ("verified", "quarantined"):
        raise ValueError("invalid_quality_state")

    ensure_schema(conn)

    now = datetime.now(timezone.utc).isoformat()

    conn.execute("""
        INSERT INTO history_quality
            (symbol,state,reason,updated_at)
        VALUES (?,?,?,?)
        ON CONFLICT(symbol) DO UPDATE SET
            state=excluded.state,
            reason=excluded.reason,
            updated_at=excluded.updated_at
    """, (symbol, state, reason, now))

    conn.execute("""
        INSERT INTO reconciliation_events
            (symbol,state,reason,details_json,created_at)
        VALUES (?,?,?,?,?)
    """, (
        symbol, state, reason,
        json.dumps(details or {}, allow_nan=False),
        now,
    ))


def quality_state(
    conn: sqlite3.Connection,
    symbol: str,
) -> str:
    exists = conn.execute("""
        SELECT 1 FROM sqlite_master
        WHERE type='table' AND name='history_quality'
    """).fetchone()

    if not exists:
        return "unknown"

    row = conn.execute("""
        SELECT state FROM history_quality
        WHERE symbol=?
    """, (symbol,)).fetchone()

    return row[0] if row else "unknown"


def hold_active_positions(
    conn: sqlite3.Connection,
    symbol: str,
    reason: str,
) -> int:
    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    ensure_schema(conn)

    now = datetime.now(timezone.utc).isoformat()

    result = conn.execute("""
        INSERT OR IGNORE INTO position_basis_holds
            (position_id,symbol,reason,created_at)
        SELECT position_id,symbol,?,?
        FROM paper_positions
        WHERE symbol=?
          AND status IN ('pending','open','partial')
    """, (reason, now, symbol))

    return result.rowcount


def position_basis_held(
    conn: sqlite3.Connection,
    position_id: int,
) -> bool:

    exists = conn.execute("""
        SELECT 1 FROM sqlite_master
        WHERE type='table' AND name='position_basis_holds'
    """).fetchone()

    if not exists:
        return False

    return conn.execute("""
        SELECT 1 FROM position_basis_holds
        WHERE position_id=?
    """, (position_id,)).fetchone() is not None

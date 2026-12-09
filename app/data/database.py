"""
SQLite schema and connection helpers for BarelySwingTrade.

We use plain sqlite3 (stdlib) rather than an ORM. The data volume is small
(low thousands of signals/year, ~50k OHLCV rows) and the schema is stable;
ORM overhead isn't worth it. SQLAlchemy stays in requirements for the
Phase 2 API work, but persistence here is straight SQL.

Tables:
  ohlcv          : daily bars per symbol; primary key (symbol, bar_date)
  signals        : every signal generated (taken or skipped); audit trail
  paper_positions: simulated open positions, with entry/stop/target geometry
  paper_trades   : closed positions; the actual outcome record
  scan_runs      : metadata about each scan execution (timestamps, regime)
  vix_history    : VIX values stored per scan; lets us audit regime decisions

Design notes:
  - bar_date is stored as ISO string 'YYYY-MM-DD' for simplicity and
    deterministic sorting; we never need sub-day precision on these
  - prices stored as REAL; the SQLite floating-point precision is fine
    for 2-decimal price math at our position sizes
  - JSON fields (indicators_snapshot, rationale) stored as TEXT and
    json-encoded by the persistence layer
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("barelyswingtrade.db")

SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS ohlcv (
    symbol      TEXT NOT NULL,
    bar_date    TEXT NOT NULL,           -- 'YYYY-MM-DD'
    open        REAL NOT NULL,
    high        REAL NOT NULL,
    low         REAL NOT NULL,
    close       REAL NOT NULL,
    volume      REAL NOT NULL,
    adjusted    INTEGER NOT NULL DEFAULT 1,  -- 1 if split/div adjusted
    inserted_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (symbol, bar_date)
);

CREATE INDEX IF NOT EXISTS idx_ohlcv_symbol_date
    ON ohlcv (symbol, bar_date DESC);

CREATE TABLE IF NOT EXISTS vix_history (
    snapshot_at TEXT PRIMARY KEY,        -- ISO datetime
    vix_value   REAL,                    -- NULL if fetch failed
    source      TEXT NOT NULL            -- 'yfinance', 'fallback', etc.
);

CREATE TABLE IF NOT EXISTS scan_runs (
    run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_type    TEXT NOT NULL,          -- 'postclose'|'premarket-early'|'premarket-late'|'midday'|'backtest'
    started_at   TEXT NOT NULL,
    finished_at  TEXT,                   -- NULL while running
    status       TEXT NOT NULL,          -- 'running'|'ok'|'failed'|'skipped'
    bars_processed INTEGER DEFAULT 0,
    signals_generated INTEGER DEFAULT 0,
    error_message TEXT,
    regime_tradeable INTEGER,            -- 1 yes, 0 no, NULL n/a
    regime_notes TEXT,                   -- JSON
    notes        TEXT                    -- freeform
);

CREATE INDEX IF NOT EXISTS idx_scan_runs_type_date
    ON scan_runs (scan_type, started_at DESC);

CREATE TABLE IF NOT EXISTS signals (
    signal_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           INTEGER REFERENCES scan_runs(run_id),
    symbol           TEXT NOT NULL,
    bar_date         TEXT NOT NULL,
    generated_at     TEXT NOT NULL,
    action           TEXT NOT NULL,         -- BUY|SELL|HOLD|DO_NOT_TRADE|PENDING_HISTORY|NOT_TRADEABLE
    quality          TEXT NOT NULL,         -- A|B|C|SKIP
    strategy_name    TEXT NOT NULL,

    entry_low        REAL,
    entry_high       REAL,
    stop_loss        REAL,
    target_1         REAL,
    risk_per_share   REAL,
    r_multiple       REAL,

    position_shares  INTEGER,
    position_dollars REAL,
    position_risk    REAL,

    confidence_score REAL DEFAULT 0,
    rationale_json   TEXT,                  -- JSON array of strings
    blockers_json    TEXT,                  -- JSON array of strings
    indicators_json  TEXT,                  -- JSON object

    selected         INTEGER NOT NULL DEFAULT 0,  -- 1 if selection layer chose this
    selection_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_signals_bar_date
    ON signals (bar_date DESC, symbol);
CREATE INDEX IF NOT EXISTS idx_signals_action_bar
    ON signals (action, bar_date DESC);

CREATE TABLE IF NOT EXISTS paper_positions (
    position_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id         INTEGER REFERENCES signals(signal_id),
    symbol            TEXT NOT NULL,
    opened_at         TEXT NOT NULL,
    opened_at_bar     TEXT NOT NULL,
    entry_price       REAL NOT NULL,
    entry_zone_low    REAL NOT NULL DEFAULT 0,
    shares            INTEGER NOT NULL,
    stop_loss         REAL NOT NULL,
    target_1          REAL NOT NULL,
    initial_risk      REAL NOT NULL,        -- entry - stop (per share)
    atr_at_signal     REAL NOT NULL DEFAULT 0,  -- ATR at signal bar; used for chandelier trail
    max_hold_bars     INTEGER NOT NULL DEFAULT 21,  -- force-exit horizon
    quality           TEXT,                  -- 'A'|'B'|null for legacy positions

    status            TEXT NOT NULL,        -- 'open'|'partial'|'closed'
    shares_remaining  INTEGER NOT NULL,
    current_stop      REAL NOT NULL,        -- moves as we trail
    high_water_price  REAL NOT NULL,        -- for chandelier
    target_1_hit      INTEGER NOT NULL DEFAULT 0,
    bars_held         INTEGER NOT NULL DEFAULT 0,    -- daily bars processed since entry confirmation
    last_bar_processed TEXT,                          -- ISO date of most recently processed bar

    notes             TEXT
);

CREATE INDEX IF NOT EXISTS idx_positions_status
    ON paper_positions (status);
CREATE INDEX IF NOT EXISTS idx_positions_symbol
    ON paper_positions (symbol);

CREATE TABLE IF NOT EXISTS paper_trades (
    trade_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id       INTEGER REFERENCES paper_positions(position_id),
    symbol            TEXT NOT NULL,
    opened_at_bar     TEXT NOT NULL,
    closed_at_bar     TEXT NOT NULL,
    entry_price       REAL NOT NULL,
    exit_price        REAL NOT NULL,
    shares            INTEGER NOT NULL,
    exit_reason       TEXT NOT NULL,        -- 'stop'|'target_1'|'trailed_stop'|'manual'
    pnl_dollars       REAL NOT NULL,
    pnl_r             REAL NOT NULL,        -- pnl in R-multiples
    bars_held         INTEGER NOT NULL,
    quality           TEXT,                 -- 'A'|'B'|null for legacy trades
    notes             TEXT
);

CREATE INDEX IF NOT EXISTS idx_trades_closed
    ON paper_trades (closed_at_bar DESC);

-- ============================================================================
-- BACKTEST DIAGNOSTICS
-- ============================================================================
-- backtest_runs:   one row per backtest invocation, with config & summary
-- backtest_trades: every closed trade with full regime context at entry
-- These are separate from paper_trades, which is for live paper-trading.

CREATE TABLE IF NOT EXISTS backtest_runs (
    backtest_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at       TEXT NOT NULL,
    finished_at      TEXT,
    window_start     TEXT NOT NULL,        -- 'YYYY-MM-DD'
    window_end       TEXT NOT NULL,
    starting_equity  REAL NOT NULL,
    final_equity     REAL,
    config_json      TEXT NOT NULL,        -- full BacktestConfig dump
    signals_generated INTEGER DEFAULT 0,
    signals_actionable INTEGER DEFAULT 0,
    signals_taken    INTEGER DEFAULT 0,
    days_simulated   INTEGER DEFAULT 0,
    days_lockout     INTEGER DEFAULT 0,
    trade_count      INTEGER DEFAULT 0,
    notes            TEXT
);

CREATE INDEX IF NOT EXISTS idx_backtest_runs_date
    ON backtest_runs (started_at DESC);

CREATE TABLE IF NOT EXISTS backtest_trades (
    btrade_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    backtest_id      INTEGER NOT NULL REFERENCES backtest_runs(backtest_id),

    -- Identity
    symbol           TEXT NOT NULL,
    sector           TEXT NOT NULL,
    tier             TEXT NOT NULL,
    quality          TEXT NOT NULL,

    -- Timing
    signal_bar_date  TEXT NOT NULL,
    entry_bar_date   TEXT NOT NULL,
    last_exit_date   TEXT NOT NULL,
    bars_held        INTEGER NOT NULL,

    -- Geometry
    entry_price      REAL NOT NULL,
    initial_stop     REAL NOT NULL,
    target_1         REAL NOT NULL,
    shares_initial   INTEGER NOT NULL,
    initial_risk_per_share REAL NOT NULL,
    initial_risk_dollars REAL NOT NULL,

    -- Outcome
    pnl_dollars      REAL NOT NULL,
    pnl_r            REAL NOT NULL,
    is_winner        INTEGER NOT NULL,
    primary_exit_reason TEXT NOT NULL,
    target_1_hit     INTEGER NOT NULL DEFAULT 0,
    exits_json       TEXT NOT NULL,        -- full exits array as JSON

    -- Regime context AT ENTRY DAY
    entry_spy_adx    REAL,                 -- SPY ADX(14) on entry bar
    entry_spy_pct_above_200ema REAL,       -- (SPY close - SPY 200 EMA) / SPY 200 EMA * 100
    entry_spy_close  REAL,
    entry_spy_ema200 REAL,

    -- Funnel: was this signal A/B/C grade? Did selection bump anything?
    confidence_score REAL,

    -- For max-hold diagnostics: P&L (in R) at each "snapshot" day during hold.
    -- We store the symbol's bar-by-bar pnl_r progression as JSON: [day1_r, day2_r, ...]
    holding_pnl_progression_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_btrade_run_exit
    ON backtest_trades (backtest_id, last_exit_date);
CREATE INDEX IF NOT EXISTS idx_btrade_run_symbol
    ON backtest_trades (backtest_id, symbol);
CREATE INDEX IF NOT EXISTS idx_btrade_run_sector
    ON backtest_trades (backtest_id, sector);
CREATE INDEX IF NOT EXISTS idx_btrade_run_exit_reason
    ON backtest_trades (backtest_id, primary_exit_reason);

CREATE TABLE IF NOT EXISTS kv_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def init_db(db_path: Path) -> None:
    """Create the database file and schema if missing. Idempotent.

    Also applies any pending column-add migrations to existing databases.
    This handles the case where a deployed DB exists from an earlier
    version but lacks columns added in later versions.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(SCHEMA)
        _apply_migrations(conn)
        conn.commit()
    log.info("initialized database at %s", db_path)


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Add columns that exist in current schema but not yet in the DB.

    SQLite supports ADD COLUMN but not "ADD COLUMN IF NOT EXISTS", so we
    introspect the table and only add what's missing. Idempotent.
    """
    # paper_positions: columns added in v0.10.0 for lifecycle wiring,
    # plus quality in v0.10.2 for signal-grade visibility
    existing = {row[1] for row in conn.execute(
        "PRAGMA table_info(paper_positions)"
    ).fetchall()}
    migrations = [
        ("atr_at_signal", "REAL NOT NULL DEFAULT 0"),
        ("max_hold_bars", "INTEGER NOT NULL DEFAULT 21"),
        ("bars_held", "INTEGER NOT NULL DEFAULT 0"),
        ("last_bar_processed", "TEXT"),
        ("quality", "TEXT"),
        ("entry_zone_low", "REAL NOT NULL DEFAULT 0"),
    ]
    for col_name, col_def in migrations:
        if col_name not in existing:
            log.info("migrating paper_positions: adding column %s", col_name)
            conn.execute(f"ALTER TABLE paper_positions ADD COLUMN {col_name} {col_def}")

    # kv_settings: runtime key-value settings (auto-confirm kill switch). v0.11.
    conn.execute("""CREATE TABLE IF NOT EXISTS kv_settings (
        key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    # paper_trades: quality added in v0.10.2
    existing_t = {row[1] for row in conn.execute(
        "PRAGMA table_info(paper_trades)"
    ).fetchall()}
    if "quality" not in existing_t:
        log.info("migrating paper_trades: adding column quality")
        conn.execute("ALTER TABLE paper_trades ADD COLUMN quality TEXT")


@contextmanager
def connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Context-managed sqlite3 connection. Returns rows as dict-like.

    Commits on clean exit, rolls back on exception.
    """
    conn = sqlite3.connect(db_path, isolation_level=None)
    # Row factory gives us name-based column access: row["symbol"]
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def json_encode(value: Any) -> str:
    """JSON encode for storage, with sensible defaults for non-JSON types."""
    return json.dumps(value, default=str, separators=(",", ":"))


def json_decode(value: str | None) -> Any:
    """JSON decode from storage; tolerant of None / empty strings."""
    if not value:
        return None
    return json.loads(value)

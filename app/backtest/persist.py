"""
Persist backtest results to SQLite for diagnostic queries.

Why separate from the engine: keeps the simulator focused on math. The
engine doesn't know or care about the database; persistence is a thin
adapter that takes a BacktestResult and writes it.

For diagnostics (max-hold P&L progression, regime context at entry) we
need additional bar-by-bar context that the simulator doesn't capture
during the run. The `compute_diagnostics_for_trade` function walks the
trade's holding period bars after the fact to extract this info.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from app.backtest.engine import BacktestConfig, BacktestResult
from app.backtest.simulator import ClosedTrade, ExitReason
from app.data.database import connect, init_db, json_encode
from app.indicators import adx as compute_adx, ema as compute_ema

log = logging.getLogger("barelyswingtrade.backtest.persist")


def _config_to_dict(config: BacktestConfig) -> dict:
    """Serialize the config including date fields."""
    d = asdict(config)
    for k in ("start_date", "end_date"):
        if d.get(k) is not None:
            d[k] = d[k].isoformat()
    return d


def compute_holding_progression(
    trade: ClosedTrade,
    sym_df: pd.DataFrame,
) -> list[float]:
    """
    For a closed trade, walk each bar of the holding period and compute the
    pnl_r that would have been realized if we'd closed at that bar's CLOSE.

    Returns a list of pnl_r values, one per bar held. Used to diagnose
    'where in the hold do max-hold-force-exit trades actually peak?'
    """
    if sym_df is None or sym_df.empty:
        return []
    if trade.initial_risk_per_share <= 0:
        return []
    progression: list[float] = []
    entry_ts = pd.Timestamp(trade.entry_bar_date)
    last_ts = pd.Timestamp(trade.last_exit_date)
    # Slice the DataFrame to the holding period
    mask = (sym_df.index >= entry_ts) & (sym_df.index <= last_ts)
    holding = sym_df.loc[mask]
    for _, bar in holding.iterrows():
        # P&L per share if we closed at this bar's close
        per_share_pnl = float(bar["close"]) - trade.entry_price
        r = per_share_pnl / trade.initial_risk_per_share
        progression.append(round(r, 4))
    return progression


def compute_regime_context_at_entry(
    trade: ClosedTrade,
    spy_df: pd.DataFrame,
) -> dict:
    """Snapshot of SPY ADX, SPY close, SPY 200 EMA at the entry bar."""
    if spy_df is None or spy_df.empty:
        return {}
    entry_ts = pd.Timestamp(trade.entry_bar_date)
    if entry_ts not in spy_df.index:
        # Use the closest prior bar
        prior = spy_df[spy_df.index <= entry_ts]
        if prior.empty:
            return {}
        slice_to_entry = prior
    else:
        slice_to_entry = spy_df.loc[:entry_ts]
    if len(slice_to_entry) < 200:
        return {}
    adx_series = compute_adx(slice_to_entry, 14)
    ema200 = compute_ema(slice_to_entry["close"], 200)
    spy_close = float(slice_to_entry["close"].iloc[-1])
    spy_ema = float(ema200.iloc[-1])
    pct_above = (spy_close - spy_ema) / spy_ema * 100 if spy_ema else 0.0
    return {
        "entry_spy_adx": float(adx_series.iloc[-1]),
        "entry_spy_close": spy_close,
        "entry_spy_ema200": spy_ema,
        "entry_spy_pct_above_200ema": pct_above,
    }


def persist_backtest_result(
    db_path: Path,
    config: BacktestConfig,
    result: BacktestResult,
    price_data: dict[str, pd.DataFrame],
    spy_df: pd.DataFrame,
) -> int:
    """
    Write a backtest run + all closed trades to the database.
    Returns the new backtest_id.

    Idempotently ensures the schema exists before any inserts. This protects
    against the case where the database file predates schema additions in
    the current version - calling init_db() with `CREATE TABLE IF NOT EXISTS`
    statements brings the schema up to date without touching existing data.
    """
    # Ensure schema is current (idempotent, never destroys data)
    init_db(db_path)

    started_at = datetime.now(timezone.utc).isoformat()
    finished_at = started_at  # we're persisting after the run completes

    window_start = result.equity_curve[0][0].isoformat() if result.equity_curve else ""
    window_end = result.equity_curve[-1][0].isoformat() if result.equity_curve else ""
    final_equity = result.equity_curve[-1][1] if result.equity_curve else config.starting_equity

    with connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO backtest_runs (
                started_at, finished_at, window_start, window_end,
                starting_equity, final_equity, config_json,
                signals_generated, signals_actionable, signals_taken,
                days_simulated, days_lockout, trade_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at, finished_at, window_start, window_end,
                config.starting_equity, final_equity,
                json.dumps(_config_to_dict(config), default=str),
                result.signals_generated, result.signals_actionable, result.signals_taken,
                result.days_simulated, result.days_lockout, len(result.trades),
            ),
        )
        backtest_id = cur.lastrowid
        log.info("persisting backtest_id=%d with %d trades", backtest_id, len(result.trades))

        for trade in result.trades:
            sym_df = price_data.get(trade.symbol)
            progression = compute_holding_progression(trade, sym_df)
            regime_ctx = compute_regime_context_at_entry(trade, spy_df)

            primary_exit = trade.exit_reasons[0] if trade.exit_reasons else ""
            conn.execute(
                """
                INSERT INTO backtest_trades (
                    backtest_id, symbol, sector, tier, quality,
                    signal_bar_date, entry_bar_date, last_exit_date, bars_held,
                    entry_price, initial_stop, target_1, shares_initial,
                    initial_risk_per_share, initial_risk_dollars,
                    pnl_dollars, pnl_r, is_winner, primary_exit_reason,
                    target_1_hit, exits_json,
                    entry_spy_adx, entry_spy_pct_above_200ema,
                    entry_spy_close, entry_spy_ema200,
                    holding_pnl_progression_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    backtest_id,
                    trade.symbol, trade.sector, trade.tier, trade.quality,
                    trade.signal_bar_date.isoformat(),
                    trade.entry_bar_date.isoformat(),
                    trade.last_exit_date.isoformat(),
                    trade.bars_held,
                    trade.entry_price, trade.initial_stop, trade.target_1,
                    trade.shares_initial,
                    trade.initial_risk_per_share, trade.initial_risk_dollars,
                    trade.pnl_dollars, trade.pnl_r, 1 if trade.is_winner else 0,
                    primary_exit, 1 if trade.target_1_hit else 0,
                    json_encode([
                        {"date": e.exit_date.isoformat(), "price": e.exit_price,
                         "shares": e.shares, "reason": e.reason.value}
                        for e in trade.exits
                    ]),
                    regime_ctx.get("entry_spy_adx"),
                    regime_ctx.get("entry_spy_pct_above_200ema"),
                    regime_ctx.get("entry_spy_close"),
                    regime_ctx.get("entry_spy_ema200"),
                    json_encode(progression),
                ),
            )
    return backtest_id


def latest_backtest_id(db_path: Path) -> int | None:
    """Return the most recent backtest_id, or None if no runs yet.

    Returns None (not an error) if the backtest_runs table doesn't yet exist,
    which is the case on a database that predates the diagnostics schema.
    """
    init_db(db_path)  # ensure schema exists
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT MAX(backtest_id) AS id FROM backtest_runs"
        ).fetchone()
    return int(row["id"]) if row and row["id"] else None

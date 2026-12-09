"""
Shared revalidation engine used by all four scan types.

Responsibilities:
  - Load cached OHLCV
  - Refresh today's daily bars (postclose) or use yesterday's close (premarket/midday)
  - Compute regime (SPY ADX + 200 EMA + VIX)
  - Evaluate the universe for new signals
  - Apply risk sizing with current account equity
  - Run signals through selection (tier + sector caps)

Returns a structured ScanContext that scan-specific modules render to
briefings.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from app.config import get_settings
from app.data.alpaca_client import AlpacaAuthError, client_from_settings
from app.data.cache import load_bars
from app.data.guarded_refresh import guarded_refresh
from app.data.session_integrity import completed_session
from app.data.decision_safety import (
    evaluate_history,
    evaluate_regime,
    capture_decision_token,
    DecisionToken,
)
from app.data.database import connect, init_db
from app.data.universe import SPY_TICKER, VIX_PROXY_TICKER, all_symbols
from app.risk import RiskBudget, RiskManager
from app.strategy.models import Action, RegimeState, Signal
from app.strategy.regime import detect_regime
from app.strategy.selection import SelectionConfig, select_signals
from app.strategy.trend_pullback import evaluate_symbol

log = logging.getLogger("barelyswingtrade.scan")


@dataclass
class ScanContext:
    """Everything a scan briefing needs."""
    scan_type: str
    as_of: date

    # Regime
    regime: RegimeState | None = None

    # All raw signals (BUY/HOLD/SKIP) from evaluate_universe
    all_signals: list[Signal] = field(default_factory=list)
    # Actionable (BUY + passed risk sizing)
    actionable_signals: list[Signal] = field(default_factory=list)
    # Selected (after tier/sector caps)
    selected_signals: list[Signal] = field(default_factory=list)

    # Immutable inputs used to generate selected signals.
    benchmark_tokens: tuple[DecisionToken, ...] = ()
    signal_tokens: dict[str, DecisionToken] = field(
        default_factory=dict
    )

    # Account state
    account_equity: float = 0.0
    valuation_complete: bool = False
    open_position_count: int = 0
    pending_position_count: int = 0

    # Data freshness
    cache_latest_date: str | None = None
    cache_refreshed_today: bool = False

    # Errors that didn't break the scan
    warnings: list[str] = field(default_factory=list)


def refresh_cache_today(db_path: Path) -> tuple[bool, list[str]]:
    """Refresh completed sessions through guarded reconciliation."""

    warnings: list[str] = []
    now = datetime.now(timezone.utc)

    try:
        required = completed_session(now)
    except Exception as exc:
        return False, [
            f"calendar unavailable: {type(exc).__name__}"
        ]

    # A failed client construction must still pass through
    # the guarded refresh path so failures are persisted.
    try:
        client = client_from_settings()
    except Exception as exc:
        failure_type = type(exc).__name__

        class UnavailableProvider:
            def fetch_daily_bars(self, *args):
                raise RuntimeError(failure_type)

        client = UnavailableProvider()

    any_new = False

    for symbol in all_symbols():
        ticker = symbol.ticker

        try:
            outcome = guarded_refresh(
                db_path,
                client,
                ticker,
                required - timedelta(days=365),
                now=now,
            )

            any_new |= outcome.result.bars_written > 0

            if outcome.result.state == "quarantined":
                warnings.append(
                    f"{ticker}: history quarantined; review required"
                )

        except Exception as exc:
            warnings.append(
                f"{ticker}: refresh failed ({type(exc).__name__})"
            )

    return any_new, warnings


def run_signal_scan(
    db_path: Path,
    scan_type: str,
    do_cache_refresh: bool = False,
    account_equity_override: float | None = None,
) -> ScanContext:
    """
    Core scan logic shared by postclose / premarket / midday.

    Args:
      scan_type: 'postclose'|'premarket-early'|'premarket-late'|'midday'
      do_cache_refresh: only true for postclose (refreshes from Alpaca)
      account_equity_override: if None, uses settings.account_equity

    Returns ScanContext with regime, signals, selection, and any warnings.
    Never raises - all errors collected into ScanContext.warnings.
    """
    init_db(db_path)
    settings = get_settings()
    from app.data.engine_settings import get_engine_settings
    engine = get_engine_settings(db_path)
    log.info("engine settings: max_open_positions=%d (env default: %d)",
             engine.max_open_positions, settings.max_open_positions)
    ctx = ScanContext(scan_type=scan_type, as_of=date.today())
    ctx.account_equity = account_equity_override if account_equity_override else settings.account_equity

    # Open/pending counts (from paper_positions table)
    try:
        from app.portfolio import open_positions, pending_positions
        ctx.open_position_count = len(open_positions(db_path))
        ctx.pending_position_count = len(pending_positions(db_path))
    except Exception as exc:  # noqa: BLE001
        ctx.warnings.append(f"position counts unavailable: {exc}")

    # Refresh cache if requested (postclose only)
    if do_cache_refresh:
        any_new, refresh_warnings = refresh_cache_today(db_path)
        ctx.cache_refreshed_today = any_new
        ctx.warnings.extend(refresh_warnings)

    # Require a current completed-session boundary.
    try:
        required_session = completed_session(
            datetime.now(timezone.utc)
        )
    except Exception as exc:
        ctx.warnings.append(
            f"calendar unavailable: {type(exc).__name__}"
        )
        return ctx

    ctx.as_of = required_session

    # Load benchmarks only after checking data integrity.
    with connect(db_path) as conn:
        safety = evaluate_regime(
            conn,
            required_session,
            symbols=(SPY_TICKER, VIX_PROXY_TICKER),
        )

        if not safety.allowed:
            ctx.warnings.append(
                "regime blocked: " + ", ".join(safety.reasons)
            )
            return ctx

        ctx.benchmark_tokens = tuple(
            capture_decision_token(
                conn, ticker, required_session
            )
            for ticker in (SPY_TICKER, VIX_PROXY_TICKER)
        )

        spy_df = load_bars(conn, SPY_TICKER)
        vixy_df = load_bars(conn, VIX_PROXY_TICKER)
    if spy_df.empty:
        ctx.warnings.append("SPY data missing - cannot compute regime")
        return ctx
    ctx.cache_latest_date = spy_df.index[-1].date().isoformat()
    if vixy_df.empty:
        ctx.warnings.append(f"{VIX_PROXY_TICKER} data missing - vol gate skipped")
        vixy_df = None

    # Compute regime using VIXY trend instead of yfinance ^VIX
    regime = detect_regime(spy_df, vixy_df=vixy_df)
    ctx.regime = regime
    if not regime.is_tradeable:
        log.info("regime not tradeable: %s", regime.notes)
        # Continue anyway - the briefing should still report the situation
        # and the diagnose path may want to see the empty signal set

    # Never authorize entries from an incomplete valuation.
    from app.api.equity_logic import live_equity

    valuation = live_equity(db_path)
    ctx.valuation_complete = valuation.valuation_complete

    if not valuation.valuation_complete:
        ctx.warnings.append(
            "New entries blocked: incomplete account valuation"
        )
        ctx.warnings.extend(valuation.warnings)
        return ctx

    # Evaluate the universe
    selection_config = SelectionConfig(
        max_open_positions=engine.max_open_positions,
        max_spec_positions=1,
        max_new_per_sector_per_day=1,
    )

    with connect(db_path) as conn:
        valuation = live_equity(
            db_path,
            connection=conn,
            required_session=required_session,
        )

        if not valuation.valuation_complete:
            ctx.warnings.extend(valuation.warnings)
            ctx.valuation_complete = False
            return ctx

        realized_today = float(conn.execute(
            "SELECT COALESCE(SUM(pnl_dollars),0) "
            "FROM paper_trades WHERE closed_at_bar=?",
            (required_session.isoformat(),),
        ).fetchone()[0])

        active = conn.execute(
            "SELECT symbol, status FROM paper_positions "
            "WHERE status IN ('pending','open','partial')"
        ).fetchall()

        ctx.open_position_count = sum(
            r["status"] in ("open", "partial")
            for r in active
        )

        ctx.pending_position_count = sum(
            r["status"] == "pending"
            for r in active
        )

        currently_held = [r["symbol"] for r in active]

        ctx.account_equity = (
            valuation.equity
            if account_equity_override is None
            else account_equity_override
        )

    from math import isfinite

    if not isfinite(ctx.account_equity) or ctx.account_equity <= 0:
        ctx.warnings.append("Invalid account equity")
        return ctx

    budget = RiskBudget(
        account_equity=ctx.account_equity,
        risk_per_trade_pct=settings.risk_per_trade_pct,
        max_daily_loss_pct=settings.max_daily_loss_pct,
        max_open_positions=engine.max_open_positions,
        max_position_pct=25.0,
        realized_pnl_today=realized_today,
        open_positions_count=ctx.open_position_count + ctx.pending_position_count,
        today=required_session,
    )

    actionable: list[Signal] = []
    all_sigs: list[Signal] = []

    with connect(db_path) as conn:
        for sym in all_symbols():
            if not sym.is_tradeable or not sym.enabled:
                continue
            safety = evaluate_history(
                conn, sym.ticker, required_session
            )

            if not safety.allowed:
                ctx.warnings.append(
                    f"{sym.ticker}: "
                    + ", ".join(safety.reasons)
                )
                continue

            sym_df = load_bars(conn, sym.ticker)
            if sym_df.empty or len(sym_df) < 200:
                continue
            try:
                sig = evaluate_symbol(sym.ticker, sym_df, regime)
            except Exception as exc:  # noqa: BLE001
                ctx.warnings.append(f"evaluate_symbol({sym.ticker}): {exc}")
                continue
            all_sigs.append(sig)
            if sig.action == Action.BUY and regime.is_tradeable:
                sized = RiskManager.size_signal(sig, budget)
                if sized.is_actionable():
                    ctx.signal_tokens[sym.ticker] = (
                        capture_decision_token(
                            conn, sym.ticker,
                            required_session,
                        )
                    )

                    actionable.append(sized)

    ctx.all_signals = all_sigs
    ctx.actionable_signals = actionable

    # Selection

    sel = select_signals(actionable, selection_config, currently_open_tickers=currently_held)
    ctx.selected_signals = sel.selected

    return ctx

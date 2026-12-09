"""
Backtest engine: walks forward day-by-day, simulating live execution.

For each trading day in the test window:
  1. Refresh regime (SPY ADX + 200 EMA on bars up to today; VIX skipped in backtest)
  2. For each tradeable symbol with sufficient history:
       a. Evaluate strategy on bars[..today]
       b. Apply risk manager sizing with CURRENT equity
       c. Pass through selection layer (tier caps, sector caps)
  3. Open positions on the NEXT bar for selected signals
  4. Process all open positions on today's bar (stops, targets, trails)
  5. Update equity from realized P&L; reset daily loss counter at day boundary

Key invariants:
  - No look-ahead: at bar N, strategy sees only bars 0..N
  - Entries fill on bar N+1 (the bar AFTER signal generation)
  - Exits use bar N's OHLC to detect stop/target hits
  - Same evaluate_symbol() and select_signals() as live system
  - Risk manager sizes against compounded equity (not flat)

Output: list[ClosedTrade] plus the equity curve as a list of (date, equity).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable

import pandas as pd

from app.data.universe import UNIVERSE, Symbol, lookup
from app.indicators import atr as compute_atr
from app.risk import RiskBudget, RiskManager
from app.strategy.models import Action, RegimeState, Signal
from app.strategy.regime import detect_regime
from app.strategy.selection import SelectionConfig, select_signals
from app.strategy.trend_pullback import evaluate_symbol

from app.backtest.simulator import (
    ClosedTrade,
    ExitReason,
    PartialExit,
    SimulatedPosition,
)

log = logging.getLogger("barelyswingtrade.backtest")


@dataclass
class BacktestConfig:
    """Configurable knobs for a backtest run."""
    starting_equity: float = 25_000.0
    risk_per_trade_pct: float = 1.0
    max_daily_loss_pct: float = 2.0
    max_open_positions: int = 3
    max_position_pct: float = 25.0

    # Selection caps (passed to select_signals)
    max_spec_positions: int = 1
    max_new_per_sector_per_day: int = 1

    # Friction
    slippage_pct: float = 0.05      # 0.05% per fill (entry or exit)
    commission_per_trade: float = 0.0  # Robinhood is zero

    # Window
    start_date: date | None = None  # default: earliest cached bar + 200 (warmup)
    end_date: date | None = None    # default: latest cached bar

    # --- Tunable knobs for diagnostic-driven A/B/C tests ---
    # All three default to the original strategy behavior; backtest scripts
    # override them to test specific hypotheses.

    # Test A: maximum bars to hold an open position (default 14)
    max_hold_bars: int = 14

    # Test B: sectors to exclude from signal generation
    # Empty set = original universe; populated set = those sectors are skipped
    excluded_sectors: frozenset[str] = field(default_factory=frozenset)

    # Test C: override the regime gate's ADX threshold
    # None = use the strategy default (20); a number raises the bar
    regime_adx_override: float | None = None

    # A human-readable label for the test, written into the persisted
    # backtest_runs row for later identification.
    label: str = "baseline"


@dataclass
class BacktestResult:
    """Everything a backtest produces."""
    config: BacktestConfig
    trades: list[ClosedTrade] = field(default_factory=list)
    equity_curve: list[tuple[date, float]] = field(default_factory=list)
    signals_generated: int = 0
    signals_actionable: int = 0
    signals_taken: int = 0
    days_simulated: int = 0
    days_lockout: int = 0  # days we hit daily-loss limit


def _apply_slippage(price: float, side: str, slippage_pct: float) -> float:
    """Add friction to a fill price. side='buy' makes it worse; 'sell' too."""
    factor = slippage_pct / 100.0
    if side == "buy":
        return price * (1 + factor)
    return price * (1 - factor)


def run_backtest(
    config: BacktestConfig,
    price_data: dict[str, pd.DataFrame],
    spy_df: pd.DataFrame,
) -> BacktestResult:
    """
    Run the walk-forward backtest.

    Args:
        config: backtest parameters
        price_data: {symbol -> DataFrame with OHLCV, DatetimeIndex sorted asc}
        spy_df: SPY DataFrame (same shape) for regime detection
    """
    result = BacktestResult(config=config)

    # Establish the trading-day universe from SPY (the most reliable index)
    if spy_df.empty:
        raise ValueError("SPY price data is required for regime detection")
    trading_dates = list(spy_df.index)

    # Determine window
    if config.start_date is None:
        # Need 200 bars of warmup before first signal can fire
        if len(trading_dates) <= 210:
            raise ValueError(f"need at least 210 bars; got {len(trading_dates)}")
        start_idx = 210
    else:
        start_idx = next(
            (i for i, d in enumerate(trading_dates) if d.date() >= config.start_date),
            None,
        )
        if start_idx is None:
            raise ValueError(f"start_date {config.start_date} after last cached bar")
        start_idx = max(start_idx, 210)

    if config.end_date is None:
        end_idx = len(trading_dates) - 1
    else:
        end_idx = next(
            (i for i, d in enumerate(trading_dates) if d.date() > config.end_date),
            len(trading_dates),
        ) - 1

    # State
    equity = config.starting_equity
    realized_pnl_today = 0.0
    last_day_date: date | None = None
    open_positions: dict[int, SimulatedPosition] = {}  # id -> pos
    pending_entries: list[SimulatedPosition] = []  # filled on next bar
    next_position_id = 0
    closed_trades: list[ClosedTrade] = []

    selection_config = SelectionConfig(
        max_open_positions=config.max_open_positions,
        max_spec_positions=config.max_spec_positions,
        max_new_per_sector_per_day=config.max_new_per_sector_per_day,
    )

    # Pre-compute trade-tracking metadata for closed-trade output
    open_position_meta: dict[int, dict] = {}

    log.info(
        "backtest window: %s -> %s (%d bars)",
        trading_dates[start_idx].date(),
        trading_dates[end_idx].date(),
        end_idx - start_idx + 1,
    )

    for idx in range(start_idx, end_idx + 1):
        today_ts = trading_dates[idx]
        today = today_ts.date()
        result.days_simulated += 1

        # New day -> reset daily loss tracker
        if last_day_date is None or today != last_day_date:
            realized_pnl_today = 0.0
            last_day_date = today

        # ----------------------------------------------------------
        # 1. Fill pending entries on today's bar
        # ----------------------------------------------------------
        still_pending: list[SimulatedPosition] = []
        for pos in pending_entries:
            sym_df = price_data.get(pos.symbol)
            if sym_df is None or today_ts not in sym_df.index:
                # Symbol delisted or has no bar today - drop the pending entry
                continue
            today_bar = sym_df.loc[today_ts]
            entry_miss = pos.try_fill(today_bar, today)
            if entry_miss is not None:
                # Signal expired without a fill - no position opened
                continue
            # Filled successfully
            pid = next_position_id
            next_position_id += 1
            # Apply slippage to entry price
            pos.entry_price = _apply_slippage(pos.entry_price, "buy", config.slippage_pct)
            open_positions[pid] = pos
            result.signals_taken += 1
        pending_entries = still_pending  # always [] but explicit

        # ----------------------------------------------------------
        # 2. Process open positions: stops, targets, trails
        # ----------------------------------------------------------
        to_close: list[int] = []
        for pid, pos in open_positions.items():
            sym_df = price_data.get(pos.symbol)
            if sym_df is None or today_ts not in sym_df.index:
                continue
            today_bar = sym_df.loc[today_ts]
            exits = pos.process_bar(today_bar, today)
            for ex in exits:
                # Apply slippage to exit price too
                ex.exit_price = _apply_slippage(ex.exit_price, "sell", config.slippage_pct)
                # P&L from this partial exit
                cost_basis = pos.entry_price * ex.shares
                proceeds = ex.exit_price * ex.shares
                partial_pnl = proceeds - cost_basis - config.commission_per_trade
                realized_pnl_today += partial_pnl
                equity += partial_pnl
                meta = open_position_meta.get(pid, {})
                meta.setdefault("exits", []).append(ex)
            if pos.is_closed:
                to_close.append(pid)

        # Move closed positions to the trades list
        for pid in to_close:
            pos = open_positions.pop(pid)
            meta = open_position_meta.pop(pid, {})
            if not pos.is_filled:
                continue  # Never actually opened (entry_missed)
            trade = ClosedTrade(
                symbol=pos.symbol,
                sector=meta.get("sector", "unknown"),
                tier=meta.get("tier", "unknown"),
                quality=meta.get("quality", "unknown"),
                signal_bar_date=pos.signal_bar_date,
                entry_bar_date=pos.entry_bar_date or today,
                last_exit_date=today,
                entry_price=pos.entry_price,
                initial_stop=pos.initial_stop,
                target_1=pos.target_1,
                shares_initial=pos.shares_initial,
                initial_risk_per_share=pos.entry_price - pos.initial_stop,
                initial_risk_dollars=(pos.entry_price - pos.initial_stop) * pos.shares_initial,
                exits=meta.get("exits", []),
            )
            trade.finalize()
            closed_trades.append(trade)

        # ----------------------------------------------------------
        # 3. Generate new signals on today's bar
        # ----------------------------------------------------------
        # Regime check (uses bars up to and including today)
        spy_slice = spy_df.iloc[: idx + 1]
        # Look up VIXY bars from price_data; slice to today same way
        vixy_full = price_data.get("VIXY")
        if vixy_full is not None and not vixy_full.empty:
            # Slice VIXY to today's date or earlier (no look-ahead)
            vixy_slice = vixy_full[vixy_full.index <= trading_dates[idx]]
        else:
            vixy_slice = None
        regime = detect_regime(spy_slice, vixy_df=vixy_slice,
                               adx_min_override=config.regime_adx_override)

        if not regime.is_tradeable:
            # Skip signal generation today; positions still get managed
            result.equity_curve.append((today, equity))
            continue

        # Lockout check
        budget = RiskBudget(
            account_equity=equity,
            risk_per_trade_pct=config.risk_per_trade_pct,
            max_daily_loss_pct=config.max_daily_loss_pct,
            max_open_positions=config.max_open_positions,
            max_position_pct=config.max_position_pct,
            realized_pnl_today=realized_pnl_today,
            open_positions_count=len(open_positions) + len(pending_entries),
            today=today,
        )
        if budget.is_locked_out:
            result.days_lockout += 1
            result.equity_curve.append((today, equity))
            continue

        # Evaluate universe
        new_signals: list[Signal] = []
        for sym in UNIVERSE:
            if not sym.is_tradeable or not sym.enabled:
                continue
            # Test B knob: skip excluded sectors
            if sym.sector.value in config.excluded_sectors:
                continue
            # Don't open another position in a symbol we already hold
            already_open = any(p.symbol == sym.ticker for p in open_positions.values())
            if already_open:
                continue
            sym_df = price_data.get(sym.ticker)
            if sym_df is None or today_ts not in sym_df.index:
                continue
            bar_idx_for_symbol = sym_df.index.get_loc(today_ts)
            if isinstance(bar_idx_for_symbol, slice):
                continue
            try:
                sig = evaluate_symbol(sym.ticker, sym_df, regime, as_of_idx=bar_idx_for_symbol)
            except Exception as exc:  # noqa: BLE001
                log.debug("evaluate_symbol(%s) failed: %s", sym.ticker, exc)
                continue
            result.signals_generated += 1
            if sig.action == Action.BUY:
                # Size via risk manager (which respects equity / daily loss / max positions)
                sized = RiskManager.size_signal(sig, budget)
                if sized.is_actionable():
                    result.signals_actionable += 1
                    new_signals.append(sized)

        # Selection: tier and sector caps
        currently_open_tickers = [p.symbol for p in open_positions.values()] + \
                                  [p.symbol for p in pending_entries]
        sel = select_signals(
            new_signals, selection_config,
            currently_open_tickers=currently_open_tickers,
        )

        # Queue selected signals as pending entries for tomorrow
        for sig in sel.selected:
            pos = SimulatedPosition(
                symbol=sig.symbol,
                signal_bar_date=today,
                entry_zone_low=sig.entry_zone.low,
                entry_zone_high=sig.entry_zone.high,
                initial_stop=sig.stop_loss,
                target_1=sig.target_1,
                atr_at_signal=sig.indicators_snapshot.get("atr", 0.0),
                shares_initial=sig.position_shares,
                max_hold_bars=config.max_hold_bars,  # Test A knob
            )
            pending_entries.append(pos)
            # Track metadata for closed-trade reporting
            meta_key = id(pos)
            sym_meta = lookup(sig.symbol)
            open_position_meta[next_position_id + len(pending_entries) - 1] = {
                "sector": sym_meta.sector.value if sym_meta else "unknown",
                "tier": sym_meta.tier.value if sym_meta else "unknown",
                "quality": sig.quality.value,
                "exits": [],
            }

        result.equity_curve.append((today, equity))

    # Force-close any still-open positions at the end of the window
    final_date = trading_dates[end_idx].date()
    for pid, pos in list(open_positions.items()):
        if pos.is_filled and not pos.is_closed and pos.shares_remaining > 0:
            sym_df = price_data.get(pos.symbol)
            last_close = float(sym_df.loc[trading_dates[end_idx]]["close"]) if sym_df is not None else pos.entry_price
            forced_price = _apply_slippage(last_close, "sell", config.slippage_pct)
            forced_exit = PartialExit(
                symbol=pos.symbol,
                exit_date=final_date,
                exit_price=forced_price,
                shares=pos.shares_remaining,
                reason=ExitReason.MAX_HOLD,
            )
            meta = open_position_meta.pop(pid, {})
            meta.setdefault("exits", []).append(forced_exit)
            partial_pnl = (forced_price - pos.entry_price) * pos.shares_remaining
            equity += partial_pnl
            trade = ClosedTrade(
                symbol=pos.symbol,
                sector=meta.get("sector", "unknown"),
                tier=meta.get("tier", "unknown"),
                quality=meta.get("quality", "unknown"),
                signal_bar_date=pos.signal_bar_date,
                entry_bar_date=pos.entry_bar_date or final_date,
                last_exit_date=final_date,
                entry_price=pos.entry_price,
                initial_stop=pos.initial_stop,
                target_1=pos.target_1,
                shares_initial=pos.shares_initial,
                initial_risk_per_share=pos.entry_price - pos.initial_stop,
                initial_risk_dollars=(pos.entry_price - pos.initial_stop) * pos.shares_initial,
                exits=meta.get("exits", []),
            )
            trade.finalize()
            closed_trades.append(trade)

    result.trades = closed_trades
    if result.equity_curve and result.equity_curve[-1][1] != equity:
        result.equity_curve[-1] = (result.equity_curve[-1][0], equity)
    return result

"""
Position manager: tracks paper-traded positions through their lifecycle.

This is a paper-trading layer. It doesn't execute anything; it records:
  - What the scan recommended (an open candidate)
  - What we tell the system we actually entered at (manual confirmation)
  - The stop/target/chandelier as it moves with each daily bar
  - The exit event when stop/target/trail hits

Why this matters: paper-trading the recommendations is the out-of-sample
validation for the backtest. The whole point of paper-trading is to see
if real execution (with all its frictions) matches the backtest's
expectations.

Tables used (from existing schema):
  paper_positions: open + partial positions
  paper_trades:    closed positions

States:
  'pending'  - signal generated, awaiting human to confirm entry next morning
  'open'     - confirmed entry, full size
  'partial'  - target_1 hit, half sold, remainder on chandelier trail
  'closed'   - exited completely
  'cancelled'- recommendation was generated but human didn't act / market gapped
"""
from __future__ import annotations

import logging
import sqlite3
from math import isfinite
from dataclasses import dataclass
from datetime import date, datetime, timezone
from app.data.session_integrity import (
    completed_session,
    expected_sessions,
)
from app.data.decision_safety import (
    evaluate_position,
    capture_decision_token,
    require_decision_token,
    DecisionInvalidated,
)
from pathlib import Path
from typing import Iterable

from app.data.database import connect
from app.data.reconciliation import (
    quality_state, position_basis_held,
)
from app.data.reconciliation_service import write_transaction

log = logging.getLogger("barelyswingtrade.position_manager")


@dataclass
class PaperPosition:
    """An open or pending paper position."""
    position_id: int
    signal_id: int | None
    symbol: str
    opened_at: str
    opened_at_bar: str
    entry_price: float
    entry_zone_low: float
    shares: int
    stop_loss: float
    target_1: float
    initial_risk: float

    status: str           # 'pending'|'open'|'partial'|'closed'|'cancelled'
    shares_remaining: int
    current_stop: float
    high_water_price: float
    target_1_hit: bool
    notes: str | None = None

    # Lifecycle wiring (v0.10.0)
    atr_at_signal: float = 0.0
    max_hold_bars: int = 21
    bars_held: int = 0
    last_bar_processed: str | None = None

    # Signal grade for visibility (v0.10.2)
    quality: str | None = None


def _row_to_paper_position(row: sqlite3.Row) -> PaperPosition:
    return PaperPosition(
        position_id=row["position_id"],
        signal_id=row["signal_id"],
        symbol=row["symbol"],
        opened_at=row["opened_at"],
        opened_at_bar=row["opened_at_bar"],
        entry_price=row["entry_price"],
        entry_zone_low=row["entry_zone_low"] if "entry_zone_low" in row.keys() else 0.0,
        shares=row["shares"],
        stop_loss=row["stop_loss"],
        target_1=row["target_1"],
        initial_risk=row["initial_risk"],
        status=row["status"],
        shares_remaining=row["shares_remaining"],
        current_stop=row["current_stop"],
        high_water_price=row["high_water_price"],
        target_1_hit=bool(row["target_1_hit"]),
        notes=row["notes"],
        atr_at_signal=row["atr_at_signal"] if "atr_at_signal" in row.keys() else 0.0,
        max_hold_bars=row["max_hold_bars"] if "max_hold_bars" in row.keys() else 21,
        bars_held=row["bars_held"] if "bars_held" in row.keys() else 0,
        last_bar_processed=row["last_bar_processed"] if "last_bar_processed" in row.keys() else None,
        quality=row["quality"] if "quality" in row.keys() else None,
    )


def open_positions(db_path: Path) -> list[PaperPosition]:
    """Return all positions in 'open' or 'partial' status."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM paper_positions WHERE status IN ('open','partial')"
        ).fetchall()
    return [_row_to_paper_position(r) for r in rows]


def pending_positions(db_path: Path) -> list[PaperPosition]:
    """Positions where the signal was generated but entry not yet confirmed."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM paper_positions WHERE status = 'pending'"
        ).fetchall()
    return [_row_to_paper_position(r) for r in rows]


def create_pending_position(
    db_path: Path,
    signal_id: int | None,
    symbol: str,
    entry_zone_low: float,
    entry_zone_high: float,
    shares: int,
    stop_loss: float,
    target_1: float,
    signal_bar_date: date,
    atr_at_signal: float = 0.0,
    max_hold_bars: int = 21,
    quality: str | None = None,
    notes: str | None = None,
    *, decision_tokens=None,
) -> int | None:
    """
    Record a new signal as a pending position. The actual entry price
    will be set when the human confirms the entry the next morning.

    Returns the new position_id, OR None if a pending/open position
    already exists for this symbol (we don't create duplicates).

    atr_at_signal is recorded so the chandelier trail can compute
    correctly later (trail = high_water - 3 * atr_at_signal).

    quality is the signal grade ('A' or 'B') that produced this position.
    Kept for the lifetime of the position so reports can show grade
    even after the position closes.
    """
    # Guard against duplicates: if this symbol already has a pending or
    # open/partial position, skip. The next scan will see the existing
    # position and not propose another. Keeps the pending list clean
    # across multiple postclose runs on the same trading day.
    with write_transaction(db_path) as conn:
        if decision_tokens is not None:
            tokens = tuple(decision_tokens)

            if {t.symbol for t in tokens} != {
                symbol, "SPY", "VIXY"
            }:
                raise DecisionInvalidated(
                    "incomplete_signal_dependencies"
                )

            for token in tokens:
                if token.position_id is not None:
                    raise DecisionInvalidated(
                        "unexpected_position_dependency"
                    )

                if token.required_session != signal_bar_date:
                    raise DecisionInvalidated(
                        "signal_session_mismatch"
                    )

                require_decision_token(conn, token)

            from app.api.equity_logic import live_equity
            from app.data.engine_settings import get_engine_settings

            valuation = live_equity(
                db_path,
                connection=conn,
                required_session=signal_bar_date,
            )

            if not valuation.valuation_complete:
                raise DecisionInvalidated(
                    "incomplete_account_valuation"
                )

            capacity = get_engine_settings(
                db_path
            ).max_open_positions

            active_count = conn.execute(
                "SELECT COUNT(*) FROM paper_positions "
                "WHERE status IN ('pending','open','partial')"
            ).fetchone()[0]

            if active_count >= capacity:
                raise DecisionInvalidated(
                    "portfolio_capacity_reached"
                )


        if decision_tokens is not None:
            from app.config import get_settings

            settings = get_settings()
            equity = valuation.equity

            if not isfinite(equity) or equity <= 0:
                raise DecisionInvalidated(
                    "invalid_account_equity"
                )

            if not all(isfinite(v) for v in (
                entry_zone_low,
                entry_zone_high,
                stop_loss,
                target_1,
                shares,
            )):
                raise DecisionInvalidated(
                    "nonfinite_order_inputs"
                )

            if not (
                0 < stop_loss < entry_zone_low
                <= entry_zone_high < target_1
                and shares > 0
                and shares == int(shares)
            ):
                raise DecisionInvalidated(
                    "invalid_order_geometry"
                )

            risk_limit = (
                equity * settings.risk_per_trade_pct / 100
            )

            loss_limit = (
                equity * settings.max_daily_loss_pct / 100
            )

            if not (
                isfinite(risk_limit)
                and risk_limit > 0
                and isfinite(loss_limit)
                and loss_limit > 0
            ):
                raise DecisionInvalidated(
                    "invalid_risk_configuration"
                )

            proposed_risk = (
                entry_zone_high - stop_loss
            ) * shares

            proposed_notional = entry_zone_high * shares

            realized_today = float(conn.execute(
                "SELECT COALESCE(SUM(pnl_dollars),0) "
                "FROM paper_trades WHERE closed_at_bar=?",
                (signal_bar_date.isoformat(),),
            ).fetchone()[0])

            if not isfinite(realized_today):
                raise DecisionInvalidated(
                    "invalid_realized_pnl"
                )

            if realized_today <= -loss_limit:
                raise DecisionInvalidated(
                    "daily_loss_limit_reached"
                )

            if proposed_risk > risk_limit + 1e-8:
                raise DecisionInvalidated(
                    "position_risk_budget_changed"
                )

            if proposed_notional > equity * 0.25 + 1e-8:
                raise DecisionInvalidated(
                    "position_notional_budget_changed"
                )

        existing = conn.execute(
            "SELECT position_id, status FROM paper_positions "
            "WHERE symbol = ? AND status IN ('pending', 'open', 'partial')",
            (symbol,),
        ).fetchone()
        if existing is not None:
            log.info("skipping create_pending for %s: already %s (position %d)",
                     symbol, existing["status"], existing["position_id"])
            return None

        initial_risk = (entry_zone_high - stop_loss)  # use top of zone as the worst-case entry
        cur = conn.execute(
            """
            INSERT INTO paper_positions (
                signal_id, symbol, opened_at, opened_at_bar,
                entry_price, entry_zone_low, shares, stop_loss, target_1, initial_risk,
                atr_at_signal, max_hold_bars, quality,
                status, shares_remaining, current_stop, high_water_price,
                target_1_hit, bars_held, notes
            ) VALUES (?, ?, datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                      'pending', ?, ?, ?, 0, 0, ?)
            """,
            (
                signal_id, symbol, signal_bar_date.isoformat(),
                entry_zone_high,  # placeholder; will be updated on confirm
                entry_zone_low,
                shares, stop_loss, target_1, initial_risk,
                atr_at_signal, max_hold_bars, quality,
                shares, stop_loss, entry_zone_high,
                notes,
            ),
        )
        position_id = cur.lastrowid
    log.info("created pending position %d: %s shares=%d stop=%.2f target=%.2f atr=%.2f quality=%s",
             position_id, symbol, shares, stop_loss, target_1, atr_at_signal, quality or "-")
    return position_id


def confirm_entry(
    db_path: Path,
    position_id: int,
    fill_price: float,
    fill_date: date,
    *, decision_token=None,
) -> None:
    """Mark a pending position as actually filled at fill_price on fill_date."""
    with write_transaction(db_path) as conn:
        if decision_token is not None:
            if decision_token.position_id != position_id:
                raise DecisionInvalidated("position_mismatch")
            require_decision_token(conn, decision_token)

        # Get current to recompute risk
        row = conn.execute(
            "SELECT symbol, stop_loss, status FROM paper_positions WHERE position_id = ?",
            (position_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"position {position_id} not found")
        if row["status"] != "pending":
            raise ValueError(
                f"position {position_id} is not pending"
            )

        if quality_state(conn, row["symbol"]) == "quarantined":
            raise ValueError("history_quarantined")

        if position_basis_held(conn, position_id):
            raise ValueError("position_basis_unresolved")

        if not isfinite(fill_price) or fill_price <= row["stop_loss"]:
            raise ValueError("invalid_fill_price")

        new_risk = fill_price - row["stop_loss"]
        conn.execute(
            """
            UPDATE paper_positions
               SET entry_price = ?, opened_at_bar = ?, initial_risk = ?,
                   high_water_price = ?, status = 'open',
                   last_bar_processed = NULL
             WHERE position_id = ?
            """,
            (fill_price, fill_date.isoformat(), new_risk, fill_price, position_id),
        )
    log.info("confirmed entry: position %d filled at %.2f", position_id, fill_price)


def cancel_position(db_path: Path, position_id: int, reason: str, *, decision_token=None) -> None:
    """Mark a pending position as cancelled (e.g. gapped past zone, manual skip)."""
    with write_transaction(db_path) as conn:
        if decision_token is not None:
            if decision_token.position_id != position_id:
                raise DecisionInvalidated("position_mismatch")
            require_decision_token(conn, decision_token)

        cur = conn.execute(
            "UPDATE paper_positions SET status = 'cancelled', notes = ? WHERE position_id = ? AND status = 'pending'",
            (reason, position_id),
        )
        if cur.rowcount != 1:
            raise ValueError(
                f"position {position_id} is not pending"
            )

    log.info("cancelled position %d: %s", position_id, reason)


def update_position_on_bar(
    db_path: Path,
    position_id: int,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    bar_date: date,
    *, decision_token=None,
) -> dict | None:
    """
    Process one daily bar for an open position. Returns dict describing
    any state change (target hit, stop hit, max-hold exit, etc.) or None
    if nothing happened.

    Order matches simulator.py logic exactly so paper-trade behavior
    mirrors backtest behavior:
      1. Gap down through stop -> close at open
      2. Intraday stop hit -> close at stop
      3. Target_1 hit -> sell half, move stop to breakeven, status=partial
      4. Update high-water mark
      5. Chandelier trail (after target_1) -> may exit at trailed stop
      6. Max-hold force exit -> close at bar_close

    Idempotency: if last_bar_processed >= bar_date, skip the bar. This
    protects against accidental re-runs of the same scan day, which would
    otherwise double-count bars_held and potentially miss/double-trigger
    transitions.

    The atr_at_signal field on the position is used for the chandelier
    trail. If atr_at_signal is 0 (legacy positions or unset), the
    chandelier trail won't engage.
    """
    with write_transaction(db_path) as conn:
        if decision_token is not None:
            if decision_token.position_id != position_id:
                raise DecisionInvalidated("position_mismatch")
            require_decision_token(conn, decision_token)

        row = conn.execute(
            "SELECT * FROM paper_positions WHERE position_id = ?", (position_id,)
        ).fetchone()
        if row is None or row["status"] not in ("open", "partial"):
            return None

        pos = _row_to_paper_position(row)
        chandelier_atr_mult = 3.0

        # Idempotency check: don't reprocess a bar we've already advanced past
        if pos.last_bar_processed and pos.last_bar_processed >= bar_date.isoformat():
            log.debug("position %d: bar %s already processed (last=%s); skipping",
                      position_id, bar_date, pos.last_bar_processed)
            return None

        # 1. Gap down through stop -> close at open (worse than -1R)
        if bar_open <= pos.current_stop:
            return _close_position(
                conn, pos, bar_open, pos.shares_remaining, "stop_gap", bar_date,
            )

        # 2. Intraday stop hit
        if bar_low <= pos.current_stop:
            return _close_position(
                conn, pos, pos.current_stop, pos.shares_remaining, "stop", bar_date,
            )

        # 3. Target 1 hit (only if not yet hit)
        state_change = None
        if not pos.target_1_hit and bar_high >= pos.target_1:
            half = pos.shares_remaining // 2
            if half > 0:
                _record_partial_exit(
                    conn, pos, pos.target_1, half, "target_1", bar_date,
                )
                pos.shares_remaining -= half
                pos.target_1_hit = True
                new_stop = max(pos.current_stop, pos.entry_price)
                conn.execute(
                    """UPDATE paper_positions
                          SET status='partial', shares_remaining=?,
                              current_stop=?, target_1_hit=1
                        WHERE position_id=?""",
                    (pos.shares_remaining, new_stop, pos.position_id),
                )
                pos.current_stop = new_stop
                state_change = {"event": "target_1_hit", "shares_sold": half}

        # 4. Update high-water mark
        if bar_high > pos.high_water_price:
            pos.high_water_price = bar_high
            conn.execute(
                "UPDATE paper_positions SET high_water_price=? WHERE position_id=?",
                (pos.high_water_price, pos.position_id),
            )

        # 5. Chandelier trail (after target_1 hit, only if we have ATR)
        if pos.target_1_hit and pos.shares_remaining > 0 and pos.atr_at_signal > 0:
            trail_stop = pos.high_water_price - chandelier_atr_mult * pos.atr_at_signal
            if trail_stop > pos.current_stop:
                pos.current_stop = trail_stop
                conn.execute(
                    "UPDATE paper_positions SET current_stop=? WHERE position_id=?",
                    (pos.current_stop, pos.position_id),
                )
            # If close ≤ trailed stop, exit at the trailed stop
            if bar_close <= pos.current_stop:
                return _close_position(
                    conn, pos, pos.current_stop, pos.shares_remaining,
                    "trailed_chandelier", bar_date,
                )

        # 6. Increment bars_held and check max-hold force exit
        new_bars_held = pos.bars_held + 1
        conn.execute(
            "UPDATE paper_positions SET bars_held=?, last_bar_processed=? WHERE position_id=?",
            (new_bars_held, bar_date.isoformat(), pos.position_id),
        )
        pos.bars_held = new_bars_held

        if pos.bars_held >= pos.max_hold_bars and pos.shares_remaining > 0:
            return _close_position(
                conn, pos, bar_close, pos.shares_remaining,
                "max_hold_force_exit", bar_date,
            )

        return state_change


def advance_open_positions(db_path: Path) -> list[dict]:
    """
    Process the most recent cached daily bar through every open/partial
    position. Called by the postclose scan after cache refresh, so each
    position advances one day per scan run.

    Returns a list of state-change dicts (one per position that had an
    event today: target_1_hit, closed/stop, max_hold_force_exit, etc.).
    Positions with no transition still get their bars_held incremented
    but aren't included in the returned list (to keep the briefing
    surface to just "interesting" events).

    Uses idempotency check inside update_position_on_bar to avoid
    double-processing if the scan re-runs.
    """
    from app.data.cache import load_bars

    try:
        required_session = completed_session(
            datetime.now(timezone.utc)
        )
    except Exception as exc:
        log.error(
            "position advancement blocked: calendar unavailable (%s)",
            type(exc).__name__,
        )
        return []

    open_pos = open_positions(db_path)
    if not open_pos:
        return []

    activity: list[dict] = []
    for p in open_pos:
        with connect(db_path) as conn:
            current = conn.execute(
                "SELECT * FROM paper_positions WHERE position_id=?",
                (p.position_id,),
            ).fetchone()

            if current is None or current["status"] not in ("open", "partial"):
                continue

            p = _row_to_paper_position(current)

            safety = evaluate_position(
                conn,
                p.symbol,
                p.position_id,
                required_session,
            )

            if not safety.allowed:
                log.warning(
                    "position advancement blocked for %s (%d): %s",
                    p.symbol,
                    p.position_id,
                    ", ".join(safety.reasons),
                )
                activity.append({
                    "event": "data_integrity_hold",
                    "position_id": p.position_id,
                    "symbol": p.symbol,
                    "reason": ", ".join(safety.reasons),
                })
                continue

            decision_token = capture_decision_token(
                conn, p.symbol,
                required_session, p.position_id,
            )

            df = load_bars(conn, p.symbol)
        if df.empty:
            log.warning("position %d (%s): no bars in cache, skipping advance",
                        p.position_id, p.symbol)
            continue

        last_row = df.iloc[-1]
        last_bar_date = df.index[-1].date()

        # Never silently skip unprocessed trading sessions.
        try:
            baseline = date.fromisoformat(
                p.last_bar_processed or p.opened_at_bar
            )

            if baseline > last_bar_date:
                raise ValueError("position_date_ahead_of_cache")

            sessions = expected_sessions(
                baseline, last_bar_date
            )

            missed = [
                session for session in sessions
                if baseline < session < last_bar_date
            ]

            if missed:
                reason = (
                    "unprocessed_sessions: "
                    + ", ".join(
                        session.isoformat()
                        for session in missed
                    )
                )

                activity.append({
                    "event": "data_integrity_hold",
                    "position_id": p.position_id,
                    "symbol": p.symbol,
                    "reason": reason,
                })
                continue

        except Exception as exc:
            activity.append({
                "event": "data_integrity_hold",
                "position_id": p.position_id,
                "symbol": p.symbol,
                "reason": (
                    "session_continuity_unavailable: "
                    + type(exc).__name__
                ),
            })
            continue


        # Don't process bars from before the position was even opened
        if last_bar_date.isoformat() <= p.opened_at_bar:
            log.debug("position %d (%s): latest bar %s pre-dates opening %s",
                      p.position_id, p.symbol, last_bar_date, p.opened_at_bar)
            continue

        try:
            result = update_position_on_bar(
                db_path=db_path,
                position_id=p.position_id,
                bar_open=float(last_row["open"]),
                bar_high=float(last_row["high"]),
                bar_low=float(last_row["low"]),
                bar_close=float(last_row["close"]),
                bar_date=last_bar_date,
                decision_token=decision_token,
            )
        except DecisionInvalidated as exc:
            activity.append({
                "event": "data_integrity_hold",
                "position_id": p.position_id,
                "symbol": p.symbol,
                "reason": str(exc),
            })
            continue

        if result:
            result["position_id"] = p.position_id
            result["symbol"] = p.symbol
            result["bar_date"] = last_bar_date.isoformat()
            activity.append(result)

    return activity


def _record_partial_exit(
    conn: sqlite3.Connection,
    pos: PaperPosition,
    exit_price: float,
    shares: int,
    reason: str,
    bar_date: date,
) -> None:
    pnl_dollars = (exit_price - pos.entry_price) * shares
    pnl_r = pnl_dollars / (pos.initial_risk * pos.shares) if pos.initial_risk and pos.shares else 0
    conn.execute(
        """
        INSERT INTO paper_trades (
            position_id, symbol, opened_at_bar, closed_at_bar,
            entry_price, exit_price, shares, exit_reason,
            pnl_dollars, pnl_r, bars_held, quality
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            pos.position_id, pos.symbol, pos.opened_at_bar, bar_date.isoformat(),
            pos.entry_price, exit_price, shares, reason,
            pnl_dollars, pnl_r, pos.bars_held, pos.quality,
        ),
    )


def _close_position(
    conn: sqlite3.Connection,
    pos: PaperPosition,
    exit_price: float,
    shares: int,
    reason: str,
    bar_date: date,
) -> dict:
    _record_partial_exit(conn, pos, exit_price, shares, reason, bar_date)
    conn.execute(
        "UPDATE paper_positions SET status='closed', shares_remaining=0 WHERE position_id=?",
        (pos.position_id,),
    )
    pnl = (exit_price - pos.entry_price) * shares
    log.info("closed position %d (%s): %d shares @ %.2f, P&L $%.2f (%s)",
             pos.position_id, pos.symbol, shares, exit_price, pnl, reason)
    return {"event": "closed", "reason": reason, "exit_price": exit_price,
            "shares_sold": shares, "pnl_dollars": pnl}


def get_position_status(db_path: Path, position_id: int) -> str | None:
    """Return the status of a position, or None if it doesn't exist."""
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM paper_positions WHERE position_id = ?",
            (position_id,),
        ).fetchone()
    return row["status"] if row else None


def adjust_stop(db_path: Path, position_id: int, new_stop: float) -> float:
    """Manually raise the stop on an open/partial position.

    RAISE-ONLY by design: new_stop must be strictly greater than the current
    stop. Lowering a stop widens risk and is rejected — the manual override
    can only tighten risk, never loosen it. Returns the new current_stop.

    Raises ValueError on: missing position, wrong status, non-positive stop,
    or an attempt to lower/equal the stop. Callers (the API) translate these
    into HTTP 404/409.
    """
    with write_transaction(db_path) as conn:
        row = conn.execute(
            "SELECT symbol, status, current_stop FROM paper_positions WHERE position_id = ?",
            (position_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"position {position_id} not found")
        if row["status"] not in ("open", "partial"):
            raise ValueError(
                f"position {position_id} is '{row['status']}', not open/partial")
        if quality_state(conn, row["symbol"]) == "quarantined":
            raise ValueError("history_quarantined")

        if position_basis_held(conn, position_id):
            raise ValueError("position_basis_unresolved")

        if not isfinite(new_stop) or new_stop <= 0:
            raise ValueError("new_stop must be positive")
        if new_stop <= row["current_stop"]:
            raise ValueError(
                f"new_stop {new_stop:.2f} must be ABOVE current stop "
                f"{row['current_stop']:.2f} (raise-only; lowering widens risk)")
        conn.execute(
            "UPDATE paper_positions SET current_stop=? WHERE position_id=?",
            (new_stop, position_id),
        )
    log.info("adjusted stop: position %d -> %.2f", position_id, new_stop)
    return new_stop

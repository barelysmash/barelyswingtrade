"""
Auto-confirm engine: turns pending positions into filled positions
automatically, based on whether the latest closed daily bar entered the
entry zone. Paper-only today (via PaperExecutor); real-ready via the
Executor seam.

Runs inside the daily scan loop, beside advance_open_positions. Order
matters: this must process pendings that existed BEFORE this scan created
new ones — so it is called before new pendings are written in postclose.

Kill switch: enabled=False makes it a no-op (logs and returns empty). This
exists for the eventual real-money phase, where you want a one-flag pause.
"""
from __future__ import annotations

import logging
from pathlib import Path

from datetime import date, datetime, timezone
from app.data.session_integrity import (
    completed_session,
    expected_sessions,
)
from app.data.decision_safety import (
    evaluate_position,
    capture_decision_token,
    DecisionInvalidated,
)


from .decision import decide_entry, Bar, Decision
from .execution import Executor, PaperExecutor

log = logging.getLogger("barelyswingtrade.autoconfirm")


def auto_confirm_pendings(db_path: Path, executor: Executor | None = None,
                          enabled: bool = True) -> list[dict]:
    """Evaluate every pending against its latest closed daily bar.

    Returns a list of action dicts (filled / cancelled), one per pending
    that changed state. WAIT pendings are left untouched and not returned.
    """
    if not enabled:
        log.info("auto-confirm disabled (kill switch); no action taken")
        return []

    try:
        required_session = completed_session(
            datetime.now(timezone.utc)
        )
    except Exception as exc:
        log.error(
            "auto-confirm blocked: calendar unavailable (%s)",
            type(exc).__name__,
        )
        return []

    executor = executor or PaperExecutor()

    # Local imports so this module imports cleanly in unit tests.
    from app.portfolio import pending_positions, cancel_position
    from app.portfolio.position_manager import _row_to_paper_position
    from app.data.cache import load_bars
    from app.data.database import connect
    from app.data.reconciliation_service import write_transaction
    from app.data.decision_safety import require_decision_token

    pendings = pending_positions(db_path)
    if not pendings:
        return []

    from app.data.engine_settings import get_engine_settings
    _engine = get_engine_settings(db_path)
    actions: list[dict] = []
    for p in pendings:
        with connect(db_path) as conn:
            current = conn.execute(
                "SELECT * FROM paper_positions WHERE position_id=?",
                (p.position_id,),
            ).fetchone()

            if current is None or current["status"] not in ("pending",):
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
                    "auto-confirm blocked for %s (%d): %s",
                    p.symbol,
                    p.position_id,
                    ", ".join(safety.reasons),
                )
                continue

            decision_token = capture_decision_token(
                conn, p.symbol,
                required_session, p.position_id,
            )

            df = load_bars(conn, p.symbol)
        if df.empty:
            log.warning("pending %d (%s): no bars in cache; leaving pending",
                        p.position_id, p.symbol)
            continue

        last = df.iloc[-1]
        last_date = df.index[-1].date()

        # Don't fill on a bar that predates the signal (no look-back fills).
        baseline = date.fromisoformat(
            p.last_bar_processed or p.opened_at_bar
        )

        if last_date <= baseline:
            continue

        try:
            sessions = expected_sessions(
                baseline, last_date
            )

            if tuple(
                d for d in sessions if d > baseline
            ) != (last_date,):
                log.warning(
                    "pending %d (%s): missed sessions; review required",
                    p.position_id, p.symbol,
                )
                continue

        except Exception as exc:
            log.warning(
                "pending %d: session continuity unavailable: %s",
                p.position_id, type(exc).__name__,
            )
            continue

        # entry_price on a pending == zone_high; entry_zone_low is the low
        # bound (0.0 for legacy positions -> decide_entry treats as unknown).
        zone_high = p.entry_price
        zone_low = getattr(p, "entry_zone_low", 0.0) or 0.0

        dec = decide_entry(
            zone_high=zone_high,
            zone_low=zone_low,
            stop_loss=p.stop_loss,
            target_1=p.target_1,
            bar=Bar(open=float(last["open"]), high=float(last["high"]),
                    low=float(last["low"]), close=float(last["close"])),
            min_rr=_engine.min_rr,
        )

        if dec.decision == Decision.GO:
            try:
                executor.fill(
                    db_path, p.position_id,
                    dec.fill_price, last_date,
                    decision_token=decision_token,
                )
            except DecisionInvalidated as exc:
                log.warning(
                    "fill invalidated for %s: %s",
                    p.symbol, exc,
                )
                continue
            actions.append({"position_id": p.position_id, "symbol": p.symbol,
                            "action": "filled", "fill_price": dec.fill_price,
                            "bar_date": last_date.isoformat(), "reason": dec.reason})
        elif dec.decision == Decision.NOGO_CANCEL:
            try:
                cancel_position(
                    db_path, p.position_id,
                    f"auto-cancel: {dec.reason}",
                    decision_token=decision_token,
                )
            except DecisionInvalidated as exc:
                log.warning(
                    "cancellation invalidated for %s: %s",
                    p.symbol, exc,
                )
                continue
            actions.append({"position_id": p.position_id, "symbol": p.symbol,
                            "action": "cancelled", "bar_date": last_date.isoformat(),
                            "reason": dec.reason})
        else:  # WAIT
            # Record successful evaluation of this session.
            # Do not advance the cursor on a failed decision.
            try:
                with write_transaction(db_path) as conn:
                    require_decision_token(
                        conn, decision_token
                    )

                    conn.execute(
                        "UPDATE paper_positions "
                        "SET last_bar_processed=? "
                        "WHERE position_id=? AND status='pending'",
                        (last_date.isoformat(), p.position_id),
                    )

            except DecisionInvalidated as exc:
                log.warning(
                    "WAIT cursor invalidated for %s: %s",
                    p.symbol, exc,
                )
                continue
            log.debug("pending %d (%s): %s", p.position_id, p.symbol, dec.reason)

    return actions

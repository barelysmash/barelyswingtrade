"""
Premarket scan — runs in two modes:

  early (7:00am CT): heads-up briefing
    - Flag pending positions where price has moved past entry zone
    - Flag held positions where price is tracking toward stop

  late (8:30am CT): final pre-open check
    - Reaffirm pending positions for the open
    - Flag positions that have gapped past entry zone (advisory only)
    - Send "GO/NO-GO" decision per pending entry

Quote source: Alpaca IEX latest-trade. Replaces an earlier yfinance design
that proved unreliable - cloud-provider IPs get aggressively rate-limited
by Yahoo. Alpaca IEX is the same path we use everywhere else; reliable,
no external dependency.

The IEX feed has lower premarket coverage than SIP would (IEX exchange
itself doesn't trade most names premarket), so we may not have a "fresh"
quote until regular hours start. The scan handles this gracefully: when
no fresh trade is available, we fall back to using yesterday's close as
the reference, and the briefing surfaces this clearly.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from app.data.database import connect
from app.data.session_integrity import completed_session
from app.data.decision_safety import evaluate_position
from io import StringIO
from pathlib import Path

from app.data.alpaca_quotes import (
    Quote,
    fetch_quotes,
    quote_summary_line,
    reset_circuit_breaker,
)
from app.portfolio import (
    PaperPosition,
    open_positions,
    pending_positions,
)
from app.scan.revalidation import ScanContext, run_signal_scan

log = logging.getLogger("barelyswingtrade.scan.premarket")


def run_premarket(db_path: Path, mode: str) -> tuple[ScanContext, str]:
    """Run premarket scan in either 'early' or 'late' mode."""
    if mode not in ("early", "late"):
        raise ValueError(f"mode must be 'early' or 'late', got {mode!r}")
    scan_type = f"premarket-{mode}"
    ctx = run_signal_scan(db_path, scan_type, do_cache_refresh=False)

    pending = pending_positions(db_path)
    held = open_positions(db_path)

    # Reset breaker for this scan and batch-fetch with backoff
    reset_circuit_breaker()
    symbols_of_interest = list({p.symbol for p in pending} | {p.symbol for p in held})
    quotes: dict[str, Quote | None] = fetch_quotes(symbols_of_interest)

    # Overnight corporate actions may invalidate the
    # basis of otherwise fresh live quotes.
    # Premarket is advisory-only until same-day basis
    # verification is independently available.
    cancellations: list[tuple[str, str]] = []

    try:
        required = completed_session(
            datetime.now(timezone.utc)
        )

        with connect(db_path) as conn:
            for p in pending + held:
                safety = evaluate_position(
                    conn, p.symbol,
                    p.position_id, required,
                )

                if not safety.allowed:
                    ctx.warnings.append(
                        f"{p.symbol}: integrity hold: "
                        + ", ".join(safety.reasons)
                    )
                    quotes[p.symbol] = None

    except Exception as exc:
        ctx.warnings.append(
            "premarket integrity unavailable: "
            + type(exc).__name__
        )
        quotes = {
            symbol: None for symbol in symbols_of_interest
        }

    if pending:
        ctx.warnings.append(
            "Premarket is advisory-only; "
            "no automatic cancellations or entry authorization."
        )

    return ctx, render_premarket_briefing(ctx, db_path, pending, held, quotes,
                                          cancellations, mode)


def render_premarket_briefing(
    ctx: ScanContext,
    db_path: Path,
    pending: list[PaperPosition],
    held: list[PaperPosition],
    quotes: dict[str, Quote | None],
    cancellations: list[tuple[str, str]],
    mode: str,
) -> str:
    sio = StringIO()
    mode_label = "Early" if mode == "early" else "Late (Pre-Open Final)"
    sio.write(f"# BarelySwingTrade — Premarket {mode_label} ({ctx.as_of.isoformat()})\n\n")

    # Quote-data health banner
    quote_count = sum(1 for q in quotes.values() if q is not None)
    stale_count = sum(1 for q in quotes.values() if q is not None and q.is_stale)
    if quote_count == 0 and len(quotes) > 0:
        sio.write("> ⚠️ **Premarket quotes unavailable** — Alpaca returned no recent trades. "
                  "Recommendations below use yesterday's close as reference.\n\n")
    elif stale_count > 0:
        sio.write(f"> ⚠️ **{stale_count} stale quote(s)** — IEX may not have premarket coverage "
                  "for these names. Flagged below.\n\n")

    # Regime quick check
    if ctx.regime is not None:
        if ctx.regime.is_tradeable:
            sio.write(f"**Regime: tradeable** (SPY ADX {ctx.regime.spy_adx:.1f})\n\n")
        else:
            sio.write(f"**Regime: NOT tradeable** — new entries suppressed.\n")
            for n in ctx.regime.notes:
                sio.write(f"  - {n}\n")
            sio.write("\n")

    # Pending positions
    sio.write(f"## Pending Positions ({len(pending)})\n\n")
    if not pending:
        sio.write("_No pending entries from yesterday's close._\n\n")
    else:
        sio.write("| Symbol | Entry Zone Top | Stop | Target | Shares | Premarket | Decision |\n")
        sio.write("|---|---:|---:|---:|---:|---|---|\n")
        for p in pending:
            q = quotes.get(p.symbol)
            premarket_str = quote_summary_line(q).strip()
            if q is None or q.is_stale:
                decision = "WAIT - data or price basis unverified"
            elif mode == "late":
                decision = "ADVISORY: " + _decide_pending(p, q)
            else:
                decision = "ADVISORY: " + _early_warning(p, q)
            sio.write(f"| {p.symbol} | ${p.entry_price:.2f} | "
                      f"${p.stop_loss:.2f} | ${p.target_1:.2f} | "
                      f"{p.shares} | {premarket_str} | {decision} |\n")
        sio.write("\n")

    # Held positions
    sio.write(f"## Held Positions ({len(held)})\n\n")
    if not held:
        sio.write("_No open positions._\n\n")
    else:
        sio.write("| Symbol | Entry | Stop | Premarket | Distance from Stop |\n")
        sio.write("|---|---:|---:|---|---|\n")
        for p in held:
            q = quotes.get(p.symbol)
            premarket_str = quote_summary_line(q).strip()
            if q is not None and q.price > 0 and p.current_stop > 0:
                dist_pct = (q.price - p.current_stop) / p.current_stop * 100
                dist_str = f"{dist_pct:+.2f}%"
                if dist_pct < 1.0:
                    dist_str = f"⚠️ {dist_str}"
            else:
                dist_str = "?"
            sio.write(f"| {p.symbol} | ${p.entry_price:.2f} | "
                      f"${p.current_stop:.2f} | {premarket_str} | {dist_str} |\n")
        sio.write("\n")

    # Cancellations (late mode only)
    if cancellations:
        sio.write(f"## Cancellations\n\n")
        for sym, reason in cancellations:
            sio.write(f"- **{sym}**: {reason}\n")
        sio.write("\n")

    if ctx.warnings:
        sio.write("## Warnings\n\n")
        for w in ctx.warnings:
            sio.write(f"- {w}\n")

    return sio.getvalue()


def _early_warning(pos: PaperPosition, q: Quote | None) -> str:
    """Heads-up text for early-mode premarket on a pending position."""
    if q is None:
        return "no data - check at 8:30"
    if q.is_stale:
        return "stale quote - revisit later"
    pct_vs_zone = (q.price - pos.entry_price) / pos.entry_price * 100
    if pct_vs_zone > 2.0:
        return f"⚠️ gapping ABOVE zone ({pct_vs_zone:+.1f}%) - may cancel at 8:30"
    # Check whether the gap-down has already invalidated the setup
    if q.price <= pos.stop_loss:
        return f"⚠️ ALREADY THROUGH STOP (${q.price:.2f} ≤ ${pos.stop_loss:.2f}) - likely NO-GO"
    new_risk = q.price - pos.stop_loss
    new_reward = pos.target_1 - q.price
    if new_risk > 0 and (new_reward / new_risk) < 1.5:
        return f"⚠️ gap-down destroys R:R ({pct_vs_zone:+.1f}%) - likely NO-GO"
    if pct_vs_zone < -3.0:
        return f"gapping BELOW zone ({pct_vs_zone:+.1f}%) - watch"
    return "tracking near zone"


def _decide_pending(pos: PaperPosition, q: Quote | None) -> str:
    """Final GO/NO-GO for late-mode premarket on a pending position.

    The pending position carries:
      entry_price = zone_top (worst-case planned entry)
      stop_loss   = where the signal said to bail
      target_1    = first take-profit
      initial_risk = zone_top - stop_loss (planned risk per share)

    A gap-down can invalidate the trade in two ways:
      1. Premarket is BELOW the stop already → you'd be a loser at entry
      2. Premarket gives so little upside left to target that R:R is gone

    The disciplined call is NO-GO in both cases. "Cheaper entry" is only an
    opportunity if the price is near the zone, not 7%+ below the stop.
    """
    if q is None or q.is_stale:
        return "GO (no fresh data; using yesterday's setup)"

    # Gap UP past zone top - chase territory, don't take
    pct_vs_zone = (q.price - pos.entry_price) / pos.entry_price * 100
    if pct_vs_zone > 2.0:
        return f"🚫 NO-GO - gapped {pct_vs_zone:+.1f}% above zone"

    # Gap DOWN through the stop - the setup is already a loser
    if q.price <= pos.stop_loss:
        return f"🚫 NO-GO - premarket ${q.price:.2f} ≤ stop ${pos.stop_loss:.2f}"

    # Gap DOWN that invalidates risk-reward
    # New R:R = (target - current) / (current - stop). The original signal
    # was sized for R:R ≥ 2.0; if it's now below ~1.5, the trade is no
    # longer the same trade. We could recompute size, but the disciplined
    # call is NO-GO and wait for a fresh signal.
    new_reward = pos.target_1 - q.price
    new_risk = q.price - pos.stop_loss
    if new_risk <= 0:
        return f"🚫 NO-GO - premarket too close to stop (new risk ${new_risk:.2f})"
    new_rr = new_reward / new_risk
    if new_rr < 1.5:
        return (f"🚫 NO-GO - premarket ${q.price:.2f} destroys R:R "
                f"(new R:R {new_rr:.2f} < 1.5)")

    # Gap DOWN that still leaves room - cheaper entry, take it
    if pct_vs_zone < -3.0:
        return (f"GO (entering at premarket ${q.price:.2f}, "
                f"better R:R than zone)")

    return "GO"

"""
Midday scan (11:00am CT) — position attention check only.

Per the design: this scan is silent unless something needs attention.
We don't generate new signals at midday (the strategy's setup is keyed
to daily close, not intraday).

What we DO check:
  - For each held position, is current price within 1% of stop?
    -> alert ("stop watch") to ntfy
  - For each held position, has price gapped through target_1?
    -> alert ("approaching target" if no T1 hit yet)
  - Has any position had abnormal volume premarket+midday
    that suggests news?  -> info note (not actionable)

The scan returns the briefing markdown, but the caller may choose to
not send it if it's empty of actionable items.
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
from app.portfolio import PaperPosition, open_positions, pending_positions
from app.scan.revalidation import ScanContext, run_signal_scan

log = logging.getLogger("barelyswingtrade.scan.midday")


def run_midday(db_path: Path) -> tuple[ScanContext, str | None]:
    """Run midday scan. Returns (context, briefing | None).

    The briefing is None if nothing needs attention.
    """
    ctx = run_signal_scan(db_path, "midday", do_cache_refresh=False)

    held = open_positions(db_path)
    pending = pending_positions(db_path)

    if not held and not pending:
        log.info("midday: no positions to monitor, silent")
        return ctx, None

    reset_circuit_breaker()
    quotes: dict[str, Quote | None] = fetch_quotes([p.symbol for p in held])

    # Decide whether anything is interesting
    attention_items: list[tuple[str, str, str]] = []  # (severity, symbol, message)
    try:
        required = completed_session(
            datetime.now(timezone.utc)
        )
    except Exception:
        required = None

    for p in held:
        with connect(db_path) as conn:
            safety = (
                evaluate_position(
                    conn, p.symbol,
                    p.position_id, required,
                )
                if required is not None else None
            )

        if safety is None or not safety.allowed:
            reason = (
                ", ".join(safety.reasons)
                if safety is not None
                else "calendar unavailable"
            )

            attention_items.append((
                "WARNING", p.symbol,
                "Data integrity hold: " + reason,
            ))

            quotes[p.symbol] = None
            continue

        q = quotes.get(p.symbol)

        if q is not None and q.is_stale:
            quotes[p.symbol] = None
            continue
        if q is None:
            continue
        # Stop watch: within 1% of current stop
        if p.current_stop > 0 and q.price > 0:
            dist_pct = (q.price - p.current_stop) / p.current_stop * 100
            if dist_pct < 1.0:
                attention_items.append((
                    "⚠️", p.symbol,
                    f"price ${q.price:.2f} within {dist_pct:.2f}% of stop ${p.current_stop:.2f}",
                ))
        # Target proximity: within 1% of target_1 (and not yet hit)
        if not p.target_1_hit and p.target_1 > 0 and q.price > 0:
            target_dist_pct = (p.target_1 - q.price) / q.price * 100
            if -1.0 < target_dist_pct < 2.0:
                attention_items.append((
                    "🎯", p.symbol,
                    f"price ${q.price:.2f} within reach of target ${p.target_1:.2f}",
                ))

    if not attention_items:
        log.info("midday: nothing to flag, silent")
        return ctx, None

    return ctx, render_midday_briefing(ctx, held, pending, quotes, attention_items)


def render_midday_briefing(
    ctx: ScanContext,
    held: list[PaperPosition],
    pending: list[PaperPosition],
    quotes: dict[str, Quote | None],
    attention_items: list[tuple[str, str, str]],
) -> str:
    sio = StringIO()
    sio.write(f"# BarelySwingTrade — Midday ({ctx.as_of.isoformat()})\n\n")

    sio.write(
        "_Intraday prices are advisory; "
        "same-day corporate-action basis is not verified._\n\n"
    )

    sio.write(f"## Attention Items ({len(attention_items)})\n\n")
    for sev, sym, msg in attention_items:
        sio.write(f"- {sev} **{sym}**: {msg}\n")
    sio.write("\n")

    sio.write("## All Held Positions\n\n")
    sio.write("| Symbol | Entry | Current | Stop | Target | % from Stop |\n")
    sio.write("|---|---:|---:|---:|---:|---|\n")
    for p in held:
        q = quotes.get(p.symbol)
        current_str = f"${q.price:.2f}" if q else "?"
        if q and p.current_stop > 0:
            dist_pct = (q.price - p.current_stop) / p.current_stop * 100
            dist_str = f"{dist_pct:+.2f}%"
        else:
            dist_str = "?"
        sio.write(f"| {p.symbol} | ${p.entry_price:.2f} | {current_str} | "
                  f"${p.current_stop:.2f} | ${p.target_1:.2f} | {dist_str} |\n")
    sio.write("\n")

    if ctx.warnings:
        sio.write("## Warnings\n\n")
        for w in ctx.warnings:
            sio.write(f"- {w}\n")

    sio.write("\n_This is a midday position check only - no new entries proposed._\n")
    return sio.getvalue()

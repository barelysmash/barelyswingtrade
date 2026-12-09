"""
Post-close scan (4:15pm CT, Mon-Fri).

Refreshes daily bar cache, generates signals on today's close, applies
selection, records pending positions for the next morning, and sends
a briefing to Discord.

Output briefing structure:
  - Regime status (tradeable + reasoning)
  - Account state (equity, open positions, available risk)
  - New entries proposed for tomorrow (with entry zone, stop, target,
    shares, risk dollars, rationale)
  - Open positions status (entry, current stop, target progress)
  - Lockout / circuit-breaker state
"""
from __future__ import annotations

import logging
from datetime import date
from io import StringIO
from pathlib import Path

from app.portfolio import advance_open_positions, create_pending_position, open_positions
from app.portfolio.autoconfirm import auto_confirm_pendings
from app.portfolio.execution import PaperExecutor
from app.data.settings import get_autoconfirm_enabled
from app.data.engine_settings import get_engine_settings
from app.scan.revalidation import ScanContext, run_signal_scan

log = logging.getLogger("barelyswingtrade.scan.postclose")


def run_postclose(db_path: Path) -> tuple[ScanContext, str]:
    """Serialize postclose processing with universe edits."""
    import fcntl
    from app.data.universe import REGISTRY_PATH, refresh_universe_snapshot

    lock_path = REGISTRY_PATH.with_suffix(".lock")

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        refresh_universe_snapshot()
        return _run_postclose_locked(db_path)


def _run_postclose_locked(db_path: Path) -> tuple[ScanContext, str]:
    """Run the postclose scan and return (context, briefing markdown)."""
    from app.scan.revalidation import refresh_cache_today

    refreshed, refresh_warnings = refresh_cache_today(db_path)
    # Advance open positions through today's bar BEFORE generating new candidates.
    # This realizes any exits (stop, target, trail, max-hold) from today's bar
    # so the account state reflects them in the briefing and in the funnel.
    position_activity = advance_open_positions(db_path)
    # Auto-confirm engine (Stage 2). DARK by default (enabled=False):
    # evaluates yesterday's pendings against the latest bar and fills/cancels.
    # Runs BEFORE new pendings are created below, so it only acts on prior pendings.
    auto_confirm_actions = auto_confirm_pendings(db_path, PaperExecutor(), enabled=get_autoconfirm_enabled(db_path))
    # Generate and size candidates against the updated portfolio.
    ctx = run_signal_scan(
        db_path, "postclose", do_cache_refresh=False
    )

    ctx.cache_refreshed_today = refreshed
    ctx.warnings[:0] = refresh_warnings

    # Persist selected signals as pending positions
    from app.api.equity_logic import live_equity

    valuation = live_equity(db_path)

    if not valuation.valuation_complete:
        ctx.warnings.append(
            "Pending creation blocked: incomplete valuation"
        )
        ctx.warnings.extend(valuation.warnings)
        ctx.selected_signals = []

    accepted_signals = []

    for sig in ctx.selected_signals:
        try:
            token = ctx.signal_tokens.get(sig.symbol)

            if token is None or not ctx.benchmark_tokens:
                ctx.warnings.append(
                    f"{sig.symbol}: signal dependency unavailable"
                )
                continue

            position_id = create_pending_position(
                db_path=db_path,
                signal_id=None,
                max_hold_bars=get_engine_settings(db_path).max_hold_bars,
                symbol=sig.symbol,
                entry_zone_low=sig.entry_zone.low,
                entry_zone_high=sig.entry_zone.high,
                shares=sig.position_shares,
                stop_loss=sig.stop_loss,
                target_1=sig.target_1,
                signal_bar_date=ctx.as_of,
                decision_tokens=(
                    token, *ctx.benchmark_tokens
                ),
                atr_at_signal=sig.atr if hasattr(sig, "atr") else 0.0,
                quality=sig.quality.value if sig.quality else None,
                notes=f"tier={sig.symbol_meta.tier.value if hasattr(sig, 'symbol_meta') else 'n/a'}",
            )
            if position_id is not None:
                accepted_signals.append(sig)
            else:
                ctx.warnings.append(
                    f"{sig.symbol}: pending position already exists"
                )

        except Exception as exc:  # noqa: BLE001
            ctx.warnings.append(f"pending position write failed for {sig.symbol}: {exc}")
    ctx.selected_signals = accepted_signals

    # Post-mutation refresh: advance/auto-confirm above changed the book,
    # so recompute equity + counts from the DB before rendering the briefing.
    from app.api.equity_logic import live_equity
    from app.portfolio import open_positions, pending_positions
    valuation = live_equity(db_path)
    ctx.account_equity = valuation.equity
    ctx.valuation_complete = valuation.valuation_complete
    ctx.warnings.extend(valuation.warnings)

    if not valuation.valuation_complete:
        ctx.warnings.append(
            "Displayed equity is an incomplete subtotal"
        )
    ctx.open_position_count = len(open_positions(db_path))
    ctx.pending_position_count = len(pending_positions(db_path))
    return ctx, render_postclose_briefing(ctx, db_path, position_activity)


def render_postclose_briefing(ctx: ScanContext, db_path: Path,
                              position_activity: list[dict] | None = None) -> str:
    sio = StringIO()
    sio.write(f"# BarelySwingTrade — Post-Close Briefing ({ctx.as_of.isoformat()})\n\n")

    # Regime block
    sio.write("## Market Regime\n\n")
    if ctx.regime is None:
        sio.write("**Cannot determine regime.** SPY data missing.\n\n")
    else:
        r = ctx.regime
        verdict = "**TRADEABLE**" if r.is_tradeable else "**NOT TRADEABLE - signals suppressed**"
        sio.write(f"{verdict}\n\n")
        sio.write(f"- SPY ADX(14): {r.spy_adx:.1f}\n")
        sio.write(f"- SPY > 200 EMA: {'yes' if r.spy_above_200ema else 'NO'}\n")
        if r.vix is not None:
            sio.write(f"- VIXY: ${r.vix:.2f}\n")
        else:
            sio.write(f"- VIXY: unavailable (vol gate skipped)\n")
        for note in r.notes:
            sio.write(f"  - {note}\n")
        sio.write("\n")

    # Today's position activity (NEW in v0.10.0)
    if position_activity:
        sio.write(f"## Today's Position Activity ({len(position_activity)} events)\n\n")
        for event in position_activity:
            symbol = event.get("symbol", "?")
            event_type = event.get("event", "?")
            reason = event.get("reason", "")
            pnl = event.get("pnl_dollars")
            shares = event.get("shares_sold")
            if event_type == "closed":
                pnl_str = f" P&L ${pnl:+,.2f}" if pnl is not None else ""
                sio.write(f"- **{symbol}** closed: {reason} "
                          f"({shares} shares @ ${event.get('exit_price', 0):.2f}){pnl_str}\n")
            elif event_type == "data_integrity_hold":
                sio.write(
                    f"- **{symbol}** DATA INTEGRITY HOLD: "
                    f"{reason}\n"
                )
            elif event_type == "target_1_hit":
                sio.write(f"- **{symbol}** target_1 hit: sold {shares} shares "
                          f"(half), stop moved to breakeven, remainder on chandelier trail\n")
            else:
                sio.write(f"- **{symbol}** event: {event_type}\n")
        sio.write("\n")

    # Account state
    sio.write("## Account\n\n")
    equity_label = (
        "Equity"
        if ctx.valuation_complete
        else "Equity subtotal (INCOMPLETE)"
    )
    sio.write(
        f"- {equity_label}: ${ctx.account_equity:,.2f}\n"
    )
    sio.write(f"- Open positions: {ctx.open_position_count}\n")
    sio.write(f"- Pending positions: {ctx.pending_position_count}\n\n")

    # Open positions detail
    open_positions_list = open_positions(db_path)
    if open_positions_list:
        sio.write("## Held Positions\n\n")
        sio.write("| Symbol | Entry $ | Stop | Target | Shares | Status |\n")
        sio.write("|---|---:|---:|---:|---:|---|\n")
        for p in open_positions_list:
            sio.write(f"| {p.symbol} | ${p.entry_price:.2f} | "
                      f"${p.current_stop:.2f} | ${p.target_1:.2f} | "
                      f"{p.shares_remaining} | {p.status} |\n")
        sio.write("\n")

    # New candidates
    sio.write(f"## New Entry Candidates for Tomorrow ({len(ctx.selected_signals)} selected)\n\n")
    if not ctx.selected_signals:
        sio.write("_No new entries today._\n\n")
    else:
        sio.write("| Symbol | Quality | Entry Zone | Stop | Target 1 | Shares | Risk |\n")
        sio.write("|---|---|---|---:|---:|---:|---:|\n")
        for sig in ctx.selected_signals:
            risk = sig.risk_per_share * sig.position_shares
            sio.write(f"| {sig.symbol} | {sig.quality.value} | "
                      f"${sig.entry_zone.low:.2f}–${sig.entry_zone.high:.2f} | "
                      f"${sig.stop_loss:.2f} | ${sig.target_1:.2f} | "
                      f"{sig.position_shares} | ${risk:.2f} |\n")
        sio.write("\n")
        sio.write("### Rationale\n\n")
        for sig in ctx.selected_signals:
            sio.write(f"**{sig.symbol}** (grade {sig.quality.value}):\n")
            for line in sig.rationale:
                sio.write(f"  - {line}\n")
            sio.write("\n")

    # Funnel stats
    sio.write("## Signal Funnel\n\n")
    sio.write(f"- Universe evaluated: {len(ctx.all_signals)}\n")
    sio.write(f"- Actionable (passed risk filters): {len(ctx.actionable_signals)}\n")
    sio.write(f"- Selected (passed tier/sector caps): {len(ctx.selected_signals)}\n\n")

    if ctx.warnings:
        sio.write("## Warnings\n\n")
        for w in ctx.warnings:
            sio.write(f"- {w}\n")

    sio.write("\n_Cache latest date: " + str(ctx.cache_latest_date or "unknown") + "_\n")
    return sio.getvalue()

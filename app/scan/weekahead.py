"""
Week-ahead scan (Sunday evening, ~7pm CT).

This is the post-close scan re-presented for Sunday-evening planning. It runs
the same signal scan over the most recent fully-closed daily bars (Friday's
close) and surfaces the top candidate setups for the upcoming trading week,
sent to the Discord briefings channel.

IMPORTANT DATA CAVEAT (read before trusting this for live action):
  The free Alpaca IEX tier serves no weekend/overnight data. These candidates
  are computed from FRIDAY's closed daily bars — they are a *plan for the week
  ahead*, not a reaction to any weekend or Sunday-overnight price movement.
  Treat them as "what the strategy liked at Friday's close," reviewed Sunday
  evening so you can plan Monday. They are NOT a live Sunday-night signal.

Unlike postclose, this scan does NOT advance positions or persist pending
positions — it is read-only planning. The authoritative entry persistence
still happens in the Monday-adjacent postclose/premarket scans. This avoids
double-writing pending positions for the same signals.

Output briefing structure:
  - Header noting the Friday-close basis and the week being planned
  - Regime status (tradeable + reasoning)
  - Account snapshot
  - Top candidate setups for the week ahead (entry zone, stop, target,
    shares, risk, quality, rationale)
  - Signal funnel stats
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from io import StringIO
from pathlib import Path

from app.data.calendar import next_trading_day
from app.scan.revalidation import ScanContext, run_signal_scan

log = logging.getLogger("barelyswingtrade.scan.weekahead")

# How many candidate setups to surface. The week-ahead alert is a planning
# digest, not the full funnel — cap it so the Discord embed stays readable.
TOP_N_CANDIDATES = 8


def run_weekahead(db_path: Path) -> tuple[ScanContext, str]:
    """Run the week-ahead scan and return (context, briefing markdown).

    Read-only: refreshes the bar cache and generates signals, but does NOT
    advance open positions or write pending positions (postclose owns that).
    """
    ctx = run_signal_scan(db_path, "weekahead", do_cache_refresh=True)
    from app.api.equity_logic import live_equity
    valuation = live_equity(db_path)
    ctx.account_equity = valuation.equity
    ctx.valuation_complete = valuation.valuation_complete
    ctx.warnings.extend(valuation.warnings)

    if not valuation.valuation_complete:
        ctx.selected_signals = []
        ctx.warnings.append(
            "Displayed equity is an incomplete subtotal"
        )
    return ctx, render_weekahead_briefing(ctx, db_path)


def render_weekahead_briefing(ctx: ScanContext, db_path: Path) -> str:
    # Determine which week we're planning for.
    try:
        week_start = next_trading_day(ctx.as_of) if ctx.as_of else None
    except Exception:  # noqa: BLE001
        week_start = None

    sio = StringIO()
    sio.write(f"# BarelySwingTrade — Week-Ahead Plan ({ctx.as_of.isoformat()})\n\n")
    if week_start:
        sio.write(f"_Planning for the week beginning **{week_start.isoformat()}** "
                  f"({week_start.strftime('%A')})._\n\n")
    sio.write("_Basis: most recent fully-closed daily bars (Friday's close). "
              "This is a week-ahead plan, not a live Sunday-night signal._\n\n")

    # Regime block
    sio.write("## Market Regime\n\n")
    if ctx.regime is None:
        sio.write("**Cannot determine regime.** SPY data missing.\n\n")
    else:
        r = ctx.regime
        verdict = "**TRADEABLE**" if r.is_tradeable else "**NOT TRADEABLE — signals suppressed**"
        sio.write(f"{verdict}\n\n")
        sio.write(f"- SPY ADX(14): {r.spy_adx:.1f}\n")
        sio.write(f"- SPY > 200 EMA: {'yes' if r.spy_above_200ema else 'NO'}\n")
        if r.vix is not None:
            sio.write(f"- VIXY: ${r.vix:.2f}\n")
        else:
            sio.write("- VIXY: unavailable (vol gate skipped)\n")
        for note in r.notes:
            sio.write(f"  - {note}\n")
        sio.write("\n")

    # Account snapshot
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

    # Top candidate setups for the week ahead
    candidates = list(ctx.selected_signals)[:TOP_N_CANDIDATES]
    total_selected = len(ctx.selected_signals)
    shown = len(candidates)
    if total_selected > shown:
        heading = f"## Top {shown} Candidate Setups for the Week Ahead (of {total_selected} selected)\n\n"
    else:
        heading = f"## Candidate Setups for the Week Ahead ({total_selected} selected)\n\n"
    sio.write(heading)

    if not candidates:
        sio.write("_No candidate setups going into the week._\n\n")
    else:
        sio.write("| Symbol | Quality | Entry Zone | Stop | Target 1 | Shares | Risk |\n")
        sio.write("|---|---|---|---:|---:|---:|---:|\n")
        for sig in candidates:
            risk = (sig.risk_per_share or 0.0) * (sig.position_shares or 0)
            sio.write(f"| {sig.symbol} | {sig.quality.value} | "
                      f"${sig.entry_zone.low:.2f}–${sig.entry_zone.high:.2f} | "
                      f"${sig.stop_loss:.2f} | ${sig.target_1:.2f} | "
                      f"{sig.position_shares} | ${risk:.2f} |\n")
        sio.write("\n### Rationale\n\n")
        for sig in candidates:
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

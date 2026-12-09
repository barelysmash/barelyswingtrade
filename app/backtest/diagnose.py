"""
Six diagnostic queries against a persisted backtest, with markdown output.

Question 1: Max-hold exit P&L distribution
  Were force-exits flat (entries don't move) or positive (capture by extending)?

Question 2: Losing streak timeline
  When did the longest streak occur? Was it in a 'tradeable' regime that
  shouldn't have been tradeable?

Question 3: Per-trade regime context
  Win rate stratified by SPY ADX bucket; tells us whether tighter regime
  gating would help.

Question 4: Sector concentration over time
  When did each sector's trades happen? Concentrated = sector-rotation story.
  Spread = sector just doesn't fit.

Question 5: Days-to-target distribution
  How many days did winners take to hit target_1? Cluster around 8-12 =
  reasonable; cluster around 18-22 = cutting winners short.

Question 6: Signal funnel by tier
  Tier-level breakdown of signals -> actionable -> taken -> profit.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import date
from io import StringIO
from pathlib import Path

from app.data.database import connect, json_decode

log = logging.getLogger("barelyswingtrade.diagnose")


def _fmt_pct(x: float) -> str:
    return f"{x:.1f}%"


def _bucket(value: float | None, edges: list[float]) -> str:
    if value is None:
        return "unknown"
    for i, edge in enumerate(edges):
        if value < edge:
            if i == 0:
                return f"<{edge}"
            return f"{edges[i-1]}-{edge}"
    return f">={edges[-1]}"


# ============================================================================
# Question 1: Max-hold exit P&L distribution
# ============================================================================
def q1_max_hold_distribution(conn: sqlite3.Connection, backtest_id: int) -> str:
    rows = conn.execute(
        """
        SELECT pnl_r, pnl_dollars, symbol, last_exit_date, bars_held,
               holding_pnl_progression_json
        FROM backtest_trades
        WHERE backtest_id = ? AND primary_exit_reason = 'max_hold_force_exit'
        ORDER BY pnl_r DESC
        """,
        (backtest_id,),
    ).fetchall()

    sio = StringIO()
    sio.write("## Q1: Max-Hold Exit Distribution\n\n")
    sio.write(f"**Hypothesis under test**: Are max-hold force-exits flat ")
    sio.write(f"(entries don't move) or are they cutting winners short?\n\n")

    if not rows:
        sio.write("_No max-hold exits in this backtest._\n")
        return sio.getvalue()

    pnl_rs = [r["pnl_r"] for r in rows]
    n = len(pnl_rs)
    mean_r = statistics.mean(pnl_rs)
    median_r = statistics.median(pnl_rs)
    pos = sum(1 for r in pnl_rs if r > 0.1)
    flat = sum(1 for r in pnl_rs if -0.1 <= r <= 0.1)
    neg = sum(1 for r in pnl_rs if r < -0.1)

    sio.write(f"**N = {n} force-exits**\n\n")
    sio.write(f"- Mean R: {mean_r:+.3f}\n")
    sio.write(f"- Median R: {median_r:+.3f}\n")
    sio.write(f"- Positive (>+0.1R): {pos} ({_fmt_pct(pos / n * 100)})\n")
    sio.write(f"- Flat (±0.1R):       {flat} ({_fmt_pct(flat / n * 100)})\n")
    sio.write(f"- Negative (<-0.1R):  {neg} ({_fmt_pct(neg / n * 100)})\n\n")

    # For each force-exit, look at the holding progression: what was the peak R during the hold?
    peaks: list[float] = []
    days_to_peak: list[int] = []
    for r in rows:
        prog = json_decode(r["holding_pnl_progression_json"]) or []
        if not prog:
            continue
        peak = max(prog)
        peak_day = prog.index(peak)
        peaks.append(peak)
        days_to_peak.append(peak_day)

    if peaks:
        sio.write(f"### Peak R during hold (per max-hold exit)\n\n")
        sio.write(f"- Mean peak R: {statistics.mean(peaks):+.3f}\n")
        sio.write(f"- Median peak R: {statistics.median(peaks):+.3f}\n")
        sio.write(f"- Max peak R observed: {max(peaks):+.3f}\n")
        peaked_above_2r = sum(1 for p in peaks if p >= 2.0)
        peaked_above_1r = sum(1 for p in peaks if p >= 1.0)
        sio.write(f"- Peaked ≥ +1R during hold: {peaked_above_1r} of {len(peaks)} "
                  f"({_fmt_pct(peaked_above_1r / len(peaks) * 100)})\n")
        sio.write(f"- Peaked ≥ +2R during hold: {peaked_above_2r} of {len(peaks)} "
                  f"({_fmt_pct(peaked_above_2r / len(peaks) * 100)})\n")
        sio.write(f"- Mean day-of-peak (0-indexed): {statistics.mean(days_to_peak):.1f}\n\n")

    sio.write("### Top 10 force-exits by final R\n\n")
    sio.write("| Symbol | Last Exit | R Final | Bars Held |\n")
    sio.write("|---|---|---:|---:|\n")
    for r in rows[:10]:
        sio.write(f"| {r['symbol']} | {r['last_exit_date']} | "
                  f"{r['pnl_r']:+.2f} | {r['bars_held']} |\n")

    sio.write("\n### Reading the result\n\n")
    if mean_r >= 0.2:
        sio.write("Force-exits average meaningfully positive. The 14-bar max-hold "
                  "is **cutting winners short** — these trades had momentum that "
                  "extended past our window. Consider testing 21-bar max-hold.\n")
    elif mean_r >= 0.0:
        sio.write("Force-exits average mildly positive (mean " + f"{mean_r:+.3f}R). "
                  "Mixed picture — some captured trend, some didn't. Extending max-hold "
                  "would likely improve but might also expose more reversal risk.\n")
    else:
        sio.write("Force-exits average **negative**. The strategy is putting on trades "
                  "that **don't develop**. Extending max-hold would only delay losses. "
                  "The entry signal itself is the issue, not the exit timing.\n")

    return sio.getvalue()


# ============================================================================
# Question 2: Losing streak timeline
# ============================================================================
def q2_losing_streak_timeline(conn: sqlite3.Connection, backtest_id: int) -> str:
    rows = conn.execute(
        """
        SELECT entry_bar_date, last_exit_date, symbol, pnl_r, is_winner,
               entry_spy_adx, entry_spy_pct_above_200ema
        FROM backtest_trades
        WHERE backtest_id = ?
        ORDER BY last_exit_date ASC
        """,
        (backtest_id,),
    ).fetchall()

    sio = StringIO()
    sio.write("\n## Q2: Losing Streak Timeline\n\n")
    sio.write("**Hypothesis under test**: Was the longest losing streak in a "
              "regime that *should* have been excluded?\n\n")

    if not rows:
        sio.write("_No trades to analyze._\n")
        return sio.getvalue()

    # Identify streaks
    longest: list[dict] = []
    current: list[dict] = []
    for r in rows:
        if r["is_winner"]:
            if len(current) > len(longest):
                longest = list(current)
            current = []
        else:
            current.append(dict(r))
    # Tail
    if len(current) > len(longest):
        longest = list(current)

    if not longest:
        sio.write("_No losing streak — no trades lost!_\n")
        return sio.getvalue()

    sio.write(f"### Longest streak: {len(longest)} consecutive losses\n\n")
    sio.write(f"**From** {longest[0]['last_exit_date']} **to** {longest[-1]['last_exit_date']}\n\n")
    sio.write("| Symbol | Exit Date | R | SPY ADX | SPY %vs 200EMA |\n")
    sio.write("|---|---|---:|---:|---:|\n")
    for t in longest:
        adx_str = f"{t['entry_spy_adx']:.1f}" if t["entry_spy_adx"] is not None else "?"
        pct_str = f"{t['entry_spy_pct_above_200ema']:+.2f}%" if t["entry_spy_pct_above_200ema"] is not None else "?"
        sio.write(f"| {t['symbol']} | {t['last_exit_date']} | "
                  f"{t['pnl_r']:+.2f} | {adx_str} | {pct_str} |\n")

    # Regime check during streak
    streak_adx = [t["entry_spy_adx"] for t in longest if t["entry_spy_adx"] is not None]
    streak_pct = [t["entry_spy_pct_above_200ema"] for t in longest
                  if t["entry_spy_pct_above_200ema"] is not None]
    if streak_adx:
        sio.write(f"\n**During streak**: ")
        sio.write(f"SPY ADX mean = {statistics.mean(streak_adx):.1f}, ")
        sio.write(f"min = {min(streak_adx):.1f}, max = {max(streak_adx):.1f}\n")
    if streak_pct:
        sio.write(f"SPY mean %-above-200EMA = {statistics.mean(streak_pct):+.2f}%\n")

    sio.write("\n### Reading the result\n\n")
    if streak_adx and min(streak_adx) < 20:
        sio.write("During the losing streak, SPY ADX dropped below 20 at some entry "
                  "points — meaning the regime gate **should have rejected** those trades. "
                  "The strategy is firing on bars where ADX hasn't yet crossed the threshold. "
                  "Possible fixes: tighten the ADX threshold, or require ADX rising.\n")
    elif streak_adx and statistics.mean(streak_adx) < 22:
        sio.write("SPY ADX during the streak was close to the 20 threshold (mean "
                  f"{statistics.mean(streak_adx):.1f}). The market was in a borderline "
                  "trending regime — technically tradeable but weak. Consider raising "
                  "the threshold to 22-25 to filter out marginal regimes.\n")
    else:
        sio.write("SPY ADX during the streak was healthy — the regime gate was "
                  "functioning as designed. The losses came from a tradeable regime "
                  "that just happened to chew up our specific setups. This is normal "
                  "noise; nothing to fix structurally.\n")
    return sio.getvalue()


# ============================================================================
# Question 3: Per-trade regime context (win rate by SPY ADX bucket)
# ============================================================================
def q3_regime_stratification(conn: sqlite3.Connection, backtest_id: int) -> str:
    rows = conn.execute(
        """
        SELECT pnl_r, is_winner, entry_spy_adx, entry_spy_pct_above_200ema
        FROM backtest_trades
        WHERE backtest_id = ?
        """,
        (backtest_id,),
    ).fetchall()

    sio = StringIO()
    sio.write("\n## Q3: Regime Stratification\n\n")
    sio.write("**Hypothesis under test**: Does win rate improve in stronger regimes?\n\n")

    if not rows:
        sio.write("_No trades._\n")
        return sio.getvalue()

    # Bucket by SPY ADX
    adx_buckets: dict[str, list[dict]] = defaultdict(list)
    pct_buckets: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        adx = r["entry_spy_adx"]
        pct = r["entry_spy_pct_above_200ema"]
        if adx is not None:
            label = _bucket(adx, [20, 25, 30, 35])
            adx_buckets[label].append(dict(r))
        if pct is not None:
            label = _bucket(pct, [0, 5, 10, 15])
            pct_buckets[label].append(dict(r))

    def _row(label: str, trades: list[dict]) -> str:
        if not trades:
            return ""
        n = len(trades)
        wins = sum(1 for t in trades if t["is_winner"])
        total_r = sum(t["pnl_r"] for t in trades)
        return (f"| {label} | {n} | {_fmt_pct(wins / n * 100)} | "
                f"{total_r / n:+.3f} | {total_r:+.2f} |\n")

    sio.write("### Win rate by SPY ADX at entry\n\n")
    sio.write("| ADX bucket | Trades | Win Rate | Expectancy R | Total R |\n")
    sio.write("|---|---:|---:|---:|---:|\n")
    for bucket_label in ["<20", "20-25", "25-30", "30-35", ">=35"]:
        if bucket_label in adx_buckets:
            sio.write(_row(bucket_label, adx_buckets[bucket_label]))

    sio.write("\n### Win rate by SPY %-above-200EMA at entry\n\n")
    sio.write("| Pct above 200 EMA | Trades | Win Rate | Expectancy R | Total R |\n")
    sio.write("|---|---:|---:|---:|---:|\n")
    for bucket_label in ["<0", "0-5", "5-10", "10-15", ">=15"]:
        if bucket_label in pct_buckets:
            sio.write(_row(bucket_label, pct_buckets[bucket_label]))

    sio.write("\n### Reading the result\n\n")
    # Find best-performing ADX bucket
    bucket_expectancy = {
        label: statistics.mean(t["pnl_r"] for t in trades) if trades else 0.0
        for label, trades in adx_buckets.items()
    }
    if bucket_expectancy:
        best_bucket, best_exp = max(bucket_expectancy.items(), key=lambda x: x[1])
        worst_bucket, worst_exp = min(bucket_expectancy.items(), key=lambda x: x[1])
        if best_exp - worst_exp > 0.5:
            sio.write(f"Strong regime sensitivity: best bucket ({best_bucket}) has "
                      f"expectancy {best_exp:+.2f}R vs worst ({worst_bucket}) at "
                      f"{worst_exp:+.2f}R. Consider raising the regime ADX threshold "
                      f"to exclude the worst-performing bucket.\n")
        else:
            sio.write(f"Weak regime sensitivity. ADX buckets all perform similarly "
                      f"(spread {best_exp - worst_exp:.2f}R). Either the regime gate "
                      f"is already doing the right work, or ADX isn't predictive at "
                      f"these levels.\n")

    return sio.getvalue()


# ============================================================================
# Question 4: Sector concentration over time
# ============================================================================
def q4_sector_concentration(conn: sqlite3.Connection, backtest_id: int) -> str:
    rows = conn.execute(
        """
        SELECT sector, last_exit_date, symbol, pnl_r, is_winner
        FROM backtest_trades
        WHERE backtest_id = ?
        ORDER BY sector, last_exit_date
        """,
        (backtest_id,),
    ).fetchall()

    sio = StringIO()
    sio.write("\n## Q4: Sector Concentration Over Time\n\n")
    sio.write("**Hypothesis under test**: Are sector losses concentrated in time "
              "(rotation story) or spread evenly (sector mismatch with strategy)?\n\n")

    if not rows:
        sio.write("_No trades._\n")
        return sio.getvalue()

    # Per-sector: date range, trade count, win rate, P&L spread
    sectors: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        sectors[r["sector"]].append(dict(r))

    sio.write("| Sector | Trades | Win % | Total R | First | Last | Days Span | Concentrated? |\n")
    sio.write("|---|---:|---:|---:|---|---|---:|---|\n")
    for sector_name in sorted(sectors.keys()):
        trades = sectors[sector_name]
        n = len(trades)
        wins = sum(1 for t in trades if t["is_winner"])
        total_r = sum(t["pnl_r"] for t in trades)
        first = trades[0]["last_exit_date"]
        last = trades[-1]["last_exit_date"]
        span_days = (date.fromisoformat(last) - date.fromisoformat(first)).days
        # "Concentrated" if all trades within a 60-day window
        concentrated = "yes" if (span_days <= 60 and n >= 3) else "no"
        sio.write(f"| {sector_name} | {n} | {_fmt_pct(wins / n * 100)} | "
                  f"{total_r:+.2f} | {first} | {last} | {span_days} | {concentrated} |\n")

    # Highlight sectors with 0 winners
    zero_win = [s for s, ts in sectors.items()
                if not any(t["is_winner"] for t in ts) and len(ts) >= 2]
    if zero_win:
        sio.write(f"\n### Sectors with zero winners (and ≥2 trades): {', '.join(zero_win)}\n\n")
        for sector_name in zero_win:
            trades = sectors[sector_name]
            sio.write(f"**{sector_name}** ({len(trades)} trades, all losers):\n")
            for t in trades:
                sio.write(f"  - {t['last_exit_date']} {t['symbol']}: {t['pnl_r']:+.2f}R\n")

    sio.write("\n### Reading the result\n\n")
    if zero_win:
        sio.write(f"Sectors with zero wins ({', '.join(zero_win)}) deserve close "
                  f"examination. If trades are concentrated in time → likely a "
                  f"specific bad regime period. If spread out → the strategy may "
                  f"genuinely not fit those sectors and they should be downweighted "
                  f"or excluded.\n")
    else:
        sio.write("No sector wiped out completely. Sector-level losses appear to be "
                  "ordinary variance.\n")
    return sio.getvalue()


# ============================================================================
# Question 5: Days-to-target distribution
# ============================================================================
def q5_days_to_target(conn: sqlite3.Connection, backtest_id: int) -> str:
    rows = conn.execute(
        """
        SELECT symbol, bars_held, pnl_r, primary_exit_reason
        FROM backtest_trades
        WHERE backtest_id = ? AND target_1_hit = 1
        ORDER BY bars_held ASC
        """,
        (backtest_id,),
    ).fetchall()

    sio = StringIO()
    sio.write("\n## Q5: Days-to-Target Distribution\n\n")
    sio.write("**Hypothesis under test**: Are winners cluster around bars 8-12 "
              "(within current 14-bar window) or 18-22 (cutting them short)?\n\n")

    if not rows:
        sio.write("_No trades hit target_1 in this backtest._\n")
        return sio.getvalue()

    days_held = [r["bars_held"] for r in rows]
    n = len(days_held)
    sio.write(f"**N = {n} trades reached target_1**\n\n")
    sio.write(f"- Mean bars: {statistics.mean(days_held):.1f}\n")
    sio.write(f"- Median bars: {statistics.median(days_held):.1f}\n")
    sio.write(f"- Range: {min(days_held)}-{max(days_held)}\n\n")

    # Histogram-ish
    buckets = Counter()
    for d in days_held:
        b = (d // 5) * 5
        buckets[b] += 1
    sio.write("| Bars held | Trades | % |\n")
    sio.write("|---|---:|---:|\n")
    for b in sorted(buckets):
        cnt = buckets[b]
        sio.write(f"| {b}-{b+4} | {cnt} | {_fmt_pct(cnt / n * 100)} |\n")

    sio.write("\n### Reading the result\n\n")
    if statistics.median(days_held) >= 12:
        sio.write("Median time-to-target is near or above the 14-bar max-hold. "
                  "This means winners that *do* fire are often hitting target close "
                  "to the force-exit window. Extending max-hold would likely **capture "
                  "more winners** by giving them room to play out.\n")
    elif statistics.median(days_held) <= 5:
        sio.write("Winners fire quickly (median ≤ 5 bars). The 14-bar window has "
                  "plenty of room; max-hold isn't the constraint. Force-exits are "
                  "genuinely flat trades, not cut winners.\n")
    else:
        sio.write("Winners distribute evenly across the holding window. The 14-bar "
                  "limit feels appropriate for the timeframe.\n")

    return sio.getvalue()


# ============================================================================
# Question 6: Signal funnel by tier
# ============================================================================
def q6_funnel_by_tier(conn: sqlite3.Connection, backtest_id: int) -> str:
    rows = conn.execute(
        """
        SELECT tier, COUNT(*) AS trades, SUM(is_winner) AS wins,
               SUM(pnl_r) AS total_r, SUM(pnl_dollars) AS total_pnl
        FROM backtest_trades
        WHERE backtest_id = ?
        GROUP BY tier
        ORDER BY tier
        """,
        (backtest_id,),
    ).fetchall()

    sio = StringIO()
    sio.write("\n## Q6: Funnel by Tier\n\n")
    sio.write("**Hypothesis under test**: Is the tier system actually identifying "
              "different-quality signals? Are the SPEC caps and tier weighting useful?\n\n")

    if not rows:
        sio.write("_No trades._\n")
        return sio.getvalue()

    sio.write("| Tier | Trades | Wins | Win Rate | Expectancy R | Total R | Total $ |\n")
    sio.write("|---|---:|---:|---:|---:|---:|---:|\n")
    for r in rows:
        n = r["trades"]
        wins = r["wins"] or 0
        total_r = r["total_r"] or 0.0
        total_pnl = r["total_pnl"] or 0.0
        sio.write(f"| {r['tier']} | {n} | {wins} | {_fmt_pct(wins / n * 100)} | "
                  f"{total_r / n:+.3f} | {total_r:+.2f} | ${total_pnl:,.2f} |\n")

    sio.write("\n### Reading the result\n\n")
    by_tier = {r["tier"]: r for r in rows}
    core_exp = (by_tier["CORE"]["total_r"] / by_tier["CORE"]["trades"]) if "CORE" in by_tier and by_tier["CORE"]["trades"] else 0
    spec_exp = (by_tier["SPEC"]["total_r"] / by_tier["SPEC"]["trades"]) if "SPEC" in by_tier and by_tier["SPEC"]["trades"] else 0
    theme_exp = (by_tier["THEME"]["total_r"] / by_tier["THEME"]["trades"]) if "THEME" in by_tier and by_tier["THEME"]["trades"] else 0
    if spec_exp > core_exp and "SPEC" in by_tier:
        sio.write("**Interesting**: SPEC tier outperforms CORE in this sample. "
                  "The 'max 1 SPEC position' cap might be too restrictive — "
                  "we may be leaving alpha on the table. Worth investigating whether "
                  "SPEC outperformance is real (sample size matters) or noise.\n")
    elif core_exp > spec_exp:
        sio.write("CORE outperforms SPEC, validating the conservative tier weighting.\n")

    return sio.getvalue()


# ============================================================================
# Combined report
# ============================================================================
def generate_diagnostic_report(db_path: Path, backtest_id: int) -> str:
    """Run all 6 diagnostics and return a single markdown document."""
    with connect(db_path) as conn:
        run = conn.execute(
            """
            SELECT * FROM backtest_runs WHERE backtest_id = ?
            """,
            (backtest_id,),
        ).fetchone()
        if run is None:
            return f"# Diagnostic Report\n\nBacktest {backtest_id} not found.\n"

        sio = StringIO()
        sio.write(f"# Diagnostic Report — Backtest {backtest_id}\n\n")
        sio.write(f"**Window**: {run['window_start']} → {run['window_end']}  ")
        sio.write(f"**Trades**: {run['trade_count']}  ")
        sio.write(f"**Starting equity**: ${run['starting_equity']:,.0f} → "
                  f"${run['final_equity']:,.2f}\n\n")
        sio.write(q1_max_hold_distribution(conn, backtest_id))
        sio.write(q2_losing_streak_timeline(conn, backtest_id))
        sio.write(q3_regime_stratification(conn, backtest_id))
        sio.write(q4_sector_concentration(conn, backtest_id))
        sio.write(q5_days_to_target(conn, backtest_id))
        sio.write(q6_funnel_by_tier(conn, backtest_id))
        return sio.getvalue()

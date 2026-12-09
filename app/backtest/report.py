"""
Render a backtest result as a readable markdown report.

The report has a clear hierarchy:
  1. Verdict (the headline - does the strategy work?)
  2. Overall stats
  3. Breakdown by tier (CORE/THEME/SPEC)
  4. Breakdown by sector
  5. Breakdown by quality grade (A/B/C)
  6. Top contributors by symbol
  7. Trade log (compact)

Designed to be readable in a terminal (less), in a text editor, or copy-pasted
into Discord. No tables wider than ~80 chars.
"""
from __future__ import annotations

from datetime import date
from io import StringIO

from app.backtest.engine import BacktestResult
from app.backtest.stats import (
    OverallStats,
    StatsRow,
    compute_overall_stats,
    stats_by_quality,
    stats_by_sector,
    stats_by_symbol,
    stats_by_tier,
)


def _money(x: float) -> str:
    if x >= 0:
        return f"${x:,.2f}"
    return f"-${-x:,.2f}"


def _pct(x: float) -> str:
    return f"{x:+.2f}%"


def _format_overall(stats: OverallStats) -> str:
    sio = StringIO()
    sio.write("## Overall Performance\n\n")
    sio.write(f"- **Trades**: {stats.trade_count}\n")
    sio.write(f"- **Win rate**: {stats.win_rate * 100:.1f}%\n")
    sio.write(f"- **Expectancy**: {stats.expectancy_r:+.3f} R per trade  ")
    if stats.expectancy_r > 0:
        sio.write("← positive expectancy\n")
    elif stats.expectancy_r == 0:
        sio.write("← break-even\n")
    else:
        sio.write("← NEGATIVE - strategy loses money\n")
    sio.write(f"- **Avg winner**: {stats.avg_winner_r:+.2f}R | "
              f"**Avg loser**: {stats.avg_loser_r:+.2f}R\n")
    sio.write(f"- **Largest winner**: {stats.largest_winner_r:+.2f}R | "
              f"**Largest loser**: {stats.largest_loser_r:+.2f}R\n")
    sio.write(f"- **Profit factor**: {stats.profit_factor:.2f}\n")
    sio.write(f"- **Longest losing streak**: {stats.longest_loss_streak} trades\n")
    sio.write(f"\n### Account\n\n")
    sio.write(f"- **Starting equity**: {_money(stats.starting_equity)}\n")
    sio.write(f"- **Final equity**: {_money(stats.final_equity)}\n")
    sio.write(f"- **Total return**: {_pct(stats.total_return_pct)}\n")
    sio.write(f"- **Max drawdown**: -{stats.max_drawdown_pct:.2f}% "
              f"({_money(-stats.max_drawdown_dollars)})\n")
    sio.write(f"- **Sharpe (annualized)**: {stats.sharpe_annualized:.2f}\n")
    sio.write(f"\n### Holding Period\n\n")
    sio.write(f"- **Avg**: {stats.avg_bars_held:.1f} bars  ")
    sio.write(f"**Range**: {stats.min_bars_held}–{stats.max_bars_held} bars\n")
    if stats.exit_reason_counts:
        sio.write(f"\n### Exit Reasons\n\n")
        total = sum(stats.exit_reason_counts.values())
        for reason, count in sorted(stats.exit_reason_counts.items(), key=lambda x: -x[1]):
            sio.write(f"- {reason}: {count} ({count / total * 100:.1f}%)\n")
    return sio.getvalue()


def _format_row_table(title: str, rows: list[StatsRow]) -> str:
    sio = StringIO()
    sio.write(f"\n## {title}\n\n")
    if not rows:
        sio.write("_(no data)_\n")
        return sio.getvalue()
    sio.write("| Label | Trades | Win% | Expect R | Avg W | Avg L | Total R | Total $ |\n")
    sio.write("|---|---:|---:|---:|---:|---:|---:|---:|\n")
    for r in rows:
        sio.write(
            f"| {r.label} | {r.trade_count} | "
            f"{r.win_rate * 100:.1f}% | "
            f"{r.expectancy_r:+.2f} | "
            f"{r.avg_winner_r:+.2f} | "
            f"{r.avg_loser_r:+.2f} | "
            f"{r.total_r:+.2f} | "
            f"{_money(r.total_pnl)} |\n"
        )
    return sio.getvalue()


def _format_trade_log(result: BacktestResult, max_rows: int = 80) -> str:
    sio = StringIO()
    sio.write(f"\n## Trade Log (showing up to {max_rows} most recent)\n\n")
    if not result.trades:
        sio.write("_(no trades)_\n")
        return sio.getvalue()
    sio.write("| Entry | Exit | Symbol | Tier | Qual | Shares | Entry $ | Exit Type | R | $ |\n")
    sio.write("|---|---|---|---|---|---:|---:|---|---:|---:|\n")
    recent = sorted(result.trades, key=lambda t: t.last_exit_date, reverse=True)[:max_rows]
    for t in recent:
        primary_exit = t.exit_reasons[0] if t.exit_reasons else "-"
        sio.write(
            f"| {t.entry_bar_date} | {t.last_exit_date} | "
            f"{t.symbol} | {t.tier} | {t.quality} | "
            f"{t.shares_initial} | "
            f"${t.entry_price:.2f} | "
            f"{primary_exit} | "
            f"{t.pnl_r:+.2f} | "
            f"{_money(t.pnl_dollars)} |\n"
        )
    return sio.getvalue()


def _verdict(stats: OverallStats) -> str:
    """The headline: should we proceed to live (paper) trading?"""
    if stats.trade_count < 15:
        return (
            f"**VERDICT: Insufficient sample size ({stats.trade_count} trades).** "
            f"Results are statistically noisy. Either run a longer window or accept "
            f"that this is a directional read, not a robust one."
        )
    elif stats.expectancy_r < 0:
        return (
            f"**VERDICT: Negative expectancy ({stats.expectancy_r:+.2f}R / trade).** "
            f"The strategy as configured loses money on average. Do NOT proceed to "
            f"paper trading. Investigate before changing live behavior:\n"
            f"  - Are the trend filter / pullback rules too permissive?\n"
            f"  - Is the regime gate firing when it should?\n"
            f"  - Are SPEC-tier trades disproportionately bad?\n"
            f"  - Is slippage assumption realistic?"
        )
    elif stats.expectancy_r < 0.1:
        return (
            f"**VERDICT: Marginal edge ({stats.expectancy_r:+.2f}R / trade).** "
            f"Positive but thin. Real-world friction (slippage worse than modeled, "
            f"missed fills, emotional execution) could eat this entirely. Consider "
            f"tuning before paper-trading."
        )
    elif stats.expectancy_r >= 0.3:
        return (
            f"**VERDICT: Strong edge ({stats.expectancy_r:+.2f}R / trade).** "
            f"This is a robust positive expectancy. Proceed to paper trading and "
            f"validate the live system matches backtest. Watch for: backtest used "
            f"clean data with no holiday/weekend execution gaps; live may differ."
        )
    else:
        return (
            f"**VERDICT: Positive expectancy ({stats.expectancy_r:+.2f}R / trade).** "
            f"Solid but not exceptional. Proceed to paper trading; expect real-world "
            f"results to be modestly below backtest due to slippage and execution friction."
        )


def render_report(result: BacktestResult) -> str:
    stats = compute_overall_stats(result.trades, result.equity_curve, result.config.starting_equity)
    sio = StringIO()
    sio.write("# BarelySwingTrade Backtest Report\n\n")

    if result.equity_curve:
        sio.write(f"**Window**: {result.equity_curve[0][0]} → {result.equity_curve[-1][0]}  ")
        sio.write(f"({result.days_simulated} trading days simulated)\n\n")

    sio.write(_verdict(stats) + "\n\n")

    sio.write("## Signal Flow\n\n")
    sio.write(f"- Signals generated: {result.signals_generated:,}\n")
    sio.write(f"- Of which actionable (passed risk filters): {result.signals_actionable:,}\n")
    sio.write(f"- Of which taken (passed selection caps): {result.signals_taken:,}\n")
    sio.write(f"- Days locked out by daily-loss limit: {result.days_lockout}\n\n")

    sio.write(_format_overall(stats))
    sio.write(_format_row_table("By Tier", stats_by_tier(result.trades)))
    sio.write(_format_row_table("By Sector", stats_by_sector(result.trades)))
    sio.write(_format_row_table("By Quality Grade", stats_by_quality(result.trades)))
    sio.write(_format_row_table("Top 20 Symbols by Total R", stats_by_symbol(result.trades, 20)))
    sio.write(_format_trade_log(result))
    return sio.getvalue()

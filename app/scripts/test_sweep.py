"""
Run a parameter sweep across the A/B/C diagnostic-driven tests.

Each test isolates a single hypothesis from the diagnostic report:

  Test A: max_hold_bars 14 -> 21
    Hypothesis (from Q5): median time-to-target is 18 bars, so 14-bar
    force-exit cuts winners short. Extending to 21 should capture more.

  Test B: add excluded_sectors={'industrials', 'energy'}
    Hypothesis (from Q4): 0/5 wins on industrials over 302 days, 0/2 on
    energy. These sectors don't fit the strategy in this universe.

  Test C: regime_adx_override = 25
    Hypothesis (from Q3): ADX 20-25 bucket has -0.44R expectancy across
    20 trades. Raising the regime threshold to 25 should exclude weak
    regimes.

Each test is run on top of the PRIOR baseline (cumulative). Test A's
result becomes the new baseline for Test B; A+B's result is the new
baseline for Test C. This mirrors how a real tuning sequence would
work, and surfaces interactions between changes.

Pre-commitment criteria (from the conversation):
  A test counts as "improvement worth keeping" if it satisfies ALL of:
    - expectancy_r increases by at least +0.10
    - total return goes from negative to non-negative OR grows
    - max drawdown does not get materially worse (no more than +2%)
    - profit_factor moves toward 1.0+
    - win rate doesn't collapse (within 5pp of prior, or improves)
"""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path

from app.backtest import BacktestConfig, render_report, run_backtest
from app.backtest.persist import persist_backtest_result
from app.backtest.stats import compute_overall_stats
from app.config import get_settings
from app.data.cache import load_bars
from app.data.database import connect
from app.data.universe import SPY_TICKER, UNIVERSE


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run sequential A/B/C parameter tests.")
    p.add_argument("--equity", type=float, default=None)
    p.add_argument("--output", type=str, default=None,
                   help="Write a comparison summary markdown to this file.")
    p.add_argument("--skip-test", action="append", default=[],
                   choices=["A", "B", "C"],
                   help="Skip specific test(s). Use to re-run partial sequences.")
    return p.parse_args(argv)


def _baseline_config(settings) -> BacktestConfig:
    return BacktestConfig(
        starting_equity=settings.account_equity,
        risk_per_trade_pct=settings.risk_per_trade_pct,
        max_daily_loss_pct=settings.max_daily_loss_pct,
        max_open_positions=settings.max_open_positions,
        slippage_pct=0.05,
        label="baseline",
    )


def _summary_line(label: str, stats) -> dict:
    """Produce a flat summary dict for table comparison."""
    return {
        "label": label,
        "trades": stats.trade_count,
        "win_rate": stats.win_rate * 100,
        "expectancy_r": stats.expectancy_r,
        "final_equity": stats.final_equity,
        "total_return_pct": stats.total_return_pct,
        "max_dd_pct": stats.max_drawdown_pct,
        "profit_factor": stats.profit_factor,
        "sharpe": stats.sharpe_annualized,
        "loss_streak": stats.longest_loss_streak,
    }


def _evaluate_improvement(prior: dict, current: dict) -> tuple[bool, list[str]]:
    """Returns (passes_all_criteria, list_of_notes)."""
    notes: list[str] = []
    ok = True

    # 1. Expectancy +0.10 or better
    exp_delta = current["expectancy_r"] - prior["expectancy_r"]
    if exp_delta >= 0.10:
        notes.append(f"✓ Expectancy improved by {exp_delta:+.3f}R")
    else:
        notes.append(f"✗ Expectancy change {exp_delta:+.3f}R (need ≥+0.10)")
        ok = False

    # 2. Total return: negative -> non-negative OR grows
    if prior["total_return_pct"] < 0:
        if current["total_return_pct"] >= 0:
            notes.append(f"✓ Return turned positive ({prior['total_return_pct']:+.2f}% → {current['total_return_pct']:+.2f}%)")
        else:
            notes.append(f"? Return still negative ({prior['total_return_pct']:+.2f}% → {current['total_return_pct']:+.2f}%)")
            # Don't fail just for this if the trend is right
            if current["total_return_pct"] <= prior["total_return_pct"]:
                ok = False
                notes[-1] = "✗" + notes[-1][1:]
            else:
                notes[-1] = "~" + notes[-1][1:]
    else:
        if current["total_return_pct"] >= prior["total_return_pct"]:
            notes.append(f"✓ Return grew ({prior['total_return_pct']:+.2f}% → {current['total_return_pct']:+.2f}%)")
        else:
            notes.append(f"✗ Return shrank ({prior['total_return_pct']:+.2f}% → {current['total_return_pct']:+.2f}%)")
            ok = False

    # 3. Max DD not materially worse
    dd_delta = current["max_dd_pct"] - prior["max_dd_pct"]
    if dd_delta <= 2.0:
        notes.append(f"✓ Drawdown change {dd_delta:+.2f}pp (within +2pp tolerance)")
    else:
        notes.append(f"✗ Drawdown worsened by {dd_delta:+.2f}pp")
        ok = False

    # 4. Profit factor toward 1.0+
    pf_delta = current["profit_factor"] - prior["profit_factor"]
    if current["profit_factor"] >= 1.0 or pf_delta > 0:
        notes.append(f"✓ Profit factor {prior['profit_factor']:.2f} → {current['profit_factor']:.2f}")
    else:
        notes.append(f"✗ Profit factor declined ({prior['profit_factor']:.2f} → {current['profit_factor']:.2f})")
        ok = False

    # 5. Win rate doesn't collapse
    wr_delta = current["win_rate"] - prior["win_rate"]
    if wr_delta >= -5.0:
        notes.append(f"✓ Win rate change {wr_delta:+.1f}pp")
    else:
        notes.append(f"✗ Win rate collapsed by {wr_delta:+.1f}pp")
        ok = False

    return ok, notes


def _format_summary_table(summaries: list[dict]) -> str:
    out = []
    out.append("| Test | Trades | Win% | Exp R | Final $ | Return | DD% | PF | Sharpe | Streak |")
    out.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for s in summaries:
        out.append(
            f"| {s['label']} | {s['trades']} | "
            f"{s['win_rate']:.1f}% | "
            f"{s['expectancy_r']:+.3f} | "
            f"${s['final_equity']:,.0f} | "
            f"{s['total_return_pct']:+.2f}% | "
            f"{s['max_dd_pct']:.2f}% | "
            f"{s['profit_factor']:.2f} | "
            f"{s['sharpe']:.2f} | "
            f"{s['loss_streak']} |"
        )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("barelyswingtrade.test_sweep")

    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()
    if not db_path.exists():
        log.error("database not found. Run warm_cache first.")
        return 2

    # Load price data once
    log.info("loading price data...")
    price_data: dict = {}
    spy_df = None
    with connect(db_path) as conn:
        for sym in UNIVERSE:
            df = load_bars(conn, sym.ticker)
            if df.empty:
                continue
            price_data[sym.ticker] = df
            if sym.ticker == SPY_TICKER:
                spy_df = df
    if spy_df is None:
        log.error("SPY data missing.")
        return 2

    # Build the configs cumulatively
    baseline = _baseline_config(settings)
    if args.equity is not None:
        baseline = replace(baseline, starting_equity=args.equity)

    test_a = replace(baseline, max_hold_bars=21, label="A_maxhold21")
    test_b = replace(test_a,
                     excluded_sectors=frozenset({"industrials", "energy"}),
                     label="AB_drop_industrials_energy")
    test_c = replace(test_b, regime_adx_override=25.0, label="ABC_adx25")

    sequence: list[tuple[str, BacktestConfig]] = [
        ("baseline", baseline),
        ("A_maxhold21", test_a),
        ("AB_drop_industrials_energy", test_b),
        ("ABC_adx25", test_c),
    ]
    if args.skip_test:
        # Skip specific tests but keep the cumulative dependency
        log.warning("Skipping tests: %s (cumulative dependency means downstream "
                    "tests will use the prior baseline state)", args.skip_test)
        skipped = set(args.skip_test)
        sequence = [(name, cfg) for name, cfg in sequence
                    if not any(t in name for t in skipped)]

    # Run each, persist, capture stats
    log.info("running %d configurations sequentially...", len(sequence))
    summaries: list[dict] = []
    summary_with_results: list[tuple[str, BacktestConfig, dict]] = []
    for label, cfg in sequence:
        log.info("=" * 70)
        log.info("RUNNING: %s", label)
        log.info("=" * 70)
        result = run_backtest(cfg, price_data, spy_df)
        backtest_id = persist_backtest_result(db_path, cfg, result, price_data, spy_df)
        stats = compute_overall_stats(result.trades, result.equity_curve, cfg.starting_equity)
        summary = _summary_line(label, stats)
        summary["backtest_id"] = backtest_id
        summaries.append(summary)
        summary_with_results.append((label, cfg, summary))
        log.info("  Result: %d trades, expectancy %+.3fR, return %+.2f%%, "
                 "DD %.2f%%, persisted as backtest_id=%d",
                 stats.trade_count, stats.expectancy_r,
                 stats.total_return_pct, stats.max_drawdown_pct, backtest_id)

    # Build comparison output
    out_lines: list[str] = []
    out_lines.append("# BarelySwingTrade Test Sweep Results\n")
    out_lines.append("## Summary Table\n")
    out_lines.append(_format_summary_table(summaries))
    out_lines.append("")

    out_lines.append("## Pre-Committed Improvement Criteria")
    out_lines.append("")
    out_lines.append("A test counts as 'improvement worth keeping' if it satisfies all of:")
    out_lines.append("- Expectancy increases by at least +0.10R")
    out_lines.append("- Total return: negative → non-negative OR grows")
    out_lines.append("- Max drawdown doesn't get materially worse (≤ +2pp)")
    out_lines.append("- Profit factor moves toward 1.0+")
    out_lines.append("- Win rate doesn't collapse (within -5pp)")
    out_lines.append("")

    out_lines.append("## Step-by-Step Evaluation\n")
    for i in range(1, len(summaries)):
        prior = summaries[i - 1]
        current = summaries[i]
        passed, notes = _evaluate_improvement(prior, current)
        out_lines.append(f"### {current['label']} vs {prior['label']}\n")
        for n in notes:
            out_lines.append(f"- {n}")
        verdict = "**KEEP**" if passed else "**REVERT / STOP**"
        out_lines.append(f"\n{verdict}\n")

    out_lines.append("## Full Strategy Verdict\n")
    final = summaries[-1]
    full_criteria_met = (
        final["expectancy_r"] >= 0.20 and
        final["total_return_pct"] >= 0 and
        final["profit_factor"] >= 1.10 and
        final["max_dd_pct"] <= 12.0
    )
    out_lines.append(f"Final configuration: **{final['label']}**\n")
    out_lines.append("Pre-committed thresholds for 'real edge found':")
    out_lines.append(f"- Final expectancy ≥ +0.20R: {final['expectancy_r']:+.3f}R "
                     f"({'PASS' if final['expectancy_r'] >= 0.20 else 'FAIL'})")
    out_lines.append(f"- Final return ≥ 0: {final['total_return_pct']:+.2f}% "
                     f"({'PASS' if final['total_return_pct'] >= 0 else 'FAIL'})")
    out_lines.append(f"- Profit factor ≥ 1.10: {final['profit_factor']:.2f} "
                     f"({'PASS' if final['profit_factor'] >= 1.10 else 'FAIL'})")
    out_lines.append(f"- Max DD ≤ 12%: {final['max_dd_pct']:.2f}% "
                     f"({'PASS' if final['max_dd_pct'] <= 12.0 else 'FAIL'})")
    out_lines.append("")
    if full_criteria_met:
        out_lines.append("**VERDICT: Tuned strategy meets thresholds. "
                         "Proceed to paper trading with this configuration.**\n")
    else:
        out_lines.append("**VERDICT: Tuned strategy does NOT meet thresholds. "
                         "Either extend data window via yfinance, or accept that "
                         "the strategy is marginal.**\n")

    out_lines.append("## Next steps available\n")
    out_lines.append("- Use `python -m app.scripts.diagnose --backtest-id N` "
                     "to run the full diagnostic suite against any test's "
                     "backtest_id (see summary table above for the IDs).")
    out_lines.append("- Use `python -m app.scripts.diagnose --list` to see all "
                     "persisted backtests.")

    report = "\n".join(out_lines)
    print(report)

    if args.output:
        out_path = Path(args.output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report)
        log.info("comparison report written to %s", out_path)

    return 0


if __name__ == "__main__":
    sys.exit(main())

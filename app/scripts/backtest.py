"""
Run a backtest against cached OHLCV data.

Usage:
    python -m app.scripts.backtest                       # full available window
    python -m app.scripts.backtest --since 2024-06-01
    python -m app.scripts.backtest --until 2025-12-31
    python -m app.scripts.backtest --equity 50000
    python -m app.scripts.backtest --output /path/to/report.md

Reads OHLCV from the SQLite cache (you must have run warm_cache first).
Writes a markdown report to stdout and optionally to a file.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

from app.backtest import BacktestConfig, render_report, run_backtest
from app.config import get_settings
from app.data.cache import load_bars
from app.data.database import connect
from app.data.universe import SPY_TICKER, UNIVERSE


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run a backtest of the trend-pullback strategy.")
    p.add_argument("--since", type=str, default=None,
                   help="Start date (ISO format YYYY-MM-DD). Default: earliest cached bar + 200 warmup.")
    p.add_argument("--until", type=str, default=None,
                   help="End date (ISO format YYYY-MM-DD). Default: latest cached bar.")
    p.add_argument("--equity", type=float, default=None,
                   help="Starting equity in dollars. Default: from .env (ACCOUNT_EQUITY).")
    p.add_argument("--risk-per-trade", type=float, default=None,
                   help="Risk per trade as percentage of equity. Default: from .env.")
    p.add_argument("--slippage", type=float, default=0.05,
                   help="Slippage percentage per fill (default 0.05).")
    p.add_argument("--output", type=str, default=None,
                   help="Write the markdown report to this file in addition to stdout.")
    p.add_argument("--quiet", action="store_true",
                   help="Suppress INFO-level engine output (just print final report).")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("barelyswingtrade.backtest_cli")

    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()
    if not db_path.exists():
        log.error("database not found at %s. Run init_db + warm_cache first.", db_path)
        return 2

    config = BacktestConfig(
        starting_equity=args.equity if args.equity is not None else settings.account_equity,
        risk_per_trade_pct=args.risk_per_trade if args.risk_per_trade is not None else settings.risk_per_trade_pct,
        max_daily_loss_pct=settings.max_daily_loss_pct,
        max_open_positions=settings.max_open_positions,
        slippage_pct=args.slippage,
    )
    if args.since:
        try:
            config.start_date = date.fromisoformat(args.since)
        except ValueError:
            log.error("--since must be ISO date YYYY-MM-DD, got %r", args.since)
            return 2
    if args.until:
        try:
            config.end_date = date.fromisoformat(args.until)
        except ValueError:
            log.error("--until must be ISO date YYYY-MM-DD, got %r", args.until)
            return 2

    log.info("loading price data from cache...")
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
    if spy_df is None or spy_df.empty:
        log.error("SPY data missing - regime detection requires it. Run warm_cache.")
        return 2
    log.info("loaded %d symbols, %d total bars", len(price_data),
             sum(len(df) for df in price_data.values()))

    log.info("running backtest...")
    result = run_backtest(config, price_data, spy_df)
    log.info("backtest complete: %d trades, final equity $%.2f",
             len(result.trades),
             result.equity_curve[-1][1] if result.equity_curve else 0.0)

    # Persist to SQLite for later diagnostic queries
    from app.backtest.persist import persist_backtest_result
    backtest_id = persist_backtest_result(db_path, config, result, price_data, spy_df)
    log.info("persisted as backtest_id=%d (use 'diagnose' to analyze)", backtest_id)

    report_md = render_report(result)

    # Print to stdout (always)
    print(report_md)

    if args.output:
        out_path = Path(args.output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report_md)
        log.info("report written to %s", out_path)

    return 0


if __name__ == "__main__":
    sys.exit(main())

"""
Run diagnostic queries against the most recent backtest.

Usage:
    python -m app.scripts.diagnose                          # latest backtest
    python -m app.scripts.diagnose --backtest-id 3          # specific run
    python -m app.scripts.diagnose --output /tmp/diag.md    # also write to file
    python -m app.scripts.diagnose --list                   # list available backtests

The 6 queries answer:
  Q1: Are max-hold force-exits flat or cutting winners short?
  Q2: When did the longest losing streak occur and what was the regime?
  Q3: Does win rate improve in stronger SPY ADX/200EMA buckets?
  Q4: Are sector losses concentrated in time or sector-specific?
  Q5: When do winners hit target_1 - too late for the max-hold window?
  Q6: Does the CORE/THEME/SPEC tiering predict outcomes?
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from app.backtest.diagnose import generate_diagnostic_report
from app.backtest.persist import latest_backtest_id
from app.config import get_settings
from app.data.database import connect


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run diagnostic queries on a persisted backtest.")
    p.add_argument("--backtest-id", type=int, default=None,
                   help="Backtest run ID to analyze. Default: latest.")
    p.add_argument("--list", action="store_true",
                   help="List available backtest runs and exit.")
    p.add_argument("--output", type=str, default=None,
                   help="Also write the markdown report to this file.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("barelyswingtrade.diagnose_cli")

    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()
    if not db_path.exists():
        log.error("database not found at %s. Run backtest first.", db_path)
        return 2

    # Ensure schema is current - safe against databases that predate the
    # diagnostics tables. Idempotent CREATE TABLE IF NOT EXISTS.
    from app.data.database import init_db
    init_db(db_path)

    if args.list:
        with connect(db_path) as conn:
            rows = conn.execute(
                """
                SELECT backtest_id, started_at, window_start, window_end,
                       trade_count, starting_equity, final_equity
                FROM backtest_runs ORDER BY backtest_id DESC LIMIT 20
                """
            ).fetchall()
        if not rows:
            print("No backtest runs persisted yet.")
            return 0
        print("ID  | Started              | Window                   | Trades | $start  | $final")
        print("----+----------------------+--------------------------+--------+---------+--------")
        for r in rows:
            print(f"{r['backtest_id']:3d} | {r['started_at'][:19]} | "
                  f"{r['window_start']} → {r['window_end']} | "
                  f"{r['trade_count']:6d} | "
                  f"${r['starting_equity']:>6,.0f} | ${r['final_equity']:>6,.2f}")
        return 0

    if args.backtest_id is not None:
        backtest_id = args.backtest_id
    else:
        backtest_id = latest_backtest_id(db_path)
        if backtest_id is None:
            log.error("no backtest runs found. Run backtest first.")
            return 2
        log.info("using most recent backtest_id=%d (use --backtest-id to override)", backtest_id)

    report = generate_diagnostic_report(db_path, backtest_id)
    print(report)

    if args.output:
        out_path = Path(args.output).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report)
        log.info("report written to %s", out_path)

    return 0


if __name__ == "__main__":
    sys.exit(main())

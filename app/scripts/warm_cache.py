"""
Warm the OHLCV cache with daily bars from Alpaca.

Usage:
    python -m app.scripts.warm_cache                 # last 2 years
    python -m app.scripts.warm_cache --years 1       # last 1 year
    python -m app.scripts.warm_cache --since 2024-01-01

Pulls daily bars for every symbol in the universe (tradeable + regime-only)
and writes them to SQLite. Incremental: re-running only fetches bars newer
than the latest cached date per symbol.

This script is safe to interrupt - it commits per symbol. Re-run resumes
from where it stopped.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from app.config import get_settings
from app.data.alpaca_client import AlpacaAuthError, client_from_settings
from app.data.guarded_refresh import guarded_refresh
from app.data.session_integrity import completed_session
from app.data.database import connect, init_db
from app.data.universe import UNIVERSE


def _db_path() -> Path:
    settings = get_settings()
    return Path(settings.database_url.split("///", 1)[1]).resolve()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Warm the OHLCV cache from Alpaca.")
    p.add_argument("--years", type=int, default=2,
                   help="How many years of history to fetch (default: 2)")
    p.add_argument("--since", type=str, default=None,
                   help="Override --years; fetch from this ISO date forward")
    p.add_argument("--symbols", type=str, default=None,
                   help="Comma-separated symbols (default: full universe)")
    p.add_argument("--batch-size", type=int, default=10,
                   help="Symbols per Alpaca request (default: 10)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("barelyswingtrade.warm_cache")
    args = parse_args(argv)

    # Determine start date
    if args.since:
        try:
            start_date = date.fromisoformat(args.since)
        except ValueError:
            log.error("--since must be ISO date YYYY-MM-DD, got %r", args.since)
            return 2
    else:
        start_date = date.today() - timedelta(days=int(args.years * 365.25))

    # Resolve symbols
    if args.symbols:
        wanted = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        # Filter to symbols actually in the universe
        all_tickers = {s.ticker for s in UNIVERSE}
        skipped = [s for s in wanted if s not in all_tickers]
        if skipped:
            log.warning("ignoring symbols not in universe: %s", skipped)
        symbols = [s for s in wanted if s in all_tickers]
    else:
        symbols = [s.ticker for s in UNIVERSE]

    # Add SPY explicitly - it's already in the universe but we want to be
    # sure it's first (regime detection depends on it)
    if "SPY" in symbols:
        symbols = ["SPY"] + [s for s in symbols if s != "SPY"]

    now = datetime.now(timezone.utc)

    try:
        end_date = completed_session(now)
    except Exception as exc:
        log.error("calendar unavailable: %s", type(exc).__name__)
        return 1

    if start_date > end_date:
        log.error("requested start follows completed session")
        return 2

    db_path = _db_path()
    init_db(db_path)

    try:
        client = client_from_settings()
    except Exception as exc:
        failure_type = type(exc).__name__

        class UnavailableProvider:
            def fetch_daily_bars(self, *args):
                raise RuntimeError(failure_type)

        client = UnavailableProvider()

    total_bars = 0
    total_symbols_with_data = 0
    failures: list[str] = []

    log.info(
        "guarded cache warming: %d symbols through %s",
        len(symbols), end_date,
    )

    # --batch-size retained for CLI compatibility.
    # Guarded ingestion currently uses per-symbol requests.
    for sym in symbols:
        try:
            outcome = guarded_refresh(
                db_path,
                client,
                sym,
                start_date,
                now=now,
            )

            result = outcome.result

            total_bars += result.bars_written
            total_symbols_with_data += int(
                result.bars_written > 0
            )

            log.info(
                "%s: %s, %d bars written",
                sym, result.state, result.bars_written,
            )

            if result.state == "quarantined":
                failures.append(sym)

        except Exception as exc:
            log.error(
                "%s: refresh failed (%s)",
                sym, type(exc).__name__,
            )
            failures.append(sym)

    log.info(
        "cache warming complete: %d bars across %d symbols (%d symbol failures)",
        total_bars, total_symbols_with_data, len(failures),
    )
    if failures:
        log.warning("failed symbols: %s", failures)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

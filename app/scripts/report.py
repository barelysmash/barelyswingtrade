"""
Report CLI.

Pretty-printed views of backtest and paper-trading data.

Subcommands:
  backtest         - summary of latest or specific backtest run
  paper            - current state of paper positions and closed trades

Examples:
  python -m app.scripts.report backtest
  python -m app.scripts.report backtest --id 3 --trades
  python -m app.scripts.report backtest --id 3 --sectors
  python -m app.scripts.report backtest --id 3 --full
  python -m app.scripts.report paper
  python -m app.scripts.report paper --live      # 15-min delayed live quotes
  python -m app.scripts.report paper --closed
  python -m app.scripts.report paper --all

Notes:
  Some metrics (Sharpe ratio, max drawdown) are computed from the trade
  series rather than read from a summary table - the schema stores raw
  trades and we aggregate at query time. This keeps the underlying data
  authoritative; reports are read-only views.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Sequence

from app.config import get_settings
from app.data.database import connect, init_db


# ---------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------
def _fmt_money(value: float | None, width: int = 10) -> str:
    if value is None:
        return " " * width
    if abs(value) >= 1_000_000:
        return f"${value/1_000_000:>{width-3}.2f}M"
    if abs(value) >= 1_000:
        return f"${value:>{width-1},.0f}"
    return f"${value:>{width-1}.2f}"


def _fmt_pct(value: float | None, signed: bool = False) -> str:
    if value is None:
        return "    -"
    if signed:
        return f"{value:+.2f}%"
    return f"{value:.1f}%"


def _fmt_r(value: float | None) -> str:
    if value is None:
        return "    -"
    return f"{value:+.3f}R"


def _hr(width: int = 80) -> str:
    return "─" * width


def _header(text: str, width: int = 80) -> str:
    return f"\n{text}\n{_hr(width)}"


# ---------------------------------------------------------------
# Drawdown and Sharpe - computed from trade series
# ---------------------------------------------------------------
def compute_drawdown_and_sharpe(
    trade_pnls: Sequence[float],
    starting_equity: float,
) -> dict:
    """
    Compute max drawdown (%) and Sharpe-equivalent ratio from a trade P&L
    series. Returns dict with max_dd_pct, sharpe.

    Note: this is "trade Sharpe" - mean / stdev of per-trade returns,
    annualized assuming ~50 trades/year (the backtest trade rate). Not the
    daily-bar Sharpe a quant fund would compute, but a useful relative
    quality metric for comparing strategy configs.
    """
    if not trade_pnls:
        return {"max_dd_pct": 0.0, "sharpe": 0.0}

    # Equity curve
    equity = starting_equity
    peak = starting_equity
    max_dd_pct = 0.0
    for pnl in trade_pnls:
        equity += pnl
        if equity > peak:
            peak = equity
        if peak > 0:
            dd = (peak - equity) / peak * 100
            if dd > max_dd_pct:
                max_dd_pct = dd

    # Trade-level Sharpe (per-trade % returns)
    pct_returns = [pnl / starting_equity * 100 for pnl in trade_pnls]
    if len(pct_returns) >= 2:
        mean_r = statistics.mean(pct_returns)
        stdev_r = statistics.stdev(pct_returns)
        # Annualize assuming ~50 trades/year
        if stdev_r > 0:
            sharpe = (mean_r / stdev_r) * math.sqrt(50)
        else:
            sharpe = 0.0
    else:
        sharpe = 0.0

    return {"max_dd_pct": max_dd_pct, "sharpe": sharpe}


# ---------------------------------------------------------------
# Backtest subcommand
# ---------------------------------------------------------------
def cmd_backtest(
    db_path: Path,
    run_id: int | None,
    show_trades: bool,
    show_sectors: bool,
    show_exits: bool,
    show_full: bool,
) -> int:
    with connect(db_path) as conn:
        # Pick the run
        if run_id is None:
            row = conn.execute(
                "SELECT backtest_id FROM backtest_runs ORDER BY backtest_id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                print("No backtest runs found.", file=sys.stderr)
                return 1
            run_id = row["backtest_id"]

        run = conn.execute(
            "SELECT * FROM backtest_runs WHERE backtest_id = ?", (run_id,)
        ).fetchone()
        if run is None:
            print(f"No backtest run with id={run_id}", file=sys.stderr)
            return 1

        trades = conn.execute(
            "SELECT * FROM backtest_trades WHERE backtest_id = ? "
            "ORDER BY entry_bar_date",
            (run_id,),
        ).fetchall()

    print(_header(f"Backtest Run #{run_id}", 80))
    print(f"  Started:        {run['started_at'][:19]}")
    print(f"  Window:         {run['window_start']} → {run['window_end']}")
    print(f"  Starting eq:    {_fmt_money(run['starting_equity'])}")
    print(f"  Final eq:       {_fmt_money(run['final_equity'])}")
    ret_pct = (run['final_equity'] / run['starting_equity'] - 1) * 100
    print(f"  Return:         {_fmt_pct(ret_pct, signed=True)}")
    print(f"  Days simulated: {run['days_simulated']}")
    print(f"  Days lockout:   {run['days_lockout']}")
    print()

    # Funnel
    print("  Signal funnel:")
    print(f"    Generated:   {run['signals_generated']:>6,}")
    print(f"    Actionable:  {run['signals_actionable']:>6,}")
    print(f"    Taken:       {run['signals_taken']:>6,}")
    if run['signals_generated'] > 0:
        pct = run['signals_actionable'] / run['signals_generated'] * 100
        print(f"    (Actionable / Generated: {pct:.2f}%)")

    # Config snapshot
    try:
        config = json.loads(run['config_json'])
        print("\n  Config:")
        for k in ("starting_equity", "risk_per_trade_pct", "max_daily_loss_pct",
                  "max_open_positions", "max_spec_positions",
                  "max_new_per_sector_per_day", "slippage_pct"):
            if k in config:
                print(f"    {k}: {config[k]}")
    except (json.JSONDecodeError, TypeError):
        pass

    if not trades:
        print(f"\n  No trades recorded for backtest #{run_id}.")
        return 0

    # Performance stats from the trade series
    pnls = [t['pnl_dollars'] for t in trades]
    pnl_rs = [t['pnl_r'] for t in trades]
    winners = [t for t in trades if t['is_winner']]
    losers = [t for t in trades if not t['is_winner']]
    win_rate = len(winners) / len(trades) * 100 if trades else 0
    expectancy_r = statistics.mean(pnl_rs)
    total_pnl = sum(pnls)
    avg_win_r = statistics.mean(t['pnl_r'] for t in winners) if winners else 0
    avg_loss_r = statistics.mean(t['pnl_r'] for t in losers) if losers else 0
    gross_win = sum(t['pnl_dollars'] for t in trades if t['pnl_dollars'] > 0)
    gross_loss = abs(sum(t['pnl_dollars'] for t in trades if t['pnl_dollars'] < 0))
    profit_factor = gross_win / gross_loss if gross_loss > 0 else float('inf')
    dd_sharpe = compute_drawdown_and_sharpe(pnls, run['starting_equity'])

    print(_header("Performance", 80))
    print(f"  Trades:         {len(trades)}")
    print(f"  Win rate:       {_fmt_pct(win_rate)}  ({len(winners)} winners / {len(losers)} losers)")
    print(f"  Expectancy:     {_fmt_r(expectancy_r)} per trade")
    print(f"  Total P&L:      {_fmt_money(total_pnl)}")
    print(f"  Profit factor:  {profit_factor:.2f}")
    print(f"  Avg winner:     {_fmt_r(avg_win_r)}")
    print(f"  Avg loser:      {_fmt_r(avg_loss_r)}")
    print(f"  Max drawdown:   {_fmt_pct(dd_sharpe['max_dd_pct'])}")
    print(f"  Sharpe (trade): {dd_sharpe['sharpe']:.2f}")

    # Optional sections
    if show_exits or show_full:
        _print_exit_breakdown(trades)

    if show_sectors or show_full:
        _print_sector_breakdown(trades)

    if show_trades or show_full:
        _print_trade_detail(trades)

    return 0


def _print_exit_breakdown(trades):
    print(_header("By Exit Reason", 80))
    by_exit: dict[str, list] = {}
    for t in trades:
        by_exit.setdefault(t['primary_exit_reason'], []).append(t)

    print(f"  {'Exit reason':<22} {'n':>4} {'Win%':>6} {'Avg R':>8} {'Total $':>10}")
    print(f"  {'─' * 22} {'─' * 4} {'─' * 6} {'─' * 8} {'─' * 10}")
    for reason, group in sorted(by_exit.items(), key=lambda kv: -len(kv[1])):
        n = len(group)
        wr = sum(1 for t in group if t['is_winner']) / n * 100
        avg_r = statistics.mean(t['pnl_r'] for t in group)
        total = sum(t['pnl_dollars'] for t in group)
        print(f"  {reason:<22} {n:>4} {_fmt_pct(wr):>6} {_fmt_r(avg_r):>8} {_fmt_money(total)}")


def _print_sector_breakdown(trades):
    print(_header("By Sector", 80))
    by_sector: dict[str, list] = {}
    for t in trades:
        by_sector.setdefault(t['sector'], []).append(t)

    print(f"  {'Sector':<16} {'n':>4} {'Win%':>6} {'Avg R':>8} {'Total $':>10}")
    print(f"  {'─' * 16} {'─' * 4} {'─' * 6} {'─' * 8} {'─' * 10}")
    rows = []
    for sector, group in by_sector.items():
        n = len(group)
        wr = sum(1 for t in group if t['is_winner']) / n * 100
        avg_r = statistics.mean(t['pnl_r'] for t in group)
        total = sum(t['pnl_dollars'] for t in group)
        rows.append((sector, n, wr, avg_r, total))
    # Sort by total dollars descending
    rows.sort(key=lambda r: -r[4])
    for sector, n, wr, avg_r, total in rows:
        print(f"  {sector:<16} {n:>4} {_fmt_pct(wr):>6} {_fmt_r(avg_r):>8} {_fmt_money(total)}")


def _print_trade_detail(trades):
    print(_header("Trades (all, by entry date)", 80))
    print(f"  {'Symbol':<7} {'Entered':<11} {'Exited':<11} {'Bars':>4} {'Q':>2} "
          f"{'Entry':>8} {'R':>8} {'$':>8} {'Exit':<22}")
    print(f"  {'─' * 7} {'─' * 11} {'─' * 11} {'─' * 4} {'─' * 2} "
          f"{'─' * 8} {'─' * 8} {'─' * 8} {'─' * 22}")
    for t in trades:
        print(f"  {t['symbol']:<7} {t['entry_bar_date']:<11} {t['last_exit_date']:<11} "
              f"{t['bars_held']:>4} {t['quality']:>2} {t['entry_price']:>8.2f} "
              f"{_fmt_r(t['pnl_r']):>8} {_fmt_money(t['pnl_dollars'])} "
              f"{t['primary_exit_reason']:<22}")


# ---------------------------------------------------------------
# Paper subcommand
# ---------------------------------------------------------------
def _latest_close_for(db_path: Path, symbol: str) -> float | None:
    """Best-effort lookup of the most recent cached close for a symbol.

    Returns None if the symbol has no bars in the cache.
    """
    from app.data.cache import load_bars
    try:
        with connect(db_path) as conn:
            df = load_bars(conn, symbol)
        if df is None or df.empty:
            return None
        return float(df["close"].iloc[-1])
    except Exception:  # noqa: BLE001
        return None


def _live_quote_for(symbol: str) -> tuple[float | None, str]:
    """Best-effort live quote via Alpaca's fetch_latest_trade.

    Returns (price, source_label). source_label is 'live (15-min delay)' on
    success or 'cache fallback' on failure. Used by --live flag.
    """
    try:
        from app.data.alpaca_client import client_from_settings
        client = client_from_settings()
        trade = client.fetch_latest_trade(symbol)
        if trade and trade.get("price", 0) > 0:
            return float(trade["price"]), "live"
    except Exception:  # noqa: BLE001
        pass
    return None, "cache fallback"


def _pct_change(from_val: float, to_val: float) -> float | None:
    """(to_val - from_val) / from_val * 100, or None if from_val invalid."""
    if from_val is None or from_val <= 0:
        return None
    return (to_val - from_val) / from_val * 100


def cmd_paper(db_path: Path, show_closed: bool, show_all: bool,
              live: bool = False) -> int:
    with connect(db_path) as conn:
        if show_all:
            statuses = ['pending', 'open', 'partial', 'closed', 'cancelled']
        elif show_closed:
            statuses = ['closed']
        else:
            statuses = ['pending', 'open', 'partial']
        positions = conn.execute(
            f"SELECT * FROM paper_positions "
            f"WHERE status IN ({','.join('?' * len(statuses))}) "
            f"ORDER BY position_id DESC",
            statuses,
        ).fetchall()
        trades = conn.execute(
            "SELECT * FROM paper_trades ORDER BY closed_at_bar DESC"
        ).fetchall()

    # Current positions block - now with latest close and distance metrics
    print(_header("Paper Positions", 110))
    if not positions:
        print("  (none matching filter)")
    else:
        print(f"  {'ID':>4} {'Symbol':<7} {'Q':>2} {'Status':<10} {'Shares':>6} "
              f"{'Entry':>9} {'Last':>9} {'vs Entry':>9} {'Stop':>9} "
              f"{'vs Stop':>9} {'Target':>9}")
        print(f"  {'─' * 4} {'─' * 7} {'─' * 2} {'─' * 10} {'─' * 6} "
              f"{'─' * 9} {'─' * 9} {'─' * 9} {'─' * 9} "
              f"{'─' * 9} {'─' * 9}")
        for p in positions:
            quality = p['quality'] if 'quality' in p.keys() and p['quality'] else '-'
            if live:
                last, src = _live_quote_for(p['symbol'])
                if last is None:
                    last = _latest_close_for(db_path, p['symbol'])
            else:
                last = _latest_close_for(db_path, p['symbol'])
            last_str = f"${last:>8.2f}" if last is not None else "        -"

            if last is not None and p['entry_price'] > 0:
                vs_entry = _pct_change(p['entry_price'], last)
                vs_entry_str = f"{vs_entry:+7.2f}%" if vs_entry is not None else "        -"
            else:
                vs_entry_str = "        -"

            if last is not None and p['current_stop'] > 0:
                vs_stop = _pct_change(p['current_stop'], last)
                vs_stop_str = f"{vs_stop:+7.2f}%" if vs_stop is not None else "        -"
            else:
                vs_stop_str = "        -"

            print(f"  {p['position_id']:>4} {p['symbol']:<7} {quality:>2} {p['status']:<10} "
                  f"{p['shares_remaining']:>6} ${p['entry_price']:>8.2f} "
                  f"{last_str:>9} {vs_entry_str:>9} "
                  f"${p['current_stop']:>8.2f} {vs_stop_str:>9} "
                  f"${p['target_1']:>8.2f}")

        if live:
            print(f"\n  Last = live Alpaca IEX trade (~15-min delay). "
                  f"Falls back to cache when live unavailable.")
        else:
            print(f"\n  Last = most recent close in OHLCV cache. "
                  f"Pass --live for current intraday price.")

    # Closed-trade P&L
    if trades:
        print(_header("Closed Paper Trades", 90))
        print(f"  {'Symbol':<7} {'Q':>2} {'Entered':<11} {'Exited':<11} {'Bars':>4} "
              f"{'Entry':>8} {'Exit':>8} {'R':>8} {'P&L $':>9} {'Reason':<18}")
        print(f"  {'─' * 7} {'─' * 2} {'─' * 11} {'─' * 11} {'─' * 4} "
              f"{'─' * 8} {'─' * 8} {'─' * 8} {'─' * 9} {'─' * 18}")
        for t in trades:
            q = t['quality'] if 'quality' in t.keys() and t['quality'] else '-'
            print(f"  {t['symbol']:<7} {q:>2} {t['opened_at_bar']:<11} {t['closed_at_bar']:<11} "
                  f"{t['bars_held']:>4} {t['entry_price']:>8.2f} "
                  f"{t['exit_price']:>8.2f} {_fmt_r(t['pnl_r']):>8} "
                  f"{_fmt_money(t['pnl_dollars'])} {t['exit_reason']:<18}")

        # Summary stats - same metrics we report on backtests
        print(_header("Paper Performance", 80))
        pnls = [t['pnl_dollars'] for t in trades]
        pnl_rs = [t['pnl_r'] for t in trades]
        winners = [t for t in trades if t['pnl_dollars'] > 0]
        losers = [t for t in trades if t['pnl_dollars'] < 0]
        win_rate = len(winners) / len(trades) * 100 if trades else 0
        expectancy_r = statistics.mean(pnl_rs)
        total_pnl = sum(pnls)
        gross_win = sum(t['pnl_dollars'] for t in trades if t['pnl_dollars'] > 0)
        gross_loss = abs(sum(t['pnl_dollars'] for t in trades if t['pnl_dollars'] < 0))
        profit_factor = gross_win / gross_loss if gross_loss > 0 else float('inf')
        # Starting equity from config - use 25000 default if unknown
        from app.config import get_settings
        starting_eq = get_settings().account_equity
        dd_sharpe = compute_drawdown_and_sharpe(pnls, starting_eq)
        print(f"  Trades:         {len(trades)}")
        print(f"  Win rate:       {_fmt_pct(win_rate)}  ({len(winners)} winners / {len(losers)} losers)")
        print(f"  Expectancy:     {_fmt_r(expectancy_r)} per trade")
        print(f"  Total P&L:      {_fmt_money(total_pnl)}")
        print(f"  Profit factor:  {profit_factor:.2f}")
        print(f"  Max drawdown:   {_fmt_pct(dd_sharpe['max_dd_pct'])}")
        print(f"  Sharpe (trade): {dd_sharpe['sharpe']:.2f}")

        # Validation context (paper-trade discipline)
        print()
        print(f"  Pre-committed validation: ≥+0.100R over 3-month window")
        if expectancy_r >= 0.10:
            print(f"  Status: ✓ PASSING ({_fmt_r(expectancy_r)} ≥ +0.100R)")
        elif expectancy_r >= 0:
            print(f"  Status: ⏳ MARGINAL ({_fmt_r(expectancy_r)}, between 0 and +0.100R)")
        else:
            print(f"  Status: ✗ BELOW ZERO ({_fmt_r(expectancy_r)})")
    elif show_closed or show_all:
        print(_header("Closed Paper Trades", 80))
        print("  (no closed trades yet)")

    return 0


# ---------------------------------------------------------------
# CLI plumbing
# ---------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="BarelySwingTrade report CLI")
    sub = p.add_subparsers(dest="command", required=True)

    bp = sub.add_parser("backtest", help="Backtest run report")
    bp.add_argument("--id", type=int, default=None,
                    help="Specific backtest_id (default: latest)")
    bp.add_argument("--trades", action="store_true", help="Show trade detail")
    bp.add_argument("--sectors", action="store_true", help="Show sector breakdown")
    bp.add_argument("--exits", action="store_true", help="Show exit-reason breakdown")
    bp.add_argument("--full", action="store_true", help="Show all sections")

    pp = sub.add_parser("paper", help="Paper-trading report")
    pp.add_argument("--closed", action="store_true",
                    help="Only show closed positions")
    pp.add_argument("--all", action="store_true",
                    help="Show all positions including cancelled")
    pp.add_argument("--live", action="store_true",
                    help="Fetch live (~15-min delayed) prices from Alpaca instead of cache")

    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()
    init_db(db_path)
    if args.command == "backtest":
        return cmd_backtest(
            db_path, args.id, args.trades, args.sectors, args.exits, args.full
        )
    elif args.command == "paper":
        return cmd_paper(db_path, args.closed, args.all, args.live)
    return 2


if __name__ == "__main__":
    sys.exit(main())

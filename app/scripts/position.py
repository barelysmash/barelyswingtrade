"""
Manage paper positions: list, confirm-entry, cancel.

Usage:
    python -m app.scripts.position list                   # show all positions
    python -m app.scripts.position list --status pending  # filter
    python -m app.scripts.position confirm <id> <price>   # confirm a pending entry filled at price
    python -m app.scripts.position cancel <id> [reason]   # cancel a pending position

Examples:
    python -m app.scripts.position list --status pending
    python -m app.scripts.position confirm 3 78.95
    python -m app.scripts.position cancel 4 "did not actually buy"
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

from app.config import get_settings
from app.data.database import connect, init_db
from app.portfolio import cancel_position, confirm_entry


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Manage paper positions.")
    sub = p.add_subparsers(dest="command", required=True)

    list_p = sub.add_parser("list", help="List positions")
    list_p.add_argument("--status", choices=["pending", "open", "partial", "closed", "cancelled", "all"],
                        default="all", help="Filter by status (default: all)")
    list_p.add_argument("--limit", type=int, default=20)

    confirm_p = sub.add_parser("confirm", help="Confirm a pending entry filled")
    confirm_p.add_argument("position_id", type=int)
    confirm_p.add_argument("fill_price", type=float)
    confirm_p.add_argument("--fill-date", type=str, default=None,
                           help="ISO date the fill occurred (default: today)")

    cancel_p = sub.add_parser("cancel", help="Cancel a pending position")
    cancel_p.add_argument("position_id", type=int)
    cancel_p.add_argument("reason", nargs="?", default="manual cancel",
                          help="Reason for cancellation")

    return p.parse_args(argv)


def cmd_list(db_path: Path, status_filter: str, limit: int) -> int:
    with connect(db_path) as conn:
        if status_filter == "all":
            rows = conn.execute(
                "SELECT * FROM paper_positions ORDER BY position_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM paper_positions WHERE status = ? "
                "ORDER BY position_id DESC LIMIT ?",
                (status_filter, limit),
            ).fetchall()

    if not rows:
        print(f"No positions found with status={status_filter}")
        return 0

    print(f"{'ID':>4} {'Symbol':<7} {'Status':<10} {'Shares':>6} "
          f"{'Entry':>10} {'Stop':>10} {'Target':>10} {'Opened':>11}")
    print("-" * 80)
    for r in rows:
        print(f"{r['position_id']:>4} {r['symbol']:<7} {r['status']:<10} "
              f"{r['shares_remaining']:>6} "
              f"${r['entry_price']:>9.2f} ${r['current_stop']:>9.2f} "
              f"${r['target_1']:>9.2f} {r['opened_at_bar']:>11}")
    return 0


def cmd_confirm(db_path: Path, position_id: int,
                fill_price: float, fill_date_str: str | None) -> int:
    fill_date = date.fromisoformat(fill_date_str) if fill_date_str else date.today()

    # Verify the position is in 'pending' state
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, symbol FROM paper_positions WHERE position_id = ?",
            (position_id,),
        ).fetchone()
    if row is None:
        print(f"ERROR: position {position_id} not found", file=sys.stderr)
        return 1
    if row["status"] != "pending":
        print(f"ERROR: position {position_id} is in status '{row['status']}', "
              f"only 'pending' positions can be confirmed", file=sys.stderr)
        return 1

    confirm_entry(db_path, position_id, fill_price, fill_date)
    print(f"Confirmed position {position_id} ({row['symbol']}) at ${fill_price:.2f} on {fill_date}")
    return 0


def cmd_cancel(db_path: Path, position_id: int, reason: str) -> int:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, symbol FROM paper_positions WHERE position_id = ?",
            (position_id,),
        ).fetchone()
    if row is None:
        print(f"ERROR: position {position_id} not found", file=sys.stderr)
        return 1
    if row["status"] not in ("pending", "open", "partial"):
        print(f"ERROR: position {position_id} is already '{row['status']}', cannot cancel",
              file=sys.stderr)
        return 1
    cancel_position(db_path, position_id, reason)
    print(f"Cancelled position {position_id} ({row['symbol']}): {reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING,  # quieter than scans; this is interactive
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = get_settings()
    db_path = Path(settings.database_url.split("///", 1)[1]).resolve()
    init_db(db_path)

    if args.command == "list":
        return cmd_list(db_path, args.status, args.limit)
    elif args.command == "confirm":
        return cmd_confirm(db_path, args.position_id, args.fill_price, args.fill_date)
    elif args.command == "cancel":
        return cmd_cancel(db_path, args.position_id, args.reason)
    else:
        print(f"unknown command: {args.command}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

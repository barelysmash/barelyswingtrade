"""Local operator interface for historical reconciliation review."""

import argparse
import json
import sqlite3
from pathlib import Path

from app.data.reconciliation_store import (
    list_candidates,
    load_candidate,
    reject_candidate,
)


def quarantine_inventory(db_path):
    conn = sqlite3.connect(
        db_path.resolve().as_uri() + "?mode=ro",
        uri=True,
    )
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")

        exists = conn.execute("""
            SELECT 1 FROM sqlite_master
            WHERE type='table'
              AND name='history_quality'
        """).fetchone()

        if not exists:
            return []

        return [
            dict(row)
            for row in conn.execute("""
                SELECT symbol, state, reason, updated_at
                FROM history_quality
                WHERE state='quarantined'
                ORDER BY symbol
            """)
        ]
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(
        description="Historical reconciliation review"
    )

    parser.add_argument(
        "--db", type=Path, required=True
    )

    sub = parser.add_subparsers(
        dest="command", required=True
    )

    sub.add_parser("quarantine")

    listing = sub.add_parser("list")
    listing.add_argument(
        "--status",
        choices=[
            "pending", "approved",
            "rejected", "superseded",
        ],
    )

    show = sub.add_parser("show")
    show.add_argument("candidate_id")

    reject = sub.add_parser("reject")
    reject.add_argument("candidate_id")
    reject.add_argument("--reviewer", required=True)
    reject.add_argument("--reason", required=True)

    args = parser.parse_args()

    if not args.db.is_file():
        parser.error("Database does not exist")

    if args.command == "quarantine":
        result = quarantine_inventory(args.db)

    elif args.command == "list":
        result = list_candidates(
            args.db, args.status
        )

    elif args.command == "show":
        result = load_candidate(
            args.db, args.candidate_id
        )

        bars = result.pop("replacement")

        result["replacement_summary"] = {
            "rows": len(bars),
            "first_session": bars.index[0].date().isoformat(),
            "last_session": bars.index[-1].date().isoformat(),
            "first_close": float(bars.iloc[0]["close"]),
            "last_close": float(bars.iloc[-1]["close"]),
        }

    elif args.command == "reject":
        reject_candidate(
            args.db,
            args.candidate_id,
            reviewer=args.reviewer,
            reason=args.reason,
        )

        result = {
            "candidate_id": args.candidate_id,
            "status": "rejected",
        }

    print(json.dumps(
        result, indent=2, allow_nan=False
    ))


if __name__ == "__main__":
    main()

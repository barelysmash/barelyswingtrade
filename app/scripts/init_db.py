"""
Initialize the SQLite database with the BarelySwingTrade schema.

Usage:
    python -m app.scripts.init_db

Idempotent: safe to run multiple times. Creates tables and indexes if
they don't exist; never drops or modifies existing data.
"""
from __future__ import annotations

import logging
from pathlib import Path

from app.config import get_settings
from app.data.database import init_db


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("barelyswingtrade.init_db")

    settings = get_settings()
    # database_url is sqlite+aiosqlite:///./data/barelyswingtrade.db
    # extract just the file path
    db_url = settings.database_url
    if "///" not in db_url:
        log.error("DATABASE_URL must include a file path: %s", db_url)
        return 1
    db_path = Path(db_url.split("///", 1)[1]).resolve()

    log.info("initializing database at %s", db_path)
    init_db(db_path)
    log.info("done. tables created/verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

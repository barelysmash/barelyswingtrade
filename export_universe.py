#!/usr/bin/env python3
"""Generate the legacy universe export from the registry."""

import fcntl
import json
import os
import tempfile

from pathlib import Path
from app.data.universe import REGISTRY_PATH, load_registry


def export_universe():
    target = Path(__file__).resolve().parent / "universe.json"

    with REGISTRY_PATH.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        symbols = load_registry()

        rows = [
            {
                "ticker": s.ticker,
                "tier": s.tier.value,
                "sector": s.sector.value,
                "is_etf": s.is_etf,
                "is_tradeable": s.is_tradeable and s.enabled,
            }
            for s in symbols
        ]

        fd, name = tempfile.mkstemp(
            prefix=".universe-export-",
            dir=target.parent,
        )

        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(rows, handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(name, target)

        finally:
            if os.path.exists(name):
                os.unlink(name)

    print(f"Exported {len(rows)} symbols")
    return len(rows)


if __name__ == "__main__":
    export_universe()

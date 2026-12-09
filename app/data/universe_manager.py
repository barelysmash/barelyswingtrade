"""Persistent universe management with revision locking."""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile

from datetime import datetime, timezone

from app.data import universe as u


PROTECTED = {"SPY", "SGOV", "BIL", "VIXY"}


class RevisionConflict(ValueError):
    pass


def snapshot():
    payload = json.loads(u.REGISTRY_PATH.read_text())

    if payload["schema_version"] != 1:
        raise ValueError("Unsupported registry schema")

    return payload


def validate_row(row):
    ticker = row["ticker"]

    if not re.fullmatch(r"[A-Z]{1,10}(?:\.[A-Z]{1,3})?", ticker):
        raise ValueError("Invalid ticker")

    u.Tier(row["tier"])
    u.Sector(row["sector"])

    for key in (
        "enabled", "is_etf",
        "is_tradeable", "pending_history"
    ):
        if type(row[key]) is not bool:
            raise ValueError(f"{key} must be boolean")

    if len(row["notes"]) > 500:
        raise ValueError("Notes exceed 500 characters")

    if row["sector"] == "regime_only":
        raise ValueError("Regime-only classification is reserved")

    if not row["is_tradeable"]:
        raise ValueError("Use enabled=false to disable symbols")

    if row["enabled"] and row["sector"] == "unclassified":
        raise ValueError("Classify symbol before enabling")


def atomic_save(payload):
    path = u.REGISTRY_PATH

    fd, name = tempfile.mkstemp(
        prefix=".universe-",
        dir=path.parent,
    )

    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(name, path)

        dir_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    finally:
        if os.path.exists(name):
            os.unlink(name)



def verify_provider(ticker):
    """Validate market-data availability without placing orders."""
    from datetime import date, timedelta
    from app.data.alpaca_client import client_from_settings

    end = date.today()
    start = end - timedelta(days=730)

    try:
        client = client_from_settings()
        results = client.fetch_daily_bars_batch(
            [ticker], start, end
        )
        df = results.get(ticker)

        if df is None or df.empty:
            raise ValueError("No historical data returned")

        count = int(df.index.nunique())
        latest = df.index.max().date()

        if (end - latest).days > 7:
            raise ValueError("Provider data is stale")

        close = float(df.loc[df.index.max(), "close"])

        import math
        if not math.isfinite(close) or close <= 0:
            raise ValueError("Invalid latest closing price")

        return {
            "verified": True,
            "bars": count,
            "latest_bar": latest.isoformat(),
            "history_ready": count >= 200,
        }

    except Exception as exc:
        raise ValueError(
            f"Provider validation failed for {ticker}"
        ) from exc


def update_symbol(ticker, changes, expected_revision,
                  held_tickers=()):

    ticker = ticker.strip().upper()

    if ticker in PROTECTED:
        raise ValueError("Protected regime instrument")

    lock_path = u.REGISTRY_PATH.with_suffix(".lock")

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        payload = snapshot()

        if callable(held_tickers):
            held_tickers = held_tickers()

        if payload["revision"] != expected_revision:
            raise RevisionConflict(
                "Registry changed; reload before saving"
            )

        rows = payload["symbols"]

        old = next(
            (row for row in rows if row["ticker"] == ticker),
            None,
        )

        allowed = {
            "tier", "sector", "is_etf",
            "enabled", "notes",
        }

        if set(changes) - allowed:
            raise ValueError("Unsupported editable field")

        if old is None:
            row = {
                "ticker": ticker,
                "tier": "SPEC",
                "sector": "unclassified",
                "is_etf": False,
                "is_tradeable": True,
                "pending_history": True,
                "enabled": False,
                "notes": "",
            }
        else:
            row = dict(old)

        row.update(changes)

        validate_row(row)

        if old is None and row["enabled"]:
            raise ValueError(
                "New symbols must first be registered disabled"
            )

        if old is not None and ticker in held_tickers:
            for field in ("tier", "sector", "is_etf"):
                if old[field] != row[field]:
                    raise ValueError(
                        "Cannot reclassify a held or pending symbol"
                    )

            if old["enabled"] and not row["enabled"]:
                raise ValueError(
                    "Resolve existing positions before disabling"
                )

        if old == row:
            return payload

        if (
            old is not None
            and not old["enabled"]
            and row["enabled"]
        ):
            verification = verify_provider(ticker)
            row["pending_history"] = (
                not verification["history_ready"]
            )

        if old is None:
            rows.append(row)
        else:
            rows[rows.index(old)] = row

        payload["revision"] += 1

        payload.setdefault("history", []).append({
            "revision": payload["revision"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "operation": "add" if old is None else "update",
            "ticker": ticker,
            "before": old,
            "after": row,
        })

        atomic_save(payload)

        return payload

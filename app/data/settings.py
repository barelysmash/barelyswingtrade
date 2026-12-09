"""
Persisted key-value settings (kv_settings table).

Currently holds the auto-confirm kill switch so it can be toggled at runtime
(via the API) without editing scan/postclose.py. The table is created by the
schema/migration; these helpers read/write it.

DESIGN: get_autoconfirm_enabled() defaults to True when the key is absent.
This deliberately preserves the engine's armed state — adding the kv table
to an already-armed deployment must NOT silently disarm it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from app.data.database import connect

AUTOCONFIRM_KEY = "autoconfirm_enabled"


def get_setting(db_path: Path, key: str, default: str | None = None) -> str | None:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM kv_settings WHERE key=?", (key,)
        ).fetchone()
    return row["value"] if row else default


def set_setting(db_path: Path, key: str, value: str) -> str:
    ts = datetime.now(timezone.utc).isoformat()
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO kv_settings(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, value, ts),
        )
    return ts


def get_setting_meta(db_path: Path, key: str) -> dict | None:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT value, updated_at FROM kv_settings WHERE key=?", (key,)
        ).fetchone()
    return ({"value": row["value"], "updated_at": row["updated_at"]} if row else None)


def get_autoconfirm_enabled(db_path: Path) -> bool:
    """True unless explicitly set false. Default True preserves armed state."""
    return (get_setting(db_path, AUTOCONFIRM_KEY, "true") or "true").lower() == "true"


def set_autoconfirm_enabled(db_path: Path, enabled: bool) -> str:
    return set_setting(db_path, AUTOCONFIRM_KEY, "true" if enabled else "false")

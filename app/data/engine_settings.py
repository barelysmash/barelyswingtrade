"""
Tunable engine parameters (stored in kv_settings), v1 = two real levers.

  min_rr         R:R floor in decide_entry    default 1.5  (decision.py)
  max_hold_bars  hold window for NEW pendings  default 21   (backtest: median 18 bars to target)

Each defaults to its current source-of-truth, so the table appearing changes
NOTHING until a value is explicitly set. Bounds enforced here AND in the API.

(Chase tolerance is intentionally NOT a slider in v1: in the current pullback
logic it only affects the WAIT reason text, not whether a fill happens, so it
isn't a real aggressiveness lever yet. decide_entry still accepts the param.)
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from pathlib import Path

from app.data.settings import get_setting, set_setting

SPEC = {
    "min_rr":        {"default": 1.5, "lo": 1.0, "hi": 3.0, "step": 0.1,
                      "label": "R:R floor", "note": None},
    "max_hold_bars": {"default": 21,  "lo": 5,   "hi": 30,  "step": 1,
                      "label": "Max hold (bars, new positions)",
                      "note": "backtest median: 18 bars to target"},
    "max_open_positions": {"default": 3, "lo": 1, "hi": 5, "step": 1,
                           "label": "Max open positions",
                           "note": "admission-only: gates new entries, never touches open positions"},
}


_INT_KEYS = {"max_hold_bars", "max_open_positions"}


@dataclass
class EngineSettings:
    min_rr: float
    max_hold_bars: int
    max_open_positions: int


def _clamp(key: str, raw):
    spec = SPEC[key]
    v = max(spec["lo"], min(spec["hi"], float(raw)))
    return int(round(v)) if key in _INT_KEYS else round(v, 3)


def get_engine_settings(db_path: Path) -> EngineSettings:
    vals = {}
    for key, spec in SPEC.items():
        raw = get_setting(db_path, f"engine.{key}", None)
        vals[key] = _clamp(key, raw) if raw is not None else spec["default"]
    return EngineSettings(**vals)


def validate_and_set(db_path: Path, key: str, value):
    if key not in SPEC:
        raise KeyError(f"unknown setting '{key}'")
    try:
        float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be numeric")
    stored = _clamp(key, value)
    set_setting(db_path, f"engine.{key}", str(stored))
    return stored


def reset_defaults(db_path: Path) -> EngineSettings:
    for key, spec in SPEC.items():
        set_setting(db_path, f"engine.{key}", str(spec["default"]))
    return get_engine_settings(db_path)


def settings_with_meta(db_path: Path) -> dict:
    return {"values": asdict(get_engine_settings(db_path)), "spec": SPEC}

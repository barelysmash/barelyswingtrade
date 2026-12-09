"""
Entry decision logic for pending positions, adapted to daily bars.

This is the shared 'fill brain' for both the auto-confirm engine and (by
refactor) premarket's _decide_pending. It is a PURE function: no I/O, no DB,
no side effects — given a pending position and a daily bar, it returns a
decision. That purity is what makes it exhaustively testable.

Design (A-correct, daily-bar granularity on the free IEX tier):

  A pending position is a trend-pullback BUY waiting for price to dip into
  the entry zone [zone_low, zone_high]. On the free tier we only see closed
  daily bars, so 'did price enter the zone' is evaluated against the bar's
  OHLC, not intraday ticks.

  entry_price on a pending == zone_high (the worst-case planned entry, top
  of the buy zone). entry_zone_low is the bottom of the zone (0.0 for legacy
  positions created before that column existed -> treated as 'no lower bound').

Decisions:
  GO          -> price traded into the zone with R:R intact; fill at fill_price
  NOGO_CANCEL -> setup broke (gapped through stop, or entirely below zone,
                 or R:R destroyed); cancel the pending, don't carry it
  WAIT        -> price never reached the zone yet (still above zone_high);
                 leave pending for a future bar
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Decision(str, Enum):
    GO = "GO"
    NOGO_CANCEL = "NOGO_CANCEL"
    WAIT = "WAIT"


@dataclass
class Bar:
    open: float
    high: float
    low: float
    close: float


@dataclass
class EntryDecision:
    decision: Decision
    fill_price: float | None  # set only when decision == GO
    reason: str


# Tunables (mirror _decide_pending's thresholds so behavior is consistent)
GAP_UP_CHASE_PCT = 2.0      # if the whole bar is >2% above zone_high, it's a chase
MIN_RR = 1.5                # R:R below this at the fill price -> setup degraded


def decide_entry(
    *,
    zone_high: float,
    zone_low: float,
    stop_loss: float,
    target_1: float,
    bar: Bar,
    min_rr: float = MIN_RR,
) -> EntryDecision:
    """Decide whether a pending fills against this daily bar.

    zone_low == 0.0 means 'legacy / unknown lower bound' -> we skip the
    'gapped entirely below zone' check and rely on zone_high + stop only.
    """
    has_low = zone_low > 0.0

    # --- 1. Did the bar reach the zone at all? ---
    # A pullback fills when the day's LOW dips to/below the top of the zone.
    if bar.low > zone_high:
        # Never traded down into the zone this bar.
        # Distinguish 'still hovering above, wait' from 'gapped way up, chase'.
        gap_pct = (bar.low - zone_high) / zone_high * 100.0
        if gap_pct > GAP_UP_CHASE_PCT:
            return EntryDecision(Decision.WAIT, None,
                f"price {gap_pct:+.1f}% above zone (low {bar.low:.2f} > zone_high {zone_high:.2f}); waiting")
        return EntryDecision(Decision.WAIT, None,
            f"low {bar.low:.2f} just above zone_high {zone_high:.2f}; waiting")

    # --- 2. Did price gap/trade entirely below the zone? (broken setup) ---
    if has_low and bar.high < zone_low:
        return EntryDecision(Decision.NOGO_CANCEL, None,
            f"bar entirely below zone (high {bar.high:.2f} < zone_low {zone_low:.2f}); setup broke")

    # --- 3. Determine the realistic fill price ---
    # If it opened at/below zone_high we'd fill at the open (you don't get
    # filled higher than where it opened); otherwise it traded down to the
    # zone top intraday and we fill at zone_high.
    fill_price = min(bar.open, zone_high)
    # Never fill below the stop — if the open is already <= stop, that's a
    # broken setup, handled next.

    # --- 4. Discipline gates at the fill price (mirror _decide_pending) ---
    if fill_price <= stop_loss:
        return EntryDecision(Decision.NOGO_CANCEL, None,
            f"fill {fill_price:.2f} <= stop {stop_loss:.2f}; loser at entry")

    new_reward = target_1 - fill_price
    new_risk = fill_price - stop_loss
    if new_risk <= 0:
        return EntryDecision(Decision.NOGO_CANCEL, None,
            f"non-positive risk at fill {fill_price:.2f}")
    new_rr = new_reward / new_risk
    if new_rr < min_rr:
        return EntryDecision(Decision.NOGO_CANCEL, None,
            f"R:R {new_rr:.2f} < {min_rr} at fill {fill_price:.2f}; setup degraded")

    # --- 5. GO ---
    return EntryDecision(Decision.GO, round(fill_price, 4),
        f"filled at {fill_price:.2f} (zone {zone_low if has_low else 0:.2f}-{zone_high:.2f}), R:R {new_rr:.2f}")

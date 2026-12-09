"""
Core domain models for BarelySwingTrade.

The Signal object is the single source of truth that flows from the
strategy engine through the risk manager to the UI. Every signal generated
(taken or skipped) is persisted for later analysis.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum


class Action(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"
    DO_NOT_TRADE = "DO_NOT_TRADE"
    PENDING_HISTORY = "PENDING_HISTORY"  # symbol exists but lacks 200+ bars
    NOT_TRADEABLE = "NOT_TRADEABLE"      # regime-only ticker, never trade


class SignalQuality(str, Enum):
    """How clean the setup is. Drives confidence score and sizing."""
    A = "A"  # All conditions met, strong trend, clean pullback
    B = "B"  # Conditions met, some minor concern (extended, weak volume)
    C = "C"  # Marginal, only take if portfolio room and no better signals
    SKIP = "SKIP"


@dataclass
class EntryZone:
    """Range of acceptable entry prices, not a single number."""
    low: float
    high: float

    def contains(self, price: float) -> bool:
        return self.low <= price <= self.high

    def midpoint(self) -> float:
        return (self.low + self.high) / 2


@dataclass
class Signal:
    """
    A single trade recommendation. The risk manager populates the
    `position_*` fields after the strategy proposes the rest.
    """
    # Identification
    symbol: str
    generated_at: datetime
    bar_date: date  # the close date of the triggering bar

    # Recommendation
    action: Action
    quality: SignalQuality

    # Price levels (None for HOLD/DO_NOT_TRADE)
    entry_zone: EntryZone | None = None
    stop_loss: float | None = None
    target_1: float | None = None  # 2R primary target (sell 50% here)
    target_2: float | None = None  # trailed by chandelier; this is the "if hit" estimate

    # Risk geometry
    risk_per_share: float | None = None  # entry_mid - stop_loss for longs
    r_multiple_to_target: float | None = None  # should be ~2.0 by design

    # Position sizing (filled by risk manager)
    position_shares: int | None = None
    position_dollars: float | None = None
    position_risk_dollars: float | None = None  # actual $ at risk = shares * risk_per_share

    # Context
    confidence_score: float = 0.0  # 0-100
    rationale: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)  # reasons we'd skip

    # Metadata for analysis
    indicators_snapshot: dict = field(default_factory=dict)
    strategy_name: str = "trend_pullback_v1"

    def is_actionable(self) -> bool:
        return (
            self.action == Action.BUY
            and self.quality != SignalQuality.SKIP
            and not self.blockers
            and self.position_shares is not None
            and self.position_shares > 0
        )

    def to_summary(self) -> str:
        """One-line summary for logging / CLI."""
        if self.action == Action.DO_NOT_TRADE:
            reasons = "; ".join(self.blockers) or "no setup"
            return f"{self.symbol}: SKIP ({reasons})"
        if self.action == Action.HOLD:
            return f"{self.symbol}: HOLD"
        return (
            f"{self.symbol}: {self.action.value} "
            f"qual={self.quality.value} "
            f"entry={self.entry_zone.low:.2f}-{self.entry_zone.high:.2f} "
            f"stop={self.stop_loss:.2f} "
            f"t1={self.target_1:.2f} "
            f"shares={self.position_shares} "
            f"risk=${self.position_risk_dollars:.0f} "
            f"conf={self.confidence_score:.0f}"
        )


@dataclass
class RegimeState:
    """Market-wide conditions checked once per scan."""
    as_of: date
    spy_adx: float
    vix: float | None  # may be None if we don't have the data
    spy_above_200ema: bool
    is_tradeable: bool
    notes: list[str] = field(default_factory=list)

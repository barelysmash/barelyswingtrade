"""
Position simulator: lifecycle of a single open position.

Mechanics:
  Entry        : limit-buy on the bar AFTER the signal bar. If the bar's
                 low touches the entry zone, we fill at entry_zone.high
                 (pessimistic - assumes the limit didn't get the best price).
                 If the bar opens ABOVE the zone, no fill - signal expires.
  Stop         : if any subsequent bar's low <= stop_price, exit at stop_price.
                 Gap-down through stop: exit at the bar's open (worse fill).
  Target 1     : if any subsequent bar's high >= target_1, sell half, move
                 stop to breakeven (entry_price), begin chandelier trail.
  Chandelier   : after target_1 hit, the remaining position trails by
                 (highest_high_since_entry - 3 * ATR_at_entry). The exit fires
                 when a bar's low <= trailing_stop.
  Max hold     : positions hold for at most 14 trading days. After that,
                 force-exit at the following bar's open. This bounds tail risk.

A Position object is mutable and updated per bar. Each `process_bar()`
returns 0, 1, or 2 PartialExit objects representing fills that day.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum

import pandas as pd


class ExitReason(str, Enum):
    STOP = "stop"
    STOP_GAP = "stop_gap"            # gapped down through stop, filled at open
    TARGET_1 = "target_1"
    TRAILED = "trailed_chandelier"
    MAX_HOLD = "max_hold_force_exit"
    ENTRY_MISSED = "entry_missed"     # zone never touched on next bar


@dataclass
class PartialExit:
    """A single fill event."""
    symbol: str
    exit_date: date
    exit_price: float
    shares: int
    reason: ExitReason


@dataclass
class SimulatedPosition:
    """A position being simulated in the backtest."""

    # Identity
    symbol: str
    signal_bar_date: date
    entry_bar_date: date | None = None

    # Geometry from signal
    entry_zone_low: float = 0.0
    entry_zone_high: float = 0.0
    initial_stop: float = 0.0
    target_1: float = 0.0
    atr_at_signal: float = 0.0

    # Sizing
    shares_initial: int = 0
    entry_price: float = 0.0

    # Mutable state
    shares_remaining: int = 0
    current_stop: float = 0.0
    high_water_price: float = 0.0
    target_1_hit: bool = False
    is_filled: bool = False
    is_closed: bool = False
    bars_held: int = 0

    # Trail params
    chandelier_atr_mult: float = 3.0
    max_hold_bars: int = 14

    def try_fill(self, next_bar: pd.Series, next_bar_date: date) -> PartialExit | None:
        """
        Attempt to fill the entry on the bar AFTER the signal bar.

        Returns:
            None if filled successfully (position state updated)
            PartialExit with reason ENTRY_MISSED if the zone wasn't touched
        """
        if self.is_filled:
            return None

        bar_open = float(next_bar["open"])
        bar_low = float(next_bar["low"])
        bar_high = float(next_bar["high"])

        # Three cases:
        #   (a) open inside or below zone -> fill at max(open, zone_low)
        #   (b) open above zone but low dips into zone -> fill at zone_high (pessimistic)
        #   (c) open above zone and low stays above zone -> signal expires (never touched)

        if bar_open <= self.entry_zone_high:
            # Case (a) - open is at or below the zone top
            fill_price = max(bar_open, self.entry_zone_low)
        elif bar_low <= self.entry_zone_high:
            # Case (b) - intraday low dipped into the zone; assume limit got hit at zone_high
            fill_price = self.entry_zone_high
        else:
            # Case (c) - bar was entirely above the zone; signal expired
            self.is_closed = True
            return PartialExit(
                symbol=self.symbol,
                exit_date=next_bar_date,
                exit_price=bar_open,
                shares=0,
                reason=ExitReason.ENTRY_MISSED,
            )

        self.entry_price = fill_price
        self.entry_bar_date = next_bar_date
        self.shares_remaining = self.shares_initial
        self.current_stop = self.initial_stop
        self.high_water_price = bar_high
        self.is_filled = True
        return None

    def process_bar(self, bar: pd.Series, bar_date: date) -> list[PartialExit]:
        """
        Process one trading day for an open position. Returns 0-2 exits.

        Order of checks matters when multiple events could happen in one bar:
          1. Gap down through stop -> exit at open (worst case)
          2. Stop hit intraday -> exit at stop_price
          3. Target 1 hit -> sell 50%, move stop to breakeven
          4. Update high-water mark
          5. Trailed chandelier check
          6. Max-hold force-exit
        """
        if not self.is_filled or self.is_closed:
            return []

        bar_open = float(bar["open"])
        bar_low = float(bar["low"])
        bar_high = float(bar["high"])
        bar_close = float(bar["close"])

        self.bars_held += 1
        exits: list[PartialExit] = []

        # 1. Gap down through stop: worst case, fill at the open
        if bar_open <= self.current_stop:
            exits.append(PartialExit(
                symbol=self.symbol,
                exit_date=bar_date,
                exit_price=bar_open,
                shares=self.shares_remaining,
                reason=ExitReason.STOP_GAP,
            ))
            self.shares_remaining = 0
            self.is_closed = True
            return exits

        # 2. Intraday stop hit
        if bar_low <= self.current_stop:
            exits.append(PartialExit(
                symbol=self.symbol,
                exit_date=bar_date,
                exit_price=self.current_stop,
                shares=self.shares_remaining,
                reason=ExitReason.STOP,
            ))
            self.shares_remaining = 0
            self.is_closed = True
            return exits

        # 3. Target 1 hit (only if not yet hit)
        if not self.target_1_hit and bar_high >= self.target_1:
            half = self.shares_remaining // 2
            if half > 0:
                exits.append(PartialExit(
                    symbol=self.symbol,
                    exit_date=bar_date,
                    exit_price=self.target_1,
                    shares=half,
                    reason=ExitReason.TARGET_1,
                ))
                self.shares_remaining -= half
                # Move stop to breakeven for the remainder
                self.current_stop = max(self.current_stop, self.entry_price)
            self.target_1_hit = True

        # 4. Update high-water mark for chandelier
        self.high_water_price = max(self.high_water_price, bar_high)

        # 5. Chandelier trail (only active after target_1 hit and shares remain)
        if self.target_1_hit and self.shares_remaining > 0:
            trail_stop = self.high_water_price - self.chandelier_atr_mult * self.atr_at_signal
            self.current_stop = max(self.current_stop, trail_stop)
            # Re-check stop after updating (uses close as proxy for "did it hold")
            if bar_close <= self.current_stop:
                exits.append(PartialExit(
                    symbol=self.symbol,
                    exit_date=bar_date,
                    exit_price=self.current_stop,
                    shares=self.shares_remaining,
                    reason=ExitReason.TRAILED,
                ))
                self.shares_remaining = 0
                self.is_closed = True
                return exits

        # 6. Max hold force-exit
        if self.bars_held >= self.max_hold_bars and self.shares_remaining > 0:
            exits.append(PartialExit(
                symbol=self.symbol,
                exit_date=bar_date,
                exit_price=bar_close,
                shares=self.shares_remaining,
                reason=ExitReason.MAX_HOLD,
            ))
            self.shares_remaining = 0
            self.is_closed = True

        return exits


@dataclass
class ClosedTrade:
    """A completed round trip - position fully closed. The unit of analysis."""
    symbol: str
    sector: str
    tier: str
    quality: str
    signal_bar_date: date
    entry_bar_date: date
    last_exit_date: date
    entry_price: float
    initial_stop: float
    target_1: float
    shares_initial: int
    initial_risk_per_share: float
    initial_risk_dollars: float

    # Outcomes
    exits: list[PartialExit] = field(default_factory=list)
    pnl_dollars: float = 0.0
    pnl_r: float = 0.0
    bars_held: int = 0
    exit_reasons: list[str] = field(default_factory=list)
    target_1_hit: bool = False
    is_winner: bool = False

    def finalize(self) -> None:
        """Compute pnl from the exits."""
        proceeds = 0.0
        shares_sold = 0
        last_date = self.entry_bar_date
        for ex in self.exits:
            proceeds += ex.exit_price * ex.shares
            shares_sold += ex.shares
            self.exit_reasons.append(ex.reason.value)
            last_date = max(last_date, ex.exit_date)
            if ex.reason == ExitReason.TARGET_1:
                self.target_1_hit = True
        cost_basis = self.entry_price * self.shares_initial
        self.pnl_dollars = proceeds - cost_basis
        if self.initial_risk_dollars > 0:
            self.pnl_r = self.pnl_dollars / self.initial_risk_dollars
        self.is_winner = self.pnl_dollars > 0
        self.last_exit_date = last_date
        self.bars_held = max(1, (self.last_exit_date - self.entry_bar_date).days)

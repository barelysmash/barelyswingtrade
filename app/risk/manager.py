"""
Risk Manager — the gatekeeper between strategy and execution.

Every signal flows through here. Responsibilities:
  1. Size positions based on risk-per-trade dollar budget
  2. Reject signals if daily loss budget exhausted
  3. Reject signals if max open positions reached
  4. Cap notional at a sensible % of equity (anti-concentration)
  5. Round share counts down (never up - we always under-risk, never over)
  6. Stamp the signal with position info

Importantly, this layer DOES NOT decide whether the setup is good.
That's the strategy's job. This layer decides whether we can afford to take it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date

from app.strategy.models import Action, Signal, SignalQuality


@dataclass
class RiskBudget:
    """Snapshot of available risk capacity at moment of signal evaluation."""
    account_equity: float
    risk_per_trade_pct: float = 1.0
    max_daily_loss_pct: float = 2.0
    max_open_positions: int = 3
    max_position_pct: float = 25.0  # no single position > 25% of equity

    # Live state (updated by portfolio)
    realized_pnl_today: float = 0.0
    open_positions_count: int = 0
    today: date = field(default_factory=date.today)

    @property
    def risk_per_trade_dollars(self) -> float:
        return self.account_equity * (self.risk_per_trade_pct / 100.0)

    @property
    def daily_loss_dollars(self) -> float:
        return self.account_equity * (self.max_daily_loss_pct / 100.0)

    @property
    def daily_loss_remaining(self) -> float:
        """How much more we can lose today before lockout."""
        return max(0.0, self.daily_loss_dollars + min(0.0, self.realized_pnl_today))

    @property
    def is_locked_out(self) -> bool:
        return self.realized_pnl_today <= -self.daily_loss_dollars

    @property
    def has_open_position_capacity(self) -> bool:
        return self.open_positions_count < self.max_open_positions


class RiskManager:
    """Stateless decision logic; pass in budget + signal, get sized signal back."""

    @staticmethod
    def size_signal(signal: Signal, budget: RiskBudget) -> Signal:
        # Hard rejects first
        if signal.action != Action.BUY:
            return signal

        if budget.is_locked_out:
            signal.action = Action.DO_NOT_TRADE
            signal.quality = SignalQuality.SKIP
            signal.blockers.append(
                f"daily loss limit hit: ${budget.realized_pnl_today:.2f} <= "
                f"-${budget.daily_loss_dollars:.2f}"
            )
            return signal

        if not budget.has_open_position_capacity:
            signal.action = Action.DO_NOT_TRADE
            signal.quality = SignalQuality.SKIP
            signal.blockers.append(
                f"max open positions reached "
                f"({budget.open_positions_count}/{budget.max_open_positions})"
            )
            return signal

        if signal.risk_per_share is None or signal.risk_per_share <= 0:
            signal.action = Action.DO_NOT_TRADE
            signal.quality = SignalQuality.SKIP
            signal.blockers.append("invalid risk geometry (stop >= entry)")
            return signal

        if signal.entry_zone is None:
            signal.action = Action.DO_NOT_TRADE
            signal.quality = SignalQuality.SKIP
            signal.blockers.append("no entry zone")
            return signal

        # Size by risk first
        risk_dollars = budget.risk_per_trade_dollars
        # Don't risk more than what's left in the daily budget
        risk_dollars = min(risk_dollars, budget.daily_loss_remaining)

        if risk_dollars <= 0:
            signal.action = Action.DO_NOT_TRADE
            signal.quality = SignalQuality.SKIP
            signal.blockers.append("no daily risk budget remaining")
            return signal

        shares_by_risk = math.floor(risk_dollars / signal.risk_per_share)

        # Cap by max position size
        entry_price = signal.entry_zone.midpoint()
        max_notional = budget.account_equity * (budget.max_position_pct / 100.0)
        shares_by_notional = math.floor(max_notional / entry_price) if entry_price > 0 else 0

        shares = min(shares_by_risk, shares_by_notional)

        if shares <= 0:
            signal.action = Action.DO_NOT_TRADE
            signal.quality = SignalQuality.SKIP
            signal.blockers.append(
                f"position size rounds to zero "
                f"(risk_budget=${risk_dollars:.0f}, risk/share=${signal.risk_per_share:.2f})"
            )
            return signal

        signal.position_shares = int(shares)
        signal.position_dollars = float(shares * entry_price)
        signal.position_risk_dollars = float(shares * signal.risk_per_share)

        # Add a rationale line
        signal.rationale.append(
            f"sized {shares} shares = ${signal.position_dollars:,.0f} notional, "
            f"${signal.position_risk_dollars:.0f} at risk "
            f"({signal.position_risk_dollars / budget.account_equity * 100:.2f}% of equity)"
        )
        return signal

"""
Signal Selection — picks which signals to actually trade today.

The strategy may produce more BUY signals than we have position slots for.
This module is responsible for picking the best subset, given:
  - Open position slots remaining (max_open_positions - currently_open)
  - Tier caps (e.g., at most 1 SPEC position open at a time)
  - Per-sector caps (e.g., at most 1 new entry per sector per day)

Ranking rule:
  1. Higher confidence_score wins
  2. Tie-break: higher R-multiple to target wins
  3. Final tie-break: alphabetical (deterministic)

Selection rules are kept here, separate from strategy and risk, because
they're about *portfolio construction*, not signal generation or sizing.
This separation lets us change selection logic (e.g., add correlation-based
rules later) without touching the strategy.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.data.universe import Tier, lookup
from app.strategy.models import Action, Signal


@dataclass
class SelectionConfig:
    max_open_positions: int = 3
    max_spec_positions: int = 1
    max_new_per_sector_per_day: int = 1


@dataclass
class SelectionResult:
    selected: list[Signal]            # signals we'd actually take today
    deferred: list[Signal]            # qualifying but bumped by caps; reason in `notes`
    rejected: list[Signal]            # came in already DO_NOT_TRADE / non-BUY

    def summary(self) -> str:
        return (
            f"selected={len(self.selected)} "
            f"deferred={len(self.deferred)} "
            f"rejected={len(self.rejected)}"
        )


def _rank_key(sig: Signal) -> tuple:
    """Sort key: higher confidence > higher R > alphabetical."""
    return (
        -sig.confidence_score,
        -(sig.r_multiple_to_target or 0.0),
        sig.symbol,
    )


def select_signals(
    signals: list[Signal],
    config: SelectionConfig,
    currently_open_tickers: list[str] | None = None,
) -> SelectionResult:
    """
    Given a list of candidate signals (already risk-sized), select the
    subset to actually take, honoring tier and sector caps.

    `currently_open_tickers` reflects positions already held; we use it
    to count against the tier/sector caps so we don't over-concentrate.
    """
    currently_open_tickers = currently_open_tickers or []

    # Bucket non-BUY signals out first
    candidates: list[Signal] = []
    rejected: list[Signal] = []
    for sig in signals:
        if sig.action == Action.BUY and sig.position_shares and sig.position_shares > 0:
            candidates.append(sig)
        else:
            rejected.append(sig)

    # Count existing positions against caps
    open_spec_count = 0
    open_sector_today: dict[str, int] = {}
    for ticker in currently_open_tickers:
        sym = lookup(ticker)
        if sym is None:
            continue
        if sym.tier == Tier.SPEC:
            open_spec_count += 1
        # Existing positions count toward total slots, not toward
        # "new per sector today" (which only constrains today's new entries)

    open_slots = config.max_open_positions - len(currently_open_tickers)
    spec_slots = config.max_spec_positions - open_spec_count

    # Rank candidates and apply caps in order
    candidates.sort(key=_rank_key)

    selected: list[Signal] = []
    deferred: list[Signal] = []

    for sig in candidates:
        sym = lookup(sig.symbol)
        if sym is None:
            # Symbol not in universe - shouldn't happen but be defensive
            sig.blockers.append("symbol not found in universe")
            deferred.append(sig)
            continue

        # Universe eligibility is independent of risk sizing.
        if not sym.is_tradeable or not sym.enabled:
            sig.blockers.append(
                "symbol disabled for new entries"
            )
            deferred.append(sig)
            continue

        # Capacity check 1: total open slots
        if len(selected) >= open_slots:
            sig.blockers.append(
                f"no open position slots ({open_slots} available, "
                f"better-ranked signals already filled them)"
            )
            deferred.append(sig)
            continue

        # Capacity check 2: SPEC cap
        if sym.tier == Tier.SPEC:
            already_selected_spec = sum(
                1 for s in selected if (lookup(s.symbol) and lookup(s.symbol).tier == Tier.SPEC)
            )
            if already_selected_spec + open_spec_count >= config.max_spec_positions:
                sig.blockers.append(
                    f"SPEC tier cap reached "
                    f"({already_selected_spec + open_spec_count}/{config.max_spec_positions})"
                )
                deferred.append(sig)
                continue

        # Capacity check 3: per-sector-per-day cap
        sector_key = sym.sector.value
        sector_count_today = open_sector_today.get(sector_key, 0)
        if sector_count_today >= config.max_new_per_sector_per_day:
            sig.blockers.append(
                f"sector '{sector_key}' already has "
                f"{sector_count_today} new entry today (cap "
                f"{config.max_new_per_sector_per_day})"
            )
            deferred.append(sig)
            continue

        # All caps pass: select it
        selected.append(sig)
        open_sector_today[sector_key] = sector_count_today + 1

    return SelectionResult(selected=selected, deferred=deferred, rejected=rejected)

"""
Execution seam for the auto-confirm engine.

This is the swap-point between paper and real trading. The auto-confirm
engine decides WHAT to fill; an Executor decides HOW the fill is recorded.

  PaperExecutor   -> records the fill in the paper book via confirm_entry()
  AlpacaExecutor  -> (future, Option B) submits a real bracket order and
                     records the fill when the broker reports it

Flipping the system from paper to real is changing which Executor is passed
to auto_confirm_pendings(). Nothing else in the decision logic changes.
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from datetime import date
from pathlib import Path

log = logging.getLogger("barelyswingtrade.execution")


class Executor(ABC):
    """Abstract fill executor. Implementations record/realize a fill."""

    name: str = "abstract"

    @abstractmethod
    def fill(self, db_path: Path, position_id: int, fill_price: float,
             fill_date: date, *, decision_token=None) -> None:
        """Realize an entry fill for a pending position."""
        ...


class PaperExecutor(Executor):
    """Records the fill in the paper book. No real orders."""

    name = "paper"

    def fill(self, db_path: Path, position_id: int, fill_price: float,
             fill_date: date, *, decision_token=None) -> None:
        # Local import keeps execution.py importable in tests without the DB layer.
        from app.portfolio import confirm_entry
        confirm_entry(
            db_path, position_id,
            fill_price, fill_date,
            decision_token=decision_token,
        )
        log.info("[paper] filled position %d at %.2f on %s",
                 position_id, fill_price, fill_date.isoformat())


# --- Future: real execution (Option B). Stub only — not wired. ---
# class AlpacaExecutor(Executor):
#     name = "alpaca"
#     def fill(self, db_path, position_id, fill_price, fill_date):
#         # 1. submit bracket order via Alpaca TRADING api (extended_hours as needed)
#         # 2. on confirmed fill, call confirm_entry with the REAL fill price
#         # 3. record broker order id in notes
#         raise NotImplementedError("Option B: real execution not yet enabled")

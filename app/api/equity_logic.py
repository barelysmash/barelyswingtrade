"""Equity rollup — the core computation for GET /account.

TRUE live equity = starting_capital
                 + realized PnL   (sum of paper_trades.pnl_dollars)
                 + unrealized PnL  (open/partial positions marked to latest close)

Unrealized for an open/partial position:
    (latest_close - entry_price) * shares_remaining
(longs only; this strategy is long-only.)

Pure function over plain inputs so it's unit-testable without a DB.
"""
from __future__ import annotations
from dataclasses import dataclass


@dataclass
class OpenMark:
    symbol: str
    entry_price: float
    shares_remaining: int
    latest_close: float | None  # None if no bar available


@dataclass
class EquityBreakdown:
    starting_capital: float
    realized_pnl: float
    unrealized_pnl: float
    equity: float
    open_marks: list[dict]
    warnings: list[str]

    @property
    def valuation_complete(self) -> bool:
        return not self.warnings



def compute_equity(starting_capital: float,
                   realized_pnl: float,
                   open_marks: list[OpenMark]) -> EquityBreakdown:
    unreal = 0.0
    marks_out = []
    warnings = []
    for m in open_marks:
        if m.latest_close is None:
            warnings.append(f"{m.symbol}: no latest close; excluded from unrealized")
            marks_out.append({"symbol": m.symbol, "entry": m.entry_price,
                              "shares": m.shares_remaining, "latest_close": None,
                              "unrealized": None})
            continue
        pnl = (m.latest_close - m.entry_price) * m.shares_remaining
        unreal += pnl
        marks_out.append({"symbol": m.symbol, "entry": round(m.entry_price, 2),
                          "shares": m.shares_remaining,
                          "latest_close": round(m.latest_close, 2),
                          "unrealized": round(pnl, 2)})
    equity = starting_capital + realized_pnl + unreal
    return EquityBreakdown(
        starting_capital=round(starting_capital, 2),
        realized_pnl=round(realized_pnl, 2),
        unrealized_pnl=round(unreal, 2),
        equity=round(equity, 2),
        open_marks=marks_out,
        warnings=warnings,
    )


def live_equity(
    db_path, *, connection=None, required_session=None
) -> EquityBreakdown:
    """Calculate equity from one consistent database snapshot."""
    from contextlib import nullcontext
    from datetime import datetime, timezone
    from app.data.database import connect
    from app.data.cache import load_bars
    from app.data.decision_safety import evaluate_position
    from app.data.session_integrity import completed_session
    from app.config import get_settings

    try:
        required = (
            required_session
            if required_session is not None
            else completed_session(datetime.now(timezone.utc))
        )
    except Exception:
        required = None

    marks = []
    integrity_warnings = []

    context = (
        nullcontext(connection)
        if connection is not None
        else connect(db_path)
    )

    with context as conn:
        realized = conn.execute(
            "SELECT COALESCE(SUM(pnl_dollars),0) AS r "
            "FROM paper_trades"
        ).fetchone()["r"]

        positions = conn.execute(
            "SELECT * FROM paper_positions "
            "WHERE status IN ('open','partial')"
        ).fetchall()

        for p in positions:
            symbol = p["symbol"]
            latest = None

            safety = (
                evaluate_position(
                    conn, symbol,
                    p["position_id"], required,
                )
                if required is not None else None
            )

            if safety is not None and safety.allowed:
                df = load_bars(conn, symbol)

                if not df.empty:
                    latest = float(df.iloc[-1]["close"])
            else:
                reason = (
                    ", ".join(safety.reasons)
                    if safety is not None
                    else "calendar unavailable"
                )

                integrity_warnings.append(
                    f"{symbol}: valuation blocked: {reason}"
                )

            marks.append(OpenMark(
                symbol,
                p["entry_price"],
                p["shares_remaining"],
                latest,
            ))

    result = compute_equity(
        float(get_settings().account_equity),
        float(realized),
        marks,
    )

    result.warnings.extend(integrity_warnings)
    return result

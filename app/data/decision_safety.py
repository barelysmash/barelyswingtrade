"""Shared data-integrity policy for automated decisions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from app.data.reconciliation import (
    quality_state,
    position_basis_held,
)

from app.data.refresh_quality import (
    read_refresh_quality,
)
from app.data.history_binding import binding_reasons


@dataclass(frozen=True)
class SafetyDecision:
    allowed: bool
    reasons: tuple[str, ...] = ()


def evaluate_history(
    conn,
    symbol: str,
    required_session: date,
    *,
    require_verified: bool = False,
) -> SafetyDecision:

    reasons = []

    quality = quality_state(conn, symbol)

    if quality == "quarantined":
        reasons.append("history_quarantined")

    elif require_verified and quality != "verified":
        reasons.append("history_not_verified")

    refresh = read_refresh_quality(conn, symbol)

    if refresh.state != "fresh":
        reasons.append(
            f"refresh_{refresh.state}"
        )

    if refresh.state == "fresh":
        reasons.extend(
            binding_reasons(conn, symbol, refresh)
        )

    if refresh.required_session != (
        required_session.isoformat()
    ):
        reasons.append("refresh_session_mismatch")

    row = conn.execute("""
        SELECT MAX(bar_date),
               SUM(
                   CASE WHEN adjusted IS NOT 1
                   THEN 1 ELSE 0 END
               )
        FROM ohlcv
        WHERE symbol=?
    """, (symbol,)).fetchone()

    latest, unadjusted = row

    if latest != required_session.isoformat():
        reasons.append("cache_session_mismatch")

    if unadjusted:
        reasons.append("unadjusted_history")

    return SafetyDecision(
        allowed=not reasons,
        reasons=tuple(reasons),
    )


def evaluate_position(
    conn,
    symbol: str,
    position_id: int,
    required_session: date,
    *,
    require_verified: bool = False,
) -> SafetyDecision:

    history = evaluate_history(
        conn,
        symbol,
        required_session,
        require_verified=require_verified,
    )

    reasons = list(history.reasons)

    if position_basis_held(conn, position_id):
        reasons.append("position_basis_unresolved")

    return SafetyDecision(
        allowed=not reasons,
        reasons=tuple(reasons),
    )


def evaluate_regime(
    conn,
    required_session: date,
    symbols=("SPY", "VIXY"),
    *,
    require_verified: bool = False,
) -> SafetyDecision:

    reasons = []

    for symbol in symbols:
        decision = evaluate_history(
            conn,
            symbol,
            required_session,
            require_verified=require_verified,
        )

        reasons.extend(
            f"{symbol}:{reason}"
            for reason in decision.reasons
        )

    return SafetyDecision(
        allowed=not reasons,
        reasons=tuple(reasons),
    )


class DecisionInvalidated(RuntimeError):
    """The data or position changed after evaluation."""


@dataclass(frozen=True)
class DecisionToken:
    symbol: str
    required_session: date
    history_digest: str
    reconciliation_revision: int
    refresh_attempt: int
    position_id: int | None
    position_state: tuple | None


def capture_decision_token(
    conn,
    symbol,
    required_session,
    position_id=None,
):
    from app.data.reconciliation import history_digest
    from app.data.replacement_evidence import quarantine_revision

    if not conn.in_transaction:
        raise RuntimeError("transaction_required")

    if position_id is None:
        safety = evaluate_history(
            conn, symbol, required_session
        )
        position_state = None
    else:
        safety = evaluate_position(
            conn, symbol, position_id, required_session
        )

        row = conn.execute(
            "SELECT * FROM paper_positions "
            "WHERE position_id=? AND symbol=?",
            (position_id, symbol),
        ).fetchone()

        if row is None:
            raise DecisionInvalidated("position_missing")

        position_state = tuple(row)

    if not safety.allowed:
        raise DecisionInvalidated(
            ", ".join(safety.reasons)
        )

    refresh = read_refresh_quality(conn, symbol)

    return DecisionToken(
        symbol=symbol,
        required_session=required_session,
        history_digest=history_digest(conn, symbol),
        reconciliation_revision=quarantine_revision(
            conn, symbol
        ),
        refresh_attempt=refresh.attempt_id,
        position_id=position_id,
        position_state=position_state,
    )


def require_decision_token(conn, token):
    current = capture_decision_token(
        conn,
        token.symbol,
        token.required_session,
        token.position_id,
    )

    if current != token:
        raise DecisionInvalidated(
            f"{token.symbol}: decision inputs changed"
        )

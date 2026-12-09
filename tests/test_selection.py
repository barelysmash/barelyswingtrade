"""Tests for signal selection - ranking, tier caps, sector caps."""
from datetime import date, datetime, timezone

from app.strategy.models import Action, EntryZone, Signal, SignalQuality
from app.strategy.selection import SelectionConfig, select_signals


def _buy_signal(
    symbol: str,
    confidence: float = 80.0,
    r_mult: float = 2.0,
    shares: int = 50,
) -> Signal:
    """Helper to build a sized BUY signal."""
    return Signal(
        symbol=symbol,
        generated_at=datetime.now(timezone.utc),
        bar_date=date.today(),
        action=Action.BUY,
        quality=SignalQuality.A,
        entry_zone=EntryZone(low=100.0, high=101.0),
        stop_loss=97.0,
        target_1=106.0,
        risk_per_share=3.0,
        r_multiple_to_target=r_mult,
        position_shares=shares,
        position_dollars=shares * 100.0,
        position_risk_dollars=shares * 3.0,
        confidence_score=confidence,
    )


def test_picks_top_3_by_confidence():
    """With 5 BUY signals and 3 slots, the top 3 by confidence win."""
    sigs = [
        _buy_signal("NVDA", confidence=95),  # CORE / ai_semis
        _buy_signal("LLY", confidence=92),   # CORE / healthcare
        _buy_signal("XOM", confidence=88),   # CORE / energy
        _buy_signal("JPM", confidence=70),   # CORE / financials
        _buy_signal("BAC", confidence=60),   # CORE / financials
    ]
    result = select_signals(sigs, SelectionConfig())
    selected_syms = [s.symbol for s in result.selected]
    assert selected_syms == ["NVDA", "LLY", "XOM"]
    assert len(result.deferred) == 2


def test_spec_tier_cap_enforced():
    """Even if 2 SPEC signals are top-ranked, only 1 can be selected."""
    sigs = [
        _buy_signal("IONQ", confidence=99),  # SPEC / quantum
        _buy_signal("QBTS", confidence=98),  # SPEC / quantum
        _buy_signal("NVDA", confidence=90),  # CORE
    ]
    result = select_signals(sigs, SelectionConfig())
    selected_syms = [s.symbol for s in result.selected]
    # IONQ wins (higher confidence), QBTS deferred by SPEC cap.
    # QBTS is also same sector as IONQ so it would defer by sector cap too,
    # but the SPEC check fires first.
    assert "IONQ" in selected_syms
    assert "QBTS" not in selected_syms
    assert "NVDA" in selected_syms


def test_per_sector_cap_enforced():
    """Two CORE/ai_semis signals: only one can be selected today."""
    sigs = [
        _buy_signal("NVDA", confidence=99),  # ai_semis
        _buy_signal("AMD", confidence=95),   # ai_semis - same sector
        _buy_signal("XOM", confidence=80),   # energy
    ]
    result = select_signals(sigs, SelectionConfig())
    selected_syms = [s.symbol for s in result.selected]
    assert "NVDA" in selected_syms
    assert "AMD" not in selected_syms  # deferred - same sector as NVDA
    assert "XOM" in selected_syms


def test_existing_positions_consume_open_slots():
    """If we already hold 3 positions, no new signals get selected."""
    sigs = [_buy_signal("NVDA", confidence=99)]
    result = select_signals(
        sigs,
        SelectionConfig(max_open_positions=3),
        currently_open_tickers=["AAPL", "MSFT", "GOOGL"],
    )
    assert result.selected == []
    assert len(result.deferred) == 1
    assert any("no open position slots" in b for b in result.deferred[0].blockers)


def test_existing_spec_position_blocks_new_spec():
    """If we already hold IONQ, a new QBTS signal must defer (SPEC cap)."""
    sigs = [_buy_signal("QBTS", confidence=99)]
    result = select_signals(
        sigs,
        SelectionConfig(max_open_positions=3, max_spec_positions=1),
        currently_open_tickers=["IONQ"],
    )
    assert result.selected == []
    assert len(result.deferred) == 1
    assert any("SPEC tier cap" in b for b in result.deferred[0].blockers)


def test_non_buy_signals_rejected():
    """DO_NOT_TRADE / PENDING_HISTORY signals never get selected."""
    skip_sig = Signal(
        symbol="DRAM",
        generated_at=datetime.now(timezone.utc),
        bar_date=date.today(),
        action=Action.PENDING_HISTORY,
        quality=SignalQuality.SKIP,
    )
    buy_sig = _buy_signal("NVDA")
    result = select_signals([skip_sig, buy_sig], SelectionConfig())
    assert result.selected == [buy_sig]
    assert result.rejected == [skip_sig]


def test_tiebreak_by_r_multiple():
    """Equal confidence -> higher R wins."""
    sigs = [
        _buy_signal("AAPL", confidence=80, r_mult=2.0),
        _buy_signal("NVDA", confidence=80, r_mult=3.0),
        # Same sector signals - only one will be selected anyway
    ]
    # Force them into different sectors by using different tickers entirely
    sigs = [
        _buy_signal("LLY", confidence=80, r_mult=2.0),   # healthcare
        _buy_signal("XOM", confidence=80, r_mult=3.0),   # energy
    ]
    result = select_signals(sigs, SelectionConfig())
    # Both qualify (different sectors) but XOM is first in rank order
    # due to tiebreak. Both still get selected if slots allow.
    assert result.selected[0].symbol == "XOM"
    assert result.selected[1].symbol == "LLY"


def test_deferred_signals_have_blockers_explaining_why():
    """Every deferred signal should have at least one blocker explaining why."""
    sigs = [
        _buy_signal("NVDA", confidence=99),
        _buy_signal("AMD", confidence=98),   # same sector as NVDA
    ]
    result = select_signals(sigs, SelectionConfig())
    for sig in result.deferred:
        assert len(sig.blockers) > 0, f"deferred {sig.symbol} has no blockers"

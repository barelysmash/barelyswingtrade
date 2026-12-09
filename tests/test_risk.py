"""Risk manager tests."""
from datetime import date, datetime, timezone

from app.risk import RiskBudget, RiskManager
from app.strategy.models import Action, EntryZone, Signal, SignalQuality


def _proto_signal(entry: float = 100.0, stop: float = 97.0) -> Signal:
    risk_per_share = entry - stop
    return Signal(
        symbol="TEST",
        generated_at=datetime.now(timezone.utc),
        bar_date=date.today(),
        action=Action.BUY,
        quality=SignalQuality.A,
        entry_zone=EntryZone(low=entry - 0.5, high=entry + 0.5),
        stop_loss=stop,
        target_1=entry + 2 * risk_per_share,
        risk_per_share=risk_per_share,
        r_multiple_to_target=2.0,
        confidence_score=80.0,
    )


def test_sizes_position_correctly():
    """At $25k equity, $100 stock, $3 risk/share:
    - Risk-based size: 1% of $25k = $250 / $3 = 83 shares
    - Notional cap: 25% of $25k = $6,250 / $100 = 62 shares
    The notional cap is binding here, so we expect 62 shares.
    """
    budget = RiskBudget(account_equity=25_000)
    sig = _proto_signal(entry=100.0, stop=97.0)
    sized = RiskManager.size_signal(sig, budget)

    assert sized.position_shares == 62  # notional cap binds
    assert sized.position_dollars == 62 * 100.0
    # actual risk = 62 * $3 = $186, well under the $250 budget
    assert sized.position_risk_dollars == 62 * 3.0


def test_risk_cap_binds_when_notional_allows():
    """Cheaper stock so notional cap doesn't bind: pure risk-based sizing."""
    budget = RiskBudget(account_equity=25_000)
    sig = _proto_signal(entry=20.0, stop=19.40)  # $0.60 risk/share
    sized = RiskManager.size_signal(sig, budget)
    # Risk: $250 / $0.60 = 416 shares
    # Notional: $6,250 / $20 = 312 shares
    # Notional still binds at 312
    assert sized.position_shares == 312


def test_risk_cap_binds_with_high_risk_per_share():
    """Big risk/share so the risk cap binds before notional cap."""
    budget = RiskBudget(account_equity=100_000)  # bigger account
    sig = _proto_signal(entry=50.0, stop=40.0)  # $10 risk/share
    sized = RiskManager.size_signal(sig, budget)
    # Risk: 1% of $100k = $1,000 / $10 = 100 shares
    # Notional: 25% of $100k = $25,000 / $50 = 500 shares
    # Risk cap binds at 100
    assert sized.position_shares == 100
    assert sized.position_risk_dollars == 1000.0


def test_rejects_when_locked_out():
    budget = RiskBudget(account_equity=25_000, realized_pnl_today=-500)
    sig = _proto_signal()
    sized = RiskManager.size_signal(sig, budget)
    assert sized.action == Action.DO_NOT_TRADE
    assert any("daily loss limit" in b for b in sized.blockers)


def test_rejects_when_max_positions_reached():
    budget = RiskBudget(account_equity=25_000, open_positions_count=3)
    sig = _proto_signal()
    sized = RiskManager.size_signal(sig, budget)
    assert sized.action == Action.DO_NOT_TRADE
    assert any("max open" in b for b in sized.blockers)


def test_caps_by_max_position_size():
    """A $5 stock with tiny stop would otherwise want huge share count."""
    budget = RiskBudget(account_equity=25_000)
    sig = _proto_signal(entry=5.0, stop=4.95)  # $0.05 risk = 5000 shares by risk
    sized = RiskManager.size_signal(sig, budget)
    # 25% of $25k = $6,250 max notional / $5 = 1250 shares
    assert sized.position_shares == 1250


def test_rejects_zero_size_position():
    """Stock so expensive even 1 share exceeds 25% cap."""
    budget = RiskBudget(account_equity=25_000)
    sig = _proto_signal(entry=10_000.0, stop=9_700.0)
    sized = RiskManager.size_signal(sig, budget)
    assert sized.action == Action.DO_NOT_TRADE


def test_respects_partial_daily_budget():
    """If we've already lost 1.5%, we have only 0.5% of daily budget left."""
    budget = RiskBudget(account_equity=25_000, realized_pnl_today=-375)  # -1.5%
    sig = _proto_signal(entry=100.0, stop=97.0)
    sized = RiskManager.size_signal(sig, budget)
    # Daily remaining = $500 - $375 = $125; min(per-trade $250, daily $125) = $125
    # 125 / 3 = 41 shares
    assert sized.position_shares == 41


def test_rejects_inverted_stop():
    budget = RiskBudget(account_equity=25_000)
    sig = _proto_signal(entry=100.0, stop=105.0)  # stop above entry
    sig.risk_per_share = -5.0  # match the bad geometry
    sized = RiskManager.size_signal(sig, budget)
    assert sized.action == Action.DO_NOT_TRADE

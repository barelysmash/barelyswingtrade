"""End-to-end pipeline test: regime -> strategy -> risk -> sized signal."""
from app.risk import RiskBudget, RiskManager
from app.strategy.regime import detect_regime
from app.strategy.trend_pullback import evaluate_symbol
from tests.fixtures import make_uptrend_with_pullback


def test_end_to_end_produces_actionable_signal():
    # 1. Build a "market" (SPY) and a candidate symbol with a textbook setup
    spy_df = make_uptrend_with_pullback(bars=250, seed=1)
    candidate_df = make_uptrend_with_pullback(bars=250, seed=42)

    # 2. Detect regime (trending market, normal vol)
    regime = detect_regime(spy_df)
    assert regime.is_tradeable

    # 3. Strategy proposes a signal
    sig = evaluate_symbol("CANDIDATE", candidate_df, regime)
    assert sig.action.value == "BUY"

    # 4. Risk manager sizes it
    budget = RiskBudget(account_equity=25_000)
    sized = RiskManager.size_signal(sig, budget)

    # 5. Verify the actionable signal
    assert sized.is_actionable()
    assert sized.position_shares > 0
    assert sized.position_risk_dollars <= budget.risk_per_trade_dollars
    assert sized.position_dollars <= budget.account_equity * 0.25

    # Print the summary - useful for visual inspection during development
    print()
    print("=" * 70)
    print("REGIME:", "tradeable" if regime.is_tradeable else "blocked")
    print(f"  SPY ADX: {regime.spy_adx:.1f}  VIX: {regime.vix}")
    print(f"  notes: {regime.notes}")
    print("=" * 70)
    print(sized.to_summary())
    print("Rationale:")
    for line in sized.rationale:
        print(f"  - {line}")
    print("=" * 70)

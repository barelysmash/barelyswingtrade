"""Strategy logic tests against synthetic fixtures."""
import pandas as pd

from app.strategy.models import Action, RegimeState, SignalQuality
from app.strategy.regime import detect_regime
from app.strategy.trend_pullback import evaluate_symbol
from tests.fixtures import make_choppy, make_downtrend, make_uptrend_with_pullback


def _good_regime() -> RegimeState:
    return RegimeState(
        as_of=pd.Timestamp.today().date(),
        spy_adx=25.0,
        vix=18.0,
        spy_above_200ema=True,
        is_tradeable=True,
        notes=[],
    )


def _bad_regime() -> RegimeState:
    return RegimeState(
        as_of=pd.Timestamp.today().date(),
        spy_adx=15.0,
        vix=30.0,
        spy_above_200ema=False,
        is_tradeable=False,
        notes=["chop"],
    )


def test_strategy_fires_on_textbook_setup():
    df = make_uptrend_with_pullback()
    sig = evaluate_symbol("TEST", df, _good_regime())
    assert sig.action == Action.BUY, f"expected BUY, got {sig.action} blockers={sig.blockers}"
    assert sig.entry_zone is not None
    assert sig.stop_loss is not None
    assert sig.target_1 is not None
    assert sig.stop_loss < sig.entry_zone.low
    assert sig.target_1 > sig.entry_zone.high
    # The strategy targets 2R from the trigger close, which is the
    # reference price stored in risk_per_share. Verify that math.
    assert sig.risk_per_share is not None
    assert sig.r_multiple_to_target == 2.0
    # Stop should be ~1.5 ATR below the trigger close
    snapshot_close = sig.indicators_snapshot["close"]
    snapshot_atr = sig.indicators_snapshot["atr"]
    expected_stop = snapshot_close - 1.5 * snapshot_atr
    assert abs(sig.stop_loss - expected_stop) < 0.01
    # Target should be exactly 2R above trigger close
    expected_target = snapshot_close + 2.0 * (snapshot_close - sig.stop_loss)
    assert abs(sig.target_1 - expected_target) < 0.01


def test_strategy_skips_in_downtrend():
    df = make_downtrend()
    sig = evaluate_symbol("TEST", df, _good_regime())
    assert sig.action == Action.DO_NOT_TRADE
    assert any("trend filter" in b for b in sig.blockers)


def test_strategy_skips_in_chop():
    df = make_choppy()
    sig = evaluate_symbol("TEST", df, _good_regime())
    assert sig.action == Action.DO_NOT_TRADE


def test_strategy_skips_when_regime_bad():
    df = make_uptrend_with_pullback()
    sig = evaluate_symbol("TEST", df, _bad_regime())
    assert sig.action == Action.DO_NOT_TRADE
    assert any("regime" in b for b in sig.blockers)


def test_strategy_skips_with_insufficient_history():
    df = make_uptrend_with_pullback(bars=50)  # less than 200 EMA needs
    sig = evaluate_symbol("TEST", df, _good_regime())
    assert sig.action == Action.PENDING_HISTORY
    assert any("history" in b.lower() for b in sig.blockers)


def test_regime_detector_uptrend():
    spy = make_uptrend_with_pullback(bars=300)
    regime = detect_regime(spy)
    assert regime.spy_above_200ema
    assert regime.is_tradeable


def test_regime_detector_downtrend():
    spy = make_downtrend(bars=300)
    regime = detect_regime(spy)
    assert not regime.spy_above_200ema
    assert not regime.is_tradeable


def test_regime_blocked_by_vixy_spike():
    """When VIXY is more than 10% above its 50 EMA, the vol gate blocks trading."""
    import numpy as np
    import pandas as pd
    spy = make_uptrend_with_pullback(bars=300)

    # Build a VIXY series that's flat then spikes hard at the end.
    # 50 EMA on a flat series at 100 -> EMA stays ~100.
    # Final close at 130 = +30% above EMA, well above the 10% spike threshold.
    n = 100
    flat = [100.0] * (n - 5)
    spike = [100.0, 110.0, 120.0, 125.0, 130.0]
    closes = flat + spike
    vixy = pd.DataFrame({
        "open":   closes,
        "high":   [c * 1.01 for c in closes],
        "low":    [c * 0.99 for c in closes],
        "close":  closes,
        "volume": [1_000_000] * n,
    }, index=pd.date_range("2024-01-01", periods=n, freq="B"))

    regime = detect_regime(spy, vixy_df=vixy)
    assert not regime.is_tradeable


def test_regime_passes_when_vixy_calm():
    """VIXY trending below its 50 EMA (normal calm state) is tradeable."""
    import pandas as pd
    spy = make_uptrend_with_pullback(bars=300)

    # VIXY drifting down (contango decay simulation): 50 EMA stays ~14,
    # current value at ~12 is below the EMA, well within the calm range.
    n = 100
    closes = [15.0 - (i * 0.03) for i in range(n)]  # 15 -> 12
    vixy = pd.DataFrame({
        "open":   closes,
        "high":   [c * 1.01 for c in closes],
        "low":    [c * 0.99 for c in closes],
        "close":  closes,
        "volume": [1_000_000] * n,
    }, index=pd.date_range("2024-01-01", periods=n, freq="B"))

    regime = detect_regime(spy, vixy_df=vixy)
    assert regime.is_tradeable

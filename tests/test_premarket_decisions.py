"""Tests for premarket decision logic (GO/NO-GO).

These cover the specific bug found in v0.8.0 live testing: a pending
position whose premarket falls through its stop, or far enough below
the entry zone that R:R is destroyed, should be NO-GO, not GO.
"""
from datetime import datetime, timezone

import pytest

from app.data.alpaca_quotes import Quote
from app.portfolio.position_manager import PaperPosition
from app.scan.premarket import _decide_pending, _early_warning


def make_position(entry_price=100.0, stop=95.0, target=110.0, symbol="X"):
    """Build a PaperPosition with the given key prices."""
    return PaperPosition(
        position_id=1,
        signal_id=None,
        symbol=symbol,
        opened_at="2024-01-01T00:00:00",
        opened_at_bar="2024-01-01",
        entry_price=entry_price,  # = zone_high in pending state
        entry_zone_low=0.0,
        shares=10,
        stop_loss=stop,
        target_1=target,
        initial_risk=entry_price - stop,
        status="pending",
        shares_remaining=10,
        current_stop=stop,
        high_water_price=entry_price,
        target_1_hit=False,
    )


def make_quote(price, is_stale=False):
    return Quote(
        symbol="X",
        price=price,
        source="alpaca_iex",
        timestamp=datetime.now(timezone.utc),
        previous_close=100.0,
        day_change_pct=0.0,
        is_stale=is_stale,
        notes=[],
    )


# ---------- _decide_pending: the late-mode decision ----------

def test_decide_no_quote_returns_go_using_yesterday():
    pos = make_position()
    result = _decide_pending(pos, None)
    assert "GO" in result
    assert "no fresh data" in result.lower()


def test_decide_gap_up_past_zone_is_nogo():
    """Premarket > 2% above zone top should be NO-GO."""
    pos = make_position(entry_price=100.0, stop=95.0, target=110.0)
    q = make_quote(105.0)  # 5% above zone, well past 2% threshold
    result = _decide_pending(pos, q)
    assert "NO-GO" in result
    assert "above zone" in result


def test_decide_premarket_below_stop_is_nogo():
    """Premarket at or below the stop = already a loser before entry. NO-GO."""
    pos = make_position(entry_price=100.0, stop=95.0, target=110.0)
    q = make_quote(94.0)  # below stop
    result = _decide_pending(pos, q)
    assert "NO-GO" in result
    assert "stop" in result.lower()


def test_decide_premarket_exactly_at_stop_is_nogo():
    """Boundary case: price = stop. Still NO-GO (no risk left)."""
    pos = make_position(entry_price=100.0, stop=95.0, target=110.0)
    q = make_quote(95.0)
    result = _decide_pending(pos, q)
    assert "NO-GO" in result


def test_decide_premarket_destroys_rr_is_nogo():
    """Premarket above stop but R:R falls below 1.5 -> NO-GO.

    Position: entry zone top 100, stop 95, target 110.
    Original R:R = (110 - 100) / (100 - 95) = 10/5 = 2.0
    If premarket at 96: R:R = (110 - 96) / (96 - 95) = 14/1 = 14 - actually
    HIGHER. Bad case is when target is close. Let me reconfigure.
    """
    # Target only $4 above entry. At premarket $96, new R:R = (100-96)/(96-95) = 4
    # That's still high. I need premarket far below entry but close to target.
    # Easier: tight target. Entry 100, stop 95, target 102.
    # At entry: R:R = 2/5 = 0.4. Won't happen in real signal flow (we require >=2.0).
    # OK realistic test: Entry 116, stop 100, target 142. (CRWV's actual numbers)
    # Premarket $107: new_risk = 7, new_reward = 35, R:R = 5.0 - actually still good.
    # The R:R failure mode is when premarket falls toward stop.
    # Premarket $102: new_risk = 2, new_reward = 40, R:R = 20. Even better.
    # So in trend-pullback with wide targets, R:R doesn't get destroyed by gap-down -
    # it only gets destroyed if you also reduce the target (which we don't).
    # The R:R check primarily catches positions VERY close to stop.
    # Test that: premarket just above stop, close to 1.5 R:R boundary.
    # entry 100, stop 95, target 100.5. R:R original = 0.5/5 = 0.1 (unrealistic).
    # Skip - the stop check above catches this case. Use a different test:
    # premarket exactly $1 above stop on a position where target is $1.5 above.
    pos = make_position(entry_price=100.0, stop=95.0, target=96.0)
    # Original R:R = 1/5 = 0.2 (unrealistic but tests the math)
    q = make_quote(95.5)  # $0.50 above stop, $0.50 from target = R:R 1.0
    result = _decide_pending(pos, q)
    assert "NO-GO" in result


def test_decide_gap_down_with_good_rr_is_go():
    """A real gap-down that improves R:R should be GO."""
    # Wide target like our CRWV signal. Premarket below zone but stop intact.
    pos = make_position(entry_price=116.0, stop=100.0, target=142.0)
    q = make_quote(107.0)  # 7% below zone, $7 above stop, $35 from target
    # new_risk = 7, new_reward = 35, R:R = 5.0 - excellent
    result = _decide_pending(pos, q)
    assert "GO" in result
    assert "NO-GO" not in result


def test_decide_tracking_near_zone_is_go():
    """Premarket within 3% of zone top, normal GO."""
    pos = make_position(entry_price=100.0, stop=95.0, target=110.0)
    q = make_quote(101.0)  # 1% above zone, within 2% threshold
    result = _decide_pending(pos, q)
    assert "GO" in result
    assert "NO-GO" not in result


# ---------- _early_warning: the early-mode heads-up ----------

def test_early_warning_through_stop_flags_likely_nogo():
    pos = make_position(entry_price=100.0, stop=95.0, target=110.0)
    q = make_quote(93.0)  # below stop
    result = _early_warning(pos, q)
    assert "STOP" in result.upper() or "NO-GO" in result


def test_early_warning_normal_tracking():
    pos = make_position(entry_price=100.0, stop=95.0, target=110.0)
    q = make_quote(99.5)
    result = _early_warning(pos, q)
    assert "tracking" in result.lower() or "near zone" in result.lower()


def test_early_warning_no_quote():
    pos = make_position()
    result = _early_warning(pos, None)
    assert "no data" in result.lower()


def test_early_warning_stale_quote():
    pos = make_position()
    q = make_quote(100.0, is_stale=True)
    result = _early_warning(pos, q)
    assert "stale" in result.lower()

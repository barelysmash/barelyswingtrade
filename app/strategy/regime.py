"""
Market regime detection.

Trend-pullback strategies make money in trending markets and lose money
in chop or volatility spikes. We gate ALL signals on a market-wide check
so we don't take otherwise-clean setups during regime shifts.

Three gates:
  1. SPY > 200 EMA  - up-trending broad market
  2. SPY ADX >= 20  - sufficient trend strength
  3. VIXY trend     - volatility complex not spiking

The VIXY gate replaced an earlier yfinance-^VIX implementation. The VM
hosting BarelySwingTrade is durably rate-limited by Yahoo (cloud-provider
IPs get aggressive anti-bot treatment), so yfinance is unreliable here.
VIXY is the ProShares VIX short-term futures ETF; it tracks VIX direction
and is tradeable through Alpaca's IEX feed, the same path we use for
everything else. Reliable, no external dependency.

Inputs:
  - SPY daily bars (for ADX and 200 EMA)
  - VIXY daily bars (for vol gate); optional. If None, the gate is skipped
    (NOT a failure - we just continue with 2 of 3 gates).

Output:
  RegimeState with is_tradeable flag and notes.

Notes on VIXY behavior:
  VIXY suffers contango decay - its futures roll typically loses value when
  vol is flat, meaning VIXY drifts down over time. This means VIXY is often
  BELOW its 50 EMA in calm regimes, which is the "tradeable" side of our
  gate. Spikes (vol expanding) show up as VIXY rallying above its 50 EMA.
  We use a 10% buffer above the EMA so we don't trip on small bumps.
"""
from __future__ import annotations

import pandas as pd

from app.indicators import adx, ema
from app.strategy.models import RegimeState

REGIME_PARAMS = {
    "spy_adx_min": 20,
    "spy_ema_length": 200,
    "vixy_ema_length": 50,
    "vixy_spike_pct_above_ema": 10.0,  # VIXY > 50 EMA * 1.10 = spike, no trade
}


def detect_regime(
    spy_df: pd.DataFrame,
    vixy_df: pd.DataFrame | None = None,
    adx_min_override: float | None = None,
) -> RegimeState:
    """
    Determine if the current market regime is tradeable for trend-pullback.

    Args:
      spy_df: SPY daily bars, DatetimeIndex sorted ascending, OHLCV columns.
              Must have at least 200 bars.
      vixy_df: VIXY daily bars. Optional - if None, the VIXY gate is skipped
              (not a failure, just continues with the other two gates).
              Must have at least 50 bars to compute the 50 EMA.
      adx_min_override: if provided, replaces REGIME_PARAMS['spy_adx_min'].
              Used by backtest tuning to test stricter regime gates.
    """
    notes: list[str] = []

    if len(spy_df) < REGIME_PARAMS["spy_ema_length"]:
        return RegimeState(
            as_of=spy_df.index[-1].date() if len(spy_df) else pd.Timestamp.today().date(),
            spy_adx=0.0,
            vix=None,
            spy_above_200ema=False,
            is_tradeable=False,
            notes=["insufficient SPY history"],
        )

    adx_threshold = adx_min_override if adx_min_override is not None else REGIME_PARAMS["spy_adx_min"]

    spy_ema200 = ema(spy_df["close"], REGIME_PARAMS["spy_ema_length"])
    spy_adx = adx(spy_df, 14)

    last_close = float(spy_df["close"].iloc[-1])
    last_ema = float(spy_ema200.iloc[-1])
    last_adx = float(spy_adx.iloc[-1])

    above_200 = last_close > last_ema
    if not above_200:
        notes.append(f"SPY {last_close:.2f} below 200 EMA {last_ema:.2f}")

    adx_ok = last_adx >= adx_threshold
    if not adx_ok:
        notes.append(f"SPY ADX {last_adx:.1f} < {adx_threshold} (chop)")

    # VIXY gate: tradeable unless VIXY has spiked (>10% above its 50 EMA)
    vix_ok = True
    vixy_value = None
    if vixy_df is not None and len(vixy_df) >= REGIME_PARAMS["vixy_ema_length"]:
        vixy_ema = ema(vixy_df["close"], REGIME_PARAMS["vixy_ema_length"])
        vixy_close = float(vixy_df["close"].iloc[-1])
        vixy_ema_now = float(vixy_ema.iloc[-1])
        vixy_value = vixy_close
        pct_above = (vixy_close - vixy_ema_now) / vixy_ema_now * 100 if vixy_ema_now > 0 else 0
        spike_threshold_pct = REGIME_PARAMS["vixy_spike_pct_above_ema"]
        if pct_above > spike_threshold_pct:
            vix_ok = False
            notes.append(
                f"VIXY {vixy_close:.2f} is {pct_above:+.1f}% above 50 EMA "
                f"{vixy_ema_now:.2f} (>{spike_threshold_pct}% = vol spike)"
            )
        else:
            notes.append(
                f"VIXY {vixy_close:.2f} vs 50 EMA {vixy_ema_now:.2f} ({pct_above:+.1f}%)"
            )
    elif vixy_df is None:
        notes.append("VIXY unavailable - skipping vol gate")
    else:
        notes.append(f"VIXY history short ({len(vixy_df)} bars) - skipping vol gate")

    is_tradeable = above_200 and adx_ok and vix_ok

    return RegimeState(
        as_of=spy_df.index[-1].date(),
        spy_adx=last_adx,
        vix=vixy_value,
        spy_above_200ema=above_200,
        is_tradeable=is_tradeable,
        notes=notes,
    )

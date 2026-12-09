"""Test fixtures: synthetic price series for deterministic strategy tests."""
from __future__ import annotations

import numpy as np
import pandas as pd


def make_uptrend_with_pullback(
    bars: int = 250,
    start_price: float = 100.0,
    seed: int = 42,
) -> pd.DataFrame:
    """
    Generate a synthetic price series:
      - 240 bars of strong uptrend (~0.4%/day with noise) to lift price well above 50/200 EMAs
      - 9 bars of shallow pullback (-0.3%/day) - touches 20 EMA but stays above 50 EMA
      - 1 final breakout bar (+1.8%, high volume) closing above prior high

    This is the textbook setup our strategy should fire on.
    """
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2023-01-01", periods=bars, freq="B")
    close = np.zeros(bars)
    close[0] = start_price

    pullback_start = bars - 10
    trigger_bar = bars - 1

    for i in range(1, bars):
        if i < pullback_start:
            ret = 0.004 + rng.normal(0, 0.006)  # strong uptrend, low noise
        elif i < trigger_bar:
            ret = -0.003 + rng.normal(0, 0.002)  # shallow pullback
        else:
            ret = 0.018  # the trigger bar
        close[i] = close[i - 1] * (1 + ret)

    high = close * (1 + rng.uniform(0.002, 0.008, bars))
    low = close * (1 - rng.uniform(0.002, 0.008, bars))
    open_ = close * (1 + rng.normal(0, 0.003, bars))

    # Make sure high/low contain close and open
    high = np.maximum(high, np.maximum(close, open_))
    low = np.minimum(low, np.minimum(close, open_))

    volume = rng.integers(800_000, 1_200_000, bars).astype(float)
    volume[trigger_bar] = 2_500_000  # high-volume trigger

    df = pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=dates,
    )
    return df


def make_downtrend(bars: int = 250, start_price: float = 100.0, seed: int = 42) -> pd.DataFrame:
    """Steady downtrend - strategy should reject (trend filter fails)."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2023-01-01", periods=bars, freq="B")
    close = np.zeros(bars)
    close[0] = start_price
    for i in range(1, bars):
        close[i] = close[i - 1] * (1 + rng.normal(-0.001, 0.01))

    high = close * (1 + rng.uniform(0.002, 0.008, bars))
    low = close * (1 - rng.uniform(0.002, 0.008, bars))
    open_ = close * (1 + rng.normal(0, 0.003, bars))
    high = np.maximum(high, np.maximum(close, open_))
    low = np.minimum(low, np.minimum(close, open_))
    volume = rng.integers(800_000, 1_200_000, bars).astype(float)

    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )


def make_choppy(bars: int = 250, start_price: float = 100.0, seed: int = 42) -> pd.DataFrame:
    """Sideways chop - low ADX, strategy should reject."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2023-01-01", periods=bars, freq="B")
    close = start_price + np.cumsum(rng.normal(0, 0.5, bars))
    close = np.maximum(close, 1.0)  # no negative prices

    high = close + rng.uniform(0.1, 0.5, bars)
    low = close - rng.uniform(0.1, 0.5, bars)
    open_ = close + rng.normal(0, 0.2, bars)
    high = np.maximum(high, np.maximum(close, open_))
    low = np.minimum(low, np.minimum(close, open_))
    volume = rng.integers(800_000, 1_200_000, bars).astype(float)

    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=dates,
    )

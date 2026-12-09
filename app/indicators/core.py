"""
Technical indicators as pure functions over pandas DataFrames/Series.

All indicators expect a DataFrame with columns: open, high, low, close, volume.
All return a Series aligned to the input index.

These match standard TA-Lib conventions (Wilder smoothing for ATR/RSI/ADX).
We hand-roll them to avoid the TA-Lib C dependency for portability.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, length: int) -> pd.Series:
    """Exponential moving average."""
    return series.ewm(span=length, adjust=False).mean()


def sma(series: pd.Series, length: int) -> pd.Series:
    """Simple moving average."""
    return series.rolling(window=length, min_periods=length).mean()


def true_range(df: pd.DataFrame) -> pd.Series:
    """True Range: max of (H-L, |H-prev_close|, |L-prev_close|)."""
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr


def atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    """Average True Range using Wilder's smoothing (RMA)."""
    tr = true_range(df)
    # Wilder's RMA = EMA with alpha = 1/length
    return tr.ewm(alpha=1 / length, adjust=False).mean()


def rsi(series: pd.Series, length: int = 14) -> pd.Series:
    """Relative Strength Index (Wilder).

    Edge cases:
      - No losses, only gains -> RSI = 100
      - No gains, only losses -> RSI = 0
      - No movement at all    -> RSI = 50 (neutral)
      - First `length` bars   -> RSI = 50 (warmup)
    """
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1 / length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / length, adjust=False).mean()

    # Build RSI piecewise to handle 0/0 explicitly
    out = pd.Series(np.nan, index=series.index)
    both_zero = (avg_gain == 0) & (avg_loss == 0)
    only_gains = (avg_gain > 0) & (avg_loss == 0)
    only_losses = (avg_gain == 0) & (avg_loss > 0)
    normal = (avg_gain > 0) & (avg_loss > 0)

    out[both_zero] = 50.0
    out[only_gains] = 100.0
    out[only_losses] = 0.0
    rs = avg_gain[normal] / avg_loss[normal]
    out[normal] = 100 - (100 / (1 + rs))
    return out.fillna(50)


def adx(df: pd.DataFrame, length: int = 14) -> pd.Series:
    """
    Average Directional Index (Wilder).

    Returns the ADX line only (not +DI / -DI). ADX measures trend strength
    regardless of direction. Convention:
      ADX <  20  -> weak / no trend (chop)
      ADX 20-40  -> developing trend
      ADX >  40  -> strong trend
    """
    high, low, close = df["high"], df["low"], df["close"]
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
        index=df.index,
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
        index=df.index,
    )

    tr = true_range(df)
    atr_val = tr.ewm(alpha=1 / length, adjust=False).mean()

    plus_di = 100 * plus_dm.ewm(alpha=1 / length, adjust=False).mean() / atr_val
    minus_di = 100 * minus_dm.ewm(alpha=1 / length, adjust=False).mean() / atr_val

    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx_val = dx.ewm(alpha=1 / length, adjust=False).mean()
    return adx_val.fillna(0)


def chandelier_stop(
    df: pd.DataFrame,
    length: int = 22,
    atr_mult: float = 3.0,
) -> pd.Series:
    """
    Chandelier exit for long positions:
      stop = highest_high(length) - atr_mult * ATR(length)

    Used to trail the runner portion of a winning position.
    """
    highest = df["high"].rolling(window=length, min_periods=length).max()
    return highest - atr_mult * atr(df, length)


def volume_avg(df: pd.DataFrame, length: int = 20) -> pd.Series:
    """Rolling average volume."""
    return df["volume"].rolling(window=length, min_periods=length).mean()

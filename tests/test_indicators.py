"""Verify indicator math against known values."""
import numpy as np
import pandas as pd

from app.indicators import adx, atr, ema, rsi, true_range


def _simple_ohlc(closes: list[float]) -> pd.DataFrame:
    """Build an OHLC frame where high/low straddle close by 0.5."""
    n = len(closes)
    dates = pd.date_range("2024-01-01", periods=n, freq="B")
    return pd.DataFrame(
        {
            "open": closes,
            "high": [c + 0.5 for c in closes],
            "low": [c - 0.5 for c in closes],
            "close": closes,
            "volume": [1_000_000] * n,
        },
        index=dates,
    )


def test_ema_matches_pandas_ewm():
    s = pd.Series([10.0, 11.0, 12.0, 11.5, 12.5, 13.0])
    expected = s.ewm(span=3, adjust=False).mean()
    result = ema(s, 3)
    pd.testing.assert_series_equal(result, expected)


def test_true_range_basic():
    df = pd.DataFrame(
        {
            "open": [10, 11, 12],
            "high": [11, 13, 14],
            "low": [9, 10, 11],
            "close": [10.5, 12.5, 13.5],
            "volume": [1, 1, 1],
        }
    )
    tr = true_range(df)
    # Bar 0: H-L = 2 (no prev close)
    # Bar 1: max(13-10=3, |13-10.5|=2.5, |10-10.5|=0.5) = 3
    # Bar 2: max(14-11=3, |14-12.5|=1.5, |11-12.5|=1.5) = 3
    assert tr.iloc[0] == 2.0
    assert tr.iloc[1] == 3.0
    assert tr.iloc[2] == 3.0


def test_atr_smooths_true_range():
    closes = [100 + i * 0.5 for i in range(50)]
    df = _simple_ohlc(closes)
    a = atr(df, 14)
    # ATR should converge near the constant TR (about 1.0 since H-L=1)
    assert 0.9 < a.iloc[-1] < 1.2


def test_rsi_constant_uptrend_approaches_100():
    """Strict monotone uptrend should drive RSI to ~100."""
    closes = [100 + i for i in range(50)]
    df = _simple_ohlc(closes)
    r = rsi(df["close"], 14)
    assert r.iloc[-1] > 95


def test_rsi_constant_downtrend_approaches_zero():
    closes = [200 - i for i in range(50)]
    df = _simple_ohlc(closes)
    r = rsi(df["close"], 14)
    assert r.iloc[-1] < 5


def test_rsi_flat_returns_neutral():
    closes = [100.0] * 50
    df = _simple_ohlc(closes)
    r = rsi(df["close"], 14)
    # No movement -> RSI undefined; we fill with 50
    assert r.iloc[-1] == 50.0


def test_adx_strong_trend_high_value():
    """Steady uptrend should produce ADX above 25."""
    closes = [100 + i * 1.0 for i in range(80)]
    df = _simple_ohlc(closes)
    a = adx(df, 14)
    assert a.iloc[-1] > 25


def test_adx_chop_low_value():
    """Sideways oscillation should produce low ADX."""
    rng = np.random.default_rng(0)
    closes = [100 + rng.normal(0, 0.5) for _ in range(80)]
    df = _simple_ohlc(closes)
    a = adx(df, 14)
    assert a.iloc[-1] < 25

"""
Strategy v1: Trend-Pullback (Daily Bars, Swing Holding Period)

Setup logic:
  Trend filter      -> close > 50 EMA, 50 EMA > 200 EMA
  Pullback context  -> within last 5 bars, low touched within 2% of 20 EMA
                       AND RSI(14) dipped into 30-40 range
  Trigger bar       -> today's close > yesterday's high
                       AND today's close > 20 EMA
                       AND today's volume > 20-day avg volume
  Stop              -> entry - 1.5 * ATR(14)
  Target 1 (2R)     -> entry + 2 * (entry - stop)
  Target 2 trail    -> chandelier(22, 3.0) - applied after entry, not on signal

Entry zone heuristic:
  We don't market-buy at the close. We propose buying on next-day
  pullback into the upper half of today's range, capped at today's close + 0.25 ATR.

Quality grading:
  A -> ADX(14) of the symbol >= 25 (strong individual trend), volume >= 1.5x avg
  B -> ADX 20-25 OR volume 1.0-1.5x avg
  C -> meets minimum bar but lacks confluence
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Iterable

import pandas as pd

from app.indicators import adx, atr, ema, rsi, volume_avg
from app.strategy.models import (
    Action,
    EntryZone,
    RegimeState,
    Signal,
    SignalQuality,
)

STRATEGY_NAME = "trend_pullback_v1"

# Tunable parameters - all live here for easy adjustment & sweeps later
PARAMS = {
    "ema_fast": 20,
    "ema_med": 50,
    "ema_slow": 200,
    "rsi_length": 14,
    "atr_length": 14,
    "adx_length": 14,
    "vol_length": 20,
    "atr_stop_mult": 1.5,
    "target_r": 2.0,
    "rsi_pullback_low": 30,
    "rsi_pullback_high": 50,  # was 40; widened because strong trends pull back shallowly
    "pullback_lookback": 5,        # bars to look back for the pullback
    "pullback_proximity_pct": 2.0, # how close to 20 EMA the low must come
    "min_dollar_volume": 5_000_000, # liquidity floor
    "spread_proxy_max_pct": 0.5,    # (high-low)/close as a rough spread proxy
    # Position management (read by scan layer, not by signal generation)
    "max_hold_bars": 21,            # Test A finding: median time-to-target = 18 bars
    "chandelier_atr_mult": 3.0,     # after target_1, trail by high - 3*ATR
}


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Attach all indicators we'll need to a price DataFrame."""
    out = df.copy()
    p = PARAMS
    out["ema20"] = ema(out["close"], p["ema_fast"])
    out["ema50"] = ema(out["close"], p["ema_med"])
    out["ema200"] = ema(out["close"], p["ema_slow"])
    out["rsi"] = rsi(out["close"], p["rsi_length"])
    out["atr"] = atr(out, p["atr_length"])
    out["adx"] = adx(out, p["adx_length"])
    out["vol_avg"] = volume_avg(out, p["vol_length"])
    return out


def _had_recent_pullback(df: pd.DataFrame, idx: int) -> tuple[bool, list[str]]:
    """Did we see a valid pullback in the last `pullback_lookback` bars?"""
    p = PARAMS
    notes: list[str] = []
    lookback = p["pullback_lookback"]
    if idx < lookback:
        return False, ["insufficient history"]

    window = df.iloc[idx - lookback : idx]  # exclude current bar
    proximity = p["pullback_proximity_pct"] / 100.0

    # Low touched within X% of 20 EMA
    pullback_lows = window["low"]
    pullback_emas = window["ema20"]
    distances = (pullback_lows - pullback_emas) / pullback_emas
    touched = (distances.abs() <= proximity).any() or (distances <= 0).any()

    # RSI dipped into the 30-40 zone during the window
    rsi_dipped = (
        (window["rsi"] >= p["rsi_pullback_low"]) & (window["rsi"] <= p["rsi_pullback_high"])
    ).any()

    if not touched:
        notes.append("no recent touch of 20 EMA")
    if not rsi_dipped:
        notes.append(f"RSI didn't dip into {p['rsi_pullback_low']}-{p['rsi_pullback_high']}")

    return touched and rsi_dipped, notes


def _grade_quality(today: pd.Series, vol_ratio: float) -> SignalQuality:
    if today["adx"] >= 25 and vol_ratio >= 1.5:
        return SignalQuality.A
    if today["adx"] >= 20 or vol_ratio >= 1.0:
        return SignalQuality.B
    return SignalQuality.C


def evaluate_symbol(
    symbol: str,
    df: pd.DataFrame,
    regime: RegimeState,
    as_of_idx: int | None = None,
) -> Signal:
    """
    Run the strategy on a single symbol's price history.

    df must have columns: open, high, low, close, volume
    and be sorted ascending by date with a DatetimeIndex.

    `as_of_idx` lets the backtester evaluate a specific bar index.
    Default is the last bar in df.
    """
    if as_of_idx is None:
        as_of_idx = len(df) - 1
    if as_of_idx < PARAMS["ema_slow"]:
        return Signal(
            symbol=symbol,
            generated_at=datetime.now(timezone.utc),
            bar_date=df.index[as_of_idx].date() if as_of_idx >= 0 else date.today(),
            action=Action.PENDING_HISTORY,
            quality=SignalQuality.SKIP,
            blockers=[
                f"insufficient history: {as_of_idx + 1} bars, need {PARAMS['ema_slow'] + 1}+"
            ],
        )

    df_ind = compute_indicators(df.iloc[: as_of_idx + 1])
    today = df_ind.iloc[-1]
    yesterday = df_ind.iloc[-2]

    sig = Signal(
        symbol=symbol,
        generated_at=datetime.now(timezone.utc),
        bar_date=df_ind.index[-1].date(),
        action=Action.DO_NOT_TRADE,
        quality=SignalQuality.SKIP,
        strategy_name=STRATEGY_NAME,
        indicators_snapshot={
            "close": float(today["close"]),
            "ema20": float(today["ema20"]),
            "ema50": float(today["ema50"]),
            "ema200": float(today["ema200"]),
            "rsi": float(today["rsi"]),
            "atr": float(today["atr"]),
            "adx": float(today["adx"]),
            "vol_avg": float(today["vol_avg"]),
            "volume": float(today["volume"]),
        },
    )

    # Regime gate
    if not regime.is_tradeable:
        sig.blockers.append(f"regime not tradeable: {', '.join(regime.notes) or 'unknown'}")
        return sig

    # Liquidity gate
    dollar_volume = float(today["close"] * today["volume"])
    if dollar_volume < PARAMS["min_dollar_volume"]:
        sig.blockers.append(f"low liquidity (${dollar_volume:,.0f} dollar-vol)")
        return sig

    # Spread proxy
    spread_proxy = float((today["high"] - today["low"]) / today["close"] * 100)
    if spread_proxy > PARAMS["spread_proxy_max_pct"] * 4:
        # being lenient: range > 2% suggests volatile session, not bad spread per se
        sig.rationale.append(f"wide range bar ({spread_proxy:.2f}%) - proceed with caution")

    # Trend filter
    trend_ok = (
        today["close"] > today["ema50"]
        and today["ema50"] > today["ema200"]
    )
    if not trend_ok:
        sig.blockers.append("trend filter failed (close vs 50EMA vs 200EMA)")
        return sig

    # Pullback context
    pullback_ok, pullback_notes = _had_recent_pullback(df_ind, len(df_ind) - 1)
    if not pullback_ok:
        sig.blockers.extend(pullback_notes)
        return sig

    # Trigger bar
    trigger = (
        today["close"] > yesterday["high"]
        and today["close"] > today["ema20"]
        and today["volume"] > today["vol_avg"]
    )
    if not trigger:
        if today["close"] <= yesterday["high"]:
            sig.blockers.append("no break of prior high")
        if today["close"] <= today["ema20"]:
            sig.blockers.append("close below 20 EMA")
        if today["volume"] <= today["vol_avg"]:
            sig.blockers.append("volume below 20-day avg")
        return sig

    # All systems go - build the recommendation
    entry_mid = float(today["close"])
    atr_val = float(today["atr"])
    stop = entry_mid - PARAMS["atr_stop_mult"] * atr_val
    risk_per_share = entry_mid - stop
    target_1 = entry_mid + PARAMS["target_r"] * risk_per_share

    # Entry zone: prefer a small pullback below close, capped at close + 0.25 ATR
    entry_low = max(stop + 0.5 * atr_val, entry_mid - 0.5 * atr_val)
    entry_high = entry_mid + 0.25 * atr_val

    vol_ratio = float(today["volume"] / today["vol_avg"])
    quality = _grade_quality(today, vol_ratio)

    # Confidence: blend of ADX strength, volume confirmation, RSI healthy
    adx_score = min(today["adx"] / 40.0, 1.0) * 40   # up to 40 points
    vol_score = min(vol_ratio / 2.0, 1.0) * 30        # up to 30 points
    trend_score = 30 if trend_ok else 0               # 30 points if trend clean

    sig.action = Action.BUY
    sig.quality = quality
    sig.entry_zone = EntryZone(low=entry_low, high=entry_high)
    sig.stop_loss = stop
    sig.target_1 = target_1
    sig.risk_per_share = risk_per_share
    sig.r_multiple_to_target = PARAMS["target_r"]
    sig.confidence_score = float(adx_score + vol_score + trend_score)
    sig.rationale = [
        f"trend stack: close {today['close']:.2f} > 50EMA {today['ema50']:.2f} > 200EMA {today['ema200']:.2f}",
        f"recent pullback: RSI {today['rsi']:.1f}, ATR {atr_val:.2f}",
        f"trigger: close > prior high {yesterday['high']:.2f}, volume {vol_ratio:.2f}x avg",
        f"ADX {today['adx']:.1f} -> {quality.value}-grade setup",
    ]
    return sig


def evaluate_universe(
    symbols: Iterable[str],
    price_data: dict[str, pd.DataFrame],
    regime: RegimeState,
) -> list[Signal]:
    """
    Run strategy across the universe. Returns one Signal per symbol.

    Honors universe metadata:
      - is_tradeable=False -> emits NOT_TRADEABLE signal (regime-only ticker)
      - pending_history=True -> handled implicitly by the history-length gate
                                inside evaluate_symbol, which emits PENDING_HISTORY
    """
    # Local import to avoid a circular import at module load time
    from app.data.universe import lookup

    out: list[Signal] = []
    for sym in symbols:
        meta = lookup(sym)
        if meta is not None and (not meta.is_tradeable or not meta.enabled):
            out.append(
                Signal(
                    symbol=sym,
                    generated_at=datetime.now(timezone.utc),
                    bar_date=date.today(),
                    action=Action.NOT_TRADEABLE,
                    quality=SignalQuality.SKIP,
                    blockers=[f"not tradeable: {meta.notes or 'disabled or regime-only'}"],
                    strategy_name=STRATEGY_NAME,
                )
            )
            continue
        df = price_data.get(sym)
        if df is None or df.empty:
            continue
        out.append(evaluate_symbol(sym, df, regime))
    return out

"""Universe sanity tests - data integrity of the symbol list itself."""
from app.data.universe import (
    UNIVERSE,
    Sector,
    Tier,
    all_symbols,
    by_sector,
    by_tier,
    lookup,
    pending_history_symbols,
    regime_only_symbols,
    tradeable_symbols,
    tradeable_tickers,
    universe_stats,
)


def test_universe_is_non_empty():
    assert len(UNIVERSE) > 50


def test_no_duplicate_tickers():
    tickers = [s.ticker for s in UNIVERSE]
    assert len(tickers) == len(set(tickers)), \
        f"duplicates: {[t for t in tickers if tickers.count(t) > 1]}"


def test_all_tickers_uppercase():
    """Tickers must be uppercase for consistent matching with data providers."""
    for s in UNIVERSE:
        # Allow dot for class-B share notation (e.g. BRK.B)
        cleaned = s.ticker.replace(".", "")
        assert cleaned.isalpha() and cleaned.isupper(), f"bad ticker: {s.ticker}"


def test_regime_only_not_tradeable():
    """REGIME_ONLY sector must be non-tradeable; otherwise it's a config bug."""
    for s in by_sector(Sector.REGIME_ONLY):
        assert not s.is_tradeable, f"{s.ticker} is regime_only but marked tradeable"


def test_tradeable_tickers_excludes_regime_only():
    tickers = tradeable_tickers()
    for s in regime_only_symbols():
        assert s.ticker not in tickers


def test_pending_history_is_subset_of_tradeable():
    """Pending-history symbols should still be tradeable; just gated by data."""
    for s in pending_history_symbols():
        assert s.is_tradeable, f"{s.ticker} is pending_history but not tradeable"


def test_lookup_finds_known_symbol():
    nvda = lookup("NVDA")
    assert nvda is not None
    assert nvda.tier == Tier.CORE


def test_lookup_missing_returns_none():
    assert lookup("ZZZZZ") is None


def test_universe_stats_consistent():
    stats = universe_stats()
    assert stats["total"] == len(UNIVERSE)
    assert stats["tradeable"] == sum(1 for s in UNIVERSE if s.is_tradeable)
    assert sum(stats["by_tier"].values()) == stats["total"]
    assert sum(stats["by_sector"].values()) == stats["total"]


def test_tier_distribution_reasonable():
    """Sanity check: CORE should be the majority, SPEC the minority."""
    stats = universe_stats()
    by_tier_counts = stats["by_tier"]
    assert by_tier_counts["CORE"] > by_tier_counts["SPEC"]
    assert by_tier_counts["CORE"] > by_tier_counts["THEME"]


def test_spy_present_and_tradeable():
    """SPY is required - it's used for regime detection AND as a tradeable name."""
    spy = lookup("SPY")
    assert spy is not None
    assert spy.is_tradeable


def test_known_pending_history_symbols():
    """Recent IPOs/launches we know need to be flagged."""
    fly = lookup("FLY")
    dram = lookup("DRAM")
    assert fly is not None and fly.pending_history
    assert dram is not None and dram.pending_history

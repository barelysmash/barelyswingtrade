"""
Symbol universe for BarelySwingTrade v1.

Each Symbol has metadata that drives signal generation and reporting:
  - sector: groups for diversification, reporting, and per-sector caps
  - tier:   CORE (liquid large caps, major ETFs) - the cleanest setups
            THEME (mid caps, sector ETFs, established thematic) - real but more vol
            SPEC  (small caps, low-priced, gap-prone, thinly-traded) - capped at 1
  - is_etf: ETFs behave differently (no earnings, tighter spreads, sector exposure)
  - is_tradeable: False for regime-only tickers (cash equivalents, VIX proxies)
  - pending_history: True for recent IPOs/ETF-launches that don't yet have 200
                    daily bars. The strategy auto-gates these via its history
                    check; this flag exists so the daily report can surface them.
  - notes: human-readable context

The strategy + risk pipeline reads this metadata to:
  - Skip is_tradeable=False entirely
  - Report pending_history symbols separately ("waiting for sufficient history")
  - Apply tier caps in the selection layer (max 1 SPEC open at a time)
  - Group performance reports by sector and tier
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Tier(str, Enum):
    CORE = "CORE"
    THEME = "THEME"
    SPEC = "SPEC"


class Sector(str, Enum):
    # Tech / growth
    AI_SEMIS = "ai_semis"
    SOFTWARE = "software"
    INTERNET = "internet"
    CYBERSEC = "cybersec"
    QUANTUM = "quantum"
    SPACE = "space"
    CRYPTO = "crypto"
    # Defensive / value
    DEFENSE = "defense"
    AEROSPACE = "aerospace"
    INDUSTRIALS = "industrials"
    HEALTHCARE = "healthcare"
    FINANCIALS = "financials"
    CONSUMER = "consumer"
    # Macro / commodities
    ENERGY = "energy"
    METALS = "metals"
    BONDS = "bonds"
    # ETFs by region/style
    BROAD_ETF = "broad_etf"
    SECTOR_ETF = "sector_etf"
    INTL_ETF = "intl_etf"
    THEMATIC_ETF = "thematic_etf"
    # Special purpose
    REGIME_ONLY = "regime_only"
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class Symbol:
    ticker: str
    sector: Sector
    tier: Tier
    is_etf: bool = False
    is_tradeable: bool = True
    pending_history: bool = False
    notes: str = ""
    enabled: bool = True


# =============================================================================
# UNIVERSE
# =============================================================================
# Sourced from BarelyTrade watchlist (74 symbols) plus gap-fillers added by
# BarelySwingTrade build (financials, healthcare, defensives, industrials,
# hedges) for broader sector coverage and cleaner backtest stratification.
# =============================================================================

DEFAULT_UNIVERSE: tuple[Symbol, ...] = (
    # ------------------------------------------------------------------
    # AI / SEMICONDUCTORS (single names)
    # ------------------------------------------------------------------
    Symbol("NVDA", Sector.AI_SEMIS, Tier.CORE),
    Symbol("AMD", Sector.AI_SEMIS, Tier.CORE),
    Symbol("AVGO", Sector.AI_SEMIS, Tier.CORE),
    Symbol("TSM", Sector.AI_SEMIS, Tier.CORE),
    Symbol("ASML", Sector.AI_SEMIS, Tier.CORE),
    Symbol("MU", Sector.AI_SEMIS, Tier.CORE),
    Symbol("LRCX", Sector.AI_SEMIS, Tier.CORE),
    Symbol("WDC", Sector.AI_SEMIS, Tier.THEME, notes="memory/storage, more cyclical"),
    Symbol("SNDK", Sector.AI_SEMIS, Tier.THEME, notes="SanDisk re-listing, less history"),
    Symbol("NBIS", Sector.AI_SEMIS, Tier.THEME, notes="AI compute infrastructure"),
    Symbol("CRWV", Sector.AI_SEMIS, Tier.THEME, notes="AI compute infrastructure"),
    Symbol("IREN", Sector.AI_SEMIS, Tier.THEME, notes="bitcoin miner / AI hosting hybrid"),

    # ------------------------------------------------------------------
    # SOFTWARE / INTERNET / SAAS
    # ------------------------------------------------------------------
    Symbol("MSFT", Sector.SOFTWARE, Tier.CORE),
    Symbol("ORCL", Sector.SOFTWARE, Tier.CORE),
    Symbol("CRM", Sector.SOFTWARE, Tier.CORE),
    Symbol("IBM", Sector.SOFTWARE, Tier.CORE),
    Symbol("SNOW", Sector.SOFTWARE, Tier.THEME),
    Symbol("MDB", Sector.SOFTWARE, Tier.THEME),
    Symbol("APP", Sector.SOFTWARE, Tier.THEME, notes="mobile ad tech, high beta"),
    Symbol("PEGA", Sector.SOFTWARE, Tier.THEME),
    Symbol("SHOP", Sector.SOFTWARE, Tier.THEME, notes="e-commerce SaaS"),
    Symbol("PLTR", Sector.SOFTWARE, Tier.THEME, notes="high beta, news-driven"),

    Symbol("AAPL", Sector.INTERNET, Tier.CORE),
    Symbol("GOOGL", Sector.INTERNET, Tier.CORE),
    Symbol("META", Sector.INTERNET, Tier.CORE),
    Symbol("AMZN", Sector.INTERNET, Tier.CORE),
    Symbol("BABA", Sector.INTERNET, Tier.THEME, notes="China ADR, regulatory tail risk"),

    # ------------------------------------------------------------------
    # CYBERSECURITY
    # ------------------------------------------------------------------
    Symbol("PANW", Sector.CYBERSEC, Tier.CORE),
    Symbol("CRWD", Sector.CYBERSEC, Tier.CORE),
    Symbol("ZS", Sector.CYBERSEC, Tier.THEME),

    # ------------------------------------------------------------------
    # QUANTUM (all speculative - capped at 1 position)
    # ------------------------------------------------------------------
    Symbol("IONQ", Sector.QUANTUM, Tier.SPEC, notes="quantum computing, news-driven"),
    Symbol("QBTS", Sector.QUANTUM, Tier.SPEC, notes="D-Wave, low float"),
    Symbol("QUBT", Sector.QUANTUM, Tier.SPEC, notes="micro-cap, very speculative"),
    Symbol("RGTI", Sector.QUANTUM, Tier.SPEC, notes="Rigetti, news-driven"),

    # ------------------------------------------------------------------
    # SPACE / AEROSPACE NEW
    # ------------------------------------------------------------------
    Symbol("RKLB", Sector.SPACE, Tier.THEME, notes="Rocket Lab"),
    Symbol("FLY", Sector.SPACE, Tier.SPEC, pending_history=True,
           notes="Firefly Aerospace, recent IPO, awaiting 200 bars"),

    # ------------------------------------------------------------------
    # CRYPTO / DIGITAL ASSETS
    # ------------------------------------------------------------------
    Symbol("IBIT", Sector.CRYPTO, Tier.CORE, is_etf=True,
           notes="spot bitcoin ETF; behaves like crypto, not equity"),

    # ------------------------------------------------------------------
    # DEFENSE
    # ------------------------------------------------------------------
    Symbol("LMT", Sector.DEFENSE, Tier.CORE),
    Symbol("NOC", Sector.DEFENSE, Tier.CORE),
    Symbol("RTX", Sector.DEFENSE, Tier.CORE),
    Symbol("GD", Sector.DEFENSE, Tier.CORE),
    Symbol("BWXT", Sector.DEFENSE, Tier.CORE, notes="nuclear/defense"),

    # ------------------------------------------------------------------
    # AEROSPACE / INDUSTRIALS
    # ------------------------------------------------------------------
    Symbol("GE", Sector.AEROSPACE, Tier.CORE),
    Symbol("GEV", Sector.AEROSPACE, Tier.CORE, notes="GE Vernova; clean energy + power"),
    Symbol("EME", Sector.INDUSTRIALS, Tier.CORE, notes="EMCOR; data center buildout"),
    # Gap-fillers (industrials/infra)
    Symbol("CAT", Sector.INDUSTRIALS, Tier.CORE, notes="GAP-FILL: heavy machinery, trend-clean"),
    Symbol("DE", Sector.INDUSTRIALS, Tier.CORE, notes="GAP-FILL: Deere, ag/infra"),
    Symbol("HON", Sector.INDUSTRIALS, Tier.CORE, notes="GAP-FILL: Honeywell, diversified"),

    # ------------------------------------------------------------------
    # HEALTHCARE
    # ------------------------------------------------------------------
    Symbol("UNH", Sector.HEALTHCARE, Tier.CORE),
    # Gap-fillers (healthcare)
    Symbol("LLY", Sector.HEALTHCARE, Tier.CORE, notes="GAP-FILL: cleanest-trending large cap"),
    Symbol("JNJ", Sector.HEALTHCARE, Tier.CORE, notes="GAP-FILL: defensive healthcare"),

    # ------------------------------------------------------------------
    # FINANCIALS (gap-fillers; trend cleanly, low gap risk)
    # ------------------------------------------------------------------
    Symbol("ICE", Sector.FINANCIALS, Tier.CORE, notes="exchanges"),
    Symbol("MKTX", Sector.FINANCIALS, Tier.CORE, notes="electronic bond trading"),
    Symbol("JPM", Sector.FINANCIALS, Tier.CORE, notes="GAP-FILL: bellwether bank"),
    Symbol("BAC", Sector.FINANCIALS, Tier.CORE, notes="GAP-FILL: rate-sensitive"),
    Symbol("GS", Sector.FINANCIALS, Tier.CORE, notes="GAP-FILL: investment banking"),
    Symbol("V", Sector.FINANCIALS, Tier.CORE, notes="GAP-FILL: payments rail"),
    Symbol("BRK.B", Sector.FINANCIALS, Tier.CORE, notes="GAP-FILL: Berkshire; very low vol"),

    # ------------------------------------------------------------------
    # CONSUMER
    # ------------------------------------------------------------------
    Symbol("CAR", Sector.CONSUMER, Tier.THEME, notes="Avis; cyclical / high beta"),
    Symbol("WU", Sector.CONSUMER, Tier.SPEC,
           notes="Western Union; structural downtrend, dividend-driven mean reversion"),
    Symbol("COST", Sector.CONSUMER, Tier.CORE, notes="GAP-FILL: defensive consumer"),
    Symbol("WMT", Sector.CONSUMER, Tier.CORE, notes="GAP-FILL: defensive consumer"),

    # ------------------------------------------------------------------
    # ENERGY
    # ------------------------------------------------------------------
    Symbol("XOM", Sector.ENERGY, Tier.CORE),
    Symbol("OXY", Sector.ENERGY, Tier.CORE),
    Symbol("OKLO", Sector.ENERGY, Tier.THEME, notes="small nuclear; news-driven"),

    # ------------------------------------------------------------------
    # METALS / MINING
    # ------------------------------------------------------------------
    Symbol("AU", Sector.METALS, Tier.THEME, notes="gold miner"),

    # ------------------------------------------------------------------
    # BONDS / RATES (tradeable; SGOV/BIL are NOT tradeable - regime only)
    # ------------------------------------------------------------------
    Symbol("TLT", Sector.BONDS, Tier.CORE, is_etf=True,
           notes="GAP-FILL: long-duration; useful for regime analysis"),

    # ------------------------------------------------------------------
    # BROAD MARKET ETFs
    # ------------------------------------------------------------------
    Symbol("SPY", Sector.BROAD_ETF, Tier.CORE, is_etf=True),
    Symbol("QQQ", Sector.BROAD_ETF, Tier.CORE, is_etf=True),
    Symbol("IWM", Sector.BROAD_ETF, Tier.CORE, is_etf=True,
           notes="GAP-FILL: Russell 2000 / small caps"),

    # ------------------------------------------------------------------
    # SECTOR ETFs
    # ------------------------------------------------------------------
    Symbol("SMH", Sector.SECTOR_ETF, Tier.CORE, is_etf=True, notes="semis"),
    Symbol("XLE", Sector.SECTOR_ETF, Tier.CORE, is_etf=True, notes="energy"),
    Symbol("ITA", Sector.SECTOR_ETF, Tier.CORE, is_etf=True, notes="aerospace & defense"),
    Symbol("CIBR", Sector.SECTOR_ETF, Tier.CORE, is_etf=True, notes="cybersecurity"),
    Symbol("XLV", Sector.SECTOR_ETF, Tier.CORE, is_etf=True,
           notes="GAP-FILL: healthcare sector"),
    Symbol("XLF", Sector.SECTOR_ETF, Tier.CORE, is_etf=True,
           notes="GAP-FILL: financials sector"),
    Symbol("XLP", Sector.SECTOR_ETF, Tier.CORE, is_etf=True,
           notes="GAP-FILL: consumer staples (defensive, anti-correlated with tech)"),
    Symbol("XLI", Sector.SECTOR_ETF, Tier.CORE, is_etf=True,
           notes="GAP-FILL: industrials"),
    Symbol("GLD", Sector.METALS, Tier.CORE, is_etf=True),
    Symbol("SLV", Sector.METALS, Tier.CORE, is_etf=True),
    Symbol("USO", Sector.ENERGY, Tier.CORE, is_etf=True, notes="oil futures ETF"),

    # ------------------------------------------------------------------
    # INTERNATIONAL ETFs
    # ------------------------------------------------------------------
    Symbol("VXUS", Sector.INTL_ETF, Tier.CORE, is_etf=True, notes="ex-US developed"),
    Symbol("VWO", Sector.INTL_ETF, Tier.CORE, is_etf=True, notes="emerging markets"),

    # ------------------------------------------------------------------
    # THEMATIC ETFs (ARK family + memory + AI infrastructure)
    # ------------------------------------------------------------------
    Symbol("ARKK", Sector.THEMATIC_ETF, Tier.THEME, is_etf=True, notes="ARK innovation"),
    Symbol("ARKQ", Sector.THEMATIC_ETF, Tier.THEME, is_etf=True, notes="ARK autonomous tech & robotics"),
    Symbol("ARKX", Sector.THEMATIC_ETF, Tier.THEME, is_etf=True, notes="ARK space"),
    Symbol("INOD", Sector.THEMATIC_ETF, Tier.THEME, notes="AI data services"),
    Symbol("PONY", Sector.THEMATIC_ETF, Tier.SPEC, notes="autonomous vehicles, low price"),
    Symbol("DRAM", Sector.THEMATIC_ETF, Tier.THEME, is_etf=True, pending_history=True,
           notes="Roundhill Memory ETF, launched Apr 2026; awaiting 200 bars"),
    Symbol("BBAI", Sector.THEMATIC_ETF, Tier.SPEC, notes="AI services, sub-$5"),
    Symbol("SOUN", Sector.THEMATIC_ETF, Tier.SPEC, notes="voice AI, sub-$10"),

    # ------------------------------------------------------------------
    # REGIME-ONLY (not tradeable; used for context only)
    # ------------------------------------------------------------------
    Symbol("SGOV", Sector.REGIME_ONLY, Tier.CORE, is_etf=True, is_tradeable=False,
           notes="short T-bill ETF; cash equivalent, no swing edge"),
    Symbol("BIL", Sector.REGIME_ONLY, Tier.CORE, is_etf=True, is_tradeable=False,
           notes="short T-bill ETF; cash equivalent, no swing edge"),
    Symbol("VIXY", Sector.REGIME_ONLY, Tier.CORE, is_etf=True, is_tradeable=False,
           notes="ProShares VIX short-term futures ETF; vol regime gate"),
)


# =============================================================================
# CONSTANTS USED ACROSS THE APP
# =============================================================================

# Persistent universe registry.
import json
from pathlib import Path

REGISTRY_PATH = (
    Path(__file__).resolve().parents[2]
    / "data" / "universe_registry.json"
)

def load_registry() -> tuple[Symbol, ...]:
    payload = json.loads(REGISTRY_PATH.read_text())
    if payload["schema_version"] != 1:
        raise ValueError("Unsupported universe schema")

    symbols = tuple(
        Symbol(
            **{
                **row,
                "sector": Sector(row["sector"]),
                "tier": Tier(row["tier"]),
            }
        )
        for row in payload["symbols"]
    )

    tickers = [s.ticker for s in symbols]

    if len(tickers) != len(set(tickers)):
        raise ValueError("Duplicate universe ticker")

    required = {"SPY", "SGOV", "BIL", "VIXY"}
    if not required.issubset(tickers):
        raise ValueError("Required regime symbol missing")

    for s in symbols:
        if s.sector == Sector.REGIME_ONLY and s.is_tradeable:
            raise ValueError("Tradeable regime-only symbol")
        if s.ticker in required and not s.enabled:
            raise ValueError("Required symbol disabled")

    return symbols


UNIVERSE = load_registry()


def refresh_universe_snapshot():
    """Refresh the process-local snapshot at a scan boundary."""
    global UNIVERSE
    UNIVERSE = load_registry()
    return UNIVERSE


SPY_TICKER = "SPY"
VIX_PROXY_TICKER = "VIXY"  # ProShares VIX short-term ETF; gate via 50 EMA trend


# =============================================================================
# ACCESSORS
# =============================================================================
def all_symbols() -> tuple[Symbol, ...]:
    return UNIVERSE


def tradeable_symbols() -> tuple[Symbol, ...]:
    return tuple(s for s in UNIVERSE if s.is_tradeable and s.enabled)


def tradeable_tickers() -> tuple[str, ...]:
    return tuple(s.ticker for s in UNIVERSE if s.is_tradeable and s.enabled)


def regime_only_symbols() -> tuple[Symbol, ...]:
    return tuple(s for s in UNIVERSE if not s.is_tradeable)


def pending_history_symbols() -> tuple[Symbol, ...]:
    return tuple(s for s in UNIVERSE if s.pending_history)


def by_tier(tier: Tier) -> tuple[Symbol, ...]:
    return tuple(s for s in UNIVERSE if s.tier == tier)


def by_sector(sector: Sector) -> tuple[Symbol, ...]:
    return tuple(s for s in UNIVERSE if s.sector == sector)


def lookup(ticker: str) -> Symbol | None:
    for s in UNIVERSE:
        if s.ticker == ticker:
            return s
    return None


def universe_stats() -> dict:
    """Summary stats for the daily report header."""
    tiers = {t: sum(1 for s in UNIVERSE if s.tier == t) for t in Tier}
    sectors: dict[str, int] = {}
    for s in UNIVERSE:
        sectors.setdefault(s.sector.value, 0)
        sectors[s.sector.value] += 1
    return {
        "total": len(UNIVERSE),
        "tradeable": sum(1 for s in UNIVERSE if s.is_tradeable),
        "enabled_tradeable": sum(
            1 for s in UNIVERSE
            if s.is_tradeable and s.enabled
        ),
        "disabled_tradeable": sum(
            1 for s in UNIVERSE
            if s.is_tradeable and not s.enabled
        ),
        "etfs": sum(1 for s in UNIVERSE if s.is_etf),
        "pending_history": sum(1 for s in UNIVERSE if s.pending_history),
        "by_tier": {k.value: v for k, v in tiers.items()},
        "by_sector": sectors,
    }

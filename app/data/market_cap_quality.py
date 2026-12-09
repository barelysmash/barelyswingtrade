"""SwingMap valuation and sizing quality controls."""

from math import isfinite
from statistics import mean

QUARANTINED = {
    "ANT": "valuation_discrepancy",
}

ETF_SOURCES = {
    "totalAssets",
    "netAssets",
    "aum",
}


def positive_number(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and isfinite(value)
        and value > 0
    )


def resolve_cap(ticker, is_etf, entry, bars, sessions):
    entry = entry or {}
    reported = entry.get("cap")
    source = entry.get("source")
    flags = []

    valid = positive_number(reported)

    if ticker in QUARANTINED:
        flags.append(QUARANTINED[ticker])
        valid = False

    if is_etf and source not in ETF_SOURCES:
        flags.append("etf_aum_unverified")
        valid = False

    if not positive_number(reported):
        flags.append("missing_or_invalid_cap")

    if valid:
        return {
            "cap": float(reported),
            "cap_source": (
                "reported_aum" if is_etf
                else "reported_market_cap"
            ),
            "reported_cap": float(reported),
            "provider_source": source,
            "cap_quality_flags": flags,
        }

    # Require 20 common completed sessions.
    window = sessions[-20:]
    values = []

    if len(window) == 20:
        for session in window:
            bar = bars.get(session)

            if not bar:
                break

            close = bar.get("close")
            volume = bar.get("volume")

            if not (
                positive_number(close)
                and positive_number(volume)
            ):
                break

            values.append(close * volume)

    proxy = mean(values) if len(values) == 20 else None

    if proxy is None:
        flags.append("insufficient_proxy_history")

    return {
        "cap": proxy,
        "cap_source": (
            "dollar_volume_20d_proxy"
            if proxy is not None
            else "unavailable"
        ),
        "reported_cap": (
            float(reported)
            if positive_number(reported)
            else None
        ),
        "provider_source": source,
        "cap_quality_flags": flags,
    }

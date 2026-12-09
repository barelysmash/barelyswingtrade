"""Read-only completed-session market performance."""

from math import isfinite

PERIODS = {
    "1d": 1,
    "5d": 5,
    "1m": 21,
    "3m": 63,
}


def valid_price(value):
    return (
        value is not None
        and isfinite(value)
        and value > 0
    )


def calculate_performance(bars, sessions):
    """Calculate returns against common reference sessions.

    Bars must be keyed by ISO session date.
    Sessions must be unique and ascending.
    """
    returns = dict.fromkeys((*PERIODS, "ytd"))
    flags = []

    result = {
        "price": None,
        "as_of": None,
        "returns": returns,
        "quality_flags": flags,
    }

    if not sessions:
        flags.append("no_sessions")
        return result

    if sessions != sorted(set(sessions)):
        raise ValueError("Invalid reference sessions")

    latest = sessions[-1]
    result["as_of"] = latest
    current = bars.get(latest)

    if not current or not valid_price(current["close"]):
        flags.append("missing_latest_session")
        return result

    if current["adjusted"] != 1:
        flags.append("adjustment_mismatch")
        return result

    price = float(current["close"])
    result["price"] = price

    def calculate(period, reference):
        window = sessions[sessions.index(reference):]

        if any(d not in bars for d in window):
            flags.append(f"{period}_missing_history")
            return

        if any(bars[d]["adjusted"] != 1 for d in window):
            flags.append(f"{period}_adjustment_mismatch")
            return

        if any(not valid_price(bars[d]["close"]) for d in window):
            flags.append(f"{period}_invalid_price")
            return

        baseline = float(bars[reference]["close"])
        returns[period] = round(
            (price / baseline - 1) * 100, 4
        )

    for period, offset in PERIODS.items():
        if len(sessions) <= offset:
            flags.append(f"{period}_missing_history")
            continue

        calculate(period, sessions[-offset - 1])

    prior_year = [
        d for d in sessions
        if d[:4] < latest[:4]
    ]

    if prior_year:
        calculate("ytd", prior_year[-1])
    else:
        flags.append("ytd_missing_history")

    return result

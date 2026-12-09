"""Read-only full-history provider consistency audit.

This module never updates cached bars, freshness metadata,
quality state, candidates, positions, or trade records.

Provider differences are findings, not replacement approval.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone

from app.data.reconciliation import (
    COLUMNS,
    PRICE_COLUMNS,
    validate_history,
)

from app.data.reconciliation_service import read_snapshot

from app.data.history_audit_classification import (
    classify_difference,
    classify_inconclusive,
)

from app.data.session_integrity import (
    validate_session_coverage,
)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def snapshot_identity(snapshot):
    return (
        snapshot.digest,
        snapshot.quality,
        snapshot.revision,
        snapshot.binding_present,
    )


def audit_symbol(
    db_path,
    client,
    symbol: str,
    required_session: date,
):
    """Compare the entire cached interval with the provider.

    Provider retrieval occurs outside SQLite transactions.
    Results are discarded if the cached history or its
    reconciliation identity changes during retrieval.
    """

    result = {
        "symbol": symbol,
        "required_session": required_session.isoformat(),
        "started_at": utc_now(),
    }

    def finish(status, **fields):
        classification = (
            classify_inconclusive(status)
            if status not in ("match", "different")
            else {}
        )

        return {
            **result,
            **classification,
            **fields,
            "status": status,
            "finished_at": utc_now(),
        }

    try:
        before = read_snapshot(db_path, symbol)
    except Exception as exc:
        return finish(
            "snapshot_error",
            error_type=type(exc).__name__,
        )

    cached = before.history

    result.update({
        "cached_rows": len(cached),
        "original_digest": before.digest,
        "reconciliation_revision": before.revision,
        "history_quality": before.quality,
        "binding_present": before.binding_present,
    })

    if cached.empty:
        return finish(
            "cache_missing",
            cache_session_current=False,
        )

    try:
        validate_history(cached)
    except (ValueError, TypeError, OverflowError) as exc:
        return finish(
            "cache_invalid",
            error_type=type(exc).__name__,
        )

    start = cached.index[0].date()
    end = cached.index[-1].date()

    result.update({
        "start": start.isoformat(),
        "end": end.isoformat(),
        "cache_session_current": end == required_session,
    })

    if end > required_session:
        return finish("cache_future_session")

    # Compare exactly the cached interval.
    # A stale cache is identified separately; auditing it
    # does not implicitly refresh or extend its history.
    try:
        incoming = client.fetch_daily_bars(
            symbol, start, end
        )
    except Exception as exc:
        return finish(
            "provider_error",
            error_type=type(exc).__name__,
        )

    try:
        validate_history(incoming)

        validate_session_coverage(
            incoming,
            start,
            end,
            allow_initial_listing=False,
        )
    except Exception as exc:
        return finish(
            "provider_invalid",
            error_type=type(exc).__name__,
        )

    try:
        after = read_snapshot(db_path, symbol)
    except Exception as exc:
        return finish(
            "snapshot_error",
            error_type=type(exc).__name__,
        )

    if snapshot_identity(before) != snapshot_identity(after):
        return finish(
            "snapshot_changed",
            observed_digest=after.digest,
        )

    common = cached.index.intersection(incoming.index)

    cached_only = cached.index.difference(incoming.index)
    provider_only = incoming.index.difference(cached.index)

    old = cached.loc[common, list(COLUMNS)].astype(float)
    new = incoming.loc[common, list(COLUMNS)].astype(float)

    changed = old.ne(new)

    price_changed = changed[
        list(PRICE_COLUMNS)
    ].any(axis=1)

    volume_changed = changed["volume"]

    if len(common):
        price_delta = (
            new[list(PRICE_COLUMNS)]
            .div(old[list(PRICE_COLUMNS)])
            .sub(1)
            .abs()
            .mul(100)
        )

        maximum_price_delta = float(
            price_delta.max().max()
        )

        material_price_rows = int(
            (price_delta > 0.5).any(axis=1).sum()
        )

    else:
        maximum_price_delta = None
        material_price_rows = 0

    changed_rows = changed.any(axis=1)

    differences = (
        len(cached_only)
        + len(provider_only)
        + int(changed_rows.sum())
    )

    def dates(index):
        return [
            stamp.date().isoformat()
            for stamp in index
        ]

    classification = classify_difference(
        old,
        new,
        cached_only_count=len(cached_only),
        provider_only_count=len(provider_only),
    )

    return finish(
        "different" if differences else "match",
        **classification,
        provider_rows=len(incoming),
        common_rows=len(common),
        cached_only_dates=dates(cached_only),
        provider_only_dates=dates(provider_only),
        differing_common_rows=int(changed_rows.sum()),
        price_changed_rows=int(price_changed.sum()),
        volume_changed_rows=int(volume_changed.sum()),
        material_price_rows=material_price_rows,
        maximum_price_delta_pct=maximum_price_delta,
        changed_dates=dates(
            common[changed_rows.to_numpy()]
        ),
        price_changed_dates=dates(
            common[price_changed.to_numpy()]
        ),
        volume_changed_dates=dates(
            common[volume_changed.to_numpy()]
        ),
    )


def audit_history(
    db_path,
    client,
    symbols,
    required_session: date,
):
    """Audit a bounded universe and return a structured report."""

    symbols = tuple(symbols)

    if not symbols:
        raise ValueError("audit_symbols_required")

    if len(symbols) != len(set(symbols)):
        raise ValueError("duplicate_audit_symbols")

    started = utc_now()

    results = [
        audit_symbol(
            db_path,
            client,
            symbol,
            required_session,
        )
        for symbol in symbols
    ]

    counts = Counter(
        row["status"] for row in results
    )

    return {
        "schema_version": 1,
        "mode": "read_only_history_audit",
        "required_session": required_session.isoformat(),
        "started_at": started,
        "finished_at": utc_now(),
        "symbols_requested": len(symbols),
        "status_counts": dict(sorted(counts.items())),
        "classification_counts": dict(sorted(
            Counter(
                row["primary_classification"]
                for row in results
            ).items()
        )),
        "review_priority_counts": dict(sorted(
            Counter(
                row["review_priority"]
                for row in results
            ).items()
        )),
        "review_required_symbols": [
            row["symbol"]
            for row in results
            if row["review_priority"] in ("high", "medium")
        ],
        "retry_required_symbols": [
            row["symbol"]
            for row in results
            if row["review_priority"] == "retry"
        ],
        "all_histories_match": all(
            row["status"] == "match"
            for row in results
        ),
        "all_cached_sessions_current": all(
            row.get("cache_session_current") is True
            for row in results
        ),
        "total_price_changed_rows": sum(
            row.get("price_changed_rows", 0)
            for row in results
        ),
        "total_volume_changed_rows": sum(
            row.get("volume_changed_rows", 0)
            for row in results
        ),
        "results": results,
    }

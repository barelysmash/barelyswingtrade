"""Full-history provider audit tests.

All providers and databases are synthetic.
"""

from datetime import timedelta

import pytest

from app.data.database import connect
from app.data.cache import upsert_bars
from app.data.history_audit import (
    audit_symbol,
    audit_history,
)

from tests.test_guarded_refresh import (
    db,
    bars,
    END,
)

from tests.test_reconciliation_provider import FakeProvider


def prepare_full_history(db):
    with connect(db) as conn:
        upsert_bars(conn, "TEST", bars())


def audit(db, provider, required=END):
    return audit_symbol(
        db, provider, "TEST", required
    )


def database_contents(db):
    with connect(db) as conn:
        return tuple(conn.iterdump())


def test_exact_full_history_match(db):
    prepare_full_history(db)

    provider = FakeProvider(bars())

    result = audit(db, provider)

    assert result["status"] == "match"
    assert result["cached_rows"] == len(bars())
    assert result["common_rows"] == len(bars())
    assert result["differing_common_rows"] == 0
    assert result["cache_session_current"]

    assert provider.calls == [
        ("TEST", bars().index[0].date(), END)
    ]


def test_stale_cache_audited_without_extension(db):
    provider = FakeProvider(bars())

    result = audit(db, provider)

    assert result["status"] == "match"
    assert not result["cache_session_current"]
    assert result["cached_rows"] == 5

    assert provider.calls[0][2] == (
        bars().index[4].date()
    )


def test_older_price_revision_detected(db):
    prepare_full_history(db)

    revised = bars().copy()

    revised.iloc[0, :4] *= 1.01

    result = audit(db, FakeProvider(revised))

    assert result["status"] == "different"
    assert result["price_changed_rows"] == 1
    assert result["volume_changed_rows"] == 0
    assert result["material_price_rows"] == 1

    assert result["maximum_price_delta_pct"] == (
        pytest.approx(1.0)
    )


def test_subthreshold_revision_still_detected(db):
    prepare_full_history(db)

    revised = bars().copy()

    revised.iloc[0, :4] *= 1.001

    result = audit(db, FakeProvider(revised))

    assert result["status"] == "different"
    assert result["price_changed_rows"] == 1
    assert result["material_price_rows"] == 0


def test_older_volume_revision_detected(db):
    prepare_full_history(db)

    revised = bars().copy()

    revised.iloc[
        0, revised.columns.get_loc("volume")
    ] += 1

    result = audit(db, FakeProvider(revised))

    assert result["status"] == "different"
    assert result["price_changed_rows"] == 0
    assert result["volume_changed_rows"] == 1
    assert result["differing_common_rows"] == 1


def test_missing_cached_session_detected(db):
    prepare_full_history(db)

    missing = bars().index[1].date().isoformat()

    with connect(db) as conn:
        conn.execute("""
            DELETE FROM ohlcv
            WHERE symbol='TEST' AND bar_date=?
        """, (missing,))

    result = audit(db, FakeProvider(bars()))

    assert result["status"] == "different"
    assert result["provider_only_dates"] == [missing]
    assert result["differing_common_rows"] == 0


def test_incomplete_provider_is_inconclusive(db):
    prepare_full_history(db)

    incomplete = bars().drop(bars().index[1])

    result = audit(db, FakeProvider(incomplete))

    assert result["status"] == "provider_invalid"


def test_provider_error_does_not_expose_exception_text(db):
    class BrokenProvider:
        def fetch_daily_bars(self, *args):
            raise ConnectionError(
                "synthetic_sensitive_provider_error"
            )

    result = audit(db, BrokenProvider())

    assert result["status"] == "provider_error"
    assert result["error_type"] == "ConnectionError"

    assert "synthetic_sensitive_provider_error" not in (
        repr(result)
    )


def test_missing_cache_avoids_provider_request(db):
    provider = FakeProvider(bars())

    result = audit_symbol(
        db, provider, "MISSING", END
    )

    assert result["status"] == "cache_missing"
    assert provider.calls == []


def test_future_cache_avoids_provider_request(db):
    prepare_full_history(db)

    provider = FakeProvider(bars())

    result = audit(
        db,
        provider,
        END - timedelta(days=1),
    )

    assert result["status"] == "cache_future_session"
    assert provider.calls == []


def test_concurrent_mutation_invalidates_comparison(db):
    prepare_full_history(db)

    class ConcurrentProvider(FakeProvider):
        def fetch_daily_bars(self, *args):
            response = super().fetch_daily_bars(*args)

            with connect(db) as conn:
                conn.execute("""
                    UPDATE ohlcv
                    SET volume=volume+1
                    WHERE symbol='TEST'
                """)

            return response

    result = audit(
        db, ConcurrentProvider(bars())
    )

    assert result["status"] == "snapshot_changed"


def test_audit_is_read_only(db):
    prepare_full_history(db)

    revised = bars().copy()

    revised.iloc[0, :4] *= 1.01

    before = database_contents(db)

    result = audit(db, FakeProvider(revised))

    assert result["status"] == "different"
    assert database_contents(db) == before


def test_report_counts_match_and_missing_cache(db):
    prepare_full_history(db)

    report = audit_history(
        db,
        FakeProvider(bars()),
        ["TEST", "MISSING"],
        END,
    )

    assert report["symbols_requested"] == 2

    assert report["status_counts"] == {
        "cache_missing": 1,
        "match": 1,
    }

    assert not report["all_histories_match"]
    assert not report["all_cached_sessions_current"]


def test_all_matching_report(db):
    prepare_full_history(db)

    report = audit_history(
        db, FakeProvider(bars()), ["TEST"], END
    )

    assert report["all_histories_match"]
    assert report["all_cached_sessions_current"]


def test_duplicate_symbol_rejected(db):
    with pytest.raises(
        ValueError, match="duplicate_audit_symbols"
    ):
        audit_history(
            db,
            FakeProvider(bars()),
            ["TEST", "TEST"],
            END,
        )


def test_empty_scope_rejected(db):
    with pytest.raises(
        ValueError, match="audit_symbols_required"
    ):
        audit_history(
            db, FakeProvider(bars()), [], END
        )

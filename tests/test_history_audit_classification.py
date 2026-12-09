"""Diagnostic history classification regression tests."""

import pytest

from app.data.history_audit_classification import (
    classify_difference,
    classify_inconclusive,
)

from app.data.history_audit import audit_history
from app.data.database import connect
from app.data.cache import upsert_bars

from tests.test_guarded_refresh import db, bars, END
from tests.test_reconciliation_provider import FakeProvider


def classify(old, new, **kwargs):
    result = classify_difference(
        old, new, **kwargs
    )

    assert result["cause_confirmed"] is False
    assert result["replacement_authorized"] is False

    return result


def test_exact_match():
    old = bars()

    result = classify(old, old.copy())

    assert result["primary_classification"] == (
        "exact_match"
    )
    assert result["review_priority"] == "none"


@pytest.mark.parametrize("ratio", [2, 4, 0.5])
def test_split_like_revision(ratio):
    old = bars()
    new = old.copy()

    new.iloc[:, :4] /= ratio

    result = classify(old, new)

    assert result["primary_classification"] == (
        "split_like_basis_revision"
    )
    assert result["review_priority"] == "high"

    assert result[
        "classification_diagnostics"
    ]["split_ratio_candidate"] == pytest.approx(ratio)


def test_uniform_adjustment_revision():
    old = bars()
    new = old.copy()

    new.iloc[:, :4] *= 0.98

    result = classify(old, new)

    assert result["primary_classification"] == (
        "uniform_basis_revision"
    )
    assert result["review_priority"] == "high"


def test_stepwise_adjustment_revision():
    old = bars()
    new = old.copy()

    new.iloc[:3, :4] *= 0.98
    new.iloc[3:, :4] *= 0.99

    result = classify(old, new)

    assert result["primary_classification"] == (
        "nonuniform_basis_revision"
    )

    diagnostics = result["classification_diagnostics"]

    assert not diagnostics["uniform_price_ratio"]

    assert diagnostics[
        "coherent_price_row_fraction"
    ] == pytest.approx(1.0)


def test_localized_material_price_correction():
    old = bars()
    new = old.copy()

    new.iloc[0, :4] *= 1.01

    result = classify(old, new)

    assert result["primary_classification"] == (
        "material_price_correction"
    )
    assert result["review_priority"] == "high"


def test_localized_minor_price_correction():
    old = bars()
    new = old.copy()

    new.iloc[0, :4] *= 1.001

    result = classify(old, new)

    assert result["primary_classification"] == (
        "minor_price_correction"
    )
    assert result["review_priority"] == "medium"


def test_volume_only_revision():
    old = bars()
    new = old.copy()

    new.iloc[0, new.columns.get_loc("volume")] += 1

    result = classify(old, new)

    assert result["primary_classification"] == (
        "volume_only_revision"
    )
    assert result["review_priority"] == "medium"


def test_combined_price_and_volume_revision():
    old = bars()
    new = old.copy()

    new.iloc[0, :4] *= 1.01
    new.iloc[1, new.columns.get_loc("volume")] += 1

    result = classify(old, new)

    assert result["primary_classification"] == (
        "material_price_correction"
    )

    assert {
        row["classification"]
        for row in result["findings"]
    } == {
        "material_price_correction",
        "volume_revision",
    }


def test_missing_session_has_high_priority():
    old = bars()

    result = classify(
        old,
        old.copy(),
        provider_only_count=1,
    )

    assert result["primary_classification"] == (
        "missing_cached_sessions"
    )
    assert result["review_priority"] == "high"


def test_unexpected_cached_session():
    old = bars()

    result = classify(
        old,
        old.copy(),
        cached_only_count=1,
    )

    assert result["primary_classification"] == (
        "unexpected_cached_sessions"
    )
    assert result["review_priority"] == "high"


def test_missing_session_and_volume_revision():
    old = bars()
    new = old.copy()

    new["volume"] += 1

    result = classify(
        old,
        new,
        provider_only_count=1,
    )

    assert result["primary_classification"] == (
        "missing_cached_sessions"
    )

    assert len(result["findings"]) == 2


def test_broad_minor_revision():
    old = bars()
    new = old.copy()

    new.iloc[:, :4] *= 1.00001

    result = classify(old, new)

    assert result["primary_classification"] == (
        "broad_minor_price_revision"
    )
    assert result["review_priority"] == "medium"


def test_unaligned_frames_rejected():
    old = bars()

    with pytest.raises(
        ValueError,
        match="unaligned_comparison_frames",
    ):
        classify(old, old.iloc[1:])


@pytest.mark.parametrize("status", [
    "provider_error",
    "provider_invalid",
    "snapshot_changed",
])
def test_inconclusive_requires_retry(status):
    result = classify_inconclusive(status)

    assert result["review_priority"] == "retry"
    assert result["primary_classification"] == status
    assert result["replacement_authorized"] is False


def test_future_cache_requires_high_priority_review():
    result = classify_inconclusive(
        "cache_future_session"
    )

    assert result["review_priority"] == "high"


def test_report_classification_summary(db):
    with connect(db) as conn:
        upsert_bars(conn, "TEST", bars())

    revised = bars().copy()
    revised.iloc[0, :4] *= 1.01

    report = audit_history(
        db,
        FakeProvider(revised),
        ["TEST", "MISSING"],
        END,
    )

    assert report["classification_counts"] == {
        "cache_missing": 1,
        "material_price_correction": 1,
    }

    assert report["review_priority_counts"] == {
        "high": 2,
    }

    assert report["review_required_symbols"] == [
        "TEST", "MISSING"
    ]

    assert report["retry_required_symbols"] == []

    assert not report["all_histories_match"]

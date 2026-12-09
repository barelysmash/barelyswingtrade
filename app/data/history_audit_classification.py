"""Diagnostic classification of full-history differences.

Classifications are hypotheses, not corporate-action
confirmation or authorization to replace historical data.
"""

from __future__ import annotations

import numpy as np

from app.data.reconciliation import (
    PRICE_COLUMNS,
    detect_split_candidate,
)


MIN_BROAD_ROWS = 5
MIN_BROAD_FRACTION = 0.20

MATERIAL_PRICE_PCT = 0.5

# Diagnostic thresholds only. These do not modify
# reconciliation or trading acceptance tolerances.
RATIO_COHERENCE_TOLERANCE = 0.0005
MIN_BASIS_SHIFT = 0.001


def classify_difference(
    old,
    new,
    *,
    cached_only_count=0,
    provider_only_count=0,
):
    """Classify aligned OHLCV comparison frames."""

    if not old.index.equals(new.index):
        raise ValueError("unaligned_comparison_frames")

    findings = []
    diagnostics = {}

    def add(kind, priority):
        findings.append({
            "classification": kind,
            "priority": priority,
        })

    if provider_only_count:
        add("missing_cached_sessions", "high")

    if cached_only_count:
        add("unexpected_cached_sessions", "high")

    prices = list(PRICE_COLUMNS)

    old_prices = old[prices]
    new_prices = new[prices]

    price_mask = old_prices.ne(
        new_prices
    ).any(axis=1)

    price_rows = int(price_mask.sum())

    volume_rows = int(
        old["volume"].ne(new["volume"]).sum()
    )

    common_rows = len(old)

    fraction = (
        price_rows / common_rows
        if common_rows else 0.0
    )

    diagnostics.update({
        "price_changed_fraction": fraction,
        "price_changed_rows": price_rows,
        "volume_changed_rows": volume_rows,
    })

    if price_rows:
        # Use old/new, matching the existing
        # reconciliation split-ratio convention.
        ratios = (
            old_prices.loc[price_mask]
            .to_numpy(dtype=float)
            /
            new_prices.loc[price_mask]
            .to_numpy(dtype=float)
        )

        if (
            not np.isfinite(ratios).all()
            or np.any(ratios <= 0)
        ):
            add("unclassifiable_price_revision", "high")

        else:
            row_medians = np.median(
                ratios, axis=1
            )

            median = float(np.median(ratios))

            coherent_rows = (
                np.max(
                    np.abs(
                        ratios / row_medians[:, None] - 1
                    ),
                    axis=1,
                )
                <= RATIO_COHERENCE_TOLERANCE
            )

            coherent_fraction = float(
                coherent_rows.mean()
            )

            uniform_ratio = bool(
                np.max(
                    np.abs(ratios / median - 1)
                )
                <= RATIO_COHERENCE_TOLERANCE
            )

            material_rows = int(
                (
                    np.abs(1 / ratios - 1) * 100
                    > MATERIAL_PRICE_PCT
                ).any(axis=1).sum()
            )

            broad = (
                price_rows >= MIN_BROAD_ROWS
                and fraction >= MIN_BROAD_FRACTION
            )

            basis_shift = (
                abs(median - 1) >= MIN_BASIS_SHIFT
            )

            split = (
                detect_split_candidate(median)
                if broad and uniform_ratio and basis_shift
                else None
            )

            diagnostics.update({
                "median_old_to_provider_ratio": median,
                "uniform_price_ratio": uniform_ratio,
                "coherent_price_row_fraction": (
                    coherent_fraction
                ),
                "material_price_rows": material_rows,
                "split_ratio_candidate": split,
                "broad_revision": broad,
            })

            if split is not None:
                add("split_like_basis_revision", "high")

            elif broad and uniform_ratio and basis_shift:
                add("uniform_basis_revision", "high")

            elif (
                broad
                and coherent_fraction >= 0.90
                and basis_shift
            ):
                add("nonuniform_basis_revision", "high")

            elif broad and material_rows:
                add("broad_price_revision", "high")

            elif material_rows:
                add("material_price_correction", "high")

            elif broad:
                add("broad_minor_price_revision", "medium")

            else:
                add("minor_price_correction", "medium")

    if volume_rows:
        add(
            "volume_revision"
            if price_rows
            else "volume_only_revision",
            "medium",
        )

    if not findings:
        add("exact_match", "none")

    ranking = {
        "none": 0,
        "medium": 1,
        "high": 2,
    }

    primary = max(
        findings,
        key=lambda finding: ranking[
            finding["priority"]
        ],
    )

    return {
        "primary_classification": (
            primary["classification"]
        ),
        "review_priority": primary["priority"],
        "findings": findings,
        "classification_diagnostics": diagnostics,
        "cause_confirmed": False,
        "replacement_authorized": False,
    }


def classify_inconclusive(status):
    """Represent an audit that cannot establish parity."""

    priority = (
        "high"
        if status in (
            "cache_invalid",
            "cache_future_session",
            "cache_missing",
        )
        else "retry"
    )

    return {
        "primary_classification": status,
        "review_priority": priority,
        "findings": [{
            "classification": status,
            "priority": priority,
        }],
        "classification_diagnostics": {},
        "cause_confirmed": False,
        "replacement_authorized": False,
    }

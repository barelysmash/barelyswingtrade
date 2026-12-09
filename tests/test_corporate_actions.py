"""Corporate-action normalization regression tests."""

import pytest

from app.data.corporate_actions import (
    CorporateActionError,
    normalize_record,
    normalize_pages,
)


def dividend(**changes):

    return {
        "id": "dividend-001",
        "symbol": "BAC",
        "cusip": "synthetic-cusip",
        "process_date": "2026-12-03",
        "ex_date": "2026-12-04",
        "record_date": "2026-12-04",
        "payable_date": "2026-12-24",
        "rate": 0.32,
        "foreign": False,
        "special": False,
        **changes,
    }


def page(records, token=None, category="cash_dividends"):

    return {
        "corporate_actions": {
            category: records
        },
        "next_page_token": token,
    }


def test_cash_dividend():

    event = normalize_record(
        "cash_dividends", dividend()
    )

    assert event.identity == "alpaca:dividend-001"
    assert event.event_type == "cash_dividend"
    assert event.symbols == ("BAC",)
    assert event.supported_type
    assert event.process_date == "2026-12-03"
    assert event.economic_date == "2026-12-04"

    result = event.as_dict()

    assert result["payload"] == dividend()
    assert result["replacement_authorized"] is False
    assert result["position_adjustment_authorized"] is False


@pytest.mark.parametrize("category", [
    "forward_splits",
    "reverse_splits",
])
def test_split_preserves_original_rates(category):

    record = {
        "id": "split-001",
        "symbol": "TEST",
        "process_date": "2026-12-02",
        "ex_date": "2026-12-03",
        "old_rate": 1,
        "new_rate": 4,
    }

    event = normalize_record(category, record)

    assert event.supported_type
    assert event.symbols == ("TEST",)
    assert event.as_dict()["payload"] == record


def test_merger_extracts_both_symbols():

    record = {
        "id": "merger-001",
        "acquirer_symbol": "NEW",
        "acquiree_symbol": "OLD",
        "process_date": "2026-12-02",
        "effective_date": "2026-12-10",
        "rate": 25.0,
    }

    event = normalize_record("cash_mergers", record)

    assert event.symbols == ("NEW", "OLD")
    assert event.economic_date == "2026-12-10"


def test_spinoff_extracts_both_symbols():

    record = {
        "id": "spinoff-001",
        "source_symbol": "PARENT",
        "new_symbol": "CHILD",
        "process_date": "2026-12-02",
        "ex_date": "2026-12-10",
        "source_rate": 1,
        "new_rate": 0.25,
    }

    event = normalize_record("spin_offs", record)

    assert event.symbols == ("CHILD", "PARENT")


def test_reorganization_extracts_nested_stock_legs():

    event = normalize_record(
        "reorganizations",
        {
            "id": "reorg-001",
            "symbol": "OLD",
            "process_date": "2026-12-02",
            "effective_date": "2026-12-10",
            "stock_movements": [
                {"symbol": "NEW"},
                {"symbol": "ALT"},
            ],
        },
    )

    assert event.symbols == ("ALT", "NEW", "OLD")


def test_unknown_event_preserved_for_review():

    event = normalize_record(
        "future_event_category",
        {
            "id": "unknown-001",
            "symbol": "TEST",
            "process_date": "2026-12-02",
            "new_provider_field": 123,
        },
    )

    assert not event.supported_type
    assert event.event_type == "unknown"
    assert event.economic_date is None

    assert (
        event.as_dict()["payload"]["new_provider_field"]
        == 123
    )


def test_process_date_not_economic_date():

    event = normalize_record(
        "name_changes",
        {
            "id": "name-001",
            "old_symbol": "OLD",
            "new_symbol": "NEW",
            "process_date": "2026-12-02",
        },
    )

    assert event.economic_date is None


def test_fingerprint_independent_of_json_key_order():

    record = dividend()

    reordered = dict(
        reversed(list(record.items()))
    )

    first = normalize_record(
        "cash_dividends", record
    )

    second = normalize_record(
        "cash_dividends", reordered
    )

    assert first.payload_sha256 == second.payload_sha256


def test_revised_terms_change_fingerprint_not_identity():

    first = normalize_record(
        "cash_dividends", dividend()
    )

    second = normalize_record(
        "cash_dividends", dividend(rate=0.33)
    )

    assert first.identity == second.identity
    assert first.payload_sha256 != second.payload_sha256


def test_original_input_mutation_cannot_change_event():

    record = dividend()

    event = normalize_record(
        "cash_dividends", record
    )

    record["rate"] = 999

    assert event.as_dict()["payload"]["rate"] == 0.32


def test_identical_duplicates_collapse():

    events = normalize_pages([
        page([dividend()], "next"),
        page([dividend()]),
    ])

    assert len(events) == 1


def test_conflicting_duplicate_invalidates_retrieval():

    with pytest.raises(
        CorporateActionError,
        match="conflicting_provider_event",
    ):
        normalize_pages([
            page([dividend()], "next"),
            page([dividend(rate=0.33)]),
        ])


def test_conflict_across_categories_rejected():

    record = dividend()

    payload = {
        "corporate_actions": {
            "cash_dividends": [record],
            "stock_dividends": [record],
        },
        "next_page_token": None,
    }

    with pytest.raises(
        CorporateActionError,
        match="conflicting_provider_event",
    ):
        normalize_pages([payload])


def test_incomplete_pagination_rejected():

    with pytest.raises(
        CorporateActionError,
        match="incomplete_pagination",
    ):
        normalize_pages([
            page([dividend()], "next")
        ])


def test_pagination_cycle_rejected():

    with pytest.raises(
        CorporateActionError,
        match="pagination_cycle",
    ):
        normalize_pages([
            page([dividend()], "repeat"),
            page([dividend()], "repeat"),
            page([]),
        ])


def test_extra_page_rejected():

    with pytest.raises(
        CorporateActionError,
        match="unexpected_extra_page",
    ):
        normalize_pages([
            page([dividend()]),
            page([]),
        ])


def test_empty_complete_response():

    assert normalize_pages([{
        "corporate_actions": {},
        "next_page_token": None,
    }]) == ()


@pytest.mark.parametrize("changes,reason", [
    ({"id": None}, "invalid_provider_event_id"),
    ({"symbol": None}, "missing_affected_symbols"),
    ({"symbol": "BAD SYMBOL"}, "invalid_affected_symbol"),
    ({"process_date": None}, "missing_process_date"),
    ({"process_date": "20261203"}, "noncanonical_process_date"),
    ({"ex_date": "2026-02-30"}, "invalid_ex_date"),
    ({"ex_date": None}, "missing_ex_date"),
    ({"rate": float("nan")}, "invalid_event_payload"),
])
def test_invalid_records_rejected(changes, reason):

    with pytest.raises(
        CorporateActionError,
        match=reason,
    ):
        normalize_record(
            "cash_dividends",
            dividend(**changes),
        )


def test_missing_pagination_state_rejected():

    with pytest.raises(
        CorporateActionError,
        match="missing_pagination_state",
    ):
        normalize_pages([{
            "corporate_actions": {},
        }])

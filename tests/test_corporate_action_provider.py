"""Corporate-action transport and evidence regression tests."""

import copy
import json

from datetime import date, datetime, timezone

import pytest

from app.data.corporate_actions import (
    CorporateActionError,
)

from app.data.corporate_action_provider import (
    MAX_RESPONSE_BYTES,
    RetrievalError,
    RetryablePageError,
    archive_and_ingest,
    archive_batch,
    discovery_window,
    retrieve,
    validate_batch,
)

from tests.test_corporate_actions import dividend, page


CLOCK = datetime(
    2026, 12, 9, 12,
    tzinfo=timezone.utc,
)

START = date(2026, 10, 1)
END = date(2027, 1, 1)


def body(payload):

    return json.dumps(
        payload,
        allow_nan=False,
    ).encode()


class Transport:

    def __init__(self, *responses):

        self.responses = list(responses)
        self.calls = []

    def __call__(self, params):

        self.calls.append(params)

        assert self.responses

        response = self.responses.pop(0)

        if isinstance(response, Exception):
            raise response

        return response


def run(transport, **kwargs):

    return retrieve(
        transport,
        kwargs.pop("symbols", ["BAC"]),
        kwargs.pop("start", START),
        kwargs.pop("end", END),
        now=CLOCK,
        sleep=kwargs.pop("sleep", lambda _: None),
        **kwargs,
    )


def fixture_batch():

    return run(Transport(
        body(page([dividend()]))
    ))


def test_single_page_complete():

    transport = Transport(
        body(page([dividend()]))
    )

    batch = run(transport)

    pages, events = validate_batch(batch)

    assert len(pages) == 1
    assert len(events) == 1

    assert batch["pagination_complete"]
    assert batch["pages"][0]["attempts"] == 1
    assert "page_token" not in transport.calls[0]


def test_pagination_uses_returned_token():

    transport = Transport(
        body(page([dividend()], "next")),
        body(page([dividend(id="second")])),
    )

    batch = run(transport)

    assert len(batch["pages"]) == 2

    assert transport.calls[1]["page_token"] == "next"

    assert batch["pages"][1][
        "request_token_sha256"
    ] is not None

    assert len(validate_batch(batch)[1]) == 2


def test_pagination_cycle_rejected():

    transport = Transport(
        body(page([], "repeat")),
        body(page([], "repeat")),
    )

    with pytest.raises(
        RetrievalError,
        match="pagination_cycle",
    ):
        run(transport)


def test_page_budget_exhaustion_rejected():

    transport = Transport(
        body(page([], "next"))
    )

    with pytest.raises(
        RetrievalError,
        match="page_budget_exhausted",
    ):
        run(transport, max_pages=1)


def test_retry_preserves_query():

    delays = []

    transport = Transport(
        RetryablePageError(retry_after="3"),
        body(page([dividend()])),
    )

    batch = run(
        transport, sleep=delays.append
    )

    assert delays == [3]
    assert transport.calls[0] == transport.calls[1]
    assert batch["pages"][0]["attempts"] == 2


def test_retry_exhaustion():

    transport = Transport(
        RetryablePageError(),
        RetryablePageError(),
        RetryablePageError(),
    )

    with pytest.raises(
        RetrievalError,
        match="provider_retries_exhausted",
    ):
        run(transport)

    assert len(transport.calls) == 3


def test_excessive_retry_after_rejected():

    transport = Transport(
        RetryablePageError(retry_after="300")
    )

    with pytest.raises(
        RetrievalError,
        match="retry_delay_exceeds_budget",
    ):
        run(transport)

    assert len(transport.calls) == 1


def test_nonretryable_error_not_retried():

    transport = Transport(
        RetrievalError("provider_http_401")
    )

    with pytest.raises(
        RetrievalError,
        match="provider_http_401",
    ):
        run(transport)

    assert len(transport.calls) == 1


def test_oversized_response_rejected():

    with pytest.raises(
        RetrievalError,
        match="response_too_large",
    ):
        run(Transport(
            b"x" * (MAX_RESPONSE_BYTES + 1)
        ))


def test_invalid_json_rejected():

    with pytest.raises(
        RetrievalError,
        match="invalid_provider_json",
    ):
        run(Transport(b"invalid json"))


def test_conflicting_provider_events_rejected():

    transport = Transport(
        body(page([dividend()], "next")),
        body(page([dividend(rate=0.33)])),
    )

    with pytest.raises(
        CorporateActionError,
        match="conflicting_provider_event",
    ):
        run(transport)


def test_unrequested_symbol_rejected():

    transport = Transport(
        body(page([dividend(symbol="UNH")]))
    )

    with pytest.raises(
        RetrievalError,
        match="event_outside_symbol_scope",
    ):
        run(transport)


def test_outside_process_window_rejected():

    transport = Transport(body(page([
        dividend(process_date="2026-09-01")
    ])))

    with pytest.raises(
        RetrievalError,
        match="event_outside_process_window",
    ):
        run(transport)


def test_economic_date_may_precede_query_window():

    transport = Transport(body(page([
        dividend(ex_date="2026-09-01")
    ])))

    batch = run(transport)

    assert len(validate_batch(batch)[1]) == 1


def test_duplicate_scope_rejected_before_request():

    transport = Transport()

    with pytest.raises(
        RetrievalError,
        match="duplicate_retrieval_symbol",
    ):
        run(transport, symbols=["BAC", "bac"])

    assert transport.calls == []


def test_empty_complete_retrieval():

    batch = run(Transport(body(page([]))))

    assert validate_batch(batch)[1] == ()


def test_response_fingerprint_verification():

    batch = fixture_batch()

    altered = copy.deepcopy(batch)

    altered["pages"][0]["response_sha256"] = "0" * 64

    with pytest.raises(
        RetrievalError,
        match="response_evidence_mismatch",
    ):
        validate_batch(altered)


def test_token_chain_verification():

    batch = fixture_batch()

    batch["pages"][0]["request_token_sha256"] = "bad"

    with pytest.raises(
        RetrievalError,
        match="page_token_chain_mismatch",
    ):
        validate_batch(batch)


def test_query_provenance_verification():

    batch = fixture_batch()

    batch["query"]["symbols"] = "UNH"

    with pytest.raises(
        RetrievalError,
        match="query_provenance_mismatch",
    ):
        validate_batch(batch)


def test_incomplete_batch_cannot_create_registry(
    tmp_path,
):

    batch = fixture_batch()

    batch["pagination_complete"] = False

    registry = tmp_path / "actions.db"
    archive = tmp_path / "archives"

    with pytest.raises(RetrievalError):
        archive_and_ingest(
            registry,
            archive,
            batch,
            source="synthetic",
        )

    assert not registry.exists()
    assert not archive.exists()


def test_archive_and_registry_replay(tmp_path):

    batch = fixture_batch()

    registry = tmp_path / "actions.db"
    archive = tmp_path / "archives"

    first = archive_and_ingest(
        registry,
        archive,
        batch,
        source="synthetic",
    )

    assert first["new_events"] == 1

    second = archive_and_ingest(
        registry,
        archive,
        batch,
        source="synthetic",
    )

    assert second["idempotent_replay"]

    assert first["archive_sha256"] == (
        second["archive_sha256"]
    )

    assert len(list(archive.glob("*.json"))) == 1


def test_archive_cannot_be_overwritten(tmp_path):

    batch = fixture_batch()

    path = archive_batch(tmp_path, batch)

    original = path.read_bytes()

    changed = copy.deepcopy(batch)

    changed["finished_at"] = (
        "2026-12-10T12:00:00.000000+00:00"
    )

    with pytest.raises(
        RetrievalError,
        match="conflicting_evidence_archive",
    ):
        archive_batch(tmp_path, changed)

    assert path.read_bytes() == original


def test_discovery_window():

    assert discovery_window(CLOCK) == (
        date(2026, 9, 10),
        date(2027, 1, 8),
    )

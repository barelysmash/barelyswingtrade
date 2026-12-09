"""Bounded corporate-action market-data retrieval.

Only complete, validated retrievals may enter the event
registry. No trading or account endpoints are used.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import time
import uuid

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    Request,
    build_opener,
    HTTPRedirectHandler,
)
from zoneinfo import ZoneInfo

from app.data.corporate_actions import (
    canonical_json,
    normalize_page,
    normalize_pages,
)

from app.data.corporate_action_store import (
    ingest_pages,
    utc_timestamp,
)


ENDPOINT = (
    "https://data.alpaca.markets/v1/corporate-actions"
)

LOOKBACK_DAYS = 90
FORWARD_DAYS = 30

MAX_SYMBOLS = 100
MAX_PAGES = 20
PAGE_SIZE = 100
MAX_ATTEMPTS = 3
MAX_RESPONSE_BYTES = 2 * 1024 * 1024

REQUEST_TIMEOUT = 20
MAX_RETRY_DELAY = 30

TICKER_PATTERN = re.compile(
    r"[A-Z0-9][A-Z0-9./-]{0,31}"
)


class RetrievalError(RuntimeError):
    pass


class RetryablePageError(RetrievalError):

    def __init__(self, retry_after=None):
        super().__init__("retryable_provider_failure")
        self.retry_after = retry_after


class RejectRedirects(HTTPRedirectHandler):

    def redirect_request(
        self, req, fp, code, msg, headers, newurl
    ):
        return None


def sha256(body):
    return hashlib.sha256(body).hexdigest()


def token_digest(token):
    if token is None:
        return None

    return sha256(token.encode("utf-8"))


def discovery_window(now):

    if now.tzinfo is None or now.utcoffset() is None:
        raise RetrievalError(
            "timezone_aware_clock_required"
        )

    today = now.astimezone(
        ZoneInfo("America/New_York")
    ).date()

    return (
        today - timedelta(days=LOOKBACK_DAYS),
        today + timedelta(days=FORWARD_DAYS),
    )


def normalize_scope(symbols):

    normalized = []

    for symbol in symbols:

        if not isinstance(symbol, str):
            raise RetrievalError("invalid_symbol")

        ticker = symbol.strip().upper()

        if not TICKER_PATTERN.fullmatch(ticker):
            raise RetrievalError("invalid_symbol")

        normalized.append(ticker)

    if not normalized:
        raise RetrievalError("empty_retrieval_scope")

    if len(normalized) > MAX_SYMBOLS:
        raise RetrievalError("symbol_limit_exceeded")

    if len(normalized) != len(set(normalized)):
        raise RetrievalError("duplicate_retrieval_symbol")

    return tuple(sorted(normalized))


def validate_window(start, end):

    if (
        type(start) is not date
        or type(end) is not date
        or start > end
        or (end - start).days > 366
    ):
        raise RetrievalError("invalid_retrieval_window")


class AlpacaCorporateActionTransport:
    """Credential-bound GET requests to one fixed endpoint."""

    def __init__(self, key, secret):

        if not key or not secret:
            raise RetrievalError(
                "provider_credentials_unavailable"
            )

        self._key = key
        self._secret = secret
        self._opener = build_opener(
            RejectRedirects()
        )

    def __call__(self, params):

        request = Request(
            ENDPOINT + "?" + urlencode(params),
            headers={
                "APCA-API-KEY-ID": self._key,
                "APCA-API-SECRET-KEY": self._secret,
                "Accept": "application/json",
            },
            method="GET",
        )

        try:
            with self._opener.open(
                request,
                timeout=REQUEST_TIMEOUT,
            ) as response:

                if response.status != 200:
                    raise RetrievalError(
                        "unexpected_http_status"
                    )

                body = response.read(
                    MAX_RESPONSE_BYTES + 1
                )

        except HTTPError as exc:

            status = exc.code

            retry_after = exc.headers.get(
                "Retry-After"
            ) if exc.headers else None

            exc.close()

            if status in (
                408, 429, 500, 502, 503, 504
            ):
                raise RetryablePageError(
                    retry_after=retry_after
                ) from None

            raise RetrievalError(
                f"provider_http_{status}"
            ) from None

        except (
            URLError,
            TimeoutError,
            ConnectionError,
        ):
            raise RetryablePageError() from None

        if len(body) > MAX_RESPONSE_BYTES:
            raise RetrievalError("response_too_large")

        return body


def request_with_retry(
    transport,
    params,
    *,
    sleep=time.sleep,
):

    for attempt in range(1, MAX_ATTEMPTS + 1):

        try:
            body = transport(dict(params))

            if not isinstance(body, bytes):
                raise RetrievalError(
                    "invalid_transport_response"
                )

            if len(body) > MAX_RESPONSE_BYTES:
                raise RetrievalError(
                    "response_too_large"
                )

            return body, attempt

        except RetryablePageError as exc:

            if attempt == MAX_ATTEMPTS:
                raise RetrievalError(
                    "provider_retries_exhausted"
                ) from None

            delay = float(2 ** (attempt - 1))

            if exc.retry_after is not None:

                try:
                    retry_after = int(exc.retry_after)
                except (TypeError, ValueError):
                    raise RetrievalError(
                        "unsupported_retry_after"
                    ) from None

                if not 0 <= retry_after <= MAX_RETRY_DELAY:
                    raise RetrievalError(
                        "retry_delay_exceeds_budget"
                    ) from None

                delay = max(delay, retry_after)

            sleep(delay)

    raise RetrievalError("provider_retries_exhausted")


def parse_body(body):

    try:
        return json.loads(body)
    except (ValueError, UnicodeError):
        raise RetrievalError(
            "invalid_provider_json"
        ) from None


def retrieve(
    transport,
    symbols,
    start,
    end,
    *,
    now=None,
    sleep=time.sleep,
    max_pages=MAX_PAGES,
):

    symbols = normalize_scope(symbols)
    validate_window(start, end)

    if not 1 <= max_pages <= MAX_PAGES:
        raise RetrievalError("invalid_page_budget")

    observed = now or datetime.now(timezone.utc)

    observed_at = utc_timestamp(observed)

    query = {
        "symbols": ",".join(symbols),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "limit": PAGE_SIZE,
        "sort": "asc",
    }

    pages = []
    token = None
    seen_tokens = set()

    for number in range(1, max_pages + 1):

        params = dict(query)

        if token is not None:
            params["page_token"] = token

        body, attempts = request_with_retry(
            transport,
            params,
            sleep=sleep,
        )

        payload = parse_body(body)

        _, next_token = normalize_page(payload)

        pages.append({
            "page": number,
            "attempts": attempts,
            "request_token_sha256": (
                token_digest(token)
            ),
            "response_sha256": sha256(body),
            "response_bytes": len(body),
            "response_base64": (
                base64.b64encode(body).decode("ascii")
            ),
        })

        if next_token is None:

            batch = {
                "schema_version": 1,
                "provider": "alpaca",
                "endpoint": ENDPOINT,
                "run_id": uuid.uuid4().hex,
                "observed_at": observed_at,
                "finished_at": utc_timestamp(
                    datetime.now(timezone.utc)
                ),
                "symbols": list(symbols),
                "query": query,
                "pagination_complete": True,
                "pages": pages,
            }

            validate_batch(batch)

            return batch

        if next_token in seen_tokens:
            raise RetrievalError("pagination_cycle")

        seen_tokens.add(next_token)
        token = next_token

    raise RetrievalError("page_budget_exhausted")


def validate_batch(batch):
    """Revalidate archived evidence before registry ingestion."""

    if (
        batch.get("schema_version") != 1
        or batch.get("provider") != "alpaca"
        or batch.get("endpoint") != ENDPOINT
        or batch.get("pagination_complete") is not True
    ):
        raise RetrievalError(
            "invalid_retrieval_provenance"
        )

    if not re.fullmatch(
        r"[0-9a-f]{32}",
        batch["run_id"],
    ):
        raise RetrievalError("invalid_retrieval_id")

    utc_timestamp(
        datetime.fromisoformat(batch["observed_at"])
    )

    symbols = normalize_scope(batch["symbols"])

    query = batch["query"]

    start = date.fromisoformat(query["start"])
    end = date.fromisoformat(query["end"])

    validate_window(start, end)

    expected_query = {
        "symbols": ",".join(symbols),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "limit": PAGE_SIZE,
        "sort": "asc",
    }

    if query != expected_query:
        raise RetrievalError("query_provenance_mismatch")

    if not 1 <= len(batch["pages"]) <= MAX_PAGES:
        raise RetrievalError("invalid_page_count")

    pages = []
    token = None

    for number, entry in enumerate(
        batch["pages"], start=1
    ):

        if entry["page"] != number:
            raise RetrievalError("page_sequence_mismatch")

        if not 1 <= entry["attempts"] <= MAX_ATTEMPTS:
            raise RetrievalError("invalid_attempt_count")

        if entry["request_token_sha256"] != (
            token_digest(token)
        ):
            raise RetrievalError("page_token_chain_mismatch")

        try:
            body = base64.b64decode(
                entry["response_base64"],
                validate=True,
            )
        except (ValueError, TypeError):
            raise RetrievalError(
                "invalid_response_encoding"
            ) from None

        if (
            len(body) > MAX_RESPONSE_BYTES
            or len(body) != entry["response_bytes"]
            or sha256(body) != entry["response_sha256"]
        ):
            raise RetrievalError(
                "response_evidence_mismatch"
            )

        payload = parse_body(body)

        _, token = normalize_page(payload)

        pages.append(payload)

    events = normalize_pages(pages)

    requested = set(symbols)

    for event in events:

        process_date = date.fromisoformat(
            event.process_date
        )

        if not start <= process_date <= end:
            raise RetrievalError(
                "event_outside_process_window"
            )

        if requested.isdisjoint(event.symbols):
            raise RetrievalError(
                "event_outside_symbol_scope"
            )

    return tuple(pages), events


def archive_batch(directory, batch):
    """Atomically publish a non-overwriting evidence archive."""

    validate_batch(batch)

    directory = Path(directory).resolve()

    directory.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    path = directory / (
        f"corporate-actions-{batch['run_id']}.json"
    )

    content = (
        canonical_json(batch) + "\n"
    ).encode("utf-8")

    fd, temporary = tempfile.mkstemp(
        prefix=".corporate-actions-",
        suffix=".tmp",
        dir=directory,
    )

    try:
        with os.fdopen(fd, "wb") as handle:

            handle.write(content)
            handle.flush()

            os.fsync(handle.fileno())

        try:
            # Atomic publication without overwriting
            # any existing evidence.
            os.link(temporary, path)

        except FileExistsError:

            if (
                path.is_symlink()
                or not path.is_file()
                or path.read_bytes() != content
            ):
                raise RetrievalError(
                    "conflicting_evidence_archive"
                ) from None

        directory_fd = os.open(
            directory,
            os.O_RDONLY | os.O_DIRECTORY,
        )

        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    finally:
        os.unlink(temporary)

    return path


def archive_and_ingest(
    registry_path,
    archive_directory,
    batch,
    *,
    source,
):
    """Retain evidence before attempting registry persistence."""

    pages, events = validate_batch(batch)

    archive = archive_batch(
        archive_directory, batch
    )

    result = ingest_pages(
        registry_path,
        pages,
        run_id=batch["run_id"],
        observed_at=datetime.fromisoformat(
            batch["observed_at"]
        ),
        source=source,
    )

    return {
        **result,
        "archive_path": str(archive),
        "archive_sha256": sha256(
            archive.read_bytes()
        ),
        "normalized_events": len(events),
        "pagination_complete": True,
    }

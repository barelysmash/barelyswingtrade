"""Normalize corporate-action market-data evidence.

No account operations, historical replacements, position
adjustments, or trading decisions are authorized here.
"""

from __future__ import annotations

import hashlib
import json

from dataclasses import asdict, dataclass
from datetime import date


PROVIDER = "alpaca"

EVENT_TYPES = {
    "reverse_splits": "reverse_split",
    "forward_splits": "forward_split",
    "unit_splits": "unit_split",
    "cash_dividends": "cash_dividend",
    "stock_dividends": "stock_dividend",
    "spin_offs": "spin_off",
    "cash_mergers": "cash_merger",
    "stock_mergers": "stock_merger",
    "stock_and_cash_mergers": "stock_and_cash_merger",
    "redemptions": "redemption",
    "name_changes": "name_change",
    "worthless_removals": "worthless_removal",
    "rights_distributions": "rights_distribution",
    "partial_calls": "partial_call",
    "reorganizations": "reorganization",
    "capital_gains_distributions": (
        "capital_gains_distribution"
    ),
}


class CorporateActionError(ValueError):
    pass


@dataclass(frozen=True)
class CorporateAction:

    provider: str
    provider_id: str
    category: str
    event_type: str
    supported_type: bool
    symbols: tuple[str, ...]
    process_date: str
    ex_date: str | None
    effective_date: str | None
    record_date: str | None
    payable_date: str | None
    payload_sha256: str
    payload_json: str

    @property
    def identity(self):
        return self.provider + ":" + self.provider_id

    @property
    def economic_date(self):
        # Never substitute process date for an unknown
        # economic event date.
        return self.effective_date or self.ex_date

    def as_dict(self):
        result = asdict(self)

        result["identity"] = self.identity
        result["economic_date"] = self.economic_date
        result["symbols"] = list(self.symbols)

        result["payload"] = json.loads(
            result.pop("payload_json")
        )

        result["replacement_authorized"] = False
        result["position_adjustment_authorized"] = False

        return result


def canonical_json(value):

    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def parse_date_field(record, field, *, required=False):

    value = record.get(field)

    if value is None or value == "":

        if required:
            raise CorporateActionError(
                "missing_" + field
            )

        return None

    if not isinstance(value, str):
        raise CorporateActionError(
            "invalid_" + field
        )

    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise CorporateActionError(
            "invalid_" + field
        ) from exc

    if parsed.isoformat() != value:
        raise CorporateActionError(
            "noncanonical_" + field
        )

    return value


def affected_symbols(record):
    """Extract primary symbols and related security legs."""

    symbols = set()

    def walk(value):

        if isinstance(value, dict):

            for key, item in value.items():

                if (
                    key == "symbol"
                    or key.endswith("_symbol")
                ):

                    if item is None or item == "":
                        continue

                    if not isinstance(item, str):
                        raise CorporateActionError(
                            "invalid_symbol_field"
                        )

                    ticker = item.strip().upper()

                    if (
                        not ticker
                        or len(ticker) > 32
                        or any(
                            char.isspace()
                            or not char.isprintable()
                            for char in ticker
                        )
                    ):
                        raise CorporateActionError(
                            "invalid_affected_symbol"
                        )

                    symbols.add(ticker)

                elif isinstance(item, (dict, list)):
                    walk(item)

        elif isinstance(value, list):

            for item in value:
                walk(item)

    walk(record)

    if not symbols:
        raise CorporateActionError(
            "missing_affected_symbols"
        )

    return tuple(sorted(symbols))


def normalize_record(category, record):

    if not isinstance(category, str) or not category:
        raise CorporateActionError(
            "invalid_event_category"
        )

    if not isinstance(record, dict):
        raise CorporateActionError(
            "invalid_event_record"
        )

    provider_id = record.get("id")

    if (
        not isinstance(provider_id, str)
        or not provider_id
        or len(provider_id) > 128
        or provider_id != provider_id.strip()
        or any(
            c.isspace() or not c.isprintable()
            for c in provider_id
        )
    ):
        raise CorporateActionError(
            "invalid_provider_event_id"
        )

    try:
        payload = canonical_json(record)

        digest = hashlib.sha256(
            canonical_json({
                "category": category,
                "record": record,
            }).encode("utf-8")
        ).hexdigest()

    except (TypeError, ValueError) as exc:
        raise CorporateActionError(
            "invalid_event_payload"
        ) from exc

    supported = category in EVENT_TYPES

    process_date = parse_date_field(
        record,
        "process_date",
        required=True,
    )

    ex_date = parse_date_field(
        record, "ex_date"
    )

    effective_date = parse_date_field(
        record, "effective_date"
    )

    if category in (
        "forward_splits",
        "reverse_splits",
        "cash_dividends",
        "stock_dividends",
        "spin_offs",
    ) and ex_date is None:

        raise CorporateActionError(
            "missing_ex_date"
        )

    return CorporateAction(
        provider=PROVIDER,
        provider_id=provider_id,
        category=category,
        event_type=EVENT_TYPES.get(
            category,
            "unknown",
        ),
        supported_type=supported,
        symbols=affected_symbols(record),
        process_date=process_date,
        ex_date=ex_date,
        effective_date=effective_date,
        record_date=parse_date_field(
            record, "record_date"
        ),
        payable_date=parse_date_field(
            record, "payable_date"
        ),
        payload_sha256=digest,
        payload_json=payload,
    )


def normalize_page(payload):
    """Return normalized records and an opaque next-page token."""

    if not isinstance(payload, dict):
        raise CorporateActionError(
            "invalid_provider_response"
        )

    groups = payload.get("corporate_actions")

    if not isinstance(groups, dict):
        raise CorporateActionError(
            "invalid_corporate_action_groups"
        )

    if "next_page_token" not in payload:
        raise CorporateActionError(
            "missing_pagination_state"
        )

    token = payload["next_page_token"]

    if token is not None and (
        not isinstance(token, str)
        or not token
    ):
        raise CorporateActionError(
            "invalid_page_token"
        )

    events = []

    for category, records in groups.items():

        if not isinstance(records, list):
            raise CorporateActionError(
                "invalid_event_group"
            )

        for record in records:
            events.append(
                normalize_record(category, record)
            )

    return tuple(events), token


def normalize_pages(pages):
    """Require a complete, nonconflicting paginated retrieval."""

    pages = tuple(pages)

    if not pages:
        raise CorporateActionError(
            "missing_provider_pages"
        )

    unique = {}
    tokens = set()

    for index, page in enumerate(pages):

        events, token = normalize_page(page)

        last = index == len(pages) - 1

        if last and token is not None:
            raise CorporateActionError(
                "incomplete_pagination"
            )

        if not last and token is None:
            raise CorporateActionError(
                "unexpected_extra_page"
            )

        if token is not None:

            if token in tokens:
                raise CorporateActionError(
                    "pagination_cycle"
                )

            tokens.add(token)

        for event in events:

            previous = unique.get(event.identity)

            if previous is not None:

                if (
                    previous.payload_sha256
                    != event.payload_sha256
                ):
                    raise CorporateActionError(
                        "conflicting_provider_event"
                    )

                continue

            unique[event.identity] = event

    return tuple(sorted(
        unique.values(),
        key=lambda event: (
            event.process_date,
            event.identity,
        ),
    ))

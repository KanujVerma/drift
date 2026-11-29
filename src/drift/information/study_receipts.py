"""Offline consistency checks for supplied trade-response bytes.

No network request, provider authentication, retention or execution is done here.
Caller-supplied response bytes and timestamps are not authenticated receipts.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

from drift.information.decision import _book
from drift.information.study_costs import _canonical_trade_time, quote_recorded_trade
from drift.manager.book import packet_through
from drift.prospective.trade_identity import canonical_trade_id

_MAX_BODY = 8_000_000


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in supplied response")
        result[key] = value
    return result


def _invalid_number(value: str) -> object:
    raise ValueError(f"non-finite JSON number: {value}")


def quote_from_trade_receipt(
    book_path: Path,
    proposal_id: UUID,
    evidence_id: str,
    as_of: datetime,
    basis_points: int,
    *,
    body: bytes,
    received_at: datetime,
    feed: Literal["iex", "sip"],
) -> dict[str, object]:
    """Check a quoted observation against supplied bytes without retaining them."""
    if feed not in ("iex", "sip"):
        raise ValueError("unsupported trade feed")
    if not isinstance(body, bytes) or not body or len(body) > _MAX_BODY:
        raise ValueError("invalid supplied response body")
    if received_at.tzinfo is None or received_at.utcoffset() is None:
        raise ValueError("timezone-aware receipt time required")
    quote = quote_recorded_trade(
        book_path, proposal_id, evidence_id, as_of, basis_points
    )
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    if events[-1].event_hash != quote["book_head"]:
        raise ValueError("book changed while checking supplied response")
    packet = packet_through(events, until=as_of)
    observations = [item for item in packet.evidence if item.evidence_id == evidence_id]
    if len(observations) != 1:
        raise ValueError("one recorded observation required")
    item = observations[0]
    if (
        item.source_label != f"alpaca-trades-v2-{feed}"
        or item.available_at != received_at
        or item.available_at > as_of
        or item.price is None
    ):
        raise ValueError("supplied receipt metadata does not match the observation")
    try:
        payload = json.loads(
            body,
            parse_float=Decimal,
            parse_constant=_invalid_number,
            object_pairs_hook=_unique_object,
        )
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("invalid supplied trade response") from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid supplied trade response")
    groups, next_token = payload.get("trades"), payload.get("next_page_token")
    if (
        not isinstance(groups, dict)
        or set(groups) != {item.symbol}
        or not isinstance(groups[item.symbol], list)
        or "next_page_token" not in payload
        or (
            next_token is not None
            and (not isinstance(next_token, str) or not next_token)
        )
    ):
        raise ValueError("invalid supplied trade response page")
    matches: list[tuple[dict[str, object], datetime, Decimal]] = []
    for row in groups[item.symbol]:
        if not isinstance(row, dict):
            raise ValueError("malformed supplied trade row")
        stamp, exchange, trade_id, size = (
            row.get("t"),
            row.get("x"),
            row.get("i"),
            row.get("s"),
        )
        price, conditions = row.get("p"), row.get("c")
        if (
            not isinstance(stamp, str)
            or not isinstance(exchange, str)
            or type(trade_id) is not int
            or type(size) is not int
            or size <= 0
            or type(price) not in (int, Decimal)
            or not isinstance(conditions, list)
            or any(not isinstance(condition, str) for condition in conditions)
        ):
            raise ValueError("malformed supplied trade row")
        try:
            source_id = canonical_trade_id(feed, item.symbol, stamp, exchange, trade_id)
            observed, submicroseconds = _canonical_trade_time(source_id)
            amount = Decimal(cast(int | Decimal, price))
        except (ValueError, ArithmeticError, OverflowError) as exc:
            raise ValueError("malformed supplied trade row") from exc
        if (
            observed.tzinfo is None
            or observed.utcoffset() is None
            or observed > received_at
            or (observed == received_at and submicroseconds > 0)
            or not amount.is_finite()
            or amount <= 0
        ):
            raise ValueError("invalid supplied trade time or price")
        if source_id == evidence_id:
            matches.append((row, observed, amount))
    if len(matches) != 1:
        raise ValueError("supplied response does not contain one matching trade")
    row, observed, amount = matches[0]
    if (
        observed != item.observed_at
        or amount != Decimal(item.price)
        or row.get("c") not in ([], ["@"])
        or "u" in row
    ):
        raise ValueError("supplied trade does not match the recorded observation")
    limits = quote.get("limitations")
    if not isinstance(limits, list):
        raise ValueError("invalid quote limitations")
    if ledger.verified_events()[-1].event_hash != quote["book_head"]:
        raise ValueError("book changed while checking supplied response")
    quote["body_sha256"] = hashlib.sha256(body).hexdigest()
    quote["receipt_at"] = received_at.isoformat()
    quote["receipt_status"] = "caller_supplied_bytes_consistent"
    quote["limitations"] = limits + [
        "Response bytes and receipt time are caller supplied; provider origin and "
        "transport are not authenticated.",
        "Response bytes are not retained here; authorized retention is unverified.",
        "Request coverage, pagination completeness, earlier trades and corrections "
        "outside this page are not verified.",
        "The recorded observation time has microsecond precision; the trade "
        "identifier retains nanosecond precision.",
    ]
    return quote

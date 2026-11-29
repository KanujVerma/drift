"""Offline price-only projection; not yet a model-ready study review.

The projection omits free text and retains only structured own-book state and
decision history. The offline review supports an unused study book only. Neither
authenticates data or establishes a matched comparison; no model request is made.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

from drift.domain.events import AuditEvent
from drift.information.decision import _book
from drift.manager.book import (
    INFORMATION_COST_CONFIG,
    INFORMATION_REVIEW,
    INGEST,
    MARK,
    OPENED,
    Json,
    append_manager_event,
    packet_through,
    replay,
    thaw,
)
from drift.manager.models import INFORMATION_POST_CLOSE, parse_money
from drift.manager.service import (
    _invalidated_trade_ids,
    _require_study_isolation,
    _study_review_session,
)
from drift.prospective.trade_identity import normalize_trade_id
from drift.serialization.canonical import content_hash


def _project_price_context(
    book_path: Path, cutoff: datetime
) -> tuple[dict[str, object], dict[str, str], str]:
    """Return public fields, a private citation map and the observed ledger head."""
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("timezone-aware study cutoff required")
    cutoff = cutoff.astimezone(UTC)
    ledger, manager = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, *_ = replay(events)
    _require_study_isolation(mandate, ledger.path)
    if (
        events[0].timestamp != packet.sessions[0].opened_at
        or events[0].timestamp > cutoff
    ):
        raise ValueError("invalid or future opening event")
    if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
        raise ValueError("isolated study mandate required")
    if _study_review_session(packet, mandate, cutoff, ledger.path) is None:
        raise ValueError("declared study cutoff required")
    visible_packet = packet_through(events, until=cutoff)
    context = manager.context(cutoff)
    if not isinstance(context, dict):
        raise ValueError("invalid portfolio evidence")
    raw_book = context.get("book")
    if not isinstance(raw_book, dict):
        raise ValueError("invalid portfolio book")
    cash = raw_book.get("cash")
    holdings = raw_book.get("holdings")
    if not isinstance(cash, str) or not isinstance(holdings, list):
        raise ValueError("portfolio state is unavailable")
    parse_money(cash)
    symbols = {instrument.symbol for instrument in packet.instruments}
    safe_holdings = []
    for holding in holdings:
        if not isinstance(holding, dict):
            raise ValueError("invalid holding")
        symbol, quantity, basis = (
            holding.get("symbol"),
            holding.get("quantity"),
            holding.get("cost_basis"),
        )
        if (
            not isinstance(symbol, str)
            or symbol not in symbols
            or not isinstance(quantity, int)
            or isinstance(quantity, bool)
            or quantity < 0
            or (basis is not None and not isinstance(basis, str))
        ):
            raise ValueError("invalid holding")
        if isinstance(basis, str):
            parse_money(basis)
        safe_holdings.append(
            {"symbol": symbol, "quantity": quantity, "cost_basis": basis}
        )
    raw_decisions = context.get("decisions")
    if not isinstance(raw_decisions, list):
        raise ValueError("invalid decision history")
    decisions = []
    for decision in raw_decisions:
        if not isinstance(decision, dict):
            raise ValueError("invalid decision history")
        action, symbol, status, stamp = (
            decision.get("action"),
            decision.get("symbol"),
            decision.get("status"),
            decision.get("as_of"),
        )
        if (
            action not in ("buy", "sell", "hold")
            or not isinstance(symbol, str)
            or symbol not in symbols
            or status
            not in (
                "accepted",
                "rejected",
                "escalated",
                "expired",
                "invalidated",
                "unavailable",
            )
            or not isinstance(stamp, str)
        ):
            raise ValueError("invalid decision history")
        try:
            when = datetime.fromisoformat(stamp)
        except ValueError:
            raise ValueError("invalid decision history") from None
        if when.tzinfo is None or when.utcoffset() is None or when > cutoff:
            raise ValueError("invalid decision history")
        decisions.append(
            {
                "action": action,
                "symbol": symbol,
                "status": status,
                "as_of": when.astimezone(UTC).isoformat(),
            }
        )
    evidence = context.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError("invalid portfolio evidence")
    allowed = {
        item.get("evidence_id")
        for item in evidence
        if isinstance(item, dict) and item.get("kind") == "observation"
    }
    prices = []
    citation_map = {}
    for item in visible_packet.evidence:
        if (
            item.kind != "observation"
            or item.observed_at > cutoff
            or item.available_at > cutoff
            or item.evidence_id not in allowed
        ):
            continue
        row = {
            "symbol": item.symbol,
            "price": item.price,
            "role": item.price_role,
            "observed_at": item.observed_at.isoformat(),
            "available_at": item.available_at.isoformat(),
        }
        identifier = content_hash(row)
        prices.append({"id": identifier, **row})
        citation_map[identifier] = item.evidence_id
    if len({row["id"] for row in prices}) != len(prices):
        raise ValueError("ambiguous duplicate price observations")
    if ledger.verified_events()[-1].event_hash != events[-1].event_hash:
        raise ValueError("book changed while constructing price view")
    return (
        {
            "as_of": cutoff.isoformat(),
            "book": {"cash": cash, "holdings": safe_holdings},
            "decisions": decisions,
            "prices": prices,
        },
        citation_map,
        events[-1].event_hash,
    )


def price_context(book_path: Path, cutoff: datetime) -> dict[str, object]:
    """Project eligible numeric observations without forwarding arbitrary text."""
    context, _, _ = _project_price_context(book_path, cutoff)
    return context


def validate_first_price_review(events: tuple[AuditEvent, ...]) -> dict[str, str]:
    """Reconstruct a first price review and its private aliases from its prefix.

    This checks retained consistency only; it does not authenticate source data.
    """
    if len(events) < 2 or events[-1].event_type != INFORMATION_REVIEW:
        raise ValueError("first price-only review required")
    review = events[-1]
    return _validate_first_price_payload(
        events[:-1], review.timestamp, thaw(review.payload)
    )


def _validate_first_price_payload(
    prior: tuple[AuditEvent, ...], cutoff: datetime, payload: dict[str, Json]
) -> dict[str, str]:
    """Validate an unsaved or retained first review against its ledger prefix."""
    if any(
        event.event_type not in (OPENED, INGEST, MARK, INFORMATION_COST_CONFIG)
        or event.timestamp > cutoff
        or (event.event_type == MARK and thaw(event.payload).get("fill") is not None)
        for event in prior
    ):
        raise ValueError("first price-only review has unverified prior activity")
    packet, mandate, *_ = replay(prior)
    if (
        INFORMATION_POST_CLOSE not in mandate.acknowledgements
        or prior[0].timestamp != packet.sessions[0].opened_at
    ):
        raise ValueError("first price-only review has invalid opening state")
    context = payload.get("context")
    if (
        payload.get("arm") != "price"
        or not isinstance(context, dict)
        or set(context) != {"as_of", "book", "decisions", "evidence"}
        or context.get("as_of") != cutoff.isoformat()
        or context.get("book")
        != {"cash": packet.portfolio_context.cash, "holdings": []}
        or context.get("decisions") != []
        or content_hash(context) != payload.get("context_sha256")
    ):
        raise ValueError("invalid price-only review context")
    visible = packet_through(prior, until=cutoff)
    invalidated = _invalidated_trade_ids(visible, cutoff)
    mapping: dict[str, str] = {}
    expected = []
    for item in visible.evidence:
        if (
            item.kind != "observation"
            or item.observed_at > cutoff
            or item.available_at > cutoff
            or normalize_trade_id(item.evidence_id) in invalidated
        ):
            continue
        row = {
            "symbol": item.symbol,
            "price": item.price,
            "role": item.price_role,
            "observed_at": item.observed_at.isoformat(),
            "available_at": item.available_at.isoformat(),
        }
        alias = content_hash(row)
        if alias in mapping:
            raise ValueError("ambiguous duplicate price observations")
        mapping[alias] = item.evidence_id
        expected.append({"evidence_id": alias, **row})
    if context.get("evidence") != expected or payload.get("citation_map") != mapping:
        raise ValueError("invalid price-only citation map or evidence")
    return mapping


def prepare_price_review(
    book_path: Path, proposal_id: UUID, cutoff: datetime, *, symbol: str
) -> dict[str, object]:
    """Save a first offline control review; reject unverified prior decisions.

    The citation map stays outside the model-facing context. Later sessions,
    authenticated model requests and provenance of prices are not supported.
    """
    if not isinstance(proposal_id, UUID) or proposal_id.version != 7:
        raise ValueError("UUIDv7 proposal identity required")
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("timezone-aware study cutoff required")
    cutoff = cutoff.astimezone(UTC)
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, _, _, book_id, _ = replay(events)
    if symbol not in mandate.allowed_symbols:
        raise ValueError("symbol is outside the simulation mandate")
    if any(event.timestamp > cutoff for event in events):
        raise ValueError("review precedes recorded book state")
    if any(
        event.event_type not in (OPENED, INGEST, MARK, INFORMATION_COST_CONFIG)
        or (event.event_type == MARK and thaw(event.payload).get("fill") is not None)
        for event in events
    ):
        raise ValueError("first price-only review requires an unused study book")
    projection, citation_map, head = _project_price_context(book_path, cutoff)
    if head != events[-1].event_hash:
        raise ValueError("book changed while preparing price review")
    prices = cast(list[dict[str, object]], projection.pop("prices"))
    projection["evidence"] = [
        {"evidence_id": row["id"], **{k: v for k, v in row.items() if k != "id"}}
        for row in prices
    ]
    payload = {
        "arm": "price",
        "proposal_id": str(proposal_id),
        "as_of": cutoff.isoformat(),
        "symbol": symbol,
        "context": projection,
        "context_sha256": content_hash(projection),
        "citation_map": citation_map,
        "limitations": ["Offline first review; no model or source authentication."],
    }
    _validate_first_price_payload(events, cutoff, cast(dict[str, Json], payload))
    event = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{proposal_id}",
        timestamp=cutoff,
        payload=cast(dict[str, Json], payload),
        expected_previous_hash=head,
    )
    return {"context": projection, "review_hash": event.event_hash}

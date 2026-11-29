"""Offline price-only projection; not yet a model-ready study review.

This projection omits free text, portfolio state and decision history. It does
not authenticate data or establish a matched comparison, and is not connected
to the model request or the study ledger.
"""

from datetime import UTC, datetime
from pathlib import Path

from drift.information.decision import _book
from drift.manager.book import packet_through, replay
from drift.manager.models import INFORMATION_POST_CLOSE
from drift.manager.service import _require_study_isolation, _study_review_session
from drift.serialization.canonical import content_hash


def price_context(book_path: Path, cutoff: datetime) -> dict[str, object]:
    """Project eligible numeric observations without forwarding arbitrary text."""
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
    evidence = context.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError("invalid portfolio evidence")
    allowed = {
        item.get("evidence_id")
        for item in evidence
        if isinstance(item, dict) and item.get("kind") == "observation"
    }
    prices = []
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
        prices.append({"id": content_hash(row), **row})
    if len({row["id"] for row in prices}) != len(prices):
        raise ValueError("ambiguous duplicate price observations")
    if ledger.verified_events()[-1].event_hash != events[-1].event_hash:
        raise ValueError("book changed while constructing price view")
    return {"as_of": cutoff.isoformat(), "prices": prices}

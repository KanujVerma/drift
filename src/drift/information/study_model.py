"""Offline reservation for an isolated information study's model budget.

This module does not call or authenticate a model. A reservation consumes the
session budget even if a later request fails; the supplied clock is not an
independent time attestation. Production use requires a reviewed live adapter,
subscription and billing checks, and a trusted clock.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from drift.information.decision import _book
from drift.manager.book import (
    INFORMATION_REQUEST_ATTEMPT,
    INFORMATION_REVIEW,
    Json,
    append_manager_event,
    replay,
    thaw,
)
from drift.manager.models import INFORMATION_POST_CLOSE
from drift.manager.service import _study_review_session
from drift.serialization.canonical import content_hash


def reserve_request(book_path: Path, now: datetime) -> dict[str, object]:
    """Reserve one offline attempt for the latest saved study review.

    This is not evidence of an authenticated model request or of its cost.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("request window requires a timezone-aware clock")
    now = now.astimezone(UTC)
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, _, _, book_id, _ = replay(events)
    if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
        raise ValueError("isolated study mandate required")
    reviews = [event for event in events if event.event_type == INFORMATION_REVIEW]
    if not reviews:
        raise ValueError("saved study review required")
    review = reviews[-1]
    payload = thaw(review.payload)
    cutoff = review.timestamp
    if _study_review_session(packet, mandate, cutoff, book_path) is None:
        raise ValueError("saved study review cutoff is invalid")
    session_day = cutoff.astimezone(UTC).date().isoformat()
    if any(
        event.event_type == INFORMATION_REQUEST_ATTEMPT
        and thaw(event.payload).get("session_day") == session_day
        for event in events
    ):
        raise ValueError("study model request already attempted for this session")
    if events[-1].event_hash != review.event_hash:
        raise ValueError("saved review is not the current ledger head")
    context = payload.get("context")
    context_hash = payload.get("context_sha256")
    proposal_id = payload.get("proposal_id")
    symbol = payload.get("symbol")
    if (
        not isinstance(context, dict)
        or not isinstance(context_hash, str)
        or content_hash(context) != context_hash
        or not isinstance(proposal_id, str)
        or not isinstance(symbol, str)
        or symbol not in mandate.allowed_symbols
        or payload.get("as_of") != cutoff.isoformat()
    ):
        raise ValueError("saved review context or identity is invalid")
    next_open = min(
        session.opened_at for session in packet.sessions if session.opened_at > cutoff
    )
    if not cutoff <= now < next_open or now < max(event.timestamp for event in events):
        raise ValueError("outside the study request window")
    event = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REQUEST_ATTEMPT,
        dedup_key=f"information-request-attempt:{session_day}",
        timestamp=now,
        payload=cast(
            dict[str, Json],
            {
                "session_day": session_day,
                "review_hash": review.event_hash,
                "proposal_id": proposal_id,
                "context_sha256": context_hash,
                "symbol": symbol,
                "limitations": [
                    "Caller-supplied clock; no model call or authentication."
                ],
            },
        ),
        expected_previous_hash=review.event_hash,
    )
    replay(ledger.verified_events())
    return {
        "attempt_hash": event.event_hash,
        "review_hash": review.event_hash,
        "context_sha256": context_hash,
        "request_status": "reserved_no_model_call",
    }

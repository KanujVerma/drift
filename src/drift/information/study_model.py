"""Offline reservation for an isolated information study's model budget.

This module does not call or authenticate a model. A reservation consumes the
session budget even if a later request fails; the supplied clock is not an
independent time attestation. Review content and hashes are not independent
origin authentication. Separate ledger copies do not share a budget. Production
use requires a reviewed live adapter, subscription and billing checks, a trusted
clock, and a shared budget. After an interrupted write, inspect the ledger
before retrying: the reservation may already have committed.
"""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

from drift.domain.events import AuditEvent
from drift.information.decision import _book, _same_instant, _validate_scripted_proposal
from drift.manager.book import (
    DECISION,
    INFORMATION_REQUEST_ATTEMPT,
    INFORMATION_REVIEW,
    Json,
    append_manager_event,
    replay,
    thaw,
)
from drift.manager.models import (
    INFORMATION_POST_CLOSE,
    InvestmentProposal,
    ResearchPacket,
    SimulationMandate,
)
from drift.manager.service import _study_review_session
from drift.serialization.canonical import content_hash


def _valid_proposal_identity(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        identifier = UUID(value)
    except ValueError:
        return False
    return identifier.version == 7 and str(identifier) == value


def _decision_at_cutoff(events: tuple[AuditEvent, ...], cutoff: datetime) -> bool:
    """Fail closed if a study decision cannot be assigned its review cutoff."""
    for event in events:
        if event.event_type != DECISION:
            continue
        proposal = thaw(event.payload).get("proposal")
        if not isinstance(proposal, dict) or not isinstance(proposal.get("as_of"), str):
            raise ValueError("ambiguous study decision cutoff")
        try:
            stamp = datetime.fromisoformat(cast(str, proposal["as_of"]))
        except ValueError:
            raise ValueError("ambiguous study decision cutoff") from None
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("ambiguous study decision cutoff")
        if stamp > event.timestamp:
            raise ValueError("ambiguous study decision cutoff precedes its proposal")
        if stamp == cutoff or event.timestamp == cutoff:
            return True
    return False


def _study_attempt_days(
    events: tuple[AuditEvent, ...],
    packet: ResearchPacket,
    mandate: SimulationMandate,
    book_path: Path,
) -> set[str]:
    """Validate study attempts before relying on their session labels.

    This validates retained consistency, not origin or clock authenticity.
    """
    days: set[str] = set()
    for index, event in enumerate(events):
        if event.event_type != INFORMATION_REQUEST_ATTEMPT:
            continue
        attempt = thaw(event.payload)
        day = attempt.get("session_day")
        if not isinstance(day, str):
            raise ValueError("malformed study attempt: missing session day")
        try:
            canonical_day = date.fromisoformat(day).isoformat()
        except ValueError:
            raise ValueError("malformed study attempt: invalid session day") from None
        if (
            day != canonical_day
            or event.deduplication_key != f"information-request-attempt:{day}"
            or index == 0
            or events[index - 1].event_type != INFORMATION_REVIEW
            or day in days
        ):
            raise ValueError("malformed study attempt: session or review mismatch")
        review = events[index - 1]
        cutoff = review.timestamp
        payload = thaw(review.payload)
        context = payload.get("context")
        context_hash = payload.get("context_sha256")
        if (
            cutoff.date().isoformat() != day
            or _study_review_session(packet, mandate, cutoff, book_path) is None
            or any(prior.timestamp > cutoff for prior in events[: index - 1])
            or _decision_at_cutoff(events[: index - 1], cutoff)
            or not isinstance(context, dict)
            or not _same_instant(context.get("as_of"), cutoff)
            or not isinstance(context_hash, str)
            or content_hash(context) != context_hash
            or not _same_instant(payload.get("as_of"), cutoff)
            or not _valid_proposal_identity(payload.get("proposal_id"))
            or review.deduplication_key
            != f"information-review:{payload.get('proposal_id')}"
            or payload.get("symbol") not in mandate.allowed_symbols
            or attempt.get("review_hash") != review.event_hash
            or attempt.get("proposal_id") != payload.get("proposal_id")
            or attempt.get("context_sha256") != context_hash
            or attempt.get("symbol") != payload.get("symbol")
        ):
            raise ValueError("malformed study attempt: fields do not match review")
        next_open = min(
            session.opened_at
            for session in packet.sessions
            if session.opened_at > cutoff
        )
        if not cutoff <= event.timestamp < next_open:
            raise ValueError("malformed study attempt: invalid request window")
        days.add(day)
    return days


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
    if session_day in _study_attempt_days(events, packet, mandate, book_path):
        raise ValueError("study model request already attempted for this session")
    if events[-1].event_hash != review.event_hash:
        raise ValueError("saved review is not the current ledger head")
    if any(event.timestamp > cutoff for event in events[:-1]):
        raise ValueError("saved review precedes earlier ledger activity")
    if _decision_at_cutoff(events, cutoff):
        raise ValueError("study decision already recorded for this cutoff")
    context = payload.get("context")
    context_hash = payload.get("context_sha256")
    proposal_id = payload.get("proposal_id")
    symbol = payload.get("symbol")
    if (
        not isinstance(context, dict)
        or not _same_instant(context.get("as_of"), cutoff)
        or not isinstance(context_hash, str)
        or content_hash(context) != context_hash
        or not _valid_proposal_identity(proposal_id)
        or not isinstance(symbol, str)
        or symbol not in mandate.allowed_symbols
        or not _same_instant(payload.get("as_of"), cutoff)
    ):
        raise ValueError("saved review context or identity is invalid")
    if review.deduplication_key != f"information-review:{proposal_id}":
        raise ValueError("saved review key does not match its proposal identity")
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
                    "Caller-supplied clock; no model call or authentication.",
                    "Review origin is not authenticated; budget is per ledger copy.",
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


def _validated_reserved_pair(
    events: tuple[AuditEvent, ...],
    packet: ResearchPacket,
    mandate: SimulationMandate,
    book_path: Path,
    proposal: InvestmentProposal,
    *,
    price_citations: Literal["public", "source"] = "source",
    decision_recorded_at: datetime | None = None,
    recorded_receipt_hash: object = None,
    require_receipt_reference: bool = False,
) -> tuple[AuditEvent, AuditEvent, datetime]:
    """Check an adjacent review/attempt pair without authenticating its origin."""
    if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
        raise ValueError("isolated study mandate required")
    _study_attempt_days(events, packet, mandate, book_path)
    if (
        len(events) < 3
        or events[-1].event_type != INFORMATION_REQUEST_ATTEMPT
        or events[-2].event_type != INFORMATION_REVIEW
    ):
        raise ValueError("current review and attempt are required")
    review, attempt = events[-2:]
    cutoff = review.timestamp
    if _study_review_session(packet, mandate, cutoff, book_path) is None:
        raise ValueError("saved study review cutoff is invalid")
    if any(event.timestamp > cutoff for event in events[:-2]):
        raise ValueError("saved review precedes earlier ledger activity")
    review_payload = thaw(review.payload)
    if (
        not _same_instant(review_payload.get("as_of"), cutoff)
        or proposal.as_of != cutoff
    ):
        raise ValueError("review and proposal do not match the study cutoff")
    if proposal.inference == "native_supervised":
        from drift.information.paired_native import validate_native_for_book

        if decision_recorded_at is None:
            raise ValueError("native decision recording time required")
        receipt_hash = validate_native_for_book(
            book_path,
            proposal,
            decision_recorded_at,
            allow_settled_history=require_receipt_reference,
        )
        if require_receipt_reference and recorded_receipt_hash != receipt_hash:
            raise ValueError("native decision receipt reference mismatch")
        proposal = proposal.model_copy(
            update={"inference": "scripted", "model_identity": None}
        )
    if review_payload.get("arm") == "price":
        from drift.information.price_context import validate_first_price_review

        mapping = validate_first_price_review(events[:-1])
        if price_citations == "source":
            inverse = {source: alias for alias, source in mapping.items()}
            if any(identifier not in inverse for identifier in proposal.evidence_ids):
                raise ValueError("proposal cites evidence outside price review")
            public_ids = tuple(
                inverse[identifier] for identifier in proposal.evidence_ids
            )
            proposal = proposal.model_copy(update={"evidence_ids": public_ids})
    _validate_scripted_proposal(review_payload, proposal)
    session_day = cutoff.astimezone(UTC).date().isoformat()
    attempt_payload = thaw(attempt.payload)
    next_open = min(
        session.opened_at for session in packet.sessions if session.opened_at > cutoff
    )
    if (
        attempt_payload.get("review_hash") != review.event_hash
        or attempt_payload.get("proposal_id") != str(proposal.proposal_id)
        or attempt_payload.get("context_sha256") != review_payload.get("context_sha256")
        or attempt_payload.get("symbol") != proposal.symbol
        or attempt_payload.get("session_day") != session_day
        or attempt.deduplication_key != f"information-request-attempt:{session_day}"
        or not cutoff <= attempt.timestamp < next_open
        or sum(
            event.event_type == INFORMATION_REQUEST_ATTEMPT
            and thaw(event.payload).get("session_day") == session_day
            for event in events
        )
        != 1
    ):
        raise ValueError("reserved attempt does not match the saved review")
    return review, attempt, next_open


def submit_reserved_scripted_proposal(
    book_path: Path, proposal: InvestmentProposal, *, recorded_at: datetime
) -> dict[str, object]:
    """Submit a scripted fixture through a matching, current reservation.

    The proposal retains its review cutoff; the decision event records the
    later caller-supplied time. Neither event authenticates a model or source.
    """
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise ValueError("recording time must be timezone-aware")
    recorded_at = recorded_at.astimezone(UTC)
    ledger, manager = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, _, _, _, _ = replay(events)
    review, attempt, next_open = _validated_reserved_pair(
        events, packet, mandate, book_path, proposal, price_citations="public"
    )
    if not attempt.timestamp < recorded_at < next_open:
        raise ValueError("recording time must follow the attempt and precede next open")
    if thaw(review.payload).get("arm") == "price":
        from drift.information.price_context import validate_first_price_review

        mapping = validate_first_price_review(events[:-1])
        proposal = proposal.model_copy(
            update={
                "evidence_ids": tuple(mapping[item] for item in proposal.evidence_ids)
            }
        )
    result = manager.propose(
        proposal,
        enforce_event_time=False,
        expected_review_head=attempt.event_hash,
        recorded_at=recorded_at,
    )
    return {
        "request_status": "scripted_no_model_call",
        "review_hash": review.event_hash,
        "attempt_hash": attempt.event_hash,
        "decision": result,
        "limitations": [
            "Scripted fixture; no model call or authentication.",
            "Review cutoff and later reservation/recording times are caller-supplied.",
            "Review origin is not authenticated; budget is per ledger copy.",
        ],
    }

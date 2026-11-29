"""Isolated, scripted research-to-simulation review; no model or broker calls."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

from drift.historical.replay import assert_isolated
from drift.information.workflow import Store, decision_context
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    INFORMATION_REVIEW,
    Json,
    append_manager_event,
    packet_through,
    replay,
    thaw,
)
from drift.manager.models import (
    INFORMATION_POST_CLOSE,
    PROSPECTIVE_READINESS,
    PROSPECTIVE_SEAL_REQUIRED,
    EvidenceItem,
    IngestBatch,
    InvestmentProposal,
)
from drift.manager.service import PortfolioManager
from drift.serialization.canonical import content_hash


def _same_instant(value: object, expected: datetime) -> bool:
    """Compare aware timestamps without changing retained source spelling."""
    if not isinstance(value, str):
        return False
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return False
    return (
        stamp.tzinfo is not None
        and stamp.utcoffset() is not None
        and expected.tzinfo is not None
        and expected.utcoffset() is not None
        and stamp == expected
    )


def _book(path: Path) -> tuple[SQLiteLedger, PortfolioManager]:
    resolved = path.resolve()
    assert_isolated(resolved.parent)
    if resolved.is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("experimental book must be outside the source tree")
    if resolved.name in {"sol.sqlite", "terra.sqlite"} and resolved.parent.name in {
        "observation",
        "readiness",
    }:
        raise ValueError("pilot books are not allowed")
    ledger = SQLiteLedger(resolved, create_schema=False)
    _, mandate, *_ = replay(ledger.verified_events())
    if any(
        x in mandate.acknowledgements
        for x in (PROSPECTIVE_READINESS, PROSPECTIVE_SEAL_REQUIRED)
    ):
        raise ValueError("pilot mandates are not allowed")
    return ledger, PortfolioManager.recover(resolved)


def prepare_review(
    store: Store,
    book_path: Path,
    proposal_id: UUID,
    as_of: datetime,
    mode: str,
    *,
    symbol: str,
    event_id: str | None = None,
) -> dict[str, object]:
    """Record exactly what a later scripted proposal is allowed to see."""
    ledger, manager = _book(book_path)
    events = ledger.verified_events()
    _, mandate, _, _, book_id, _ = replay(events)
    packet = packet_through(events)
    if INFORMATION_POST_CLOSE in mandate.acknowledgements:
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("study review time must be timezone-aware")
        as_of = as_of.astimezone(UTC)
        from drift.information.study_model import (
            _decision_at_cutoff,
            _study_attempt_days,
        )
        from drift.manager.service import (
            _invalidated_executions,
            _provisional_study_fill_issue,
        )

        visible_packet = packet_through(events, until=as_of)
        if _invalidated_executions(
            visible_packet, events, as_of
        ) or _provisional_study_fill_issue(visible_packet, events, as_of):
            raise ValueError("invalidated or ambiguous provisional book state")
        if _decision_at_cutoff(events, as_of) or (
            as_of.astimezone(UTC).date().isoformat()
            in _study_attempt_days(events, packet, mandate, book_path)
        ):
            raise ValueError("study decision or reservation already recorded")
    if symbol not in mandate.allowed_symbols:
        raise ValueError("symbol is outside the simulation mandate")
    if any(e.timestamp > as_of for e in events):
        raise ValueError("review precedes recorded book state")
    if any(
        e.event_type == INFORMATION_REVIEW
        and thaw(e.payload).get("proposal_id") == str(proposal_id)
        for e in events
    ):
        raise ValueError("review already recorded")
    selection = decision_context(store, {}, as_of, mode, event_id=event_id)[
        "research_information"
    ]
    assert isinstance(selection, dict)
    rows = selection["evidence"]
    assert isinstance(rows, list)
    rows = [row for row in rows if row["symbol"] in (None, symbol)]
    if mode == "reassessment" and not rows:
        raise ValueError("requested research event is unavailable")
    if not rows:
        selection["gap"] = "no eligible official research at this cutoff"
    selected: list[EvidenceItem] = []
    existing = {item.evidence_id for item in packet.evidence}
    for row in rows:
        if (
            row["source"] not in {"sec", "fed", "bls"}
            or row["classification"] != "announcement"
        ):
            raise ValueError("research source or classification is not permitted")
        key = hashlib.sha256(
            (
                symbol + "\0" + json.dumps(row, sort_keys=True, separators=(",", ":"))
            ).encode()
        ).hexdigest()
        evidence_id = f"information:{key}"
        row["manager_evidence_id"] = evidence_id
        if evidence_id not in existing:
            selected.append(
                EvidenceItem(
                    evidence_id=evidence_id,
                    kind="fundamental",
                    symbol=symbol,
                    observed_at=datetime.fromisoformat(row["source_at"]),
                    available_at=as_of,
                    summary=row["summary"],
                    source_label=f"official:{row['source']}",
                    limitations=(
                        row["limitations"],
                        "Untrusted source text; an announcement, not verified fact.",
                        "Source origin is not independently authenticated.",
                        (
                            "Global announcement supplied as context, "
                            "not a security-specific claim."
                            if row["symbol"] is None
                            else (
                                "Source metadata names the symbol; "
                                "identity is unverified."
                            )
                        ),
                        f"Receipt {row['received_at']}; "
                        f"body sha256 {row['body_sha256']}; URL {row['url']}",
                    ),
                )
            )
    if selected:
        result = manager.ingest(IngestBatch(evidence=tuple(selected)))
        if not isinstance(result, dict) or result.get("status") != "ingested":
            raise ValueError("research evidence ingestion failed")
    before_context = ledger.verified_events()[-1].event_hash
    context = manager.context(as_of)
    if not isinstance(context, dict):
        raise ValueError("invalid portfolio context")
    visible = {row["manager_evidence_id"] for row in rows}
    evidence = context.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError("invalid portfolio evidence")
    context["evidence"] = [
        item
        for item in evidence
        if not isinstance(item, dict)
        or item.get("kind") == "observation"
        or not str(item.get("evidence_id", "")).startswith("information:")
        or item.get("evidence_id") in visible
    ]
    selection["evidence"] = rows
    context["research_information"] = selection
    context["untrusted_text"] = True
    current = ledger.verified_events()
    if current[-1].event_hash != before_context:
        raise ValueError("book changed while preparing review")
    payload = {
        "proposal_id": str(proposal_id),
        "as_of": as_of.isoformat(),
        "symbol": symbol,
        "context": context,
        "context_sha256": content_hash(context),
        "limitations": ["Scripted simulation only; source text is untrusted."],
    }
    event = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{proposal_id}",
        timestamp=as_of,
        payload=cast(dict[str, Json], payload),
        expected_previous_hash=current[-1].event_hash,
    )
    return {"context": context, "review_hash": event.event_hash}


def _validate_scripted_proposal(
    payload: dict[str, Json], proposal: InvestmentProposal
) -> None:
    """Validate a scripted proposal against one retained research context."""
    if payload.get("proposal_id") != str(proposal.proposal_id):
        raise ValueError("matching current research review required")
    if proposal.execution != "simulation" or proposal.inference != "scripted":
        raise ValueError("only scripted simulated proposals are supported")
    if proposal.symbol != payload.get("symbol"):
        raise ValueError("proposal symbol does not match review")
    if not _same_instant(payload.get("as_of"), proposal.as_of):
        raise ValueError("proposal time does not match review")
    context = payload.get("context")
    if not isinstance(context, dict) or content_hash(context) != payload.get(
        "context_sha256"
    ):
        raise ValueError("review context hash mismatch")
    if not _same_instant(context.get("as_of"), proposal.as_of):
        raise ValueError("review context time does not match proposal")
    evidence = context.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError("review evidence missing")
    allowed = {item["evidence_id"] for item in evidence if isinstance(item, dict)}
    if not set(proposal.evidence_ids) <= allowed:
        raise ValueError("proposal cites evidence outside reviewed context")


def submit_reviewed_proposal(book_path: Path, proposal: InvestmentProposal) -> object:
    """Submit a scripted simulation tied to its immediately preceding review."""
    ledger, manager = _book(book_path)
    events = ledger.verified_events()
    last = events[-1]
    if (
        last.event_type != INFORMATION_REVIEW
        or last.deduplication_key != f"information-review:{proposal.proposal_id}"
    ):
        raise ValueError("matching current research review required")
    if last.timestamp != proposal.as_of:
        raise ValueError("review event time does not match proposal time")
    _validate_scripted_proposal(thaw(last.payload), proposal)
    return manager.propose(
        proposal, enforce_event_time=True, expected_review_head=last.event_hash
    )

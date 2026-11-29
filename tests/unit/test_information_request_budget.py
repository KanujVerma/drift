"""An isolated study reserves one model request without calling a model."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from test_information_postclose import _study_mandate
from test_manager_cycle import BUY_ID, _mandate, _packet

from drift.domain.events import AuditEvent
from drift.errors import DuplicateEventError, LedgerIntegrityError
from drift.information.decision import prepare_review
from drift.information.workflow import Store
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.models import InvestmentProposal, ResearchPacket
from drift.manager.service import PortfolioManager

CUTOFF = datetime(2026, 1, 5, 22, tzinfo=UTC)


def _mapping(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    assert all(isinstance(key, str) for key in value)
    return cast(dict[str, Any], value)


def _prepared(
    tmp_path: Path, *, study: bool = True, packet: ResearchPacket | None = None
) -> tuple[Path, dict[str, object]]:
    path = tmp_path / "book.sqlite"
    PortfolioManager.open(
        path, packet or _packet(), _study_mandate() if study else _mandate()
    )
    with Store(tmp_path / "research.sqlite") as store:
        review = _mapping(
            prepare_review(store, path, BUY_ID, CUTOFF, "daily", symbol="ACME")
        )
    return path, review


def test_reservation_binds_the_review_and_survives_recovery(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request

    path, review = _prepared(tmp_path)
    result = _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    assert result["review_hash"] == review["review_hash"]
    assert result["context_sha256"]
    assert result["request_status"] == "reserved_no_model_call"
    events = SQLiteLedger.open_existing(path).verified_events()
    assert events[-1].event_hash == result["attempt_hash"]
    PortfolioManager.recover(path)
    before = events[-1].event_hash
    with pytest.raises(ValueError, match="already.*attempt"):
        _mapping(reserve_request(path, CUTOFF + timedelta(seconds=2)))
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize(
    "now", [CUTOFF - timedelta(seconds=1), datetime(2026, 1, 6, 14, 30, tzinfo=UTC)]
)
def test_reservation_refuses_outside_cutoff_and_next_open(
    tmp_path: Path, now: datetime
) -> None:
    from drift.information.study_model import reserve_request

    path, _ = _prepared(tmp_path)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="request window"):
        _mapping(reserve_request(path, now))
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


def test_reservation_refuses_nonstudy_book(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request

    path, _ = _prepared(tmp_path, study=False)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="study"):
        _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


def test_concurrent_reservations_allow_only_one_attempt(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request

    path, _ = _prepared(tmp_path)

    def attempt() -> dict[str, Any] | Exception:
        try:
            return _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
        except (ValueError, DuplicateEventError, LedgerIntegrityError) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(isinstance(result, dict) for result in results) == 1
    events = SQLiteLedger.open_existing(path).verified_events()
    assert (
        sum(event.event_type == "information.request_attempt" for event in events) == 1
    )


def test_corrupt_review_context_is_refused_without_reservation(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request
    from drift.manager.book import (
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    payload = _mapping(thaw(events[-1].payload))
    payload["context_sha256"] = "0" * 64
    _, _, _, _, book_id, _ = replay(events)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-corrupt-review",
        timestamp=CUTOFF,
        payload=payload,
        expected_previous_hash=events[-1].event_hash,
    )
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="context"):
        _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    assert ledger.verified_events()[-1].event_hash == before


def test_another_review_cannot_bypass_the_same_session_budget(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request
    from drift.manager.book import (
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    review = ledger.verified_events()[-1]
    _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-second-review",
        timestamp=CUTOFF,
        payload=_mapping(thaw(review.payload)),
        expected_previous_hash=events[-1].event_hash,
    )
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="already.*attempt"):
        _mapping(reserve_request(path, CUTOFF + timedelta(seconds=2)))
    assert ledger.verified_events()[-1].event_hash == before


def test_backdated_review_after_later_ledger_activity_is_not_reserved(
    tmp_path: Path,
) -> None:
    from drift.information.study_model import reserve_request
    from drift.manager.book import (
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    payload = _mapping(thaw(events[-1].payload))
    _, _, _, _, book_id, _ = replay(events)
    late = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-late-review",
        timestamp=CUTOFF + timedelta(hours=1),
        payload=payload,
        expected_previous_hash=events[-1].event_hash,
    )
    backdated = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-backdated-review",
        timestamp=CUTOFF,
        payload=payload,
        expected_previous_hash=late.event_hash,
    )
    with pytest.raises(ValueError, match="review.*preced"):
        _mapping(reserve_request(path, CUTOFF + timedelta(hours=1, minutes=1)))
    assert ledger.verified_events()[-1].event_hash == backdated.event_hash


def test_reserved_scripted_decision_is_bound_to_its_saved_review(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.book import thaw

    path, review = _prepared(tmp_path)
    attempt = _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    proposal = _proposal(as_of=CUTOFF)
    outcome = _mapping(
        submit_reserved_scripted_proposal(
            path, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
        )
    )
    assert outcome["request_status"] == "scripted_no_model_call"
    assert outcome["review_hash"] == review["review_hash"]
    assert outcome["attempt_hash"] == attempt["attempt_hash"]
    assert outcome["decision"]["status"] == "accepted"
    assert outcome["decision"]["fill"] is None
    events = SQLiteLedger.open_existing(path).verified_events()
    assert events[-2].event_hash == attempt["attempt_hash"]
    assert events[-1].event_type == "manager.decision"
    assert _mapping(thaw(events[-1].payload))["proposal"]["inference"] == "scripted"
    with pytest.raises(ValueError, match="attempt"):
        _mapping(
            submit_reserved_scripted_proposal(
                path, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
            )
        )


@pytest.mark.parametrize(
    "change",
    [
        {"execution": "live"},
        {"inference": "native_supervised", "model_identity": "gpt-6.2-sol"},
        {"symbol": "BETA"},
        {"evidence_ids": ("invented",)},
    ],
)
def test_reserved_handoff_rejects_live_native_and_out_of_context(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )

    path, _ = _prepared(tmp_path)
    attempt = _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    proposal = _proposal(as_of=CUTOFF, **change)
    with pytest.raises(ValueError):
        _mapping(
            submit_reserved_scripted_proposal(
                path, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
            )
        )
    assert (
        SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
        == attempt["attempt_hash"]
    )


def test_reserved_handoff_rejects_unbound_attempt(tmp_path: Path) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import submit_reserved_scripted_proposal
    from drift.manager.book import (
        INFORMATION_REQUEST_ATTEMPT,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    review = events[-1]
    review_payload = _mapping(thaw(review.payload))
    _, _, _, _, book_id, _ = replay(events)
    attempt = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REQUEST_ATTEMPT,
        dedup_key="information-request-attempt:2026-01-05",
        timestamp=CUTOFF + timedelta(seconds=1),
        payload={
            "session_day": "2026-01-05",
            "review_hash": "0" * 64,
            "proposal_id": str(BUY_ID),
            "context_sha256": review_payload["context_sha256"],
            "symbol": "ACME",
        },
        expected_previous_hash=review.event_hash,
    )
    with pytest.raises(ValueError, match="attempt.*match"):
        _mapping(
            submit_reserved_scripted_proposal(
                path, _proposal(as_of=CUTOFF), recorded_at=CUTOFF + timedelta(seconds=3)
            )
        )
    assert ledger.verified_events()[-1].event_hash == attempt.event_hash


def test_reserved_handoff_refuses_concurrent_head_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event, replay

    path, _ = _prepared(tmp_path)
    _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    original = PortfolioManager.propose

    def concurrent(
        self: PortfolioManager, proposal: InvestmentProposal, **kwargs: Any
    ) -> Any:
        ledger = SQLiteLedger(path, create_schema=False)
        events = ledger.verified_events()
        _, _, _, _, book_id, _ = replay(events)
        append_manager_event(
            ledger,
            book_id=book_id,
            event_type=INFORMATION_REVIEW,
            dedup_key="synthetic-concurrent-change",
            timestamp=CUTOFF + timedelta(seconds=2),
            payload={},
            expected_previous_hash=events[-1].event_hash,
        )
        return original(self, proposal, **kwargs)

    monkeypatch.setattr(PortfolioManager, "propose", concurrent)
    with pytest.raises(ValueError, match="review head changed"):
        _mapping(
            submit_reserved_scripted_proposal(
                path, _proposal(as_of=CUTOFF), recorded_at=CUTOFF + timedelta(seconds=3)
            )
        )
    assert not any(
        event.event_type == "manager.decision"
        for event in SQLiteLedger.open_existing(path).verified_events()
    )


def test_reserved_decision_uses_recording_time_for_cursor_and_replay(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.service import _pending_executions

    path, _ = _prepared(tmp_path)
    attempted_at = CUTOFF + timedelta(seconds=1)
    recorded_at = CUTOFF + timedelta(seconds=2)
    reservation = _mapping(reserve_request(path, attempted_at))
    ledger = SQLiteLedger.open_existing(path)
    attempt_event = ledger.verified_events()[-1]
    outcome = _mapping(
        submit_reserved_scripted_proposal(
            path, _proposal(as_of=CUTOFF), recorded_at=recorded_at
        )
    )
    assert outcome["decision"]["status"] == "accepted"
    events = ledger.verified_events()
    assert events[-1].timestamp == recorded_at
    assert events[-1].event_type == "manager.decision"
    assert ledger.events_after(attempted_at) == (events[-1],)
    assert ledger.events_after(attempt_event.event_id) == (events[-1],)
    assert reservation["attempt_hash"] == attempt_event.event_hash
    manager = PortfolioManager.recover(path)
    assert _mapping(manager.context(CUTOFF))["decisions"] == []
    assert _mapping(manager.context(attempted_at))["decisions"] == []
    assert len(_mapping(manager.context(recorded_at))["decisions"]) == 1
    pending, _ = _pending_executions(events, recorded_at)
    assert len(pending) == 1 and pending[0].as_of == recorded_at


@pytest.mark.parametrize(
    "recorded_at",
    [CUTOFF, CUTOFF + timedelta(seconds=1), datetime(2026, 1, 6, 14, 30, tzinfo=UTC)],
)
def test_reserved_decision_refuses_recording_time_outside_attempt_window(
    tmp_path: Path, recorded_at: datetime
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )

    path, _ = _prepared(tmp_path)
    attempt = _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    with pytest.raises(ValueError, match="record"):
        _mapping(
            submit_reserved_scripted_proposal(
                path, _proposal(as_of=CUTOFF), recorded_at=recorded_at
            )
        )
    assert (
        SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
        == attempt["attempt_hash"]
    )


def test_reserved_decision_can_quote_next_session_trade_after_recording(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_costs import quote_recorded_trade
    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.models import EvidenceItem

    observed = datetime(2026, 1, 6, 15, tzinfo=UTC)
    trade = EvidenceItem(
        evidence_id="synthetic-trade-after-recording",
        kind="observation",
        symbol="ACME",
        observed_at=observed,
        available_at=observed + timedelta(seconds=1),
        limitations=("Synthetic, origin is not authenticated.",),
        summary="Synthetic trade",
        source_label="fixture",
        price="99.9",
        price_role="trade",
    )
    packet = _packet()
    packet = packet.model_copy(update={"evidence": packet.evidence + (trade,)})
    path, _ = _prepared(tmp_path, packet=packet)
    _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    recorded_at = CUTOFF + timedelta(seconds=2)
    result = _mapping(
        submit_reserved_scripted_proposal(
            path, _proposal(as_of=CUTOFF), recorded_at=recorded_at
        )
    )
    assert result["decision"]["status"] == "accepted"
    quote = _mapping(
        quote_recorded_trade(
            path, BUY_ID, trade.evidence_id, observed + timedelta(seconds=1), 10
        )
    )
    assert quote["quoted_price"] == "99.9"
    assert quote["decision_at"] == recorded_at.isoformat()
    assert quote["review_cutoff"] == CUTOFF.isoformat()


def test_rejected_recorded_decision_still_consumes_study_cutoff(tmp_path: Path) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.memory.recorder import deterministic_memory_uuid7

    path, _ = _prepared(tmp_path)
    _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    first = _mapping(
        submit_reserved_scripted_proposal(
            path,
            _proposal(as_of=CUTOFF, evidence_ids=("ev-stale",)),
            recorded_at=CUTOFF + timedelta(seconds=2),
        )
    )
    assert first["decision"]["status"] == "rejected"
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    second = _mapping(
        PortfolioManager.recover(path).propose(
            _proposal(
                as_of=CUTOFF,
                proposal_id=deterministic_memory_uuid7("second-study-decision"),
            )
        )
    )
    assert second["status"] == "rejected"
    assert any("reserved_attempt" in reason for reason in second["reasons"])
    assert ledger.verified_events()[-1].event_hash == before


def test_manager_rejects_recorded_time_without_study_reservation(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="attempt|recording time or reservation"):
        _mapping(
            PortfolioManager.recover(path).propose(
                _proposal(as_of=CUTOFF),
                recorded_at=CUTOFF + timedelta(seconds=1),
                expected_review_head=before,
            )
        )
    assert ledger.verified_events()[-1].event_hash == before


@pytest.mark.parametrize("same_proposal_id", [True, False])
def test_equal_cutoff_reservation_blocks_unbound_direct_decision_and_preserves_cursors(
    tmp_path: Path, same_proposal_id: bool
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.memory.recorder import deterministic_memory_uuid7

    path, _ = _prepared(tmp_path)
    attempt = _mapping(reserve_request(path, CUTOFF))
    ledger = SQLiteLedger.open_existing(path)
    attempt_event = ledger.verified_events()[-1]
    unbound_id = (
        BUY_ID if same_proposal_id else deterministic_memory_uuid7("unbound-study")
    )
    unbound = _proposal(as_of=CUTOFF, proposal_id=unbound_id)
    result = _mapping(PortfolioManager.recover(path).propose(unbound))
    assert result["status"] == "rejected"
    assert any("reserved" in reason for reason in result["reasons"])
    assert ledger.verified_events()[-1].event_hash == attempt["attempt_hash"]
    assert ledger.events_after(CUTOFF) == ()
    assert ledger.events_after(attempt_event.event_id) == ()
    recorded_at = CUTOFF + timedelta(seconds=1)
    bound = _mapping(
        submit_reserved_scripted_proposal(
            path, _proposal(as_of=CUTOFF), recorded_at=recorded_at
        )
    )
    assert bound["decision"]["status"] == "accepted"
    decision_event = ledger.verified_events()[-1]
    assert ledger.events_after(CUTOFF) == (decision_event,)
    assert ledger.events_after(attempt_event.event_id) == (decision_event,)


def test_study_direct_decision_remains_supported_without_reservation(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    path, _ = _prepared(tmp_path)
    assert (
        _mapping(PortfolioManager.recover(path).propose(_proposal(as_of=CUTOFF)))[
            "status"
        ]
        == "accepted"
    )


def test_quote_refuses_historical_unbound_equal_time_decision(tmp_path: Path) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_costs import quote_recorded_trade
    from drift.information.study_model import reserve_request
    from drift.manager.book import DECISION, append_manager_event, replay, thaw
    from drift.manager.models import EvidenceItem
    from drift.memory.recorder import deterministic_memory_uuid7

    observed = datetime(2026, 1, 6, 15, tzinfo=UTC)
    trade = EvidenceItem(
        evidence_id="synthetic-unbound-trade",
        kind="observation",
        symbol="ACME",
        observed_at=observed,
        available_at=observed + timedelta(seconds=1),
        limitations=("Synthetic, source not authenticated.",),
        summary="Synthetic trade",
        source_label="fixture",
        price="99.9",
        price_role="trade",
    )
    packet = _packet().model_copy(update={"evidence": _packet().evidence + (trade,)})
    target_dir, donor_dir = tmp_path / "target", tmp_path / "donor"
    target_dir.mkdir()
    donor_dir.mkdir()
    target, _ = _prepared(target_dir, packet=packet)
    donor, _ = _prepared(donor_dir, packet=packet)
    wrong_id = deterministic_memory_uuid7("historical-unbound-study")
    assert (
        _mapping(
            PortfolioManager.recover(donor).propose(
                _proposal(as_of=CUTOFF, proposal_id=wrong_id)
            )
        )["status"]
        == "accepted"
    )
    donor_decision = SQLiteLedger.open_existing(donor).verified_events()[-1]
    _mapping(reserve_request(target, CUTOFF))
    ledger = SQLiteLedger(target, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    legacy = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=DECISION,
        dedup_key=f"proposal:{wrong_id}",
        timestamp=CUTOFF,
        payload=_mapping(thaw(donor_decision.payload)),
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="attempt|decision|review"):
        _mapping(
            quote_recorded_trade(
                target, wrong_id, trade.evidence_id, observed + timedelta(seconds=1), 10
            )
        )
    assert ledger.verified_events()[-1].event_hash == legacy.event_hash


def test_prior_session_reservation_does_not_block_next_session_direct_review(
    tmp_path: Path,
) -> None:
    from datetime import date

    from test_manager_cycle import _proposal, _session

    from drift.information.study_model import reserve_request
    from drift.memory.recorder import deterministic_memory_uuid7

    packet = _packet()
    packet = packet.model_copy(
        update={"sessions": packet.sessions + (_session(date(2026, 1, 7)),)}
    )
    path, _ = _prepared(tmp_path, packet=packet)
    _mapping(reserve_request(path, CUTOFF))
    next_cutoff = datetime(2026, 1, 6, 22, tzinfo=UTC)
    result = _mapping(
        PortfolioManager.recover(path).propose(
            _proposal(
                as_of=next_cutoff,
                proposal_id=deterministic_memory_uuid7("next-session"),
                evidence_ids=("ev-fund", "ev-tue-close"),
            )
        )
    )
    assert result["status"] == "accepted"


def _append_synthetic_legacy_review(
    ledger: SQLiteLedger, proposal_id: UUID
) -> AuditEvent:
    """Reproduce a review previously appended after a same-cutoff decision."""
    from drift.manager.book import (
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    events = ledger.verified_events()
    source = next(event for event in events if event.event_type == INFORMATION_REVIEW)
    payload = _mapping(thaw(source.payload))
    payload["proposal_id"] = str(proposal_id)
    _, _, _, _, book_id, _ = replay(events)
    return append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{proposal_id}",
        timestamp=CUTOFF,
        payload=payload,
        expected_previous_hash=events[-1].event_hash,
    )


def test_reservation_refuses_a_decision_already_recorded_at_cutoff(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_model import reserve_request
    from drift.memory.recorder import deterministic_memory_uuid7

    path, _ = _prepared(tmp_path)
    assert (
        _mapping(PortfolioManager.recover(path).propose(_proposal(as_of=CUTOFF)))[
            "status"
        ]
        == "accepted"
    )
    ledger = SQLiteLedger(path, create_schema=False)
    _append_synthetic_legacy_review(ledger, deterministic_memory_uuid7("later-review"))
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="decision.*already"):
        _mapping(reserve_request(path, CUTOFF))
    assert ledger.verified_events()[-1].event_hash == before


def test_malformed_same_time_attempt_blocks_direct_study_decision(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.manager.book import (
        INFORMATION_REQUEST_ATTEMPT,
        append_manager_event,
        replay,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    malformed = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REQUEST_ATTEMPT,
        dedup_key="synthetic-wrong-key",
        timestamp=CUTOFF,
        payload={},
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="malformed|ambiguous"):
        _mapping(PortfolioManager.recover(path).propose(_proposal(as_of=CUTOFF)))
    assert ledger.verified_events()[-1].event_hash == malformed.event_hash


@pytest.mark.parametrize("malformed", [False, True])
def test_quote_refuses_attempt_after_existing_same_cutoff_decision(
    tmp_path: Path, malformed: bool
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.study_costs import quote_recorded_trade
    from drift.manager.book import (
        INFORMATION_REQUEST_ATTEMPT,
        append_manager_event,
        replay,
        thaw,
    )
    from drift.manager.models import EvidenceItem
    from drift.memory.recorder import deterministic_memory_uuid7

    observed = datetime(2026, 1, 6, 15, tzinfo=UTC)
    trade = EvidenceItem(
        evidence_id="synthetic-trade-after-attempt",
        kind="observation",
        symbol="ACME",
        observed_at=observed,
        available_at=observed + timedelta(seconds=1),
        limitations=("Synthetic, source not authenticated.",),
        summary="Synthetic trade",
        source_label="fixture",
        price="99.9",
        price_role="trade",
    )
    packet = _packet()
    packet = packet.model_copy(update={"evidence": packet.evidence + (trade,)})
    path, _ = _prepared(tmp_path, packet=packet)
    assert (
        _mapping(PortfolioManager.recover(path).propose(_proposal(as_of=CUTOFF)))[
            "status"
        ]
        == "accepted"
    )
    ledger = SQLiteLedger(path, create_schema=False)
    _append_synthetic_legacy_review(
        ledger, deterministic_memory_uuid7("review-after-decision")
    )
    events = ledger.verified_events()
    review = events[-1]
    review_payload = _mapping(thaw(review.payload))
    _, _, _, _, book_id, _ = replay(events)
    attempt = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REQUEST_ATTEMPT,
        dedup_key="synthetic-wrong-key"
        if malformed
        else "information-request-attempt:2026-01-05",
        timestamp=CUTOFF,
        payload={}
        if malformed
        else {
            "session_day": "2026-01-05",
            "review_hash": review.event_hash,
            "proposal_id": review_payload["proposal_id"],
            "context_sha256": review_payload["context_sha256"],
            "symbol": review_payload["symbol"],
        },
        expected_previous_hash=review.event_hash,
    )
    with pytest.raises(ValueError, match="attempt|decision|review|malformed|ambiguous"):
        _mapping(
            quote_recorded_trade(
                path, BUY_ID, trade.evidence_id, observed + timedelta(seconds=1), 10
            )
        )
    assert ledger.verified_events()[-1].event_hash == attempt.event_hash


@pytest.mark.parametrize("corruption", ["wrong_key", "wrong_day", "wrong_review_hash"])
def test_inconsistent_attempt_fields_block_study_decisions(
    tmp_path: Path, corruption: str
) -> None:
    from test_manager_cycle import _proposal

    from drift.manager.book import (
        INFORMATION_REQUEST_ATTEMPT,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    review = events[-1]
    payload = _mapping(thaw(review.payload))
    day = "2026-01-06" if corruption == "wrong_day" else "2026-01-05"
    key = (
        "synthetic-wrong-key"
        if corruption == "wrong_key"
        else f"information-request-attempt:{day}"
    )
    _, _, _, _, book_id, _ = replay(events)
    attempt = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REQUEST_ATTEMPT,
        dedup_key=key,
        timestamp=CUTOFF,
        payload={
            "session_day": day,
            "review_hash": "0" * 64
            if corruption == "wrong_review_hash"
            else review.event_hash,
            "proposal_id": payload["proposal_id"],
            "context_sha256": payload["context_sha256"],
            "symbol": payload["symbol"],
        },
        expected_previous_hash=review.event_hash,
    )
    with pytest.raises(ValueError, match="malformed.*attempt"):
        _mapping(PortfolioManager.recover(path).propose(_proposal(as_of=CUTOFF)))
    assert ledger.verified_events()[-1].event_hash == attempt.event_hash


def test_study_review_is_not_prepared_after_same_cutoff_decision(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.memory.recorder import deterministic_memory_uuid7

    path, _ = _prepared(tmp_path)
    assert (
        _mapping(PortfolioManager.recover(path).propose(_proposal(as_of=CUTOFF)))[
            "status"
        ]
        == "accepted"
    )
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with Store(tmp_path / "research.sqlite") as store:
        with pytest.raises(ValueError, match="already"):
            _mapping(
                prepare_review(
                    store,
                    path,
                    deterministic_memory_uuid7("review-after-recorded"),
                    CUTOFF,
                    "daily",
                    symbol="ACME",
                )
            )
    assert ledger.verified_events()[-1].event_hash == before


def test_study_review_is_not_prepared_after_same_cutoff_reservation(
    tmp_path: Path,
) -> None:
    from drift.information.study_model import reserve_request
    from drift.memory.recorder import deterministic_memory_uuid7

    path, _ = _prepared(tmp_path)
    attempt = _mapping(reserve_request(path, CUTOFF))
    with Store(tmp_path / "research.sqlite") as store:
        with pytest.raises(ValueError, match="already"):
            _mapping(
                prepare_review(
                    store,
                    path,
                    deterministic_memory_uuid7("review-after-reservation"),
                    CUTOFF,
                    "daily",
                    symbol="ACME",
                )
            )
    assert (
        SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
        == attempt["attempt_hash"]
    )


def test_completed_session_allows_a_fresh_review_and_reservation_next_session(
    tmp_path: Path,
) -> None:
    from datetime import date

    from test_manager_cycle import _proposal, _session

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.memory.recorder import deterministic_memory_uuid7

    packet = _packet()
    packet = packet.model_copy(
        update={"sessions": packet.sessions + (_session(date(2026, 1, 7)),)}
    )
    path, _ = _prepared(tmp_path, packet=packet)
    _mapping(reserve_request(path, CUTOFF))
    first = _mapping(
        submit_reserved_scripted_proposal(
            path, _proposal(as_of=CUTOFF), recorded_at=CUTOFF + timedelta(seconds=1)
        )
    )
    assert first["decision"]["status"] == "accepted"
    next_cutoff = datetime(2026, 1, 6, 22, tzinfo=UTC)
    with Store(tmp_path / "research.sqlite") as store:
        _mapping(
            prepare_review(
                store,
                path,
                deterministic_memory_uuid7("next-study-review"),
                next_cutoff,
                "daily",
                symbol="ACME",
            )
        )
    second = _mapping(reserve_request(path, next_cutoff + timedelta(seconds=1)))
    assert second["request_status"] == "reserved_no_model_call"
    events = SQLiteLedger.open_existing(path).verified_events()
    assert (
        sum(event.event_type == "information.request_attempt" for event in events) == 2
    )


def test_reservation_refuses_malformed_review_proposal_identity(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request
    from drift.manager.book import (
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    payload = _mapping(thaw(events[-1].payload))
    payload["proposal_id"] = "not-a-uuid"
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-review-with-invalid-proposal",
        timestamp=CUTOFF,
        payload=payload,
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="identity"):
        _mapping(reserve_request(path, CUTOFF))
    assert ledger.verified_events()[-1].event_hash == review.event_hash


def test_reservation_refuses_review_with_noncanonical_key(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request
    from drift.manager.book import (
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-wrong-review-key",
        timestamp=CUTOFF,
        payload=_mapping(thaw(events[-1].payload)),
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="review.*key"):
        _mapping(reserve_request(path, CUTOFF))
    assert ledger.verified_events()[-1].event_hash == review.event_hash


def test_malformed_review_key_invalidates_retained_attempt(tmp_path: Path) -> None:
    from test_manager_cycle import _proposal

    from drift.manager.book import (
        INFORMATION_REQUEST_ATTEMPT,
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    payload = _mapping(thaw(events[-1].payload))
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-wrong-review-key",
        timestamp=CUTOFF,
        payload=payload,
        expected_previous_hash=events[-1].event_hash,
    )
    attempt = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REQUEST_ATTEMPT,
        dedup_key="information-request-attempt:2026-01-05",
        timestamp=CUTOFF,
        payload={
            "session_day": "2026-01-05",
            "review_hash": review.event_hash,
            "proposal_id": payload["proposal_id"],
            "context_sha256": payload["context_sha256"],
            "symbol": payload["symbol"],
        },
        expected_previous_hash=review.event_hash,
    )
    with pytest.raises(ValueError, match="malformed.*attempt"):
        _mapping(PortfolioManager.recover(path).propose(_proposal(as_of=CUTOFF)))
    assert ledger.verified_events()[-1].event_hash == attempt.event_hash


def test_non_utc_cutoff_is_normalized_for_reservation_and_handoff(
    tmp_path: Path,
) -> None:
    from datetime import timezone

    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.book import thaw

    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, _packet(), _study_mandate())
    local_cutoff = CUTOFF.astimezone(timezone(timedelta(hours=5, minutes=30)))
    with Store(tmp_path / "research.sqlite") as store:
        _mapping(
            prepare_review(store, path, BUY_ID, local_cutoff, "daily", symbol="ACME")
        )
    ledger = SQLiteLedger.open_existing(path)
    review = ledger.verified_events()[-1]
    assert review.timestamp == CUTOFF
    assert _mapping(thaw(review.payload))["as_of"] == CUTOFF.isoformat()
    _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    result = _mapping(
        submit_reserved_scripted_proposal(
            path, _proposal(as_of=CUTOFF), recorded_at=CUTOFF + timedelta(seconds=2)
        )
    )
    assert result["decision"]["status"] == "accepted"


def test_retained_legacy_non_utc_review_can_be_reserved_without_rewrite(
    tmp_path: Path,
) -> None:
    from datetime import timezone

    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event, replay
    from drift.serialization.canonical import content_hash

    path = tmp_path / "book.sqlite"
    manager, _ = PortfolioManager.open(path, _packet(), _study_mandate())
    context = _mapping(manager.context(CUTOFF))
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    local_cutoff = CUTOFF.astimezone(timezone(timedelta(hours=5, minutes=30)))
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{BUY_ID}",
        timestamp=CUTOFF,
        payload={
            "proposal_id": str(BUY_ID),
            "as_of": local_cutoff.isoformat(),
            "symbol": "ACME",
            "context": context,
            "context_sha256": content_hash(context),
            "limitations": ["Synthetic legacy fixture."],
        },
        expected_previous_hash=events[-1].event_hash,
    )
    result = _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    assert result["review_hash"] == review.event_hash
    decision = _mapping(
        submit_reserved_scripted_proposal(
            path, _proposal(as_of=CUTOFF), recorded_at=CUTOFF + timedelta(seconds=2)
        )
    )
    assert decision["decision"]["status"] == "accepted"
    assert ledger.verified_events()[1].event_hash == review.event_hash


def test_scripted_submission_refuses_review_with_noncanonical_key(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.decision import submit_reviewed_proposal
    from drift.manager.book import (
        INFORMATION_REVIEW,
        append_manager_event,
        replay,
        thaw,
    )

    path, _ = _prepared(tmp_path)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-wrong-review-key",
        timestamp=CUTOFF,
        payload=_mapping(thaw(events[-1].payload)),
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="review"):
        submit_reviewed_proposal(path, _proposal(as_of=CUTOFF))
    assert ledger.verified_events()[-1].event_hash == review.event_hash


@pytest.mark.parametrize(
    "saved_time", ["2026-01-05T22:00:00", "2026-01-06T03:31:00+05:30", "invalid"]
)
def test_reservation_refuses_ambiguous_or_different_review_time(
    tmp_path: Path, saved_time: str
) -> None:
    from drift.information.study_model import reserve_request
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event, replay
    from drift.serialization.canonical import content_hash

    path = tmp_path / "book.sqlite"
    manager, _ = PortfolioManager.open(path, _packet(), _study_mandate())
    context = _mapping(manager.context(CUTOFF))
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{BUY_ID}",
        timestamp=CUTOFF,
        payload={
            "proposal_id": str(BUY_ID),
            "as_of": saved_time,
            "symbol": "ACME",
            "context": context,
            "context_sha256": content_hash(context),
            "limitations": ["Synthetic fixture."],
        },
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="context or identity"):
        _mapping(reserve_request(path, CUTOFF + timedelta(seconds=1)))
    assert ledger.verified_events()[-1].event_hash == review.event_hash


def test_reservation_refuses_context_from_a_different_cutoff(tmp_path: Path) -> None:
    from drift.information.study_model import reserve_request
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event, replay
    from drift.serialization.canonical import content_hash

    path = tmp_path / "book.sqlite"
    manager, _ = PortfolioManager.open(path, _packet(), _study_mandate())
    context = _mapping(manager.context(CUTOFF + timedelta(hours=1)))
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{BUY_ID}",
        timestamp=CUTOFF,
        payload={
            "proposal_id": str(BUY_ID),
            "as_of": CUTOFF.isoformat(),
            "symbol": "ACME",
            "context": context,
            "context_sha256": content_hash(context),
            "limitations": ["Synthetic mismatched context."],
        },
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="context or identity"):
        _mapping(reserve_request(path, CUTOFF))
    assert ledger.verified_events()[-1].event_hash == review.event_hash


@pytest.mark.parametrize("delta", [timedelta(hours=-1), timedelta(hours=1)])
def test_direct_submission_refuses_review_event_at_different_instant(
    tmp_path: Path, delta: timedelta
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.decision import submit_reviewed_proposal
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event, replay
    from drift.serialization.canonical import content_hash

    path = tmp_path / "book.sqlite"
    manager, _ = PortfolioManager.open(path, _packet(), _study_mandate())
    context = _mapping(manager.context(CUTOFF))
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{BUY_ID}",
        timestamp=CUTOFF + delta,
        payload={
            "proposal_id": str(BUY_ID),
            "as_of": CUTOFF.isoformat(),
            "symbol": "ACME",
            "context": context,
            "context_sha256": content_hash(context),
            "limitations": ["Synthetic time mismatch."],
        },
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="review.*event.*time"):
        submit_reviewed_proposal(path, _proposal(as_of=CUTOFF))
    assert ledger.verified_events()[-1].event_hash == review.event_hash


def test_direct_scripted_submission_accepts_equivalent_aware_offsets(
    tmp_path: Path,
) -> None:
    from datetime import timezone

    from test_manager_cycle import _proposal

    from drift.information.decision import submit_reviewed_proposal
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event, replay
    from drift.serialization.canonical import content_hash

    path = tmp_path / "book.sqlite"
    manager, _ = PortfolioManager.open(path, _packet(), _study_mandate())
    local_cutoff = CUTOFF.astimezone(timezone(timedelta(hours=5, minutes=30)))
    context = _mapping(manager.context(local_cutoff))
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    review = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key=f"information-review:{BUY_ID}",
        timestamp=local_cutoff,
        payload={
            "proposal_id": str(BUY_ID),
            "as_of": local_cutoff.isoformat(),
            "symbol": "ACME",
            "context": context,
            "context_sha256": content_hash(context),
            "limitations": ["Synthetic offset fixture."],
        },
        expected_previous_hash=events[-1].event_hash,
    )
    result = _mapping(submit_reviewed_proposal(path, _proposal(as_of=local_cutoff)))
    assert result["status"] == "accepted" and result["fill"] is None
    events = ledger.verified_events()
    assert events[-2].event_hash == review.event_hash
    assert events[-1].timestamp == CUTOFF

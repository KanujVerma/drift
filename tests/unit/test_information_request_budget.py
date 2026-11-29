"""An isolated study reserves one model request without calling a model."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from test_information_postclose import _study_mandate
from test_manager_cycle import BUY_ID, _mandate, _packet

from drift.errors import DuplicateEventError, LedgerIntegrityError
from drift.information.decision import prepare_review
from drift.information.workflow import Store
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.service import PortfolioManager

CUTOFF = datetime(2026, 1, 5, 22, tzinfo=UTC)


def _prepared(tmp_path, *, study=True):
    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, _packet(), _study_mandate() if study else _mandate())
    with Store(tmp_path / "research.sqlite") as store:
        review = prepare_review(store, path, BUY_ID, CUTOFF, "daily", symbol="ACME")
    return path, review


def test_reservation_binds_the_review_and_survives_recovery(tmp_path):
    from drift.information.study_model import reserve_request

    path, review = _prepared(tmp_path)
    result = reserve_request(path, CUTOFF + timedelta(seconds=1))
    assert result["review_hash"] == review["review_hash"]
    assert result["context_sha256"]
    assert result["request_status"] == "reserved_no_model_call"
    events = SQLiteLedger.open_existing(path).verified_events()
    assert events[-1].event_hash == result["attempt_hash"]
    PortfolioManager.recover(path)
    before = events[-1].event_hash
    with pytest.raises(ValueError, match="already.*attempt"):
        reserve_request(path, CUTOFF + timedelta(seconds=2))
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize(
    "now", [CUTOFF - timedelta(seconds=1), datetime(2026, 1, 6, 14, 30, tzinfo=UTC)]
)
def test_reservation_refuses_outside_cutoff_and_next_open(tmp_path, now):
    from drift.information.study_model import reserve_request

    path, _ = _prepared(tmp_path)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="request window"):
        reserve_request(path, now)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


def test_reservation_refuses_nonstudy_book(tmp_path):
    from drift.information.study_model import reserve_request

    path, _ = _prepared(tmp_path, study=False)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="study"):
        reserve_request(path, CUTOFF + timedelta(seconds=1))
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


def test_concurrent_reservations_allow_only_one_attempt(tmp_path):
    from drift.information.study_model import reserve_request

    path, _ = _prepared(tmp_path)

    def attempt():
        try:
            return reserve_request(path, CUTOFF + timedelta(seconds=1))
        except (ValueError, DuplicateEventError, LedgerIntegrityError) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(isinstance(result, dict) for result in results) == 1
    events = SQLiteLedger.open_existing(path).verified_events()
    assert (
        sum(event.event_type == "information.request_attempt" for event in events) == 1
    )


def test_corrupt_review_context_is_refused_without_reservation(tmp_path):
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
    payload = thaw(events[-1].payload)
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
        reserve_request(path, CUTOFF + timedelta(seconds=1))
    assert ledger.verified_events()[-1].event_hash == before


def test_another_review_cannot_bypass_the_same_session_budget(tmp_path):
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
    reserve_request(path, CUTOFF + timedelta(seconds=1))
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_REVIEW,
        dedup_key="synthetic-second-review",
        timestamp=CUTOFF,
        payload=thaw(review.payload),
        expected_previous_hash=events[-1].event_hash,
    )
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="already.*attempt"):
        reserve_request(path, CUTOFF + timedelta(seconds=2))
    assert ledger.verified_events()[-1].event_hash == before


def test_backdated_review_after_later_ledger_activity_is_not_reserved(tmp_path):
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
    payload = thaw(events[-1].payload)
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
        reserve_request(path, CUTOFF + timedelta(hours=1, minutes=1))
    assert ledger.verified_events()[-1].event_hash == backdated.event_hash


def test_reserved_scripted_decision_is_bound_to_its_saved_review(tmp_path):
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.book import thaw

    path, review = _prepared(tmp_path)
    attempt = reserve_request(path, CUTOFF + timedelta(seconds=1))
    proposal = _proposal(as_of=CUTOFF)
    outcome = submit_reserved_scripted_proposal(path, proposal)
    assert outcome["request_status"] == "scripted_no_model_call"
    assert outcome["review_hash"] == review["review_hash"]
    assert outcome["attempt_hash"] == attempt["attempt_hash"]
    assert outcome["decision"]["status"] == "accepted"
    assert outcome["decision"]["fill"] is None
    events = SQLiteLedger.open_existing(path).verified_events()
    assert events[-2].event_hash == attempt["attempt_hash"]
    assert events[-1].event_type == "manager.decision"
    assert thaw(events[-1].payload)["proposal"]["inference"] == "scripted"
    with pytest.raises(ValueError, match="attempt"):
        submit_reserved_scripted_proposal(path, proposal)


@pytest.mark.parametrize(
    "change",
    [
        {"execution": "live"},
        {"inference": "native_supervised", "model_identity": "gpt-6.2-sol"},
        {"symbol": "BETA"},
        {"evidence_ids": ("invented",)},
    ],
)
def test_reserved_handoff_rejects_live_native_and_out_of_context(tmp_path, change):
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )

    path, _ = _prepared(tmp_path)
    attempt = reserve_request(path, CUTOFF + timedelta(seconds=1))
    proposal = _proposal(as_of=CUTOFF, **change)
    with pytest.raises(ValueError):
        submit_reserved_scripted_proposal(path, proposal)
    assert (
        SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
        == attempt["attempt_hash"]
    )


def test_reserved_handoff_rejects_unbound_attempt(tmp_path):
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
    review_payload = thaw(review.payload)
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
        submit_reserved_scripted_proposal(path, _proposal(as_of=CUTOFF))
    assert ledger.verified_events()[-1].event_hash == attempt.event_hash


def test_reserved_handoff_refuses_concurrent_head_change(tmp_path, monkeypatch):
    from test_manager_cycle import _proposal

    from drift.information.study_model import (
        reserve_request,
        submit_reserved_scripted_proposal,
    )
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event, replay

    path, _ = _prepared(tmp_path)
    reserve_request(path, CUTOFF + timedelta(seconds=1))
    original = PortfolioManager.propose

    def concurrent(self, proposal, **kwargs):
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
        submit_reserved_scripted_proposal(path, _proposal(as_of=CUTOFF))
    assert not any(
        event.event_type == "manager.decision"
        for event in SQLiteLedger.open_existing(path).verified_events()
    )

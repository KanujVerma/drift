"""Synthetic completion receipts for the offline paired study."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from test_information_paired_budget import _reserved_books
from test_information_request_budget import CUTOFF
from test_manager_cycle import BUY_ID, _proposal

from drift.information.paired_budget import create_budget, reserve_pair_attempt
from drift.prospective.config import MODELS
from drift.prospective.direct_responses import GeneratedProposal, SavedReview
from drift.serialization.canonical import content_hash


def _budget(tmp_path: Path) -> Path:
    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    for arm in ("research", "price"):
        reserve_pair_attempt(budget, arm, CUTOFF)
    return budget


def _mapping(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    assert all(isinstance(key, str) for key in value)
    return cast(dict[str, Any], value)


def _saved_review(snapshot: dict[str, object]) -> SavedReview:
    proposal_id = snapshot["proposal_id"]
    review_hash = snapshot["review_hash"]
    assert isinstance(proposal_id, str)
    assert isinstance(review_hash, str)
    return SavedReview(
        proposal_id=proposal_id,
        as_of=CUTOFF,
        review_hash=review_hash,
        instructions="Synthetic offline review only.",
        context=_mapping(snapshot["context"]),
    )


def _result(snapshot: dict[str, object], **changes: Any) -> GeneratedProposal:
    proposal = _proposal(
        as_of=CUTOFF,
        action="hold",
        quantity=0,
        evidence_ids=(),
        exit_conditions=(),
        inference="native_supervised",
        model_identity=MODELS["sol"],
    )
    values: dict[str, Any] = {
        "proposal": proposal,
        "review_hash": snapshot["review_hash"],
        "requested_model": "gpt-6.2-sol",
        "observed_model": "gpt-6.2-sol",
        "requested_effort": "xhigh",
        "observed_effort": "xhigh",
        "response_id": "resp-synthetic-001",
        "account_subject_sha256": "a" * 64,
        "client_id": "oaiapp_fixture",
    }
    values.update(changes)
    return GeneratedProposal(**values)


def test_native_receipt_is_bound_and_durable_without_network(tmp_path: Path) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion

    budget = _budget(tmp_path)
    with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
        receipt = _record_native_completion(
            db,
            snapshot,
            _result(snapshot),
            expected_subject_hash="a" * 64,
            expected_client_id="oaiapp_fixture",
            recorded_at=CUTOFF + timedelta(seconds=3),
        )
    with sqlite3.connect(budget) as db:
        stored, stored_hash = db.execute(
            "SELECT receipt_json, receipt_hash FROM completions WHERE arm = 'price'"
        ).fetchone()
    assert json.loads(stored) == receipt
    assert content_hash(receipt) == stored_hash
    assert receipt["review_hash"] == snapshot["review_hash"]
    assert receipt["attempt_hash"] == snapshot["attempt_hash"]
    assert receipt["context_sha256"] == snapshot["context_sha256"]
    assert receipt["response_id"] == "resp-synthetic-001"
    assert receipt["origin"] == "synthetic_fixture"
    assert _mapping(receipt["proposal"])["inference"] == "native_supervised"


@pytest.mark.parametrize(
    "change",
    [
        {"review_hash": "wrong"},
        {"observed_model": "other"},
        {"observed_effort": "high"},
        {"account_subject_sha256": "b" * 64},
        {"client_id": "oaiapp_other"},
        {"response_id": ""},
    ],
)
def test_native_receipt_refuses_unverified_runtime(
    tmp_path: Path, change: dict[str, str]
) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion

    budget = _budget(tmp_path)
    with pytest.raises(ValueError, match="completion"):
        with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
            _record_native_completion(
                db,
                snapshot,
                _result(snapshot, **change),
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )
    with sqlite3.connect(budget) as db:
        assert db.execute("SELECT COUNT(*) FROM completions").fetchone() == (0,)
        assert db.execute(
            "SELECT COUNT(*) FROM dispatches WHERE arm = 'price'"
        ).fetchone() == (1,)


def test_paired_completions_require_the_same_account(tmp_path: Path) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion

    budget = _budget(tmp_path)
    with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
        _record_native_completion(
            db,
            snapshot,
            _result(snapshot),
            expected_subject_hash="a" * 64,
            expected_client_id="oaiapp_fixture",
            recorded_at=CUTOFF + timedelta(seconds=3),
        )
    with pytest.raises(ValueError, match="account"):
        with _paired_request_transaction(budget, "research", CUTOFF) as (snapshot, db):
            _record_native_completion(
                db,
                snapshot,
                _result(
                    snapshot,
                    response_id="resp-synthetic-002",
                    account_subject_sha256="b" * 64,
                ),
                expected_subject_hash="b" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )
    with sqlite3.connect(budget) as db:
        assert db.execute("SELECT COUNT(*) FROM completions").fetchone() == (1,)


def test_native_receipt_refuses_out_of_context_citation(tmp_path: Path) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion

    budget = _budget(tmp_path)
    with pytest.raises(ValueError, match="completion"):
        with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
            proposal = _proposal(
                as_of=CUTOFF,
                evidence_ids=("hidden-source-id",),
                inference="native_supervised",
                model_identity=MODELS["sol"],
            )
            _record_native_completion(
                db,
                snapshot,
                _result(snapshot, proposal=proposal),
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )


def test_completion_transaction_failure_leaves_dispatch_spent(tmp_path: Path) -> None:
    from drift.information.paired_budget import (
        _paired_request_transaction,
        paired_request_snapshot,
    )
    from drift.information.paired_native import _record_native_completion

    budget = _budget(tmp_path)
    with pytest.raises(RuntimeError, match="synthetic"):
        with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
            _record_native_completion(
                db,
                snapshot,
                _result(snapshot),
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )
            raise RuntimeError("synthetic failure before receipt commit")
    with sqlite3.connect(budget) as db:
        assert db.execute("SELECT COUNT(*) FROM completions").fetchone() == (0,)
    with pytest.raises(ValueError, match="already dispatched"):
        with paired_request_snapshot(budget, "price", CUTOFF):
            pass


def test_native_receipt_refuses_changed_snapshot_symbol(tmp_path: Path) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion

    budget = _budget(tmp_path)
    with pytest.raises(ValueError, match="snapshot"):
        with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
            snapshot["symbol"] = "BETA"
            proposal = _proposal(
                as_of=CUTOFF,
                symbol="BETA",
                action="hold",
                quantity=0,
                evidence_ids=(),
                exit_conditions=(),
                inference="native_supervised",
                model_identity=MODELS["sol"],
            )
            _record_native_completion(
                db,
                snapshot,
                _result(snapshot, proposal=proposal),
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )


def test_native_receipt_from_existing_request_adapter_with_mock_transport(
    tmp_path: Path,
) -> None:
    import hashlib

    from test_direct_responses import client_for, completed, proposal, session

    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion
    from drift.prospective.direct_responses import _request

    budget = _budget(tmp_path)
    calls: list[httpx.Request] = []
    auth = session()
    with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
        review = _saved_review(snapshot)
        event = completed(review)
        answer = proposal(review)
        answer["symbol"] = "ACME"
        event["response"]["output"][0]["content"][0]["text"] = json.dumps(answer)
        with client_for([event], calls) as client:
            result = _request(client, auth, review, now=CUTOFF + timedelta(seconds=2))
        receipt = _record_native_completion(
            db,
            snapshot,
            result,
            expected_subject_hash=hashlib.sha256(auth.subject.encode()).hexdigest(),
            expected_client_id=auth.client_id,
            recorded_at=CUTOFF + timedelta(seconds=3),
        )
    assert len(calls) == 2
    body = json.loads(calls[1].content)
    assert json.loads(body["input"][0]["content"]) == snapshot["context"]
    assert "Filing excerpt" not in json.dumps(snapshot["context"])
    assert receipt["observed_model"] == "gpt-6.2-sol"
    assert receipt["observed_effort"] == "xhigh"


def test_two_mock_native_completions_keep_contexts_separate(tmp_path: Path) -> None:
    import hashlib

    from test_direct_responses import client_for, completed, proposal, session

    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import (
        _record_native_completion,
        submit_paired_native,
    )
    from drift.prospective.direct_responses import _request

    budget = _budget(tmp_path)
    auth = session()
    saved_contexts = {}
    for arm in ("price", "research"):
        calls: list[httpx.Request] = []
        with _paired_request_transaction(budget, arm, CUTOFF) as (snapshot, db):
            review = _saved_review(snapshot)
            event = completed(review)
            event["response"]["id"] = f"response-fixture-{arm}"
            answer = proposal(review)
            answer["symbol"] = "ACME"
            event["response"]["output"][0]["content"][0]["text"] = json.dumps(answer)
            with client_for([event], calls) as client:
                result = _request(
                    client, auth, review, now=CUTOFF + timedelta(seconds=2)
                )
            _record_native_completion(
                db,
                snapshot,
                result,
                expected_subject_hash=hashlib.sha256(auth.subject.encode()).hexdigest(),
                expected_client_id=auth.client_id,
                recorded_at=CUTOFF + timedelta(seconds=3),
            )
            saved_contexts[arm] = json.loads(
                json.loads(calls[1].content)["input"][0]["content"]
            )
    assert "Filing excerpt" not in json.dumps(saved_contexts["price"])
    assert "Filing excerpt" in json.dumps(saved_contexts["research"])
    with sqlite3.connect(budget) as db:
        rows = db.execute(
            "SELECT arm, receipt_json FROM completions ORDER BY arm"
        ).fetchall()
    assert [row[0] for row in rows] == ["price", "research"]
    assert (
        json.loads(rows[0][1])["account_subject_sha256"]
        == json.loads(rows[1][1])["account_subject_sha256"]
    )
    for arm in ("price", "research"):
        decision_outcome = submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
        assert _mapping(decision_outcome["decision"])["status"] == "accepted"
        assert (
            _mapping(decision_outcome["decision"])["information_completion_origin"]
            == "synthetic_fixture"
        )


def test_two_mock_native_receipts_reach_independent_simulated_decisions(
    tmp_path: Path,
) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import (
        _record_native_completion,
        submit_paired_native,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import DECISION, thaw
    from drift.manager.service import PortfolioManager

    budget = _budget(tmp_path)
    for arm in ("price", "research"):
        with _paired_request_transaction(budget, arm, CUTOFF) as (snapshot, db):
            _record_native_completion(
                db,
                snapshot,
                _result(snapshot, response_id=f"resp-{arm}"),
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )
    for arm in ("price", "research"):
        result = submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
        assert _mapping(result["decision"])["status"] == "accepted"
        book = tmp_path / arm / "book.sqlite"
        event = SQLiteLedger.open_existing(book).verified_events()[-1]
        assert event.event_type == DECISION
        assert (
            _mapping(thaw(event.payload)["proposal"])["inference"]
            == "native_supervised"
        )
        assert (
            thaw(event.payload)["information_completion_receipt_sha256"]
            == result["receipt_sha256"]
        )
        assert (
            thaw(event.payload)["information_completion_origin"] == "synthetic_fixture"
        )
        context = _mapping(
            PortfolioManager.recover(book).context(CUTOFF + timedelta(seconds=5))
        )
        assert (
            context["decisions"][-1]["information_completion_origin"]
            == "synthetic_fixture"
        )
    with pytest.raises(ValueError):
        submit_paired_native(
            budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=5)
        )


def _record_two_synthetic_completions(budget: Path) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion

    for arm in ("price", "research"):
        with _paired_request_transaction(budget, arm, CUTOFF) as (snapshot, db):
            _record_native_completion(
                db,
                snapshot,
                _result(snapshot, response_id=f"resp-{arm}"),
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )


def test_native_decision_requires_both_completions(tmp_path: Path) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import (
        _record_native_completion,
        submit_paired_native,
    )
    from drift.ledger.sqlite import SQLiteLedger

    budget = _budget(tmp_path)
    book = tmp_path / "price" / "book.sqlite"
    before = SQLiteLedger.open_existing(book).verified_events()[-1].event_hash
    with _paired_request_transaction(budget, "price", CUTOFF) as (snapshot, db):
        _record_native_completion(
            db,
            snapshot,
            _result(snapshot),
            expected_subject_hash="a" * 64,
            expected_client_id="oaiapp_fixture",
            recorded_at=CUTOFF + timedelta(seconds=3),
        )
    with pytest.raises(ValueError, match="both paired completions"):
        submit_paired_native(
            budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    assert SQLiteLedger.open_existing(book).verified_events()[-1].event_hash == before


def test_native_decision_rejects_modified_receipt_or_early_time(tmp_path: Path) -> None:
    from drift.information.paired_native import submit_paired_native
    from drift.ledger.sqlite import SQLiteLedger

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    book = tmp_path / "price" / "book.sqlite"
    before = SQLiteLedger.open_existing(book).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="follow both"):
        submit_paired_native(
            budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=3)
        )
    with sqlite3.connect(budget) as db:
        trigger_sql = db.execute(
            "SELECT sql FROM sqlite_schema WHERE name = 'completions_no_update'"
        ).fetchone()[0]
        db.execute("DROP TRIGGER completions_no_update")
        db.execute("UPDATE completions SET receipt_json = '{}' WHERE arm = 'price'")
        db.execute(trigger_sql)
    with pytest.raises(ValueError, match="receipt"):
        submit_paired_native(
            budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    assert SQLiteLedger.open_existing(book).verified_events()[-1].event_hash == before


def test_native_second_decision_refuses_intervening_other_book_change(
    tmp_path: Path,
) -> None:
    from drift.information.paired_native import submit_paired_native
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import REFLECTION, append_manager_event

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    submit_paired_native(
        budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
    )
    ledger = SQLiteLedger(tmp_path / "price" / "book.sqlite", create_schema=False)
    events = ledger.verified_events()
    append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type=REFLECTION,
        dedup_key="unmatched-after-first",
        timestamp=CUTOFF + timedelta(seconds=5),
        payload={},
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="history changed"):
        submit_paired_native(
            budget, "research", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=6)
        )


@pytest.mark.parametrize("record_at_close", [False, True])
@pytest.mark.parametrize("corrupt_mark", [False, True])
def test_mock_native_price_citation_reaches_provisional_fill(
    tmp_path: Path,
    record_at_close: bool,
    corrupt_mark: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from test_information_paired_budget import _custom_paired_reviews
    from test_information_postclose import _study_mandate
    from test_information_study_execution import OBSERVED, RECEIVED, RECORDED, STAMP
    from test_manager_cycle import _packet, _session

    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import (
        _record_native_completion,
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.information.study_execution import record_exploratory_fill
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager import service
    from drift.manager.book import DECISION, MARK, append_manager_event, thaw
    from drift.manager.models import EvidenceItem, ExitCondition, InvestmentProposal
    from drift.manager.service import PortfolioManager
    from drift.prospective.trade_identity import canonical_trade_id

    identity = canonical_trade_id("iex", "ACME", STAMP, "V", 42)
    trade = EvidenceItem(
        evidence_id=identity,
        kind="observation",
        symbol="ACME",
        observed_at=OBSERVED,
        available_at=RECEIVED,
        limitations=("Synthetic, not authenticated.",),
        summary="Synthetic trade",
        source_label="alpaca-trades-v2-iex",
        price="99.9",
        price_role="trade",
    )
    close = EvidenceItem(
        evidence_id="synthetic-session-close",
        kind="observation",
        symbol="ACME",
        observed_at=datetime(2026, 1, 6, 21, tzinfo=UTC),
        available_at=datetime(2026, 1, 6, 21, 1, tzinfo=UTC),
        limitations=("Synthetic, not authenticated.",),
        summary="Synthetic close",
        source_label="fixture",
        price="110",
        price_role="close",
    )
    packet = _packet()
    packet = packet.model_copy(
        update={
            "evidence": packet.evidence + (trade, close),
            "sessions": packet.sessions + (_session(date(2026, 1, 7)),),
        }
    )
    budget = _custom_paired_reviews(tmp_path, packet, _study_mandate(), "ACME", "ACME")
    for arm in ("price", "research"):
        with _paired_request_transaction(budget, arm, CUTOFF) as (snapshot, db):
            if arm == "price":
                alias = next(
                    item["evidence_id"]
                    for item in _mapping(snapshot["context"])["evidence"]
                    if item["symbol"] == "ACME" and item["price"] == "100"
                )
                proposal = _proposal(
                    as_of=CUTOFF,
                    evidence_ids=(alias,),
                    inference="native_supervised",
                    model_identity=MODELS["sol"],
                    thesis="Synthetic price fixture.",
                    exit_conditions=(
                        ExitCondition(kind="price_below", threshold="90"),
                    ),
                )
                result = _result(snapshot, proposal=proposal, response_id="resp-price")
            else:
                proposal = _proposal(
                    as_of=CUTOFF,
                    evidence_ids=("ev-close",),
                    inference="native_supervised",
                    model_identity=MODELS["sol"],
                    thesis="Synthetic research fixture.",
                    exit_conditions=(
                        ExitCondition(kind="price_below", threshold="90"),
                    ),
                )
                result = _result(
                    snapshot, proposal=proposal, response_id="resp-research"
                )
            _record_native_completion(
                db,
                snapshot,
                result,
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )
    for arm in ("price", "research"):
        outcome = submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
        assert _mapping(outcome["decision"])["status"] == "accepted"
    book = tmp_path / "price" / "book.sqlite"
    event = SQLiteLedger.open_existing(book).verified_events()[-1]
    assert _mapping(thaw(event.payload)["proposal"])["evidence_ids"] == ["ev-close"]
    body = json.dumps(
        {
            "trades": {
                "ACME": [
                    {"t": STAMP, "p": 99.9, "s": 10, "i": 42, "x": "V", "c": ["@"]}
                ]
            },
            "next_page_token": None,
        }
    ).encode()
    for arm in ("price", "research"):
        book = tmp_path / arm / "book.sqlite"
        recording_time = (
            datetime(2026, 1, 6, 21, tzinfo=UTC) if record_at_close else RECORDED
        )
        fill = record_exploratory_fill(
            book,
            BUY_ID,
            identity,
            body=body,
            received_at=RECEIVED,
            recorded_at=recording_time,
        )
        assert fill["status"] == "filled_provisional"
        assert fill["total_fee"] == "1.999"
    for arm in ("price", "research"):
        book = tmp_path / arm / "book.sqlite"

        def altered_mark(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("event_type") == MARK:
                payload = json.loads(json.dumps(kwargs["payload"]))
                payload["mark"][0]["evidence_hash"] = "0" * 64
                kwargs["payload"] = payload
            return append_manager_event(*args, **kwargs)

        with monkeypatch.context() as patch:
            if arm == "price" and corrupt_mark:
                patch.setattr(service, "append_manager_event", altered_mark)
            mark = _mapping(
                PortfolioManager.recover(book).mark(
                    datetime(2026, 1, 6, 21, 2, tzinfo=UTC)
                )
            )
        assert mark["status"] == "marked"
    if corrupt_mark:
        book = tmp_path / "price" / "book.sqlite"
        events = SQLiteLedger.open_existing(book).verified_events()
        decision = next(event for event in events if event.event_type == DECISION)
        saved = InvestmentProposal.model_validate_json(
            json.dumps(thaw(decision.payload)["proposal"])
        )
        with pytest.raises(ValueError, match="mark evidence"):
            validate_native_for_book(
                book, saved, decision.timestamp, allow_settled_history=True
            )
        return
    for arm in ("price", "research"):
        book = tmp_path / arm / "book.sqlite"
        events = SQLiteLedger.open_existing(book).verified_events()
        decision = next(event for event in events if event.event_type == DECISION)
        saved = InvestmentProposal.model_validate_json(
            json.dumps(thaw(decision.payload)["proposal"])
        )
        assert validate_native_for_book(
            book, saved, decision.timestamp, allow_settled_history=True
        )


def test_native_submission_refuses_other_book_change_after_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.information import paired_native
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import REFLECTION, append_manager_event

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    price = tmp_path / "price" / "book.sqlite"
    before = SQLiteLedger.open_existing(price).verified_events()[-1].event_hash
    original = paired_native._load_validated_pair
    calls = 0

    def change_other_after_validation(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        if calls == 3:
            other = SQLiteLedger(
                tmp_path / "research" / "book.sqlite", create_schema=False
            )
            events = other.verified_events()
            append_manager_event(
                other,
                book_id=events[0].entity_id,
                event_type=REFLECTION,
                dedup_key="change-after-validation",
                timestamp=CUTOFF + timedelta(seconds=4),
                payload={},
                expected_previous_hash=events[-1].event_hash,
            )
        return result

    monkeypatch.setattr(
        paired_native, "_load_validated_pair", change_other_after_validation
    )
    with pytest.raises(ValueError, match="changed"):
        paired_native.submit_paired_native(
            budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=5)
        )
    assert SQLiteLedger.open_existing(price).verified_events()[-1].event_hash == before


def test_native_submission_holds_other_book_through_decision_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from drift.information.paired_native import submit_paired_native
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager import service
    from drift.manager.book import DECISION, REFLECTION, append_manager_event

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    completed = threading.Event()
    errors: list[Exception] = []
    writers: list[threading.Thread] = []
    original = append_manager_event

    def write_other() -> None:
        try:
            ledger = SQLiteLedger(
                tmp_path / "research" / "book.sqlite", create_schema=False
            )
            events = ledger.verified_events()
            append_manager_event(
                ledger,
                book_id=events[0].entity_id,
                event_type=REFLECTION,
                dedup_key="other-during-decision",
                timestamp=CUTOFF + timedelta(seconds=5),
                payload={},
                expected_previous_hash=events[-1].event_hash,
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            completed.set()

    def append_with_concurrent_writer(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("event_type") == DECISION:
            thread = threading.Thread(target=write_other)
            writers.append(thread)
            thread.start()
            assert not completed.wait(0.3), "other book changed before decision append"
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "append_manager_event", append_with_concurrent_writer)
    try:
        result = submit_paired_native(
            budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
        assert _mapping(result["decision"])["status"] == "accepted"
    finally:
        for thread in writers:
            thread.join(timeout=10)
    assert completed.is_set()
    assert not errors


@pytest.mark.parametrize("_trial", range(3))
def test_concurrent_native_submissions_terminate_and_preserve_one_decision_per_arm(
    tmp_path: Path,
    _trial: int,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from drift.information.paired_native import submit_paired_native
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import DECISION

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    start = Barrier(2, timeout=5)

    def submit(arm: str) -> dict[str, object] | Exception:
        start.wait()
        try:
            return submit_paired_native(
                budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
            )
        except (ValueError, sqlite3.OperationalError) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {arm: pool.submit(submit, arm) for arm in ("price", "research")}
        results = {arm: future.result(timeout=30) for arm, future in futures.items()}
    assert any(isinstance(result, dict) for result in results.values())
    for arm, result in results.items():
        if isinstance(result, Exception):
            assert "changed" in str(result) or "locked" in str(result)
            result = submit_paired_native(
                budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=5)
            )
        assert _mapping(result["decision"])["status"] == "accepted"
    for arm in ("price", "research"):
        events = SQLiteLedger.open_existing(
            tmp_path / arm / "book.sqlite"
        ).verified_events()
        assert sum(event.event_type == DECISION for event in events) == 1


@pytest.mark.parametrize("late_seconds", [0, 1])
def test_native_pair_rejects_a_late_first_decision_before_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_seconds: int
) -> None:
    from datetime import UTC, datetime

    from drift.errors import LedgerIntegrityError
    from drift.information.paired_native import submit_paired_native
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager import service
    from drift.manager.book import DECISION, append_manager_event

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    original = append_manager_event
    late = datetime(2026, 1, 6, 14, 30, tzinfo=UTC) + timedelta(seconds=late_seconds)

    def late_append(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("event_type") == DECISION:
            kwargs["timestamp"] = late
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service, "append_manager_event", late_append)
        with pytest.raises(LedgerIntegrityError, match="recorded decision differs"):
            submit_paired_native(
                budget, "price", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
            )
    other = SQLiteLedger.open_existing(tmp_path / "research" / "book.sqlite")
    before = other.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="history|time"):
        submit_paired_native(
            budget, "research", CUTOFF, recorded_at=CUTOFF + timedelta(seconds=5)
        )
    assert other.verified_events()[-1].event_hash == before


@pytest.mark.parametrize("offsets", [(2,), (4,), (6, 5)])
def test_native_replay_rejects_backdated_post_decision_history(
    tmp_path: Path, offsets: tuple[int, ...]
) -> None:
    from drift.information.paired_native import (
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import REFLECTION, append_manager_event, thaw
    from drift.manager.models import InvestmentProposal

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    for arm in ("price", "research"):
        submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    book = tmp_path / "price" / "book.sqlite"
    ledger = SQLiteLedger(book, create_schema=False)
    events = ledger.verified_events()
    decision = events[-1]
    proposal = InvestmentProposal.model_validate_json(
        json.dumps(thaw(decision.payload)["proposal"])
    )
    head = decision.event_hash
    for index, offset in enumerate(offsets):
        appended = append_manager_event(
            ledger,
            book_id=events[0].entity_id,
            event_type=REFLECTION,
            dedup_key=f"backdated-after-native:{index}",
            timestamp=CUTOFF + timedelta(seconds=offset),
            payload={},
            expected_previous_hash=head,
        )
        head = appended.event_hash
    with pytest.raises(ValueError, match="history|time"):
        validate_native_for_book(
            book, proposal, decision.timestamp, allow_settled_history=True
        )


def test_paired_native_completions_reject_duplicate_response_ids(
    tmp_path: Path,
) -> None:
    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import _record_native_completion

    budget = _budget(tmp_path)
    for arm in ("price", "research"):
        if arm == "research":
            with pytest.raises(ValueError, match="completion already"):
                with _paired_request_transaction(budget, arm, CUTOFF) as (snapshot, db):
                    _record_native_completion(
                        db,
                        snapshot,
                        _result(snapshot, response_id="same-response"),
                        expected_subject_hash="a" * 64,
                        expected_client_id="oaiapp_fixture",
                        recorded_at=CUTOFF + timedelta(seconds=3),
                    )
        else:
            with _paired_request_transaction(budget, arm, CUTOFF) as (snapshot, db):
                _record_native_completion(
                    db,
                    snapshot,
                    _result(snapshot, response_id="same-response"),
                    expected_subject_hash="a" * 64,
                    expected_client_id="oaiapp_fixture",
                    recorded_at=CUTOFF + timedelta(seconds=3),
                )


@pytest.mark.parametrize(
    "event_kind", ["hidden-mark-fill", "unrelated-fill", "reflection"]
)
def test_native_replay_refuses_unvalidated_later_history(
    tmp_path: Path, event_kind: str
) -> None:
    from test_manager_cycle import ACME

    from drift.information.paired_native import (
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import (
        FILL,
        MARK,
        REFLECTION,
        Json,
        append_manager_event,
        apply_fill_json,
        replay,
        take_snapshot,
        thaw,
    )
    from drift.manager.models import InvestmentProposal

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    for arm in ("price", "research"):
        submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    book = tmp_path / "price" / "book.sqlite"
    ledger = SQLiteLedger(book, create_schema=False)
    events = ledger.verified_events()
    decision = events[-1]
    proposal = InvestmentProposal.model_validate_json(
        json.dumps(thaw(decision.payload)["proposal"])
    )
    packet, _, _, _, book_id, kernel = replay(events)
    if event_kind == "reflection":
        event_type = REFLECTION
        payload: dict[str, Json] = {}
    else:
        fill: dict[str, Json] = {
            "fill_price": "100",
            "quantity": 1,
            "security_id": str(ACME),
            "side": "buy",
            "transaction_costs": "1",
        }
        apply_fill_json(kernel, fill)
        event_type = MARK if event_kind == "hidden-mark-fill" else FILL
        payload = {
            "status": "filled",
            "proposal_id": "unrelated",
            "advances": [],
            "fill": fill,
            "mark": None,
            "snapshot": take_snapshot(kernel, packet),
        }
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=event_type,
        dedup_key=f"synthetic-later:{event_kind}",
        timestamp=CUTOFF + timedelta(seconds=5),
        payload=payload,
        expected_previous_hash=decision.event_hash,
    )
    with pytest.raises(ValueError, match="history"):
        validate_native_for_book(
            book, proposal, decision.timestamp, allow_settled_history=True
        )


@pytest.mark.parametrize("status", ["filled", "rejected"])
def test_native_replay_rejects_settlement_after_next_session(
    tmp_path: Path, status: str
) -> None:
    from datetime import UTC, datetime

    from test_manager_cycle import ACME

    from drift.information.paired_budget import _paired_request_transaction
    from drift.information.paired_native import (
        _record_native_completion,
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import (
        FILL,
        Json,
        append_manager_event,
        apply_fill_json,
        replay,
        take_snapshot,
        thaw,
    )
    from drift.manager.models import ExitCondition, InvestmentProposal

    budget = _budget(tmp_path)
    for arm in ("price", "research"):
        with _paired_request_transaction(budget, arm, CUTOFF) as (snapshot, db):
            if arm == "price":
                alias = next(
                    row["evidence_id"]
                    for row in _mapping(snapshot["context"])["evidence"]
                    if row["symbol"] == "ACME" and row["price"] == "100"
                )
                proposal = _proposal(
                    as_of=CUTOFF,
                    inference="native_supervised",
                    model_identity=MODELS["sol"],
                    evidence_ids=(alias,),
                    exit_conditions=(
                        ExitCondition(kind="price_below", threshold="90"),
                    ),
                )
                result = _result(snapshot, proposal=proposal, response_id="resp-price")
            else:
                result = _result(snapshot, response_id="resp-research")
            _record_native_completion(
                db,
                snapshot,
                result,
                expected_subject_hash="a" * 64,
                expected_client_id="oaiapp_fixture",
                recorded_at=CUTOFF + timedelta(seconds=3),
            )
    for arm in ("price", "research"):
        submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    book = tmp_path / "price" / "book.sqlite"
    ledger = SQLiteLedger(book, create_schema=False)
    events = ledger.verified_events()
    decision = events[-1]
    proposal = InvestmentProposal.model_validate_json(
        json.dumps(thaw(decision.payload)["proposal"])
    )
    packet, _, _, _, book_id, kernel = replay(events)
    fill: dict[str, Json] | None = None
    payload: dict[str, Json] = {
        "proposal_id": str(BUY_ID),
        "status": status,
        "price_evidence_id": "fixture-trade",
        "exploratory_receipt_sha256": "a" * 64,
    }
    if status == "filled":
        fill = {
            "fill_price": "100",
            "quantity": proposal.quantity,
            "security_id": str(ACME),
            "side": "buy",
            "transaction_costs": "1",
            "price_evidence_id": "fixture-trade",
        }
        apply_fill_json(kernel, fill)
        payload.update(
            {
                "fill": fill,
                "mark": None,
                "advances": [],
                "snapshot": take_snapshot(kernel, packet),
            }
        )
    else:
        payload["fill"] = None
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=FILL,
        dedup_key=f"fill:{BUY_ID}",
        timestamp=datetime(2026, 1, 6, 21, 0, 1, tzinfo=UTC),
        payload=payload,
        expected_previous_hash=decision.event_hash,
    )
    with pytest.raises(ValueError, match="next.*session"):
        validate_native_for_book(
            book, proposal, decision.timestamp, allow_settled_history=True
        )


def test_native_replay_rejects_ingest_with_wrong_event_time(tmp_path: Path) -> None:
    from test_information_study_matching import _extra

    from drift.information.paired_native import (
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import (
        INGEST,
        append_manager_event,
        identity_hash,
        model_json,
        thaw,
    )
    from drift.manager.models import IngestBatch, InvestmentProposal

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    for arm in ("price", "research"):
        submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    book = tmp_path / "price" / "book.sqlite"
    ledger = SQLiteLedger(book, create_schema=False)
    events = ledger.verified_events()
    decision = events[-1]
    proposal = InvestmentProposal.model_validate_json(
        json.dumps(thaw(decision.payload)["proposal"])
    )
    item = _extra(at=CUTOFF + timedelta(seconds=5))
    batch = IngestBatch(evidence=(item,))
    append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type=INGEST,
        dedup_key=f"ingest:{identity_hash(batch)}",
        timestamp=CUTOFF + timedelta(seconds=6),
        payload={"evidence": [model_json(item)], "benchmark": []},
        expected_previous_hash=decision.event_hash,
    )
    with pytest.raises(ValueError, match="ingest"):
        validate_native_for_book(
            book, proposal, decision.timestamp, allow_settled_history=True
        )


def test_native_replay_rejects_mark_before_a_fill(tmp_path: Path) -> None:
    from drift.information.paired_native import (
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import (
        MARK,
        append_manager_event,
        replay,
        take_snapshot,
        thaw,
    )
    from drift.manager.models import InvestmentProposal

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    for arm in ("price", "research"):
        submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    book = tmp_path / "price" / "book.sqlite"
    ledger = SQLiteLedger(book, create_schema=False)
    events = ledger.verified_events()
    decision = events[-1]
    proposal = InvestmentProposal.model_validate_json(
        json.dumps(thaw(decision.payload)["proposal"])
    )
    packet, _, _, _, book_id, kernel = replay(events)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=MARK,
        dedup_key="synthetic-empty-mark",
        timestamp=CUTOFF + timedelta(seconds=5),
        payload={
            "advances": [],
            "fill": None,
            "mark": None,
            "snapshot": take_snapshot(kernel, packet),
        },
        expected_previous_hash=decision.event_hash,
    )
    with pytest.raises(ValueError, match="mark"):
        validate_native_for_book(
            book, proposal, decision.timestamp, allow_settled_history=True
        )


def test_native_replay_allows_valid_post_decision_ingest(tmp_path: Path) -> None:
    from test_information_study_matching import _extra

    from drift.information.paired_native import (
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import thaw
    from drift.manager.models import IngestBatch, InvestmentProposal
    from drift.manager.service import PortfolioManager

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    for arm in ("price", "research"):
        submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    book = tmp_path / "price" / "book.sqlite"
    events = SQLiteLedger.open_existing(book).verified_events()
    decision = events[-1]
    proposal = InvestmentProposal.model_validate_json(
        json.dumps(thaw(decision.payload)["proposal"])
    )
    outcome = _mapping(
        PortfolioManager.recover(book).ingest(
            IngestBatch(evidence=(_extra(at=CUTOFF + timedelta(seconds=5)),))
        )
    )
    assert outcome["status"] == "ingested"
    assert validate_native_for_book(
        book, proposal, decision.timestamp, allow_settled_history=True
    )


def test_unrelated_later_ingest_does_not_change_the_saved_control_context(
    tmp_path: Path,
) -> None:
    from test_information_study_matching import _extra

    from drift.information.paired_native import (
        submit_paired_native,
        validate_native_for_book,
    )
    from drift.information.price_context import prepare_price_review
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import INFORMATION_REVIEW, thaw
    from drift.manager.models import IngestBatch, InvestmentProposal
    from drift.manager.service import PortfolioManager
    from drift.memory.recorder import deterministic_memory_uuid7

    budget = _budget(tmp_path)
    _record_two_synthetic_completions(budget)
    for arm in ("price", "research"):
        submit_paired_native(
            budget, arm, CUTOFF, recorded_at=CUTOFF + timedelta(seconds=4)
        )
    book = tmp_path / "price" / "book.sqlite"
    ledger = SQLiteLedger.open_existing(book)
    events = ledger.verified_events()
    review = next(event for event in events if event.event_type == INFORMATION_REVIEW)
    original_context = thaw(review.payload)["context"]
    decision = events[-1]
    proposal = InvestmentProposal.model_validate_json(
        json.dumps(thaw(decision.payload)["proposal"])
    )
    secret = "SYNTHETIC_LATER_NEWS_NOT_FOR_CONTROL"
    news = _extra(kind="news", at=CUTOFF + timedelta(seconds=5)).model_copy(
        update={"evidence_id": "later-news", "summary": secret}
    )
    outcome = _mapping(
        PortfolioManager.recover(book).ingest(IngestBatch(evidence=(news,)))
    )
    assert outcome["status"] == "ingested"
    assert validate_native_for_book(
        book, proposal, decision.timestamp, allow_settled_history=True
    )
    saved = next(
        event
        for event in ledger.verified_events()
        if event.event_type == INFORMATION_REVIEW
    )
    assert thaw(saved.payload)["context"] == original_context
    assert secret not in json.dumps(original_context)
    with pytest.raises(ValueError, match="first price-only"):
        prepare_price_review(
            book,
            deterministic_memory_uuid7("later-control"),
            CUTOFF + timedelta(days=1),
            symbol="ACME",
        )

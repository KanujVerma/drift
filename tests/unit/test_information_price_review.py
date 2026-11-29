"""A first price-only review binds citations without exposing source text."""

import json
from pathlib import Path
from typing import Any, cast

import pytest
from test_information_request_budget import CUTOFF
from test_information_study_matching import _books, _extra
from test_manager_cycle import BUY_ID, _proposal

from drift.information.study_model import reserve_request
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import thaw
from drift.manager.service import PortfolioManager


def _mapping(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    assert all(isinstance(key, str) for key in value)
    return cast(dict[str, Any], value)


def _rows(value: object) -> list[dict[str, Any]]:
    assert isinstance(value, list)
    return [_mapping(row) for row in value]


def test_first_price_review_isolated_and_reservable(tmp_path: Path) -> None:
    from datetime import timedelta

    from drift.information.price_context import prepare_price_review

    secret = "SECRET_RESEARCH_IDENTIFIER"
    extra = (
        _extra(kind="news").model_copy(update={"summary": secret}),
        _extra().model_copy(
            update={
                "evidence_id": secret,
                "summary": secret,
                "source_label": secret,
                "limitations": (secret,),
            }
        ),
    )
    _, book = _books(tmp_path, extra=extra)
    result = prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")
    assert secret not in json.dumps(result["context"])
    event = SQLiteLedger.open_existing(book).verified_events()[-1]
    payload = thaw(event.payload)
    assert payload["arm"] == "price"
    citation_map = _mapping(payload["citation_map"])
    context = _mapping(payload["context"])
    assert secret in citation_map.values()
    assert secret not in json.dumps(payload["context"])
    assert {row["evidence_id"] for row in _rows(context["evidence"])} == set(
        citation_map
    )
    assert (
        reserve_request(book, CUTOFF + timedelta(seconds=1))["review_hash"]
        == event.event_hash
    )


def test_price_review_refuses_unverified_prior_decisions(tmp_path: Path) -> None:
    from drift.information.price_context import prepare_price_review

    _, book = _books(tmp_path)
    PortfolioManager.recover(book).propose(_proposal())
    before = SQLiteLedger.open_existing(book).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="first price-only"):
        prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")
    assert SQLiteLedger.open_existing(book).verified_events()[-1].event_hash == before


def test_distinct_offline_reviews_share_a_reservation_authority(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from test_information_decision import _feed

    from drift.information.decision import prepare_review
    from drift.information.paired_budget import (
        create_budget,
        paired_request_snapshot,
        reserve_pair_attempt,
    )
    from drift.information.price_context import prepare_price_review
    from drift.information.study_model import submit_reserved_scripted_proposal
    from drift.information.workflow import Store

    research, price = _books(tmp_path)
    research.parent.rename(tmp_path / "research")
    price.parent.rename(tmp_path / "price")
    research = tmp_path / "research" / "book.sqlite"
    price = tmp_path / "price" / "book.sqlite"
    received = datetime(2026, 1, 5, 19, tzinfo=UTC)
    body, event = _feed("test-news", "SECRET_RESEARCH_TEXT", received)
    with Store(tmp_path / "research-cache.sqlite") as store:
        store.record("fed", body, received, (event,))
        research_review = prepare_review(
            store, research, BUY_ID, CUTOFF, "daily", symbol="ACME"
        )
    price_review = prepare_price_review(price, BUY_ID, CUTOFF, symbol="ACME")
    assert "SECRET_RESEARCH_TEXT" in json.dumps(research_review["context"])
    assert "SECRET_RESEARCH_TEXT" not in json.dumps(price_review["context"])
    for book in (research, price):
        reserve_request(book, CUTOFF + timedelta(seconds=1))
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=research, price_book=price)
    assert (
        reserve_pair_attempt(budget, "research", CUTOFF)["review_hash"]
        == research_review["review_hash"]
    )
    assert (
        reserve_pair_attempt(budget, "price", CUTOFF)["review_hash"]
        == price_review["review_hash"]
    )
    with pytest.raises(ValueError, match="already"):
        reserve_pair_attempt(budget, "price", CUTOFF)
    with paired_request_snapshot(budget, "price", CUTOFF) as snapshot:
        assert "SECRET_RESEARCH_TEXT" not in json.dumps(snapshot["context"])
    with paired_request_snapshot(budget, "research", CUTOFF) as snapshot:
        assert "SECRET_RESEARCH_TEXT" in json.dumps(snapshot["context"])
    for book in (research, price):
        proposal = _proposal(
            as_of=CUTOFF, action="hold", quantity=0, evidence_ids=(), exit_conditions=()
        )
        decision = submit_reserved_scripted_proposal(
            book, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
        )
        assert decision["request_status"] == "scripted_no_model_call"
        assert _mapping(decision["decision"])["status"] == "accepted"


def test_price_review_rejects_other_request_history(tmp_path: Path) -> None:
    from datetime import timedelta

    from test_manager_cycle import OPEN

    from drift.information.price_context import prepare_price_review
    from drift.manager.book import PROSPECTIVE_REQUEST_ATTEMPT, append_manager_event

    _, book = _books(tmp_path)
    ledger = SQLiteLedger(book, create_schema=False)
    events = ledger.verified_events()
    append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type=PROSPECTIVE_REQUEST_ATTEMPT,
        dedup_key="older-other-request",
        timestamp=OPEN + timedelta(seconds=2),
        payload={},
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="first price-only"):
        prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")


def test_price_reservation_refuses_a_research_review(tmp_path: Path) -> None:
    from datetime import timedelta

    from drift.information.decision import prepare_review
    from drift.information.paired_budget import create_budget, reserve_pair_attempt
    from drift.information.workflow import Store

    research, price = _books(tmp_path)
    research.parent.rename(tmp_path / "research")
    price.parent.rename(tmp_path / "price")
    research = tmp_path / "research" / "book.sqlite"
    price = tmp_path / "price" / "book.sqlite"
    with Store(tmp_path / "cache.sqlite") as store:
        prepare_review(store, price, BUY_ID, CUTOFF, "daily", symbol="ACME")
    reserve_request(price, CUTOFF + timedelta(seconds=1))
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=research, price_book=price)
    with pytest.raises(ValueError, match="price.*review"):
        reserve_pair_attempt(budget, "price", CUTOFF)


def test_scripted_price_trade_translates_citation_to_its_source(tmp_path: Path) -> None:
    from datetime import timedelta

    from drift.information.price_context import prepare_price_review
    from drift.information.study_model import submit_reserved_scripted_proposal
    from drift.manager.models import ExitCondition

    _, book = _books(tmp_path)
    review = prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")
    citation = next(
        row["evidence_id"]
        for row in _rows(_mapping(review["context"])["evidence"])
        if row["symbol"] == "ACME" and row["price"] == "100"
    )
    reserve_request(book, CUTOFF + timedelta(seconds=1))
    proposal = _proposal(
        as_of=CUTOFF,
        evidence_ids=(citation,),
        thesis="Price-only fixture.",
        exit_conditions=(ExitCondition(kind="price_below", threshold="90"),),
    )
    result = submit_reserved_scripted_proposal(
        book, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
    )
    assert _mapping(result["decision"])["status"] == "accepted"
    event = SQLiteLedger.open_existing(book).verified_events()[-1]
    assert _mapping(thaw(event.payload)["proposal"])["evidence_ids"] == ["ev-close"]


@pytest.mark.parametrize("bad_source", ["ev-fund", "ev-stale"])
def test_price_citation_map_cannot_be_changed_to_another_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_source: str
) -> None:
    from datetime import timedelta

    from drift.information import price_context
    from drift.information.study_model import submit_reserved_scripted_proposal
    from drift.manager.book import append_manager_event
    from drift.manager.models import ExitCondition

    _, book = _books(tmp_path)
    append = append_manager_event

    def altered_append(*args: Any, **kwargs: Any) -> Any:
        payload = kwargs["payload"]
        alias = next(
            k for k, source in payload["citation_map"].items() if source == "ev-close"
        )
        payload["citation_map"][alias] = bad_source
        return append(*args, **kwargs)

    monkeypatch.setattr(price_context, "append_manager_event", altered_append)
    review = price_context.prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")
    citation = next(
        row["evidence_id"]
        for row in _rows(_mapping(review["context"])["evidence"])
        if row["symbol"] == "ACME" and row["price"] == "100"
    )
    reserve_request(book, CUTOFF + timedelta(seconds=1))
    head = SQLiteLedger.open_existing(book).verified_events()[-1].event_hash
    proposal = _proposal(
        as_of=CUTOFF,
        evidence_ids=(citation,),
        exit_conditions=(ExitCondition(kind="price_below", threshold="90"),),
    )
    with pytest.raises(ValueError, match="citation map"):
        submit_reserved_scripted_proposal(
            book, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
        )
    assert SQLiteLedger.open_existing(book).verified_events()[-1].event_hash == head


def test_research_reservation_refuses_a_price_review(tmp_path: Path) -> None:
    from datetime import timedelta

    from drift.information.paired_budget import create_budget, reserve_pair_attempt
    from drift.information.price_context import prepare_price_review

    research, price = _books(tmp_path)
    research.parent.rename(tmp_path / "research")
    price.parent.rename(tmp_path / "price")
    research = tmp_path / "research" / "book.sqlite"
    price = tmp_path / "price" / "book.sqlite"
    prepare_price_review(research, BUY_ID, CUTOFF, symbol="ACME")
    reserve_request(research, CUTOFF + timedelta(seconds=1))
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=research, price_book=price)
    with pytest.raises(ValueError, match="research review"):
        reserve_pair_attempt(budget, "research", CUTOFF)


def test_cited_price_decision_reaches_provisional_execution(tmp_path: Path) -> None:
    from datetime import timedelta

    from test_information_study_execution import OBSERVED, RECEIVED, RECORDED, STAMP

    from drift.information.price_context import prepare_price_review
    from drift.information.study_execution import record_exploratory_fill
    from drift.information.study_model import submit_reserved_scripted_proposal
    from drift.manager.models import EvidenceItem, ExitCondition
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
    _, book = _books(tmp_path, extra=(trade,))
    review = prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")
    alias = next(
        item["evidence_id"]
        for item in _rows(_mapping(review["context"])["evidence"])
        if item["symbol"] == "ACME" and item["price"] == "100"
    )
    reserve_request(book, CUTOFF + timedelta(seconds=1))
    proposal = _proposal(
        as_of=CUTOFF,
        evidence_ids=(alias,),
        exit_conditions=(ExitCondition(kind="price_below", threshold="90"),),
    )
    decision = submit_reserved_scripted_proposal(
        book, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
    )
    assert _mapping(decision["decision"])["status"] == "accepted"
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
    fill = record_exploratory_fill(
        book, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    assert fill["status"] == "filled_provisional"
    assert fill["total_fee"] == "1.999"


def test_first_price_review_refuses_fill_hidden_in_mark(tmp_path: Path) -> None:
    from datetime import timedelta

    from test_manager_cycle import ACME, OPEN

    from drift.information.price_context import prepare_price_review
    from drift.manager.book import (
        MARK,
        Json,
        append_manager_event,
        apply_fill_json,
        replay,
        take_snapshot,
    )

    _, book = _books(tmp_path)
    ledger = SQLiteLedger(book, create_schema=False)
    events = ledger.verified_events()
    packet, _, _, _, book_id, kernel = replay(events)
    fill: dict[str, Json] = {
        "fill_price": "100",
        "quantity": 10,
        "security_id": str(ACME),
        "side": "buy",
        "transaction_costs": "1",
    }
    apply_fill_json(kernel, fill)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=MARK,
        dedup_key="malformed-mark-fill",
        timestamp=OPEN + timedelta(seconds=2),
        payload={
            "advances": [],
            "fill": fill,
            "mark": None,
            "snapshot": take_snapshot(kernel, packet),
        },
        expected_previous_hash=events[-1].event_hash,
    )
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="first price-only"):
        prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")
    assert ledger.verified_events()[-1].event_hash == before


def test_first_review_can_start_on_a_later_declared_session(tmp_path: Path) -> None:
    from datetime import UTC, date, datetime

    from test_information_postclose import _study_mandate
    from test_manager_cycle import _packet, _session

    from drift.information.price_context import prepare_price_review

    packet = _packet()
    packet = packet.model_copy(
        update={"sessions": packet.sessions + (_session(date(2026, 1, 7)),)}
    )
    book = tmp_path / "book.sqlite"
    PortfolioManager.open(book, packet, _study_mandate())
    later_cutoff = datetime(2026, 1, 6, 22, tzinfo=UTC)
    review = prepare_price_review(book, BUY_ID, later_cutoff, symbol="ACME")
    assert _mapping(review["context"])["as_of"] == later_cutoff.isoformat()

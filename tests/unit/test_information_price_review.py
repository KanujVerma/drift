"""A first price-only review binds citations without exposing source text."""

import json

import pytest
from test_information_request_budget import CUTOFF
from test_information_study_matching import _books, _extra
from test_manager_cycle import BUY_ID, _proposal

from drift.information.study_model import reserve_request
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import thaw
from drift.manager.service import PortfolioManager


def test_first_price_review_isolated_and_reservable(tmp_path):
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
    assert secret in payload["citation_map"].values()
    assert secret not in json.dumps(payload["context"])
    assert {row["evidence_id"] for row in payload["context"]["evidence"]} == set(
        payload["citation_map"]
    )
    assert (
        reserve_request(book, CUTOFF + timedelta(seconds=1))["review_hash"]
        == event.event_hash
    )


def test_price_review_refuses_unverified_prior_decisions(tmp_path):
    from drift.information.price_context import prepare_price_review

    _, book = _books(tmp_path)
    PortfolioManager.recover(book).propose(_proposal())
    before = SQLiteLedger.open_existing(book).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="first price-only"):
        prepare_price_review(book, BUY_ID, CUTOFF, symbol="ACME")
    assert SQLiteLedger.open_existing(book).verified_events()[-1].event_hash == before


def test_distinct_offline_reviews_share_a_reservation_authority(tmp_path):
    from datetime import UTC, datetime, timedelta

    from test_information_decision import _feed

    from drift.information.decision import prepare_review
    from drift.information.paired_budget import create_budget, reserve_pair_attempt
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
    for book in (research, price):
        proposal = _proposal(
            as_of=CUTOFF, action="hold", quantity=0, evidence_ids=(), exit_conditions=()
        )
        decision = submit_reserved_scripted_proposal(
            book, proposal, recorded_at=CUTOFF + timedelta(seconds=2)
        )
        assert decision["request_status"] == "scripted_no_model_call"
        assert decision["decision"]["status"] == "accepted"

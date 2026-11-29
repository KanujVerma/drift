"""Official research is bounded by when a source response was received."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from drift.research.official import events_from_receipt, select_events


def test_feed_receipt_is_invisible_until_received_and_reassessment_is_targeted() -> (
    None
):
    feed = b"""<rss><channel><item><title>Inflation release</title>
    <link>https://www.bls.gov/news.release/cpi.htm</link>
    <guid>cpi-1</guid><pubDate>Fri, 27 Nov 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>"""
    received = datetime(2026, 11, 29, 18, tzinfo=UTC)
    rows = events_from_receipt("bls", feed, received)
    assert len(rows) == 1
    assert select_events(rows, datetime(2026, 11, 29, 17, tzinfo=UTC)) == ()
    assert select_events(rows, received) == rows
    assert select_events(rows, received, event_id=rows[0].event_id) == rows
    assert select_events(rows, received, event_id="other") == ()
    assert rows[0].source_url == "https://www.bls.gov/news.release/cpi.htm"
    assert rows[0].received_at == received


def test_foreign_feed_links_and_xml_entities_are_not_admitted() -> None:
    received = datetime(2026, 11, 29, 18, tzinfo=UTC)
    bad = b"""<rss><channel><item><title>Bad</title><link>https://evil.example/</link>
      <guid>bad</guid><pubDate>Fri, 27 Nov 2026 12:00:00 GMT</pubDate>
    </item></channel></rss>"""
    assert events_from_receipt("bls", bad, received) == ()
    with pytest.raises(ValueError):
        events_from_receipt("bls", b"<!DOCTYPE foo><rss/>", received)


def test_sec_earnings_metadata_is_identity_checked_and_received_before_use() -> None:
    import json

    payload = {
        "cik": "320193",
        "tickers": ["AAPL"],
        "filings": {
            "recent": {
                "form": ["8-K", "10-Q"],
                "accessionNumber": ["0000320193-26-000001", "0000320193-26-000002"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z", "2026-11-27T12:01:00Z"],
                "items": ["2.02,9.01", ""],
                "primaryDocument": ["report.htm", "quarter.htm"],
            }
        },
    }
    received = datetime(2026, 11, 29, 18, tzinfo=UTC)
    rows = events_from_receipt(
        "sec", json.dumps(payload).encode(), received, symbol="AAPL"
    )
    assert len(rows) == 1
    assert rows[0].symbol == "AAPL"
    assert rows[0].available_at == received
    assert "0000320193-26-000001" in rows[0].event_id
    assert select_events(rows, datetime(2026, 11, 29, 17, tzinfo=UTC)) == ()
    payload["cik"] = "999999"
    with pytest.raises(ValueError, match="identity"):
        events_from_receipt(
            "sec", json.dumps(payload).encode(), received, symbol="AAPL"
        )


def test_latest_known_revision_and_event_change_are_cutoff_safe() -> None:
    from dataclasses import replace

    feed = b"""<rss><channel><item><title>First</title>
    <link>https://www.bls.gov/news.release/cpi.htm</link><guid>same</guid>
    <pubDate>Fri, 27 Nov 2026 12:00:00 GMT</pubDate></item></channel></rss>"""
    first_time = datetime(2026, 11, 29, 17, tzinfo=UTC)
    later = datetime(2026, 11, 29, 18, tzinfo=UTC)
    original = events_from_receipt("bls", feed, first_time)[0]
    revised = replace(original, title="Revised", received_at=later, available_at=later)
    assert select_events((original, revised), first_time) == (original,)
    assert select_events((original, revised), later) == (revised,)


def test_capture_uses_fixed_official_url_and_retains_response() -> None:
    import httpx

    from drift.research.official import capture

    feed = b"<rss><channel/></rss>"
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, content=feed)

    now = datetime(2026, 11, 29, 18, tzinfo=UTC)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        receipt = capture("bls", client=client, clock=lambda: now)
    assert seen == ["https://www.bls.gov/feed/cpi.rss"]
    assert receipt.body == feed
    assert receipt.received_at == now
    assert receipt.events() == ()


def test_sec_capture_requires_identifying_contact_before_request() -> None:
    import httpx

    from drift.research.official import capture

    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError("network request should not be made")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ValueError, match="contact"):
            capture("sec", symbol="AAPL", client=client, contact="research@example.com")


def test_native_ledger_review_keeps_control_research_free(tmp_path: Path) -> None:
    import httpx
    from test_manager_cycle import BUY_AT, OPEN, _mandate, _packet

    from drift.manager.service import PortfolioManager
    from drift.research.official import capture
    from drift.research.official_decision import prepare_review

    packet = _packet()
    packet = packet.model_copy(
        update={
            "evidence": tuple(
                item for item in packet.evidence if item.kind == "observation"
            )
        }
    )
    mandate = _mandate().model_copy(
        update={"fill_price_source": "post_decision_execution"}
    )
    control_path, research_path = (
        tmp_path / "control.sqlite",
        tmp_path / "research.sqlite",
    )
    PortfolioManager.open(control_path, packet, mandate)
    PortfolioManager.open(research_path, packet, mandate)
    feed = b"""<rss><channel><item><title>CPI release</title>
    <link>https://www.bls.gov/news.release/cpi.htm</link><guid>one</guid>
    <pubDate>Mon, 05 Jan 2026 14:00:00 GMT</pubDate></item></channel></rss>"""
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=feed))
    ) as client:
        receipt = capture("bls", client=client, clock=lambda: OPEN)
    control = prepare_review(control_path, BUY_AT, arm="control", receipts=())
    research = prepare_review(
        research_path, BUY_AT, arm="research", receipts=(receipt,)
    )
    assert "official_research" not in control.context
    assert (
        research.context["official_research"]["evidence"][0]["title"] == "CPI release"
    )
    assert control.context["book"] == research.context["book"]
    assert control.context["evidence"] == research.context["evidence"]
    recovered = PortfolioManager.recover(control_path).context(BUY_AT)
    assert isinstance(recovered, dict) and recovered["evidence"]


def test_response_is_bound_to_review_and_decision_uses_completion_time(
    tmp_path: Path,
) -> None:
    from datetime import timedelta
    from uuid import UUID

    from test_manager_cycle import BUY_AT, TUESDAY_AT, _mandate, _packet, _proposal

    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import DECISION, thaw
    from drift.manager.service import PortfolioManager
    from drift.prospective.config import MODELS
    from drift.prospective.direct_responses import GeneratedProposal
    from drift.research.official_decision import (
        begin_review,
        complete_review,
        prepare_review,
    )

    packet = _packet()
    packet = packet.model_copy(
        update={
            "evidence": tuple(
                item for item in packet.evidence if item.kind == "observation"
            )
        }
    )
    mandate = _mandate().model_copy(
        update={"fill_price_source": "post_decision_execution"}
    )
    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, packet, mandate)
    review = prepare_review(path, BUY_AT, arm="control")
    proposal = _proposal(
        proposal_id=UUID(review.saved.proposal_id),
        as_of=BUY_AT,
        action="hold",
        quantity=0,
        evidence_ids=(),
        exit_conditions=(),
        inference="native_supervised",
        model_identity=MODELS["sol"],
    )
    result = GeneratedProposal(
        proposal,
        review.saved.review_hash,
        "gpt-6.2-sol",
        "gpt-6.2-sol",
        "xhigh",
        "xhigh",
        "resp-test",
        "test-account",
        "test-client",
    )
    saved = begin_review(path, started_at=BUY_AT)
    assert saved.review_hash == review.saved.review_hash
    with pytest.raises(ValueError, match="review"):
        begin_review(path, started_at=BUY_AT)
    completion = BUY_AT + timedelta(minutes=1)
    complete_review(path, result, completed_at=completion)
    events = SQLiteLedger.open_existing(path).verified_events()
    decision = next(event for event in events if event.event_type == DECISION)
    assert decision.timestamp == completion
    recorded_proposal = thaw(decision.payload)["proposal"]
    assert isinstance(recorded_proposal, dict)
    assert recorded_proposal["as_of"] == completion.isoformat().replace("+00:00", "Z")
    recovered = PortfolioManager.recover(path).context(completion)
    assert isinstance(recovered, dict) and recovered["decisions"]
    with pytest.raises(ValueError, match="review"):
        complete_review(path, result, completed_at=completion)
    later = prepare_review(path, TUESDAY_AT, arm="control")
    assert "official_research" not in later.context
    assert later.context["decisions"]


def test_change_detection_ignores_repeat_receipts_and_finds_revisions() -> None:
    from dataclasses import replace
    from datetime import timedelta

    from drift.research.official import changed_events

    feed = b"""<rss><channel><item><title>First</title>
    <link>https://www.bls.gov/news.release/cpi.htm</link><guid>one</guid>
    <pubDate>Fri, 27 Nov 2026 12:00:00 GMT</pubDate></item></channel></rss>"""
    start = datetime(2026, 11, 29, 17, tzinfo=UTC)
    repeated_at = start + timedelta(minutes=1)
    revised_at = start + timedelta(minutes=2)
    first = events_from_receipt("bls", feed, start)[0]
    repeated = replace(first, received_at=repeated_at, available_at=repeated_at)
    revised = replace(
        first, title="Changed", received_at=revised_at, available_at=revised_at
    )
    assert changed_events((first, repeated, revised), start, repeated_at) == ()
    assert changed_events((first, repeated, revised), repeated_at, revised_at) == (
        first.event_id,
    )
    reverted_at = revised_at + timedelta(minutes=1)
    reverted = replace(first, received_at=reverted_at, available_at=reverted_at)
    assert changed_events((first, revised, reverted), start, reverted_at) == (
        first.event_id,
    )


def test_recorded_completion_can_recover_without_a_second_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta
    from uuid import UUID

    from test_manager_cycle import BUY_AT, _mandate, _packet, _proposal

    from drift.manager.service import PortfolioManager
    from drift.prospective.config import MODELS
    from drift.prospective.direct_responses import GeneratedProposal
    from drift.research.official_decision import (
        begin_review,
        complete_review,
        prepare_review,
        recover_completion,
    )

    packet = _packet().model_copy(
        update={
            "evidence": tuple(e for e in _packet().evidence if e.kind == "observation")
        }
    )
    mandate = _mandate().model_copy(
        update={"fill_price_source": "post_decision_execution"}
    )
    path = tmp_path / "recover.sqlite"
    PortfolioManager.open(path, packet, mandate)
    review = prepare_review(path, BUY_AT, arm="control")
    proposal = _proposal(
        proposal_id=UUID(review.saved.proposal_id),
        as_of=BUY_AT,
        action="hold",
        quantity=0,
        evidence_ids=(),
        exit_conditions=(),
        inference="native_supervised",
        model_identity=MODELS["sol"],
    )
    response = GeneratedProposal(
        proposal,
        review.saved.review_hash,
        "gpt-6.2-sol",
        "gpt-6.2-sol",
        "xhigh",
        "xhigh",
        "resp-test",
        "test-account",
        "test-client",
    )
    begin_review(path, started_at=BUY_AT)
    original = PortfolioManager.propose

    def fail_once(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated interruption")

    monkeypatch.setattr(PortfolioManager, "propose", fail_once)
    with pytest.raises(RuntimeError, match="interruption"):
        complete_review(path, response, completed_at=BUY_AT + timedelta(minutes=1))
    monkeypatch.setattr(PortfolioManager, "propose", original)
    result = recover_completion(path)
    assert isinstance(result, dict) and result["status"] == "accepted"
    with pytest.raises(ValueError, match="completion"):
        recover_completion(path)


def test_failed_request_is_retained_and_allows_a_later_review(tmp_path: Path) -> None:
    from datetime import timedelta

    from test_manager_cycle import BUY_AT, _mandate, _packet

    from drift.manager.service import PortfolioManager
    from drift.research.official_decision import (
        begin_review,
        fail_attempt,
        prepare_review,
    )

    packet = _packet().model_copy(
        update={
            "evidence": tuple(e for e in _packet().evidence if e.kind == "observation")
        }
    )
    mandate = _mandate().model_copy(
        update={"fill_price_source": "post_decision_execution"}
    )
    path = tmp_path / "failure.sqlite"
    PortfolioManager.open(path, packet, mandate)
    prepare_review(path, BUY_AT, arm="control")
    begin_review(path, started_at=BUY_AT)
    fail_attempt(path, failed_at=BUY_AT + timedelta(seconds=1), kind="validation")
    later = prepare_review(path, BUY_AT + timedelta(minutes=1), arm="control")
    assert "official_research" not in later.context

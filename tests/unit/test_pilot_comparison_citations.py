"""Comparison evidence in a saved supervised review stays separate from support."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from test_manager_cycle import BUY_AT, OPEN, _evidence, _mandate, _packet, _proposal
from test_prospective_pilot_safety import collection

from drift.manager.decide import Decision, RecordedOutcome, decide_proposal
from drift.manager.models import (
    EvidenceItem,
    ExitCondition,
    IngestBatch,
    InvestmentProposal,
)
from drift.manager.service import PortfolioManager
from drift.memory.recorder import deterministic_memory_uuid7
from drift.prospective.collect import Bar, Fact, Headline, build_packet
from drift.prospective.config import MODELS, pilot_mandate
from drift.prospective.run import (
    _record_corporate_action_status,
    apply_proposal,
    execute_books,
    perform_daily,
)


def _decision_for_comparison(
    ids: tuple[str, ...],
    *,
    comparison_ids: frozenset[str],
    quantity: int = 10,
    extra: tuple[EvidenceItem, ...] = (),
) -> Decision:
    packet = _packet()
    packet = packet.model_copy(update={"evidence": packet.evidence + extra})
    return decide_proposal(
        proposal=_proposal(evidence_ids=ids, quantity=quantity),
        packet=packet,
        mandate=_mandate(),
        cash=Decimal("10000"),
        cost_basis_by_symbol={},
        quantity_by_symbol={},
        outcomes={},
        current_session=OPEN,
        session_date_ok=True,
        session_in_future=False,
        comparison_evidence_ids=comparison_ids,
    )


def test_comparison_price_cannot_replace_direct_support_or_price() -> None:
    allowed = frozenset({"ev-beta"})
    unsupported = _decision_for_comparison(("ev-beta",), comparison_ids=allowed)
    assert unsupported.status == "rejected"
    assert any("buy needs cited" in reason for reason in unsupported.reasons)
    no_price = _decision_for_comparison(("ev-fund", "ev-beta"), comparison_ids=allowed)
    assert no_price.status == "rejected"
    assert any("no cited observation price" in reason for reason in no_price.reasons)
    valid = _decision_for_comparison(("ev-close", "ev-beta"), comparison_ids=allowed)
    assert valid.status == "accepted"
    assert valid.fill_price == "100" and valid.price_evidence_id == "ev-close"
    oversized = _decision_for_comparison(
        ("ev-close", "ev-beta"), comparison_ids=allowed, quantity=30
    )
    assert oversized.status == "rejected"
    assert any(
        reason.startswith("unsafe_position_limit:") for reason in oversized.reasons
    )


def test_other_symbol_outcome_never_becomes_comparison_evidence() -> None:
    outcome = RecordedOutcome(
        outcome_id="outcome:beta", symbol="BETA", available_at=OPEN
    )
    result = decide_proposal(
        proposal=_proposal(evidence_ids=("ev-close", "outcome:beta")),
        packet=_packet(),
        mandate=_mandate(),
        cash=Decimal("10000"),
        cost_basis_by_symbol={},
        quantity_by_symbol={},
        outcomes={"outcome:beta": outcome},
        current_session=OPEN,
        session_date_ok=True,
        session_in_future=False,
        comparison_evidence_ids=frozenset({"outcome:beta"}),
    )
    assert result.status == "rejected"
    assert any("records BETA" in reason for reason in result.reasons)


@pytest.mark.parametrize("row_symbol, id_symbol", [("ACME", "BETA"), ("BETA", "ACME")])
def test_sec_citation_cannot_relabel_embedded_security(
    row_symbol: str, id_symbol: str
) -> None:
    identifier = (
        f"sec:fact:{id_symbol}:EarningsPerShareDiluted:2025-09-30:"
        "2025-07-01:2025-10-22:10-Q:USD/shares:accn=fixture"
    )
    fact = _evidence(identifier, "fundamental", row_symbol, BUY_AT, "Fixture fact.")
    fact = fact.model_copy(update={"source_label": "sec-companyfacts-pilot"})
    result = _decision_for_comparison(
        ("ev-close", identifier),
        comparison_ids=frozenset({identifier}),
        extra=(fact,),
    )
    assert result.status == "rejected"
    assert any(reason.startswith("unsupported_evidence:") for reason in result.reasons)


@pytest.mark.parametrize("row_symbol, id_symbol", [("ACME", "BETA"), ("BETA", "ACME")])
def test_bar_citation_cannot_relabel_embedded_security(
    row_symbol: str, id_symbol: str
) -> None:
    identifier = f"alpaca-bars-v2-iex-raw:{id_symbol}:close:2026-01-05"
    bar = _evidence(
        identifier,
        "observation",
        row_symbol,
        BUY_AT,
        "Fixture close.",
        price="100",
        price_role="close",
    )
    bar = bar.model_copy(update={"source_label": "alpaca-bars-v2-iex-raw"})
    result = _decision_for_comparison(
        ("ev-close", identifier), comparison_ids=frozenset({identifier}), extra=(bar,)
    )
    assert result.status == "rejected"
    assert any(reason.startswith("unsupported_evidence:") for reason in result.reasons)


@pytest.mark.parametrize(
    "case", ["unrelated", "missing", "stale", "future", "withdrawn"]
)
def test_bad_comparison_citation_rejects_even_with_valid_direct_evidence(
    case: str,
) -> None:
    allowed = frozenset({"ev-beta"})
    extra: tuple[EvidenceItem, ...] = ()
    if case == "unrelated":
        identifier = "ev-beta"
        allowed = frozenset()
    elif case == "missing":
        identifier = "not-in-packet"
        allowed = frozenset({identifier})
    else:
        identifier = "bad-comparison"
        allowed = frozenset({identifier})
        at = BUY_AT - timedelta(days=5) if case == "stale" else BUY_AT
        if case == "future":
            at = BUY_AT + timedelta(minutes=1)
        summary = "Withdrawn unreliable source." if case == "withdrawn" else "News."
        extra = (_evidence(identifier, "news", "BETA", at, summary),)
    result = _decision_for_comparison(
        ("ev-close", identifier), comparison_ids=allowed, extra=extra
    )
    assert result.status == "rejected", result.reasons
    expected = {
        "unrelated": "unsupported_evidence:",
        "missing": "missing_evidence:",
        "stale": "stale_evidence:",
        "future": "evidence_not_yet_available:",
        "withdrawn": "withdrawn_evidence:",
    }[case]
    assert any(reason.startswith(expected) for reason in result.reasons)


@pytest.mark.parametrize("fact_symbol", ["AAPL", "PG"])
def test_disputed_fact_rejects_even_with_other_valid_support(fact_symbol: str) -> None:
    when = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    fact = Fact(
        fact_symbol,
        "EarningsPerShareDiluted",
        "2026-09-30",
        "2026-10-22",
        "10-Q",
        "1.97",
        "USD/shares",
        "2026-07-01",
        "fixture-accession",
    )
    packet = build_packet(
        replace(
            collection(when),
            facts=(fact,),
            dispute_facts=(fact, replace(fact, value="2.00")),
        ),
        readiness=False,
    )
    price = next(item for item in packet.evidence if item.kind == "observation")
    disputed = next(
        item
        for item in packet.evidence
        if item.source_label == "sec-companyfacts-pilot"
    )
    proposal = InvestmentProposal(
        proposal_id=deterministic_memory_uuid7("disputed-comparison-fixture"),
        as_of=when,
        action="buy",
        symbol="AAPL",
        quantity=1,
        thesis="Fixture.",
        evidence_ids=(price.evidence_id, disputed.evidence_id),
        uncertainty="Fixture.",
        allocation_reasoning="Fixture.",
        exit_conditions=(ExitCondition(kind="price_below", threshold="90"),),
        execution="simulation",
        inference="scripted",
    )
    result = decide_proposal(
        proposal=proposal,
        packet=packet,
        mandate=pilot_mandate(),
        cash=Decimal("10000"),
        cost_basis_by_symbol={},
        quantity_by_symbol={},
        outcomes={},
        current_session=packet.sessions[0].opened_at,
        session_date_ok=True,
        session_in_future=False,
        defer_execution=True,
        comparison_evidence_ids=frozenset({disputed.evidence_id}),
    )
    assert any(reason.startswith("disputed_evidence:") for reason in result.reasons)
    assert result.status == "rejected"


@pytest.mark.parametrize(
    "unrelated_symbol",
    [
        None,
        "XOM",
        "PG",
        pytest.param(
            "PG-fact",
            marks=pytest.mark.xfail(
                strict=True,
                reason="flat citation IDs do not establish claim relevance",
            ),
        ),
    ],
)
def test_saved_review_accepts_screened_comparisons_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrelated_symbol: str | None
) -> None:
    when = datetime(2026, 11, 27, 16, 0, tzinfo=UTC)
    days = [when - timedelta(days=i + 1) for i in range(90)]
    days = [day for day in days if day.weekday() < 5][:64]
    bars = tuple(
        Bar(
            symbol,
            day,
            "100",
            str(200 - i),
            when,
            "alpaca-bars-v2-iex-raw",
            "1000000",
            when,
        )
        for symbol in ("AAPL", "SPY", "PG")
        for i, day in enumerate(days)
    )
    fact = Fact(
        "PG",
        "EarningsPerShareDiluted",
        "2026-09-30",
        "2026-10-22",
        "10-Q",
        "1.97",
        "USD/shares",
        "2026-07-01",
        "fixture-accession",
    )
    perform_daily(
        tmp_path,
        "observation",
        when,
        replace(
            collection(when),
            bars=bars,
            facts=(
                fact,
                Fact(
                    "PG",
                    "AssetsCurrent",
                    "2026-09-30",
                    "2026-10-22",
                    "10-Q",
                    "500",
                    "USD",
                    None,
                    "fixture-accession",
                ),
            ),
            headlines=tuple(
                Headline(
                    symbol,
                    "Unrelated synthetic headline",
                    when - timedelta(hours=1),
                    f"https://example.invalid/{symbol}",
                )
                for symbol in ("XOM", "PG")
            ),
        ),
    )
    folder = tmp_path / "observation" / "terra"
    receipt = json.loads((folder / "receipt.json").read_text())
    context = json.loads((folder / "context.json").read_text())
    assert any(
        row["symbol"] == "PG" and row["shortlisted"] for row in context["screen"]
    )
    aapl = next(
        row["evidence_id"]
        for row in context["evidence"]
        if row["symbol"] == "AAPL" and row["kind"] == "observation"
    )
    spy = next(
        row["evidence_id"]
        for row in context["evidence"]
        if row["symbol"] == "SPY" and row["kind"] == "observation"
    )
    pg = next(
        row["evidence_id"]
        for row in context["evidence"]
        if row["symbol"] == "PG" and ":EarningsPerShareDiluted:" in row["evidence_id"]
    )
    extra: tuple[str, ...] = ()
    if unrelated_symbol == "PG-fact":
        extra = (
            next(
                row["evidence_id"]
                for row in context["evidence"]
                if row["symbol"] == "PG" and ":AssetsCurrent:" in row["evidence_id"]
            ),
        )
    elif unrelated_symbol is not None:
        extra = (
            next(
                row["evidence_id"]
                for row in context["evidence"]
                if row["symbol"] == unrelated_symbol and row["kind"] == "news"
            ),
        )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=when,
        action="buy",
        symbol="AAPL",
        quantity=4,
        thesis="Compare AAPL and SPY prices with PG earnings.",
        evidence_ids=(aapl, spy, pg, *extra),
        uncertainty="Synthetic data.",
        allocation_reasoning="PG current assets are irrelevant to this comparison.",
        exit_conditions=(ExitCondition(kind="price_below", threshold="90"),),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())
    submitted = when + timedelta(minutes=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return submitted

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    result = apply_proposal(tmp_path, "observation", "terra", path)
    assert isinstance(result, dict)
    if unrelated_symbol is not None:
        assert result["status"] == "rejected", str(result["reasons"])
        return
    assert result["status"] == "accepted", str(result["reasons"])
    assert result["fill"] is None
    recovered = PortfolioManager.recover(tmp_path / "observation" / "terra.sqlite")
    report = recovered.context(submitted)
    assert isinstance(report, dict)
    book = report["book"]
    assert isinstance(book, dict) and book["cash"] == "10000"
    trade_at = submitted + timedelta(minutes=1)
    trade = EvidenceItem(
        evidence_id=f"alpaca-trades-v2-iex:AAPL:{trade_at.isoformat()}:V:1",
        kind="observation",
        symbol="AAPL",
        observed_at=trade_at,
        available_at=trade_at,
        limitations=("synthetic",),
        summary="Trade 1000",
        source_label="alpaca-trades-v2-iex",
        price="1000",
        price_role="trade",
    )
    recovered.ingest(IngestBatch(evidence=(trade,)))
    _record_corporate_action_status(
        tmp_path / "observation", trade_at, "complete", coverage_at=trade_at
    )
    execution = execute_books(tmp_path, "observation", trade_at)["terra"]
    assert isinstance(execution, dict) and execution["status"] == "rejected"
    rows = execution["results"]
    assert isinstance(rows, list) and len(rows) == 1
    row = rows[0]
    assert isinstance(row, dict) and isinstance(row["reasons"], list)
    assert any(
        isinstance(reason, str) and reason.startswith("unsafe_position_limit:")
        for reason in row["reasons"]
    )
    snapshot = execution["snapshot"]
    assert isinstance(snapshot, dict) and snapshot["cash"] == "10000"
    # A caller cannot borrow that review's citations for a different proposal.
    unbound = proposal.model_copy(
        update={
            "proposal_id": deterministic_memory_uuid7("unbound-review-proposal"),
            "as_of": trade_at + timedelta(seconds=1),
        }
    )
    unbound_result = recovered.propose(unbound)
    assert isinstance(unbound_result, dict)
    assert unbound_result["status"] == "rejected"
    reasons = unbound_result["reasons"]
    assert isinstance(reasons, list)
    assert any(
        isinstance(reason, str) and "is about SPY" in reason for reason in reasons
    )

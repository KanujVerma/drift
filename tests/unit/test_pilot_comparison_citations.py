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

from drift.manager.comparison import validate_comparisons
from drift.manager.decide import Decision, RecordedOutcome, decide_proposal
from drift.manager.models import (
    ComparisonClaim,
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


def test_retained_rejection_requires_explicit_mechanical_bindings() -> None:
    """Read a copied fixture only; do not submit or execute the saved proposal."""
    path = Path(__file__).parents[1] / "fixtures/pilot-nov30-rejection.json"
    saved = json.loads(path.read_text())
    assert saved["recorded_status"] == "rejected" and saved["seal_present"]
    original = InvestmentProposal.model_validate_json(json.dumps(saved["proposal"]))
    assert json.loads(original.model_dump_json()) == saved["proposal"]
    evidence = {
        row["evidence_id"]: EvidenceItem.model_validate_json(
            json.dumps(
                {
                    key: value
                    for key, value in row.items()
                    if key in EvidenceItem.model_fields
                }
            )
        )
        for row in saved["evidence"]
    }
    screen = {row["symbol"]: row for row in saved["screen"]}
    allowed, valid = validate_comparisons(original, evidence, screen)
    assert valid and not allowed  # The sealed proposal had only flat citations.
    spy = screen["SPY"]
    end = spy["latest_evidence_id"]
    claims = []
    for period in (21, 63):
        start = spy[f"anchor_{period}_evidence_id"]
        end_price, start_price = evidence[end].price, evidence[start].price
        assert end_price is not None and start_price is not None
        change = (Decimal(end_price) / Decimal(start_price) - 1) * 100
        text = f"SPY raw close return over {period} sessions: {change:.2f}%."
        claims.append(
            ComparisonClaim(
                kind="screen_return_21" if period == 21 else "screen_return_63",
                start_evidence_id=start,
                end_evidence_id=end,
                statement=text,
            )
        )
    pg = sorted(item.evidence_id for item in evidence.values() if item.symbol == "PG")
    claims.append(
        ComparisonClaim(
            kind="diluted_eps_change",
            start_evidence_id=pg[0],
            end_evidence_id=pg[1],
            statement="PG diluted EPS change from 2025-09-30 to 2026-09-30: 1.03%.",
        )
    )
    # This is a synthetic description of the saved values, never a resubmission.
    described = original.model_copy(
        update={
            "thesis": "Review the supplied values.\n"
            + "\n".join(c.statement for c in claims),
            "allocation_reasoning": "Test comparison values.",
            "comparison_claims": tuple(claims),
        }
    )
    allowed, valid = validate_comparisons(described, evidence, screen)
    assert valid and allowed == frozenset(
        (spy["anchor_21_evidence_id"], spy["anchor_63_evidence_id"], end, *pg)
    )


def test_copied_apple_proposal_preserves_risk_with_reviewed_comparison_context() -> (
    None
):
    """Exercise a copy of the original inputs; the historical seal stays untouched."""
    saved = json.loads(
        (Path(__file__).parents[1] / "fixtures/pilot-nov30-rejection.json").read_text()
    )
    proposal = InvestmentProposal.model_validate_json(json.dumps(saved["proposal"]))
    evidence = tuple(
        EvidenceItem.model_validate_json(
            json.dumps(
                {
                    key: value
                    for key, value in row.items()
                    if key in EvidenceItem.model_fields
                }
            )
        )
        for row in saved["evidence"]
    )
    packet = build_packet(collection(proposal.as_of), readiness=False).model_copy(
        update={"evidence": evidence}
    )
    comparisons = frozenset(
        item.evidence_id
        for item in evidence
        if item.symbol != proposal.symbol and item.evidence_id in proposal.evidence_ids
    )
    decision = decide_proposal(
        proposal=proposal,
        packet=packet,
        mandate=pilot_mandate(),
        cash=Decimal("10000"),
        cost_basis_by_symbol={},
        quantity_by_symbol={},
        outcomes={},
        current_session=proposal.as_of,
        session_date_ok=True,
        session_in_future=False,
        defer_execution=True,
        comparison_evidence_ids=comparisons,
        comparison_reviewed=True,
    )
    assert decision.status == "accepted", decision.reasons


def test_copied_apple_proposal_through_staged_supervision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use copied evidence and a synthetic review, never the frozen study ledger."""
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import append_manager_event
    from drift.prospective.run import (
        _restore_review_files,
        open_books,
        record_supervisor_review,
        resume_staged,
        review_prompt,
        stage_proposal,
    )

    saved = json.loads(
        (Path(__file__).parents[1] / "fixtures/pilot-nov30-rejection.json").read_text()
    )
    original = InvestmentProposal.model_validate_json(json.dumps(saved["proposal"]))
    evidence = tuple(
        EvidenceItem.model_validate_json(
            json.dumps(
                {
                    key: value
                    for key, value in row.items()
                    if key in EvidenceItem.model_fields
                }
            )
        )
        for row in saved["evidence"]
    )
    packet = build_packet(collection(original.as_of), readiness=False).model_copy(
        update={"evidence": evidence}
    )
    open_books(tmp_path, "observation", packet)
    for name in MODELS:
        folder = tmp_path / "observation" / name
        ledger = SQLiteLedger(
            tmp_path / "observation" / f"{name}.sqlite", create_schema=False
        )
        events = ledger.verified_events()
        context = PortfolioManager.recover(ledger.path).context(original.as_of)
        assert isinstance(context, dict)
        context["screen"] = saved["screen"]
        context["external_suggestions"] = []
        identifier = (
            str(original.proposal_id)
            if name == "sol"
            else str(deterministic_memory_uuid7("synthetic-apple-paired-review"))
        )
        prompt = review_prompt(
            identity=MODELS[name],
            proposal_id=identifier,
            as_of=original.as_of.isoformat(),
            context_path=str(folder / "context.json"),
        )
        event = append_manager_event(
            ledger,
            book_id=events[0].entity_id,
            event_type="manager.prospective_review",
            dedup_key=f"prospective-review:{identifier}",
            timestamp=original.as_of,
            payload={
                "context": context,
                "model_identity": MODELS[name],
                "prompt": prompt,
                "proposal_id": identifier,
            },
            expected_previous_hash=events[-1].event_hash,
        )
        _restore_review_files(folder, name, event)
    folder = tmp_path / "observation" / "sol"
    receipt = json.loads((folder / "receipt.json").read_text())
    proposal = original.model_copy(
        update={
            "proposal_id": UUID(receipt["proposal_id"]),
            "model_identity": MODELS["sol"],
        }
    )
    context = json.loads((folder / "context.json").read_text())
    visible = {row["evidence_id"] for row in context["evidence"]}
    assert set(proposal.evidence_ids) <= visible, set(proposal.evidence_ids) - visible
    path = tmp_path / "copied-apple-proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return original.as_of + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    stage_hash = stage_proposal(tmp_path, "sol", path)
    symbols = {item.evidence_id: item.symbol for item in evidence}
    citations: Any = {
        identifier: {
            "purpose": "support"
            if symbols[identifier] == proposal.symbol
            else "comparison",
            "rationale": "Synthetic review of copied comparison evidence.",
        }
        for identifier in proposal.evidence_ids
    }
    record_supervisor_review(
        tmp_path,
        "sol",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Synthetic review of the copied proposal.",
        citations=citations,
    )
    result = resume_staged(tmp_path, "sol")
    assert isinstance(result, dict) and result["status"] == "accepted", result


def test_retained_comparison_rejects_misleading_or_missing_binding() -> None:
    path = Path(__file__).parents[1] / "fixtures/pilot-nov30-rejection.json"
    saved = json.loads(path.read_text())
    proposal = InvestmentProposal.model_validate_json(json.dumps(saved["proposal"]))
    evidence = {
        row["evidence_id"]: EvidenceItem.model_validate_json(
            json.dumps(
                {
                    key: value
                    for key, value in row.items()
                    if key in EvidenceItem.model_fields
                }
            )
        )
        for row in saved["evidence"]
    }
    screen = {row["symbol"]: row for row in saved["screen"]}
    spy = screen["SPY"]
    correct = "SPY raw close return over 21 sessions: -5.62%."
    claim = ComparisonClaim(
        kind="screen_return_21",
        start_evidence_id=spy["anchor_21_evidence_id"],
        end_evidence_id=spy["latest_evidence_id"],
        statement=correct,
    )
    cases = (
        (claim, "The comparison was false: " + correct),
        (claim, "SPY rose over 21 sessions.\n" + correct),
        (
            claim.model_copy(update={"statement": correct.replace("-5.62", "5.62")}),
            correct.replace("-5.62", "5.62"),
        ),
        (
            claim.model_copy(
                update={"start_evidence_id": spy["anchor_63_evidence_id"]}
            ),
            correct,
        ),
        (claim.model_copy(update={"end_evidence_id": "missing"}), correct),
    )
    for candidate, statement in cases:
        submitted = proposal.model_copy(
            update={
                "thesis": statement,
                "allocation_reasoning": "Fixture",
                "comparison_claims": (candidate,),
            }
        )
        assert validate_comparisons(submitted, evidence, screen) == (frozenset(), False)


@pytest.mark.parametrize(
    "mismatch",
    ["wrong_value", "wrong_unit", "wrong_period", "wrong_symbol", "wrong_source"],
)
def test_comparison_fact_identity_mismatches_fail_closed(mismatch: str) -> None:
    path = Path(__file__).parents[1] / "fixtures/pilot-nov30-rejection.json"
    saved = json.loads(path.read_text())
    proposal = InvestmentProposal.model_validate_json(json.dumps(saved["proposal"]))
    evidence = {
        row["evidence_id"]: EvidenceItem.model_validate_json(
            json.dumps(
                {
                    key: value
                    for key, value in row.items()
                    if key in EvidenceItem.model_fields
                }
            )
        )
        for row in saved["evidence"]
    }
    screen = {row["symbol"]: row for row in saved["screen"]}
    pg = sorted(item.evidence_id for item in evidence.values() if item.symbol == "PG")
    old = evidence[pg[0]]
    changes: dict[str, str] = {
        "wrong_value": old.summary.replace("1.95", "9.95"),
        "wrong_unit": old.summary.replace("USD/shares", "USD"),
        "wrong_period": old.summary.replace("2025-07-01", "2025-04-01"),
    }
    if mismatch in changes:
        evidence[pg[0]] = old.model_copy(update={"summary": changes[mismatch]})
    elif mismatch == "wrong_symbol":
        evidence[pg[0]] = old.model_copy(update={"symbol": "AAPL"})
    else:
        evidence[pg[0]] = old.model_copy(update={"source_label": "other"})
    statement = "PG diluted EPS change from 2025-09-30 to 2026-09-30: 1.03%."
    claim = ComparisonClaim(
        kind="diluted_eps_change",
        start_evidence_id=pg[0],
        end_evidence_id=pg[1],
        statement=statement,
    )
    submitted = proposal.model_copy(
        update={
            "thesis": statement,
            "allocation_reasoning": "Fixture",
            "comparison_claims": (claim,),
        }
    )
    assert validate_comparisons(submitted, evidence, screen) == (frozenset(), False)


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
    assert valid.status == "escalated"
    assert valid.fill_price is None and valid.price_evidence_id is None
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
        "PG-fact",
        "misleading-alias",
    ],
)
def test_saved_review_escalates_verified_comparisons_and_recovers(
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
                replace(fact, end="2025-09-30", start="2025-07-01", value="1.95"),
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
    spy_screen = next(row for row in context["screen"] if row["symbol"] == "SPY")
    spy = spy_screen["latest_evidence_id"]
    spy_start = spy_screen["anchor_21_evidence_id"]
    spy_prices = {row["evidence_id"]: row["price"] for row in context["evidence"]}
    spy_change = (Decimal(spy_prices[spy]) / Decimal(spy_prices[spy_start]) - 1) * 100
    spy_statement = f"SPY raw close return over 21 sessions: {spy_change:.2f}%."
    pg = next(
        row["evidence_id"]
        for row in context["evidence"]
        if row["symbol"] == "PG"
        and ":EarningsPerShareDiluted:2026-09-30:" in row["evidence_id"]
    )
    pg_start = next(
        row["evidence_id"]
        for row in context["evidence"]
        if row["symbol"] == "PG"
        and ":EarningsPerShareDiluted:2025-09-30:" in row["evidence_id"]
    )
    pg_statement = "PG diluted EPS change from 2025-09-30 to 2026-09-30: 1.03%."
    extra: tuple[str, ...] = ()
    if unrelated_symbol == "PG-fact":
        extra = (
            next(
                row["evidence_id"]
                for row in context["evidence"]
                if row["symbol"] == "PG" and ":AssetsCurrent:" in row["evidence_id"]
            ),
        )
    elif unrelated_symbol is not None and unrelated_symbol != "misleading-alias":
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
        thesis=(
            "The benchmark rose.\n" if unrelated_symbol == "misleading-alias" else ""
        )
        + f"Compare AAPL and alternatives.\n{spy_statement}\n{pg_statement}",
        evidence_ids=(aapl, spy_start, spy, pg_start, pg, *extra),
        comparison_claims=(
            ComparisonClaim(
                kind="screen_return_21",
                start_evidence_id=spy_start,
                end_evidence_id=spy,
                statement=spy_statement,
            ),
            ComparisonClaim(
                kind="diluted_eps_change",
                start_evidence_id=pg_start,
                end_evidence_id=pg,
                statement=pg_statement,
            ),
        ),
        uncertainty="Synthetic data.",
        allocation_reasoning="The unrelated current assets fact is not part of this "
        "comparison.",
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
    from drift.prospective.run import record_supervisor_review, stage_proposal

    stage_hash = stage_proposal(tmp_path, "terra", path)
    if unrelated_symbol is not None:
        record_supervisor_review(
            tmp_path,
            "terra",
            stage_hash=stage_hash,
            actor="synthetic reviewer",
            decision="reject",
            rationale="Reasoning includes unrelated or misleading evidence.",
            citations={},
        )
        with pytest.raises(ValueError, match="supervisor"):
            apply_proposal(tmp_path, "observation", "terra", path)
        return
    citations: Any = {
        identifier: {
            "purpose": "support" if identifier == aapl else "comparison",
            "rationale": "Synthetic comparison review.",
        }
        for identifier in proposal.evidence_ids
    }
    record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Synthetic comparison reviewed.",
        citations=citations,
    )
    result = apply_proposal(tmp_path, "observation", "terra", path)
    assert isinstance(result, dict)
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
    assert isinstance(execution, dict) and execution["status"] in {
        "rejected",
        "pending",
    }
    after = PortfolioManager.recover(tmp_path / "observation" / "terra.sqlite")
    after_context = after.context(trade_at)
    assert isinstance(after_context, dict)
    assert isinstance(after_context["book"], dict)
    assert after_context["book"]["cash"] == "10000"
    # A caller cannot borrow that review's citations for a different proposal.
    unbound = proposal.model_copy(
        update={
            "proposal_id": deterministic_memory_uuid7("unbound-review-proposal"),
            "as_of": trade_at + timedelta(seconds=1),
        }
    )
    with pytest.raises(ValueError, match="supervisor"):
        recovered.propose(unbound)

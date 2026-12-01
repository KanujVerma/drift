"""Supervised review must precede every new observation submission."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from test_prospective_pilot_safety import collection

from drift.ledger.sqlite import SQLiteLedger
from drift.manager.models import InvestmentProposal
from drift.prospective.config import MODELS
from drift.prospective.run import apply_proposal, perform_daily


def test_manual_submission_without_recorded_supervision_cannot_create_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="No trade.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    with pytest.raises(ValueError, match="supervisor"):
        apply_proposal(tmp_path, "observation", "terra", path)
    events = SQLiteLedger.open_existing(
        tmp_path / "observation" / "terra.sqlite"
    ).verified_events()
    assert not any(event.event_type == "manager.decision" for event in events)


@pytest.mark.parametrize("renamed", [False, True])
def test_expired_interrupted_intent_cannot_be_submitted_by_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renamed: bool
) -> None:
    from drift.manager.service import PortfolioManager
    from drift.prospective.run import (
        _expired_review_ids,
        record_supervisor_review,
        resolve_expired_review,
        stage_proposal,
    )

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="Synthetic hold.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class BeforeCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", BeforeCutoff)
    stage_hash = stage_proposal(tmp_path, "terra", path)
    record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Synthetic hold reviewed.",
        citations={},
    )

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("interrupted after intent")

    with monkeypatch.context() as patcher:
        patcher.setattr(PortfolioManager, "propose", interrupted)
        with pytest.raises(RuntimeError, match="interrupted after intent"):
            apply_proposal(tmp_path, "observation", "terra", path)

    class AfterCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return datetime(2026, 11, 30, 16, tzinfo=UTC)

    monkeypatch.setattr("drift.prospective.run.datetime", AfterCutoff)
    resolve_expired_review(
        tmp_path, "terra", receipt["proposal_id"], "synthetic interruption"
    )
    ledger_path = tmp_path / "observation" / "terra.sqlite"
    if renamed:
        import sqlite3

        copied = tmp_path / "copied.sqlite"
        with sqlite3.connect(ledger_path) as source, sqlite3.connect(copied) as target:
            source.backup(target)
        ledger_path = copied
    ledger = SQLiteLedger.open_existing(ledger_path)
    before = ledger.verified_events()
    assert receipt["proposal_id"] in _expired_review_ids(before)
    intent = next(
        event for event in before if event.event_type == "manager.prospective_intent"
    )
    manager = PortfolioManager.recover(ledger_path)
    with pytest.raises(ValueError, match="expired"):
        manager.propose(proposal.model_copy(update={"as_of": intent.timestamp}))
    assert ledger.verified_events() == before
    assert receipt["proposal_id"] in _expired_review_ids(ledger.verified_events())
    assert isinstance(
        PortfolioManager.recover(ledger_path).context(AfterCutoff.now()), dict
    )


def test_manager_refuses_decision_before_later_ledger_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager.models import EvidenceItem, IngestBatch
    from drift.manager.service import PortfolioManager
    from drift.prospective.run import record_supervisor_review, stage_proposal

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="Synthetic hold.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    stage_hash = stage_proposal(tmp_path, "terra", path)
    record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Synthetic hold reviewed.",
        citations={},
    )

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("interrupted after intent")

    with monkeypatch.context() as patcher:
        patcher.setattr(PortfolioManager, "propose", interrupted)
        with pytest.raises(RuntimeError, match="interrupted after intent"):
            apply_proposal(tmp_path, "observation", "terra", path)
    ledger = SQLiteLedger.open_existing(tmp_path / "observation" / "terra.sqlite")
    intent = next(
        event
        for event in ledger.verified_events()
        if event.event_type == "manager.prospective_intent"
    )
    manager = PortfolioManager.recover(ledger.path)
    later = issued + timedelta(minutes=2)
    news = EvidenceItem(
        evidence_id="synthetic-later-news",
        kind="news",
        symbol="AAPL",
        observed_at=later,
        available_at=later,
        limitations=("synthetic",),
        summary="Synthetic update.",
        source_label="fixture",
    )
    manager.ingest(IngestBatch(evidence=(news,)))
    before = ledger.verified_events()
    result = manager.propose(proposal.model_copy(update={"as_of": intent.timestamp}))
    assert isinstance(result, dict) and result["status"] == "rejected"
    reasons = result["reasons"]
    assert isinstance(reasons, list)
    assert any("decision_before_recorded_state" in str(reason) for reason in reasons)
    assert ledger.verified_events() == before


@pytest.mark.parametrize("renamed", [False, True])
def test_manager_cannot_bypass_pending_supervisor_review(
    tmp_path: Path, renamed: bool
) -> None:
    from drift.manager.service import PortfolioManager

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued + timedelta(minutes=1),
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="No trade.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "observation" / "terra.sqlite"
    if renamed:
        import sqlite3

        renamed_path = tmp_path / "copied.sqlite"
        with sqlite3.connect(path) as source, sqlite3.connect(renamed_path) as target:
            source.backup(target)
        path = renamed_path
    manager = PortfolioManager.recover(path)
    with pytest.raises(ValueError, match="supervisor"):
        manager.propose(proposal)


def test_reviewed_hold_resumes_and_changed_proposal_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective.run import record_supervisor_review, stage_proposal

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="No trade.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    stage_hash = stage_proposal(tmp_path, "terra", path)
    record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Hold reviewed.",
        citations={},
    )
    path.write_text(proposal.model_copy(update={"thesis": "Changed"}).model_dump_json())
    with pytest.raises(ValueError, match="supervisor"):
        apply_proposal(tmp_path, "observation", "terra", path)
    path.write_text(proposal.model_dump_json())
    context_path = tmp_path / "observation" / "terra" / "context.json"
    original_context = context_path.read_text()
    context_path.write_text(json.dumps({"changed": True}))
    with pytest.raises(ValueError, match="saved review context"):
        apply_proposal(tmp_path, "observation", "terra", path)
    context_path.write_text(original_context)
    result = apply_proposal(tmp_path, "observation", "terra", path)
    assert isinstance(result, dict) and result["status"] == "accepted"
    duplicate = apply_proposal(tmp_path, "observation", "terra", path)
    assert isinstance(duplicate, dict) and duplicate["status"] == "duplicate"


def test_unapproved_post_stage_seal_does_not_authorize_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager.book import append_manager_event, replay, thaw
    from drift.prospective.run import _execution_barriers, stage_proposal

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="No trade.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    stage_proposal(tmp_path, "terra", path)
    ledger = SQLiteLedger(
        tmp_path / "observation" / "terra.sqlite", create_schema=False
    )
    events = ledger.verified_events()
    review = next(e for e in events if e.event_type == "manager.prospective_review")
    _, _, _, _, book_id, _ = replay(events)
    identifier = str(proposal.proposal_id)
    submitted = issued + timedelta(minutes=1)
    intended = json.loads(proposal.model_dump_json())
    actual = json.loads(
        proposal.model_copy(update={"as_of": submitted}).model_dump_json()
    )
    intent = append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.prospective_intent",
        dedup_key=f"prospective-intent:{identifier}",
        timestamp=submitted,
        payload={"proposal": intended, "review_hash": review.event_hash},
        expected_previous_hash=events[-1].event_hash,
    )
    decision = append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.decision",
        dedup_key=f"proposal:{identifier}",
        timestamp=submitted,
        payload={"proposal": actual, "status": "accepted"},
        expected_previous_hash=intent.event_hash,
    )
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.prospective_seal",
        dedup_key=f"prospective-seal:{identifier}",
        timestamp=submitted,
        payload={
            "proposal_id": identifier,
            "decision_hash": decision.event_hash,
            "review_hash": review.event_hash,
        },
        expected_previous_hash=decision.event_hash,
    )
    assert thaw(ledger.verified_events()[-1].payload)["proposal_id"] == identifier
    assert identifier not in _execution_barriers(ledger, submitted)


def test_historical_seal_is_preserved_but_execution_requires_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager.book import append_manager_event, replay
    from drift.manager.service import PortfolioManager
    from drift.prospective.run import _execution_barriers, activate_supervision

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="Historical fixture.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    ledger = SQLiteLedger(
        tmp_path / "observation" / "terra.sqlite", create_schema=False
    )
    events = ledger.verified_events()
    review = next(e for e in events if e.event_type == "manager.prospective_review")
    _, _, _, _, book_id, _ = replay(events)
    submitted = issued + timedelta(minutes=1)
    identifier = str(proposal.proposal_id)
    intent = append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.prospective_intent",
        dedup_key=f"prospective-intent:{identifier}",
        timestamp=submitted,
        payload={
            "proposal": json.loads(proposal.model_dump_json()),
            "review_hash": review.event_hash,
        },
        expected_previous_hash=events[-1].event_hash,
    )
    actual = json.loads(
        proposal.model_copy(update={"as_of": submitted}).model_dump_json()
    )
    decision = append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.decision",
        dedup_key=f"proposal:{identifier}",
        timestamp=submitted,
        payload={"proposal": actual, "status": "rejected"},
        expected_previous_hash=intent.event_hash,
    )
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.prospective_seal",
        dedup_key=f"prospective-seal:{identifier}",
        timestamp=submitted,
        payload={
            "proposal_id": identifier,
            "decision_hash": decision.event_hash,
            "review_hash": review.event_hash,
        },
        expected_previous_hash=decision.event_hash,
    )
    assert identifier in _execution_barriers(ledger, submitted)
    manager = PortfolioManager.recover(ledger.path)
    blocked = manager.execute_pending(submitted)
    assert (
        isinstance(blocked, dict) and blocked["status"] == "supervision_not_activated"
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return submitted + timedelta(seconds=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    activate_supervision(tmp_path, "terra")
    assert identifier in _execution_barriers(ledger, submitted + timedelta(seconds=1))
    allowed = manager.execute_pending(submitted + timedelta(seconds=1))
    assert isinstance(allowed, dict) and allowed["status"] == "idle"


@pytest.mark.parametrize(
    "with_support,expected", [(True, "accepted"), (False, "rejected")]
)
def test_reviewed_cross_symbol_context_never_supplies_trade_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_support: bool, expected: str
) -> None:
    from drift.manager.models import ExitCondition
    from drift.prospective.collect import Bar
    from drift.prospective.run import record_supervisor_review, stage_proposal

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    rows = (
        Bar("AAPL", issued - timedelta(days=1), "100", "101", issued),
        Bar("PG", issued - timedelta(days=1), "100", "101", issued),
    )
    perform_daily(
        tmp_path, "observation", issued, replace(collection(issued), bars=rows)
    )
    folder = tmp_path / "observation" / "terra"
    receipt = json.loads((folder / "receipt.json").read_text())
    context = json.loads((folder / "context.json").read_text())
    aapl = next(x["evidence_id"] for x in context["evidence"] if x["symbol"] == "AAPL")
    pg = next(x["evidence_id"] for x in context["evidence"] if x["symbol"] == "PG")
    ids = (aapl, pg) if with_support else (pg,)
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="buy",
        symbol="AAPL",
        quantity=1,
        thesis="Compare AAPL and PG.",
        evidence_ids=ids,
        uncertainty="Fixture.",
        allocation_reasoning="Fixture.",
        exit_conditions=(ExitCondition(kind="price_below", threshold="90"),),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    stage_hash = stage_proposal(tmp_path, "terra", path)
    citations: Any = {
        pg: {"purpose": "comparison", "rationale": "Comparative context."}
    }
    if with_support:
        citations[aapl] = {"purpose": "support", "rationale": "AAPL price evidence."}
    record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Citations reviewed.",
        citations=citations,
    )
    result = apply_proposal(tmp_path, "observation", "terra", path)
    assert isinstance(result, dict) and result["status"] == expected


def test_same_symbol_context_is_not_trade_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager.models import ExitCondition
    from drift.prospective.run import record_supervisor_review, stage_proposal

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    folder = tmp_path / "observation" / "terra"
    receipt = json.loads((folder / "receipt.json").read_text())
    context = json.loads((folder / "context.json").read_text())
    aapl = next(
        row["evidence_id"] for row in context["evidence"] if row["symbol"] == "AAPL"
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="buy",
        symbol="AAPL",
        quantity=1,
        thesis="Context only.",
        evidence_ids=(aapl,),
        uncertainty="Fixture.",
        allocation_reasoning="Fixture.",
        exit_conditions=(ExitCondition(kind="price_below", threshold="90"),),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    stage_hash = stage_proposal(tmp_path, "terra", path)
    record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Only contextual citation.",
        citations={
            aapl: {"purpose": "comparison", "rationale": "Context rather than support."}
        },
    )
    result = apply_proposal(tmp_path, "observation", "terra", path)
    assert isinstance(result, dict) and result["status"] == "rejected"


def test_supervisor_commands_stage_review_and_resume_a_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from drift.prospective.__main__ import main

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="Synthetic hold.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    state = ["--state", str(tmp_path)]
    assert main([*state, "stage", "--model", "terra", "--proposal", str(path)]) == 0
    staged = json.loads(capsys.readouterr().out)
    assert staged["stage"]["proposal"]["proposal_id"] == str(proposal.proposal_id)
    assert (
        main(
            [
                *state,
                "review-stage",
                "--model",
                "terra",
                "--stage-hash",
                staged["stage_hash"],
                "--actor",
                "synthetic reviewer",
                "--decision",
                "approve",
                "--rationale",
                "Synthetic hold reviewed.",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main([*state, "resume-stage", "--model", "terra"]) == 0
    assert json.loads(capsys.readouterr().out)["proposal"]["status"] == "accepted"

    class AfterCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return datetime(2026, 11, 30, 16, tzinfo=UTC)

    ledger = SQLiteLedger.open_existing(tmp_path / "observation" / "terra.sqlite")
    before = ledger.verified_events()
    monkeypatch.setattr("drift.prospective.run.datetime", AfterCutoff)
    assert main([*state, "resume-stage", "--model", "terra"]) == 0
    assert json.loads(capsys.readouterr().out)["proposal"]["status"] == "duplicate"
    assert ledger.verified_events() == before


@pytest.mark.parametrize("crosses_cutoff", [False, True])
def test_manager_refuses_new_backdated_decision_after_cutoff_without_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crosses_cutoff: bool
) -> None:
    from drift.manager import service
    from drift.manager.decide import decide_proposal
    from drift.manager.service import PortfolioManager
    from drift.prospective.run import record_supervisor_review, stage_proposal

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="Synthetic hold.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class BeforeCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", BeforeCutoff)
    stage = stage_proposal(tmp_path, "terra", path)
    record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage,
        actor="reviewer",
        decision="approve",
        rationale="Reviewed.",
        citations={},
    )
    with monkeypatch.context() as patcher:

        def interrupted(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("interrupted")

        patcher.setattr(PortfolioManager, "propose", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            apply_proposal(tmp_path, "observation", "terra", path)
    ledger = SQLiteLedger.open_existing(tmp_path / "observation" / "terra.sqlite")
    before = ledger.verified_events()
    intent = next(e for e in before if e.event_type == "manager.prospective_intent")

    class AfterCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return datetime(2026, 11, 30, 16, tzinfo=UTC)

    if crosses_cutoff:

        def crosses_boundary(*args: Any, **kwargs: Any) -> Any:
            result = decide_proposal(*args, **kwargs)
            monkeypatch.setattr("drift.prospective.run.datetime", AfterCutoff)
            return result

        monkeypatch.setattr(service, "decide_proposal", crosses_boundary)
    else:
        monkeypatch.setattr("drift.prospective.run.datetime", AfterCutoff)
    with pytest.raises(ValueError, match="outside the review session"):
        PortfolioManager.recover(ledger.path).propose(
            proposal.model_copy(update={"as_of": intent.timestamp})
        )
    assert ledger.verified_events() == before


def test_rejected_review_is_terminal_without_fabricating_a_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager.book import append_manager_event, replay
    from drift.prospective.run import (
        _rejected_review_ids,
        export_contexts,
        pending_observation_reviews,
        record_supervisor_review,
        resolve_expired_review,
        stage_proposal,
        status_report,
    )

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="Synthetic hold.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["terra"],
    )
    path = tmp_path / "proposal.json"
    path.write_text(proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    stage = stage_proposal(tmp_path, "terra", path)
    rejected = record_supervisor_review(
        tmp_path,
        "terra",
        stage_hash=stage,
        actor="reviewer",
        decision="reject",
        rationale="Insufficient.",
        citations={},
    )
    ledger = SQLiteLedger.open_existing(tmp_path / "observation" / "terra.sqlite")
    before = ledger.verified_events()
    assert "terra" not in pending_observation_reviews(tmp_path)
    report = status_report(tmp_path, "observation", Clock.now())
    assert report["supervisor_rejected_reviews"] == {"terra": 1, "sol": 0}
    assert report["decision_records"] == {"terra": 0, "sol": 0}
    assert (
        record_supervisor_review(
            tmp_path,
            "terra",
            stage_hash=stage,
            actor="reviewer",
            decision="reject",
            rationale="Insufficient.",
            citations={},
        )
        == rejected
    )
    with pytest.raises(ValueError):
        apply_proposal(tmp_path, "observation", "terra", path)
    with pytest.raises(ValueError, match="rejected, not expired"):
        resolve_expired_review(tmp_path, "terra", receipt["proposal_id"], "missed")
    assert ledger.verified_events() == before
    assert not any(
        e.event_type in {"manager.decision", "manager.prospective_seal"} for e in before
    )
    successor = datetime(2026, 11, 30, 16, tzinfo=UTC)
    export_contexts(tmp_path, "observation", successor)
    next_receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    assert next_receipt["proposal_id"] != receipt["proposal_id"]
    export_contexts(tmp_path, "observation", successor)
    assert (
        json.loads((tmp_path / "observation" / "terra" / "receipt.json").read_text())
        == next_receipt
    )
    assert rejected in {e.event_hash for e in ledger.verified_events()}
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    append_manager_event(
        SQLiteLedger(ledger.path, create_schema=False),
        book_id=book_id,
        event_type="manager.prospective_intent",
        dedup_key=f"prospective-intent:{receipt['proposal_id']}",
        timestamp=successor + timedelta(minutes=1),
        payload={"proposal": json.loads(proposal.model_dump_json())},
        expected_previous_hash=events[-1].event_hash,
    )
    with pytest.raises(ValueError, match="incompatible submission activity"):
        _rejected_review_ids(ledger.verified_events())


@pytest.mark.parametrize(
    "defect", ["model", "inference", "as_of", "stage_key", "prior_intent"]
)
def test_rejection_command_refuses_invalid_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    from drift.manager.book import append_manager_event, replay
    from drift.prospective.run import record_supervisor_review

    issued = datetime(2026, 11, 27, 18, 10, tzinfo=UTC)
    perform_daily(tmp_path, "observation", issued, collection(issued))
    receipt = json.loads(
        (tmp_path / "observation" / "terra" / "receipt.json").read_text()
    )
    proposal = InvestmentProposal(
        proposal_id=UUID(receipt["proposal_id"]),
        as_of=issued,
        action="hold",
        symbol="AAPL",
        quantity=0,
        thesis="Synthetic hold.",
        evidence_ids=(),
        uncertainty="Fixture.",
        allocation_reasoning="Cash.",
        exit_conditions=(),
        execution="simulation",
        inference="native_supervised",
        model_identity=MODELS["sol"] if defect == "model" else MODELS["terra"],
    )
    if defect == "inference":
        proposal = proposal.model_copy(
            update={"inference": "scripted", "model_identity": None}
        )
    elif defect == "as_of":
        proposal = proposal.model_copy(update={"as_of": issued + timedelta(seconds=1)})
    ledger = SQLiteLedger(
        tmp_path / "observation" / "terra.sqlite", create_schema=False
    )
    events = ledger.verified_events()
    review = next(e for e in events if e.event_type == "manager.prospective_review")
    _, _, _, _, book_id, _ = replay(events)
    if defect == "prior_intent":
        append_manager_event(
            ledger,
            book_id=book_id,
            event_type="manager.prospective_intent",
            dedup_key=f"prospective-intent:{receipt['proposal_id']}",
            timestamp=issued + timedelta(minutes=1),
            payload={"proposal": json.loads(proposal.model_dump_json())},
            expected_previous_hash=events[-1].event_hash,
        )
        events = ledger.verified_events()
    stage = append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.prospective_stage",
        dedup_key="wrong-stage-key"
        if defect == "stage_key"
        else f"prospective-stage:{receipt['proposal_id']}",
        timestamp=issued + timedelta(minutes=1),
        payload={
            "proposal": json.loads(proposal.model_dump_json()),
            "review_hash": review.event_hash,
        },
        expected_previous_hash=events[-1].event_hash,
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return issued + timedelta(minutes=1)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    before = ledger.verified_events()
    with pytest.raises(
        ValueError, match="invalid supervisor rejection|rejected review"
    ):
        record_supervisor_review(
            tmp_path,
            "terra",
            stage_hash=stage.event_hash,
            actor="reviewer",
            decision="reject",
            rationale="Synthetic rejection.",
            citations={},
        )
    assert ledger.verified_events() == before

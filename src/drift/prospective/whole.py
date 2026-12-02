"""Offline whole-portfolio review, supervision and settlement for one book."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path
from uuid import uuid7

from pydantic import Field

from drift.domain.common import FrozenModel, NonBlankStr, SHA256Hash
from drift.domain.events import AuditEvent
from drift.errors import LedgerIntegrityError
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    DECISION,
    PROSPECTIVE_EXPIRED,
    PROSPECTIVE_INTENT,
    PROSPECTIVE_REVIEW,
    PROSPECTIVE_SEAL,
    PROSPECTIVE_STAGE,
    PROSPECTIVE_SUPERVISOR_REVIEW,
    Json,
    append_manager_event,
    model_json,
    replay,
    session_for,
    thaw,
)
from drift.manager.models import (
    CENT_BASIS_ALLOCATION,
    PROSPECTIVE_SEAL_REQUIRED,
    WHOLE_PORTFOLIO_LEDGER,
    WHOLE_PORTFOLIO_V1,
    IngestBatch,
    InvestmentProposal,
    ResearchPacket,
    SimulationMandate,
)
from drift.manager.service import PortfolioManager, _pending_executions
from drift.memory.recorder import deterministic_memory_uuid7
from drift.prospective.config import CASH, MODELS, TRADING_SYMBOLS, pilot_mandate

BOOK = WHOLE_PORTFOLIO_LEDGER


class PlanAction(FrozenModel):
    proposal: InvestmentProposal
    horizon: NonBlankStr


class PortfolioPlan(FrozenModel):
    receipt_hash: SHA256Hash
    thesis: NonBlankStr
    actions: tuple[PlanAction, ...] = Field(max_length=len(TRADING_SYMBOLS))


def add_commands(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("open").add_argument("packet", type=Path)
    commands.add_parser("ingest").add_argument("batch", type=Path)
    stage = commands.add_parser("stage")
    stage.add_argument("plan", type=Path)
    approval = commands.add_parser("review-stage")
    approval.add_argument("stage_hash")
    approval.add_argument("--actor", required=True)
    approval.add_argument("--decision", choices=("approve", "reject"), required=True)
    approval.add_argument("--rationale", required=True)
    abort = commands.add_parser("abort-stage")
    abort.add_argument("--reason", required=True)
    resume = commands.add_parser("resume-stage")
    resume.add_argument("stage_hash")
    timed = [stage, approval, abort, resume]
    for name in ("context", "inspect-stage", "settle", "mark", "status"):
        timed.append(commands.add_parser(name))
    for command in timed:
        command.add_argument("--now", help="offline scenario clock (default UTC now)")


def _rules() -> SimulationMandate:
    defaults = pilot_mandate()
    return SimulationMandate.model_validate(
        {
            **defaults.model_dump(),
            "min_cash_after": "0",
            "acknowledgements": tuple(
                item
                for item in defaults.acknowledgements
                if item != PROSPECTIVE_SEAL_REQUIRED
            )
            + (WHOLE_PORTFOLIO_V1,),
        }
    )


def require_separate_state(state: Path, legacy_default: Path) -> None:
    if (
        state.is_relative_to(legacy_default.resolve())
        or any(
            (state / name).exists()
            for name in ("observation", "readiness", "window.json")
        )
        or any(
            (parent / BOOK).exists()
            or (parent / "window.json").exists()
            or any(
                (parent / role / "sol.sqlite").exists()
                for role in ("observation", "readiness")
            )
            or (parent / "observation" / "terra.sqlite").exists()
            for parent in state.parents
        )
    ):
        raise ValueError(
            "whole-portfolio simulation requires a separate state directory"
        )
    if (state / BOOK).is_symlink():
        raise ValueError("whole-portfolio ledger must be local to its state directory")


def run(args: argparse.Namespace, clock: Callable[[], datetime]) -> dict[str, object]:
    """Run under the prospective state lock, separate from the v0.6 files."""
    path = args.state / BOOK
    operation = args.operation
    rules = _rules()
    if operation == "open":
        packet = ResearchPacket.model_validate_json(args.packet.read_bytes())
        if CENT_BASIS_ALLOCATION not in packet.limitations:
            raise ValueError(
                "opening packet must declare cent-rounded partial-sale basis"
            )
        if (
            packet.portfolio_context.cash != CASH
            or any(
                item.available_at > packet.portfolio_context.as_of
                or item.price_role == "trade"
                for item in packet.evidence
            )
            or any(
                point.available_at > packet.portfolio_context.as_of
                for point in packet.benchmark
            )
        ):
            raise ValueError("opening requires $10,000 cash and inputs visible at open")
        _, opened = PortfolioManager.open(path, packet, rules)
        return {"mandate": WHOLE_PORTFOLIO_V1, "status": _object(opened)["status"]}
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    packet, mandate, *_rest = replay(events)
    if mandate != rules:
        raise ValueError("ledger does not use the whole-portfolio mandate")
    manager = PortfolioManager(ledger)
    now = clock()
    review = _latest(events, PROSPECTIVE_REVIEW)
    stage = _linked(events, PROSPECTIVE_STAGE, "review_hash", review)
    approval = _linked(events, PROSPECTIVE_SUPERVISOR_REVIEW, "stage_hash", stage)
    intent = _linked(events, PROSPECTIVE_INTENT, "approval_hash", approval)
    seal = _linked(events, PROSPECTIVE_SEAL, "intent_hash", intent)
    aborted = _linked(events, PROSPECTIVE_EXPIRED, "review_hash", review)
    applying = intent is not None and seal is None and aborted is None

    if operation == "status":
        context = _context(manager, events, now)
        return {
            "mandate": WHOLE_PORTFOLIO_V1,
            "report": context["performance"],
            "context": context,
        }
    if operation == "inspect-stage":
        return {
            "stage_hash": stage.event_hash if stage else None,
            "stage": thaw(stage.payload) if stage else None,
            "approval": thaw(approval.payload) if approval else None,
            "applying": applying,
            "seal_hash": seal.event_hash if seal else None,
            "abort": thaw(aborted.payload) if aborted else None,
        }
    if operation == "abort-stage":
        if review is None or seal is not None:
            raise ValueError("there is no unsealed review to abort")
        if not args.reason.strip():
            raise ValueError("an abort reason is required")
        payload = {"review_hash": review.event_hash, "reason": args.reason}
        if aborted is None:
            aborted = _append(ledger, events, PROSPECTIVE_EXPIRED, now, payload)
        elif thaw(aborted.payload) != payload:
            raise ValueError("review already aborted with a different reason")
        return {"status": "aborted", "abort_hash": aborted.event_hash}
    if operation == "resume-stage":
        if stage is None or approval is None or args.stage_hash != stage.event_hash:
            raise ValueError("resume must name the exact approved active stage hash")
        if aborted is not None:
            rejection = thaw(aborted.payload).get("rejection")
            if rejection is not None:
                return {
                    "status": "rejected",
                    "abort_hash": aborted.event_hash,
                    "action": rejection,
                }
            raise ValueError("the plan was aborted")
        return _resume(ledger, manager, events, stage, approval, intent, seal, clock)
    if applying:
        raise ValueError("resume or abort the interrupted plan before other writes")
    if operation == "ingest":
        batch = IngestBatch.model_validate_json(args.batch.read_bytes())
        return dict(_object(manager.ingest(batch)))
    if operation in {"settle", "mark"}:
        if now < events[-1].timestamp:
            raise ValueError("operation time precedes the latest ledger event")
        if operation == "mark":
            return dict(_object(manager.mark(now)))
        return {
            "execution": manager.execute_pending(now),
            "report": manager.report(now),
        }
    _require_review_session(packet, now)
    if operation == "context":
        pending, _used = _pending_executions(events, now)
        barriers = sealed_actions(events, now)
        if any(leg.proposal_id in barriers for leg in pending):
            raise ValueError("settle the previous plan before exporting another review")
        if review is None or review != events[-1] or review.timestamp != now:
            context = _context(manager, events, now)
            review = _append(
                ledger,
                events,
                PROSPECTIVE_REVIEW,
                now,
                {
                    "context": context,
                    "review_id": str(uuid7()),
                    "model_identity": MODELS["sol"],
                },
            )
        return _review_output(review, packet)
    if review is None or aborted is not None or seal is not None:
        raise ValueError("export an active whole-portfolio review first")
    _require_review_session(packet, now, review.timestamp)
    if operation == "stage":
        plan = PortfolioPlan.model_validate_json(args.plan.read_bytes())
        _check_plan(plan, review, mandate.allowed_symbols)
        payload = {"review_hash": review.event_hash, "plan": model_json(plan)}
        if stage is None:
            if events[-1] != review:
                raise ValueError("review is stale; export a fresh context")
            stage = _append(ledger, events, PROSPECTIVE_STAGE, now, payload)
        elif thaw(stage.payload) != payload:
            raise ValueError("a different plan is already staged for this receipt")
        return {"stage_hash": stage.event_hash}
    if stage is None or args.stage_hash != stage.event_hash:
        raise ValueError("approval must name the exact active stage hash")
    if not args.actor.strip() or not args.rationale.strip():
        raise ValueError("a supervisor actor and rationale are required")
    payload = {
        "stage_hash": stage.event_hash,
        "decision": args.decision,
        "actor": args.actor,
        "rationale": args.rationale,
    }
    if approval is None:
        if events[-1] != stage:
            raise ValueError("stage is stale; export a fresh context")
        approval = _append(ledger, events, PROSPECTIVE_SUPERVISOR_REVIEW, now, payload)
    elif thaw(approval.payload) != payload:
        raise ValueError("stage already has a different supervisory decision")
    return {"status": args.decision, "approval_hash": approval.event_hash}


def _object(value: Json) -> dict[str, Json]:
    if not isinstance(value, dict):
        raise LedgerIntegrityError("expected an object in the whole-portfolio ledger")
    return value


def _latest(events: tuple[AuditEvent, ...], kind: str) -> AuditEvent | None:
    return next((event for event in reversed(events) if event.event_type == kind), None)


def _linked(
    events: tuple[AuditEvent, ...], kind: str, key: str, target: AuditEvent | None
) -> AuditEvent | None:
    if target is None:
        return None
    return next(
        (
            event
            for event in events
            if event.event_type == kind
            and thaw(event.payload).get(key) == target.event_hash
        ),
        None,
    )


def _append(
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    kind: str,
    now: datetime,
    payload: dict[str, Json],
) -> AuditEvent:
    head = events[-1]
    if now < head.timestamp:
        raise ValueError("operation time precedes the latest ledger event")
    return append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type=kind,
        dedup_key=f"whole:{kind}:{head.event_hash}",
        timestamp=now,
        payload=payload,
        expected_previous_hash=head.event_hash,
    )


def _require_review_session(
    packet: ResearchPacket, now: datetime, issued: datetime | None = None
) -> None:
    day = session_for(packet, now)
    if (
        day is None
        or day in packet.settlement_only_dates
        or (issued is not None and session_for(packet, issued) != day)
    ):
        raise ValueError("operation is outside the receipt's decision session")


def _leg_id(review: AuditEvent, symbol: str) -> str:
    return str(deterministic_memory_uuid7(f"whole:{review.event_hash}:{symbol}"))


def _review_output(review: AuditEvent, packet: ResearchPacket) -> dict[str, object]:
    body = thaw(review.payload)
    return {
        "receipt": {
            "review_hash": review.event_hash,
            "model_identity": MODELS["sol"],
            "as_of": review.timestamp.isoformat(),
            "proposal_ids": {
                item.symbol: _leg_id(review, item.symbol) for item in packet.instruments
            },
        },
        "context": body["context"],
        "instruction": (
            "Review cash and all held positions together. Include one action per "
            "held symbol, and buys only for new positions. Use an empty action "
            "list for an all-cash hold. State a book thesis, and include a "
            "horizon and exit conditions for each action. Cite supporting "
            "items from this review for that symbol. Use the receipt's proposal IDs, "
            "cutoff and model identity with simulation execution and native_supervised "
            "inference. Return one PortfolioPlan."
        ),
        "plan_schema": PortfolioPlan.model_json_schema(),
    }


def _read_plan(stage: AuditEvent) -> PortfolioPlan:
    return PortfolioPlan.model_validate_json(json.dumps(thaw(stage.payload)["plan"]))


def _check_plan(
    plan: PortfolioPlan, review: AuditEvent, allowed_symbols: tuple[str, ...]
) -> None:
    if plan.receipt_hash != review.event_hash:
        raise ValueError("plan does not name the saved review receipt")
    context = _object(thaw(review.payload)["context"])
    book = _object(context["book"])
    positions = book["holdings"]
    assert isinstance(positions, list)
    held = {str(_object(row)["symbol"]) for row in positions}
    visible: dict[str, Json] = {}
    for section, key in (("evidence", "evidence_id"), ("decisions", "outcome_id")):
        rows = context[section]
        assert isinstance(rows, list)
        for row in rows:
            record = _object(row)
            visible[str(record[key])] = record["symbol"]
    acted: set[str] = set()
    for leg in plan.actions:
        action = leg.proposal
        symbol = action.symbol
        if symbol in acted or symbol not in allowed_symbols:
            raise ValueError("plan must name each allowed symbol at most once")
        if symbol not in held and action.action != "buy":
            raise ValueError("only a buy can introduce a new symbol")
        if (
            str(action.proposal_id) != _leg_id(review, symbol)
            or action.as_of != review.timestamp
            or action.execution != "simulation"
            or action.model_identity != MODELS["sol"]
            or action.inference != "native_supervised"
            or action.system_cost is not None
            or action.comparison_claims
        ):
            raise ValueError(
                "action does not match the receipt and simulation contract"
            )
        if not action.exit_conditions:
            raise ValueError("every action must include a reassessment condition")
        if any(visible.get(citation) != symbol for citation in action.evidence_ids):
            raise ValueError(
                "action cites evidence outside its symbol in the saved review"
            )
        acted.add(symbol)
    if not held <= acted:
        raise ValueError("plan must cover every held position")


def _ordered(plan: PortfolioPlan) -> list[PlanAction]:
    rank = {"sell": 0, "buy": 1, "hold": 2}
    return sorted(
        plan.actions, key=lambda leg: (rank[leg.proposal.action], leg.proposal.symbol)
    )


def _resume(
    ledger: SQLiteLedger,
    manager: PortfolioManager,
    events: tuple[AuditEvent, ...],
    stage: AuditEvent,
    approval: AuditEvent,
    intent: AuditEvent | None,
    seal: AuditEvent | None,
    clock: Callable[[], datetime],
) -> dict[str, object]:
    if thaw(approval.payload)["decision"] != "approve":
        raise ValueError("the supervisor rejected the plan")
    plan = _read_plan(stage)
    if seal is not None:
        sealed_actions(events, seal.timestamp)
        return _seal_result(seal)
    now = clock()
    packet, *_rest = replay(events)
    review = next(event for event in events if event.event_hash == plan.receipt_hash)
    _require_review_session(packet, now, review.timestamp)
    if intent is None:
        if events[-1] != approval:
            raise ValueError("approval is stale; export a fresh context")
        intent = _append(
            ledger,
            events,
            PROSPECTIVE_INTENT,
            now,
            {"approval_hash": approval.event_hash},
        )
    events = ledger.verified_events()
    recorded = _decisions_after_intent(events, intent, plan, complete=False)
    for index, leg in enumerate(_ordered(plan)):
        action = leg.proposal.model_copy(update={"as_of": intent.timestamp})
        result = (
            thaw(recorded[index].payload)
            if index < len(recorded)
            else _object(manager.propose(action, enforce_event_time=True))
        )
        if result["status"] != "accepted":
            events = ledger.verified_events()
            aborted = _append(
                ledger,
                events,
                PROSPECTIVE_EXPIRED,
                clock(),
                {"review_hash": review.event_hash, "rejection": result},
            )
            return {
                "status": "rejected",
                "abort_hash": aborted.event_hash,
                "action": result,
            }
    events = ledger.verified_events()
    now = clock()
    _require_review_session(packet, now, review.timestamp)
    decisions = _decisions_after_intent(events, intent, plan, complete=True)
    seal = _append(
        ledger,
        events,
        PROSPECTIVE_SEAL,
        now,
        {
            "intent_hash": intent.event_hash,
            "decisions": [event.event_hash for event in decisions],
        },
    )
    return _seal_result(seal)


def _seal_result(seal: AuditEvent) -> dict[str, object]:
    return {
        "status": "sealed",
        "seal_hash": seal.event_hash,
        "decision_hashes": thaw(seal.payload)["decisions"],
        "sealed_at": seal.timestamp.isoformat(),
    }


def _decisions_after_intent(
    events: tuple[AuditEvent, ...],
    intent: AuditEvent,
    plan: PortfolioPlan,
    *,
    complete: bool,
) -> tuple[AuditEvent, ...]:
    suffix = events[events.index(intent) + 1 :]
    proposed = _ordered(plan)
    if len(suffix) > len(proposed) or (complete and len(suffix) != len(proposed)):
        raise LedgerIntegrityError(
            "whole-portfolio decision count does not match the plan"
        )
    for event, leg in zip(suffix, proposed, strict=False):
        action = leg.proposal.model_copy(update={"as_of": intent.timestamp})
        if (
            event.event_type != DECISION
            or event.timestamp != intent.timestamp
            or event.deduplication_key != f"proposal:{action.proposal_id}"
            or thaw(event.payload).get("proposal") != model_json(action)
            or (complete and thaw(event.payload).get("status") != "accepted")
        ):
            raise LedgerIntegrityError(
                "whole-portfolio decision does not match the plan"
            )
    return suffix


def _approved_plan(events: tuple[AuditEvent, ...], intent: AuditEvent) -> PortfolioPlan:
    index = events.index(intent)
    if index < 3:
        raise LedgerIntegrityError("whole-portfolio intent is missing its approval")
    review, stage, approval = events[index - 3 : index]
    if (
        review.event_type != PROSPECTIVE_REVIEW
        or stage.event_type != PROSPECTIVE_STAGE
        or approval.event_type != PROSPECTIVE_SUPERVISOR_REVIEW
        or thaw(stage.payload).get("review_hash") != review.event_hash
        or thaw(approval.payload).get("stage_hash") != stage.event_hash
        or thaw(approval.payload).get("decision") != "approve"
        or thaw(intent.payload).get("approval_hash") != approval.event_hash
    ):
        raise LedgerIntegrityError("whole-portfolio approval does not bind the plan")
    plan = _read_plan(stage)
    if plan.receipt_hash != review.event_hash:
        raise LedgerIntegrityError("whole-portfolio plan does not bind the receipt")
    return plan


def require_plan_leg(
    events: tuple[AuditEvent, ...], proposal: InvestmentProposal
) -> None:
    intent = _latest(events, PROSPECTIVE_INTENT)
    if intent is None:
        raise ValueError("whole-portfolio decisions require an approved plan")
    plan = _approved_plan(events, intent)
    decisions = _decisions_after_intent(events, intent, plan, complete=False)
    if len(decisions) < len(plan.actions):
        next_action = _ordered(plan)[len(decisions)].proposal
        if proposal == next_action.model_copy(update={"as_of": intent.timestamp}):
            return
    raise ValueError("proposal is not the next approved action in the active plan")


def _sealed_plans(
    events: tuple[AuditEvent, ...], as_of: datetime
) -> Iterator[tuple[AuditEvent, PortfolioPlan]]:
    by_hash = {event.event_hash: event for event in events}
    for index, seal in enumerate(events):
        if seal.event_type != PROSPECTIVE_SEAL or seal.timestamp > as_of:
            continue
        body = thaw(seal.payload)
        intent = by_hash.get(str(body.get("intent_hash")))
        prefix = events[:index]
        if (
            intent is None
            or intent.event_type != PROSPECTIVE_INTENT
            or intent not in prefix
        ):
            raise LedgerIntegrityError("whole-portfolio seal is missing its intent")
        plan = _approved_plan(prefix, intent)
        decisions = _decisions_after_intent(prefix, intent, plan, complete=True)
        if seal.timestamp < intent.timestamp or body.get("decisions") != [
            event.event_hash for event in decisions
        ]:
            raise LedgerIntegrityError(
                "whole-portfolio seal does not bind all decisions"
            )
        yield seal, plan


def _action_index(
    plans: Iterable[tuple[AuditEvent, PortfolioPlan]],
) -> dict[str, tuple[datetime, PlanAction]]:
    return {
        str(leg.proposal.proposal_id): (seal.timestamp, leg)
        for seal, plan in plans
        for leg in plan.actions
    }


def sealed_actions(
    events: tuple[AuditEvent, ...], as_of: datetime
) -> dict[str, tuple[datetime, PlanAction]]:
    """Only a complete, approved decision suffix can authorize any fill."""
    return _action_index(_sealed_plans(events, as_of))


def _context(
    manager: PortfolioManager, events: tuple[AuditEvent, ...], now: datetime
) -> dict[str, Json]:
    context = _object(manager.context(now, include_exit_conditions=True))
    plans = list(_sealed_plans(events, now))
    actions = _action_index(plans)
    decisions = context["decisions"]
    assert isinstance(decisions, list)
    retained: list[Json] = []
    for row in decisions:
        view = _object(row)
        matched = actions.get(str(view["outcome_id"]).removeprefix("outcome:"))
        if matched is not None:
            when, leg = matched
            retained.append(
                {**view, "horizon": leg.horizon, "sealed_at": when.isoformat()}
            )
    context["decisions"] = retained
    context["mandate"] = model_json(_rules())
    context["plans"] = [
        {
            "sealed_at": seal.timestamp.isoformat(),
            "thesis": plan.thesis,
            "seal_hash": seal.event_hash,
        }
        for seal, plan in plans
    ]
    report = _object(manager.report(now))
    book = _object(context["book"])
    for key in (
        "holdings_market_value",
        "net_asset_value",
        "valuation",
        "valuation_reason",
    ):
        book[key] = report[key]
    book["marked"] = report["valuation"] == "marked"
    context["performance"] = report
    return context

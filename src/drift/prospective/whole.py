"""Offline whole-portfolio review, supervision and settlement for one book."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterable, Iterator
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta
from pathlib import Path
from uuid import UUID, uuid7

from pydantic import Field

from drift.domain.common import FrozenModel, NonBlankStr, SHA256Hash
from drift.domain.events import AuditEvent
from drift.errors import LedgerIntegrityError
from drift.ledger.sqlite import SQLiteLedger
from drift.manager._verified_cache import verified_events_cached
from drift.manager.book import (
    DECISION,
    PROSPECTIVE_EXPIRED,
    PROSPECTIVE_INTENT,
    PROSPECTIVE_REVIEW,
    PROSPECTIVE_SEAL,
    PROSPECTIVE_STAGE,
    PROSPECTIVE_SUPERVISOR_REVIEW,
    WHOLE_ABORT,
    Json,
    append_manager_event,
    identity_hash,
    model_json,
    replay,
    session_for,
    thaw,
)
from drift.manager.evidence_validity import citation_clock
from drift.manager.models import (
    CENT_BASIS_ALLOCATION,
    PROSPECTIVE_SEAL_REQUIRED,
    WHOLE_LIVE,
    WHOLE_PORTFOLIO_LEDGER,
    WHOLE_PORTFOLIO_V1,
    IngestBatch,
    InvestmentProposal,
    ResearchPacket,
    SimulationMandate,
)
from drift.manager.service import (
    PortfolioManager,
    _pending_executions,
    _whole_coverage_available,
)
from drift.memory.recorder import deterministic_memory_uuid7
from drift.prospective import native_plan, native_worker, whole_market
from drift.prospective.config import CASH, MODELS, TRADING_SYMBOLS, pilot_mandate
from drift.prospective.file_review import AuthorityRead
from drift.prospective.window import NY, verify_current_window

BOOK = WHOLE_PORTFOLIO_LEDGER
DECISION_CUTOFF_NY = time(11, 25)
NATIVE_START_CUTOFF_NY = time(11, 10)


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
    commands.add_parser("configure-live").add_argument(
        "--start", type=date.fromisoformat
    )
    for name in ("prepare-live", "open-live", "collect-live", "screen"):
        commands.add_parser(name)
    commands.add_parser("ingest-research").add_argument("research", type=Path)
    extension = commands.add_parser("extend-live")
    extension.add_argument("--actor", required=True)
    extension.add_argument("--parent", required=True)
    extension.add_argument("--qualification", type=Path, required=True)
    claim = commands.add_parser("claim-turn")
    claim.add_argument("session_id", type=UUID)
    claim.add_argument("prompt", type=Path)
    claim.add_argument(
        "--model-provider", choices=("openai", "openai_token_sharing"), default="openai"
    )
    file_claim = commands.add_parser("claim-file-turn")
    file_claim.add_argument("--timer-task-id")
    file_claim.add_argument("--cwd", type=Path)
    file_claim.add_argument("--authority", nargs=2, metavar=("THREAD_ID", "ITEM_ID"))
    recovery = commands.add_parser("recover-turn")
    recovery.add_argument("date", type=date.fromisoformat)
    stage = commands.add_parser("stage")
    stage.add_argument("plan", type=Path)
    stage.add_argument("--runtime", type=Path)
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
            or whole_market.configured(parent)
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
    if any(
        (state / name).is_symlink()
        for name in (BOOK, whole_market.CALENDAR, whole_market.CAPTURE)
    ):
        raise ValueError("whole-portfolio files must be local to their state directory")


def run(args: argparse.Namespace, clock: Callable[[], datetime]) -> dict[str, object]:
    """Run under the prospective state lock, separate from the v0.6 files."""
    operation = args.operation
    if operation == "configure-live":
        return whole_market.configure(args.state, args.start)
    live = whole_market.configured(args.state)
    if live and (
        getattr(args, "now", None) is not None or operation in {"open", "ingest"}
    ):
        raise ValueError(
            "live whole books require the wall clock and verified input commands"
        )
    if (
        operation
        in {"prepare-live", "open-live", "collect-live", "ingest-research", "screen"}
        and not live
    ):
        raise ValueError("configure a source-checked whole live window first")
    with whole_market.live_scope(args.state) if live else nullcontext():
        return _run(args, clock)


def _run(args: argparse.Namespace, clock: Callable[[], datetime]) -> dict[str, object]:
    path = args.state / BOOK
    operation = args.operation
    rules = _rules()
    if operation == "prepare-live":
        return whole_market.prepare(args.state)
    if operation == "open-live":
        return whole_market.open_live(args.state, rules)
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
    events = verified_events_cached(ledger)
    packet, mandate, *_rest = replay(events)
    if mandate != rules:
        raise ValueError("ledger does not use the whole-portfolio mandate")
    live = whole_market.require_live_book(args.state, packet)
    if operation == "extend-live":
        return whole_market.extend_live(
            args.state,
            ledger,
            events,
            actor=args.actor,
            expected_parent=args.parent,
            qualification_path=args.qualification,
        )
    manager = PortfolioManager(ledger)
    if live and operation in {"stage", "stage-worker", "review-stage"}:
        verify_current_window(args.state / whole_market.CALENDAR)
    now = clock()
    review = _latest(events, PROSPECTIVE_REVIEW)
    stage = _linked(events, PROSPECTIVE_STAGE, "review_hash", review)
    approval = _linked(events, PROSPECTIVE_SUPERVISOR_REVIEW, "stage_hash", stage)
    intent = _linked(events, PROSPECTIVE_INTENT, "approval_hash", approval)
    seal = _linked(events, PROSPECTIVE_SEAL, "intent_hash", intent)
    aborted = _abort_for_review(events, review, intent)
    applying = intent is not None and seal is None and aborted is None

    if operation in {"claim-turn", "claim-file-turn", "recover-turn"} and not live:
        raise ValueError("native turn claims require a source-checked live book")
    if operation == "recover-turn":
        claim = native_plan.load_claim(args.state, args.date)
        if claim is None:
            raise ValueError("no native turn was claimed for this decision date")
        reply = native_plan.recover_reply(args.state, args.date, claim)
        return reply.model_dump(mode="json")
    if operation == "status":
        context = _context(manager, events, now)
        if live:
            context.update(whole_market.input_receipts(events, now))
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
        payload = _abort_payload(review, intent, reason=args.reason)
        if aborted is None:
            aborted = _append(ledger, events, WHOLE_ABORT, now, payload)
        elif thaw(aborted.payload).get("reason") != args.reason:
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
        if live and seal is None:
            verify_current_window(args.state / whole_market.CALENDAR)
        return _resume(
            ledger,
            manager,
            events,
            stage,
            approval,
            intent,
            seal,
            clock,
            live_state=args.state if live else None,
        )
    if operation == "screen":
        context = _context(manager, events, now)
        context.update(whole_market.input_receipts(events, now))
        return {
            "status": "screening",
            "context": context,
            "instruction": (
                "Identify material gaps and counter-theses for the book. Assess "
                "primary releases, including point-in-time macro data when material. "
                "Use ingest-research to admit vetted native citations."
            ),
        }
    if applying:
        assert review is not None and intent is not None
        if (
            not live
            or operation not in {"collect-live", "settle", "mark"}
            or _open_live_decision_window(packet, now, review.timestamp)
        ):
            raise ValueError("resume or abort the interrupted plan before other writes")
        expiration = _append(
            ledger,
            events,
            WHOLE_ABORT,
            now,
            _abort_payload(
                review, intent, reason="decision window expired before seal"
            ),
        )
        events = (*events, expiration)
    if operation == "collect-live":
        return whole_market.collect_into(args.state, ledger, events, packet, mandate)
    if operation == "ingest-research":
        return whole_market.ingest_research(ledger, events, args.research, now)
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
    day = _require_review_session(packet, now)
    if WHOLE_LIVE in packet.limitations:
        _require_unsealed_date(packet, events, day)
    if live and not _whole_coverage_available(packet, events, now):
        raise ValueError(
            "collect current-session corporate-action coverage before review"
        )
    if operation == "context":
        pending, _used = _pending_executions(events, now)
        barriers = sealed_actions(events, now)
        if any(leg.proposal_id in barriers for leg in pending):
            raise ValueError("settle the previous plan before exporting another review")
        same_session = review is not None and session_for(
            packet, review.timestamp
        ) == session_for(packet, now)
        if (
            stage is not None
            and same_session
            and aborted is None
            and seal is None
            and events[-1] in (stage, approval)
        ):
            raise ValueError(
                "inspect, resume or abort the existing stage before replacing it"
            )
        if live and review is not None and same_session:
            if aborted is not None:
                raise ValueError("the decision attempt for this date was aborted")
            if review != events[-1]:
                raise ValueError("the decision review for this date is already frozen")
            return _review_output(review, packet, live=True)
        if review is None or review != events[-1] or not same_session:
            context = _context(manager, events, now)
            if live:
                context.update(whole_market.input_receipts(events, now))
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
        return _review_output(review, packet, live=live)
    if review is None or aborted is not None or seal is not None:
        raise ValueError("export an active whole-portfolio review first")
    _require_review_session(packet, now, review.timestamp)
    if operation in {"claim-turn", "claim-file-turn"}:
        assert live
        if stage is not None or events[-1] != review:
            raise ValueError("claim requires the current unstaged review")
        if now.astimezone(NY).time() >= NATIVE_START_CUTOFF_NY:
            raise ValueError("less than 15 minutes remain before the decision cutoff")
        receipt = _frozen_review(review, packet)
        if operation == "claim-file-turn":
            authority = (
                AuthorityRead(thread_id=args.authority[0], item_id=args.authority[1])
                if args.authority is not None
                else None
            )
            return native_plan.claim_file_turn(
                args.state,
                day,
                review.event_hash,
                receipt,
                now,
                timer_task_id=args.timer_task_id,
                authority=authority,
                cwd=args.cwd,
            )
        prompt = args.prompt.read_bytes()
        if not prompt.endswith(receipt):
            raise ValueError("native prompt must end with the exact frozen review")
        return native_plan.claim_turn(
            args.state,
            day,
            review.event_hash,
            args.session_id,
            prompt,
            now,
            model_provider=args.model_provider,
        )
    if operation in {"stage", "stage-worker"}:
        if operation == "stage-worker" and not live:
            raise ValueError("worker staging requires a source-checked live book")
        manual = operation == "stage"
        if manual:
            body = args.plan.read_bytes()
            native_worker.require_unique_json(body)
            plan = PortfolioPlan.model_validate_json(body)
            if live:
                if args.runtime is None:
                    raise ValueError("stage requires the native runtime receipt")
                runtime = whole_market.PlanRuntime.model_validate_json(
                    args.runtime.read_bytes()
                )
                _check_runtime(runtime, plan, review, now)
            elif args.runtime is not None:
                raise ValueError("native runtime receipts are supported by live books")
        if live:
            claim, reply = _recover_stage_reply(args.state, day, review, packet)
            if manual:
                if body != reply.answer.encode():
                    raise ValueError(
                        "stage input differs from the original native reply"
                    )
            else:
                if claim.worker is None:
                    raise ValueError(
                        "unattended staging requires the standalone worker claim"
                    )
                native_worker.require_unique_json(reply.answer.encode())
                plan = PortfolioPlan.model_validate_json(reply.answer)
                assert reply.trace_sha256 is not None and claim.session_id is not None
                runtime = whole_market.PlanRuntime(
                    engine="codex",
                    model=native_worker.MODEL,
                    reasoning_effort=native_worker.EFFORT,
                    session_id=str(claim.session_id),
                    completed_at=reply.completed_at,
                    receipt_hash=review.event_hash,
                    plan_sha256=identity_hash(plan),
                    trace_sha256=reply.trace_sha256,
                )
            now = clock()
            _require_review_session(packet, now, review.timestamp)
            recorded = thaw(stage.payload) if stage is not None else {}
            legacy_inline = _legacy_inline_reply(recorded, claim, reply)
            legacy_runtime = (
                whole_market.PlanRuntime.model_validate_json(
                    json.dumps(recorded["native_runtime"])
                )
                if legacy_inline
                else None
            )
            _check_runtime_reply(
                runtime,
                claim,
                reply,
                legacy_inline=(
                    legacy_runtime is not None
                    and runtime.trace_sha256 == legacy_runtime.trace_sha256
                ),
            )
            _check_runtime(runtime, plan, review, now)
            if legacy_runtime is not None:
                runtime = runtime.model_copy(
                    update={"trace_sha256": legacy_runtime.trace_sha256}
                )
        _check_plan(plan, review, mandate.allowed_symbols, live=live)
        payload = {"review_hash": review.event_hash, "plan": model_json(plan)}
        if live:
            assert claim is not None
            payload.update(
                native_runtime=model_json(runtime),
                native_turn_id=str(reply.turn_id),
                native_started_at=reply.started_at.isoformat(),
                native_reply_sha256=(
                    recorded["native_reply_sha256"]
                    if legacy_inline
                    else identity_hash(reply)
                ),
            )
            if claim.worker is not None:
                payload.update(
                    native_worker_request_id=str(claim.worker.request_id),
                    native_worker_config_sha256=identity_hash(claim.worker),
                )
        if stage is None:
            if events[-1] != review:
                raise ValueError("review is stale; export a fresh context")
            stage = _append(ledger, events, PROSPECTIVE_STAGE, now, payload)
        elif thaw(stage.payload) != payload:
            raise ValueError("a different plan is already staged for this receipt")
        return {"stage_hash": stage.event_hash}
    if stage is None or args.stage_hash != stage.event_hash:
        raise ValueError("approval must name the exact active stage hash")
    if live and args.decision == "approve":
        _recheck_native_stage(args.state, day, review, packet, stage)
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
) -> date:
    day = session_for(packet, now)
    if (
        day is None
        or day in packet.settlement_only_dates
        or (issued is not None and session_for(packet, issued) != day)
    ):
        raise ValueError("operation is outside the receipt's decision session")
    if WHOLE_LIVE in packet.limitations and _live_cutoff_passed(now):
        raise ValueError("the 10:25 a.m. Central decision cutoff has passed")
    return day


def _live_cutoff_passed(now: datetime) -> bool:
    return now.astimezone(NY).time() >= DECISION_CUTOFF_NY


def _open_live_decision_window(
    packet: ResearchPacket, now: datetime, issued: datetime
) -> bool:
    day = session_for(packet, now)
    return (
        day is not None
        and day == session_for(packet, issued)
        and day not in packet.settlement_only_dates
        and not _live_cutoff_passed(now)
    )


def _frozen_review(review: AuditEvent, packet: ResearchPacket) -> bytes:
    return (
        json.dumps(
            _review_output(review, packet, live=True),
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n"
    ).encode()


def _recover_stage_reply(
    state: Path, day: date, review: AuditEvent, packet: ResearchPacket
) -> tuple[native_plan.TurnClaim, native_plan.TurnReply]:
    claim = native_plan.load_claim(state, day)
    if claim is None:
        raise ValueError("stage requires a previously claimed native turn")
    if claim.review_hash != review.event_hash or claim.experiment_sha256 is not None:
        raise ValueError("stage requires the reply to the exact claimed turn")
    if claim.worker is not None:
        reply = native_plan.recover_reply(
            state, day, claim, frozen=_frozen_review(review, packet)
        )
    else:
        reply = native_plan.recover_reply(state, day, claim)
    if reply.started_at.astimezone(NY).time() >= NATIVE_START_CUTOFF_NY:
        raise ValueError("the native turn started after its 10:10 Central deadline")
    return claim, reply


def _check_runtime_reply(
    runtime: whole_market.PlanRuntime,
    claim: native_plan.TurnClaim,
    reply: native_plan.TurnReply,
    *,
    legacy_inline: bool = False,
) -> None:
    if (
        runtime.session_id != str(reply.session_id or claim.session_id)
        or (not legacy_inline and runtime.trace_sha256 != reply.trace_sha256)
        or runtime.completed_at.replace(microsecond=0) != reply.completed_at
    ):
        raise ValueError("stage runtime differs from the recovered native plan")


def _legacy_inline_reply(
    body: dict[str, Json], claim: native_plan.TurnClaim, reply: native_plan.TurnReply
) -> bool:
    return (
        claim.worker is None
        and claim.frozen_file is None
        and body.get("native_reply_sha256")
        == identity_hash(reply.model_copy(update={"trace_sha256": None}))
    )


def _recheck_native_stage(
    state: Path,
    day: date,
    review: AuditEvent,
    packet: ResearchPacket,
    stage: AuditEvent,
) -> None:
    body = thaw(stage.payload)
    if "native_reply_sha256" not in body:
        raise ValueError("an unsealed live stage requires its native turn claim")
    claim, reply = _recover_stage_reply(state, day, review, packet)
    native_worker.require_unique_json(reply.answer.encode())
    plan = PortfolioPlan.model_validate_json(reply.answer)
    runtime = whole_market.PlanRuntime.model_validate_json(
        json.dumps(body["native_runtime"])
    )
    legacy_inline = _legacy_inline_reply(body, claim, reply)
    _check_runtime_reply(runtime, claim, reply, legacy_inline=legacy_inline)
    _check_runtime(runtime, plan, review, stage.timestamp)
    worker_binding = (
        (str(claim.worker.request_id), identity_hash(claim.worker))
        if claim.worker is not None
        else (None, None)
    )
    if (
        model_json(plan) != body.get("plan")
        or (
            not legacy_inline
            and body.get("native_reply_sha256") != identity_hash(reply)
        )
        or body.get("native_started_at") != reply.started_at.isoformat()
        or body.get("native_turn_id") != str(reply.turn_id)
        or worker_binding
        != (
            body.get("native_worker_request_id"),
            body.get("native_worker_config_sha256"),
        )
    ):
        raise ValueError("the stage no longer binds the exact verified native reply")


def _require_unsealed_date(
    packet: ResearchPacket, events: tuple[AuditEvent, ...], day: date
) -> None:
    if any(
        event.event_type == PROSPECTIVE_SEAL
        and session_for(packet, event.timestamp) == day
        for event in events
    ):
        raise ValueError("a plan is already sealed on this decision date")


def _leg_id(review: AuditEvent, symbol: str) -> str:
    return str(deterministic_memory_uuid7(f"whole:{review.event_hash}:{symbol}"))


def _review_output(
    review: AuditEvent, packet: ResearchPacket, *, live: bool
) -> dict[str, object]:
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
            + (
                ""
                if live
                else (
                    " For a numeric price exit, supply kind and a positive threshold "
                    'as canonical decimal text. Write "424" for a whole-dollar value '
                    'and "424.05" for a fractional value. Omit trailing fractional '
                    "zeros, dollar signs, commas, and exponents. A valid object is "
                    '{"kind":"price_below","threshold":"424"} with no text field. '
                    "Put the rationale in allocation_reasoning or a separate "
                    '{"kind":"narrative","text":"..."} condition with no threshold. '
                    "Exit conditions call for reassessment."
                )
            )
        ),
        "plan_schema": PortfolioPlan.model_json_schema(),
        **(
            {"runtime_schema": whole_market.PlanRuntime.model_json_schema()}
            if live
            else {}
        ),
    }


def _read_plan(stage: AuditEvent) -> PortfolioPlan:
    return PortfolioPlan.model_validate_json(json.dumps(thaw(stage.payload)["plan"]))


def _check_plan(
    plan: PortfolioPlan,
    review: AuditEvent,
    allowed_symbols: tuple[str, ...],
    *,
    live: bool,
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
        inference = (action.inference, action.model_identity)
        native = inference == ("native_supervised", MODELS["sol"])
        scripted = not live and inference == ("scripted", None)
        if (
            str(action.proposal_id) != _leg_id(review, symbol)
            or action.as_of != review.timestamp
            or action.execution != "simulation"
            or not (native or scripted)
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


def _check_runtime(
    runtime: whole_market.PlanRuntime,
    plan: PortfolioPlan,
    review: AuditEvent,
    at: datetime,
) -> None:
    if (
        runtime.receipt_hash != review.event_hash
        or runtime.plan_sha256 != identity_hash(plan)
        or not review.timestamp <= runtime.completed_at <= at
    ):
        raise ValueError(
            "native runtime does not bind this exact plan, review and completion time"
        )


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
    *,
    live_state: Path | None,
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
    day = _require_review_session(packet, now, review.timestamp)
    if WHOLE_LIVE in packet.limitations:
        _require_unsealed_date(packet, events, day)
    if live_state is not None:
        _recheck_native_stage(live_state, day, review, packet, stage)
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
    events = verified_events_cached(ledger)
    recorded = _decisions_after_intent(events, intent, plan, complete=False)
    for index, leg in enumerate(_ordered(plan)):
        action = leg.proposal.model_copy(update={"as_of": intent.timestamp})
        result = (
            thaw(recorded[index].payload)
            if index < len(recorded)
            else _object(
                manager.propose(
                    action, enforce_event_time=True, whole_intent_hash=intent.event_hash
                )
            )
        )
        if result["status"] != "accepted":
            events = verified_events_cached(ledger)
            aborted = _append(
                ledger,
                events,
                WHOLE_ABORT,
                clock(),
                _abort_payload(
                    review,
                    intent,
                    rejection=result,
                    rejected_decision_hash=events[-1].event_hash,
                ),
            )
            return {
                "status": "rejected",
                "abort_hash": aborted.event_hash,
                "action": result,
            }
    events = verified_events_cached(ledger)
    now = clock()
    day = _require_review_session(packet, now, review.timestamp)
    if WHOLE_LIVE in packet.limitations:
        _require_unsealed_date(packet, events, day)
    decisions = _decisions_after_intent(events, intent, plan, complete=True)
    if live_state is not None:
        _recheck_native_stage(live_state, day, review, packet, stage)
        now = clock()
        _require_review_session(packet, now, review.timestamp)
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
    if whole_market.is_live_open(events):
        stage_body = thaw(stage.payload)
        if "native_runtime" not in stage_body:
            raise LedgerIntegrityError(
                "live plan is missing the native runtime receipt"
            )
        runtime = whole_market.PlanRuntime.model_validate_json(
            json.dumps(stage_body["native_runtime"])
        )
        _check_runtime(runtime, plan, review, stage.timestamp)
    return plan


def _abort_payload(
    review: AuditEvent, intent: AuditEvent | None, **outcome: Json
) -> dict[str, Json]:
    return {
        "version": "1",
        "review_hash": review.event_hash,
        "intent_hash": intent.event_hash if intent else None,
        **outcome,
    }


def _abort_for_review(
    events: tuple[AuditEvent, ...], review: AuditEvent | None, intent: AuditEvent | None
) -> AuditEvent | None:
    abort = _linked(events, WHOLE_ABORT, "review_hash", review)
    if abort is None:
        # The initial whole-book candidate stored aborts under the pilot type.
        return _linked(events, PROSPECTIVE_EXPIRED, "review_hash", review)
    body = thaw(abort.payload)
    reason = body.get("reason")
    rejection = body.get("rejection")
    preceding = events[events.index(abort) - 1]
    if (
        body.get("version") != "1"
        or body.get("intent_hash") != (intent.event_hash if intent else None)
        or review is None
        or events.index(abort) <= events.index(intent or review)
        or not (
            (
                isinstance(reason, str)
                and bool(reason.strip())
                and rejection is None
                and "rejected_decision_hash" not in body
            )
            or (
                reason is None
                and intent is not None
                and isinstance(rejection, dict)
                and rejection.get("status") == "rejected"
                and body.get("rejected_decision_hash") == preceding.event_hash
                and preceding.event_type == DECISION
                and thaw(preceding.payload).get("status") == "rejected"
                and thaw(preceding.payload).get("reasons") == rejection.get("reasons")
            )
        )
    ):
        raise LedgerIntegrityError("invalid whole-portfolio abort record")
    return abort


def _open_intent(events: tuple[AuditEvent, ...]) -> AuditEvent | None:
    intent = _latest(events, PROSPECTIVE_INTENT)
    if intent is None or _linked(events, PROSPECTIVE_SEAL, "intent_hash", intent):
        return None
    _approved_plan(events, intent)
    review = events[events.index(intent) - 3]
    return None if _abort_for_review(events, review, intent) else intent


def require_uninterrupted(events: tuple[AuditEvent, ...]) -> None:
    """Reserve the in-flight ledger suffix for an exact plan resume or abort."""
    if _open_intent(events) is not None:
        raise ValueError("resume or abort the interrupted plan before other writes")


def require_plan_leg(
    events: tuple[AuditEvent, ...],
    proposal: InvestmentProposal,
    intent_hash: str | None,
) -> None:
    intent = _open_intent(events)
    if intent is None or intent_hash != intent.event_hash:
        raise ValueError(
            "whole-portfolio decisions require an approved plan and its intent"
        )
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
    max_age = timedelta(hours=_rules().max_evidence_age_hours)
    durable_labels = {
        "alpaca-corporate-action",
        "alpaca-trade-invalidation",
        "sec-companyfacts-dispute",
    }
    raw_evidence = context.get("evidence")
    if isinstance(raw_evidence, list):
        filtered_evidence: list[Json] = []
        omitted_stale_news = 0
        for item in raw_evidence:
            ev_row = _object(item)
            source_label = str(ev_row.get("source_label") or "")
            obs_raw = ev_row.get("observed_at")
            avail_raw = ev_row.get("available_at")
            if (
                ev_row.get("kind") == "news"
                and not source_label.startswith("sec-")
                and source_label not in durable_labels
                and isinstance(obs_raw, str)
                and isinstance(avail_raw, str)
            ):
                aged = citation_clock(
                    datetime.fromisoformat(obs_raw),
                    datetime.fromisoformat(avail_raw),
                )
                if now - aged > max_age:
                    omitted_stale_news += 1
                    continue
            filtered_evidence.append(item)
        context["evidence"] = filtered_evidence
        if omitted_stale_news:
            context["omitted_stale_news_count"] = omitted_stale_news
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

"""Run one bound T3 task against the original prospective simulation book."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid7

from drift.domain.common import UUID7, FrozenModel, NonBlankStr, SHA256Hash
from drift.domain.events import AuditEvent
from drift.errors import LedgerIntegrityError
from drift.historical import learning
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    FILL,
    MARK,
    PROSPECTIVE_REVIEW,
    PROSPECTIVE_SEAL,
    packet_through,
    replay,
    split_dates,
    thaw,
)
from drift.manager.service import (
    ManagerError,
    PortfolioManager,
    _invalidated_trade_ids,
    _pending_executions,
)
from drift.prospective import native_plan, native_worker, whole, whole_market
from drift.prospective.locking import pilot_lock
from drift.prospective.trade_identity import normalize_trade_id
from drift.prospective.window import NY, active_window, verify_current_window

type CommandPhase = Literal["morning", "close", "early-close", "readback"]
type Phase = CommandPhase | Literal["learning"]
DecisionClock = Callable[[], datetime]


class TaskBinding(FrozenModel):
    task_id: NonBlankStr
    prompt_sha256: SHA256Hash


class Deployment(FrozenModel):
    state: Path
    book_id: UUID7
    owner_thread_id: NonBlankStr
    project_id: NonBlankStr
    coordinator_provider: NonBlankStr
    tasks: dict[Phase, TaskBinding]
    learning_state: Path | None = None


def _timer_origin(
    database: Path, deployment: Deployment, phase: CommandPhase, now: datetime
) -> dict[str, str]:
    if len({binding.task_id for binding in deployment.tasks.values()}) != len(
        deployment.tasks
    ):
        raise ValueError("each authorized T3 phase requires a distinct timer")
    candidates: tuple[Phase, ...] = (
        (phase, "learning") if phase == "close" else (phase,)
    )
    bindings = {
        binding.task_id: binding
        for candidate in candidates
        if (binding := deployment.tasks.get(candidate)) is not None
    }
    if not bindings:
        raise ValueError("this simulation task has no authorized T3 binding")
    ids = tuple(bindings)
    try:
        with closing(
            sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            rows = db.execute(
                """
                SELECT s.task_id, r.run_id, r.requested_at, m.message_id,
                       json_extract(m.payload_json, '$.text'),
                       json_extract(m.payload_json, '$.scheduledTaskId')
                FROM scheduled_tasks s
                JOIN orchestration_v2_projection_threads t
                  ON t.thread_id = s.thread_id AND t.project_id = s.project_id
                 AND t.runtime_mode = 'approval-required'
                JOIN orchestration_v2_projection_runs r
                  ON r.thread_id = s.thread_id AND r.status = 'running'
                JOIN orchestration_v2_projection_run_attempts a
                  ON a.run_id = r.run_id AND a.thread_id = r.thread_id
                 AND a.attempt_id = json_extract(r.payload_json, '$.activeAttemptId')
                 AND json_extract(a.payload_json, '$.startedModes.runtimeMode')
                     = 'approval-required'
                 AND json_extract(a.payload_json, '$.startedModes.interactionMode')
                     = 'default'
                JOIN orchestration_v2_projection_messages m
                  ON m.thread_id = r.thread_id AND m.role = 'user'
                 AND m.message_id = json_extract(r.payload_json, '$.userMessageId')
                WHERE s.task_id IN (?, ?) AND s.thread_id = ? AND s.project_id = ?
                  AND s.thread_mode = 'fresh_session'
                  AND json_extract(r.payload_json, '$.providerInstanceId') = ?
                  AND s.enabled = 1
                  AND (s.last_run_status = 'running'
                       OR s.pending_outcome_message_id = m.message_id)
                  AND m.message_id LIKE 'scheduled-task-message:' || s.task_id
                    || ':%:scheduled'
                """,
                (
                    ids[0],
                    ids[1] if len(ids) == 2 else None,
                    deployment.owner_thread_id,
                    deployment.project_id,
                    deployment.coordinator_provider,
                ),
            ).fetchall()
    except sqlite3.Error as error:
        raise ValueError("native T3 scheduler evidence is unavailable") from error
    if len(rows) != 1:
        raise ValueError("exactly one authorized, supervised T3 timer run is required")
    task_id, run_id, requested, message_id, prompt, message_task_id = rows[0]
    binding = bindings.get(task_id)
    dispatch = datetime.fromisoformat(requested)
    if (
        not now - timedelta(minutes=15) <= dispatch <= now
        or binding is None
        or task_id != message_task_id
        or not isinstance(prompt, str)
        or hashlib.sha256(prompt.encode()).hexdigest() != binding.prompt_sha256
    ):
        raise ValueError("the T3 timer does not match the authorized dispatch")
    return {"task_id": task_id, "run_id": run_id, "message_id": message_id}


def _operation(
    state: Path, clock: DecisionClock, operation: str, **args: Any
) -> dict[str, object]:
    return whole.run(
        argparse.Namespace(state=state, operation=operation, **args), clock
    )


def _require_start_before_cutoff(at: datetime, day: date) -> None:
    local = at.astimezone(NY)
    if local.date() != day or local.time() >= whole.NATIVE_START_CUTOFF_NY:
        raise ValueError("less than 15 minutes remain before the decision cutoff")


def _morning(
    state: Path, clock: DecisionClock, day: date, origin: dict[str, str]
) -> dict[str, object]:
    inspected = _operation(state, clock, "inspect-stage")
    events = SQLiteLedger.open_existing(state / whole.BOOK).verified_events()
    current_seal = next(
        (
            event
            for event in reversed(events)
            if event.event_type == PROSPECTIVE_SEAL
            and event.timestamp.astimezone(NY).date() == day
        ),
        None,
    )
    if current_seal is not None:
        _operation(state, clock, "collect-live")
        settlement = _operation(state, clock, "settle")
        return {
            "status": "already_sealed",
            "seal_hash": current_seal.event_hash,
            "settlement": settlement["execution"],
        }
    claim = native_plan.load_claim(state, day)
    if claim is None:
        _require_start_before_cutoff(clock(), day)
        current_review = whole._latest(events, PROSPECTIVE_REVIEW)
        if (
            current_review is None
            or current_review.timestamp.astimezone(NY).date() != day
        ):
            _operation(state, clock, "collect-live")
            _operation(state, clock, "settle")
        review = _operation(state, clock, "context")
        with whole_market.live_scope(state):
            events = SQLiteLedger.open_existing(state / whole.BOOK).verified_events()
            packet, *_ = replay(events)
        frozen = whole._frozen_review(events[-1], packet)
        receipt = cast(dict[str, str], review["receipt"])
        request_id = uuid7()
        cwd = state / f"planner-{request_id}"
        cwd.mkdir(mode=0o700)
        config = native_worker.configuration(cwd, request_id, frozen)
        prompt = config.prompt(frozen)
        with native_worker.open_worker(config) as worker:
            session, usage = worker.start(config)
            claimed_at = clock()
            _require_start_before_cutoff(claimed_at, day)
            claimed = native_plan.claim_turn(
                state,
                day,
                receipt["review_hash"],
                session,
                prompt,
                claimed_at,
                worker=config,
                usage_before=usage,
                timer_message_id=origin["message_id"],
            )
            if claimed["status"] != "claimed":
                raise ValueError("a native planner request is already claimed")
            _require_start_before_cutoff(clock(), day)
            turn, usage_after = worker.plan(session, prompt)
            native_plan.record_worker_completion(state, day, session, turn, usage_after)
    elif claim.worker is None:
        raise ValueError("this date already has a supervised planner claim")
    elif inspected["abort"] is not None:
        raise ValueError("this date's planning attempt was aborted")

    if inspected["stage_hash"] is None or claim is None:
        staged = _operation(state, clock, "stage-worker")
        stage_hash = staged["stage_hash"]
    else:
        stage_hash = inspected["stage_hash"]
    inspected = _operation(state, clock, "inspect-stage")
    if inspected["approval"] is None:
        _operation(
            state,
            clock,
            "review-stage",
            stage_hash=stage_hash,
            actor="Drift simulation under standing authorization",
            decision="approve",
            rationale=(
                "Verified exact worker response. Apply the existing risk checks."
            ),
        )
    sealed = _operation(state, clock, "resume-stage", stage_hash=stage_hash)
    if sealed["status"] != "sealed":
        return sealed
    _operation(state, clock, "collect-live")
    settlement = _operation(state, clock, "settle")
    return {**sealed, "settlement": settlement["execution"]}


def _closing_nav(
    report: dict[str, Any], day: date, events: tuple[AuditEvent, ...]
) -> Decimal | None:
    if (
        report["valuation"] in {"marked", "cash_only"}
        and report["book_session"] == day.isoformat()
        and report["net_asset_value"] is not None
        and any(
            event.event_type == MARK
            and (event.deduplication_key or "").startswith(f"mark:{day}:")
            for event in events
        )
    ):
        return Decimal(report["net_asset_value"])
    return None


def _close_summary(day: date, nav: Decimal | None, reason: str) -> str:
    if nav is not None:
        return f"Closing NAV for {day} is ${nav:,.2f}."
    return f"Closing NAV for {day} is unavailable. {reason.rstrip('.')}."


def _weekly_learning(
    events: tuple[AuditEvent, ...], fills: list[AuditEvent], now: datetime
) -> dict[str, object]:
    """Find an entry worth replaying from the exact evidence the investor cited."""
    reviews = {
        event.event_hash: event
        for event in events
        if event.event_type == PROSPECTIVE_REVIEW
    }
    buys = {}
    for event in fills:
        body = thaw(event.payload)
        if body["fill"] is None:
            continue
        fill = whole._object(body["fill"])
        if fill["side"] == "buy":
            buys[str(body["proposal_id"])] = (event, fill)

    packet = packet_through(events, until=now)
    invalidated = _invalidated_trade_ids(packet, now)
    splits = split_dates(packet, now)
    observations = {item.evidence_id: item.observed_at for item in packet.evidence}
    reviewed = 0
    candidates: list[tuple[Decimal, dict[str, str]]] = []
    for seal, plan in whole._sealed_plans(events, now):
        for leg in plan.actions:
            match = buys.get(str(leg.proposal.proposal_id))
            if match is None:
                continue
            event, fill = match
            review = reviews[plan.receipt_hash]
            context = whole._object(thaw(review.payload)["context"])
            evidence = cast(list[dict[str, Any]], context["evidence"])
            reference = max(
                (
                    row
                    for row in evidence
                    if row["evidence_id"] in leg.proposal.evidence_ids
                    and row["symbol"] == leg.proposal.symbol
                    and row.get("price") is not None
                ),
                key=lambda row: (row["observed_at"], row["available_at"]),
                default=None,
            )
            if reference is None:
                continue
            reference_at = datetime.fromisoformat(reference["observed_at"])
            fill_at = observations.get(str(fill["price_evidence_id"]))
            if (
                normalize_trade_id(reference["evidence_id"]) in invalidated
                or fill_at is None
                or any(
                    reference_at.astimezone(NY).date()
                    < split
                    <= fill_at.astimezone(NY).date()
                    for split in splits.get(leg.proposal.symbol, ())
                )
            ):
                continue
            reviewed += 1
            price = Decimal(str(reference["price"]))
            execution = Decimal(str(fill["fill_price"]))
            added = (execution - price) * int(str(fill["quantity"]))
            if execution >= price * Decimal("1.05") and added >= Decimal("25"):
                candidates.append(
                    (
                        added,
                        {
                            "symbol": leg.proposal.symbol,
                            "seal_hash": seal.event_hash,
                            "fill_hash": event.event_hash,
                            "price_evidence_id": reference["evidence_id"],
                            "reference_price": str(price),
                            "simulated_fill_price": str(execution),
                            "difference_usd": str(added),
                        },
                    )
                )

    result: dict[str, object] = {
        "buy_fills": len(buys),
        "entries_with_cited_prices": reviewed,
        "material_repricing_candidates": len(candidates),
        "status": "insufficient_evidence" if not reviewed else "no_candidate",
    }
    if candidates:
        result.update(
            status="held_out_replay_candidate",
            largest_entry=max(candidates, key=lambda entry: entry[0])[1],
            hypothesis=(
                "Test whether a post-release price reference and an explicit "
                "resizing condition improve entry reasoning at comparable exposure."
            ),
        )
    return result


def _learn_after_close(
    deployment: Deployment, state: Path, now: datetime
) -> dict[str, object]:
    day = now.astimezone(NY).date()
    if day.weekday() != 4:
        raise ValueError("the periodic learning task is restricted to Friday")
    if deployment.learning_state is None:
        raise ValueError("the periodic learning state is not configured")
    research = deployment.learning_state.resolve()
    if research.is_relative_to(state) or state.is_relative_to(research):
        raise ValueError("the periodic learning state overlaps the production book")
    with whole_market.live_scope(state):
        retained_window = active_window()
        if retained_window is None:
            raise ValueError("the retained NYSE calendar is unavailable")
        calendar = retained_window.calendar
        if not calendar.is_session(day):
            return {"status": "exchange_closed", "session": day.isoformat()}
        if now < calendar.close(day) + timedelta(minutes=60):
            raise ValueError("learning starts after the Friday reporting window")
        ledger = SQLiteLedger.open_existing(state / whole.BOOK)
        events = ledger.verified_events()
        if events[0].entity_id != deployment.book_id or not whole_market.is_live_open(
            events
        ):
            raise ValueError("learning requires the authorized simulation book")
        report = whole._object(
            PortfolioManager(ledger)._report_from_events(events, now)
        )
        pending, _ = _pending_executions(events, now)
        if (
            _closing_nav(report, day, events) is None
            or pending
            or ledger.verified_events()[-1] != events[-1]
        ):
            return {"status": "awaiting_complete_close", "session": day.isoformat()}
    monday = day - timedelta(days=4)
    fills = [
        event
        for event in events
        if event.event_type == FILL
        and monday <= event.timestamp.astimezone(NY).date() <= day
    ]
    diagnostic = _weekly_learning(events, fills, now)
    result = learning.run(deployment.learning_state, diagnostic)
    return {"session": day.isoformat(), "diagnostic": diagnostic, **result}


def _close(
    state: Path, clock: DecisionClock, day: date, decision_dates: tuple[date, ...]
) -> dict[str, object]:
    collection = _operation(state, clock, "collect-live")
    settlement = _operation(state, clock, "settle")
    mark = _operation(state, clock, "mark")
    status = _operation(state, clock, "status")
    report = cast(dict[str, Any], status["report"])
    events = SQLiteLedger.open_existing(state / whole.BOOK).verified_events()
    seals = {
        event.timestamp.astimezone(NY).date(): event.event_hash
        for event in events
        if event.event_type == PROSPECTIVE_SEAL
    }
    as_of = clock()
    pending, _ = _pending_executions(events, as_of)
    sealed_actions = whole.sealed_actions(events, as_of) if pending else {}
    unresolved = [
        str(leg.proposal_id)
        for leg in pending
        if str(leg.proposal_id) in sealed_actions
    ]
    monday = day - timedelta(days=day.weekday())
    week = [d for d in decision_dates if monday <= d <= day]
    fills = [
        event
        for event in events
        if event.event_type == FILL
        and monday <= event.timestamp.astimezone(NY).date() <= day
    ]
    nav = None
    reason = "A verified mark for this session is unavailable"
    if mark["status"] in {"marked", "duplicate"}:
        nav = _closing_nav(report, day, events)
    else:
        reasons = cast(list[str], mark["reasons"])
        if reasons:
            reason = reasons[0]
    weekly = {}
    if day.weekday() == 4:
        weekly = {
            "weekly": {
                "eligible_sessions": len(week),
                "sealed_sessions": sum(d in seals for d in week),
                "missed_dates": [d.isoformat() for d in week if d not in seals],
                "simulation_fill_events": sum(
                    thaw(event.payload)["fill"] is not None for event in fills
                ),
            },
            "learning_review": (
                _weekly_learning(events, fills, as_of)
                if nav is not None and not unresolved
                else {"status": "awaiting_complete_close"}
            ),
        }
    return {
        "status": "reported" if nav is not None else "escalate_closing_valuation",
        "owner_summary": _close_summary(day, nav, reason),
        "session": day.isoformat(),
        "seal_hash": seals.get(day),
        "missed_decision": day in decision_dates and day not in seals,
        "inputs": collection["market"],
        "settlement": settlement["execution"],
        "unresolved_legs": unresolved,
        "mark": mark["status"],
        "mark_reasons": mark.get("reasons"),
        "report": report,
        "ledger_head": events[-1].event_hash,
        **weekly,
    }


def run(
    deployment: Deployment, phase: CommandPhase, database: Path, clock: DecisionClock
) -> dict[str, object]:
    if phase not in {"morning", "close", "early-close", "readback"}:
        raise ValueError("learning requires the authorized close command")
    now = clock()
    origin = _timer_origin(database, deployment, phase, now)
    state = deployment.state.resolve(strict=True)
    if state != deployment.state or not whole_market.configured(state):
        raise ValueError("the scheduled simulation book moved or is unavailable")
    learning_binding = deployment.tasks.get("learning")
    if (
        phase == "close"
        and learning_binding is not None
        and origin["task_id"] == learning_binding.task_id
    ):
        return {"origin": origin, **_learn_after_close(deployment, state, now)}
    with pilot_lock(state), whole_market.live_scope(state):
        events = SQLiteLedger.open_existing(state / whole.BOOK).verified_events()
        if events[0].entity_id != deployment.book_id or not whole_market.is_live_open(
            events
        ):
            raise ValueError(
                "the scheduled task does not name the authorized simulation book"
            )
        packet, *_ = replay(events)
        if phase == "readback":
            report = cast(dict[str, Any], _operation(state, clock, "status")["report"])
            day = date.fromisoformat(report["book_session"])
            nav = _closing_nav(report, day, events)
            return {
                "status": "readback"
                if nav is not None
                else "escalate_closing_valuation",
                "owner_summary": _close_summary(
                    day, nav, "A verified mark for this session is unavailable"
                ),
                "report": report,
                "ledger_head": events[-1].event_hash,
                "origin": origin,
            }
        day = now.astimezone(NY).date()
        calendar, _, _ = verify_current_window(state / whole_market.CALENDAR)
        if not calendar.is_session(day):
            return {
                "status": "exchange_closed",
                "session": day.isoformat(),
                "origin": origin,
            }
        scheduled_close = calendar.close(day)
        if phase == "early-close" and day not in calendar.early_closes:
            raise ValueError("the NYSE calendar no longer identifies an early close")
        if phase == "close" and day in calendar.early_closes:
            return {
                "status": "other_close_schedule",
                "session": day.isoformat(),
                "origin": origin,
            }
        retained = next(
            (session for session in packet.sessions if session.local_date == day), None
        )
        if retained is None or retained.closed_at != scheduled_close:
            raise ValueError(
                "the verified NYSE session is absent from or differs from the book"
            )
        if phase == "morning":
            if day in packet.settlement_only_dates:
                _operation(state, clock, "collect-live")
                settlement = _operation(state, clock, "settle")
                result: dict[str, object] = {
                    "status": "settlement_only",
                    "settlement": settlement["execution"],
                }
            else:
                earliest = datetime.combine(day, time(10, 10), tzinfo=NY)
                if now < earliest:
                    raise ValueError(
                        "the morning task arrived before its authorized window"
                    )
                result = _morning(state, clock, day, origin)
        else:
            if now < scheduled_close + timedelta(minutes=45):
                raise ValueError("the close task arrived before the reporting window")
            decision_dates = tuple(
                session.local_date
                for session in packet.sessions
                if session.local_date not in packet.settlement_only_dates
            )
            result = _close(state, clock, day, decision_dates)
        return {"session": day.isoformat(), "origin": origin, **result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("morning", "close", "early-close", "readback")
    )
    phase = parser.parse_args(argv).phase
    local = Path.home() / ".local/share/drift"
    try:
        deployment = Deployment.model_validate_json(
            (local / "scheduled.json").read_bytes()
        )
        result = run(
            deployment,
            phase,
            Path.home() / ".t3/userdata/statev2.sqlite",
            lambda: datetime.now(UTC),
        )
    except (OSError, ValueError, ManagerError, LedgerIntegrityError) as error:
        print(f"Drift simulation escalation: {error}", file=sys.stderr)
        return 2
    if "owner_summary" in result:
        print(result["owner_summary"])
    print(json.dumps(result, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

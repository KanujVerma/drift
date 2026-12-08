"""Source-bound inputs for the separate supervised whole-portfolio simulation."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, TypeAdapter, field_validator

from drift.domain.common import FrozenModel, NonBlankStr, SHA256Hash, UTCDateTime
from drift.domain.events import AuditEvent
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    FILL,
    MARK,
    WHOLE_EXTENSION_TAIL,
    WHOLE_MARKET,
    WHOLE_RESEARCH,
    WHOLE_SESSION_TARGET,
    WHOLE_TRADE_REFRESH_STARTED,
    WHOLE_WINDOW_EXTENSION,
    Json,
    WholeQualifiedSession,
    WholeWindowExtension,
    append_manager_event,
    extend_packet,
    identity_hash,
    model_json,
    packet_through,
    replay,
    session_for,
    thaw,
)
from drift.manager.models import (
    WHOLE_LIVE,
    WHOLE_PORTFOLIO_LEDGER,
    BenchmarkPoint,
    EvidenceItem,
    ResearchPacket,
    SimulationMandate,
    SimulationSession,
)
from drift.manager.service import (
    PortfolioManager,
    _invalidated_execution_proposals,
    _next_trade_observation,
    _pending_executions,
    _settlements,
    _unadjusted_split_holdings,
    _whole_fill_deadline,
    _whole_trade_watermark,
)
from drift.prospective.collect import (
    Collection,
    WholeTradeRequest,
    benchmark_point,
    build_packet,
    collect_live,
    fact_disputes,
    new_items,
)
from drift.prospective.config import TRADING_SYMBOLS
from drift.prospective.window import (
    NY,
    NYSECalendar,
    ProspectiveWindow,
    _immutable_write,
    active_window,
    configure_window,
    load_window,
    parse_nyse_calendar,
    verify_current_window,
    window_scope,
)

CALENDAR = "whole-live-calendar"
CAPTURE = "whole-opening-v1.json"
_OpeningFeed = Literal["sip", "iex"]
_live_write: ContextVar[Path | None] = ContextVar("whole_live_state", default=None)


class MarketReceipt(FrozenModel):
    collected_at: UTCDateTime
    corporate_actions_received_at: UTCDateTime | None
    corporate_actions_status: Literal["complete", "unavailable"]
    gaps: tuple[str, ...]
    sources: tuple[str, ...]
    price_symbols: tuple[str, ...]


class OpeningCapture(FrozenModel):
    packet: ResearchPacket
    market: MarketReceipt


class NativeRuntime(FrozenModel):
    engine: Literal["codex"]
    model: Literal["gpt-6.2-sol"]
    reasoning_effort: Literal["xhigh"]
    session_id: NonBlankStr = Field(max_length=200)
    completed_at: UTCDateTime
    trace_sha256: SHA256Hash


class PlanRuntime(NativeRuntime):
    receipt_hash: SHA256Hash
    plan_sha256: SHA256Hash


class SubscriptionAttestation(FrozenModel):
    session: date
    seal_hash: SHA256Hash
    native_session_id: NonBlankStr
    native_trace_sha256: SHA256Hash
    verified_by: NonBlankStr = Field(max_length=200)
    included_chatgpt_only: bool
    additional_charge: bool


class ResearchItem(FrozenModel):
    symbol: NonBlankStr
    kind: Literal["fundamental", "news"]
    canonical_url: NonBlankStr = Field(max_length=1000)
    observed_at: UTCDateTime
    received_at: UTCDateTime
    summary: NonBlankStr = Field(max_length=1500)
    limitations: tuple[NonBlankStr, ...] = Field(min_length=1, max_length=8)

    @field_validator("canonical_url")
    @classmethod
    def public_https_url(cls, value: str) -> str:
        url = urlsplit(value)
        host = url.hostname or ""
        if (
            not value.startswith("https://")
            or url.netloc != host
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", host)
            or not url.path.startswith("/")
            or any(char.isspace() or char == "\\" for char in value)
            or "#" in value
        ):
            raise ValueError("research source requires a canonical public HTTPS URL")
        return value


class ResearchReceipt(FrozenModel):
    runtime: NativeRuntime
    vetted_by: NonBlankStr = Field(max_length=200)
    rationale: NonBlankStr = Field(max_length=1000)
    items: tuple[ResearchItem, ...] = Field(min_length=1, max_length=40)


def is_live_open(events: tuple[AuditEvent, ...]) -> bool:
    packet = thaw(events[0].payload).get("packet")
    limitations = packet.get("limitations") if isinstance(packet, dict) else None
    return isinstance(limitations, list) and WHOLE_LIVE in limitations


def live_write_allowed(state: Path) -> bool:
    return _live_write.get() == state.resolve()


def _clock() -> datetime:
    return datetime.now(UTC)


def configured(state: Path) -> bool:
    return (state / CALENDAR / "window.json").is_file()


@contextmanager
def live_scope(state: Path) -> Iterator[None]:
    original = load_window(state / CALENDAR)
    if original is None:
        raise ValueError("configure a source-checked whole live window first")
    effective = original
    path = state / WHOLE_PORTFOLIO_LEDGER
    if path.is_file():
        events = SQLiteLedger.open_existing(path).verified_events()
        effective = _effective_window(state, original, events)
    with window_scope(state / CALENDAR, effective=effective):
        token = _live_write.set(state.resolve())
        try:
            yield
        finally:
            _live_write.reset(token)


def _extension_event(event: AuditEvent) -> WholeWindowExtension:
    return WholeWindowExtension.model_validate_json(json.dumps(thaw(event.payload)))


def _subscription_receipt(
    directory: Path,
    row: WholeQualifiedSession,
    events: dict[str, AuditEvent],
) -> tuple[str, bytes]:
    name = f"subscription-{row.subscription_receipt_sha256}.json"
    try:
        body = (directory / name).read_bytes()
    except FileNotFoundError as error:
        raise ValueError(f"{row.session}: subscription receipt is missing") from error
    if hashlib.sha256(body).hexdigest() != row.subscription_receipt_sha256:
        raise ValueError(f"{row.session}: subscription receipt hash mismatch")
    receipt = SubscriptionAttestation.model_validate_json(body)
    if not receipt.included_chatgpt_only or receipt.additional_charge:
        raise ValueError(
            f"{row.session}: subscription receipt does not attest included-only usage"
        )
    seal = events.get(row.seal_hash)
    intent = events.get(str(thaw(seal.payload).get("intent_hash"))) if seal else None
    approval = (
        events.get(str(thaw(intent.payload).get("approval_hash"))) if intent else None
    )
    stage = (
        events.get(str(thaw(approval.payload).get("stage_hash"))) if approval else None
    )
    native = thaw(stage.payload).get("native_runtime") if stage else None
    if (
        not isinstance(native, dict)
        or receipt.session != row.session
        or receipt.seal_hash != row.seal_hash
        or receipt.native_session_id != native.get("session_id")
        or receipt.native_trace_sha256 != native.get("trace_sha256")
    ):
        raise ValueError(
            f"{row.session}: subscription receipt does not match the sealed native plan"
        )
    return name, body


def _future_sessions(
    calendar: NYSECalendar, *, after: date, since: datetime, count: int
) -> tuple[SimulationSession, ...]:
    day = max(after + timedelta(days=1), since.astimezone(NY).date())
    sessions: list[SimulationSession] = []
    while len(sessions) < count:
        if calendar.is_session(day) and calendar.open(day) > since:
            sessions.append(
                SimulationSession(
                    local_date=day,
                    opened_at=calendar.open(day),
                    closed_at=calendar.close(day),
                )
            )
        day += timedelta(days=1)
    return tuple(sessions)


def _effective_window(
    state: Path, original: ProspectiveWindow, events: tuple[AuditEvent, ...]
) -> ProspectiveWindow:
    effective = original
    events_by_hash = {event.event_hash: event for event in events}
    for event in events:
        if event.event_type != WHOLE_WINDOW_EXTENSION:
            continue
        extension = _extension_event(event)
        directory = state / CALENDAR
        for row in extension.qualified_sessions:
            _subscription_receipt(directory, row, events_by_hash)
        source = (
            directory / f"nyse-calendar-{extension.source_sha256}.html"
        ).read_bytes()
        if (
            hashlib.sha256(source).hexdigest() != extension.source_sha256
            or hashlib.sha256((directory / "window.json").read_bytes()).hexdigest()
            != extension.original_window_file_sha256
            or hashlib.sha256((state / CAPTURE).read_bytes()).hexdigest()
            != extension.opening_capture_file_sha256
        ):
            raise ValueError("whole calendar extension source or opening files changed")
        calendar = parse_nyse_calendar(source, require_core_hours=True)
        if extension.sessions != _future_sessions(
            calendar,
            after=effective.all_dates[-1],
            since=event.timestamp,
            count=len(extension.sessions),
        ):
            raise ValueError(
                "whole calendar extension sessions do not match NYSE evidence"
            )
        tail = effective.all_dates[-1]
        prior = effective.calendar
        calendar = NYSECalendar(
            years=tuple(sorted(set(prior.years) | set(calendar.years))),
            holidays=tuple(day for day in prior.holidays if day <= tail)
            + tuple(day for day in calendar.holidays if day > tail),
            early_closes=tuple(day for day in prior.early_closes if day <= tail)
            + tuple(day for day in calendar.early_closes if day > tail),
        )
        dates = tuple(session.local_date for session in extension.sessions)
        effective = replace(
            effective,
            calendar=calendar,
            added_decision_dates=effective.added_decision_dates
            + dates[:-WHOLE_EXTENSION_TAIL],
            added_settlement_dates=effective.added_settlement_dates
            + dates[-WHOLE_EXTENSION_TAIL:],
        )
    return effective


def configure(state: Path, start: date | None) -> dict[str, object]:
    if (state / WHOLE_PORTFOLIO_LEDGER).exists():
        raise ValueError("use a fresh state directory to configure a live window")
    window = configure_window(state / CALENDAR, requested_start=start)
    return {
        "status": "configured",
        "window_binding": window.binding,
        "open_at": window.calendar.open(window.dates[0]).isoformat(),
        "decision_dates": [day.isoformat() for day in window.observation_dates],
        "settlement_dates": [day.isoformat() for day in window.settlement_dates],
    }


def _feed(packet: ResearchPacket) -> _OpeningFeed:
    feeds: tuple[_OpeningFeed, ...] = ("sip", "iex")
    found = [
        feed
        for feed in feeds
        if any(
            item.source_label == f"alpaca-bars-v2-{feed}-raw"
            and item.price_role == "close"
            for item in packet.evidence
        )
    ]
    if len(found) != 1:
        raise ValueError("opening requires one verified Alpaca raw close feed")
    return found[0]


def _market_receipt(
    collection: Collection, *, expected_feed: _OpeningFeed | None = None
) -> MarketReceipt:
    symbols = {bar.symbol for bar in collection.bars}
    feed_available = expected_feed is None or (
        f"alpaca-bars-v2-{expected_feed}-raw" in collection.sources
        and set(TRADING_SYMBOLS) <= symbols
    )
    coverage = collection.corporate_actions_received_at
    complete = (
        feed_available
        and collection.corporate_actions_complete
        and coverage is not None
        and coverage <= collection.collected_at
    )
    return MarketReceipt(
        collected_at=collection.collected_at,
        corporate_actions_received_at=coverage if complete else None,
        corporate_actions_status="complete" if complete else "unavailable",
        gaps=collection.gaps
        + (() if feed_available else ("pinned price feed coverage unavailable",)),
        sources=collection.sources,
        price_symbols=tuple(sorted(symbols)),
    )


def _opening_packet(state: Path, capture: OpeningCapture) -> ResearchPacket:
    packet = capture.packet
    window = load_window(state / CALENDAR)
    assert window is not None
    start = window.calendar.open(window.dates[0])
    previous = window.dates[0] - timedelta(days=1)
    while not window.calendar.is_session(previous):
        previous -= timedelta(days=1)
    prior_close = window.calendar.close(previous)
    coverage = capture.market.corporate_actions_received_at
    feed = _feed(packet)
    expected_prices = {
        item.symbol
        for item in packet.evidence
        if item.source_label == f"alpaca-bars-v2-{feed}-raw"
        and item.price_role == "close"
        and item.evidence_id
        == f"{item.source_label}:{item.symbol}:close:{previous.isoformat()}"
        and item.observed_at == prior_close
        and item.available_at <= capture.market.collected_at
    }
    if not (
        f"prospective-window-sha256:{window.binding}" in packet.limitations
        and tuple((s.local_date, s.opened_at, s.closed_at) for s in packet.sessions)
        == tuple(
            (day, window.calendar.open(day), window.calendar.close(day))
            for day in window.dates
        )
        and packet.settlement_only_dates == window.settlement_dates
        and set(TRADING_SYMBOLS) <= expected_prices
        and coverage is not None
        and capture.market.corporate_actions_status == "complete"
        and prior_close <= coverage <= capture.market.collected_at < start
        and any(
            point.session_date == previous
            and prior_close <= point.available_at <= capture.market.collected_at
            for point in packet.benchmark
        )
        and all(
            item.available_at <= capture.market.collected_at
            and item.price_role != "trade"
            for item in packet.evidence
        )
    ):
        raise ValueError(
            "opening needs a pre-open receipt with the prior NYSE session's complete "
            "pinned-feed closes, benchmark and corporate-action coverage"
        )
    return packet


def prepare(state: Path) -> dict[str, object]:
    existing = state / CAPTURE
    if existing.is_file():
        capture = OpeningCapture.model_validate_json(existing.read_bytes())
        _opening_packet(state, capture)
        return {"status": "already_prepared", "market": model_json(capture.market)}
    verify_current_window(state / CALENDAR)
    window = active_window()
    assert window is not None
    if _clock() >= window.calendar.open(window.dates[0]):
        raise ValueError("pre-open capture window has expired; configure a fresh state")
    collection = collect_live(session_bound_benchmark=True)
    draft = build_packet(collection, readiness=False)
    point = benchmark_point(collection)
    packet = draft.model_copy(
        update={
            "sessions": tuple(
                SimulationSession(
                    local_date=day,
                    opened_at=window.calendar.open(day),
                    closed_at=window.calendar.close(day),
                )
                for day in window.dates
            ),
            "evidence": tuple(
                item
                for item in draft.evidence
                if item.price_role != "close"
                or point is not None
                and item.observed_at.date() == point.session_date
            ),
            "benchmark": (point,) if point else (),
        }
    )
    capture = OpeningCapture(packet=packet, market=_market_receipt(collection))
    try:
        _opening_packet(state, capture)
    except ValueError as error:
        raise ValueError(f"{error}. Collection gaps: {collection.gaps}") from error
    if _clock() >= window.calendar.open(window.dates[0]):
        raise ValueError(
            "capture finished after the first NYSE open; configure a fresh state"
        )
    _immutable_write(existing, capture.model_dump_json().encode())
    return {"status": "prepared", "market": model_json(capture.market)}


def open_live(state: Path, rules: SimulationMandate) -> dict[str, object]:
    capture = OpeningCapture.model_validate_json((state / CAPTURE).read_bytes())
    packet = _opening_packet(state, capture)
    packet = packet.model_copy(
        update={
            "limitations": (
                *packet.limitations,
                WHOLE_LIVE,
                f"whole-opening-sha256:{identity_hash(capture)}",
            ),
        }
    )
    path = state / WHOLE_PORTFOLIO_LEDGER
    if path.is_file():
        manager = PortfolioManager.recover(path)
        events = SQLiteLedger.open_existing(path).verified_events()
        if thaw(events[0].payload).get("packet_hash") != identity_hash(packet):
            raise ValueError("the saved opening capture does not match the live book")
        return {
            "status": "already_open",
            "opened_at": events[0].timestamp.isoformat(),
            "report": manager.report(_clock()),
        }
    verify_current_window(state / CALENDAR)
    now = _clock()
    PortfolioManager.open(path, packet, rules, recorded_at=now)
    return {
        "status": "opened",
        "opened_at": now.isoformat(),
        "market": model_json(capture.market),
    }


def require_live_book(state: Path, packet: ResearchPacket) -> bool:
    if not configured(state):
        if WHOLE_LIVE in packet.limitations:
            raise ValueError("the live book is missing its verified NYSE window")
        return False
    capture = OpeningCapture.model_validate_json((state / CAPTURE).read_bytes())
    _opening_packet(state, capture)
    if (
        WHOLE_LIVE not in packet.limitations
        or f"whole-opening-sha256:{identity_hash(capture)}" not in packet.limitations
    ):
        raise ValueError("live directory does not match the book's opening receipt")
    return True


def _split_affected_at_mark(
    packet: ResearchPacket,
    events: tuple[AuditEvent, ...],
    now: datetime,
    session: date,
    mark: AuditEvent,
) -> set[str]:
    marked_prefix = events[: events.index(mark) + 1]
    *_, marked_kernel = replay(marked_prefix)
    return _unadjusted_split_holdings(
        packet, marked_prefix, marked_kernel, now, effective_through=session
    )


def _qualified_sessions(
    packet: ResearchPacket,
    events: tuple[AuditEvent, ...],
    now: datetime,
    attestations: tuple[WholeQualifiedSession, ...],
) -> tuple[WholeQualifiedSession, ...]:
    from drift.prospective.whole import _sealed_plans

    by_hash = {event.event_hash: event for event in events}
    seals = {seal.event_hash: plan for seal, plan in _sealed_plans(events, now)}
    settlements = _settlements(events, now)
    invalidated = _invalidated_execution_proposals(packet, events, now)
    if invalidated:
        raise ValueError("reconcile invalidated execution evidence before extending")
    observed_dates: set[date] = set()
    baseline_series = {
        point.series_kind
        for point in packet.benchmark
        if point.available_at <= packet.sessions[0].opened_at
        and point.series_kind != "unspecified"
        and (
            point.session_date is None
            or point.session_date < packet.sessions[0].local_date
        )
    }
    closes = {session.local_date: session.closed_at for session in packet.sessions}
    marks: dict[str, AuditEvent] = {}
    for event in events:
        if event.event_type not in (FILL, MARK) or event.timestamp > now:
            continue
        payload = thaw(event.payload)
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, dict):
            continue
        session = str(snapshot["session"])
        if event.event_type == FILL and payload.get("status") == "filled":
            marks.pop(session, None)
        elif event.event_type == MARK and snapshot.get("marked") is True:
            marks[session] = event
    for row in attestations:
        plan = seals.get(row.seal_hash)
        mark = marks.get(row.session.isoformat())
        if (
            row.session in observed_dates
            or row.session in packet.settlement_only_dates
            or plan is None
            or session_for(packet, by_hash[row.seal_hash].timestamp) != row.session
            or session_for(packet, by_hash[plan.receipt_hash].timestamp) != row.session
            or mark is None
            or mark.event_hash != row.mark_hash
            or mark.timestamp < closes[row.session]
        ):
            raise ValueError(
                f"{row.session}: qualified date lacks an eligible seal and mark"
            )
        observed_dates.add(row.session)
        if not any(
            point.session_date == row.session
            and point.series_kind in baseline_series
            and closes[row.session] <= point.available_at <= now
            for point in packet.benchmark
        ):
            raise ValueError(
                f"{row.session}: no same-date closing valuation and benchmark"
            )
        affected = _split_affected_at_mark(packet, events, now, row.session, mark)
        if affected:
            raise ValueError(
                f"{row.session}: unadjusted split affects {', '.join(sorted(affected))}"
            )
        if any(
            leg.proposal.action != "hold"
            and settlements.get(str(leg.proposal.proposal_id), {}).get("status")
            not in {"filled", "rejected"}
            for leg in plan.actions
        ):
            raise ValueError(f"{row.session}: plan still has an unresolved leg")
    return tuple(sorted(attestations, key=lambda row: row.session))


def extend_live(
    state: Path,
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    *,
    actor: str,
    expected_parent: str,
    qualification_path: Path,
) -> dict[str, object]:
    from drift.prospective.whole import (
        _append,
        require_uninterrupted,
        sealed_actions,
    )

    if not live_write_allowed(state) or not actor.strip():
        raise ValueError("extension requires the live book and a named approval actor")
    window = active_window()
    assert window is not None
    parent = next(
        (
            event
            for event in reversed(events)
            if event.event_type == WHOLE_WINDOW_EXTENSION
        ),
        None,
    )
    active_parent = parent.event_hash if parent else window.binding
    existing = _extension_event(parent) if parent else None
    attestations = TypeAdapter(tuple[WholeQualifiedSession, ...]).validate_json(
        qualification_path.read_bytes()
    )
    if expected_parent != active_parent:
        if parent is not None and existing is not None:
            if (
                expected_parent == (existing.previous_extension_hash or window.binding)
                and actor.strip() == existing.approval_actor
                and tuple(sorted(attestations, key=lambda row: row.session))
                == existing.qualified_sessions
            ):
                return {
                    "status": "already_extended",
                    "extension_hash": parent.event_hash,
                }
        raise ValueError("extension parent no longer matches the live book")
    packet = packet_through(events)
    now = _clock()
    if now <= packet.sessions[-1].closed_at:
        raise ValueError("reconcile the existing settlement tail before extending")
    require_uninterrupted(events)
    pending, _ = _pending_executions(events, now)
    authorized = sealed_actions(events, now)
    if any(leg.proposal_id in authorized for leg in pending):
        raise ValueError("settle outstanding approved legs before extending")
    by_hash = {event.event_hash: event for event in events}
    prior = set(existing.qualified_sessions) if existing is not None else set()
    omitted = tuple(sorted(prior.difference(attestations), key=lambda row: row.session))
    for row in omitted:
        mark = by_hash.get(row.mark_hash)
        if mark is None or not _split_affected_at_mark(
            packet, events, now, row.session, mark
        ):
            raise ValueError(
                "extension must retain the original certified session evidence"
            )
    counted = _qualified_sessions(packet, events, now, attestations)
    subscription_receipts = [
        _subscription_receipt(qualification_path.parent, row, by_hash)
        for row in counted
    ]
    remaining = WHOLE_SESSION_TARGET - len(counted)
    if remaining <= 0:
        raise ValueError("there is no remaining prospective session shortfall")
    calendar, digest, received = verify_current_window(state / CALENDAR)
    activation = _clock()
    if not packet.sessions[-1].closed_at < received <= activation:
        raise ValueError("extension requires fresh NYSE evidence after the tail")
    sessions = _future_sessions(
        calendar,
        after=packet.sessions[-1].local_date,
        since=activation,
        count=remaining + WHOLE_EXTENSION_TAIL,
    )
    extension = WholeWindowExtension(
        approval_actor=actor,
        original_window_hash=window.binding,
        original_window_file_sha256=hashlib.sha256(
            (state / CALENDAR / "window.json").read_bytes()
        ).hexdigest(),
        opening_capture_file_sha256=hashlib.sha256(
            (state / CAPTURE).read_bytes()
        ).hexdigest(),
        previous_extension_hash=parent.event_hash if parent else None,
        source_sha256=digest,
        source_received_at=received,
        qualified_sessions=counted,
        sessions=sessions,
        split_invalidated_sessions=omitted,
    )
    payload = model_json(extension)
    assert isinstance(payload, dict)
    for name, body in subscription_receipts:
        _immutable_write(state / CALENDAR / name, body)
    event = _append(ledger, events, WHOLE_WINDOW_EXTENSION, activation, payload)
    return {
        "status": "extended",
        "extension_hash": event.event_hash,
        "qualified_count": len(counted),
        "decision_dates": [session.local_date for session in sessions[:remaining]],
        "settlement_dates": [session.local_date for session in sessions[remaining:]],
    }


def _append_inputs(
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    kind: str,
    when: datetime,
    evidence: tuple[EvidenceItem, ...],
    benchmark: tuple[BenchmarkPoint, ...],
    **metadata: Json,
) -> AuditEvent:
    previous = events[-1]
    if (
        when <= previous.timestamp
        or any(not previous.timestamp < item.available_at <= when for item in evidence)
        or any(
            not previous.timestamp < point.available_at <= when for point in benchmark
        )
    ):
        raise ValueError("source receipt must follow the latest ledger event")
    extend_packet(packet_through(events), evidence, benchmark)
    return append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type=kind,
        dedup_key=f"whole:{kind}:{previous.event_hash}",
        timestamp=when,
        expected_previous_hash=previous.event_hash,
        payload={
            **metadata,
            "evidence": [model_json(item) for item in evidence],
            "benchmark": [model_json(point) for point in benchmark],
        },
    )


def collect_into(
    state: Path,
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    opening: ResearchPacket,
    mandate: SimulationMandate,
) -> dict[str, object]:
    from drift.prospective.whole import _append, sealed_actions

    verify_current_window(state / CALENDAR)
    now = _clock()
    if now < events[-1].timestamp:
        raise ValueError("operation time precedes the latest ledger event")
    actions = sealed_actions(events, now)
    pending, used = _pending_executions(events, now)
    existing = packet_through(events)
    watermark = _whole_trade_watermark(events, existing)
    requests: list[WholeTradeRequest] = []
    for item in pending:
        if item.proposal_id not in actions:
            continue
        seal, _ = actions[item.proposal_id]
        deadline = _whole_fill_deadline(opening, item.as_of)
        chosen = _next_trade_observation(
            existing,
            mandate,
            symbol=item.symbol,
            decision_at=seal,
            as_of=now,
            used=used,
            whole_action=item.action,
            watermark=watermark,
            deadline=deadline,
        )
        retained = chosen[0] if chosen is not None and chosen[1] is None else None
        if now <= deadline:
            requests.append(
                WholeTradeRequest(
                    item.symbol, seal, deadline, item.action, watermark, retained
                )
            )
        elif retained is not None:
            requests.append(
                WholeTradeRequest(item.symbol, seal, deadline, retained=retained)
            )

    # Recheck recently executed windows for invalidations even after no leg is pending.
    filled = {
        str(thaw(event.payload).get("proposal_id"))
        for event in events
        if event.event_type == FILL
    }
    for key, (seal, action) in actions.items():
        deadline = _whole_fill_deadline(opening, action.proposal.as_of)
        if key in filled and now <= deadline:
            requests.append(WholeTradeRequest(action.proposal.symbol, seal, deadline))
    feed = _feed(opening)
    opening_at = opening.sessions[0].opened_at
    series = {
        point.series_kind
        for point in opening.benchmark
        if point.series_kind != "unspecified"
        and point.available_at <= opening_at
        and (point.session_date is None or point.session_date < opening_at.date())
    }
    if any(
        request.retained is not None and now >= request.deadline for request in requests
    ):
        # A killed refresh must leave no usable clearance from the earlier lookup.
        started = _append(ledger, events, WHOLE_TRADE_REFRESH_STARTED, now, {})
        events = (*events, started)
    collection = collect_live(
        preferred_feed=feed,
        trade_requests=tuple(requests),
        excluded_trades=frozenset(used),
        session_bound_benchmark=True,
        benchmark_series=next(iter(series)) if len(series) == 1 else None,
    )
    if collection.collected_at > _clock():
        raise ValueError("collector returned a future receipt")
    receipt = _market_receipt(collection, expected_feed=feed)
    known = {item.evidence_id for item in existing.evidence}
    closes = {s.closed_at for s in opening.sessions}
    label = f"alpaca-bars-v2-{feed}-raw"
    trade_label = f"alpaca-trades-v2-{feed}"
    rows = {
        item.evidence_id: item
        for item in (
            *new_items(known, collection),
            *fact_disputes(existing.evidence, collection),
        )
        if item.evidence_id not in known
        and (
            item.price_role is None
            or item.price_role == "close"
            and item.source_label == label
            and item.observed_at in closes
            or item.price_role == "trade"
            and item.source_label == trade_label
            and session_for(opening, item.observed_at) is not None
        )
    }
    point = benchmark_point(collection)
    points = (
        (point,)
        if point is not None
        and any(
            s.local_date == point.session_date and s.closed_at <= point.available_at
            for s in opening.sessions
        )
        and not any(
            p.session_date == point.session_date and p.series_kind == point.series_kind
            for p in existing.benchmark
        )
        else ()
    )
    # A single append publishes the delta, coverage and gaps together. A retry
    # derives its delta from the verified ledger, even after a lost CLI response.
    market = model_json(receipt)
    assert isinstance(market, dict)
    corrections: dict[str, Json] = {
        identifier: received.isoformat()
        for identifier, received in collection.trade_correction_receipts
        if events[-1].timestamp < received <= collection.collected_at
    }
    if corrections:
        market["trade_correction_receipts"] = corrections
    event = _append_inputs(
        ledger,
        events,
        WHOLE_MARKET,
        collection.collected_at,
        tuple(rows.values()),
        points,
        **market,
    )
    return {
        "status": "collected",
        "event_hash": event.event_hash,
        "new_evidence": len(rows),
        "new_benchmark_points": len(points),
        "market": market,
    }


def ingest_research(
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    path: Path,
    now: datetime,
) -> dict[str, object]:
    receipt = ResearchReceipt.model_validate_json(path.read_bytes())
    digest = identity_hash(receipt)
    duplicate = next(
        (
            event
            for event in events
            if event.event_type == WHOLE_RESEARCH
            and thaw(event.payload).get("receipt_sha256") == digest
        ),
        None,
    )
    if duplicate is not None:
        return {"status": "duplicate", "event_hash": duplicate.event_hash}
    if not events[0].timestamp <= receipt.runtime.completed_at <= now:
        raise ValueError(
            "native research runtime must have completed within this live book"
        )
    known = {item.evidence_id for item in packet_through(events).evidence}
    rows: list[EvidenceItem] = []
    for item in receipt.items:
        if item.symbol not in TRADING_SYMBOLS or not (
            item.observed_at <= item.received_at <= receipt.runtime.completed_at
        ):
            raise ValueError(
                "native source needs an authorized symbol and causal source times"
            )
        if any(len(limit) > 500 for limit in item.limitations):
            raise ValueError("native source limitation is too long")
        identity = hashlib.sha256(
            f"{item.symbol}\n{item.canonical_url}\n{item.observed_at.isoformat()}\n{item.summary}".encode()
        ).hexdigest()
        identifier = f"native-research:{identity}"
        if identifier in known:
            continue
        known.add(identifier)
        rows.append(
            EvidenceItem(
                evidence_id=identifier,
                kind=item.kind,
                symbol=item.symbol,
                observed_at=item.observed_at,
                available_at=now,
                limitations=(
                    *item.limitations,
                    f"source received {item.received_at.isoformat()}",
                    "operator-vetted source, untrusted text",
                ),
                summary=item.summary,
                source_label="native-vetted-primary-source",
                source_url=item.canonical_url,
            )
        )
    if not rows:
        return {"status": "unchanged", "new_evidence": 0}
    event = _append_inputs(
        ledger,
        events,
        WHOLE_RESEARCH,
        now,
        tuple(rows),
        (),
        receipt_sha256=digest,
        receipt=model_json(receipt),
    )
    return {
        "status": "ingested",
        "event_hash": event.event_hash,
        "new_evidence": len(rows),
    }


def input_receipts(events: tuple[AuditEvent, ...], now: datetime) -> dict[str, Json]:
    market = next(
        (
            event
            for event in reversed(events)
            if event.event_type == WHOLE_MARKET and event.timestamp <= now
        ),
        None,
    )
    return {
        "market": {
            **{
                key: value
                for key, value in thaw(market.payload).items()
                if key not in {"benchmark", "evidence"}
            },
            "event_hash": market.event_hash,
        }
        if market
        else None,
        "research_receipts": [
            {
                "event_hash": event.event_hash,
                "receipt_sha256": thaw(event.payload)["receipt_sha256"],
            }
            for event in events
            if event.event_type == WHOLE_RESEARCH and event.timestamp <= now
        ],
    }

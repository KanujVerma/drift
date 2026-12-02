"""Source-bound inputs for the separate supervised whole-portfolio simulation."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from drift.domain.common import FrozenModel, NonBlankStr, SHA256Hash, UTCDateTime
from drift.domain.events import AuditEvent
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    FILL,
    WHOLE_MARKET,
    WHOLE_RESEARCH,
    WHOLE_TRADE_REFRESH_STARTED,
    Json,
    append_manager_event,
    extend_packet,
    identity_hash,
    model_json,
    packet_through,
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
    _next_trade_observation,
    _pending_executions,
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
    active_window,
    configure_window,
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
    with window_scope(state / CALENDAR):
        if active_window() is None:
            raise ValueError("configure a source-checked whole live window first")
        token = _live_write.set(state.resolve())
        try:
            yield
        finally:
            _live_write.reset(token)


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


def _opening_packet(capture: OpeningCapture) -> ResearchPacket:
    packet = capture.packet
    window = active_window()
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
    from drift.prospective.window import _immutable_write

    existing = state / CAPTURE
    if existing.is_file():
        capture = OpeningCapture.model_validate_json(existing.read_bytes())
        _opening_packet(capture)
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
        _opening_packet(capture)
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
    packet = _opening_packet(capture)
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
    _opening_packet(capture)
    if (
        WHOLE_LIVE not in packet.limitations
        or f"whole-opening-sha256:{identity_hash(capture)}" not in packet.limitations
    ):
        raise ValueError("live directory does not match the book's opening receipt")
    return True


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

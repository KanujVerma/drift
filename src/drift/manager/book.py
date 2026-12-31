"""Simulation book on the retained accounting kernel and SQLite ledger.

Session keys are a declared simulation calendar. They are not exchange
authority and they do not use realized-session stamp binding.
"""

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Mapping
from datetime import date, datetime
from types import MappingProxyType
from typing import Literal, cast
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from drift.domain.common import (
    FrozenModel,
    ImmutableJSON,
    NonBlankStr,
    SHA256Hash,
    UTCDateTime,
)
from drift.domain.evaluator_clock import (
    EvaluationSessionV1,
    SessionClockV1,
    evaluation_session_hash,
    session_clock_hash,
)
from drift.domain.evaluator_lanes import (
    ALPACA_LIMITATION_ABSENT_HALTS,
    ALPACA_LIMITATION_SCHEDULED_SESSION_RECONSTRUCTION,
    ExploratoryEvaluationAdmissionV1,
    exploratory_evaluation_admission_hash,
)
from drift.domain.evaluator_portfolio import (
    MarkEvidenceV1,
    MarkPriceV1,
    PortfolioFillV1,
)
from drift.domain.events import AuditEvent
from drift.domain.sessions import SessionKeyV1
from drift.errors import LedgerIntegrityError
from drift.evaluator.portfolio import PortfolioAccountingKernel, initial_portfolio_state
from drift.ledger.interface import AuditEventDraft, Ledger
from drift.manager.corporate_actions import split_date
from drift.manager.models import (
    CENT_BASIS_ALLOCATION,
    WHOLE_LIVE,
    WHOLE_PORTFOLIO_V1,
    BenchmarkPoint,
    EvidenceItem,
    ResearchPacket,
    SimulationMandate,
    SimulationSession,
    money_text,
    parse_money,
)
from drift.memory.recorder import deterministic_memory_uuid7
from drift.serialization.canonical import canonical_json, content_hash

SIMULATION_MIC = "XNYS"
ENTITY_TYPE = "portfolio_book"
SCHEMA_VERSION = "1"
OPENED = "manager.book_opened"
DECISION = "manager.decision"
MARK = "manager.mark"
REFLECTION = "manager.reflection"
FEEDBACK = "manager.feedback"
INGEST = "manager.ingest"
FILL = "manager.fill"
PROSPECTIVE_REVIEW = "manager.prospective_review"
PROSPECTIVE_INTENT = "manager.prospective_intent"
PROSPECTIVE_SEAL = "manager.prospective_seal"
PROSPECTIVE_EXPIRED = "manager.prospective_expired"
WHOLE_ABORT = "manager.whole_abort_v1"
WHOLE_MARKET = "manager.whole_market_v1"
WHOLE_RESEARCH = "manager.whole_research_v1"
WHOLE_TRADE_REFRESH_STARTED = "manager.whole_trade_refresh_started_v1"
WHOLE_WINDOW_EXTENSION = "manager.whole_window_extension_v1"
WHOLE_SESSION_TARGET = 20
WHOLE_EXTENSION_TAIL = 5
PROSPECTIVE_CA_STATUS = "manager.prospective_corporate_action_status"
PROSPECTIVE_REQUEST_ATTEMPT = "manager.prospective_request_attempt"
PROSPECTIVE_REQUEST_COMPLETION = "manager.prospective_request_completion"
PROSPECTIVE_STAGE = "manager.prospective_stage"
PROSPECTIVE_SUPERVISOR_REVIEW = "manager.prospective_supervisor_review"
PROSPECTIVE_SUPERVISION_ENABLED = "manager.prospective_supervision_enabled"

CLOCK_LIMITATIONS = tuple(
    sorted(
        (
            ALPACA_LIMITATION_ABSENT_HALTS,
            ALPACA_LIMITATION_SCHEDULED_SESSION_RECONSTRUCTION,
            "declared-local-calendar-not-exchange-authority",
        )
    )
)
ADMISSION_LIMITATIONS = tuple(
    sorted(
        (
            "content-hash-is-not-origin-authentication",
            "declared-local-calendar-not-exchange-authority",
            "not-promotion-evidence",
            "simulation-only-not-a-market-fill",
        )
    )
)

type Json = None | bool | int | str | list["Json"] | dict[str, "Json"]


def model_json(model: BaseModel) -> Json:
    """Canonical JSON data for a pydantic model."""
    loaded = json.loads(canonical_json(model.model_dump(mode="json")))
    return cast(Json, loaded)


def identity_hash(model: BaseModel) -> str:
    """Content hash of a model's canonical JSON."""
    return content_hash(model_json(model))


def _thaw_fast(value: object) -> tuple[bool, Json]:
    value_type = type(value)
    if value is None:
        return True, None
    if value_type is str or value_type is int or value_type is bool:
        if isinstance(value, (bool, int, str)):
            return True, value
    if value_type is float and isinstance(value, float):
        return False, None
    if value_type is MappingProxyType or value_type is dict:
        result: dict[str, Json] = {}
        for key, item in cast(Mapping[object, object], value).items():
            if type(key) is not str:
                return False, None
            ok, thawed = _thaw_fast(item)
            if not ok:
                return False, None
            result[key] = thawed
        return True, result
    if value_type is tuple or value_type is list:
        items: list[Json] = []
        for item in cast(list[object] | tuple[object, ...], value):
            ok, thawed = _thaw_fast(item)
            if not ok:
                return False, None
            items.append(thawed)
        return True, items
    return False, None


def thaw(payload: object) -> dict[str, Json]:
    """Return a plain JSON object for a ledger payload."""
    ok, loaded = _thaw_fast(payload)
    if not ok:
        loaded = json.loads(canonical_json(payload))
    if not isinstance(loaded, dict):
        message = "ledger payload is not an object"
        raise LedgerIntegrityError(message)
    return loaded


def append_manager_event(
    ledger: Ledger,
    *,
    book_id: UUID,
    event_type: str,
    dedup_key: str,
    timestamp: datetime,
    payload: dict[str, Json],
    expected_previous_hash: str | None = None,
) -> AuditEvent:
    """Append one manager event. The dedup key is the idempotency identity."""
    draft = AuditEventDraft(
        event_id=deterministic_memory_uuid7(f"manager:{dedup_key}"),
        event_type=event_type,
        timestamp=timestamp,
        entity_type=ENTITY_TYPE,
        entity_id=book_id,
        payload=cast(ImmutableJSON, payload),
        deduplication_key=dedup_key,
        schema_version=SCHEMA_VERSION,
    )
    return ledger.append(draft, expected_previous_hash=expected_previous_hash)


def simulation_session_key(day: date) -> SessionKeyV1:
    """Session key for the declared simulation calendar."""
    return SessionKeyV1(mic=SIMULATION_MIC, session_scope="regular", local_date=day)


def _evaluation_session(
    *,
    day: date,
    opened_at: datetime,
    closed_at: datetime,
) -> EvaluationSessionV1:
    record_hash = content_hash(
        {
            "role": "declared-simulation-calendar",
            "local_date": day.isoformat(),
            "opened_at": opened_at,
            "closed_at": closed_at,
        }
    )
    proof_hash = content_hash(
        {
            "role": "no-external-session-authority",
            "local_date": day.isoformat(),
        }
    )
    draft = EvaluationSessionV1.model_construct(
        schema_version="1",
        session_key=simulation_session_key(day),
        opened_at=opened_at,
        closed_at=closed_at,
        authority="scheduled_reconstruction",
        authority_record_hashes=(record_hash,),
        authority_proof_hashes=(proof_hash,),
        session_hash="0" * 64,
    )
    return draft.model_copy(update={"session_hash": evaluation_session_hash(draft)})


def simulation_clock(calendar: tuple[SimulationSession, ...]) -> SessionClockV1:
    """Build an exploratory account clock from explicit session bounds."""
    sessions = tuple(
        _evaluation_session(
            day=item.local_date,
            opened_at=item.opened_at,
            closed_at=item.closed_at,
        )
        for item in calendar
    )
    draft = SessionClockV1.model_construct(
        schema_version="1",
        mode="scheduled_session_reconstruction",
        sessions=sessions,
        acknowledged_limitations=CLOCK_LIMITATIONS,
        clock_hash="0" * 64,
    )
    return draft.model_copy(update={"clock_hash": session_clock_hash(draft)})


def _admission(packet_hash: str) -> ExploratoryEvaluationAdmissionV1:
    draft = ExploratoryEvaluationAdmissionV1.model_construct(
        schema_version="1",
        lane="exploratory",
        input_bundle_hash=packet_hash,
        acknowledged_limitations=ADMISSION_LIMITATIONS,
        admission_hash="0" * 64,
    )
    return draft.model_copy(
        update={"admission_hash": exploratory_evaluation_admission_hash(draft)}
    )


def symbol_for(packet: ResearchPacket, security_id: UUID) -> str:
    """Return the packet symbol for one security id."""
    for instrument in packet.instruments:
        if instrument.security_id == security_id:
            return instrument.symbol
    message = f"security {security_id} is not in the packet"
    raise LedgerIntegrityError(message)


def security_for(packet: ResearchPacket, symbol: str) -> UUID:
    """Return the packet security id for one symbol."""
    for instrument in packet.instruments:
        if instrument.symbol == symbol:
            return instrument.security_id
    message = f"symbol {symbol} is not in the packet"
    raise LedgerIntegrityError(message)


def take_snapshot(kernel: PortfolioAccountingKernel, packet: ResearchPacket) -> Json:
    """Integrity snapshot of cash, lots, and whether a mark is present."""
    state = kernel.state
    holdings: list[Json] = []
    for holding in state.holdings:
        cost = None if holding.cost_basis is None else money_text(holding.cost_basis)
        holdings.append(
            {
                "basis_status": holding.basis_status,
                "cost_basis": cost,
                "quantity": holding.quantity,
                "security_id": str(holding.security_id),
                "symbol": symbol_for(packet, holding.security_id),
            }
        )
    snapshot: dict[str, Json] = {
        "cash": money_text(state.cash_balance),
        "cumulative_transaction_costs": money_text(state.cumulative_transaction_costs),
        "holdings": holdings,
        "holdings_market_value": money_text(state.holdings_market_value),
        "marked": state.is_marked,
        "net_asset_value": money_text(state.net_asset_value),
        "realized_gross_pnl": money_text(state.realized_gross_pnl),
        "realized_net_pnl": money_text(state.realized_net_pnl),
        "session": state.session_key.local_date.isoformat(),
    }
    return cast(Json, json.loads(canonical_json(snapshot)))


def build_kernel(packet: ResearchPacket, packet_hash: str) -> PortfolioAccountingKernel:
    """Open a cash-only exploratory book on the declared calendar."""
    first = packet.sessions[0]
    state = initial_portfolio_state(
        session_key=simulation_session_key(first.local_date),
        initial_cash=parse_money(packet.portfolio_context.cash),
        admission=_admission(packet_hash),
    )
    return PortfolioAccountingKernel(
        state,
        session_clock=simulation_clock(packet.sessions),
        cent_basis_allocation=CENT_BASIS_ALLOCATION in packet.limitations,
    )


def _apply_advances(kernel: PortfolioAccountingKernel, advances: Json) -> None:
    if not isinstance(advances, list):
        message = "advances must be a list"
        raise LedgerIntegrityError(message)
    for item in advances:
        if not isinstance(item, str):
            message = "advance date must be text"
            raise LedgerIntegrityError(message)
        kernel.advance_session(simulation_session_key(date.fromisoformat(item)))


def apply_fill_json(kernel: PortfolioAccountingKernel, fill: Json) -> None:
    """Apply one recorded fill payload to a kernel."""
    if not isinstance(fill, dict):
        message = "fill must be an object"
        raise LedgerIntegrityError(message)
    side = fill["side"]
    quantity = fill["quantity"]
    if side not in ("buy", "sell") or not isinstance(quantity, int):
        message = "fill side or quantity is malformed"
        raise LedgerIntegrityError(message)
    fill_side: Literal["buy", "sell"] = "buy" if side == "buy" else "sell"
    price = fill["fill_price"]
    costs = fill["transaction_costs"]
    security_id = fill["security_id"]
    if (
        not isinstance(price, str)
        or not isinstance(costs, str)
        or not isinstance(security_id, str)
    ):
        message = "fill fields are malformed"
        raise LedgerIntegrityError(message)
    kernel.apply_fill(
        PortfolioFillV1(
            security_id=UUID(security_id),
            side=fill_side,
            quantity=quantity,
            fill_price=parse_money(price),
            transaction_costs=parse_money(costs),
        )
    )


def apply_mark_json(
    kernel: PortfolioAccountingKernel, mark: Json, *, allow_empty: bool = False
) -> None:
    """Apply one recorded mark payload to a kernel."""
    if not isinstance(mark, list):
        message = "mark must be a list"
        raise LedgerIntegrityError(message)
    prices: list[MarkPriceV1] = []
    for item in mark:
        if not isinstance(item, dict):
            message = "mark price must be an object"
            raise LedgerIntegrityError(message)
        evidence_hash = item["evidence_hash"]
        price = item["fill_price"] if "fill_price" in item else item["close_price"]
        security_id = item["security_id"]
        if (
            not isinstance(evidence_hash, str)
            or not isinstance(price, str)
            or not isinstance(security_id, str)
        ):
            message = "mark fields are malformed"
            raise LedgerIntegrityError(message)
        prices.append(
            MarkPriceV1(
                security_id=UUID(security_id),
                close_price=parse_money(price),
                evidence=MarkEvidenceV1(
                    grade="exploratory",
                    evidence_hash=evidence_hash,
                ),
            )
        )
    if not prices and not allow_empty:
        message = "mark list is empty"
        raise LedgerIntegrityError(message)
    kernel.mark_close(prices)


def apply_recorded_effect(
    kernel: PortfolioAccountingKernel, packet: ResearchPacket, payload: dict[str, Json]
) -> None:
    """Replay advances, an optional fill, and an optional mark."""
    _apply_advances(kernel, payload.get("advances", []))
    fill = payload.get("fill")
    if fill is not None:
        apply_fill_json(kernel, fill)
    mark = payload.get("mark")
    if mark is not None:
        apply_mark_json(kernel, mark, allow_empty=WHOLE_LIVE in packet.limitations)
    expected = payload.get("snapshot")
    actual = take_snapshot(kernel, packet)
    if expected != actual:
        message = "replay snapshot does not match the recorded book"
        raise LedgerIntegrityError(message)


_INPUTS_CACHE_MAX = 64
_INGEST_CACHE_MAX = 256
_INPUTS_LOCK = threading.Lock()
_INPUTS_CACHE: OrderedDict[
    int,
    tuple[AuditEvent, tuple[ResearchPacket, SimulationMandate, str, str, UUID]],
] = OrderedDict()
_INGEST_CACHE: OrderedDict[
    int,
    tuple[AuditEvent, tuple[tuple[EvidenceItem, ...], tuple[BenchmarkPoint, ...]]],
] = OrderedDict()


def clear_load_inputs_cache() -> None:
    """Drop every cached opening-input and ingest-event parse result."""
    with _INPUTS_LOCK:
        _INPUTS_CACHE.clear()
        _INGEST_CACHE.clear()


def _load_inputs_with_opening(
    events: tuple[AuditEvent, ...],
) -> tuple[ResearchPacket, SimulationMandate, str, str, UUID, dict[str, Json]]:
    if not events or events[0].event_type != OPENED:
        message = "ledger does not start with a portfolio book"
        raise LedgerIntegrityError(message)
    opening_event = events[0]
    cache_key = id(opening_event)
    with _INPUTS_LOCK:
        cached = _INPUTS_CACHE.get(cache_key)
        if cached is not None and cached[0] is opening_event:
            _INPUTS_CACHE.move_to_end(cache_key)
            cached_result = cached[1]
        else:
            cached_result = None
    if cached_result is not None:
        return (*cached_result, thaw(opening_event.payload))
    payload = thaw(opening_event.payload)
    packet_data = payload["packet"]
    mandate_data = payload["mandate"]
    # Hash the stored JSON, not the model after new default fields are filled.
    # A ledger written before series_kind existed keeps its original book id.
    packet_bytes = canonical_json(packet_data)
    mandate_bytes = canonical_json(mandate_data)
    packet_hash = hashlib.sha256(packet_bytes).hexdigest()
    mandate_hash = hashlib.sha256(mandate_bytes).hexdigest()
    packet = ResearchPacket.model_validate_json(packet_bytes)
    mandate = SimulationMandate.model_validate_json(mandate_bytes)
    if payload.get("packet_hash") != packet_hash:
        message = "stored packet hash does not match the stored packet"
        raise LedgerIntegrityError(message)
    if payload.get("mandate_hash") != mandate_hash:
        message = "stored mandate hash does not match the stored mandate"
        raise LedgerIntegrityError(message)
    book_id = deterministic_memory_uuid7(f"manager-book:{packet_hash}")
    if opening_event.entity_id != book_id:
        message = "book id does not match the packet hash"
        raise LedgerIntegrityError(message)
    result = (packet, mandate, packet_hash, mandate_hash, book_id)
    with _INPUTS_LOCK:
        _INPUTS_CACHE[cache_key] = (opening_event, result)
        _INPUTS_CACHE.move_to_end(cache_key)
        while len(_INPUTS_CACHE) > _INPUTS_CACHE_MAX:
            _INPUTS_CACHE.popitem(last=False)
    return (*result, payload)


def load_inputs(
    events: tuple[AuditEvent, ...],
) -> tuple[ResearchPacket, SimulationMandate, str, str, UUID]:
    """Load the opening packet and mandate from a verified event stream."""
    if not events or events[0].event_type != OPENED:
        message = "ledger does not start with a portfolio book"
        raise LedgerIntegrityError(message)
    opening_event = events[0]
    cache_key = id(opening_event)
    with _INPUTS_LOCK:
        cached = _INPUTS_CACHE.get(cache_key)
        if cached is not None and cached[0] is opening_event:
            _INPUTS_CACHE.move_to_end(cache_key)
            return cached[1]
    packet, mandate, packet_hash, mandate_hash, book_id, _ = _load_inputs_with_opening(
        events
    )
    return packet, mandate, packet_hash, mandate_hash, book_id


class WholeQualifiedSession(FrozenModel):
    session: date
    seal_hash: SHA256Hash
    mark_hash: SHA256Hash
    subscription_receipt_sha256: SHA256Hash


class WholeWindowExtension(FrozenModel):
    approval_actor: NonBlankStr = Field(max_length=200)
    original_window_hash: SHA256Hash
    original_window_file_sha256: SHA256Hash
    opening_capture_file_sha256: SHA256Hash
    previous_extension_hash: SHA256Hash | None
    source_sha256: SHA256Hash
    source_received_at: UTCDateTime
    qualified_sessions: tuple[WholeQualifiedSession, ...]
    sessions: tuple[SimulationSession, ...]
    split_invalidated_sessions: tuple[WholeQualifiedSession, ...] = ()


def split_dates(
    packet: ResearchPacket,
    as_of: datetime,
    *,
    eligible_ids: set[str] | None = None,
) -> dict[str, tuple[date, ...]]:
    from drift.prospective.config import NY

    found: dict[str, list[date]] = {}
    for item in packet.evidence:
        if (
            item.available_at > as_of
            or item.observed_at > as_of
            or eligible_ids is not None
            and item.evidence_id not in eligible_ids
        ):
            continue
        day = split_date(item.source_label, item.evidence_id, item.symbol)
        if day is not None and day <= as_of.astimezone(NY).date():
            found.setdefault(item.symbol, []).append(day)
    return {symbol: tuple(sorted(days)) for symbol, days in found.items()}


def unadjusted_split_positions(
    packet: ResearchPacket,
    events: tuple[AuditEvent, ...],
    held: Mapping[str, str],
    as_of: datetime,
    *,
    effective_through: date | None = None,
    eligible_split_ids: set[str] | None = None,
) -> set[str]:
    from drift.prospective.config import NY

    splits = split_dates(packet, as_of, eligible_ids=eligible_split_ids)
    prices = {item.evidence_id: item for item in packet.evidence}
    affected: set[str] = set()
    for security_id, symbol in held.items():
        for day in splits.get(symbol, ()):
            if effective_through is not None and day > effective_through:
                break
            quantity = 0
            for event in events:
                if event.timestamp > as_of or event.event_type not in (DECISION, FILL):
                    continue
                fill = thaw(event.payload).get("fill")
                if not isinstance(fill, dict) or fill.get("security_id") != security_id:
                    continue
                evidence_id = fill.get("price_evidence_id")
                evidence = (
                    prices.get(evidence_id) if isinstance(evidence_id, str) else None
                )
                if evidence is None:
                    affected.add(symbol)
                    break
                if evidence.observed_at.astimezone(NY).date() >= day:
                    continue
                amount = fill.get("quantity")
                if not isinstance(amount, int) or isinstance(amount, bool):
                    raise LedgerIntegrityError("recorded fill quantity is invalid")
                if fill.get("side") == "buy":
                    quantity += amount
                elif fill.get("side") == "sell":
                    quantity -= amount
            if quantity > 0 or symbol in affected:
                affected.add(symbol)
                break
    return affected


def split_affected_at_mark(
    packet: ResearchPacket,
    events: tuple[AuditEvent, ...],
    as_of: datetime,
    session: date,
    mark: AuditEvent,
) -> set[str]:
    snapshot = thaw(mark.payload).get("snapshot")
    if (
        mark.event_type != MARK
        or mark.timestamp > as_of
        or not isinstance(snapshot, dict)
        or snapshot.get("session") != session.isoformat()
        or snapshot.get("marked") is not True
        or not isinstance(holdings := snapshot.get("holdings"), list)
    ):
        raise LedgerIntegrityError("split proof requires a dated close mark")
    held: dict[str, str] = {}
    for holding in holdings:
        if (
            not isinstance(holding, dict)
            or not isinstance(security_id := holding.get("security_id"), str)
            or not isinstance(symbol := holding.get("symbol"), str)
        ):
            raise LedgerIntegrityError("the certified close has an invalid holding")
        held[security_id] = symbol
    market_ids: set[str] = set()
    inputs = {item.evidence_id: item for item in packet.evidence}
    for event in events:
        if event.event_type != WHOLE_MARKET or event.timestamp > as_of:
            continue
        rows = thaw(event.payload).get("evidence")
        if not isinstance(rows, list):
            raise LedgerIntegrityError("market receipt is missing its evidence")
        for row in rows:
            if (
                isinstance(row, dict)
                and isinstance(identifier := row.get("evidence_id"), str)
                and (item := inputs.get(identifier)) is not None
                and item.observed_at == item.available_at <= event.timestamp
            ):
                market_ids.add(identifier)
    return unadjusted_split_positions(
        packet,
        events[: events.index(mark)],
        held,
        as_of,
        effective_through=session,
        eligible_split_ids=market_ids,
    )


def _extend_whole_calendar(
    packet: ResearchPacket,
    mandate: SimulationMandate,
    events: tuple[AuditEvent, ...],
    until: datetime | None,
    *,
    inclusive: bool = True,
) -> ResearchPacket:
    """Resolve only append-only extensions visible to this ledger replay."""
    previous: str | None = None
    certified: set[WholeQualifiedSession] = set()
    for index, event in enumerate(events):
        if event.event_type != WHOLE_WINDOW_EXTENSION or (
            until is not None
            and (event.timestamp > until if inclusive else event.timestamp >= until)
        ):
            continue
        try:
            extension = WholeWindowExtension.model_validate_json(
                json.dumps(thaw(event.payload))
            )
            tail = packet.sessions[-1]
            decision_count = WHOLE_SESSION_TARGET - len(extension.qualified_sessions)
            qualified = tuple(row.session for row in extension.qualified_sessions)
            dates = {session.local_date for session in packet.sessions}
            current_certified = set(extension.qualified_sessions)
            invalidated = set(extension.split_invalidated_sessions)
            if (
                WHOLE_LIVE not in packet.limitations
                or WHOLE_PORTFOLIO_V1 not in mandate.acknowledgements
                or f"prospective-window-sha256:{extension.original_window_hash}"
                not in packet.limitations
                or event.entity_id != events[0].entity_id
                or extension.previous_extension_hash != previous
                or tail.local_date not in packet.settlement_only_dates
                or not tail.closed_at < extension.source_received_at <= event.timestamp
                or not 0 < decision_count <= WHOLE_SESSION_TARGET
                or len(extension.sessions) != decision_count + WHOLE_EXTENSION_TAIL
                or extension.sessions[0].opened_at <= event.timestamp
                or certified - current_certified != invalidated
                or len(invalidated) != len(extension.split_invalidated_sessions)
                or qualified != tuple(sorted(set(qualified)))
                or not set(qualified) <= dates.difference(packet.settlement_only_dates)
            ):
                raise ValueError("extension does not bind to the prior calendar")
            if invalidated or extension.qualified_sessions:
                prefix = events[:index]
                visible_packet = _apply_recorded_inputs(packet, prefix, event.timestamp)
            if invalidated:
                prior_events = {entry.event_hash: entry for entry in prefix}
                for row in invalidated:
                    mark = prior_events.get(row.mark_hash)
                    if mark is None or not split_affected_at_mark(
                        visible_packet, prefix, event.timestamp, row.session, mark
                    ):
                        raise ValueError("split disqualification lacks evidence")
            if extension.qualified_sessions:
                from drift.prospective.whole_market import _qualified_sessions

                _qualified_sessions(
                    visible_packet,
                    prefix,
                    event.timestamp,
                    extension.qualified_sessions,
                )
            packet = packet.model_copy(
                update={
                    "sessions": packet.sessions + extension.sessions,
                    "settlement_only_dates": packet.settlement_only_dates
                    + tuple(
                        session.local_date
                        for session in extension.sessions[decision_count:]
                    ),
                }
            )
        except ValueError as error:
            raise LedgerIntegrityError(
                "invalid whole-portfolio calendar extension"
            ) from error
        previous = event.event_hash
        certified = current_certified
    return packet


def extend_packet(
    packet: ResearchPacket,
    evidence: tuple[EvidenceItem, ...],
    benchmark: tuple[BenchmarkPoint, ...],
) -> ResearchPacket:
    """Return a packet with appended inputs. The opening hash is unchanged."""
    if not evidence and not benchmark:
        return packet
    ordered = sorted(
        (*packet.benchmark, *benchmark),
        key=lambda point: point.available_at,
    )
    return packet.model_copy(
        update={
            "evidence": packet.evidence + evidence,
            "benchmark": tuple(ordered),
        }
    )


def packet_through(
    events: tuple[AuditEvent, ...],
    *,
    until: datetime | None = None,
    inclusive: bool = True,
) -> ResearchPacket:
    """Opening packet plus ingests timestamped at or before ``until``.

    ``inclusive=False`` keeps an ingest that shares ``until`` out of the packet.
    """
    packet, mandate, *_rest = load_inputs(events)
    packet = _extend_whole_calendar(packet, mandate, events, until, inclusive=inclusive)
    return _apply_recorded_inputs(packet, events, until, inclusive=inclusive)


def _apply_recorded_inputs(
    packet: ResearchPacket,
    events: tuple[AuditEvent, ...],
    until: datetime | None,
    *,
    inclusive: bool = True,
) -> ResearchPacket:
    evidence: list[EvidenceItem] = []
    benchmark: list[BenchmarkPoint] = []
    for event in events[1:]:
        if event.event_type not in (INGEST, WHOLE_MARKET, WHOLE_RESEARCH):
            continue
        if until is not None:
            later = event.timestamp > until if inclusive else event.timestamp >= until
            if later:
                continue
        cache_key = id(event)
        with _INPUTS_LOCK:
            cached = _INGEST_CACHE.get(cache_key)
            if cached is not None and cached[0] is event:
                _INGEST_CACHE.move_to_end(cache_key)
                cached_entry = cached[1]
            else:
                cached_entry = None
        if cached_entry is not None:
            evidence.extend(cached_entry[0])
            benchmark.extend(cached_entry[1])
            continue
        payload = thaw(event.payload)
        raw_evidence = payload.get("evidence")
        raw_benchmark = payload.get("benchmark")
        if not isinstance(raw_evidence, list) or not isinstance(raw_benchmark, list):
            message = "ingest payload is missing evidence or benchmark lists"
            raise LedgerIntegrityError(message)
        try:
            event_evidence = tuple(
                EvidenceItem.model_validate_json(json.dumps(item))
                for item in raw_evidence
            )
            event_benchmark = tuple(
                BenchmarkPoint.model_validate_json(json.dumps(item))
                for item in raw_benchmark
            )
        except ValidationError as error:
            message = "stored ingest payload is not valid"
            raise LedgerIntegrityError(message) from error
        with _INPUTS_LOCK:
            _INGEST_CACHE[cache_key] = (event, (event_evidence, event_benchmark))
            _INGEST_CACHE.move_to_end(cache_key)
            while len(_INGEST_CACHE) > _INGEST_CACHE_MAX:
                _INGEST_CACHE.popitem(last=False)
        evidence.extend(event_evidence)
        benchmark.extend(event_benchmark)
    if not evidence and not benchmark:
        return packet
    try:
        return extend_packet(packet, tuple(evidence), tuple(benchmark))
    except ValidationError as error:
        message = "ingested inputs are not consistent with the opening packet"
        raise LedgerIntegrityError(message) from error


def replay(
    events: tuple[AuditEvent, ...], *, until: datetime | None = None
) -> tuple[
    ResearchPacket, SimulationMandate, str, str, UUID, PortfolioAccountingKernel
]:
    """Rebuild the book from the ledger, optionally ignoring later events."""
    packet, mandate, packet_hash, mandate_hash, book_id, opening = (
        _load_inputs_with_opening(events)
    )
    packet = _extend_whole_calendar(packet, mandate, events, until)
    kernel = build_kernel(packet, packet_hash)
    if opening.get("snapshot") != take_snapshot(kernel, packet):
        message = "opening snapshot does not match a fresh book"
        raise LedgerIntegrityError(message)
    for event in events[1:]:
        if until is not None and event.timestamp > until:
            continue
        if event.entity_id != book_id:
            message = "ledger event belongs to a different book"
            raise LedgerIntegrityError(message)
        if event.event_type in {
            WHOLE_ABORT,
            WHOLE_MARKET,
            WHOLE_RESEARCH,
            WHOLE_TRADE_REFRESH_STARTED,
            WHOLE_WINDOW_EXTENSION,
        }:
            if WHOLE_PORTFOLIO_V1 not in mandate.acknowledgements or (
                event.event_type != WHOLE_ABORT and WHOLE_LIVE not in packet.limitations
            ):
                raise LedgerIntegrityError(
                    "whole-portfolio event belongs to an incompatible book"
                )
            continue
        if event.event_type == INGEST:
            continue
        if event.event_type in (
            REFLECTION,
            FEEDBACK,
            PROSPECTIVE_REVIEW,
            PROSPECTIVE_INTENT,
            PROSPECTIVE_SEAL,
            PROSPECTIVE_EXPIRED,
            PROSPECTIVE_CA_STATUS,
            PROSPECTIVE_REQUEST_ATTEMPT,
            PROSPECTIVE_REQUEST_COMPLETION,
            PROSPECTIVE_STAGE,
            PROSPECTIVE_SUPERVISOR_REVIEW,
            PROSPECTIVE_SUPERVISION_ENABLED,
        ):
            continue
        if event.event_type in (DECISION, MARK, FILL):
            payload = thaw(event.payload)
            if event.event_type == DECISION and payload.get("status") != "accepted":
                continue
            if event.event_type == FILL and payload.get("status") != "filled":
                continue
            apply_recorded_effect(kernel, packet, payload)
            continue
        message = f"unknown manager event {event.event_type}"
        raise LedgerIntegrityError(message)
    return packet, mandate, packet_hash, mandate_hash, book_id, kernel


def session_for(packet: ResearchPacket, as_of: datetime) -> date | None:
    """Return the declared session date that contains ``as_of``, if any."""
    for session in packet.sessions:
        if session.opened_at <= as_of <= session.closed_at:
            return session.local_date
    return None


def advance_dates(packet: ResearchPacket, current: date, target: date) -> list[str]:
    """Local dates the kernel must enter to reach ``target``."""
    dates: list[str] = []
    for session in packet.sessions:
        if current < session.local_date <= target:
            dates.append(session.local_date.isoformat())
    return dates

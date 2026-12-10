"""One owner-approved Alpaca paper order, isolated from simulation state."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from pwd import getpwuid
from typing import Literal, Self, cast
from uuid import UUID

import httpx
from pydantic import Field, model_validator

from drift.domain.common import UUID7, FrozenModel, NonBlankStr, SHA256Hash, UTCDateTime
from drift.domain.evaluator_portfolio import PortfolioFillV1
from drift.domain.events import AuditEvent
from drift.errors import LedgerIntegrityError
from drift.evaluator.portfolio import PortfolioAccountingKernel, initial_portfolio_state
from drift.historical.sources import _dotenv, credential_names
from drift.ledger.hashing import GENESIS_HASH
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    PROSPECTIVE_SEAL,
    Json,
    _admission,
    append_manager_event,
    identity_hash,
    model_json,
    replay,
    simulation_clock,
    simulation_session_key,
    thaw,
)
from drift.manager.decide import fill_limit_reasons
from drift.manager.models import (
    Instrument,
    SimulationMandate,
    SimulationSession,
    money_text,
    parse_money,
)
from drift.memory.recorder import deterministic_memory_uuid7
from drift.prospective import whole
from drift.prospective.locking import pilot_lock
from drift.prospective.window import NY
from drift.serialization.canonical import content_hash

HOST = "https://paper-api.alpaca.markets"
BOOK = "paper-order.sqlite"
DEFAULT_STATE = Path(getpwuid(os.getuid()).pw_dir) / ".local/share/drift/paper-trial"
PREPARED = "paper.prepared"
ATTEMPTED = "paper.attempted"
EXPIRED_BEFORE_POST = "paper.expired_before_post"
BLOCKED_BEFORE_POST = "paper.blocked_before_post"
STOP_FILE = "STOP"
MAX_QUOTE_AGE = timedelta(seconds=30)
SUBMISSION = "paper.submission_readback"
RECONCILIATION = "paper.reconciliation"
TERMINAL = frozenset(("filled", "expired", "canceled", "rejected"))
OPEN = frozenset(
    (
        "new",
        "accepted",
        "pending_new",
        "accepted_for_bidding",
        "pending_cancel",
        "partially_filled",
    )
)


class PaperApproval(FrozenModel):
    decision: Literal["approve_one_order"]
    intent_sha256: SHA256Hash
    approved_by: NonBlankStr
    approved_at: UTCDateTime
    owner_reply_sha256: SHA256Hash


class StandingMandate(FrozenModel):
    decision: Literal["approve_30_day_paper_buys_v1"]
    account_fingerprint: SHA256Hash
    prospective_book_id: UUID7
    qualifying_buy_sha256: SHA256Hash
    approved_by: NonBlankStr
    approved_at: UTCDateTime
    owner_reply_sha256: SHA256Hash

    def require_active(self, now: datetime) -> None:
        if not self.approved_at <= now < self.approved_at + timedelta(days=30):
            raise ValueError("the 30-day standing paper mandate is inactive")


class PaperIntent(FrozenModel):
    account_fingerprint: SHA256Hash
    account_suffix: str = Field(pattern=r"^[a-zA-Z0-9]{4}$")
    asset_id: UUID
    instrument: Instrument
    proposal_id: UUID7
    source_seal: SHA256Hash
    source_decision: SHA256Hash
    session: SimulationSession
    limit_price: str
    mandate: SimulationMandate
    hostname: Literal["paper-api.alpaca.markets"] = "paper-api.alpaca.markets"
    quantity: int = Field(default=1, gt=0, strict=True)
    side: Literal["buy", "sell"] = "buy"
    type: Literal["limit"] = "limit"
    time_in_force: Literal["day"] = "day"
    extended_hours: Literal[False] = False

    @model_validator(mode="after")
    def check_limit(self) -> Self:
        price = parse_money(self.limit_price)
        if price < 1 or len(self.limit_price.partition(".")[2]) > 2:
            raise ValueError("a trial limit must be at least $1, to whole cents")
        if self.instrument.symbol not in self.mandate.allowed_symbols:
            raise ValueError("the symbol is outside the sealed simulation mandate")
        return self

    @property
    def client_order_id(self) -> str:
        key = content_hash(
            {"account": self.account_fingerprint, "proposal": str(self.proposal_id)}
        )
        return f"drift-paper-{key[:36]}"

    def order(self) -> dict[str, Json]:
        return {
            "client_order_id": self.client_order_id,
            "symbol": self.instrument.symbol,
            "qty": str(self.quantity),
            "side": self.side,
            "type": self.type,
            "time_in_force": self.time_in_force,
            "limit_price": self.limit_price,
            "extended_hours": self.extended_hours,
            "order_class": "simple",
        }


def _object(value: Json) -> dict[str, Json]:
    if not isinstance(value, dict):
        raise ValueError("Alpaca paper or audit object has an unexpected shape")
    return value


def _rows(value: Json) -> list[dict[str, Json]]:
    if not isinstance(value, list):
        raise ValueError("Alpaca paper response is not a list")
    return [_object(row) for row in value]


def _text(row: dict[str, Json], name: str) -> str:
    value = row.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"missing text field {name} in Alpaca paper or audit record")
    return value


def _money(row: dict[str, Json], name: str) -> str:
    value = _text(row, name)
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    return money_text(parse_money(value))


def _timestamp(row: dict[str, Json], name: str) -> datetime:
    stamp = datetime.fromisoformat(_text(row, name))
    if stamp.utcoffset() is None:
        raise ValueError(f"Alpaca paper field {name} must be timezone-aware")
    return stamp.astimezone(UTC)


def _request(
    http: httpx.Client,
    method: Literal["GET", "POST", "DELETE"],
    path: str,
    *,
    params: dict[str, str] | None = None,
    body: dict[str, Json] | None = None,
) -> Json:
    try:
        response = http.request(
            method, HOST + path, params=params, json=body, follow_redirects=False
        )
    except httpx.HTTPError:
        raise ValueError(f"Alpaca paper {method} {path} transport failed") from None
    if (
        method == "GET"
        and path == "/v2/orders:by_client_order_id"
        and response.status_code == 404
    ):
        return None
    if not response.is_success:
        raise ValueError(
            f"Alpaca paper {method} {path} returned HTTP {response.status_code}"
        )
    if method == "DELETE" and response.status_code == 204:
        return None
    try:
        return cast(Json, response.json())
    except ValueError:
        raise ValueError(
            f"Alpaca paper {method} {path} returned invalid JSON"
        ) from None


def _fingerprint(account: dict[str, Json]) -> str:
    return content_hash({"alpaca_paper_account": str(UUID(_text(account, "id")))})


def _session(
    http: httpx.Client, day: date, clock: dict[str, Json], now: datetime
) -> SimulationSession:
    calendar = _rows(
        _request(
            http,
            "GET",
            "/v2/calendar",
            params={"start": day.isoformat(), "end": day.isoformat()},
        )
    )
    if len(calendar) != 1 or calendar[0].get("date") != day.isoformat():
        raise ValueError("the approved date is absent from Alpaca's market calendar")
    times = calendar[0]
    session = SimulationSession(
        local_date=day,
        opened_at=datetime.combine(day, time.fromisoformat(_text(times, "open")), NY),
        closed_at=datetime.combine(day, time.fromisoformat(_text(times, "close")), NY),
    )
    if abs(_timestamp(clock, "timestamp") - now) > timedelta(seconds=30):
        raise ValueError("local time disagrees with Alpaca's paper clock")
    return session


def _lookup(http: httpx.Client, intent: PaperIntent) -> Json:
    return _request(
        http,
        "GET",
        "/v2/orders:by_client_order_id",
        params={"client_order_id": intent.client_order_id},
    )


def _active_account(http: httpx.Client) -> dict[str, Json]:
    account = _object(_request(http, "GET", "/v2/account"))
    if (
        account.get("status") != "ACTIVE"
        or account.get("account_blocked") is not False
        or account.get("trading_blocked") is not False
        or account.get("trade_suspended_by_user") is True
        or account.get("currency") != "USD"
    ):
        raise ValueError("Alpaca paper account is not active and unrestricted in USD")
    return account


def _asset(http: httpx.Client, symbol: str) -> UUID:
    asset = _object(_request(http, "GET", f"/v2/assets/{symbol}"))
    if (
        asset.get("symbol") != symbol
        or asset.get("class") != "us_equity"
        or asset.get("tradable") is not True
        or asset.get("status") != "active"
    ):
        raise ValueError("Alpaca paper asset is not an active, tradable US equity")
    return UUID(_text(asset, "id"))


def _orders(http: httpx.Client) -> list[dict[str, Json]]:
    return _rows(
        _request(http, "GET", "/v2/orders", params={"status": "open", "limit": "2"})
    )


def _positions(http: httpx.Client) -> list[dict[str, Json]]:
    return _rows(_request(http, "GET", "/v2/positions"))


def _risk(http: httpx.Client, intent: PaperIntent, account: dict[str, Json]) -> str:
    if _positions(http) or _orders(http) or _lookup(http, intent) is not None:
        raise ValueError("paper account must be flat, idle, and free of this order ID")
    cash = _money(account, "cash")
    if min(parse_money(cash), parse_money(_money(account, "buying_power"))) < (
        parse_money(intent.limit_price)
    ):
        raise ValueError("paper account lacks cash or buying power for the trial")
    reasons = fill_limit_reasons(
        action="buy",
        symbol=intent.instrument.symbol,
        quantity=intent.quantity,
        fill_price=intent.limit_price,
        mandate=intent.mandate,
        cash=parse_money(cash),
        cost_basis_by_symbol={},
        quantity_by_symbol={},
    )
    if reasons:
        raise ValueError("; ".join(reasons))
    return cash


def _record(
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    intent: PaperIntent,
    kind: str,
    now: datetime,
    payload: dict[str, Json],
) -> AuditEvent:
    return append_manager_event(
        ledger,
        book_id=deterministic_memory_uuid7(intent.client_order_id),
        event_type=kind,
        dedup_key=f"{intent.client_order_id}:{kind}:{len(events)}",
        timestamp=now,
        payload=payload,
        expected_previous_hash=events[-1].event_hash if events else GENESIS_HASH,
    )


def prepare(
    http: httpx.Client,
    ledger: SQLiteLedger,
    *,
    source: Path,
    proposal_id: UUID,
    day: date,
    limit: str,
    now: datetime,
) -> dict[str, Json]:
    events = ledger.verified_events()
    if events:
        raise ValueError("this paper state already has an intent")
    intent, account = _build_intent(http, source, proposal_id, day, limit, now)
    _risk(http, intent, account)
    return _save_intent(ledger, events, intent, now)


def _build_intent(
    http: httpx.Client,
    source: Path,
    proposal_id: UUID,
    day: date,
    limit: str,
    now: datetime,
    *,
    quantity: int | None = None,
) -> tuple[PaperIntent, dict[str, Json]]:
    source_events = SQLiteLedger.open_existing(source).verified_events()
    packet, mandate, *_ = replay(source_events)
    bound = whole.sealed_actions(source_events, now).get(str(proposal_id))
    if bound is None:
        raise ValueError("the source proposal is not sealed")
    sealed_at, leg = bound
    proposal = leg.proposal
    if (
        proposal.action == "hold"
        or (quantity is None and proposal.action != "buy")
        or proposal.inference != "native_supervised"
        or proposal.execution != "simulation"
    ):
        raise ValueError(
            "the sealed source must contain an eligible native simulated trade"
        )
    if quantity is not None and quantity > proposal.quantity:
        raise ValueError("paper quantity exceeds the accepted simulation proposal")
    decision = next(
        event
        for event in source_events
        if event.deduplication_key == f"proposal:{proposal_id}"
    )
    if thaw(decision.payload).get("status") != "accepted":
        raise LedgerIntegrityError("the source decision was not accepted")
    seal = next(
        event
        for event in source_events
        if event.event_type == PROSPECTIVE_SEAL
        and decision.event_hash in cast(list[Json], thaw(event.payload)["decisions"])
    )
    account = _active_account(http)
    asset_id = _asset(http, proposal.symbol)
    clock = _object(_request(http, "GET", "/v2/clock"))
    session = _session(http, day, clock, now)
    if session.closed_at <= now or (
        quantity is None and session.opened_at <= sealed_at
    ):
        raise ValueError(
            "the paper session must remain available after the source seal"
        )
    if quantity is not None and day < sealed_at.astimezone(NY).date():
        raise ValueError(
            "a portfolio order cannot use a session before its source seal"
        )
    intent = PaperIntent(
        account_fingerprint=_fingerprint(account),
        account_suffix=_text(account, "account_number")[-4:],
        asset_id=asset_id,
        instrument=next(
            item for item in packet.instruments if item.symbol == proposal.symbol
        ),
        proposal_id=proposal_id,
        source_seal=seal.event_hash,
        source_decision=decision.event_hash,
        session=session,
        limit_price=_money({"limit_price": limit}, "limit_price"),
        mandate=mandate,
        quantity=1 if quantity is None else quantity,
        side=proposal.action,
    )
    return intent, account


def _save_intent(
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    intent: PaperIntent,
    now: datetime,
) -> dict[str, Json]:
    prepared = {
        "status": "prepared",
        "approval_digest": identity_hash(intent),
        "intent": model_json(intent),
        "order": intent.order(),
    }
    _record(ledger, events, intent, PREPARED, now, prepared)
    return prepared


def _intent(events: tuple[AuditEvent, ...]) -> PaperIntent:
    if not events or events[0].event_type != PREPARED:
        raise ValueError("prepare a paper intent first")
    intent = _prepared_intent(events[0])
    if (
        intent.side != "buy"
        or intent.quantity != 1
        or any(
            event.entity_id != deterministic_memory_uuid7(intent.client_order_id)
            for event in events
        )
    ):
        raise LedgerIntegrityError("paper ledger intent does not match its approval")
    return intent


def _prepared_intent(event: AuditEvent) -> PaperIntent:
    receipt = thaw(event.payload)
    intent = PaperIntent.model_validate_json(json.dumps(receipt["intent"]))
    if (
        receipt["approval_digest"] != identity_hash(intent)
        or receipt["order"] != intent.order()
    ):
        raise LedgerIntegrityError("paper ledger intent does not match its approval")
    return intent


def _order_readback(intent: PaperIntent, data: Json) -> dict[str, Json]:
    order = _object(data)
    state = _text(order, "status")
    if (
        order.get("client_order_id") != intent.client_order_id
        or order.get("symbol") != intent.instrument.symbol
        or UUID(_text(order, "asset_id")) != intent.asset_id
        or order.get("side") != intent.side
        or order.get("type") != intent.type
        or order.get("time_in_force") != intent.time_in_force
        or order.get("extended_hours") is not False
        or order.get("order_class") not in ("", "simple")
        or _money(order, "qty") != str(intent.quantity)
        or _money(order, "limit_price") != intent.limit_price
        or not intent.session.opened_at
        <= _timestamp(order, "created_at")
        < intent.session.closed_at
    ):
        raise ValueError("observed Alpaca paper order differs from the approved intent")
    filled = _money(order, "filled_qty")
    avg = (
        None
        if order.get("filled_avg_price") is None
        else _money(order, "filled_avg_price")
    )
    filled_number = parse_money(filled)
    if (
        not 0 <= filled_number <= intent.quantity
        or filled_number != filled_number.to_integral_value()
        or (filled == "0" and avg is not None)
        or (
            filled != "0"
            and (avg is None or parse_money(avg) <= 0 or not _at_limit(intent, avg))
        )
        or (state == "filled") != (filled == str(intent.quantity))
        or (state == "partially_filled" and filled == "0")
    ):
        raise ValueError("Alpaca paper order has inconsistent whole-share fill fields")
    return {
        "id": str(UUID(_text(order, "id"))),
        "client_order_id": intent.client_order_id,
        "status": state,
        "filled_qty": filled,
        "filled_avg_price": avg,
        "created_at": _timestamp(order, "created_at").isoformat(),
        "updated_at": _timestamp(order, "updated_at").isoformat(),
    }


def _at_limit(intent: PaperIntent, price: str) -> bool:
    observed = parse_money(price)
    limit = parse_money(intent.limit_price)
    return observed <= limit if intent.side == "buy" else observed >= limit


def dispatch(
    http: httpx.Client,
    ledger: SQLiteLedger,
    approval: PaperApproval,
    clock: Callable[[], datetime],
) -> dict[str, Json]:
    events = ledger.verified_events()
    intent = _intent(events)
    if approval.intent_sha256 != identity_hash(intent):
        raise ValueError("approval digest does not match the exact paper intent")
    if len(events) != 1:
        raise ValueError("paper dispatch was already attempted; use GET-only status")
    account = _active_account(http)
    if (
        _fingerprint(account) != intent.account_fingerprint
        or _text(account, "account_number")[-4:] != intent.account_suffix
    ):
        raise ValueError("Alpaca paper credentials resolve to a different account")
    if _asset(http, intent.instrument.symbol) != intent.asset_id:
        raise ValueError("Alpaca paper asset differs from the approved asset")
    cash = _risk(http, intent, account)
    now, broker_clock_at = _verify_dispatch_window(http, intent, approval, clock)
    return _submit(
        http,
        ledger,
        events,
        intent,
        approval,
        cash,
        now,
        clock,
        broker_clock_at=broker_clock_at,
    )


def _verify_dispatch_window(
    http: httpx.Client,
    intent: PaperIntent,
    approval: PaperApproval | StandingMandate,
    clock: Callable[[], datetime],
) -> tuple[datetime, datetime]:
    broker_clock = _object(_request(http, "GET", "/v2/clock"))
    broker_clock_at = _timestamp(broker_clock, "timestamp")
    now = clock()
    session = _session(http, intent.session.local_date, broker_clock, now)
    now = clock()
    if (
        session != intent.session
        or broker_clock.get("is_open") is not True
        or not session.opened_at <= broker_clock_at < session.closed_at
        or not session.opened_at <= now < session.closed_at - timedelta(seconds=30)
    ):
        raise ValueError("paper dispatch requires the approved regular market session")
    if approval.approved_at > now:
        raise ValueError("owner approval cannot be dated in the future")
    return now, broker_clock_at


def _require_owner_running(state: Path) -> None:
    try:
        (state / STOP_FILE).lstat()
    except FileNotFoundError:
        return
    raise ValueError("owner stop blocks new paper submissions")


def _submit(
    http: httpx.Client,
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    intent: PaperIntent,
    approval: PaperApproval | StandingMandate,
    cash: str,
    now: datetime,
    clock: Callable[[], datetime],
    *,
    broker_clock_at: datetime,
    status_command: str = "status",
    standing_evidence: dict[str, Json] | None = None,
    recheck: Callable[[], None] | None = None,
) -> dict[str, Json]:
    session = intent.session
    if isinstance(approval, StandingMandate):
        if standing_evidence is None or recheck is None:
            raise ValueError(
                "standing paper submission requires a dispatch evidence recheck"
            )
        approval.require_active(now)
    _require_owner_running(ledger.path.parent)
    payload: dict[str, Json] = {
        "approval": model_json(approval),
        "cash": cash,
        "broker_clock_at": broker_clock_at.isoformat(),
    }
    if standing_evidence is not None:
        payload["standing_evidence"] = standing_evidence
    attempt = _record(
        ledger,
        events,
        intent,
        ATTEMPTED,
        now,
        payload,
    )
    try:
        if recheck is not None:
            recheck()
        _require_owner_running(ledger.path.parent)
        before_post = clock()
        if isinstance(approval, StandingMandate):
            approval.require_active(before_post)
        if standing_evidence is not None and not (
            timedelta(0)
            <= before_post - _timestamp(standing_evidence, "quote_at")
            <= MAX_QUOTE_AGE
        ):
            raise ValueError("standing paper quote expired before submission")
    except (OSError, ValueError, LedgerIntegrityError) as error:
        _record(
            ledger,
            (*events, attempt),
            intent,
            BLOCKED_BEFORE_POST,
            max(now, clock()),
            {"status": "blocked_before_post", "reason": str(error)},
        )
        raise
    if not now <= before_post < session.closed_at - timedelta(seconds=30):
        _record(
            ledger,
            (*events, attempt),
            intent,
            EXPIRED_BEFORE_POST,
            max(now, before_post),
            {
                "status": "expired_before_post",
                "client_order_id": intent.client_order_id,
                "clock_at_refusal": before_post.isoformat(),
            },
        )
        raise ValueError(
            "paper clock left the dispatch window after the recorded attempt"
        )
    try:
        data = _request(http, "POST", "/v2/orders", body=intent.order())
        receipt = _order_readback(intent, data)
    except ValueError as error:
        raise ValueError(
            f"paper submission outcome unconfirmed; use {status_command}: {error}"
        ) from None
    _record(ledger, (*events, attempt), intent, SUBMISSION, clock(), receipt)
    return {"status": "submitted", "broker_order": receipt}


def _reconcile(
    http: httpx.Client,
    intent: PaperIntent,
    result: dict[str, Json],
    cash_before: str,
    account: dict[str, Json],
) -> dict[str, Json]:
    broker_id = _text(result, "id")
    filled_qty = int(_text(result, "filled_qty"))
    activities = _rows(
        _request(
            http,
            "GET",
            "/v2/account/activities/FILL",
            params={"date": intent.session.local_date.isoformat(), "page_size": "100"},
        )
    )
    if len(activities) >= 100:
        raise ValueError("could not reconcile from a complete paper fill-activity page")
    fills = [row for row in activities if row.get("order_id") == broker_id]
    if len(fills) != filled_qty:
        return {"status": "fill_activity_not_yet_reconciled", "broker_order": result}
    accounting = PortfolioAccountingKernel(
        initial_portfolio_state(
            session_key=simulation_session_key(intent.session.local_date),
            initial_cash=parse_money(cash_before),
            admission=_admission(identity_hash(intent)),
        ),
        session_clock=simulation_clock((intent.session,)),
        cent_basis_allocation=True,
    )
    activity_id: str | None = None
    if fills:
        fill = fills[0]
        activity_id = _text(fill, "id")
        if (
            fill.get("side") != intent.side
            or fill.get("symbol") != intent.instrument.symbol
            or _money(fill, "qty") != str(intent.quantity)
            or _money(fill, "price") != result["filled_avg_price"]
            or not intent.session.opened_at
            <= _timestamp(fill, "transaction_time")
            < intent.session.closed_at
        ):
            raise ValueError(
                "Alpaca paper fill activity does not match the approved order"
            )
        accounting.apply_fill(
            PortfolioFillV1(
                security_id=intent.instrument.security_id,
                side="buy",
                quantity=intent.quantity,
                fill_price=parse_money(_money(fill, "price")),
            )
        )
    recovered = accounting.state
    positions = _positions(http)
    cash_after = money_text(recovered.cash_balance)
    basis = recovered.holdings[0].cost_basis if recovered.holdings else None
    position_matches = len(positions) == filled_qty and (
        not positions
        or (
            basis is not None
            and positions[0].get("symbol") == intent.instrument.symbol
            and UUID(_text(positions[0], "asset_id")) == intent.asset_id
            and positions[0].get("side") == "long"
            and _money(positions[0], "qty") == str(filled_qty)
            and _money(positions[0], "cost_basis") == money_text(basis)
        )
    )
    open_orders = _orders(http)
    open_matches = (
        not open_orders
        if result["status"] in TERMINAL
        else [row.get("id") for row in open_orders] == [broker_id]
    )
    matched = (
        position_matches and open_matches and (_money(account, "cash") == cash_after)
    )
    return {
        "status": "reconciled" if matched else "account_readbacks_disagree",
        "broker_order": result,
        "activity_id": activity_id,
        "expected_cash": cash_after,
        "broker_cash": _money(account, "cash"),
        "expected_position_qty": filled_qty,
        "positions_match": position_matches,
        "open_orders_match": open_matches,
    }


def status(http: httpx.Client, ledger: SQLiteLedger, now: datetime) -> dict[str, Json]:
    events = ledger.verified_events()
    intent = _intent(events)
    if len(events) == 1:
        return thaw(events[0].payload)
    if events[1].event_type != ATTEMPTED:
        raise LedgerIntegrityError("paper submission attempt is missing")
    attempt = thaw(events[1].payload)
    approval = PaperApproval.model_validate_json(json.dumps(attempt.get("approval")))
    if approval.intent_sha256 != identity_hash(intent):
        raise LedgerIntegrityError("paper submission is missing its exact approval")
    if len(events) == 3 and events[2].event_type in {
        EXPIRED_BEFORE_POST,
        BLOCKED_BEFORE_POST,
    }:
        return thaw(events[2].payload)
    account = _object(_request(http, "GET", "/v2/account"))
    if (
        _fingerprint(account) != intent.account_fingerprint
        or _text(account, "account_number")[-4:] != intent.account_suffix
    ):
        raise ValueError("Alpaca paper credentials resolve to a different account")
    data = _lookup(http, intent)
    if data is None:
        return {
            "status": "submission_unknown"
            if len(events) == 2
            else "order_lookup_missing",
            "client_order_id": intent.client_order_id,
        }
    order = _order_readback(intent, data)
    prior = next(
        (
            event
            for event in reversed(events[2:])
            if event.event_type in {SUBMISSION, RECONCILIATION}
        ),
        None,
    )
    if prior is not None:
        old = thaw(prior.payload)
        old_order = (
            old if prior.event_type == SUBMISSION else _object(old["broker_order"])
        )
        if old_order["id"] != order["id"]:
            raise ValueError("Alpaca paper order ID has changed for the same client ID")
        if old_order["status"] in TERMINAL and any(
            old_order[field] != order[field]
            for field in ("status", "filled_qty", "filled_avg_price")
        ):
            raise ValueError("terminal Alpaca paper order evidence changed")
    if order["status"] in OPEN or order["status"] in TERMINAL:
        result = _reconcile(http, intent, order, _text(attempt, "cash"), account)
    else:
        result = {"status": "unrecognized_broker_order_state", "broker_order": order}
    if (
        prior is None
        or prior.event_type != RECONCILIATION
        or thaw(prior.payload) != result
    ):
        _record(ledger, events, intent, RECONCILIATION, now, result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m drift.paper", description=__doc__)
    parser.add_argument(
        "--state",
        default=DEFAULT_STATE,
        type=Path,
        help=f"fixed local paper journal directory ({DEFAULT_STATE})",
    )
    actions = parser.add_subparsers(dest="operation", required=True)
    build = actions.add_parser("prepare", help="bind exact read-only trial terms")
    build.add_argument("--source", required=True, type=Path)
    build.add_argument("--proposal-id", required=True, type=UUID)
    build.add_argument("--session", required=True, type=date.fromisoformat)
    build.add_argument("--limit-price", required=True)
    send = actions.add_parser(
        "dispatch", help="make one operator-approved paper submission"
    )
    send.add_argument("--approval-file", required=True, type=Path)
    actions.add_parser("status", help="read back and reconcile the trial")
    portfolio_build = actions.add_parser(
        "portfolio-prepare", help="prepare one proposed portfolio order"
    )
    portfolio_build.add_argument("--source", required=True, type=Path)
    portfolio_build.add_argument("--proposal-id", required=True, type=UUID)
    portfolio_build.add_argument("--session", required=True, type=date.fromisoformat)
    portfolio_build.add_argument("--limit-price", required=True)
    portfolio_build.add_argument("--quantity", required=True, type=int)
    portfolio_send = actions.add_parser(
        "portfolio-dispatch", help="submit one specifically approved portfolio order"
    )
    portfolio_send.add_argument("--approval-file", required=True, type=Path)
    portfolio_send.add_argument(
        "--qualify-standing",
        action="store_true",
        help="apply the standing buy checks to this exactly approved order",
    )
    actions.add_parser(
        "portfolio-standing-buy", help="submit the prepared buy under an active mandate"
    )
    portfolio_cancel = actions.add_parser(
        "portfolio-cancel", help="cancel one specifically approved open paper order"
    )
    portfolio_cancel.add_argument("--approval-file", required=True, type=Path)
    actions.add_parser("portfolio-status", help="reconcile the full paper account")
    args = parser.parse_args(argv)
    state = args.state.resolve()
    try:
        from drift.prospective.__main__ import DEFAULT_STATE as PROSPECTIVE_STATE

        if DEFAULT_STATE.is_symlink() or state != DEFAULT_STATE.resolve():
            raise ValueError("paper CLI requires its fixed private journal directory")
        if (
            args.operation in {"dispatch", "portfolio-dispatch", "portfolio-cancel"}
            and not sys.stdin.isatty()
        ):
            raise ValueError("paper dispatch requires a supervised terminal")
        if args.operation in {
            "prepare",
            "portfolio-prepare",
        } and args.source.resolve().is_relative_to(state):
            raise ValueError("the source ledger must be outside the paper state")
        whole.require_separate_state(state, PROSPECTIVE_STATE)
        if (state / ".pilot.lock").is_symlink():
            raise ValueError("paper lock must be local to its state directory")
        names = credential_names()
        if names is None:
            raise ValueError("no existing Alpaca credentials found")
        env = {**os.environ, **_dotenv(Path(".env"))}
        if args.operation == "prepare":
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
        state_stat = state.stat()
        if state_stat.st_uid != os.getuid() or state_stat.st_mode & 0o077:
            raise ValueError("paper journal directory must be private to the operator")
        with (
            pilot_lock(state),
            httpx.Client(
                trust_env=False,
                follow_redirects=False,
                transport=httpx.HTTPTransport(retries=0, trust_env=False),
                timeout=10,
                headers={
                    "APCA-API-KEY-ID": env[names[0]],
                    "APCA-API-SECRET-KEY": env[names[1]],
                    "Accept": "application/json",
                },
            ) as http,
        ):
            whole.require_separate_state(state, PROSPECTIVE_STATE)
            path = state / BOOK
            if path.is_symlink():
                raise ValueError("paper ledger must be local to its state directory")
            ledger = (
                SQLiteLedger.open_existing(path)
                if args.operation.startswith("portfolio-")
                else SQLiteLedger(path, create_schema=args.operation == "prepare")
            )
            if args.operation == "prepare":
                result = prepare(
                    http,
                    ledger,
                    source=args.source.resolve(),
                    proposal_id=args.proposal_id,
                    day=args.session,
                    limit=args.limit_price,
                    now=datetime.now(UTC),
                )
            elif args.operation == "dispatch":
                approval = PaperApproval.model_validate_json(
                    args.approval_file.read_bytes()
                )
                result = dispatch(http, ledger, approval, lambda: datetime.now(UTC))
            elif args.operation == "status":
                result = status(http, ledger, datetime.now(UTC))
            else:
                from drift import paper_portfolio

                portfolio_path = state / paper_portfolio.BOOK
                if portfolio_path.is_symlink():
                    raise ValueError(
                        "paper portfolio journal must be local to its state"
                    )
                portfolio = SQLiteLedger(
                    portfolio_path,
                    create_schema=args.operation
                    in {"portfolio-prepare", "portfolio-status"},
                )
                approval = None
                if args.operation == "portfolio-dispatch":
                    approval = PaperApproval.model_validate_json(
                        args.approval_file.read_bytes()
                    )
                cancellation = None
                if args.operation == "portfolio-cancel":
                    cancellation = paper_portfolio.CancelApproval.model_validate_json(
                        args.approval_file.read_bytes()
                    )
                result = paper_portfolio.run(
                    http,
                    ledger,
                    portfolio,
                    args.operation,
                    lambda: datetime.now(UTC),
                    source=getattr(args, "source", None),
                    proposal_id=getattr(args, "proposal_id", None),
                    day=getattr(args, "session", None),
                    limit=getattr(args, "limit_price", None),
                    quantity=getattr(args, "quantity", None),
                    approval=approval,
                    cancellation=cancellation,
                    qualify_standing=getattr(args, "qualify_standing", False),
                )
    except (OSError, ValueError, LedgerIntegrityError) as error:
        print(error, file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

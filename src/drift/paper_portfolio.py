"""Supervised Alpaca portfolio rehearsal using the preserved trial as its anchor."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx

from drift import paper, paper_standing
from drift.domain.common import FrozenModel, NonBlankStr, SHA256Hash, UTCDateTime
from drift.domain.evaluator_portfolio import PortfolioFillV1, decimal_context
from drift.domain.events import AuditEvent
from drift.errors import CanonicalSerializationError
from drift.evaluator.portfolio import PortfolioAccountingKernel, initial_portfolio_state
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    Json,
    _admission,
    identity_hash,
    model_json,
    simulation_clock,
    simulation_session_key,
    thaw,
)
from drift.manager.decide import fill_limit_reasons
from drift.manager.models import SimulationMandate, money_text, parse_money
from drift.serialization.canonical import canonical_json

BOOK = "paper-portfolio.sqlite"
SETTLED = "paper.portfolio_settled"
OBSERVED = "paper.portfolio_order_observed"
ACTIVITIES_OBSERVED = "paper.portfolio_activities_observed"
CANCEL_ATTEMPT = "paper.portfolio_cancel_attempt"
SYMBOLS = ("AAPL", "MSFT", "SPY", "XOM")
CAPITAL = Decimal("3000")
MAX_GROSS = Decimal("1800")
MAX_POSITION = Decimal("900")
MAX_ORDER = Decimal("900")
MAX_LOSS = Decimal("150")


class CancelApproval(FrozenModel):
    decision: Literal["approve_cancel_order"]
    intent_sha256: SHA256Hash
    broker_order_id: UUID
    approved_by: NonBlankStr
    approved_at: UTCDateTime
    owner_reply_sha256: SHA256Hash


@dataclass
class Order:
    intent: paper.PaperIntent
    prepared: AuditEvent
    attempt: AuditEvent | None = None
    observed: dict[str, Json] | None = None
    terminal: AuditEvent | None = None
    expired_before_post: bool = False
    cancel_approval: CancelApproval | None = None

    @property
    def unresolved(self) -> bool:
        return (
            self.attempt is not None
            and self.terminal is None
            and not self.expired_before_post
        )


@dataclass
class Account:
    snapshot: dict[str, Json]
    cash: Decimal
    buying_power: Decimal
    sleeve_cash: Decimal
    lots: dict[str, int]
    bases: dict[str, Decimal]
    exposures: dict[str, Decimal]
    instruments: dict[UUID, paper.PaperIntent]
    sleeve_equity: Decimal
    unresolved: list[str]
    active: list[str]


def _qualifying_buy(order: Order) -> tuple[AuditEvent, str] | None:
    body = thaw(order.attempt.payload) if order.attempt is not None else {}
    receipt = body.get("standing_evidence")
    book_id = receipt.get("prospective_book_id") if isinstance(receipt, dict) else None
    if (
        order.intent.side == "buy"
        and order.attempt is not None
        and order.terminal is not None
        and isinstance(book_id, str)
        and paper._object(body["approval"]).get("decision") == "approve_one_order"
        and thaw(order.terminal.payload)["fills"]
    ):
        return order.terminal, book_id
    return None


def _matches_qualification(orders: list[Order], mandate: paper.StandingMandate) -> bool:
    for order in orders:
        if (qualification := _qualifying_buy(order)) is not None:
            event, book_id = qualification
            if (
                event.event_hash == mandate.qualifying_buy_sha256
                and event.timestamp <= mandate.approved_at
                and book_id == str(mandate.prospective_book_id)
            ):
                return True
    return False


def _buy_attempted_on(orders: list[Order], day: date) -> bool:
    return any(
        order.intent.side == "buy"
        and order.intent.session.local_date == day
        and order.attempt is not None
        for order in orders
    )


def _require_order_progress(
    previous: dict[str, Json] | None, observed: dict[str, Json]
) -> None:
    if previous is None:
        return
    if observed["id"] != previous["id"]:
        raise ValueError("paper broker order identity changed")
    prior_filled = parse_money(paper._text(previous, "filled_qty"))
    filled = parse_money(paper._text(observed, "filled_qty"))
    if (
        observed["created_at"] != previous["created_at"]
        or paper._timestamp(observed, "updated_at")
        < paper._timestamp(previous, "updated_at")
        or filled < prior_filled
        or (
            filled == prior_filled
            and observed["filled_avg_price"] != previous["filled_avg_price"]
        )
        or (
            previous["status"] in paper.TERMINAL
            and observed["status"] != previous["status"]
        )
    ):
        raise ValueError("paper broker order evidence regressed")


def _journal(
    events: tuple[AuditEvent, ...], anchor_id: UUID
) -> tuple[list[Order], dict[str, dict[str, Json]]]:
    orders: list[Order] = []
    prior_ids: set[str] = set()
    observed_activities: dict[str, dict[str, Json]] = {}
    for event in events:
        if event.event_type == ACTIVITIES_OBSERVED:
            if event.entity_id != anchor_id:
                raise ValueError(
                    "paper activity observation is bound to another account"
                )
            for row in paper._rows(thaw(event.payload)["activities"]):
                key = paper._text(row, "id")
                if key in observed_activities:
                    raise ValueError(
                        "paper journal contains a duplicate activity observation"
                    )
                observed_activities[key] = row
        elif event.event_type == paper.PREPARED:
            intent = paper._prepared_intent(event)
            if (
                intent.client_order_id in prior_ids
                or (orders and orders[-1].unresolved)
                or (
                    orders
                    and orders[-1].attempt is None
                    and event.timestamp < orders[-1].intent.session.closed_at
                )
            ):
                raise ValueError("paper journal has overlapping or duplicate orders")
            prior_ids.add(intent.client_order_id)
            orders.append(Order(intent, event))
        elif not orders or event.entity_id != orders[-1].prepared.entity_id:
            raise ValueError("paper journal evidence has no matching prepared order")
        else:
            order = orders[-1]
            if event.event_type == paper.ATTEMPTED and order.attempt is None:
                body = thaw(event.payload)
                raw = paper._object(body["approval"])
                if raw.get("decision") == "approve_30_day_paper_buys_v1":
                    standing = paper.StandingMandate.model_validate_json(
                        json.dumps(raw)
                    )
                    standing.require_active(event.timestamp)
                    receipt = body.get("standing_evidence")
                    if (
                        order.intent.side != "buy"
                        or order.intent.account_fingerprint
                        != standing.account_fingerprint
                        or order.prepared.timestamp < standing.approved_at
                        or not isinstance(receipt, dict)
                        or receipt.get("prospective_book_id")
                        != str(standing.prospective_book_id)
                        or _buy_attempted_on(
                            orders[:-1], order.intent.session.local_date
                        )
                        or not _matches_qualification(orders[:-1], standing)
                    ):
                        raise ValueError(
                            "paper attempt does not have standing buy authority"
                        )
                else:
                    approval = paper.PaperApproval.model_validate_json(json.dumps(raw))
                    if approval.intent_sha256 != identity_hash(order.intent):
                        raise ValueError(
                            "paper attempt does not have its exact approval"
                        )
                order.attempt = event
            elif (
                event.event_type
                in {paper.EXPIRED_BEFORE_POST, paper.BLOCKED_BEFORE_POST}
                and order.unresolved
                and order.observed is None
                and order.cancel_approval is None
            ):
                order.expired_before_post = True
            elif (
                event.event_type == CANCEL_ATTEMPT
                and order.unresolved
                and order.cancel_approval is None
            ):
                cancel = CancelApproval.model_validate_json(
                    json.dumps(thaw(event.payload))
                )
                if cancel.intent_sha256 != identity_hash(order.intent):
                    raise ValueError(
                        "paper cancellation has no matching order approval"
                    )
                order.cancel_approval = cancel
            elif order.unresolved and (
                event.event_type == OBSERVED
                or (event.event_type == paper.SUBMISSION and order.observed is None)
            ):
                observed = thaw(event.payload)
                if observed.get("client_order_id") != order.intent.client_order_id:
                    raise ValueError(
                        "paper submission receipt has a different client order ID"
                    )
                _require_order_progress(order.observed, observed)
                order.observed = observed
            elif event.event_type == SETTLED and order.unresolved:
                order.terminal = event
            else:
                raise ValueError("paper journal has an invalid order transition")
    return orders, observed_activities


def _anchor(
    trial: tuple[AuditEvent, ...],
) -> tuple[paper.PaperIntent, dict[str, Json], Decimal]:
    intent = paper._intent(trial)
    if (
        intent.instrument.symbol != "XOM"
        or len(trial) < 3
        or trial[1].event_type != paper.ATTEMPTED
    ):
        raise ValueError("paper portfolio needs the completed supervised XOM trial")
    attempt = thaw(trial[1].payload)
    approval = paper.PaperApproval.model_validate_json(json.dumps(attempt["approval"]))
    if approval.intent_sha256 != identity_hash(intent):
        raise ValueError("paper trial anchor lacks its exact approval")
    for event in trial[2:]:
        if event.event_type != paper.RECONCILIATION:
            continue
        receipt = thaw(event.payload)
        order = paper._object(receipt["broker_order"])
        if receipt["status"] == "reconciled" and order["status"] == "filled":
            return intent, receipt, parse_money(paper._text(attempt, "cash"))
    raise ValueError("paper portfolio needs a reconciled trial fill")


def _activities(
    http: httpx.Client,
    anchor: paper.PaperIntent,
    anchor_activity_id: str,
    observed: dict[str, dict[str, Json]],
    ledger: SQLiteLedger,
    events: tuple[AuditEvent, ...],
    now: datetime,
) -> tuple[dict[str, list[dict[str, Json]]], tuple[AuditEvent, ...]]:
    params = {
        "after": anchor.session.opened_at.isoformat(),
        "direction": "asc",
        "page_size": "100",
    }
    groups: dict[str, list[dict[str, Json]]] = defaultdict(list)
    seen: set[str] = set()
    while True:
        page = paper._request(http, "GET", "/v2/account/activities", params=params)
        if not isinstance(page, list):
            raise ValueError("paper account activity page has an unexpected shape")
        rows = [row for row in page if isinstance(row, dict)]
        new: dict[str, dict[str, Json]] = {}
        malformed = len(rows) != len(page)
        for row in rows:
            key = row.get("id")
            if (
                isinstance(key, str)
                and key
                and key not in observed
                and key != anchor_activity_id
            ):
                try:
                    canonical_json(row)
                except CanonicalSerializationError, UnicodeEncodeError, RecursionError:
                    malformed = True
                    continue
                new.setdefault(key, row)
        if new:
            observation = paper._record(
                ledger,
                events,
                anchor,
                ACTIVITIES_OBSERVED,
                now,
                {"activities": list(new.values())},
            )
            events = (*events, observation)
            observed.update(new)
        if malformed:
            raise ValueError("paper account activity page has an unexpected row")
        for row in rows:
            activity_id = paper._text(row, "id")
            if activity_id in seen:
                raise ValueError("paper account activity pagination repeated an ID")
            seen.add(activity_id)
            if activity_id in observed and observed[activity_id] != row:
                raise ValueError("paper account activity regressed")
            if row.get("activity_type") != "FILL":
                raise ValueError(
                    "paper account has non-fill activity requiring reconciliation"
                )
            groups[paper._text(row, "order_id")].append(row)
        if len(rows) < 100:
            if observed.keys() - seen:
                raise ValueError("paper account activity regressed")
            return groups, events
        params["page_token"] = paper._text(rows[-1], "id")


def _replay_fills(
    kernel: PortfolioAccountingKernel,
    intent: paper.PaperIntent,
    readback: dict[str, Json],
    fills: list[dict[str, Json]],
) -> tuple[int, Decimal]:
    total = 0
    notional = Decimal(0)
    with decimal_context():
        for row in fills:
            quantity = parse_money(paper._money(row, "qty"))
            price = paper._money(row, "price")
            observed = paper._timestamp(row, "transaction_time")
            if (
                quantity <= 0
                or quantity != quantity.to_integral_value()
                or parse_money(price) <= 0
                or not paper._at_limit(intent, price)
                or row.get("side") != intent.side
                or row.get("symbol") != intent.instrument.symbol
                or not intent.session.opened_at <= observed < intent.session.closed_at
                or observed < paper._timestamp(readback, "created_at")
            ):
                raise ValueError("paper account fill differs from the approved terms")
            total += int(quantity)
            notional += quantity * parse_money(price)
            kernel.apply_fill(
                PortfolioFillV1(
                    security_id=intent.instrument.security_id,
                    side=intent.side,
                    quantity=int(quantity),
                    fill_price=parse_money(price),
                )
            )
    if total > intent.quantity:
        raise ValueError("paper account fills exceed the approved quantity")
    return total, notional


def _require_fill_totals(
    readback: dict[str, Json], total: int, notional: Decimal
) -> None:
    with decimal_context():
        if total != int(paper._text(readback, "filled_qty")):
            raise ValueError("paper account fill activity and order quantity disagree")
        if total:
            average = parse_money(paper._text(readback, "filled_avg_price"))
            if abs(notional / total - average) > Decimal("0.0001"):
                raise ValueError(
                    "paper account fill activity and order average disagree"
                )


def _require_instrument_identity(
    instruments: dict[UUID, paper.PaperIntent], intent: paper.PaperIntent
) -> None:
    for known in instruments.values():
        same_id = known.instrument.security_id == intent.instrument.security_id
        same_asset = known.asset_id == intent.asset_id
        same_symbol = known.instrument.symbol == intent.instrument.symbol
        if (same_id or same_asset or same_symbol) and not (
            same_id and same_asset and same_symbol
        ):
            raise ValueError("paper sleeve has a conflicting instrument identity")


def _require_broker_identity(
    order: Order,
    readback: dict[str, Json],
    earliest: datetime,
    seen_ids: set[str],
) -> str:
    broker_id = paper._text(readback, "id")
    if broker_id in seen_ids or (
        order.cancel_approval is not None
        and broker_id != str(order.cancel_approval.broker_order_id)
    ):
        raise ValueError("paper broker order identity changed")
    if paper._timestamp(readback, "created_at") < earliest:
        raise ValueError("paper broker order predates the recorded attempt")
    return broker_id


def _position_marks(
    http: httpx.Client, lots: dict[str, int], assets: dict[str, UUID]
) -> tuple[dict[str, Decimal], dict[str, Json]]:
    values: dict[str, Decimal] = {}
    broker_bases: dict[str, Json] = {}
    for row in paper._positions(http):
        symbol = paper._text(row, "symbol")
        if (
            symbol in values
            or symbol not in lots
            or row.get("side") != "long"
            or UUID(paper._text(row, "asset_id")) != assets[symbol]
            or parse_money(paper._money(row, "qty")) != lots[symbol]
        ):
            raise ValueError("paper account positions differ from replayed activity")
        values[symbol] = parse_money(paper._money(row, "market_value"))
        broker_bases[symbol] = paper._money(row, "cost_basis")
        if values[symbol] <= 0:
            raise ValueError("paper account has an unavailable market value")
    if values.keys() != lots.keys():
        raise ValueError("paper account is missing a replayed position")
    return values, broker_bases


def _snapshot(
    http: httpx.Client,
    trial: tuple[AuditEvent, ...],
    events: tuple[AuditEvent, ...],
    ledger: SQLiteLedger,
    now: datetime,
) -> Account:
    anchor, receipt, initial_cash = _anchor(trial)
    anchor_readback = paper._object(receipt["broker_order"])
    account = paper._active_account(http)
    orders, observed_activities = _journal(events, trial[0].entity_id)
    for intent in (anchor, *(row.intent for row in orders)):
        if (
            paper._fingerprint(account) != intent.account_fingerprint
            or paper._text(account, "account_number")[-4:] != intent.account_suffix
        ):
            raise ValueError("paper credentials resolve to a different account")
    kernel = PortfolioAccountingKernel(
        initial_portfolio_state(
            session_key=simulation_session_key(anchor.session.local_date),
            initial_cash=initial_cash,
            admission=_admission(identity_hash(anchor)),
        ),
        session_clock=simulation_clock(
            tuple(
                {
                    intent.session.local_date: intent.session
                    for intent in (anchor, *(row.intent for row in orders))
                }.values()
            )
        ),
        cent_basis_allocation=True,
    )
    anchor_id = paper._text(anchor_readback, "id")
    anchor_activity_id = paper._text(receipt, "activity_id")
    activities, events = _activities(
        http, anchor, anchor_activity_id, observed_activities, ledger, events, now
    )
    anchor_fills = activities.pop(anchor_id, [])
    if [row.get("id") for row in anchor_fills] != [anchor_activity_id]:
        raise ValueError("paper trial fill identity changed")
    _require_fill_totals(
        anchor_readback, *_replay_fills(kernel, anchor, anchor_readback, anchor_fills)
    )
    instruments = {anchor.instrument.security_id: anchor}
    seen_broker_ids = {anchor_id}
    unresolved: list[str] = []
    active: list[str] = []
    pending_buys: dict[str, Decimal] = {}
    last_status: Json = None
    open_order: dict[str, Json] | None = None
    terminal_pending: tuple[paper.PaperIntent, dict[str, Json]] | None = None
    for order in orders:
        intent = order.intent
        _require_instrument_identity(instruments, intent)
        instruments.setdefault(intent.instrument.security_id, intent)
        if order.attempt is None or order.expired_before_post:
            continue
        earliest = paper._timestamp(thaw(order.attempt.payload), "broker_clock_at")
        data = paper._lookup(http, intent)
        readback = paper._order_readback(intent, data) if data is not None else None
        if readback is not None:
            _require_broker_identity(order, readback, earliest, seen_broker_ids)
            _require_order_progress(order.observed, readback)
        if (
            readback is not None
            and order.terminal is None
            and readback != order.observed
        ):
            observation = paper._record(ledger, events, intent, OBSERVED, now, readback)
            events = (*events, observation)

        reference = order.observed if readback is None else readback
        fills: list[dict[str, Json]] = []
        totals = (0, Decimal(0))
        broker_id = ""
        if reference is not None:
            broker_id = _require_broker_identity(
                order, reference, earliest, seen_broker_ids
            )
            seen_broker_ids.add(broker_id)
            fills = activities.pop(broker_id, [])
            totals = _replay_fills(kernel, intent, reference, fills)
        if readback is None:
            last_status = "submission_unknown"
            if order.terminal is not None:
                raise ValueError(
                    "a previously reconciled paper order no longer resolves"
                )
            unresolved.append(intent.client_order_id)
            if intent.side == "buy":
                with decimal_context():
                    pending_buys[intent.instrument.symbol] = (
                        intent.quantity - totals[0]
                    ) * parse_money(intent.limit_price)
            continue
        last_status = readback["status"]
        _require_fill_totals(readback, *totals)
        if intent.side == "buy" and last_status not in paper.TERMINAL:
            with decimal_context():
                remaining = intent.quantity - parse_money(
                    paper._text(readback, "filled_qty")
                )
                pending_buys[intent.instrument.symbol] = remaining * parse_money(
                    intent.limit_price
                )
        if order.terminal is not None:
            if thaw(order.terminal.payload) != {
                "order": readback,
                "fills": list(fills),
            }:
                raise ValueError("reconciled terminal paper evidence changed")
        elif readback["status"] in paper.OPEN:
            active.append(broker_id)
            open_order = {
                **readback,
                **intent.order(),
                "intent_sha256": identity_hash(intent),
                "cancel_attempt_recorded": order.cancel_approval is not None,
            }
        elif readback["status"] in paper.TERMINAL:
            evidence: dict[str, Json] = {"order": readback, "fills": list(fills)}
            terminal_pending = intent, evidence
        else:
            unresolved.append(intent.client_order_id)
    if activities:
        raise ValueError("paper account contains fills outside this journal")
    if sorted(active) != sorted(paper._text(row, "id") for row in paper._orders(http)):
        raise ValueError("paper account has missing or untracked open orders")
    cash = kernel.state.cash_balance
    if cash != parse_money(paper._money(account, "cash")):
        raise ValueError("paper account cash differs from replayed activity")
    lots: dict[str, int] = {}
    bases: dict[str, Decimal] = {}
    assets: dict[str, UUID] = {}
    for holding in kernel.state.holdings:
        intent = instruments[holding.security_id]
        symbol = intent.instrument.symbol
        if symbol in lots or holding.cost_basis is None:
            raise ValueError(
                "paper holdings have ambiguous instrument identity or basis"
            )
        lots[symbol] = holding.quantity
        bases[symbol] = holding.cost_basis
        assets[symbol] = intent.asset_id
    values, broker_bases = _position_marks(http, lots, assets)
    if terminal_pending is not None:
        intent, evidence = terminal_pending
        paper._record(ledger, events, intent, SETTLED, now, evidence)
    with decimal_context():
        sleeve_cash = CAPITAL + cash - initial_cash
        equity = sleeve_cash + sum(values.values())
        exposures = {
            symbol: max(bases[symbol], value) for symbol, value in values.items()
        }
        for symbol, reserved in pending_buys.items():
            exposures[symbol] = exposures.get(symbol, Decimal(0)) + reserved
        pending_notional = sum(pending_buys.values(), Decimal(0))
        gross = sum(exposures.values(), Decimal(0))
    alerts: list[Json] = []
    if equity <= CAPITAL - MAX_LOSS:
        alerts.append("paper sleeve drawdown limit reached")
    if gross > MAX_GROSS or any(value > MAX_POSITION for value in exposures.values()):
        alerts.append("marked exposure exceeds the paper sleeve limit")
    pending = orders[-1] if orders and orders[-1].attempt is None else None
    return Account(
        {
            "status": "submission_unknown"
            if unresolved
            else ("reconciled_open_order" if active else "reconciled_idle"),
            "cash": money_text(cash),
            "sleeve_cash": money_text(sleeve_cash),
            "pending_buy_notional": money_text(pending_notional),
            "gross_exposure_with_pending_buys": money_text(gross),
            "holdings": {symbol: qty for symbol, qty in lots.items()},
            "drift_basis": {
                symbol: money_text(basis) for symbol, basis in bases.items()
            },
            "broker_basis": broker_bases,
            "open_order_count": len(active),
            "open_order": open_order,
            "prepared_order": thaw(pending.prepared.payload) if pending else None,
            "risk_alerts": alerts,
            "unknown_client_order_ids": list(unresolved),
            "sleeve_equity": money_text(equity),
            "last_broker_status": last_status,
        },
        cash,
        parse_money(paper._money(account, "buying_power")),
        sleeve_cash,
        lots,
        bases,
        exposures,
        instruments,
        equity,
        unresolved,
        active,
    )


def _risk(
    http: httpx.Client,
    intent: paper.PaperIntent,
    account: Account,
    *,
    all_positions: bool = False,
) -> None:
    if account.unresolved or account.active:
        raise ValueError(
            "paper account must reconcile with no active or unknown outcome"
        )
    _require_instrument_identity(account.instruments, intent)
    symbol = intent.instrument.symbol
    price = parse_money(intent.limit_price)
    with decimal_context():
        notional = price * intent.quantity
        if symbol not in SYMBOLS or account.lots.keys() - set(SYMBOLS):
            raise ValueError("paper instrument is outside the sleeve")
        if notional > MAX_ORDER:
            raise ValueError("paper sleeve order cap exceeded")
        if intent.side == "buy" and notional > account.buying_power:
            raise ValueError("paper account buying power is below the order limit")
        if intent.side == "buy" and (
            account.sleeve_equity <= CAPITAL - MAX_LOSS
            or sum(account.exposures.values()) + notional > MAX_GROSS
            or account.exposures.get(symbol, Decimal(0)) + notional > MAX_POSITION
            or (
                all_positions
                and any(value > MAX_POSITION for value in account.exposures.values())
            )
            or notional > min(account.sleeve_cash, account.cash)
        ):
            raise ValueError(
                "paper sleeve loss, exposure or available cash limit exceeded"
            )
    mandate = SimulationMandate.model_validate(
        {
            **intent.mandate.model_dump(),
            "fill_fee": "0",
            "min_cash_after": "0",
            "max_position_notional_fraction": "1",
        }
    )
    reasons = fill_limit_reasons(
        action=intent.side,
        symbol=symbol,
        quantity=intent.quantity,
        fill_price=intent.limit_price,
        mandate=mandate,
        cash=account.sleeve_cash,
        cost_basis_by_symbol=account.bases,
        quantity_by_symbol=account.lots,
    )
    if reasons:
        raise ValueError("; ".join(reasons))
    if paper._lookup(http, intent) is not None:
        raise ValueError("paper client order ID already exists at the broker")


def run(
    http: httpx.Client,
    trial_ledger: SQLiteLedger,
    ledger: SQLiteLedger,
    operation: str,
    clock: Callable[[], datetime],
    *,
    source: Path | None = None,
    proposal_id: UUID | None = None,
    day: date | None = None,
    limit: str | None = None,
    quantity: int | None = None,
    approval: paper.PaperApproval | None = None,
    cancellation: CancelApproval | None = None,
    qualify_standing: bool = False,
) -> dict[str, Json]:
    trial = trial_ledger.verified_events()
    events = ledger.verified_events()
    now = clock()
    standing = None
    if operation == "portfolio-standing-buy":
        paper._require_owner_running(ledger.path.parent)
        standing = paper_standing.load_mandate(ledger.path.parent, now)
    account = _snapshot(http, trial, events, ledger, now)
    events = ledger.verified_events()
    orders, _ = _journal(events, trial[0].entity_id)
    if operation == "portfolio-status":
        for order in reversed(orders):
            if (qualifying := _qualifying_buy(order)) is not None:
                terminal, book_id = qualifying
                account.snapshot["standing_qualifying_buy_sha256"] = terminal.event_hash
                account.snapshot["standing_qualifying_book_id"] = book_id
                break
        return account.snapshot
    pending = orders[-1] if orders and orders[-1].attempt is None else None
    if operation == "portfolio-cancel":
        if not orders or cancellation is None or account.unresolved:
            raise ValueError("paper cancellation requires a known open journal order")
        order = orders[-1]
        broker_id = str(cancellation.broker_order_id)
        if (
            account.active != [broker_id]
            or order.attempt is None
            or order.cancel_approval is not None
            or cancellation.intent_sha256 != identity_hash(order.intent)
            or not order.attempt.timestamp <= cancellation.approved_at <= now
        ):
            raise ValueError(
                "paper cancellation needs fresh approval for the open order"
            )
        paper._record(
            ledger,
            events,
            order.intent,
            CANCEL_ATTEMPT,
            now,
            paper._object(model_json(cancellation)),
        )
        try:
            paper._request(http, "DELETE", f"/v2/orders/{broker_id}")
        except ValueError as error:
            raise ValueError(
                f"paper cancellation unconfirmed; use portfolio-status: {error}"
            ) from None
        return {"status": "cancel_requested", "broker_order_id": broker_id}
    if operation == "portfolio-prepare":
        assert source is not None and proposal_id is not None
        assert day is not None and limit is not None and quantity is not None
        if pending is not None and now < pending.intent.session.closed_at:
            raise ValueError(
                "a prepared paper order still has an active approval window"
            )
        intent, _ = paper._build_intent(
            http,
            source,
            proposal_id,
            day,
            limit,
            now,
            quantity=quantity,
        )
        if intent.account_fingerprint != paper._intent(trial).account_fingerprint:
            raise ValueError("paper account changed during preparation")
        if any(row.intent.client_order_id == intent.client_order_id for row in orders):
            raise ValueError("this paper proposal already has a journal entry")
        _risk(http, intent, account)
        return paper._save_intent(ledger, events, intent, now)
    if pending is None or (standing is None and approval is None):
        raise ValueError("no unattempted prepared paper order with owner approval")
    intent = pending.intent
    if standing is not None:
        if (
            intent.side != "buy"
            or intent.account_fingerprint != standing.account_fingerprint
            or pending.prepared.timestamp < standing.approved_at
        ):
            raise ValueError("the prepared order is outside standing buy authority")
        if not _matches_qualification(orders, standing):
            raise ValueError(
                "standing authority needs a reconciled supervised sleeve buy "
                "for this book"
            )
        authority: paper.PaperApproval | paper.StandingMandate = standing
    else:
        assert approval is not None
        if (
            approval.intent_sha256 != identity_hash(intent)
            or approval.approved_at < pending.prepared.timestamp
        ):
            raise ValueError(
                "a fresh owner approval must match the exact prepared order"
            )
        authority = approval
    gated = standing is not None or qualify_standing
    if gated and _buy_attempted_on(orders, intent.session.local_date):
        raise ValueError("the session already has a paper sleeve buy attempt")
    if paper._asset(http, intent.instrument.symbol) != intent.asset_id:
        raise ValueError("Alpaca paper asset differs from the approved asset")
    _risk(http, intent, account, all_positions=gated)
    now, broker_clock_at = paper._verify_dispatch_window(http, intent, authority, clock)
    evidence, recheck_thesis = (
        paper_standing.check_dispatch(http, ledger.path.parent, intent, standing, clock)
        if gated
        else (None, None)
    )

    def recheck() -> None:
        assert recheck_thesis is not None
        current = paper._active_account(http)
        if (
            paper._fingerprint(current) != intent.account_fingerprint
            or parse_money(paper._money(current, "cash")) != account.cash
            or paper._orders(http)
        ):
            raise ValueError("standing paper broker state changed before dispatch")
        assets = {
            prior.instrument.symbol: prior.asset_id
            for prior in account.instruments.values()
        }
        values, _ = _position_marks(http, account.lots, assets)
        with decimal_context():
            refreshed = replace(
                account,
                buying_power=parse_money(paper._money(current, "buying_power")),
                sleeve_equity=account.sleeve_cash + sum(values.values()),
                exposures={
                    symbol: max(account.bases[symbol], value)
                    for symbol, value in values.items()
                },
            )
        _risk(http, intent, refreshed, all_positions=True)
        recheck_thesis()

    if gated:
        now = clock()
    return paper._submit(
        http,
        ledger,
        events,
        intent,
        authority,
        money_text(account.cash),
        now,
        clock,
        broker_clock_at=broker_clock_at,
        status_command="portfolio-status",
        standing_evidence=evidence,
        recheck=recheck if recheck_thesis is not None else None,
    )

"""Exploratory study fill accounting with caller-supplied, untrusted data.

No broker, model or provider is called. This is not a matched-study result:
source origin, retention rights, coverage, earliest price, corporate actions,
clock and execution are not established by these functions.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

from drift.domain.evaluator_portfolio import PortfolioStateV2
from drift.domain.events import AuditEvent
from drift.information.decision import _book
from drift.information.study_receipts import quote_from_trade_receipt
from drift.manager.book import (
    FILL,
    INFORMATION_COST_CONFIG,
    Json,
    advance_dates,
    append_manager_event,
    apply_fill_json,
    packet_through,
    replay,
    security_for,
    session_for,
    simulation_session_key,
    take_snapshot,
    thaw,
)
from drift.manager.models import (
    CENT_BASIS_ALLOCATION,
    INFORMATION_POST_CLOSE,
    InvestmentProposal,
    ResearchPacket,
    SimulationMandate,
)
from drift.manager.service import (
    _events_through,
    _invalidated_executions,
    _pending_executions,
    _provisional_study_fill_issue,
    _require_study_isolation,
    _split_dates,
    _study_review_session,
    _unadjusted_split_holdings,
)
from drift.prospective.config import NY
from drift.prospective.trade_identity import normalize_trade_id


def _require_exact_fill_accounting(
    before: PortfolioStateV2,
    after: PortfolioStateV2,
    *,
    security_id: UUID,
    side: Literal["buy", "sell"],
    quantity: int,
    price: str,
    fee: str,
    cent_basis: bool,
) -> None:
    """Check exact cash, basis and realized P&L before appending a fill."""
    old = next(
        (item for item in before.holdings if item.security_id == security_id), None
    )
    new = next(
        (item for item in after.holdings if item.security_id == security_id), None
    )
    old_qty = old.quantity if old is not None else 0
    old_basis = old.cost_basis if old is not None else Decimal(0)
    if old_basis is None or (new is not None and new.cost_basis is None):
        raise ValueError("fill accounting requires exact known basis")
    new_basis = new.cost_basis if new is not None else Decimal(0)
    assert new_basis is not None
    gross = Fraction(Decimal(price)) * quantity
    cost = Fraction(Decimal(fee))
    expected_cash = Fraction(before.cash_balance)
    expected_gross = Fraction(before.realized_gross_pnl)
    expected_net = Fraction(before.realized_net_pnl)
    if side == "buy":
        expected_cash -= gross + cost
        expected_basis = Fraction(old_basis) + gross + cost
        expected_qty = old_qty + quantity
    else:
        if old is None or quantity > old_qty:
            raise ValueError("fill accounting requires existing shares")
        if cent_basis and quantity < old_qty:
            cents = Fraction(old_basis) * quantity * 100 / old_qty
            whole, remainder = divmod(cents.numerator, cents.denominator)
            if remainder * 2 > cents.denominator or (
                remainder * 2 == cents.denominator and whole % 2
            ):
                whole += 1
            released = Fraction(whole, 100)
        else:
            released = Fraction(old_basis) * quantity / old_qty
        expected_cash += gross - cost
        expected_basis = Fraction(old_basis) - released
        expected_qty = old_qty - quantity
        expected_gross += gross - released
        expected_net += gross - released - cost
    if (
        Fraction(after.cash_balance) != expected_cash
        or Fraction(after.cumulative_transaction_costs)
        != Fraction(before.cumulative_transaction_costs) + cost
        or Fraction(new_basis) != expected_basis
        or (new.quantity if new is not None else 0) != expected_qty
        or Fraction(after.realized_gross_pnl) != expected_gross
        or Fraction(after.realized_net_pnl) != expected_net
        or tuple(item for item in before.holdings if item.security_id != security_id)
        != tuple(item for item in after.holdings if item.security_id != security_id)
        or before.pending_cash_claims != after.pending_cash_claims
        or before.settled_claim_ids != after.settled_claim_ids
    ):
        raise ValueError("provisional fill accounting is not exact")


def configure_exploratory_costs(
    book_path: Path,
    *,
    basis_points: int,
    feed: Literal["iex", "sip"],
    configured_at: datetime,
) -> dict[str, object]:
    """Write a fixed local cost scenario before any review or later ledger event."""
    if type(basis_points) is not int or basis_points not in (0, 10, 25):
        raise ValueError("unsupported cost scenario")
    if feed not in ("iex", "sip"):
        raise ValueError("unsupported trade feed")
    if configured_at.tzinfo is None or configured_at.utcoffset() is None:
        raise ValueError("timezone-aware configuration time required")
    configured_at = configured_at.astimezone(UTC)
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, _, _, book_id, _ = replay(events)
    _require_study_isolation(mandate, ledger.path)
    if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
        raise ValueError("isolated study mandate required")
    if len(events) != 1:
        raise ValueError("cost scenario must be set before other book activity")
    cutoff = datetime.combine(packet.sessions[0].local_date, time(22), tzinfo=UTC)
    if (
        _study_review_session(packet, mandate, cutoff, ledger.path) is None
        or not events[0].timestamp < configured_at < cutoff
    ):
        raise ValueError("configuration must precede the first study cutoff")
    event = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=INFORMATION_COST_CONFIG,
        dedup_key="information-cost-config",
        timestamp=configured_at,
        payload={
            "basis_points": basis_points,
            "feed": feed,
            "flat_fee": "1",
            "mode": "exploratory_unverified",
            "limitations": [
                "Caller-supplied clock; no protocol freeze or source authentication.",
                "This ledger is not a matched or prospective study result.",
            ],
        },
        expected_previous_hash=events[-1].event_hash,
    )
    replay(ledger.verified_events())
    return {"status": "configured_provisional", "config_hash": event.event_hash}


def _cost_profile(
    events: tuple[AuditEvent, ...],
    packet: ResearchPacket,
    mandate: SimulationMandate,
    book_path: Path,
) -> tuple[int, str]:
    """Read a single fixed profile from the position immediately after opening."""
    configs = [event for event in events if event.event_type == INFORMATION_COST_CONFIG]
    if len(configs) != 1 or len(events) < 2 or events[1] != configs[0]:
        raise ValueError("one prior fixed cost configuration is required")
    event = configs[0]
    cutoff = datetime.combine(packet.sessions[0].local_date, time(22), tzinfo=UTC)
    payload = thaw(event.payload)
    bps, feed = payload.get("basis_points"), payload.get("feed")
    if (
        event.deduplication_key != "information-cost-config"
        or _study_review_session(packet, mandate, cutoff, book_path) is None
        or not events[0].timestamp < event.timestamp < cutoff
        or any(later.timestamp <= event.timestamp for later in events[2:])
        or type(bps) is not int
        or bps not in (0, 10, 25)
        or feed not in ("iex", "sip")
        or payload.get("flat_fee") != "1"
        or payload.get("mode") != "exploratory_unverified"
    ):
        raise ValueError("invalid fixed cost configuration")
    return bps, feed


def record_exploratory_fill(
    book_path: Path,
    proposal_id: UUID,
    evidence_id: str,
    *,
    body: bytes,
    received_at: datetime,
    recorded_at: datetime,
) -> dict[str, object]:
    """Record one provisional simulated fill, never a broker order or study result."""
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise ValueError("timezone-aware recording time required")
    recorded_at = recorded_at.astimezone(UTC)
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, _, _, book_id, kernel = replay(events)
    _require_study_isolation(mandate, ledger.path)
    if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
        raise ValueError("isolated study mandate required")
    if recorded_at <= max(event.timestamp for event in events):
        raise ValueError("fill recording time must follow all ledger activity")
    bps, feed = _cost_profile(events, packet, mandate, ledger.path)
    packet = packet_through(events, until=recorded_at)
    if _invalidated_executions(
        packet, events, recorded_at
    ) or _provisional_study_fill_issue(packet, events, recorded_at):
        raise ValueError("a prior provisional fill was invalidated")
    if _unadjusted_split_holdings(packet, events, kernel, recorded_at):
        raise ValueError("provisional holdings have an unadjusted split")
    quote = quote_from_trade_receipt(
        book_path,
        proposal_id,
        evidence_id,
        recorded_at,
        bps,
        body=body,
        received_at=received_at,
        feed=cast(Literal["iex", "sip"], feed),
    )
    if quote["book_head"] != events[-1].event_hash:
        raise ValueError("book changed before provisional fill")
    decision_at, review_cutoff = quote.get("decision_at"), quote.get("review_cutoff")
    if (
        not isinstance(decision_at, str)
        or not isinstance(review_cutoff, str)
        or datetime.fromisoformat(decision_at) <= datetime.fromisoformat(review_cutoff)
    ):
        raise ValueError("a reserved scripted decision is required")
    pending, used = _pending_executions(events, recorded_at)
    if len(pending) != 1 or pending[0].proposal_id != str(proposal_id):
        raise ValueError("exactly one matching pending decision is required")
    item = next(
        (row for row in packet.evidence if row.evidence_id == evidence_id), None
    )
    if item is None or item.price is None:
        raise ValueError("trade observation is unavailable")
    identity = normalize_trade_id(evidence_id)
    if identity is None or identity in {normalize_trade_id(row) for row in used}:
        raise ValueError("trade observation is malformed or already used")
    target = session_for(packet, recorded_at)
    if target is None or target != session_for(packet, item.observed_at):
        raise ValueError("fill recording must be in the trade session")
    if target < kernel.state.session_key.local_date:
        raise ValueError("fill cannot precede the current book session")
    order = pending[0]
    if any(
        order.as_of.astimezone(NY).date() < day <= recorded_at.astimezone(NY).date()
        for day in _split_dates(packet, recorded_at).get(order.symbol, ())
    ):
        raise ValueError("a split occurred after the decision")
    if not quote["passes_quoted_limits"]:
        reasons = quote.get("reasons")
        if (
            not isinstance(reasons, list)
            or not reasons
            or not all(isinstance(reason, str) for reason in reasons)
        ):
            raise ValueError("invalid risk refusal reasons")
        limitations = [
            "Provisional risk refusal using caller-supplied unauthenticated data.",
            "The supplied body is not retained; earliest-price coverage is unverified.",
        ]
        event = append_manager_event(
            ledger,
            book_id=book_id,
            event_type=FILL,
            dedup_key=f"fill:{proposal_id}",
            timestamp=recorded_at,
            payload={
                "fill": None,
                "price_evidence_id": evidence_id,
                "proposal_id": str(proposal_id),
                "reasons": cast(list[Json], reasons),
                "status": "rejected",
                "exploratory_cost_bps": bps,
                "exploratory_receipt_sha256": cast(str, quote["body_sha256"]),
                "limitations": cast(list[Json], limitations),
            },
            expected_previous_hash=events[-1].event_hash,
        )
        replay(_events_through(ledger.verified_events(), event.event_id))
        return {
            "status": "rejected",
            "reasons": reasons,
            "settlement_hash": event.event_hash,
            "limitations": limitations,
        }
    advances = advance_dates(packet, kernel.state.session_key.local_date, target)
    for day in advances:
        kernel.advance_session(simulation_session_key(date.fromisoformat(day)))
    fee = quote.get("total_fee")
    if not isinstance(fee, str):
        raise ValueError("quoted fee is invalid")
    security_id = security_for(packet, order.symbol)
    fill: dict[str, Json] = {
        "assumptions": {
            "fee_source": "fixed_exploratory_scenario",
            "not_a_market_execution": True,
            "price_source": "caller_supplied_response",
            "whole_shares_only": True,
        },
        "fill_price": item.price,
        "price_evidence_id": evidence_id,
        "quantity": order.quantity,
        "security_id": str(security_id),
        "side": order.action,
        "transaction_costs": fee,
    }
    before_fill = kernel.state
    apply_fill_json(kernel, fill)
    _require_exact_fill_accounting(
        before_fill,
        kernel.state,
        security_id=security_id,
        side=order.action,
        quantity=order.quantity,
        price=item.price,
        fee=fee,
        cent_basis=CENT_BASIS_ALLOCATION in packet.limitations,
    )
    limitations = [
        "Exploratory simulated fill; source, receipt and clock are not authenticated.",
        "The decision is scripted; no model decision is authenticated.",
        "Body retention rights, query coverage, earliest price, corporate actions, "
        "liquidity and matched comparison are not established.",
        "This is not a broker order or study result.",
    ]
    payload: dict[str, Json] = {
        "advances": cast(list[Json], advances),
        "fill": fill,
        "mark": None,
        "price_evidence_id": evidence_id,
        "proposal_id": str(proposal_id),
        "status": "filled",
        "snapshot": take_snapshot(kernel, packet),
        "exploratory_cost_bps": bps,
        "exploratory_receipt_sha256": cast(str, quote["body_sha256"]),
        "limitations": cast(list[Json], limitations),
    }
    event = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=FILL,
        dedup_key=f"fill:{proposal_id}",
        timestamp=recorded_at,
        payload=payload,
        expected_previous_hash=events[-1].event_hash,
    )
    prefix = _events_through(ledger.verified_events(), event.event_id)
    _, _, _, _, _, checked = replay(prefix)
    if take_snapshot(checked, packet) != payload["snapshot"]:
        raise ValueError("provisional fill does not replay")
    return {
        "status": "filled_provisional",
        "fill_hash": event.event_hash,
        "total_fee": fee,
        "limitations": limitations,
    }


def expire_exploratory_pending(
    book_path: Path, proposal_id: UUID, *, recorded_at: datetime
) -> dict[str, object]:
    """Close a pending fixture after its next session without inventing a trade."""
    import json

    from drift.information.study_model import _validated_reserved_pair
    from drift.manager.book import DECISION, identity_hash

    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise ValueError("timezone-aware recording time required")
    recorded_at = recorded_at.astimezone(UTC)
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, _, _, book_id, _ = replay(events)
    _require_study_isolation(mandate, ledger.path)
    if INFORMATION_POST_CLOSE not in mandate.acknowledgements:
        raise ValueError("isolated study mandate required")
    _cost_profile(events, packet, mandate, ledger.path)
    if recorded_at <= max(event.timestamp for event in events):
        raise ValueError("expiration recording time must follow ledger activity")
    if _study_review_session(packet, mandate, recorded_at, ledger.path) is not None:
        raise ValueError("expiration cannot be recorded at a study review cutoff")
    pending, _ = _pending_executions(events, recorded_at)
    matches = [item for item in pending if item.proposal_id == str(proposal_id)]
    if len(matches) != 1:
        raise ValueError("one matching pending decision is required")
    decisions = [
        event
        for event in events
        if event.event_type == DECISION
        and isinstance(data := thaw(event.payload).get("proposal"), dict)
        and data.get("proposal_id") == str(proposal_id)
    ]
    if len(decisions) != 1:
        raise ValueError("one recorded decision is required")
    decision = decisions[0]
    data = thaw(decision.payload)
    proposal = InvestmentProposal.model_validate_json(json.dumps(data["proposal"]))
    index = events.index(decision)
    _review, attempt, next_open = _validated_reserved_pair(
        events[:index],
        packet,
        mandate,
        ledger.path,
        proposal,
        decision_recorded_at=decision.timestamp,
        recorded_receipt_hash=data.get("information_completion_receipt_sha256"),
        require_receipt_reference=True,
    )
    if (
        not attempt.timestamp < decision.timestamp < next_open
        or data.get("proposal_hash") != identity_hash(proposal)
        or data.get("status") != "accepted"
        or data.get("fill_state") != "pending"
    ):
        raise ValueError("pending decision does not match its reserved review")
    session = next(
        session for session in packet.sessions if session.opened_at == next_open
    )
    if recorded_at <= session.closed_at:
        raise ValueError("expiration requires the next session to have closed")
    limitations = [
        "No fill was recorded by the declared session close; "
        "source coverage is unverified.",
        "Caller-supplied clock; no market execution or authenticated source "
        "is established.",
    ]
    event = append_manager_event(
        ledger,
        book_id=book_id,
        event_type=FILL,
        dedup_key=f"fill:{proposal_id}",
        timestamp=recorded_at,
        payload={
            "fill": None,
            "price_evidence_id": None,
            "proposal_id": str(proposal_id),
            "reasons": ["expired: no provisional fill was recorded by session close"],
            "status": "expired",
            "limitations": cast(list[Json], limitations),
        },
        expected_previous_hash=events[-1].event_hash,
    )
    replay(_events_through(ledger.verified_events(), event.event_id))
    return {
        "status": "expired",
        "settlement_hash": event.event_hash,
        "limitations": limitations,
    }

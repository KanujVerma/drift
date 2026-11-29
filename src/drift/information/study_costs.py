"""Non-executing fee and risk quotes for the proposed matched study."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Literal
from uuid import UUID

from drift.domain.evaluator_portfolio import decimal_context
from drift.information.decision import _book
from drift.manager.book import (
    DECISION,
    FILL,
    INFORMATION_REQUEST_ATTEMPT,
    evidence_hash,
    identity_hash,
    packet_through,
    replay,
    session_for,
    thaw,
)
from drift.manager.decide import fill_limit_reasons
from drift.manager.models import (
    INFORMATION_POST_CLOSE,
    InvestmentProposal,
    SimulationMandate,
    money_text,
    parse_money,
)
from drift.manager.service import _study_review_session


def quote_study_fill(
    book_path: Path,
    side: Literal["buy", "sell"],
    symbol: str,
    quantity: int,
    price: str,
    basis_points: int,
) -> dict[str, object]:
    """Quote fees and limits only; price provenance and execution are not checked."""
    if type(basis_points) is not int or basis_points not in (0, 10, 25):
        raise ValueError("unsupported cost scenario")
    if side not in ("buy", "sell") or type(quantity) is not int or quantity <= 0:
        raise ValueError("invalid hypothetical order")
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    packet, mandate, _, _, _, kernel = replay(events)
    if (
        mandate.fill_fee != "1"
        or mandate.max_position_notional_fraction != "0.25"
        or mandate.min_cash_after != "2000"
        or mandate.position_check != "cost_basis_denominator"
        or symbol not in mandate.allowed_symbols
    ):
        raise ValueError("book does not match the proposed study mandate")
    unit_price = parse_money(price)
    if unit_price <= 0:
        raise ValueError("positive price required")
    with decimal_context():
        notional = unit_price * Decimal(quantity)
        variable = notional * Decimal(basis_points) / Decimal(10000)
        total_fee = Decimal(1) + variable
    if (
        Fraction(notional) != Fraction(unit_price) * quantity
        or Fraction(total_fee)
        != Fraction(1) + Fraction(notional) * basis_points / 10000
    ):
        raise ValueError("study fee is not exact in the portfolio decimal context")
    identifiers = {item.security_id: item.symbol for item in packet.instruments}
    basis: dict[str, Decimal] = {}
    quantities: dict[str, int] = {}
    for holding in kernel.state.holdings:
        name = identifiers.get(holding.security_id)
        if name is None or holding.cost_basis is None:
            raise ValueError("holding identity or cost basis is indeterminate")
        basis[name] = holding.cost_basis
        quantities[name] = holding.quantity
    fee_mandate = SimulationMandate.model_validate(
        {**mandate.model_dump(), "fill_fee": money_text(total_fee)}
    )
    reasons = fill_limit_reasons(
        action=side,
        symbol=symbol,
        quantity=quantity,
        fill_price=price,
        mandate=fee_mandate,
        cash=kernel.state.cash_balance,
        cost_basis_by_symbol=basis,
        quantity_by_symbol=quantities,
    )
    return {
        "book_head": events[-1].event_hash,
        "side": side,
        "symbol": symbol,
        "quantity": quantity,
        "quoted_price": price,
        "notional": money_text(notional),
        "basis_points": basis_points,
        "flat_fee": "1",
        "variable_fee": money_text(variable),
        "total_fee": money_text(total_fee),
        "passes_quoted_limits": not reasons,
        "reasons": list(reasons),
        "limitations": [
            "Unbound hypothetical price; no execution or book change.",
            "Pending orders, source timing, corporate actions and liquidity "
            "are not checked.",
            "This quote does not certify matched-study readiness.",
        ],
    }


def quote_recorded_trade(
    book_path: Path,
    proposal_id: UUID,
    evidence_id: str,
    as_of: datetime,
    basis_points: int,
) -> dict[str, object]:
    """Quote a pending decision against a later recorded trade, without filling it."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("timezone-aware cutoff required")
    ledger, _ = _book(book_path)
    events = ledger.verified_events()
    if any(event.timestamp > as_of for event in events):
        raise ValueError("book contains events after the cutoff")
    matches = []
    for event in events:
        candidate = thaw(event.payload).get("proposal")
        if (
            event.event_type == DECISION
            and isinstance(candidate, dict)
            and candidate.get("proposal_id") == str(proposal_id)
        ):
            matches.append(event)
    if len(matches) != 1:
        raise ValueError("one recorded decision is required")
    decision = matches[0]
    data = thaw(decision.payload)
    proposal = data["proposal"]
    if (
        not isinstance(proposal, dict)
        or data.get("status") != "accepted"
        or data.get("fill_state") != "pending"
    ):
        raise ValueError("accepted pending decision required")
    parsed = InvestmentProposal.model_validate_json(json.dumps(proposal))
    packet = packet_through(events, until=as_of)
    _, mandate, *_ = replay(events)
    index = events.index(decision)
    session_day = parsed.as_of.date().isoformat()
    prior_reservation = INFORMATION_POST_CLOSE in mandate.acknowledgements and any(
        event.event_type == INFORMATION_REQUEST_ATTEMPT
        and (
            event.deduplication_key == f"information-request-attempt:{session_day}"
            or thaw(event.payload).get("session_day") == session_day
        )
        for event in events[:index]
    )
    if parsed.as_of != decision.timestamp or prior_reservation:
        from drift.information.study_model import _validated_reserved_pair

        _review, attempt, next_open = _validated_reserved_pair(
            events[:index], packet, mandate, ledger.path, parsed
        )
        if not attempt.timestamp < decision.timestamp < next_open or data.get(
            "proposal_hash"
        ) != identity_hash(parsed):
            raise ValueError("decision recording time or proposal hash is invalid")
    if any(
        event.event_type == FILL
        and thaw(event.payload).get("proposal_id") == str(proposal_id)
        for event in events
    ):
        raise ValueError("decision already has a settlement outcome")
    if (
        session_for(packet, parsed.as_of) is None
        and _study_review_session(packet, mandate, parsed.as_of, ledger.path) is None
    ):
        raise ValueError("decision is outside a declared session")
    next_sessions = [
        session for session in packet.sessions if session.opened_at > decision.timestamp
    ]
    if not next_sessions:
        raise ValueError("next declared session is unavailable")
    session = next_sessions[0]
    items = [item for item in packet.evidence if item.evidence_id == evidence_id]
    if len(items) != 1:
        raise ValueError("trade observation is unavailable")
    item = items[0]
    if (
        item.kind != "observation"
        or item.price_role != "trade"
        or item.price is None
        or item.symbol != parsed.symbol
        or item.observed_at <= decision.timestamp
        or item.available_at <= decision.timestamp
        or item.available_at > as_of
        or not session.opened_at <= item.observed_at <= session.closed_at
        or item.available_at > session.closed_at
    ):
        raise ValueError(
            "trade observation is not causally available in the next session"
        )
    if parsed.action == "hold":
        raise ValueError("recorded decision is not a valid trade")
    result = quote_study_fill(
        book_path,
        parsed.action,
        parsed.symbol,
        parsed.quantity,
        item.price,
        basis_points,
    )
    if result["book_head"] != events[-1].event_hash:
        raise ValueError("book changed while quoting trade")
    result.update(
        {
            "proposal_id": str(proposal_id),
            "decision_at": decision.timestamp.isoformat(),
            "review_cutoff": parsed.as_of.isoformat(),
            "as_of": as_of.isoformat(),
            "book_state_as_of": as_of.isoformat(),
            "book_state_basis": "Risk uses the recorded book at cutoff, "
            "not necessarily at observation time.",
            "evidence_id": item.evidence_id,
            "evidence_sha256": evidence_hash(item),
            "observed_at": item.observed_at.isoformat(),
            "available_at": item.available_at.isoformat(),
            "source_label": item.source_label,
            "limitations": [
                "Source-attributed observation; receipt, origin and "
                "executability are unverified.",
                "No fill or ledger change; earliest-trade selection, pending "
                "orders, actions and matching are not checked.",
                "Intervening book effects through the cutoff affect this quote.",
            ],
        }
    )
    return result

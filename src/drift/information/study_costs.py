"""Non-executing fee and risk quotes for the proposed matched study."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Literal

from drift.domain.evaluator_portfolio import decimal_context
from drift.information.decision import _book
from drift.manager.book import replay
from drift.manager.decide import fill_limit_reasons
from drift.manager.models import SimulationMandate, money_text, parse_money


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

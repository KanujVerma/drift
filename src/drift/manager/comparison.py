"""Validate narrowly specified numerical comparison statements."""

import re
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from drift.manager.decide import _citation_row
from drift.manager.evidence_validity import _parse_fact
from drift.manager.models import EvidenceItem, InvestmentProposal

_FACT_SUMMARY = re.compile(
    r"EarningsPerShareDiluted (-?[0-9]+(?:\.[0-9]+)?) USD/shares "
    r"period end (\d{4}-\d{2}-\d{2}) period start (\d{4}-\d{2}-\d{2}) "
    r"form (10-[QK](?:/A)?) filed (\d{4}-\d{2}-\d{2})\."
)


def _fact_value(item: EvidenceItem) -> tuple[Decimal, date, date, str] | None:
    fact = _parse_fact(_citation_row(item))
    match = _FACT_SUMMARY.fullmatch(item.summary)
    if (
        item.kind != "fundamental"
        or item.source_label != "sec-companyfacts-pilot"
        or fact is None
        or match is None
        or fact["symbol"] != item.symbol
        or fact["concept"] != "EarningsPerShareDiluted"
        or fact["unit"] != "USD/shares"
        or fact["end"] != match[2]
        or fact["start"] != match[3]
        or fact["filed"] != match[5]
        or item.evidence_id.split(":")[7] != match[4]
    ):
        return None
    try:
        value, end, start = (
            Decimal(match[1]),
            date.fromisoformat(match[2]),
            date.fromisoformat(match[3]),
        )
    except ValueError, InvalidOperation:
        return None
    form = match[4].removesuffix("/A")
    duration = (end - start).days
    if (
        not value.is_finite()
        or value <= 0
        or not (
            (form == "10-Q" and 75 <= duration <= 105)
            or (form == "10-K" and 330 <= duration <= 380)
        )
    ):
        return None
    return value, end, start, form


def validate_comparisons(
    proposal: InvestmentProposal,
    evidence: dict[str, EvidenceItem],
    screen: dict[str, dict[str, Any]],
) -> tuple[frozenset[str], bool]:
    """Return valid cross-symbol IDs and whether every claim was verified.

    Statements describe only the calculated change, not its investment merit.
    The caller must independently authenticate review binding and citation rules.
    """
    allowed: set[str] = set()
    symbols: set[str] = set()
    statements: set[str] = set()
    for claim in proposal.comparison_claims:
        start = evidence.get(claim.start_evidence_id)
        end = evidence.get(claim.end_evidence_id)
        if (
            start is None
            or end is None
            or start == end
            or start.symbol != end.symbol
            or start.symbol == proposal.symbol
            or claim.start_evidence_id not in proposal.evidence_ids
            or claim.end_evidence_id not in proposal.evidence_ids
            or claim.statement
            not in (proposal.thesis + "\n" + proposal.allocation_reasoning).splitlines()
        ):
            return frozenset(), False
        symbol = start.symbol
        if claim.kind.startswith("screen_return_"):
            n = claim.kind.removeprefix("screen_return_")
            row = screen.get(symbol, {})
            if (
                row.get("research_eligible") is not True
                or row.get("latest_evidence_id") != end.evidence_id
                or row.get(f"anchor_{n}_evidence_id") != start.evidence_id
                or start.kind != "observation"
                or end.kind != "observation"
                or start.price_role != "close"
                or end.price_role != "close"
                or start.source_label != end.source_label
                or not start.source_label.startswith("alpaca-bars-v2-")
                or start.observed_at >= end.observed_at
                or start.price is None
                or end.price is None
            ):
                return frozenset(), False
            old, new = Decimal(start.price), Decimal(end.price)
            prefix = f"{symbol} raw close return over {n} sessions"
        else:
            old_fact, new_fact = _fact_value(start), _fact_value(end)
            if old_fact is None or new_fact is None:
                return frozenset(), False
            old, old_end, old_start, old_form = old_fact
            new, new_end, new_start, new_form = new_fact
            if (
                old_form != new_form
                or not 350 <= (new_end - old_end).days <= 380
                or abs((new_end - new_start).days - (old_end - old_start).days) > 3
            ):
                return frozenset(), False
            prefix = f"{symbol} diluted EPS change from {old_end} to {new_end}"
        try:
            with localcontext() as ctx:
                ctx.prec = 28
                change = ((new / old - 1) * 100).quantize(Decimal("0.01"))
        except ArithmeticError:
            return frozenset(), False
        if claim.statement != f"{prefix}: {change:.2f}%.":
            return frozenset(), False
        allowed.update((start.evidence_id, end.evidence_id))
        symbols.add(symbol)
        statements.add(claim.statement)
    other_lines = [
        line
        for text in (
            proposal.thesis,
            proposal.allocation_reasoning,
            proposal.uncertainty,
        )
        for line in text.splitlines()
        if line not in statements
    ]
    other_lines.extend(
        condition.text for condition in proposal.exit_conditions if condition.text
    )
    if any(
        re.search(
            rf"(?<![A-Za-z0-9]){re.escape(symbol)}(?![A-Za-z0-9])", line, re.IGNORECASE
        )
        for symbol in symbols
        for line in other_lines
    ):
        return frozenset(), False
    return frozenset(allowed), True

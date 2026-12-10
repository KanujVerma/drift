"""Dispatch evidence for the bounded standing Alpaca paper buy."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from os import getuid
from pathlib import Path
from typing import Any

import httpx

from drift import paper
from drift.domain.events import AuditEvent
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    DECISION,
    PROSPECTIVE_REVIEW,
    Json,
    packet_through,
    split_dates,
    thaw,
)
from drift.manager.models import money_text, parse_money
from drift.manager.service import _invalidated_trade_ids, _whole_coverage_available
from drift.prospective import whole, whole_market
from drift.prospective.trade_identity import normalize_trade_id
from drift.prospective.window import NY, active_window

MANDATE_FILE = "standing-buy.json"


def load_mandate(state: Path, now: datetime) -> paper.StandingMandate:
    path = state / MANDATE_FILE
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_uid != getuid()
        or path.stat().st_mode & 0o077
    ):
        raise ValueError("standing paper buys require a private owner mandate")
    mandate = paper.StandingMandate.model_validate_json(path.read_bytes())
    mandate.require_active(now)
    return mandate


def _deployment() -> tuple[Path, str]:
    from drift.prospective.scheduled import Deployment

    deployment = Deployment.model_validate_json(
        (paper.DEFAULT_STATE.parent / "scheduled.json").read_bytes()
    )
    state = deployment.state
    if state.resolve(strict=True) != state or (state / whole.BOOK).is_symlink():
        raise ValueError("the deployed prospective book path changed")
    return state, str(deployment.book_id)


def _source_events(ledger: SQLiteLedger) -> tuple[AuditEvent, ...]:
    try:
        return ledger.verified_events()
    except sqlite3.Error:
        raise ValueError(
            "standing paper prospective ledger became unavailable"
        ) from None


def _quote(
    http: httpx.Client, symbol: str, feed: str
) -> tuple[datetime, Decimal, Decimal]:
    try:
        response = http.get(
            f"https://data.alpaca.markets/v2/stocks/{symbol}/quotes/latest",
            params={"feed": feed},
            follow_redirects=False,
        )
    except httpx.HTTPError:
        raise ValueError("standing paper quote transport failed") from None
    if not response.is_success:
        raise ValueError(f"standing paper quote returned HTTP {response.status_code}")
    data = paper._object(response.json(parse_float=Decimal))
    quote = paper._object(data.get("quote"))
    if data.get("symbol") != symbol or quote.get("c") != ["R"]:
        raise ValueError("standing paper buy requires a regular firm quote")
    prices: list[Decimal] = []
    for key in ("bp", "ap"):
        raw: Any = quote.get(key)
        if type(raw) not in {int, Decimal}:
            raise ValueError("standing paper quote has an invalid price")
        prices.append(Decimal(raw))
    bid, ask = prices
    sizes = [quote.get(key) for key in ("bs", "as")]
    if (
        not bid.is_finite()
        or not ask.is_finite()
        or not 0 < bid <= ask
        or any(type(size) is not int or size <= 0 for size in sizes)
    ):
        raise ValueError("standing paper quote is empty, crossed or invalid")
    return paper._timestamp(quote, "t"), bid, ask


def check_dispatch(
    http: httpx.Client,
    journal_state: Path,
    intent: paper.PaperIntent,
    mandate: paper.StandingMandate | None,
    clock: Callable[[], datetime],
) -> tuple[dict[str, Json], Callable[[], None]]:
    now = clock()
    state, book_id = _deployment()
    ledger = SQLiteLedger.open_existing(state / whole.BOOK)
    events = _source_events(ledger)
    if (
        not events
        or str(events[0].entity_id) != book_id
        or (mandate is not None and str(mandate.prospective_book_id) != book_id)
        or not whole_market.is_live_open(events)
        or events[-1].timestamp > now
    ):
        raise ValueError(
            "standing paper authority requires the current production book"
        )
    with whole_market.live_scope(state):
        packet = packet_through(events, until=now)
        window = active_window()
        day = intent.session.local_date
        session = intent.session
        if (
            window is None
            or not whole_market.require_live_book(state, packet)
            or not window.calendar.is_session(day)
            or (session.opened_at, session.closed_at)
            != (window.calendar.open(day), window.calendar.close(day))
        ):
            raise ValueError(
                "standing paper buy lacks current source or session coverage"
            )
        latest = next(iter(reversed(tuple(whole._sealed_plans(events, now)))), None)
        if latest is None or latest[0].event_hash != intent.source_seal:
            raise ValueError("standing paper buy requires the latest prospective seal")
        seal, plan = latest
        sealed_decisions = thaw(seal.payload)["decisions"]
        assert isinstance(sealed_decisions, list)
        proposal = next(
            (
                item.proposal
                for item in plan.actions
                if item.proposal.proposal_id == intent.proposal_id
            ),
            None,
        )
        decision = next(
            (event for event in events if event.event_hash == intent.source_decision),
            None,
        )
        review = whole._latest(events, PROSPECTIVE_REVIEW)
        if (
            proposal is None
            or proposal.action != "buy"
            or intent.side != "buy"
            or proposal.inference != "native_supervised"
            or proposal.symbol != intent.instrument.symbol
            or intent.quantity > proposal.quantity
            or not session.opened_at
            <= proposal.as_of
            <= seal.timestamp
            <= now
            < session.closed_at
            or decision is None
            or decision.event_type != DECISION
            or decision.deduplication_key != f"proposal:{intent.proposal_id}"
            or decision.event_hash not in sealed_decisions
            or thaw(decision.payload).get("status") != "accepted"
            or review is None
            or review.event_hash != plan.receipt_hash
        ):
            raise ValueError("standing paper thesis is missing, stale or superseded")
        if not _whole_coverage_available(packet, events, now):
            raise ValueError(
                "standing paper buy lacks current source or session coverage"
            )
        reviewed = packet_through(events[: events.index(review)], until=proposal.as_of)
        reviewed_ids = {row.evidence_id for row in reviewed.evidence}
        feed = whole_market._feed(packet_through(events[:1]))
        reference = max(
            (
                row
                for row in reviewed.evidence
                if row.evidence_id in proposal.evidence_ids
                and row.symbol == proposal.symbol
                and row.price is not None
                and row.available_at <= proposal.as_of
                and row.source_label
                in {f"alpaca-trades-v2-{feed}", f"alpaca-bars-v2-{feed}-raw"}
            ),
            key=lambda row: (row.observed_at, row.available_at, row.evidence_id),
            default=None,
        )
        if reference is None or reference.price is None:
            raise ValueError("standing paper buy needs a cited decision-time price")
        reference_day = reference.observed_at.astimezone(NY).date()
        prior_close = None
        if reference.price_role == "close":
            prior = day - timedelta(days=1)
            while not window.calendar.is_session(prior):
                prior -= timedelta(days=1)
            prior_close = window.calendar.close(prior)
        invalidated = _invalidated_trade_ids(packet, now)
        if (
            (reference.price_role == "close" and reference.observed_at != prior_close)
            or (
                reference.price_role == "trade"
                and not session.opened_at <= reference.observed_at
            )
            or any(
                reference_day < day_split <= day
                for day_split in split_dates(packet, now).get(proposal.symbol, ())
            )
            or any(
                normalize_trade_id(key) in invalidated for key in proposal.evidence_ids
            )
        ):
            raise ValueError("standing paper buy cited a stale or invalidated price")
        if any(
            row.symbol in {proposal.symbol, "SPY"}
            and row.price is None
            and row.evidence_id not in reviewed_ids
            for row in packet.evidence
        ):
            raise ValueError(
                "standing paper thesis requires review of changed evidence"
            )

    limit = parse_money(intent.limit_price)
    ceiling = parse_money(reference.price).quantize(Decimal(".01"), rounding=ROUND_DOWN)
    if limit > ceiling:
        raise ValueError("standing paper limit exceeds the cited decision-time price")
    stamp, bid, ask = _quote(http, proposal.symbol, feed)
    if ask > limit:
        raise ValueError("standing paper ask exceeds the prepared limit")
    observed = [bid, ask]
    observed.extend(
        parse_money(row.price)
        for row in packet.evidence
        if row.symbol == proposal.symbol
        and row.price_role == "trade"
        and row.price is not None
        and proposal.as_of < row.observed_at <= now
        and row.source_label == f"alpaca-trades-v2-{feed}"
        and normalize_trade_id(row.evidence_id) not in invalidated
    )
    for condition in proposal.exit_conditions:
        if condition.threshold is not None:
            threshold = parse_money(condition.threshold)
            if (
                condition.kind == "price_below"
                and min(observed) < threshold
                or condition.kind == "price_above"
                and max(observed) > threshold
            ):
                raise ValueError(
                    "standing paper thesis hit a price reassessment condition"
                )

    def recheck() -> None:
        current = _source_events(ledger)
        if (
            _deployment() != (state, book_id)
            or not current
            or current[-1] != events[-1]
        ):
            raise ValueError(
                "standing paper prospective evidence changed before dispatch"
            )
        at = clock()
        if (
            stamp <= seal.timestamp
            or not max(session.opened_at, at - paper.MAX_QUOTE_AGE) <= stamp <= at
        ):
            raise ValueError(
                "standing paper quote is stale or outside the decision session"
            )
        if mandate is not None and load_mandate(journal_state, at) != mandate:
            raise ValueError("standing paper authority changed before dispatch")

    recheck()
    return {
        "prospective_book_id": book_id,
        "source_head": events[-1].event_hash,
        "reference_id": reference.evidence_id,
        "price_ceiling": money_text(ceiling),
        "quote_feed": feed,
        "quote_at": stamp.isoformat(),
        "bid": money_text(bid),
        "ask": money_text(ask),
    }, recheck

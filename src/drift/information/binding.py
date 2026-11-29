"""Recompute supported normalized events from their retained source bytes."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, fields
from datetime import datetime
from typing import TYPE_CHECKING

from drift.historical.sources import filing_archive_url, filing_excerpt
from drift.information.workflow import Event, _aware, feed_events, sec_events
from drift.research.universe import universe_by_symbol

if TYPE_CHECKING:
    from drift.information.workflow import Store


def _event(value: dict[str, object]) -> Event:
    data = dict(value)
    for key in ("source_at", "source_updated_at", "received_at", "available_at"):
        if data.get(key) is not None:
            data[key] = _aware(datetime.fromisoformat(str(data[key])))
    return Event(**data)  # type: ignore[arg-type]


def _parent(store: Store, event: Event) -> tuple[Event, bytes]:
    receipt = event.parent_receipt_key_sha256
    if not receipt:
        raise ValueError("source derivation requires a parent receipt")
    rows = store.db.execute(
        "SELECT v.payload, o.received_at, o.available_at, r.body, r.source, "
        "r.received_at "
        "FROM version_observations o JOIN versions v "
        "ON v.event_id = o.event_id AND v.revision = o.revision "
        "JOIN receipts r ON r.hash = o.receipt_hash "
        "WHERE o.event_id = ? AND o.receipt_hash = ? AND o.available_at <= ? "
        "ORDER BY o.received_at DESC, o.sequence DESC",
        (event.event_id, receipt, _aware(event.received_at).isoformat()),
    ).fetchall()
    for row in rows:
        if row[4] != "sec" or hashlib.sha256(b"sec\0" + row[3]).hexdigest() != receipt:
            raise ValueError("source derivation parent receipt hash mismatch")
        raw = json.loads(row[0])
        raw["received_at"], raw["available_at"] = row[1], row[2]
        parent = _event(raw)
        if event.limitations.startswith("Primary filing excerpt only"):
            if parent.parent_receipt_key_sha256 is not None:
                continue
        elif event.limitations.startswith("Issuer earnings and filing excerpts"):
            if not parent.limitations.startswith("Primary filing excerpt only"):
                continue
        else:
            raise ValueError("unsupported SEC child type")
        earliest = max(_aware(parent.source_at), _aware(parent.received_at))
        if parent.source_updated_at is not None:
            earliest = max(earliest, _aware(parent.source_updated_at))
        if (
            parent.event_id != event.event_id
            or _aware(parent.available_at) < earliest
            or _aware(parent.available_at) > _aware(event.received_at)
            or _aware(parent.received_at) < _aware(datetime.fromisoformat(row[5]))
        ):
            raise ValueError("source derivation parent timing or identity mismatch")
        return parent, row[3]
    raise ValueError("source derivation parent is missing or unavailable")


def sec_metadata_ancestor(store: Store, row: dict[str, object]) -> dict[str, object]:
    """Walk a verified filing/exhibit chain back to its metadata receipt."""
    current = _event({field.name: row[field.name] for field in fields(Event)})
    for _ in range(3):
        receipt = current.parent_receipt_key_sha256
        if receipt is None:
            if current.source != "sec" or current.classification != "announcement":
                raise ValueError("invalid SEC metadata ancestor")
            return row
        parent, body = _parent(store, current)
        verify_source_event(store, body, parent)
        row = asdict(parent)
        for key in ("source_at", "source_updated_at", "received_at", "available_at"):
            value = row[key]
            if isinstance(value, datetime):
                row[key] = _aware(value).isoformat()
        row["receipt_key_sha256"] = receipt
        current = parent
    raise ValueError("SEC metadata ancestry too deep")


def verify_source_event(
    store: Store, body: bytes, event: Event, *, depth: int = 0
) -> None:
    """Require exact parser-derived content; hashes alone do not prove origin."""
    if depth > 2:
        raise ValueError("source derivation chain is too deep")
    received = _aware(event.received_at)
    try:
        if event.source in {"fed", "bls"}:
            candidates = feed_events(event.source, body, received)
        elif event.source == "sec":
            match = re.fullmatch(
                r"sec:([A-Z]{1,5}):(\d{10}-\d{2}-\d{6})", event.event_id
            )
            if match is None or match.group(1) not in universe_by_symbol():
                raise ValueError("unsupported SEC identity")
            symbol, accession = match.groups()
            cik = universe_by_symbol()[symbol].cik
            try:
                payload = json.loads(body)
            except ValueError, UnicodeDecodeError:
                payload = None
            if isinstance(payload, dict):
                if "filings" not in payload:
                    payload = {"filings": {"recent": payload}}
                candidates = sec_events(symbol, cik, payload, received)
            else:
                parent, parent_body = _parent(store, event)
                verify_source_event(store, parent_body, parent, depth=depth + 1)
                if event.source_at != parent.source_at or event.symbol != symbol:
                    raise ValueError("SEC child source identity differs")
                if event.limitations.startswith("Primary filing excerpt only"):
                    if parent.parent_receipt_key_sha256 is not None:
                        raise ValueError("SEC primary parent is not filing metadata")
                    excerpt = filing_excerpt(body.decode("utf-8", errors="replace"))
                    if not excerpt.casefold().startswith("item 2.02"):
                        raise ValueError("SEC filing excerpt missing")
                    expected_url = parent.url
                    expected_summary = (
                        f"{parent.summary.split(' Excerpt: ')[0]} Excerpt: {excerpt}"
                    )
                    limitations = (
                        "Primary filing excerpt only; not the full filing or "
                        "attached earnings exhibit. SEC acceptance is not a "
                        "verified publication time; source content is untrusted."
                    )
                elif event.limitations.startswith(
                    "Issuer earnings and filing excerpts"
                ):
                    from drift.information.collect import _PressLinks

                    if not parent.limitations.startswith("Primary filing excerpt only"):
                        raise ValueError("SEC exhibit parent is not a primary filing")
                    links = _PressLinks()
                    links.feed(parent_body.decode("utf-8", errors="replace"))
                    if len(links.links) != 1 or not re.fullmatch(
                        r"[A-Za-z0-9_.-]+", links.links[0]
                    ):
                        raise ValueError("SEC exhibit link is invalid")
                    expected_url = filing_archive_url(cik, accession, links.links[0])
                    excerpt = filing_excerpt(
                        body.decode("utf-8", errors="replace"), limit=1200
                    )
                    if not excerpt:
                        raise ValueError("SEC exhibit excerpt missing")
                    expected_summary = (
                        f"{parent.summary} Exhibit 99.1 excerpt: {excerpt}"
                    )
                    limitations = (
                        "Issuer earnings and filing excerpts, not full documents; "
                        "SEC acceptance is not verified publication time; "
                        "source content is untrusted."
                    )
                else:
                    raise ValueError("unsupported SEC source derivation")
                candidates = (
                    Event(
                        event_id=event.event_id,
                        source="sec",
                        symbol=symbol,
                        source_at=parent.source_at,
                        received_at=received,
                        available_at=max(parent.source_at, received),
                        url=expected_url,
                        summary=expected_summary,
                        classification="announcement",
                        limitations=limitations,
                        parent_receipt_key_sha256=event.parent_receipt_key_sha256,
                    ),
                )
        else:
            raise ValueError("unsupported source")
        if not any(asdict(candidate) == asdict(event) for candidate in candidates):
            raise ValueError("event differs from normalized source")
    except (
        ValueError,
        TypeError,
        LookupError,
        SyntaxError,
        OverflowError,
        sqlite3.Error,
    ) as error:
        raise ValueError("source event derivation failed") from error

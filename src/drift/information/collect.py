"""Fetch a small, explicit set of free official feeds for experimental research."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from drift.historical.sources import filing_archive_url, filing_excerpt
from drift.information.workflow import Event, Store, feed_events, review, sec_events
from drift.prospective.collect import USER_AGENT
from drift.research.universe import universe_by_symbol

FEEDS = {
    "fed": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "bls": "https://www.bls.gov/feed/cpi.rss",
}
MAX_BYTES = 2_000_000


def collect(
    store: Store,
    source: str,
    *,
    symbol: str | None = None,
    client: httpx.Client,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, object]:
    if source == "sec":
        names = universe_by_symbol()
        if symbol not in names:
            raise ValueError("SEC collection requires a configured symbol")
        assert symbol is not None
        cik = names[symbol].cik
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    elif source in FEEDS and symbol is None:
        url = FEEDS[source]
    else:
        raise ValueError("unknown source or unexpected symbol")
    body = bytearray()
    with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ValueError("source response exceeded size bound")
    received = clock()
    raw = bytes(body)
    if source == "sec":
        assert symbol is not None
        events = sec_events(symbol, cik, json.loads(raw), received)
    else:
        events = feed_events(source, raw, received)
    store.record(source, raw, received, events)
    limitation = (
        "SEC recent submissions only; older submission files and earnings "
        "exhibits were not fetched."
        if source == "sec"
        else "Current feed entries only; not a complete historical archive."
    )
    if not events:
        limitation += " No events parsed; this is a coverage gap, not silence."
    return {
        "source": source,
        "url": url,
        "received_at": received.isoformat(),
        "body_sha256": hashlib.sha256(raw).hexdigest(),
        "events": len(events),
        "limitation": limitation + " Prior availability is not established.",
    }


def collect_sec_text(
    store: Store,
    event_id: str,
    *,
    client: httpx.Client,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, object]:
    """Fetch one known filing's primary text; no exhibit is assumed."""
    selected = review(store, clock(), "reassessment", event_id=event_id)["evidence"]
    if not isinstance(selected, list) or len(selected) != 1:
        raise ValueError("SEC event is not available")
    row = selected[0]
    match = re.fullmatch(r"sec:([A-Z]{1,5}):(\d{10}-\d{2}-\d{6})", event_id)
    if match is None or match.group(1) not in universe_by_symbol():
        raise ValueError("invalid SEC event identity")
    symbol, accession = match.groups()
    cik = universe_by_symbol()[symbol].cik
    url = row["url"]
    if not isinstance(url, str):
        raise ValueError("filing document URL missing")
    document = urlsplit(url).path.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", document) or url != filing_archive_url(
        cik, accession, document
    ):
        raise ValueError("filing document URL does not match SEC identity")
    body = bytearray()
    with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ValueError("filing exceeded size bound")
    received = clock()
    raw = bytes(body)
    excerpt = filing_excerpt(raw.decode("utf-8", errors="replace"))
    if not excerpt.casefold().startswith("item 2.02"):
        raise ValueError("primary filing did not contain an identifiable item 2.02")
    source_at = datetime.fromisoformat(row["source_at"])
    if received < datetime.fromisoformat(row["available_at"]):
        raise ValueError("filing receipt precedes the parent event")
    event = Event(
        event_id=event_id,
        source="sec",
        symbol=symbol,
        source_at=source_at,
        received_at=received,
        available_at=max(source_at, received),
        url=url,
        summary=f"{row['summary'].split(' Excerpt: ')[0]} Excerpt: {excerpt}",
        classification="announcement",
        limitations="Primary filing excerpt only; "
        "not the full filing or attached earnings exhibit. SEC acceptance is "
        "not a verified publication time; source content is untrusted.",
    )
    store.record("sec", raw, received, (event,))
    return {
        "source": "sec",
        "event_id": event_id,
        "received_at": received.isoformat(),
        "body_sha256": hashlib.sha256(raw).hexdigest(),
        "excerpt_characters": len(excerpt),
    }


class _PressLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.href: str | None = None
        self.text = ""
        self.links: list[str] = []
        self.in_row = False
        self.row_text = ""
        self.row_links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.in_row = True
            self.row_text = ""
            self.row_links = []
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.text = ""

    def handle_data(self, data: str) -> None:
        if self.in_row:
            self.row_text += " " + data
        if self.href is not None:
            self.text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.href is not None:
            if "press release" in self.text.casefold():
                self.row_links.append(self.href)
            self.href = None
        if tag == "tr" and self.in_row:
            if re.search(r"(?<!\d)99\.1(?!\d)", self.row_text):
                self.links.extend(self.row_links)
            self.in_row = False


def collect_sec_exhibit(
    store: Store,
    event_id: str,
    *,
    client: httpx.Client,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, object]:
    """Fetch a uniquely linked press release from a retained primary filing."""
    rows = review(store, clock(), "reassessment", event_id=event_id)["evidence"]
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("primary SEC filing is not available")
    row = rows[0]
    parent = row.get("receipt_key_sha256")
    if (
        not isinstance(parent, str)
        or "Primary filing excerpt only" not in str(row.get("limitations"))
        or "exhibit 99.1" not in str(row.get("summary")).casefold()
    ):
        raise ValueError("primary filing does not identify exhibit 99.1")
    result = store.db.execute(
        "SELECT body FROM receipts WHERE hash = ? AND source = 'sec'", (parent,)
    ).fetchone()
    if result is None:
        raise ValueError("primary filing receipt missing")
    links = _PressLinks()
    links.feed(result[0].decode("utf-8", errors="replace"))
    if len(links.links) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+", links.links[0]):
        raise ValueError("press-release link is missing, ambiguous, or unsafe")
    match = re.fullmatch(r"sec:([A-Z]{1,5}):(\d{10}-\d{2}-\d{6})", event_id)
    if match is None or match.group(1) not in universe_by_symbol():
        raise ValueError("invalid SEC event identity")
    symbol, accession = match.groups()
    url = filing_archive_url(
        universe_by_symbol()[symbol].cik, accession, links.links[0]
    )
    body = bytearray()
    with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ValueError("earnings exhibit exceeded size bound")
    received = clock()
    raw = bytes(body)
    excerpt = filing_excerpt(raw.decode("utf-8", errors="replace"), limit=1200)
    if not excerpt:
        raise ValueError("earnings exhibit has no visible text")
    source_at = datetime.fromisoformat(row["source_at"])
    if received < datetime.fromisoformat(row["available_at"]):
        raise ValueError("exhibit receipt precedes the parent filing")
    event = Event(
        event_id=event_id,
        source="sec",
        symbol=symbol,
        source_at=source_at,
        received_at=received,
        available_at=max(source_at, received),
        url=url,
        summary=f"{row['summary']} Exhibit 99.1 excerpt: {excerpt}",
        classification="announcement",
        parent_receipt_key_sha256=parent,
        limitations="Issuer earnings and filing excerpts, not full documents; "
        "SEC acceptance is not verified publication time; source content is untrusted.",
    )
    store.record("sec", raw, received, (event,))
    return {
        "source": "sec",
        "event_id": event_id,
        "url": url,
        "received_at": received.isoformat(),
        "body_sha256": hashlib.sha256(raw).hexdigest(),
        "parent_receipt_key_sha256": parent,
        "excerpt_characters": len(excerpt),
    }

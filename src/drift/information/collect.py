"""Fetch a small, explicit set of free official feeds for experimental research."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from uuid import uuid4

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


def _sec_headers(contact: str | None) -> dict[str, str]:
    if (
        not isinstance(contact, str)
        or len(contact) > 254
        or not re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", contact
        )
    ):
        raise ValueError("SEC collection requires a real contact email")
    local, domain = contact.rsplit("@", 1)
    domain = domain.lower()
    labels = domain.split(".")
    if (
        len(local) > 64
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in labels
        )
    ):
        raise ValueError("SEC collection requires a real contact email")
    reserved = (
        "example.com",
        "example.org",
        "example.net",
        "invalid",
        "test",
        "localhost",
    )
    if any(domain == value or domain.endswith("." + value) for value in reserved):
        raise ValueError("SEC collection requires a real contact email")
    return {"User-Agent": f"Drift research {contact}"}


def _fetch_bytes(client: httpx.Client, url: str, *, contact: str | None) -> bytes:
    body = bytearray()
    with client.stream("GET", url, headers=_sec_headers(contact)) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ValueError("source response exceeded size bound")
    return bytes(body)


def _sec_file_names(payload: object, cik: str) -> list[str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("filings"), dict):
        raise ValueError("SEC submissions manifest missing")
    entries = payload["filings"].get("files")
    if not isinstance(entries, list) or len(entries) > 1000:
        raise ValueError("SEC submissions page list missing or too large")
    names = [item.get("name") if isinstance(item, dict) else None for item in entries]
    if any(
        not isinstance(name, str)
        or not re.fullmatch(rf"CIK{cik}-submissions-\d+\.json", name)
        for name in names
    ) or len(set(names)) != len(names):
        raise ValueError("invalid SEC submissions page names")
    return [name for name in names if isinstance(name, str)]


def _verify_sec_progress(
    store: Store,
    symbol: str,
    digest: str,
    generation: str,
    pages: list[str],
    index: int,
) -> None:
    for position in range(index):
        rows = store.db.execute(
            "SELECT p.page_name, p.received_at, p.receipt_hash, r.source, r.body, "
            "r.received_at FROM sec_history_pages p LEFT JOIN receipts r "
            "ON p.receipt_hash = r.hash WHERE p.symbol = ? "
            "AND p.manifest_receipt = ? AND p.generation = ? AND p.page_index = ?",
            (symbol, digest, generation, position),
        ).fetchall()
        valid = False
        for name, received, receipt, source, body, first_received in rows:
            try:
                valid |= (
                    name == pages[position]
                    and source == "sec"
                    and hashlib.sha256(b"sec\0" + body).hexdigest() == receipt
                    and datetime.fromisoformat(received)
                    >= datetime.fromisoformat(first_received)
                )
            except TypeError, ValueError:
                continue
        if not valid:
            raise ValueError("SEC history page receipt missing or invalid")


def collect_sec_history(
    store: Store,
    symbol: str,
    *,
    client: httpx.Client,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    max_pages: int = 5,
    restart: bool = False,
    contact: str | None = None,
) -> dict[str, object]:
    """Fetch bounded SEC submission pages; resume only the pinned manifest."""
    names = universe_by_symbol()
    if symbol not in names or not 1 <= max_pages <= 20:
        raise ValueError("configured symbol and 1–20 pages required")
    _sec_headers(contact)
    cik = names[symbol].cik
    state = store.db.execute(
        "SELECT manifest_receipt, next_index, generation "
        "FROM sec_history WHERE symbol = ?",
        (symbol,),
    ).fetchone()
    if state is not None:
        generation_receipt = store.db.execute(
            "SELECT manifest_receipt, received_at FROM sec_history_manifests "
            "WHERE symbol = ? AND generation = ?",
            (symbol, state[2]),
        ).fetchone()
        if generation_receipt is None or generation_receipt[0] != state[0]:
            raise ValueError("SEC manifest generation receipt missing")
    if state is None or restart:
        if state is not None:
            old = store.db.execute(
                "SELECT source, body FROM receipts WHERE hash = ?", (state[0],)
            ).fetchone()
            if (
                old is None
                or old[0] != "sec"
                or hashlib.sha256(b"sec\0" + old[1]).hexdigest() != state[0]
                or state[1] != len(_sec_file_names(json.loads(old[1]), cik))
            ):
                raise ValueError("cannot restart incomplete SEC history")
            _verify_sec_progress(
                store,
                symbol,
                state[0],
                state[2],
                _sec_file_names(json.loads(old[1]), cik),
                state[1],
            )
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        body = _fetch_bytes(client, url, contact=contact)
        received = clock()
        payload = json.loads(body)
        _sec_file_names(payload, cik)
        events = sec_events(symbol, cik, payload, received)
        digest = hashlib.sha256(b"sec\0" + body).hexdigest()
        generation = uuid4().hex
        with store.db:
            if state is None:
                store.db.execute(
                    "INSERT INTO sec_history VALUES (?, ?, 0, ?)",
                    (symbol, digest, generation),
                )
            else:
                cursor = store.db.execute(
                    "UPDATE sec_history SET manifest_receipt = ?, next_index = 0, "
                    "generation = ? WHERE symbol = ? AND manifest_receipt = ? "
                    "AND next_index = ? AND generation = ?",
                    (digest, generation, symbol, state[0], state[1], state[2]),
                )
                if cursor.rowcount != 1:
                    raise ValueError("SEC history state changed")
            store._record("sec", body, received, events)
            store.db.execute(
                "INSERT INTO sec_history_manifests VALUES (?, ?, ?, ?)",
                (generation, symbol, digest, received.astimezone(UTC).isoformat()),
            )
        state = (digest, 0, generation)
    digest, index, generation = state
    manifest = store.db.execute(
        "SELECT source, received_at, body FROM receipts WHERE hash = ?", (digest,)
    ).fetchone()
    if (
        manifest is None
        or manifest[0] != "sec"
        or hashlib.sha256(b"sec\0" + manifest[2]).hexdigest() != digest
    ):
        raise ValueError("SEC history manifest receipt invalid")
    generation_receipt = store.db.execute(
        "SELECT manifest_receipt, received_at FROM sec_history_manifests "
        "WHERE symbol = ? AND generation = ?",
        (symbol, generation),
    ).fetchone()
    if (
        generation_receipt is None
        or generation_receipt[0] != digest
        or datetime.fromisoformat(generation_receipt[1])
        < datetime.fromisoformat(manifest[1])
    ):
        raise ValueError("SEC manifest generation receipt invalid")
    pages = _sec_file_names(json.loads(manifest[2]), cik)
    if not isinstance(index, int) or not 0 <= index <= len(pages):
        raise ValueError("SEC history cursor invalid")
    _verify_sec_progress(store, symbol, digest, generation, pages, index)
    fetched = 0
    while index < len(pages) and fetched < max_pages:
        url = f"https://data.sec.gov/submissions/{pages[index]}"
        body = _fetch_bytes(client, url, contact=contact)
        received = clock()
        raw_page = json.loads(body)
        events = tuple(
            replace(event, parent_receipt_key_sha256=digest)
            for event in sec_events(
                symbol, cik, {"cik": cik, "filings": {"recent": raw_page}}, received
            )
        )
        with store.db:
            cursor = store.db.execute(
                "UPDATE sec_history SET next_index = ? "
                "WHERE symbol = ? AND manifest_receipt = ? AND next_index = ? "
                "AND generation = ?",
                (index + 1, symbol, digest, index, generation),
            )
            if cursor.rowcount != 1:
                raise ValueError("SEC history state changed")
            page_receipt = hashlib.sha256(b"sec\0" + body).hexdigest()
            store.db.execute(
                "INSERT INTO sec_history_pages "
                "(symbol, manifest_receipt, generation, page_index, page_name, "
                "receipt_hash, received_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    symbol,
                    digest,
                    generation,
                    index,
                    pages[index],
                    page_receipt,
                    received.astimezone(UTC).isoformat(),
                ),
            )
            store._record("sec", body, received, events)
        index += 1
        fetched += 1
    return {
        "symbol": symbol,
        "manifest_receipt_sha256": digest,
        "manifest_received_at": generation_receipt[1],
        "pages_fetched": fetched,
        "next_index": index,
        "total_pages": len(pages),
        "complete": index == len(pages),
        "limitations": "Completeness covers only pages in the retained manifest; "
        "no historical availability or complete filing coverage is established.",
    }


def collect(
    store: Store,
    source: str,
    *,
    symbol: str | None = None,
    client: httpx.Client,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    contact: str | None = None,
) -> dict[str, object]:
    if source == "sec":
        headers = _sec_headers(contact)
        names = universe_by_symbol()
        if symbol not in names:
            raise ValueError("SEC collection requires a configured symbol")
        assert symbol is not None
        cik = names[symbol].cik
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    elif source in FEEDS and symbol is None:
        headers = {"User-Agent": USER_AGENT}
        url = FEEDS[source]
    else:
        raise ValueError("unknown source or unexpected symbol")
    body = bytearray()
    with client.stream("GET", url, headers=headers) as response:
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
    contact: str | None = None,
) -> dict[str, object]:
    """Fetch one known filing's primary text; no exhibit is assumed."""
    headers = _sec_headers(contact)
    selected = review(store, clock(), "reassessment", event_id=event_id)["evidence"]
    if not isinstance(selected, list) or len(selected) != 1:
        raise ValueError("SEC event is not available")
    row = selected[0]
    from drift.information.binding import sec_metadata_ancestor

    row = sec_metadata_ancestor(store, row)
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
    with client.stream("GET", url, headers=headers) as response:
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
    source_time = row.get("source_at")
    available_time = row.get("available_at")
    summary = row.get("summary")
    parent_receipt = row.get("receipt_key_sha256")
    if not all(
        isinstance(x, str)
        for x in (source_time, available_time, summary, parent_receipt)
    ):
        raise ValueError("SEC metadata fields are invalid")
    assert isinstance(source_time, str) and isinstance(available_time, str)
    assert isinstance(summary, str) and isinstance(parent_receipt, str)
    source_at = datetime.fromisoformat(source_time)
    if received < datetime.fromisoformat(available_time):
        raise ValueError("filing receipt precedes the parent event")
    event = Event(
        event_id=event_id,
        source="sec",
        symbol=symbol,
        source_at=source_at,
        received_at=received,
        available_at=max(source_at, received),
        url=url,
        summary=f"{summary.split(' Excerpt: ')[0]} Excerpt: {excerpt}",
        classification="announcement",
        parent_receipt_key_sha256=parent_receipt,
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
    contact: str | None = None,
) -> dict[str, object]:
    """Fetch a uniquely linked press release from a retained primary filing."""
    headers = _sec_headers(contact)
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
    with client.stream("GET", url, headers=headers) as response:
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

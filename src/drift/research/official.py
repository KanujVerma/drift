"""Bounded official-source information for isolated simulated decisions.

The receipt time is the earliest point at which this workflow can use a source.
Source text is untrusted, and a content hash is not proof of origin.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

FEEDS = {
    "fed": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "bls": "https://www.bls.gov/feed/cpi.rss",
}


@dataclass(frozen=True)
class Receipt:
    source: str
    url: str
    body: bytes
    received_at: datetime
    symbol: str | None = None

    def events(self) -> tuple[OfficialEvent, ...]:
        return events_from_receipt(
            self.source, self.body, self.received_at, symbol=self.symbol
        )


def capture(
    source: str,
    *,
    client: httpx.Client,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    symbol: str | None = None,
    contact: str | None = None,
) -> Receipt:
    """Capture a fixed official endpoint, with availability no earlier than receipt."""
    if source == "sec":
        from drift.research.universe import universe_by_symbol

        names = universe_by_symbol()
        if symbol is None or symbol not in names:
            raise ValueError("SEC requires a configured symbol")
        if (
            not isinstance(contact, str)
            or not re.fullmatch(
                r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
                contact,
            )
            or contact.lower().split("@")[-1]
            in {
                "example.com",
                "example.org",
                "example.net",
                "invalid",
                "test",
                "localhost",
            }
        ):
            raise ValueError("SEC collection requires a real contact email")
        url = f"https://data.sec.gov/submissions/CIK{names[symbol].cik}.json"
        agent = f"Drift research {contact}"
    elif source in FEEDS and symbol is None:
        url = FEEDS[source]
        agent = "Drift research"
    else:
        raise ValueError("unknown source or unexpected symbol")
    body = bytearray()
    with client.stream(
        "GET", url, headers={"User-Agent": agent}, follow_redirects=False
    ) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 2_000_000:
                raise ValueError("source response exceeds size bound")
    receipt = Receipt(source, url, bytes(body), _utc(clock()), symbol)
    receipt.events()  # Reject malformed responses before recording them.
    return receipt


@dataclass(frozen=True)
class OfficialEvent:
    event_id: str
    source: str
    source_url: str
    title: str
    source_at: datetime
    received_at: datetime
    available_at: datetime
    body_sha256: str
    symbol: str | None = None
    source_updated_at: datetime | None = None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("time must be timezone-aware")
    return value.astimezone(UTC)


def _official_url(value: str, host: str) -> bool:
    parts = urlsplit(value)
    return parts.scheme == "https" and parts.netloc == host and not parts.username


def events_from_receipt(
    source: str, body: bytes, received: datetime, *, symbol: str | None = None
) -> tuple[OfficialEvent, ...]:
    """Parse a single captured feed; never infer past availability from publication."""
    hosts = {"fed": "www.federalreserve.gov", "bls": "www.bls.gov"}
    if source not in {*hosts, "sec"} or len(body) > 2_000_000:
        raise ValueError("invalid source or oversized response")
    received = _utc(received)
    if source == "sec":
        return _sec_events(body, received, symbol)
    if symbol is not None:
        raise ValueError("feed does not accept a symbol")
    if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
        raise ValueError("DTD or entity declaration is not supported")
    root = ElementTree.fromstring(body)
    rows: list[OfficialEvent] = []
    digest = sha256(body).hexdigest()
    atom = "{http://www.w3.org/2005/Atom}"
    for item in root.findall(f"{atom}entry"):
        title = (item.findtext(f"{atom}title") or "").strip()
        link = item.find(f"{atom}link")
        url = "" if link is None else link.get("href", "")
        identity = (item.findtext(f"{atom}id") or url).strip()
        try:
            published = _utc(
                datetime.fromisoformat(
                    (item.findtext(f"{atom}published") or "").replace("Z", "+00:00")
                )
            )
            updated = _utc(
                datetime.fromisoformat(
                    (item.findtext(f"{atom}updated") or "").replace("Z", "+00:00")
                )
            )
        except ValueError, TypeError:
            continue
        if title and identity and _official_url(url, hosts[source]):
            content = item.find(f"{atom}content")
            excerpt = (
                " ".join(" ".join(content.itertext()).split())
                if content is not None
                else ""
            )
            rows.append(
                OfficialEvent(
                    f"{source}:{identity}",
                    source,
                    url,
                    (f"{title}. {excerpt}" if excerpt else title)[:800],
                    published,
                    received,
                    max(published, updated, received),
                    digest,
                    source_updated_at=updated,
                )
            )
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        identity = (item.findtext("guid") or url).strip()
        try:
            published = _utc(parsedate_to_datetime(item.findtext("pubDate") or ""))
        except ValueError, TypeError, IndexError, OverflowError:
            continue
        if title and identity and _official_url(url, hosts[source]):
            rows.append(
                OfficialEvent(
                    f"{source}:{identity}",
                    source,
                    url,
                    title[:400],
                    published,
                    received,
                    max(published, received),
                    digest,
                )
            )
    if len({row.event_id for row in rows}) != len(rows):
        raise ValueError("duplicate event identity in source")
    return tuple(rows)


def _sec_events(
    body: bytes, received: datetime, symbol: str | None
) -> tuple[OfficialEvent, ...]:
    from drift.research.universe import universe_by_symbol

    names = universe_by_symbol()
    if symbol is None or symbol not in names:
        raise ValueError("SEC requires a configured symbol")
    cik = names[symbol].cik
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("invalid SEC response")
    issuer = payload.get("cik")
    if (
        isinstance(issuer, bool)
        or not isinstance(issuer, (str, int))
        or not str(issuer).isdigit()
        or str(issuer).zfill(10) != cik
    ):
        raise ValueError("SEC issuer identity mismatch")
    tickers = payload.get("tickers")
    if tickers is not None and (not isinstance(tickers, list) or symbol not in tickers):
        raise ValueError("SEC ticker identity mismatch")
    filings = payload.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        raise ValueError("missing SEC recent filings")
    columns = [
        recent.get(k)
        for k in (
            "form",
            "accessionNumber",
            "acceptanceDateTime",
            "items",
            "primaryDocument",
        )
    ]
    if not all(isinstance(v, list) for v in columns):
        raise ValueError("misaligned SEC filing columns")
    if len({len(v) for v in columns if isinstance(v, list)}) != 1:
        raise ValueError("misaligned SEC filing columns")
    rows: list[OfficialEvent] = []
    for form, accession, acceptance, items, document in zip(*columns, strict=True):
        if (
            form not in {"8-K", "8-K/A"}
            or not isinstance(items, str)
            or "2.02" not in {v.strip() for v in items.split(",")}
            or not isinstance(accession, str)
            or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession)
            or not isinstance(document, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", document)
        ):
            continue
        try:
            published = _utc(datetime.fromisoformat(acceptance.replace("Z", "+00:00")))
        except AttributeError, TypeError, ValueError:
            continue
        url = (
            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
            f"{accession.replace('-', '')}/{document}"
        )
        rows.append(
            OfficialEvent(
                f"sec:{symbol}:{accession}",
                "sec",
                url,
                f"{symbol} {form} item 2.02 results; accession {accession}.",
                published,
                received,
                max(published, received),
                sha256(body).hexdigest(),
                symbol,
            )
        )
    return tuple(rows)


def select_events(
    events: tuple[OfficialEvent, ...], as_of: datetime, *, event_id: str | None = None
) -> tuple[OfficialEvent, ...]:
    """Select only received events, optionally for one reassessment."""
    as_of = _utc(as_of)
    selected: dict[str, OfficialEvent] = {}
    for row in events:
        if row.available_at > as_of or (
            event_id is not None and row.event_id != event_id
        ):
            continue
        prior = selected.get(row.event_id)
        if prior is None or row.received_at > prior.received_at:
            selected[row.event_id] = row
        elif row.received_at == prior.received_at and row != prior:
            raise ValueError("conflicting event versions at the same receipt time")
    return tuple(selected[key] for key in sorted(selected))


def changed_events(
    events: tuple[OfficialEvent, ...], since: datetime, as_of: datetime
) -> tuple[str, ...]:
    """Return newly available or changed events, excluding repeat receipts."""
    since, as_of = _utc(since), _utc(as_of)
    if since > as_of:
        raise ValueError("change window is inverted")
    before = {row.event_id: row for row in select_events(events, since)}

    def revision(row: OfficialEvent) -> tuple[object, ...]:
        return (
            row.source,
            row.symbol,
            row.source_url,
            row.title,
            row.source_at,
            row.source_updated_at,
        )

    changed: set[str] = set()
    times = sorted(
        {row.available_at for row in events if since < row.available_at <= as_of}
    )
    for when in times:
        after = {row.event_id: row for row in select_events(events, when)}
        changed.update(
            key
            for key, row in after.items()
            if key not in before or revision(before[key]) != revision(row)
        )
        before = after
    return tuple(sorted(changed))

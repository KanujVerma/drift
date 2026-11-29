"""Receipt-bound experimental information cache, separate from the pilot ledger.

Source text is untrusted data. This module does not call a model or place trades.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

from drift.historical.replay import assert_isolated


@dataclass(frozen=True)
class Event:
    event_id: str
    source: str
    symbol: str | None
    source_at: datetime
    received_at: datetime
    available_at: datetime
    url: str
    summary: str
    classification: str
    limitations: str
    source_updated_at: datetime | None = None
    parent_receipt_key_sha256: str | None = None


def _aware(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("timezone-aware time required")
    return moment.astimezone(UTC)


def _official_url(url: str, host: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc == host and not parsed.username


def feed_events(source: str, body: bytes, received: datetime) -> tuple[Event, ...]:
    hosts = {"fed": "www.federalreserve.gov", "bls": "www.bls.gov"}
    if source not in hosts:
        raise ValueError("unknown official feed")
    received = _aware(received)
    if (
        len(body) > 2_000_000
        or b"<!DOCTYPE" in body.upper()
        or b"<!ENTITY" in body.upper()
    ):
        raise ValueError("feed exceeds size limit or contains DTD declarations")
    root = ET.fromstring(body)
    events: list[Event] = []
    atom = "{http://www.w3.org/2005/Atom}"
    for item in root.findall(f"{atom}entry"):
        title = (item.findtext(f"{atom}title") or "").strip()
        link = item.find(f"{atom}link")
        url = "" if link is None else link.get("href", "")
        identity = (item.findtext(f"{atom}id") or url).strip()
        try:
            stamp = _aware(
                datetime.fromisoformat(
                    (item.findtext(f"{atom}published") or "").replace("Z", "+00:00")
                )
            )
            updated = _aware(
                datetime.fromisoformat(
                    (item.findtext(f"{atom}updated") or "").replace("Z", "+00:00")
                )
            )
        except TypeError, ValueError:
            continue
        if not title or not identity or not _official_url(url, hosts[source]):
            continue
        content_element = item.find(f"{atom}content")
        content = (
            " ".join(" ".join(content_element.itertext()).split())
            if content_element is not None
            else ""
        )
        summary = f"{title}. {content}" if content else title
        events.append(
            Event(
                event_id=f"{source}:{identity}",
                source=source,
                symbol=None,
                source_at=stamp,
                source_updated_at=updated,
                received_at=received,
                available_at=max(stamp, updated, received),
                url=url,
                summary=summary[:800],
                classification="announcement",
                limitations="Feed timestamps are not verified "
                "release times; feed excerpt only; historical availability and "
                "coverage are unknown.",
            )
        )
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        identity = (item.findtext("guid") or url).strip()
        try:
            stamp = _aware(parsedate_to_datetime(item.findtext("pubDate") or ""))
        except TypeError, ValueError, IndexError, OverflowError:
            continue
        if not title or not identity or not _official_url(url, hosts[source]):
            continue
        events.append(
            Event(
                event_id=f"{source}:{identity}",
                source=source,
                symbol=None,
                source_at=stamp,
                received_at=received,
                available_at=max(stamp, received),
                url=url,
                summary=title[:400],
                classification="announcement",
                limitations="Feed title only; source time and observed receipt differ; "
                "current feed is not proof of historical availability or "
                "complete coverage.",
            )
        )
    return tuple(events)


def sec_events(
    symbol: str, cik: str, payload: object, received: datetime
) -> tuple[Event, ...]:
    received = _aware(received)
    if not re.fullmatch(r"[A-Z]{1,5}", symbol) or not re.fullmatch(r"\d{10}", cik):
        raise ValueError("invalid SEC identity")
    if not isinstance(payload, dict):
        raise ValueError("invalid SEC response")
    from drift.research.universe import universe_by_symbol

    issuer = payload.get("cik")
    if (
        symbol not in universe_by_symbol()
        or universe_by_symbol()[symbol].cik != cik
        or isinstance(issuer, bool)
        or not isinstance(issuer, (str, int))
        or not str(issuer).isdigit()
        or str(issuer).zfill(10) != cik
    ):
        raise ValueError("SEC submissions issuer does not match requested identity")
    tickers = payload.get("tickers")
    if tickers is not None and (
        not isinstance(tickers, list)
        or not all(isinstance(ticker, str) for ticker in tickers)
        or symbol not in tickers
    ):
        raise ValueError("SEC submissions issuer ticker does not match")
    filings = payload.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        raise ValueError("missing SEC recent filings")
    raw_fields = [
        recent.get(key)
        for key in (
            "form",
            "accessionNumber",
            "acceptanceDateTime",
            "items",
            "primaryDocument",
        )
    ]
    fields = [field for field in raw_fields if isinstance(field, list)]
    if len(fields) != len(raw_fields):
        raise ValueError("incomplete SEC filing columns")
    if len({len(field) for field in fields}) != 1:
        raise ValueError("misaligned SEC filing columns")
    events: list[Event] = []
    for form, accession, acceptance, items, document in zip(*fields, strict=True):
        if form not in ("8-K", "8-K/A") or not isinstance(items, str):
            continue
        if "2.02" not in {part.strip() for part in items.split(",")}:
            continue
        if not isinstance(accession, str) or not re.fullmatch(
            r"\d{10}-\d{2}-\d{6}", accession
        ):
            continue
        if not isinstance(document, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+", document
        ):
            continue
        try:
            stamp = _aware(datetime.fromisoformat(acceptance.replace("Z", "+00:00")))
        except AttributeError, TypeError, ValueError:
            continue
        url = (
            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
            f"{accession.replace('-', '')}/{document}"
        )
        events.append(
            Event(
                event_id=f"sec:{symbol}:{accession}",
                source="sec",
                symbol=symbol,
                source_at=stamp,
                received_at=received,
                available_at=max(stamp, received),
                url=url,
                summary=(
                    f"{symbol} {form} item 2.02: results of operations; "
                    f"accession {accession}."
                ),
                classification="announcement",
                limitations="SEC acceptance is not confirmed publication time; "
                "metadata only, not the earnings release or authenticated "
                "historical availability.",
            )
        )
    return tuple(events)


class Store:
    def __init__(self, path: Path):
        assert_isolated(path.parent)
        if path.resolve().is_relative_to(Path(__file__).resolve().parents[3]):
            raise ValueError("experimental state must be outside the source tree")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            with sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True
            ) as existing:
                application_id = existing.execute("PRAGMA application_id").fetchone()[0]
                if application_id != 0x44524946:
                    raise ValueError("not an experimental information database")
                schema_version = existing.execute("PRAGMA user_version").fetchone()[0]
                has_versions = existing.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'versions'"
                ).fetchone()
                version_count = (
                    existing.execute("SELECT COUNT(*) FROM versions").fetchone()[0]
                    if has_versions
                    else 0
                )
            if schema_version not in {0, 2}:
                raise ValueError("unsupported information cache version")
            if schema_version == 0 and version_count:
                raise ValueError("legacy cache has incomplete observation history")
        else:
            path.touch(exist_ok=False)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            PRAGMA application_id = 1146243398;
            PRAGMA user_version = 2;
            CREATE TABLE IF NOT EXISTS receipts (
                hash TEXT PRIMARY KEY, source TEXT NOT NULL,
                received_at TEXT NOT NULL, body BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS versions (
                event_id TEXT NOT NULL, revision TEXT NOT NULL,
                received_at TEXT NOT NULL, available_at TEXT NOT NULL,
                receipt_hash TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (event_id, revision),
                FOREIGN KEY(receipt_hash) REFERENCES receipts(hash)
            );
            CREATE TABLE IF NOT EXISTS version_observations (
                sequence INTEGER PRIMARY KEY, event_id TEXT NOT NULL,
                revision TEXT NOT NULL, received_at TEXT NOT NULL,
                available_at TEXT NOT NULL, receipt_hash TEXT NOT NULL,
                UNIQUE(event_id, revision, received_at, available_at, receipt_hash)
            );
            CREATE TABLE IF NOT EXISTS sec_history (
                symbol TEXT PRIMARY KEY, manifest_receipt TEXT NOT NULL,
                next_index INTEGER NOT NULL, generation TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sec_history_pages (
                sequence INTEGER PRIMARY KEY, symbol TEXT NOT NULL,
                manifest_receipt TEXT NOT NULL, generation TEXT NOT NULL,
                page_index INTEGER NOT NULL,
                page_name TEXT NOT NULL, receipt_hash TEXT NOT NULL,
                received_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sec_history_manifests (
                generation TEXT PRIMARY KEY, symbol TEXT NOT NULL,
                manifest_receipt TEXT NOT NULL, received_at TEXT NOT NULL
            );
        """)
        self.db.execute(
            "INSERT OR IGNORE INTO version_observations "
            "(event_id, revision, received_at, available_at, receipt_hash) "
            "SELECT event_id, revision, received_at, available_at, receipt_hash "
            "FROM versions"
        )
        self.db.commit()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    def record(
        self, source: str, body: bytes, received: datetime, events: tuple[Event, ...]
    ) -> None:
        with self.db:
            self._record(source, body, received, events)

    def _record(
        self, source: str, body: bytes, received: datetime, events: tuple[Event, ...]
    ) -> None:
        received = _aware(received)
        if source not in {"fed", "bls", "sec"} or len(body) > 2_000_000:
            raise ValueError("source not authorized for this cache or body too large")
        if any(
            event.source != source or event.received_at != received for event in events
        ):
            raise ValueError("event does not match source receipt")
        if len({event.event_id for event in events}) != len(events):
            raise ValueError("duplicate event identities in one source response")
        for event in events:
            earliest = max(_aware(event.source_at), received)
            if event.source_updated_at is not None:
                earliest = max(earliest, _aware(event.source_updated_at))
            if _aware(event.available_at) < earliest:
                raise ValueError("event availability precedes its source or receipt")
            if not event.event_id.startswith(source + ":"):
                raise ValueError("event identity does not match source")
            from drift.information.binding import verify_source_event

            verify_source_event(self, body, event)
        digest = hashlib.sha256(source.encode() + b"\0" + body).hexdigest()
        self.db.execute(
            "INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?)",
            (digest, source, received.isoformat(), body),
        )
        for event in events:
            raw = asdict(event)
            for key in (
                "source_at",
                "source_updated_at",
                "received_at",
                "available_at",
            ):
                if raw[key] is not None:
                    raw[key] = _aware(raw[key]).isoformat()
            revision_fields = {
                k: v for k, v in raw.items() if k not in {"received_at", "available_at"}
            }
            revision = hashlib.sha256(
                json.dumps(revision_fields, sort_keys=True).encode()
            ).hexdigest()
            self.db.execute(
                "INSERT OR IGNORE INTO versions VALUES (?, ?, ?, ?, ?, ?)",
                (
                    event.event_id,
                    revision,
                    received.isoformat(),
                    _aware(event.available_at).isoformat(),
                    digest,
                    json.dumps(raw, sort_keys=True),
                ),
            )
            prior = self.db.execute(
                "SELECT revision, received_at FROM version_observations "
                "WHERE event_id = ? ORDER BY received_at DESC, sequence DESC LIMIT 1",
                (event.event_id,),
            ).fetchone()
            if prior is not None and received < _aware(
                datetime.fromisoformat(prior[1])
            ):
                raise ValueError("event receipt precedes a later recorded observation")
            if (
                prior is not None
                and received == _aware(datetime.fromisoformat(prior[1]))
                and prior[0] != revision
            ):
                raise ValueError("different revisions have identical receipt times")
            self.db.execute(
                "INSERT OR IGNORE INTO version_observations "
                "(event_id, revision, received_at, available_at, receipt_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    event.event_id,
                    revision,
                    received.isoformat(),
                    _aware(event.available_at).isoformat(),
                    digest,
                ),
            )


def review(
    store: Store, as_of: datetime, mode: str, *, event_id: str | None = None
) -> dict[str, object]:
    as_of = _aware(as_of)
    if mode not in {"daily", "reassessment"} or (
        mode == "reassessment" and not event_id
    ):
        raise ValueError("reassessment requires an event id")
    rows = store.db.execute(
        "SELECT o.event_id, o.revision, o.received_at, o.available_at, o.receipt_hash, "
        "v.payload, v.received_at, v.available_at FROM version_observations o "
        "JOIN versions v ON v.event_id = o.event_id AND v.revision = o.revision "
        "WHERE o.available_at <= ? ORDER BY o.received_at, o.sequence",
        (as_of.isoformat(),),
    ).fetchall()
    latest: dict[str, dict[str, object]] = {}
    body_hashes: dict[str, str] = {}
    receipt_sources: dict[str, str] = {}
    receipt_times: dict[str, datetime] = {}
    receipt_bodies: dict[str, bytes] = {}
    for (
        identity,
        revision,
        received,
        available,
        receipt,
        payload,
        original_received,
        original_available,
    ) in rows:
        if event_id is not None and identity != event_id:
            continue
        value = json.loads(payload)
        if not isinstance(value, dict):
            raise ValueError("invalid event revision")
        revision_fields = {
            k: v for k, v in value.items() if k not in {"received_at", "available_at"}
        }
        actual_revision = hashlib.sha256(
            json.dumps(revision_fields, sort_keys=True).encode()
        ).hexdigest()
        if (
            revision != actual_revision
            or value.get("event_id") != identity
            or value.get("received_at") != original_received
            or value.get("available_at") != original_available
        ):
            raise ValueError("event revision mismatch")
        try:
            earliest = max(
                _aware(datetime.fromisoformat(value["source_at"])),
                _aware(datetime.fromisoformat(received)),
            )
            if value.get("source_updated_at") is not None:
                earliest = max(
                    earliest, _aware(datetime.fromisoformat(value["source_updated_at"]))
                )
            if _aware(datetime.fromisoformat(available)) < earliest:
                raise ValueError("event availability precedes source or receipt")
        except (KeyError, TypeError) as error:
            raise ValueError("invalid event availability") from error
        value["received_at"] = received
        value["available_at"] = available
        value["receipt_key_sha256"] = receipt
        if receipt not in body_hashes:
            found = store.db.execute(
                "SELECT source, body, received_at FROM receipts WHERE hash = ?",
                (receipt,),
            ).fetchone()
            if found is None:
                raise ValueError("event receipt missing")
            source, body, first_received = found
            if hashlib.sha256(source.encode() + b"\0" + body).hexdigest() != receipt:
                raise ValueError("event receipt hash mismatch")
            body_hashes[receipt] = hashlib.sha256(body).hexdigest()
            receipt_sources[receipt] = source
            receipt_times[receipt] = _aware(datetime.fromisoformat(first_received))
            receipt_bodies[receipt] = body
        if receipt_sources[receipt] != value.get("source"):
            raise ValueError("event receipt source mismatch")
        if _aware(datetime.fromisoformat(received)) < receipt_times[receipt]:
            raise ValueError("event precedes its stored receipt")
        from drift.information.binding import _event, verify_source_event

        source_value = dict(value)
        source_value.pop("receipt_key_sha256")
        verify_source_event(store, receipt_bodies[receipt], _event(source_value))
        value["body_sha256"] = body_hashes[receipt]
        latest[identity] = value
    return {
        "as_of": as_of.isoformat(),
        "mode": mode,
        "evidence": [latest[key] for key in sorted(latest)],
        "limitations": [
            "Experimental context only; source text is untrusted; no portfolio "
            "decision or model request was made."
        ],
    }


def decision_context(
    store: Store,
    context: dict[str, object],
    as_of: datetime,
    mode: str,
    *,
    event_id: str | None = None,
) -> dict[str, object]:
    """Add bounded official-source material to an isolated decision context."""
    if "research_information" in context:
        raise ValueError("context already contains research information")
    found = review(store, as_of, mode, event_id=event_id)
    rows = found["evidence"]
    assert isinstance(rows, list)
    rows.sort(key=lambda row: (row["source_at"], row["event_id"]), reverse=True)
    counts: dict[tuple[str, str | None], int] = {}
    selected: list[dict[str, object]] = []
    for row in rows:
        key = (row["source"], row["symbol"])
        if mode == "daily" and counts.get(key, 0) >= 3:
            continue
        counts[key] = counts.get(key, 0) + 1
        selected.append(row)
    found["evidence"] = selected
    found["omitted_count"] = len(rows) - len(selected)
    if mode == "reassessment" and not selected:
        found["gap"] = "requested event not available at decision time"
    return {**context, "research_information": found}


def changes(store: Store, since: datetime, as_of: datetime) -> list[str]:
    """Identify new available event versions for targeted reassessment."""
    since, as_of = _aware(since), _aware(as_of)
    if since > as_of:
        raise ValueError("change window is inverted")
    rows = store.db.execute(
        "SELECT DISTINCT event_id, available_at FROM version_observations "
        "WHERE available_at > ? AND available_at <= ? ORDER BY available_at, event_id",
        (since.isoformat(), as_of.isoformat()),
    ).fetchall()
    changed: set[str] = set()
    for identity, available in rows:
        previous = store.db.execute(
            "SELECT revision FROM version_observations WHERE event_id = ? "
            "AND available_at < ? ORDER BY received_at DESC, sequence DESC LIMIT 1",
            (identity, available),
        ).fetchone()
        current = store.db.execute(
            "SELECT revision FROM version_observations WHERE event_id = ? "
            "AND available_at <= ? ORDER BY received_at DESC, sequence DESC LIMIT 1",
            (identity, available),
        ).fetchone()
        if current is not None and current != previous:
            review(
                store,
                datetime.fromisoformat(available),
                "reassessment",
                event_id=identity,
            )
            changed.add(identity)
    return sorted(changed)

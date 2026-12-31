import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from test_ledger import valid_event_input
from test_manager_cycle import _mandate, _packet

from drift.domain.events import AuditEvent
from drift.errors import LedgerIntegrityError
from drift.ledger.sqlite import SQLiteLedger
from drift.manager._verified_cache import (
    _CACHE,
    clear_verified_events_cache,
    verified_events_cached,
)
from drift.manager.book import clear_load_inputs_cache, load_inputs
from drift.manager.service import PortfolioManager


def test_verified_events_cache_hits_unchanged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_verified_events_cache()
    ledger = SQLiteLedger(tmp_path / "book.sqlite")
    ledger.append(valid_event_input())
    calls = 0
    original = SQLiteLedger.verified_events

    def spy(self: SQLiteLedger) -> tuple[AuditEvent, ...]:
        nonlocal calls
        calls += 1
        return original(self)

    monkeypatch.setattr(SQLiteLedger, "verified_events", spy)
    first = verified_events_cached(ledger)
    second = verified_events_cached(ledger)
    assert first == second
    assert first is second
    assert calls == 1


def test_verified_events_cache_invalidates_on_append_and_tamper(
    tmp_path: Path,
) -> None:
    clear_verified_events_cache()
    path = tmp_path / "book.sqlite"
    ledger = SQLiteLedger(path)
    first_event = ledger.append(valid_event_input())
    assert len(verified_events_cached(ledger)) == 1

    second_event = ledger.append(
        valid_event_input(
            event_id=UUID("01941f29-7c00-7abc-8def-123456789abd"),
            timestamp=datetime(2026, 1, 2, tzinfo=UTC),
        )
    )
    updated = verified_events_cached(ledger)
    assert [event.event_id for event in updated] == [
        first_event.event_id,
        second_event.event_id,
    ]

    with sqlite3.connect(path) as connection:
        connection.execute("DROP TRIGGER audit_event_checkpoints_no_update")
        connection.execute(
            "UPDATE audit_event_checkpoints SET event_hash = ?",
            ("f" * 64,),
        )
    SQLiteLedger(path)
    with pytest.raises(LedgerIntegrityError, match="checkpoint hash mismatch"):
        verified_events_cached(ledger)


def test_verified_events_cache_bypasses_when_sidecar_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_verified_events_cache()
    path = tmp_path / "book.sqlite"
    ledger = SQLiteLedger(path)
    ledger.append(valid_event_input())
    calls = 0
    original = SQLiteLedger.verified_events

    def spy(self: SQLiteLedger) -> tuple[AuditEvent, ...]:
        nonlocal calls
        calls += 1
        return original(self)

    monkeypatch.setattr(SQLiteLedger, "verified_events", spy)
    verified_events_cached(ledger)
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        sidecar.write_bytes(b"")
        try:
            verified_events_cached(ledger)
        finally:
            sidecar.unlink()
    assert calls == 3


def test_load_inputs_cache_uses_exact_opening_event_identity(tmp_path: Path) -> None:
    clear_verified_events_cache()
    clear_load_inputs_cache()
    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, _packet(), _mandate())
    events = verified_events_cached(SQLiteLedger.open_existing(path))
    first = load_inputs(events)
    second = load_inputs(events)
    assert second is first

    cloned_opening = events[0].model_copy()
    assert cloned_opening == events[0]
    assert cloned_opening is not events[0]
    third = load_inputs((cloned_opening, *events[1:]))
    assert third == first
    assert third is not first


def test_verified_events_cache_evicts_prior_digest_for_same_path(
    tmp_path: Path,
) -> None:
    clear_verified_events_cache()
    path = tmp_path / "book.sqlite"
    ledger = SQLiteLedger(path)
    ledger.append(valid_event_input())
    verified_events_cached(ledger)
    assert sum(1 for existing in _CACHE if existing[0] == path.resolve()) == 1

    ledger.append(
        valid_event_input(
            event_id=UUID("01941f29-7c00-7abc-8def-123456789abe"),
            timestamp=datetime(2026, 1, 2, tzinfo=UTC),
        )
    )
    verified_events_cached(ledger)
    matching = [existing for existing in _CACHE if existing[0] == path.resolve()]
    assert len(matching) == 1


def test_replay_skips_thaw_for_non_effect_events_and_caches_ingests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager import book
    from drift.manager.book import (
        INGEST,
        PROSPECTIVE_REVIEW,
        append_manager_event,
        packet_through,
        replay,
    )

    clear_verified_events_cache()
    clear_load_inputs_cache()
    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, _packet(), _mandate())
    ledger = SQLiteLedger(path, create_schema=False)
    evs = ledger.verified_events()
    review_payload: dict[str, book.Json] = {
        "review_marker": "skip-me",
        "context": {"evidence": []},
    }
    ingest_payload: dict[str, book.Json] = {
        "evidence": [
            {
                "evidence_id": "ev-cached-1",
                "kind": "news",
                "symbol": "ACME",
                "observed_at": "2026-01-05T14:50:00+00:00",
                "available_at": "2026-01-05T14:55:00+00:00",
                "limitations": ["fixture"],
                "summary": "Cached ingest row",
                "source_label": "fixture",
                "price": None,
                "price_role": None,
                "source_url": None,
            }
        ],
        "benchmark": [],
    }
    rev_event = append_manager_event(
        ledger,
        book_id=evs[0].entity_id,
        event_type=PROSPECTIVE_REVIEW,
        dedup_key="test:rev:1",
        timestamp=datetime(2026, 1, 5, 16, 0, tzinfo=UTC),
        payload=review_payload,
        expected_previous_hash=evs[-1].event_hash,
    )
    append_manager_event(
        ledger,
        book_id=evs[0].entity_id,
        event_type=INGEST,
        dedup_key="test:ing:1",
        timestamp=datetime(2026, 1, 5, 16, 5, tzinfo=UTC),
        payload=ingest_payload,
        expected_previous_hash=rev_event.event_hash,
    )
    events = verified_events_cached(ledger)
    loaded_rev, loaded_ing = events[1], events[2]
    thawed_ids: list[int] = []
    original_thaw = book.thaw

    def spy_thaw(payload: object) -> dict[str, book.Json]:
        thawed_ids.append(id(payload))
        return original_thaw(payload)

    monkeypatch.setattr(book, "thaw", spy_thaw)
    replay(events)
    assert id(loaded_rev.payload) not in thawed_ids
    assert id(loaded_ing.payload) not in thawed_ids

    thawed_ids.clear()
    first_pkt = packet_through(events)
    assert id(loaded_ing.payload) in thawed_ids
    thawed_ids.clear()
    second_pkt = packet_through(events)
    assert id(loaded_ing.payload) not in thawed_ids
    assert second_pkt == first_pkt

    cloned_ing = loaded_ing.model_copy()
    assert cloned_ing is not loaded_ing
    thawed_ids.clear()
    third_pkt = packet_through((events[0], loaded_rev, cloned_ing))
    assert id(cloned_ing.payload) in thawed_ids
    assert third_pkt == first_pkt

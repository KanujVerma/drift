from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict, cast

import pytest

from drift.information.workflow import (
    Store,
    feed_events,
    sec_events,
)
from drift.information.workflow import (
    review as _review,
)

NOW = datetime(2026, 11, 29, 10, tzinfo=UTC)


class ReviewResult(TypedDict):
    evidence: list[dict[str, Any]]


def review(
    store: Store, as_of: datetime, mode: str, *, event_id: str | None = None
) -> ReviewResult:
    result = _review(store, as_of, mode, event_id=event_id)
    evidence = result["evidence"]
    assert isinstance(evidence, list)
    assert all(isinstance(row, dict) for row in evidence)
    return cast(ReviewResult, result)


def _fed_fixture(entries: list[tuple[str, str, datetime]]) -> bytes:
    from email.utils import format_datetime
    from xml.sax.saxutils import escape

    items = "".join(
        f"<item><guid>{escape(identity)}</guid><title>{escape(title)}</title>"
        f"<link>https://www.federalreserve.gov/{escape(identity)}</link>"
        f"<pubDate>{format_datetime(stamp, usegmt=True)}</pubDate></item>"
        for identity, title, stamp in entries
    )
    return f"<rss><channel>{items}</channel></rss>".encode()


def test_late_duplicate_observation_prevents_out_of_order_revision(
    tmp_path: Path,
) -> None:
    original = _fed_fixture([("one", "Original", NOW - timedelta(days=1))])
    revised = original.replace(b"Original", b"Changed")
    with Store(tmp_path / "research.sqlite") as store:
        for stamp, body in ((NOW, original), (NOW + timedelta(minutes=20), original)):
            store.record("fed", body, stamp, feed_events("fed", body, stamp))
        late = NOW + timedelta(minutes=15)
        with pytest.raises(ValueError, match="precedes"):
            store.record("fed", revised, late, feed_events("fed", revised, late))
        assert (
            review(store, NOW + timedelta(minutes=20), "daily")["evidence"][0][
                "summary"
            ]
            == "Original"
        )


def test_different_revisions_at_identical_receipt_time_are_rejected(
    tmp_path: Path,
) -> None:
    original = _fed_fixture([("one", "Original", NOW - timedelta(days=1))])
    revised = original.replace(b"Original", b"Changed")
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", original, NOW, feed_events("fed", original, NOW))
        with pytest.raises(ValueError, match="identical.*receipt"):
            store.record("fed", revised, NOW, feed_events("fed", revised, NOW))
        assert review(store, NOW, "daily")["evidence"][0]["summary"] == "Original"


def test_older_observation_becoming_available_late_does_not_trigger_stale_change(
    tmp_path: Path,
) -> None:
    from drift.information.workflow import changes

    later_release = _fed_fixture([("one", "Older", NOW + timedelta(minutes=5))])
    newer = _fed_fixture([("one", "Newer", NOW)])
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", later_release, NOW, feed_events("fed", later_release, NOW))
        later = NOW + timedelta(minutes=1)
        store.record("fed", newer, later, feed_events("fed", newer, later))
        assert review(store, later, "daily")["evidence"][0]["summary"] == "Newer"
        assert changes(store, later, NOW + timedelta(minutes=5)) == []


def test_sec_submissions_reject_issuer_mismatch() -> None:
    payload = {
        "cik": "0000789019",
        "tickers": ["MSFT"],
        "filings": {
            "recent": {
                "form": ["8-K"],
                "accessionNumber": ["0000789019-26-000001"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
                "items": ["2.02"],
                "primaryDocument": ["release.htm"],
            }
        },
    }
    with pytest.raises(ValueError, match="issuer"):
        sec_events("AAPL", "0000320193", payload, NOW)


def test_sec_archived_rows_cannot_be_used_without_manifest_binding(
    tmp_path: Path,
) -> None:
    import json
    from dataclasses import replace

    page = {
        "form": ["8-K"],
        "accessionNumber": ["0000789019-26-000001"],
        "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
        "items": ["2.02"],
        "primaryDocument": ["release.htm"],
    }
    wrapped = {"cik": "0000320193", "filings": {"recent": page}}
    events = tuple(
        replace(event, parent_receipt_key_sha256="0" * 64)
        for event in sec_events("AAPL", "0000320193", wrapped, NOW)
    )
    with Store(tmp_path / "research.sqlite") as store:
        with pytest.raises(ValueError, match="source.*deriv"):
            store.record("sec", json.dumps(page).encode(), NOW, events)


def test_legacy_cache_with_unrecorded_duplicate_history_fails_closed(
    tmp_path: Path,
) -> None:
    import sqlite3

    path = tmp_path / "research.sqlite"
    body = _fed_fixture([("one", "Original", NOW - timedelta(days=1))])
    with Store(path) as store:
        store.record("fed", body, NOW, feed_events("fed", body, NOW))
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 0")
    with pytest.raises(ValueError, match="legacy.*observation"):
        Store(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM versions").fetchone() == (1,)


def test_fed_and_bls_receipt_and_revision_are_visible_only_after_receipt(
    tmp_path: Path,
) -> None:
    from drift.information.workflow import changes

    fed = b"""<rss>
<channel>
<item>
<guid>fed-1</guid>
<title>FOMC statement</title>
<link>
https://www.federalreserve.gov/newsevents/pressreleases/monetary20261118a.htm
</link>
<pubDate>Wed, 18 Nov 2026 19:00:00 GMT</pubDate>
</item>
</channel>
</rss>"""
    bls = b"""<rss>
<channel>
<item>
<guid>bls-1</guid>
<title>Consumer Price Index</title>
<link>https://www.bls.gov/news.release/cpi.htm</link>
<pubDate>Tue, 10 Nov 2026 13:30:00 GMT</pubDate>
</item>
</channel>
</rss>"""
    with Store(tmp_path / "research.sqlite") as store:
        for source, body in (("fed", fed), ("bls", bls)):
            store.record(source, body, NOW, feed_events(source, body, NOW))
        assert not review(store, NOW - timedelta(seconds=1), "daily")["evidence"]
        context = review(store, NOW, "daily")
        assert {row["source"] for row in context["evidence"]} == {"fed", "bls"}
        assert all(
            row["classification"] == "announcement" for row in context["evidence"]
        )
        assert all(
            row["available_at"] == NOW.isoformat() for row in context["evidence"]
        )
        store.record(
            "fed",
            fed,
            NOW + timedelta(minutes=1),
            feed_events("fed", fed, NOW + timedelta(minutes=1)),
        )
        assert len(review(store, NOW + timedelta(minutes=1), "daily")["evidence"]) == 2
        assert changes(store, NOW, NOW + timedelta(minutes=1)) == []
        revised = fed.replace(b"FOMC statement", b"Revised FOMC statement")
        later = NOW + timedelta(minutes=2)
        store.record("fed", revised, later, feed_events("fed", revised, later))
        assert (
            next(
                row
                for row in review(store, NOW, "daily")["evidence"]
                if row["source"] == "fed"
            )["summary"]
            == "FOMC statement"
        )
        assert (
            next(
                row
                for row in review(store, later, "daily")["evidence"]
                if row["source"] == "fed"
            )["summary"]
            == "Revised FOMC statement"
        )
        targeted = review(store, later, "reassessment", event_id="fed:fed-1")
        assert [row["event_id"] for row in targeted["evidence"]] == ["fed:fed-1"]


def test_reverting_a_source_revision_is_visible_and_reported_as_change(
    tmp_path: Path,
) -> None:
    from drift.information.workflow import changes

    original = b"""<rss><channel><item><guid>fed-1</guid><title>Original</title>
    <link>https://www.federalreserve.gov/example</link>
    <pubDate>Wed, 18 Nov 2026 19:00:00 GMT</pubDate></item></channel></rss>"""
    revised = original.replace(b"Original", b"Changed")
    with Store(tmp_path / "research.sqlite") as store:
        for i, body in enumerate((original, revised, original)):
            stamp = NOW + timedelta(minutes=i)
            store.record("fed", body, stamp, feed_events("fed", body, stamp))
        assert (
            review(store, NOW + timedelta(minutes=1), "daily")["evidence"][0]["summary"]
            == "Changed"
        )
        assert (
            review(store, NOW + timedelta(minutes=2), "daily")["evidence"][0]["summary"]
            == "Original"
        )
        assert changes(
            store, NOW + timedelta(minutes=1), NOW + timedelta(minutes=2)
        ) == ["fed:fed-1"]


def test_sec_earnings_detection_uses_item_and_preserves_acceptance_and_receipt(
    tmp_path: Path,
) -> None:
    import json

    payload = {
        "cik": "0000320193",
        "filings": {
            "recent": {
                "form": ["8-K", "8-K"],
                "accessionNumber": ["0000320193-26-000001", "0000320193-26-000002"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z", "2026-11-27T13:00:00Z"],
                "items": ["2.02,9.01", "5.02"],
                "primaryDocument": ["release.htm", "other.htm"],
            }
        },
    }
    events = sec_events("AAPL", "0000320193", payload, NOW)
    assert len(events) == 1
    assert events[0].source_at == datetime(2026, 11, 27, 12, tzinfo=UTC)
    assert events[0].available_at == NOW
    assert "acceptance" in events[0].limitations
    with Store(tmp_path / "research.sqlite") as store:
        store.record("sec", json.dumps(payload).encode(), NOW, events)
        context = review(store, NOW, "reassessment", event_id=events[0].event_id)
        assert context["evidence"][0]["symbol"] == "AAPL"
        assert context["evidence"][0]["classification"] == "announcement"


def test_sec_metadata_cannot_claim_a_fact_absent_from_its_receipt(
    tmp_path: Path,
) -> None:
    import json
    from dataclasses import replace

    payload = {
        "cik": "0000320193",
        "filings": {
            "recent": {
                "form": ["8-K"],
                "accessionNumber": ["0000320193-26-000001"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
                "items": ["2.02"],
                "primaryDocument": ["release.htm"],
            }
        },
    }
    (event,) = sec_events("AAPL", "0000320193", payload, NOW)
    with Store(tmp_path / "research.sqlite") as store:
        with pytest.raises(ValueError, match="source.*deriv"):
            store.record(
                "sec",
                json.dumps(payload).encode(),
                NOW,
                (replace(event, summary="Invented earnings surprise"),),
            )
        assert store.db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (0,)


def test_untrusted_feed_links_and_undated_items_fail_closed() -> None:
    bad = b"<rss><channel><item><guid>x</guid><title>Test</title><link>https://evil.example/a</link></item></channel></rss>"
    assert feed_events("fed", bad, NOW) == ()
    with pytest.raises(ValueError):
        feed_events("other", bad, NOW)


def test_store_refuses_an_existing_unrelated_database(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "research.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE owned_by_user (value TEXT)")
        db.execute("INSERT INTO owned_by_user VALUES ('preserve')")
    with pytest.raises(ValueError, match="experimental"):
        Store(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM owned_by_user").fetchone() == ("preserve",)
        assert (
            db.execute(
                "SELECT name FROM sqlite_master WHERE name='receipts'"
            ).fetchone()
            is None
        )


def test_news_without_retention_rights_is_not_stored(tmp_path: Path) -> None:
    with Store(tmp_path / "research.sqlite") as store:
        with pytest.raises(ValueError, match="not authorized"):
            store.record("alpaca", b"unlicensed news content", NOW, ())
        assert store.db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (0,)


def test_bls_atom_uses_published_and_revision_times() -> None:
    body = b"""<feed xmlns="http://www.w3.org/2005/Atom">
<entry>
<id>cpi-1</id>
<title>CPI rises</title>
<link href="https://www.bls.gov/news.release/archives/cpi_11102026.htm"/>
<published>2026-11-10T07:55:47-05:00</published>
<updated>2026-11-29T10:30:00Z</updated>
</entry>
</feed>"""
    (event,) = feed_events("bls", body, NOW)
    assert event.source_at == datetime(2026, 11, 10, 12, 55, 47, tzinfo=UTC)
    assert event.available_at == datetime(2026, 11, 29, 10, 30, tzinfo=UTC)
    assert "not verified" in event.limitations


def test_daily_context_limits_old_events_and_reassessment_selects_one(
    tmp_path: Path,
) -> None:
    from drift.information.workflow import decision_context

    with Store(tmp_path / "research.sqlite") as store:
        body = _fed_fixture(
            [(str(i), f"announcement {i}", NOW - timedelta(days=i)) for i in range(5)]
        )
        store.record("fed", body, NOW, feed_events("fed", body, NOW))
        context = decision_context(store, {"book": {"cash": "10000"}}, NOW, "daily")
        book = context["book"]
        information = context["research_information"]
        assert isinstance(book, dict)
        assert isinstance(information, dict)
        assert book["cash"] == "10000"
        assert len(information["evidence"]) == 3
        assert information["omitted_count"] == 2
        assert [row["event_id"] for row in information["evidence"]] == [
            "fed:0",
            "fed:1",
            "fed:2",
        ]
        targeted = decision_context(store, {}, NOW, "reassessment", event_id="fed:4")
        targeted_information = targeted["research_information"]
        assert isinstance(targeted_information, dict)
        assert targeted_information["evidence"][0]["event_id"] == "fed:4"


def test_new_event_detection_respects_both_receipt_and_source_clock(
    tmp_path: Path,
) -> None:
    from drift.information.workflow import changes

    future = NOW + timedelta(minutes=5)
    body = _fed_fixture([("future", "future", future)])
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, NOW, feed_events("fed", body, NOW))
        assert changes(store, NOW - timedelta(seconds=1), NOW) == []
        assert changes(store, NOW, future) == ["fed:future"]


def test_store_rejects_event_available_before_receipt(tmp_path: Path) -> None:
    from drift.information.workflow import Event

    event = Event(
        event_id="fed:1",
        source="fed",
        symbol=None,
        source_at=NOW - timedelta(days=1),
        received_at=NOW,
        available_at=NOW - timedelta(hours=1),
        url="https://www.federalreserve.gov/example",
        summary="example",
        classification="announcement",
        limitations="fixture",
    )
    with Store(tmp_path / "research.sqlite") as store:
        with pytest.raises(ValueError, match="availability"):
            store.record("fed", b"fixture", NOW, (event,))
        assert not review(store, NOW, "daily")["evidence"]


def test_bls_atom_carries_bounded_attributed_release_content() -> None:
    body = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>cpi-2</id>
<title>CPI release</title><link href="https://www.bls.gov/news.release/cpi.htm"/>
<published>2026-11-10T12:00:00Z</published><updated>2026-11-10T12:00:00Z</updated>
<content>Prices rose 0.4 percent.</content></entry></feed>"""
    (event,) = feed_events("bls", body, NOW)
    assert event.summary == "CPI release. Prices rose 0.4 percent."
    assert event.classification == "announcement"


def test_feed_rejects_dtd_in_untrusted_xml() -> None:
    body = b'<!DOCTYPE rss [<!ENTITY x "expanded">]><rss><channel/></rss>'
    with pytest.raises(ValueError, match="DTD"):
        feed_events("fed", body, NOW)


def test_review_rejects_a_changed_normalized_payload_even_with_valid_receipt(
    tmp_path: Path,
) -> None:
    import json

    body = _fed_fixture([("tamper", "Original announcement", NOW)])
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, NOW, feed_events("fed", body, NOW))
        raw = json.loads(store.db.execute("SELECT payload FROM versions").fetchone()[0])
        raw["summary"] = "Invented announcement"
        store.db.execute("UPDATE versions SET payload = ?", (json.dumps(raw),))
        store.db.commit()
        with pytest.raises(ValueError, match="revision"):
            review(store, NOW, "daily")


def test_review_rejects_forged_normalized_event_even_if_revision_hash_is_recomputed(
    tmp_path: Path,
) -> None:
    import hashlib
    import json

    body = _fed_fixture([("forged", "Original announcement", NOW)])
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, NOW, feed_events("fed", body, NOW))
        raw = json.loads(store.db.execute("SELECT payload FROM versions").fetchone()[0])
        raw["summary"] = "Invented announcement"
        core = {
            k: v for k, v in raw.items() if k not in {"received_at", "available_at"}
        }
        forged_revision = hashlib.sha256(
            json.dumps(core, sort_keys=True).encode()
        ).hexdigest()
        store.db.execute(
            "UPDATE versions SET payload = ?, revision = ?",
            (json.dumps(raw), forged_revision),
        )
        store.db.execute(
            "UPDATE version_observations SET revision = ?", (forged_revision,)
        )
        store.db.commit()
        with pytest.raises(ValueError, match="source.*deriv"):
            review(store, NOW, "daily")


def test_review_refuses_tampered_availability_before_receipt(tmp_path: Path) -> None:
    body = _fed_fixture([("early", "Announcement", NOW)])
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, NOW, feed_events("fed", body, NOW))
        store.db.execute(
            "UPDATE version_observations SET available_at = ?",
            ((NOW - timedelta(hours=1)).isoformat(),),
        )
        store.db.commit()
        with pytest.raises(ValueError, match="availability"):
            review(store, NOW, "daily")


def test_review_refuses_backdated_receipt_against_original_receipt(
    tmp_path: Path,
) -> None:
    body = _fed_fixture([("backdated", "Announcement", NOW - timedelta(hours=2))])
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, NOW, feed_events("fed", body, NOW))
        earlier = (NOW - timedelta(hours=1)).isoformat()
        store.db.execute(
            "UPDATE version_observations SET received_at = ?, available_at = ?",
            (earlier, earlier),
        )
        store.db.commit()
        with pytest.raises(ValueError, match="receipt"):
            review(store, NOW, "daily")

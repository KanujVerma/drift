from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict, cast

import httpx
import pytest

from drift.information.collect import collect
from drift.information.workflow import Store
from drift.information.workflow import review as _review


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


def test_fetch_to_daily_context_retains_receipt_and_deduplicates(
    tmp_path: Path,
) -> None:
    body = b"""<rss>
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
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    when = datetime(2026, 11, 29, 10, tzinfo=UTC)
    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=transport) as client,
    ):
        first = collect(
            store, "fed", client=client, contact="qa@university.edu", clock=lambda: when
        )
        second = collect(
            store, "fed", client=client, contact="qa@university.edu", clock=lambda: when
        )
        context = review(store, when, "daily")
    assert first["events"] == second["events"] == 1
    assert len(context["evidence"]) == 1
    assert context["evidence"][0]["received_at"] == when.isoformat()


def test_http_failure_does_not_fabricate_a_receipt(tmp_path: Path) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(403))
    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=transport) as client,
    ):
        with pytest.raises(httpx.HTTPStatusError):
            collect(store, "bls", client=client)
        assert not review(store, datetime.now(UTC), "daily")["evidence"]


@pytest.mark.parametrize(
    "contact",
    [
        None,
        "research@example.com",
        "ops@sub.example.org",
        "bad\nheader",
        "qa@a..edu",
        "qa@-bad.edu",
        "qa..name@university.edu",
    ],
)
def test_sec_collection_requires_a_real_contact_before_network(
    tmp_path: Path, contact: str | None
) -> None:
    requests = []

    def response(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        with pytest.raises(ValueError, match="contact"):
            collect(store, "sec", symbol="AAPL", client=client, contact=contact)
        assert requests == []
        assert store.db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (0,)


def test_sec_collection_sends_supplied_contact_without_storing_it(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    root = {"cik": "0000320193", "tickers": ["AAPL"], "filings": {"recent": empty}}
    seen = []

    def response(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, json=root)

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        result = collect(
            store,
            "sec",
            symbol="AAPL",
            client=client,
            clock=lambda: now,
            contact="qa@university.edu",
        )
        body = store.db.execute("SELECT body FROM receipts").fetchone()[0]
    assert result["events"] == 0
    assert seen == ["Drift research qa@university.edu"]
    assert b"qa@university.edu" not in body
    assert "qa@university.edu" not in str(result)
    assert b"qa@university.edu" not in (tmp_path / "research.sqlite").read_bytes()


def test_sec_primary_text_becomes_available_only_after_its_own_receipt(
    tmp_path: Path,
) -> None:
    import json
    from datetime import timedelta

    from drift.information.collect import collect_sec_text
    from drift.information.workflow import sec_events

    when = datetime(2026, 11, 29, 10, tzinfo=UTC)
    payload = {
        "cik": "0000320193",
        "filings": {
            "recent": {
                "form": ["8-K"],
                "accessionNumber": ["0000320193-26-000001"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
                "items": ["2.02"],
                "primaryDocument": ["filing.htm"],
            }
        },
    }
    raw = json.dumps(payload).encode()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=b"<html><body>Item 2.02 Results of Operations. "
            b"See exhibit 99.</body></html>",
        )
    )
    later = when + timedelta(minutes=1)
    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=transport) as client,
    ):
        events = sec_events("AAPL", "0000320193", payload, when)
        store.record("sec", raw, when, events)
        collect_sec_text(
            store,
            events[0].event_id,
            client=client,
            contact="qa@university.edu",
            clock=lambda: later,
        )
        before = review(store, when, "reassessment", event_id=events[0].event_id)
        after = review(store, later, "reassessment", event_id=events[0].event_id)
    assert "Excerpt:" not in before["evidence"][0]["summary"]
    assert "Item 2.02" in after["evidence"][0]["summary"]
    assert after["evidence"][0]["received_at"] == later.isoformat()


def test_exhibit_refusal_preserves_primary_filing_history(tmp_path: Path) -> None:
    import json
    from datetime import timedelta

    from drift.information.collect import collect_sec_exhibit, collect_sec_text
    from drift.information.workflow import sec_events

    when = datetime(2026, 11, 29, 10, tzinfo=UTC)
    payload = {
        "cik": "0000320193",
        "filings": {
            "recent": {
                "form": ["8-K"],
                "accessionNumber": ["0000320193-26-000001"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
                "items": ["2.02"],
                "primaryDocument": ["filing.htm"],
            }
        },
    }
    filing = (
        b"<html><body>Item 2.02 Issuer reports quarterly revenue of $10. "
        b"See Exhibit 99.1. "
        b'<table><tr><td>99.1</td><td><a href="ex99.htm">'
        b"Press release</a></td></tr></table></body></html>"
    )

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=filing)

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
    ):
        events = sec_events("AAPL", "0000320193", payload, when)
        store.record("sec", json.dumps(payload).encode(), when, events)
        first = when + timedelta(minutes=1)
        second = when + timedelta(minutes=2)
        collect_sec_text(
            store,
            events[0].event_id,
            client=client,
            contact="qa@university.edu",
            clock=lambda: first,
        )
        before = review(store, first, "reassessment", event_id=events[0].event_id)
        with pytest.raises(ValueError, match="rights"):
            collect_sec_exhibit(
                store,
                events[0].event_id,
                client=client,
                contact="qa@university.edu",
                clock=lambda: second,
            )
        after = review(store, second, "reassessment", event_id=events[0].event_id)
        third = when + timedelta(minutes=3)
        collect_sec_text(
            store,
            events[0].event_id,
            client=client,
            contact="qa@university.edu",
            clock=lambda: third,
        )
        revisited = review(store, third, "reassessment", event_id=events[0].event_id)
    result = after["evidence"][0]
    assert result == before["evidence"][0]
    assert revisited["evidence"][0]["limitations"].startswith(
        "Primary filing excerpt only"
    )
    assert revisited["evidence"][0]["received_at"] == third.isoformat()


def test_exhibit_collection_refuses_before_network_without_rights(
    tmp_path: Path,
) -> None:
    from drift.information.collect import collect_sec_exhibit

    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
    ):
        before = store.db.execute("SELECT count(*) FROM receipts").fetchone()
        with pytest.raises(ValueError, match="rights"):
            collect_sec_exhibit(
                store,
                "sec:AAPL:0000320193-26-000001",
                client=client,
                contact="qa@university.edu",
            )
        assert store.db.execute("SELECT count(*) FROM receipts").fetchone() == before
    assert calls == []


def test_exhibit_selection_requires_99_1_row() -> None:
    from drift.information.collect import _PressLinks

    parser = _PressLinks()
    parser.feed(
        '<table><tr><td>99.2</td><td><a href="other.htm">'
        "Press release</a></td></tr></table>"
    )
    assert parser.links == []


def test_sec_history_resumes_pinned_pages_and_deduplicates(tmp_path: Path) -> None:
    from drift.information.collect import collect_sec_history

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    names = ["CIK0000320193-submissions-001.json", "CIK0000320193-submissions-002.json"]
    root = {
        "cik": "0000320193",
        "filings": {"recent": empty, "files": [{"name": n} for n in names]},
    }

    def page(n: int) -> dict[str, list[str]]:
        return {
            "form": ["8-K"],
            "accessionNumber": [f"0000320193-26-00000{n}"],
            "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
            "items": ["2.02"],
            "primaryDocument": [f"filing{n}.htm"],
        }

    calls = []

    def response(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("CIK0000320193.json"):
            return httpx.Response(200, json=root)
        if request.url.path.endswith(names[0]):
            return httpx.Response(200, json=page(1))
        if request.url.path.endswith(names[1]):
            return httpx.Response(200, json=page(2))
        raise AssertionError("unexpected URL")

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        first = collect_sec_history(
            store,
            "AAPL",
            client=client,
            contact="qa@university.edu",
            clock=lambda: now,
            max_pages=1,
        )
        assert first["complete"] is False and first["next_index"] == 1
        second = collect_sec_history(
            store,
            "AAPL",
            client=client,
            contact="qa@university.edu",
            clock=lambda: now,
            max_pages=1,
        )
        assert second["complete"] is True and second["next_index"] == 2
        again = collect_sec_history(
            store,
            "AAPL",
            client=client,
            contact="qa@university.edu",
            clock=lambda: now,
            max_pages=1,
        )
        assert again["complete"] is True
        context = review(store, now, "daily")
        page_receipts = store.db.execute(
            "SELECT page_name, received_at, receipt_hash FROM sec_history_pages "
            "ORDER BY page_index"
        ).fetchall()
    assert len(context["evidence"]) == 2
    assert all(
        row["parent_receipt_key_sha256"] == first["manifest_receipt_sha256"]
        for row in context["evidence"]
    )
    assert [row[0] for row in page_receipts] == names
    assert all(row[1] == now.isoformat() and len(row[2]) == 64 for row in page_receipts)
    assert calls == [
        "/submissions/CIK0000320193.json",
        f"/submissions/{names[0]}",
        f"/submissions/{names[1]}",
    ]
    assert all(row["received_at"] == now.isoformat() for row in context["evidence"])


def test_sec_history_retries_only_failed_page_after_interruption(
    tmp_path: Path,
) -> None:
    from drift.information.collect import collect_sec_history

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    pages = ["CIK0000320193-submissions-001.json", "CIK0000320193-submissions-002.json"]
    root = {
        "cik": "0000320193",
        "filings": {"recent": empty, "files": [{"name": p} for p in pages]},
    }
    calls = []

    def response(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("CIK0000320193.json"):
            return httpx.Response(200, json=root)
        if path.endswith(pages[1]) and sum(p.endswith(pages[1]) for p in calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=empty)

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        with pytest.raises(httpx.HTTPStatusError):
            collect_sec_history(
                store,
                "AAPL",
                client=client,
                contact="qa@university.edu",
                clock=lambda: now,
            )
        assert store.db.execute("SELECT next_index FROM sec_history").fetchone() == (1,)
        result = collect_sec_history(
            store, "AAPL", client=client, contact="qa@university.edu", clock=lambda: now
        )
        assert result["complete"] is True
    assert calls == [
        "/submissions/CIK0000320193.json",
        f"/submissions/{pages[0]}",
        f"/submissions/{pages[1]}",
        f"/submissions/{pages[1]}",
    ]


def test_sec_history_rejects_untrusted_page_names_before_following_them(
    tmp_path: Path,
) -> None:
    from drift.information.collect import collect_sec_history

    root = {
        "cik": "0000320193",
        "filings": {"recent": {}, "files": [{"name": "../../elsewhere"}]},
    }
    calls = []

    def response(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=root)

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        with pytest.raises(ValueError, match="page names"):
            collect_sec_history(
                store, "AAPL", client=client, contact="qa@university.edu"
            )
        assert store.db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (0,)
    assert len(calls) == 1


def test_sec_history_rejects_another_issuers_manifest_without_recording(
    tmp_path: Path,
) -> None:
    from drift.information.collect import collect_sec_history

    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    wrong = {
        "cik": "0000789019",
        "tickers": ["MSFT"],
        "filings": {"recent": empty, "files": []},
    }
    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=wrong)
            )
        ) as client,
    ):
        with pytest.raises(ValueError, match="issuer"):
            collect_sec_history(
                store, "AAPL", client=client, contact="qa@university.edu"
            )
        assert store.db.execute("SELECT COUNT(*) FROM receipts").fetchone() == (0,)
        assert store.db.execute("SELECT COUNT(*) FROM sec_history").fetchone() == (0,)


def test_sec_archive_cannot_borrow_another_issuers_manifest(tmp_path: Path) -> None:
    import json
    from dataclasses import replace

    from drift.information.collect import collect_sec_history
    from drift.information.workflow import sec_events

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    name = "CIK0000320193-submissions-001.json"
    apple = {
        "cik": "0000320193",
        "tickers": ["AAPL"],
        "filings": {"recent": empty, "files": [{"name": name}]},
    }
    microsoft = {
        "cik": "0000789019",
        "tickers": ["MSFT"],
        "filings": {"recent": empty, "files": []},
    }
    page = {
        "form": ["8-K"],
        "accessionNumber": ["0000320193-26-000001"],
        "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
        "items": ["2.02"],
        "primaryDocument": ["filing.htm"],
    }

    def response(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("CIK0000320193.json"):
            return httpx.Response(200, json=apple)
        if request.url.path.endswith("CIK0000789019.json"):
            return httpx.Response(200, json=microsoft)
        return httpx.Response(200, json=page)

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        collect_sec_history(
            store, "AAPL", client=client, contact="qa@university.edu", clock=lambda: now
        )
        other = collect_sec_history(
            store, "MSFT", client=client, contact="qa@university.edu", clock=lambda: now
        )
        (event,) = sec_events(
            "AAPL",
            "0000320193",
            {"cik": "0000320193", "filings": {"recent": page}},
            now,
        )
        parent_receipt = other["manifest_receipt_sha256"]
        assert isinstance(parent_receipt, str)
        forged = replace(event, parent_receipt_key_sha256=parent_receipt)
        with pytest.raises(ValueError, match="source.*deriv"):
            store.record("sec", json.dumps(page).encode(), now, (forged,))


def test_archived_sec_filing_remains_bound_to_issuer_manifest(tmp_path: Path) -> None:
    from datetime import timedelta

    from drift.information.collect import (
        collect_sec_exhibit,
        collect_sec_history,
        collect_sec_text,
    )

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    page_name = "CIK0000320193-submissions-001.json"
    root = {
        "cik": "0000320193",
        "tickers": ["AAPL"],
        "filings": {"recent": empty, "files": [{"name": page_name}]},
    }
    page = {
        "form": ["8-K"],
        "accessionNumber": ["0000320193-26-000001"],
        "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
        "items": ["2.02"],
        "primaryDocument": ["filing.htm"],
    }
    filing = (
        b"<html>Item 2.02 See Exhibit 99.1. <table><tr><td>99.1</td>"
        b'<td><a href="ex99.htm">Press release</a></td></tr></table></html>'
    )

    def response(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("CIK0000320193.json"):
            return httpx.Response(200, json=root)
        if request.url.path.endswith(page_name):
            return httpx.Response(200, json=page)
        if request.url.path.endswith("filing.htm"):
            return httpx.Response(200, content=filing)
        return httpx.Response(200, content=b"<html>Issuer revenue $10.</html>")

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        result = collect_sec_history(
            store, "AAPL", client=client, contact="qa@university.edu", clock=lambda: now
        )
        event_id = "sec:AAPL:0000320193-26-000001"
        metadata = review(store, now, "reassessment", event_id=event_id)["evidence"][0]
        assert (
            metadata["parent_receipt_key_sha256"] == result["manifest_receipt_sha256"]
        )
        first = now + timedelta(minutes=1)
        second = now + timedelta(minutes=2)
        collect_sec_text(
            store,
            event_id,
            client=client,
            contact="qa@university.edu",
            clock=lambda: first,
        )
        with pytest.raises(ValueError, match="rights"):
            collect_sec_exhibit(
                store,
                event_id,
                client=client,
                contact="qa@university.edu",
                clock=lambda: second,
            )
        item = review(store, second, "reassessment", event_id=event_id)["evidence"][0]
        assert item["limitations"].startswith("Primary filing excerpt only")


def test_sec_history_refuses_cursor_without_page_receipt(tmp_path: Path) -> None:
    from drift.information.collect import collect_sec_history

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    names = ["CIK0000320193-submissions-001.json", "CIK0000320193-submissions-002.json"]
    root = {
        "cik": "0000320193",
        "filings": {"recent": empty, "files": [{"name": n} for n in names]},
    }

    def response(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=root if request.url.path.endswith("CIK0000320193.json") else empty
        )

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        collect_sec_history(
            store,
            "AAPL",
            client=client,
            contact="qa@university.edu",
            clock=lambda: now,
            max_pages=1,
        )
        store.db.execute("DELETE FROM sec_history_pages")
        store.db.commit()
        with pytest.raises(ValueError, match="page receipt"):
            collect_sec_history(
                store,
                "AAPL",
                client=client,
                contact="qa@university.edu",
                clock=lambda: now,
                max_pages=1,
            )


def test_new_history_generation_cannot_reuse_previous_generation_receipts(
    tmp_path: Path,
) -> None:
    from drift.information.collect import collect_sec_history

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    page = "CIK0000320193-submissions-001.json"
    root = {
        "cik": "0000320193",
        "filings": {"recent": empty, "files": [{"name": page}]},
    }

    def response(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=root if request.url.path.endswith("CIK0000320193.json") else empty
        )

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(response)) as client,
    ):
        assert collect_sec_history(
            store, "AAPL", client=client, contact="qa@university.edu", clock=lambda: now
        )["complete"]
        store.db.execute("UPDATE sec_history SET generation = 'forged'")
        store.db.commit()
        with pytest.raises(ValueError, match="receipt"):
            collect_sec_history(
                store,
                "AAPL",
                client=client,
                contact="qa@university.edu",
                clock=lambda: now,
            )


def test_losing_concurrent_sec_page_does_not_publish_its_events(tmp_path: Path) -> None:
    from drift.information.collect import collect_sec_history

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    pages = ["CIK0000320193-submissions-001.json", "CIK0000320193-submissions-002.json"]
    root = {
        "cik": "0000320193",
        "filings": {"recent": empty, "files": [{"name": p} for p in pages]},
    }

    def page(n: int) -> dict[str, list[str]]:
        return {
            "form": ["8-K"],
            "accessionNumber": [f"0000320193-26-00000{n}"],
            "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
            "items": ["2.02"],
            "primaryDocument": [f"filing{n}.htm"],
        }

    def first(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=root if request.url.path.endswith("CIK0000320193.json") else empty
        )

    db = tmp_path / "research.sqlite"
    with (
        Store(db) as store,
        httpx.Client(transport=httpx.MockTransport(first)) as client,
    ):
        collect_sec_history(
            store,
            "AAPL",
            client=client,
            contact="qa@university.edu",
            clock=lambda: now,
            max_pages=1,
        )

    def loser(request: httpx.Request) -> httpx.Response:
        with (
            Store(db) as other,
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=page(1))
                )
            ) as winner,
        ):
            collect_sec_history(
                other,
                "AAPL",
                client=winner,
                contact="qa@university.edu",
                clock=lambda: now,
            )
        return httpx.Response(200, json=page(2))

    with (
        Store(db) as store,
        httpx.Client(transport=httpx.MockTransport(loser)) as client,
    ):
        with pytest.raises(ValueError, match="state changed"):
            collect_sec_history(
                store,
                "AAPL",
                client=client,
                contact="qa@university.edu",
                clock=lambda: now,
            )
        ids = {e["event_id"] for e in review(store, now, "daily")["evidence"]}
    assert ids == {"sec:AAPL:0000320193-26-000001"}


def test_identical_sec_manifest_restart_records_new_generation_receipt(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    from drift.information.collect import collect_sec_history

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)
    empty: dict[str, list[str]] = {
        "form": [],
        "accessionNumber": [],
        "acceptanceDateTime": [],
        "items": [],
        "primaryDocument": [],
    }
    root = {"cik": "0000320193", "filings": {"recent": empty, "files": []}}
    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=root)
            )
        ) as client,
    ):
        first = collect_sec_history(
            store, "AAPL", client=client, contact="qa@university.edu", clock=lambda: now
        )
        later = now + timedelta(minutes=5)
        restarted = collect_sec_history(
            store,
            "AAPL",
            client=client,
            contact="qa@university.edu",
            clock=lambda: later,
            restart=True,
        )
        assert first["manifest_received_at"] == now.isoformat()
        assert restarted["manifest_received_at"] == later.isoformat()
        assert first["manifest_receipt_sha256"] == restarted["manifest_receipt_sha256"]


def test_losing_concurrent_sec_manifest_does_not_publish_events(tmp_path: Path) -> None:
    import sqlite3

    from drift.information.collect import collect_sec_history

    now = datetime(2026, 11, 29, 10, tzinfo=UTC)

    def root(n: int) -> dict[str, Any]:
        return {
            "cik": "0000320193",
            "filings": {
                "recent": {
                    "form": ["8-K"],
                    "accessionNumber": [f"0000320193-26-00000{n}"],
                    "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
                    "items": ["2.02"],
                    "primaryDocument": [f"filing{n}.htm"],
                },
                "files": [],
            },
        }

    db = tmp_path / "research.sqlite"

    def loser(request: httpx.Request) -> httpx.Response:
        with (
            Store(db) as other,
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json=root(1))
                )
            ) as winner,
        ):
            collect_sec_history(
                other,
                "AAPL",
                client=winner,
                contact="qa@university.edu",
                clock=lambda: now,
            )
        return httpx.Response(200, json=root(2))

    with (
        Store(db) as store,
        httpx.Client(transport=httpx.MockTransport(loser)) as client,
    ):
        with pytest.raises(sqlite3.IntegrityError):
            collect_sec_history(
                store,
                "AAPL",
                client=client,
                contact="qa@university.edu",
                clock=lambda: now,
            )
        ids = {e["event_id"] for e in review(store, now, "daily")["evidence"]}
    assert ids == {"sec:AAPL:0000320193-26-000001"}

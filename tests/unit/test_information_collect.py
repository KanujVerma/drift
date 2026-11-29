from datetime import UTC, datetime

import httpx
import pytest

from drift.information.collect import collect
from drift.information.workflow import Store, review


def test_fetch_to_daily_context_retains_receipt_and_deduplicates(tmp_path):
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
        first = collect(store, "fed", client=client, clock=lambda: when)
        second = collect(store, "fed", client=client, clock=lambda: when)
        context = review(store, when, "daily")
    assert first["events"] == second["events"] == 1
    assert len(context["evidence"]) == 1
    assert context["evidence"][0]["received_at"] == when.isoformat()


def test_http_failure_does_not_fabricate_a_receipt(tmp_path):
    transport = httpx.MockTransport(lambda request: httpx.Response(403))
    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=transport) as client,
    ):
        with pytest.raises(httpx.HTTPStatusError):
            collect(store, "bls", client=client)
        assert not review(store, datetime.now(UTC), "daily")["evidence"]


def test_sec_primary_text_becomes_available_only_after_its_own_receipt(tmp_path):
    import json
    from datetime import timedelta

    from drift.information.collect import collect_sec_text
    from drift.information.workflow import sec_events

    when = datetime(2026, 11, 29, 10, tzinfo=UTC)
    payload = {
        "filings": {
            "recent": {
                "form": ["8-K"],
                "accessionNumber": ["0000320193-26-000001"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
                "items": ["2.02"],
                "primaryDocument": ["filing.htm"],
            }
        }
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
        collect_sec_text(store, events[0].event_id, client=client, clock=lambda: later)
        before = review(store, when, "reassessment", event_id=events[0].event_id)
        after = review(store, later, "reassessment", event_id=events[0].event_id)
    assert "Excerpt:" not in before["evidence"][0]["summary"]
    assert "Item 2.02" in after["evidence"][0]["summary"]
    assert after["evidence"][0]["received_at"] == later.isoformat()


def test_exhibit_has_distinct_receipt_and_preserves_parent(tmp_path):
    import json
    from datetime import timedelta

    from drift.information.collect import collect_sec_exhibit, collect_sec_text
    from drift.information.workflow import sec_events

    when = datetime(2026, 11, 29, 10, tzinfo=UTC)
    payload = {
        "filings": {
            "recent": {
                "form": ["8-K"],
                "accessionNumber": ["0000320193-26-000001"],
                "acceptanceDateTime": ["2026-11-27T12:00:00Z"],
                "items": ["2.02"],
                "primaryDocument": ["filing.htm"],
            }
        }
    }
    filing = (
        b"<html><body>Item 2.02 See Exhibit 99.1. "
        b'<table><tr><td>99.1</td><td><a href="ex99.htm">'
        b"Press release</a></td></tr></table></body></html>"
    )
    exhibit = b"<html><body>Issuer reports quarterly revenue of $10.</body></html>"

    def respond(request):
        return httpx.Response(
            200, content=exhibit if request.url.path.endswith("ex99.htm") else filing
        )

    with (
        Store(tmp_path / "research.sqlite") as store,
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
    ):
        events = sec_events("AAPL", "0000320193", payload, when)
        store.record("sec", json.dumps(payload).encode(), when, events)
        first = when + timedelta(minutes=1)
        second = when + timedelta(minutes=2)
        collect_sec_text(store, events[0].event_id, client=client, clock=lambda: first)
        before = review(store, first, "reassessment", event_id=events[0].event_id)
        collect_sec_exhibit(
            store, events[0].event_id, client=client, clock=lambda: second
        )
        after = review(store, second, "reassessment", event_id=events[0].event_id)
    parent = before["evidence"][0]["receipt_key_sha256"]
    result = after["evidence"][0]
    assert result["parent_receipt_key_sha256"] == parent
    assert result["received_at"] == second.isoformat()
    assert "quarterly revenue" in result["summary"]


def test_exhibit_selection_requires_99_1_row():
    from drift.information.collect import _PressLinks

    parser = _PressLinks()
    parser.feed(
        '<table><tr><td>99.2</td><td><a href="other.htm">'
        "Press release</a></td></tr></table>"
    )
    assert parser.links == []

from datetime import UTC, datetime

from drift.historical import sources


def test_news_is_not_available_before_each_page_receipt(monkeypatch):
    first = datetime(2026, 11, 29, 10, tzinfo=UTC)
    second = datetime(2026, 11, 29, 10, 1, tzinfo=UTC)
    calls = []

    def fetch(path, query):
        calls.append(dict(query))
        number = len(calls)
        return (
            {
                "news": [
                    {
                        "id": number,
                        "headline": "News",
                        "symbols": ["AAPL"],
                        "created_at": "2026-11-27T10:00:00Z",
                    }
                ],
                "next_page_token": "next" if number == 1 else None,
            },
            200,
            first if number == 1 else second,
        )

    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(sources, "_alpaca_json_timed", fetch)
    rows, gap = sources.load_alpaca_news(("AAPL",), "start", "end", frozenset({"AAPL"}))
    assert gap is None
    assert [row.available_at for row in rows] == [first, second]
    assert calls[1]["page_token"] == "next"
    assert all("earlier availability" in row.limitations[-1] for row in rows)


def test_news_repeated_page_token_reports_incomplete(monkeypatch):
    calls = []

    def fetch(path, query):
        calls.append(dict(query))
        return {"news": [], "next_page_token": "same"}, 200, datetime.now(UTC)

    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(sources, "_alpaca_json_timed", fetch)
    _, gap = sources.load_alpaca_news(("AAPL",), "start", "end", frozenset({"AAPL"}))
    assert len(calls) == 2
    assert gap is not None and "repeated" in gap


def test_news_without_receipt_is_a_gap(monkeypatch):
    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(
        sources, "_alpaca_json_timed", lambda *_: ({"news": []}, 200, None)
    )
    rows, gap = sources.load_alpaca_news(("AAPL",), "start", "end", frozenset({"AAPL"}))
    assert not rows
    assert gap is not None and "receipt" in gap


def test_news_invalid_continuation_is_not_complete(monkeypatch):
    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(
        sources,
        "_alpaca_json_timed",
        lambda *_: ({"news": [], "next_page_token": 42}, 200, datetime.now(UTC)),
    )
    _, gap = sources.load_alpaca_news(("AAPL",), "start", "end", frozenset({"AAPL"}))
    assert gap is not None and "continuation" in gap

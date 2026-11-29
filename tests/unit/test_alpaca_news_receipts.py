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


def test_case_records_gap_when_news_arrived_after_decision(tmp_path, monkeypatch):
    import json
    from dataclasses import replace
    from datetime import date, timedelta

    from drift.historical import cases
    from drift.historical.sources import TextInput

    day = date(2026, 11, 27)
    cutoff = cases.decision_time(day)
    row = TextInput(
        "news:one",
        "AAPL",
        "news",
        cutoff,
        "headline",
        "alpaca-news",
        ("fixture",),
        available_at=datetime(2026, 11, 29, 10, tzinfo=UTC),
    )
    eligible = replace(
        row,
        evidence_id="news:eligible",
        observed_at=cutoff - timedelta(hours=1),
        available_at=cutoff,
    )
    later = tuple(replace(row, evidence_id=f"news:late:{i}") for i in range(6))
    captured = []
    monkeypatch.setattr(cases, "CASE_DATES", {"case": (day, day, day)})
    monkeypatch.setattr(cases, "UNIVERSE", (("AAPL", "1", "Apple"),))
    monkeypatch.setattr(
        cases, "load_alpaca_bars", lambda *a: (None, (object(),), (), "fixture", ())
    )
    monkeypatch.setattr(cases, "_filings_and_facts", lambda: ())
    monkeypatch.setattr(
        cases, "load_alpaca_news", lambda *a: ((eligible, *later), None)
    )
    monkeypatch.setattr(cases, "_excerpts", lambda state, kept: ((), []))
    monkeypatch.setattr(cases, "_study", lambda bars, texts, *a: captured.append(texts))
    monkeypatch.setattr(cases, "prepare_review", lambda *a, **kw: None)
    cases.write_cases(tmp_path)
    gap = json.loads((tmp_path / "case-gaps.json").read_text())["news_gap"]
    assert gap is not None and "decision" in gap.lower()
    assert all(texts == (eligible,) for texts in captured)


def test_window_records_gap_for_news_received_after_decision(monkeypatch):
    from test_historical_replay import _study

    from drift.historical import __main__ as historical
    from drift.historical.replay import decision_time
    from drift.historical.sources import TextInput

    _, window = _study()
    cutoff = decision_time(window.decision_days[0])
    row = TextInput(
        "news:one",
        "AAPL",
        "news",
        cutoff,
        "headline",
        "alpaca-news",
        ("fixture",),
        available_at=cutoff.replace(year=cutoff.year + 1),
    )
    monkeypatch.setattr(historical, "load_alpaca_news", lambda *a: ((row,), None))
    _, gap = historical._news_for_windows(("AAPL",), {"case": window})
    assert gap is not None and "decision" in gap.lower()


def test_news_cutoff_distinguishes_timely_unknown_and_future_items():
    from dataclasses import replace
    from datetime import timedelta

    from drift.historical.sources import TextInput, news_cutoff_gap

    cutoff = datetime(2026, 11, 27, 22, tzinfo=UTC)
    row = TextInput(
        "news:one",
        "AAPL",
        "news",
        cutoff,
        "headline",
        "alpaca-news",
        ("fixture",),
        available_at=cutoff,
    )
    assert news_cutoff_gap((row,), cutoff) is None
    assert news_cutoff_gap((replace(row, available_at=None),), cutoff) is not None
    assert (
        news_cutoff_gap(
            (replace(row, observed_at=cutoff + timedelta(seconds=1)),), cutoff
        )
        is None
    )

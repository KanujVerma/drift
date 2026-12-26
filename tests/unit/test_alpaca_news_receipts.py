from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from drift.historical import sources


def test_news_is_not_available_before_each_page_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = datetime(2026, 11, 29, 10, tzinfo=UTC)
    second = datetime(2026, 11, 29, 10, 1, tzinfo=UTC)
    calls = []

    def fetch(path: str, query: dict[str, str]) -> tuple[dict[str, Any], int, datetime]:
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


def test_news_repeated_page_token_reports_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fetch(path: str, query: dict[str, str]) -> tuple[dict[str, Any], int, datetime]:
        calls.append(dict(query))
        return {"news": [], "next_page_token": "same"}, 200, datetime.now(UTC)

    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(sources, "_alpaca_json_timed", fetch)
    _, gap = sources.load_alpaca_news(("AAPL",), "start", "end", frozenset({"AAPL"}))
    assert len(calls) == 2
    assert gap is not None and "repeated" in gap


@pytest.mark.parametrize("late_rows", [[], [{"id": 2, "headline": "invalid"}]])
@pytest.mark.parametrize("seconds_after_cutoff", [0, 1])
def test_window_reports_late_empty_or_filtered_terminal_page(
    monkeypatch: pytest.MonkeyPatch,
    late_rows: list[dict[str, object]],
    seconds_after_cutoff: int,
) -> None:
    from datetime import timedelta

    from test_historical_replay import _study

    from drift.historical import __main__ as historical
    from drift.historical.replay import decision_time

    _, window = _study()
    cutoff = decision_time(window.decision_days[0])
    pages = iter(
        (
            (
                {
                    "news": [
                        {
                            "id": 1,
                            "headline": "News",
                            "symbols": ["AAPL"],
                            "created_at": "2020-01-01T00:00:00Z",
                        }
                    ],
                    "next_page_token": "next",
                },
                200,
                cutoff - timedelta(hours=1),
            ),
            (
                {"news": late_rows},
                200,
                cutoff + timedelta(seconds=seconds_after_cutoff),
            ),
        )
    )
    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(sources, "_alpaca_json_timed", lambda *a: next(pages))
    rows, gap = historical._news_for_windows(("AAPL",), {"case": window})
    assert len(rows) == 1
    if seconds_after_cutoff:
        assert gap is not None and "cutoff" in gap.lower()
    else:
        assert gap is None


def test_news_without_receipt_is_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(
        sources, "_alpaca_json_timed", lambda *_: ({"news": []}, 200, None)
    )
    rows, gap = sources.load_alpaca_news(("AAPL",), "start", "end", frozenset({"AAPL"}))
    assert not rows
    assert gap is not None and "receipt" in gap


def test_news_invalid_continuation_is_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sources, "credential_names", lambda: ("key", "secret"))
    monkeypatch.setattr(
        sources,
        "_alpaca_json_timed",
        lambda *_: ({"news": [], "next_page_token": 42}, 200, datetime.now(UTC)),
    )
    _, gap = sources.load_alpaca_news(("AAPL",), "start", "end", frozenset({"AAPL"}))
    assert gap is not None and "continuation" in gap


def test_case_records_gap_when_news_arrived_after_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from dataclasses import replace
    from datetime import date, timedelta

    from drift.historical import cases
    from drift.historical.replay import decision_time
    from drift.historical.sources import TextInput

    day = date(2026, 11, 27)
    cutoff = decision_time(day)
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
        cases, "load_alpaca_news", lambda *a: ((eligible, *later), "partial page")
    )
    monkeypatch.setattr(cases, "_excerpts", lambda state, kept: ((), []))
    monkeypatch.setattr(cases, "_study", lambda bars, texts, *a: captured.append(texts))
    monkeypatch.setattr(cases, "prepare_review", lambda *a, **kw: None)
    cases.write_cases(tmp_path)
    gap = json.loads((tmp_path / "case-gaps.json").read_text())["news_gap"]
    assert gap is not None and "decision" in gap.lower()
    assert "partial page" in gap
    assert captured and all(texts == (eligible,) for texts in captured)


@pytest.mark.parametrize("published_after_cutoff", [False, True])
def test_window_records_gap_for_news_received_after_decision(
    monkeypatch: pytest.MonkeyPatch, published_after_cutoff: bool
) -> None:
    from datetime import timedelta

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
        cutoff + timedelta(hours=1) if published_after_cutoff else cutoff,
        "headline",
        "alpaca-news",
        ("fixture",),
        available_at=cutoff.replace(year=cutoff.year + 1),
    )
    monkeypatch.setattr(historical, "load_alpaca_news", lambda *a: ((row,), None))
    _, gap = historical._news_for_windows(("AAPL",), {"case": window})
    assert gap is not None and "decision" in gap.lower()


def test_news_cutoff_distinguishes_timely_unknown_and_future_items() -> None:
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
    future = replace(
        row,
        observed_at=cutoff + timedelta(hours=1),
        available_at=cutoff + timedelta(hours=1),
    )
    assert news_cutoff_gap((future,), cutoff) is not None
    assert news_cutoff_gap((replace(future, available_at=None),), cutoff) is not None


def test_research_prepare_records_late_receipt_and_preserves_fetch_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date, timedelta
    from types import SimpleNamespace

    from drift.historical.replay import decision_time
    from drift.historical.sources import TextInput
    from drift.research import __main__ as research

    day = date(2026, 11, 27)
    cutoff = decision_time(day)
    late = TextInput(
        "alpaca:news:late:AAPL",
        "AAPL",
        "news",
        cutoff,
        "headline",
        "alpaca-news",
        ("fixture",),
        available_at=cutoff + timedelta(hours=1),
    )
    captured = {}
    monkeypatch.setattr(
        research, "RESEARCH_UNIVERSE", (SimpleNamespace(symbol="AAPL"),)
    )
    monkeypatch.setattr(
        research,
        "collect_prices",
        lambda *a: ((SimpleNamespace(symbol="AAPL"),), "fixture", ()),
    )
    monkeypatch.setattr(research, "collect_statements", lambda *a: ((), ()))
    monkeypatch.setattr(research, "_suggestions", lambda *a: ())
    monkeypatch.setattr(
        research, "choose_sessions", lambda *a: (day, day + timedelta(days=1))
    )
    monkeypatch.setattr(research, "_deep_symbols", lambda *a, **k: frozenset({"AAPL"}))
    monkeypatch.setattr(
        research, "collect_news", lambda *a: ((late,), ("partial page",))
    )
    monkeypatch.setattr(
        research, "collect_excerpts", lambda state, texts, deep: (texts, ())
    )
    monkeypatch.setattr(
        research, "assemble_book", lambda *a, **k: captured.update(k) or object()
    )
    monkeypatch.setattr(research, "_write", lambda *a: None)
    monkeypatch.setattr(research, "_open", lambda *a: None)
    monkeypatch.setattr(research, "_summary", lambda *a: {})
    research.prepare(tmp_path, now=cutoff)
    assert "partial page" in captured["gaps"]
    assert any("decision cutoff" in gap for gap in captured["gaps"])


def test_window_keeps_eligible_headlines_for_each_decision() -> None:
    from dataclasses import replace
    from datetime import timedelta

    from test_historical_replay import FIRST, SECOND, _study

    from drift.historical.replay import _items_through, decision_time, texts_for_window
    from drift.historical.sources import TextInput

    study, window = _study()
    first_cutoff = decision_time(FIRST)
    old = TextInput(
        "alpaca:news:old:AAPL",
        "AAPL",
        "news",
        first_cutoff - timedelta(days=10),
        "old",
        "alpaca-news",
        ("fixture",),
        available_at=first_cutoff,
    )
    late = tuple(
        replace(
            old,
            evidence_id=f"alpaca:news:late{i}:AAPL",
            observed_at=first_cutoff - timedelta(days=4 - i),
            available_at=first_cutoff + timedelta(hours=1),
        )
        for i in range(3)
    )
    selected = texts_for_window((old, *late), window, symbols=("AAPL",))
    study = replace(study, texts=selected)
    first_ids = {
        item.evidence_id for item in _items_through(study, window, first_cutoff)
    }
    second_ids = {
        item.evidence_id
        for item in _items_through(study, window, decision_time(SECOND))
    }
    assert old.evidence_id in first_ids
    assert all(item.evidence_id not in first_ids for item in late)
    assert all(item.evidence_id in second_ids for item in late)

"""Two frozen research cases. This module does not call a model."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from drift.historical.replay import (
    Study,
    _filter_historical_filing_evidence,
    decision_time,
    prepare_review,
    render_decision_prompt,
    research_brief,
    texts_for_window,
)
from drift.historical.select import Window
from drift.historical.sources import (
    PriceBar,
    TextInput,
    fetch_json,
    load_alpaca_bars,
    load_alpaca_news,
    news_cutoff_gap,
    parse_company_facts,
    parse_submission_filings,
    received_filing_excerpt,
)
from drift.prospective.config import UNIVERSE
from drift.research.collect import _excerpt

CASE_DATES = {
    "between": (date(2026, 10, 15), date(2026, 10, 16), date(2026, 10, 19)),
    "development": (date(2026, 11, 6), date(2026, 11, 9), date(2026, 11, 10)),
}


def write_cases(state: Path) -> dict[str, object]:
    """Fetch point-in-time inputs and write one prompt per model and rule."""
    state.mkdir(parents=True, exist_ok=True)
    symbols = tuple(symbol for symbol, _cik, _name in UNIVERSE)
    _feed, bars, gaps, note, _splits = load_alpaca_bars(
        symbols,
        "2026-07-01T00:00:00Z",
        "2026-11-21T00:00:00Z",
    )
    if not bars:
        message = "Alpaca returned no bars for the research cases"
        raise ValueError(message)
    texts = _filings_and_facts()
    written: list[str] = []
    for name, (warmup, day, settlement) in CASE_DATES.items():
        window = _window(name, warmup, day, settlement)
        news, news_gap = load_alpaca_news(
            symbols,
            _stamp(day - timedelta(days=20)),
            decision_time(day).strftime("%Y-%m-%dT%H:%M:%SZ"),
            frozenset(symbols),
            (decision_time(day),),
        )
        cutoff = decision_time(day)
        cutoff_gap = news_cutoff_gap(news, cutoff)
        if cutoff_gap:
            news_gap = " ".join(part for part in (news_gap, cutoff_gap) if part)
        news = _latest_news(
            tuple(
                item
                for item in news
                if item.available_at is not None
                and item.observed_at <= cutoff
                and item.available_at <= cutoff
            ),
            5,
        )
        if news_gap is not None:
            gaps = (*gaps, f"{name}: {news_gap}")
        else:
            gaps = tuple(gaps)
        kept = texts_for_window(texts, window)
        excerpted, excerpt_gaps = _excerpts(state, kept)
        study = _study(
            bars,
            (*excerpted, *news),
            note,
            warmup,
            day,
            settlement,
        )
        for model in ("terra", "sol"):
            root = state / name / "nomemory" / model
            if not (root / "prompt.txt").is_file():
                prepare_review(state, study, window, book="nomemory", model=model)
            if (root / "context.json").is_file():
                _write_uniform(root, day)
            written.append(f"{name}/nomemory/{model}")
        (state / f"{name}-gaps.json").write_text(
            json.dumps(
                {"excerpt_gaps": excerpt_gaps, "news_gap": news_gap},
                indent=2,
            ),
            encoding="utf-8",
        )
    return {"cases": written, "price_note": note, "alpaca_gaps": list(gaps)}


def _window(name: str, warmup: date, day: date, settlement: date) -> Window:
    return Window(
        regime=name,
        warmup_day=warmup,
        decision_days=(day,),
        settlement_day=settlement,
        threshold_index=0,
        total_return=Decimal("0"),
        max_drawdown=Decimal("0"),
        max_runup=Decimal("0"),
    )


def _study(
    bars: tuple[PriceBar, ...],
    texts: tuple[TextInput, ...],
    note: str,
    warmup: date,
    day: date,
    settlement: date,
) -> Study:
    needed = {warmup, day, settlement}
    chosen = tuple(bar for bar in bars if bar.day <= settlement)
    levels = [
        (bar.day, bar.close_price)
        for bar in chosen
        if bar.symbol == "SPY" and bar.day in needed
    ]
    if len(levels) != len(needed):
        message = "research case is missing a SPY close"
        raise ValueError(message)
    return Study(
        bars=chosen,
        texts=texts,
        benchmark_levels=tuple(sorted(levels)),
        benchmark_kind="price_only_substitute",
        benchmark_limitation=(
            "SPY close is a price-only substitute, not S&P 500 total return"
        ),
        price_limitation=note,
    )


def _filings_and_facts() -> tuple[TextInput, ...]:
    found: list[TextInput] = []
    for symbol, cik, _name in UNIVERSE:
        submissions, error = fetch_json(
            f"https://data.sec.gov/submissions/CIK{cik}.json"
        )
        if error is None and submissions is not None:
            found.extend(parse_submission_filings(symbol, submissions))
        facts, fact_error = fetch_json(
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
        )
        if fact_error is None and facts is not None:
            found.extend(parse_company_facts(symbol, facts))
    return tuple(found)


def _excerpts(
    state: Path, texts: tuple[TextInput, ...]
) -> tuple[tuple[TextInput, ...], list[str]]:
    cik_by_symbol = {symbol: cik for symbol, cik, _name in UNIVERSE}
    gaps: list[str] = []
    updated: list[TextInput] = []
    for item in texts:
        if item.document_name is None or item.source_label != "sec-submissions":
            updated.append(item)
            continue
        accession = item.evidence_id.removeprefix("sec:filing:")
        excerpt, received, error = _excerpt(state, item, cik_by_symbol[item.symbol])
        if error is not None or excerpt is None or received is None:
            gaps.append(f"{item.symbol} {accession}: {error}")
            updated.append(item)
            continue
        if "item " not in excerpt.casefold():
            gaps.append(f"{item.symbol} {accession}: no narrative item")
            updated.append(item)
            continue
        updated.append(item)
        updated.append(received_filing_excerpt(item, excerpt, received))
    return tuple(updated), gaps


def _write_uniform(root: Path, day: date) -> None:
    context = _filter_historical_filing_evidence(
        json.loads((root / "context.json").read_text(encoding="utf-8")),
        decision_time(day),
    )
    if not isinstance(context, dict):
        raise ValueError("historical case context is not an object")
    receipt = json.loads((root / "receipt.json").read_text(encoding="utf-8"))
    brief = research_brief(
        context, decision_time(day), policy="uniform_age", require_filing_receipt=True
    )
    prompt = render_decision_prompt(
        identity=str(receipt["model_identity"]),
        proposal_id=str(receipt["proposal_id"]),
        as_of=str(receipt["as_of"]),
        memory_line=(
            "Decision text was omitted. Do not invent a prior thesis. "
            "Positions are the book."
        ),
        brief=brief,
        context_json=json.dumps(context, indent=2, sort_keys=True),
        policy="uniform_age",
    )
    (root / "uniform-prompt.txt").write_text(prompt + "\n", encoding="utf-8")


def _latest_news(rows: tuple[TextInput, ...], limit: int) -> tuple[TextInput, ...]:
    grouped: dict[str, list[TextInput]] = {}
    for item in rows:
        grouped.setdefault(item.symbol, []).append(item)
    kept: list[TextInput] = []
    for symbol in sorted(grouped):
        ordered = sorted(grouped[symbol], key=lambda item: item.observed_at)
        kept.extend(ordered[-limit:])
    return tuple(kept)


def _stamp(day: date) -> str:
    moment = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

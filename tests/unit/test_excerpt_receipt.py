"""Filing text may not inherit a metadata timestamp it did not have."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from drift.historical.__main__ import _cache_study, _load
from drift.historical.replay import (
    Json,
    Study,
    _filter_historical_filing_evidence,
    _text_item,
    _write_prompt,
    research_brief,
    texts_for_window,
)
from drift.historical.select import Window
from drift.historical.sources import TextInput, received_filing_excerpt
from drift.manager.evidence_validity import CitationRow, citation_refusal
from drift.research.book import _text_row
from drift.research.collect import collect_excerpts
from drift.research.compact import compact_evidence


def test_collected_excerpt_requires_its_own_receipt_before_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = datetime(2024, 4, 25, 10, 31, 31, tzinfo=UTC)
    historical_cutoff = datetime(2024, 4, 25, 22, tzinfo=UTC)
    filing = TextInput(
        evidence_id="sec:filing:0000018230-24-000016",
        symbol="CAT",
        kind="news",
        observed_at=observed,
        summary="8-K accession 0000018230-24-000016 report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
        document_name="cat.htm",
    )
    monkeypatch.setattr(
        "drift.research.collect.fetch_bytes", lambda _url: b"<p>Revenue $15.8bn</p>"
    )
    monkeypatch.setattr("drift.research.collect.sleep", lambda _seconds: None)
    before = datetime.now(UTC)
    rows, gaps = collect_excerpts(tmp_path, (filing,), frozenset({"CAT"}))
    after = datetime.now(UTC)
    assert not gaps
    metadata = next(row for row in rows if row.source_label == "sec-submissions")
    text = next(row for row in rows if row.source_label == "sec-filing-text")
    assert text.evidence_id != metadata.evidence_id
    assert text.available_at is not None and before <= text.available_at <= after
    evidence = [
        _text_item(row, row.available_at or row.observed_at).model_dump(mode="json")
        for row in rows
    ]
    compact = compact_evidence(
        evidence,
        symbols=frozenset({"CAT"}),
        deep=frozenset({"CAT"}),
        as_of=historical_cutoff,
        require_filing_receipt=True,
    )
    assert {item["evidence_id"] for item in compact} == {metadata.evidence_id}
    visible_later = compact_evidence(
        evidence,
        symbols=frozenset({"CAT"}),
        deep=frozenset({"CAT"}),
        as_of=after,
        require_filing_receipt=True,
    )
    assert text.evidence_id in {item["evidence_id"] for item in visible_later}


def test_excerpt_without_receipt_cannot_be_converted_to_citable_evidence() -> None:
    observed = datetime(2024, 4, 25, 10, 31, 31, tzinfo=UTC)
    text = TextInput(
        evidence_id="sec:excerpt:unknown",
        symbol="CAT",
        kind="news",
        observed_at=observed,
        summary="8-K accession fixture. Excerpt: Unknown receipt.",
        source_label="sec-filing-text",
        limitations=("fixture",),
        available_at=observed,
    )
    with pytest.raises(ValueError, match="receipt"):
        _text_item(text)


@pytest.mark.parametrize(
    ("label", "identity", "summary"),
    [
        (
            "sec-submissions",
            "sec:filing:abc",
            "8-K accession abc report 2024-04-25. Excerpt: Revenue 10.",
        ),
        (
            "sec-submissions",
            "sec:filing:abc",
            "8-K accession abc report 2024-04-25. Revenue rose 10%.",
        ),
        ("sec-submissions", "sec:filing:other", "8-K accession abc report 2024-04-25."),
        ("sec-submissions", "sec:filing:abc", "8-K accession abc report 2024-02-31."),
        (
            "alpaca-news",
            "sec:filing:abc",
            "8-K accession abc report 2024-04-25. Excerpt: Revenue 10.",
        ),
        ("yahoo-rss", "news:abc", "SEC Excerpt: Revenue 10."),
    ],
)
def test_mislabelled_filing_text_is_not_collected_or_compacted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    identity: str,
    summary: str,
) -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    bad = TextInput(
        evidence_id=identity,
        symbol="CAT",
        kind="news",
        observed_at=stamp,
        available_at=stamp,
        summary=summary,
        source_label=label,
        limitations=(),
        document_name="abc.htm",
    )

    def no_fetch(_url: str) -> bytes:
        pytest.fail("invalid metadata must not trigger a document fetch")

    monkeypatch.setattr("drift.research.collect.fetch_bytes", no_fetch)
    rows, gaps = collect_excerpts(tmp_path, (bad,), frozenset({"CAT"}))
    assert not rows and gaps
    window = Window(
        regime="fixture",
        warmup_day=date(2024, 4, 24),
        decision_days=(date(2024, 4, 25),),
        settlement_day=date(2024, 4, 26),
        threshold_index=0,
        total_return=Decimal(0),
        max_drawdown=Decimal(0),
        max_runup=Decimal(0),
    )
    assert not texts_for_window((bad,), window, symbols=("CAT",))
    with pytest.raises(ValueError, match="receipt|metadata"):
        _text_item(bad)
    forged: dict[str, Json] = {
        "evidence_id": identity,
        "symbol": "CAT",
        "kind": "news",
        "observed_at": stamp.isoformat(),
        "available_at": stamp.isoformat(),
        "summary": summary,
        "source_label": label,
    }
    assert not compact_evidence(
        [forged],
        symbols=frozenset({"CAT"}),
        deep=frozenset({"CAT"}),
        as_of=stamp + timedelta(hours=1),
        require_filing_receipt=True,
    )
    assert "Revenue" not in research_brief(
        {"evidence": [forged]},
        stamp + timedelta(hours=1),
        require_filing_receipt=True,
    )


def test_strict_compaction_excludes_legacy_unreceipted_text() -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    legacy: dict[str, Json] = {
        "evidence_id": "sec:filing:abc",
        "symbol": "CAT",
        "kind": "news",
        "observed_at": stamp.isoformat(),
        "available_at": stamp.isoformat(),
        "summary": "8-K accession abc report 2024-04-25. Excerpt: Unknown text.",
        "source_label": "sec-filing-text",
        "limitations": [],
    }
    assert not compact_evidence(
        [legacy],
        symbols=frozenset({"CAT"}),
        deep=frozenset({"CAT"}),
        as_of=stamp + timedelta(hours=1),
        require_filing_receipt=True,
    )
    filtered = _filter_historical_filing_evidence(
        {"evidence": [legacy]}, stamp + timedelta(hours=1)
    )
    assert isinstance(filtered, dict)
    assert filtered["evidence"] == []
    assert filtered["unsafe_evidence_omitted"] == 1
    assert "Unknown text" not in research_brief(
        {"evidence": [legacy]},
        stamp + timedelta(hours=1),
        require_filing_receipt=True,
    )


def test_receipted_text_with_relabelled_or_mismatched_identity_is_rejected() -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    filing = TextInput(
        evidence_id="sec:filing:abc",
        symbol="CAT",
        kind="news",
        observed_at=stamp,
        summary="8-K accession abc report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
    )
    receipt = received_filing_excerpt(filing, "Revenue text.", stamp)
    for invalid in (
        replace(receipt, source_label="sec-submissions"),
        replace(receipt, source_label="alpaca-news"),
        replace(receipt, evidence_id="sec:excerpt:OTHER:sec:filing:abc"),
        replace(receipt, excerpt_received_at=stamp + timedelta(seconds=1)),
        replace(receipt, excerpt_received_at=stamp.replace(tzinfo=None)),
        replace(receipt, excerpt_sha256=None),
        replace(receipt, limitations=(*receipt.limitations, "Excerpt: extra text")),
    ):
        with pytest.raises(ValueError, match="receipt|metadata"):
            _text_item(invalid)


def test_metadata_with_wrong_kind_or_naive_time_is_rejected() -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    filing = TextInput(
        evidence_id="sec:filing:abc",
        symbol="CAT",
        kind="news",
        observed_at=stamp,
        summary="8-K accession abc report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
    )
    for invalid in (
        replace(filing, kind="fundamental"),
        replace(filing, observed_at=stamp.replace(tzinfo=None)),
        replace(filing, available_at=stamp - timedelta(seconds=1)),
    ):
        with pytest.raises(ValueError, match="receipt|metadata"):
            _text_item(invalid)


def test_metadata_cannot_smuggle_excerpt_through_limitations() -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    filing = TextInput(
        evidence_id="sec:filing:abc",
        symbol="CAT",
        kind="news",
        observed_at=stamp,
        summary="8-K accession abc report 2024-04-25.",
        source_label="sec-submissions",
        limitations=("Excerpt: Revenue 10",),
    )
    with pytest.raises(ValueError, match="receipt|metadata"):
        _text_item(filing)
    forged: dict[str, Json] = {
        "evidence_id": filing.evidence_id,
        "symbol": filing.symbol,
        "kind": filing.kind,
        "observed_at": stamp.isoformat(),
        "available_at": stamp.isoformat(),
        "summary": filing.summary,
        "source_label": filing.source_label,
        "limitations": list(filing.limitations),
    }
    assert not compact_evidence(
        [forged],
        symbols=frozenset({"CAT"}),
        deep=frozenset({"CAT"}),
        as_of=stamp + timedelta(hours=1),
        require_filing_receipt=True,
    )


def test_unmarked_metadata_narrative_cannot_reach_historical_prompt(
    tmp_path: Path,
) -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    narrative = "Quarterly revenue was $15.8bn"
    filing = TextInput(
        evidence_id="sec:filing:abc",
        symbol="AAPL",
        kind="news",
        observed_at=stamp,
        summary="8-K accession abc report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(narrative,),
    )
    rows, gaps = collect_excerpts(tmp_path, (filing,), frozenset({"AAPL"}))
    assert not rows and gaps
    with pytest.raises(ValueError, match="receipt|metadata"):
        _text_item(filing)
    with pytest.raises(ValueError, match="receipt|metadata"):
        _text_row(filing, stamp)
    with pytest.raises(ValueError, match="receipt|metadata"):
        received_filing_excerpt(filing, "Receipted text", stamp)
    with pytest.raises(ValueError, match="receipt|metadata"):
        _text_item(replace(filing, limitations=("withdrawn",)))
    clean = replace(filing, limitations=())
    metadata = _text_item(clean).model_dump(mode="json")
    text = received_filing_excerpt(clean, "Receipted text", stamp)
    good_text = _text_item(text).model_dump(mode="json")
    bad_text = dict(good_text)
    bad_text["limitations"] = [*good_text["limitations"], narrative]
    forged = dict(metadata)
    forged["limitations"] = [narrative]
    window = Window(
        regime="fixture",
        warmup_day=date(2024, 4, 24),
        decision_days=(date(2024, 4, 25),),
        settlement_day=date(2024, 4, 26),
        threshold_index=0,
        total_return=Decimal(0),
        max_drawdown=Decimal(0),
        max_runup=Decimal(0),
    )
    _write_prompt(
        tmp_path,
        window,
        "nomemory",
        "sol",
        date(2024, 4, 25),
        {"evidence": [metadata, good_text, forged, bad_text]},
    )
    context = (tmp_path / "context.json").read_text(encoding="utf-8")
    prompt = (tmp_path / "prompt.txt").read_text(encoding="utf-8")
    assert narrative not in context and narrative not in prompt
    assert "sec:filing:abc" in prompt
    assert "Receipted text" in prompt
    assert json.loads(context)["unsafe_evidence_omitted"] == 2


def test_historical_prompt_filters_forged_and_legacy_text_but_keeps_receipted(
    tmp_path: Path,
) -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    filing = TextInput(
        evidence_id="sec:filing:good",
        symbol="AAPL",
        kind="news",
        observed_at=stamp,
        summary="8-K accession good report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
    )
    text = received_filing_excerpt(filing, "VERIFIED SAMPLE", stamp)
    good = _text_item(text).model_dump(mode="json")
    bad = dict(good)
    bad.update(
        {
            "evidence_id": "sec:filing:bad",
            "source_label": "sec-submissions",
            "summary": "8-K accession bad report 2024-04-25. FORGED SAMPLE",
        }
    )
    legacy = dict(good)
    legacy.update(
        {
            "evidence_id": "sec:filing:legacy",
            "limitations": [],
            "summary": "8-K accession legacy report 2024-04-25. Excerpt: LEGACY SAMPLE",
        }
    )
    late_filing = replace(
        filing,
        evidence_id="sec:filing:late",
        summary="8-K accession late report 2024-04-25.",
    )
    late = _text_item(
        received_filing_excerpt(late_filing, "LATE SAMPLE", stamp + timedelta(days=1))
    ).model_dump(mode="json")
    window = Window(
        regime="fixture",
        warmup_day=date(2024, 4, 24),
        decision_days=(date(2024, 4, 25),),
        settlement_day=date(2024, 4, 26),
        threshold_index=0,
        total_return=Decimal(0),
        max_drawdown=Decimal(0),
        max_runup=Decimal(0),
    )
    _write_prompt(
        tmp_path,
        window,
        "nomemory",
        "sol",
        date(2024, 4, 25),
        {"evidence": [good, bad, legacy, late]},
    )
    output = (tmp_path / "prompt.txt").read_text(encoding="utf-8")
    context = json.loads((tmp_path / "context.json").read_text(encoding="utf-8"))
    assert "VERIFIED SAMPLE" in output
    assert "FORGED SAMPLE" not in output and "LEGACY SAMPLE" not in output
    assert "LATE SAMPLE" not in output
    assert context["unsafe_evidence_omitted"] == 3


def test_amendment_supersedes_metadata_and_excerpt_from_same_filing() -> None:
    original_time = datetime(2024, 4, 25, 10, tzinfo=UTC)
    amendment_time = original_time + timedelta(days=1)
    original = TextInput(
        evidence_id="sec:filing:original",
        symbol="CAT",
        kind="news",
        observed_at=original_time,
        summary="10-Q accession original report 2024-03-31.",
        source_label="sec-submissions",
        limitations=(),
    )
    text = received_filing_excerpt(original, "Revenue information.", original_time)
    amendment = TextInput(
        evidence_id="sec:filing:amended",
        symbol="CAT",
        kind="news",
        observed_at=amendment_time,
        summary="10-Q/A accession amended report 2024-03-31.",
        source_label="sec-submissions",
        limitations=(),
    )
    citations = [
        CitationRow(
            evidence_id=row.evidence_id,
            kind=row.kind,
            symbol=row.symbol,
            source_label=row.source_label,
            summary=row.summary,
            limitations=row.limitations,
            observed_at=row.observed_at,
            available_at=row.available_at or row.observed_at,
        )
        for row in (original, text, amendment)
    ]
    for row in citations[:2]:
        refusal = citation_refusal(
            row, amendment_time, citations, policy="research", max_age_hours=336
        )
        assert refusal is not None and refusal.startswith("superseded_evidence")


def test_receipt_cannot_override_a_later_source_availability_time() -> None:
    observed = datetime(2024, 4, 25, 10, tzinfo=UTC)
    release = observed + timedelta(hours=2)
    original = TextInput(
        evidence_id="sec:filing:one",
        symbol="CAT",
        kind="news",
        observed_at=observed,
        available_at=release,
        summary="8-K accession one report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
    )
    excerpt = received_filing_excerpt(original, "Results.", observed)
    assert excerpt.available_at == release
    evidence = _text_item(excerpt, observed).model_dump(mode="json")
    for cutoff, visible in ((observed + timedelta(hours=1), False), (release, True)):
        compact = compact_evidence(
            [evidence],
            symbols=frozenset({"CAT"}),
            deep=frozenset({"CAT"}),
            as_of=cutoff,
        )
        assert bool(compact) is visible


def test_conflicting_acceptance_times_for_same_accession_remain_ambiguous() -> None:
    observed = datetime(2024, 4, 25, 10, tzinfo=UTC)
    first = CitationRow(
        evidence_id="sec:filing:one",
        kind="news",
        symbol="CAT",
        source_label="sec-submissions",
        summary="10-Q accession one report 2024-03-31.",
        limitations=(),
        observed_at=observed,
        available_at=observed,
    )
    disputed = replace(
        first,
        evidence_id="sec:filing:conflict",
        observed_at=observed + timedelta(hours=1),
        available_at=observed + timedelta(hours=1),
    )
    amendment = replace(
        first,
        evidence_id="sec:filing:amended",
        summary="10-Q/A accession amended report 2024-03-31.",
        observed_at=observed + timedelta(days=1),
        available_at=observed + timedelta(days=1),
    )
    assert (
        citation_refusal(
            first,
            amendment.observed_at,
            (first, disputed, amendment),
            policy="research",
            max_age_hours=336,
        )
        is None
    )


def test_excerpt_content_tampering_invalidates_the_receipt() -> None:
    stamp = datetime(2024, 4, 25, 10, tzinfo=UTC)
    filing = TextInput(
        evidence_id="sec:filing:one",
        symbol="CAT",
        kind="news",
        observed_at=stamp,
        summary="8-K accession one report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
    )
    excerpt = received_filing_excerpt(filing, "Original text.", stamp)
    altered = replace(excerpt, summary=excerpt.summary.replace("Original", "Altered"))
    with pytest.raises(ValueError, match="receipt"):
        _text_item(altered)


def test_historical_cache_preserves_receipt_and_digest(tmp_path: Path) -> None:
    observed = datetime(2024, 4, 25, 10, tzinfo=UTC)
    receipt = observed + timedelta(hours=1)
    filing = TextInput(
        evidence_id="sec:filing:one",
        symbol="AAPL",
        kind="news",
        observed_at=observed,
        summary="8-K accession one report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
    )
    text = received_filing_excerpt(filing, "Results.", receipt)
    study = Study(
        bars=(),
        texts=(filing, text),
        benchmark_levels=(),
        benchmark_kind="price_only_substitute",
        benchmark_limitation="fixture",
        price_limitation="fixture",
    )
    _cache_study(tmp_path, study)
    criteria = {
        "windows": {
            "test": {
                "warmup_day": "2024-04-24",
                "decision_days": ["2024-04-25"],
                "settlement_day": "2024-04-26",
                "threshold_index": 0,
                "total_return": "0",
                "max_drawdown": "0",
                "max_runup": "0",
            }
        }
    }
    (tmp_path / "criteria.json").write_text(json.dumps(criteria), encoding="utf-8")
    loaded, _ = _load(tmp_path, "test")
    restored = next(
        row for row in loaded.texts if row.source_label == "sec-filing-text"
    )
    assert restored.excerpt_received_at == receipt
    assert restored.excerpt_sha256 == text.excerpt_sha256
    assert _text_item(restored).available_at == receipt


def test_legacy_excerpt_cache_without_receipt_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = datetime(2024, 4, 25, 10, tzinfo=UTC)
    filing = TextInput(
        evidence_id="sec:filing:abc",
        symbol="CAT",
        kind="news",
        observed_at=observed,
        summary="8-K accession abc report 2024-04-25.",
        source_label="sec-submissions",
        limitations=(),
        document_name="cat.htm",
    )
    cache = tmp_path / "raw" / "excerpt-abc.txt"
    cache.parent.mkdir()
    cache.write_text("old unproven bytes", encoding="utf-8")

    def unavailable(_url: str) -> bytes:
        raise OSError("offline")

    monkeypatch.setattr("drift.research.collect.fetch_bytes", unavailable)
    rows, gaps = collect_excerpts(tmp_path, (filing,), frozenset({"CAT"}))
    assert rows == (filing,)
    assert gaps and "offline" in gaps[0]

"""Filing text may not inherit a metadata timestamp it did not have."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from drift.historical.__main__ import _cache_study, _load
from drift.historical.replay import Study, _text_item
from drift.historical.sources import TextInput, received_filing_excerpt
from drift.manager.evidence_validity import CitationRow, citation_refusal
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
        limitations=("fixture",),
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
    )
    assert {item["evidence_id"] for item in compact} == {metadata.evidence_id}
    visible_later = compact_evidence(
        evidence,
        symbols=frozenset({"CAT"}),
        deep=frozenset({"CAT"}),
        as_of=after,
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

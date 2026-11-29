"""One bounded official-source demonstration; no model, trading or automation."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from drift.historical.replay import _text_item
from drift.historical.sources import TextInput
from drift.prospective.collect import fetch_bytes
from drift.research.collect import collect_excerpts
from drift.research.compact import compact_evidence

SEC_URL = "https://www.sec.gov/Archives/edgar/data/18230/000001823024000016/ex991toformcat1q2024earnin.htm"
FED_URL = (
    "https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm"
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    args.state.mkdir(parents=True, exist_ok=True)
    filing = TextInput(
        evidence_id="sec:filing:0000018230-24-000016",
        symbol="CAT",
        kind="news",
        observed_at=datetime(2024, 4, 25, 10, 31, 31, tzinfo=UTC),
        summary="8-K accession 0000018230-24-000016 report 2024-04-25.",
        source_label="sec-submissions",
        limitations=("acceptance is not proof of historical exhibit availability",),
        document_name="ex991toformcat1q2024earnin.htm",
    )
    start = monotonic()
    rows, gaps = collect_excerpts(args.state, (filing,), frozenset({"CAT"}))
    sec_elapsed = monotonic() - start
    texts = [row for row in rows if row.source_label == "sec-filing-text"]
    sec = {
        "url": SEC_URL,
        "gaps": list(gaps),
        "elapsed_seconds": sec_elapsed,
        "note": (
            "Manually linked exhibit; source recognition is not "
            "historical-byte authentication."
        ),
    }
    if texts:
        text = texts[0]
        assert text.available_at is not None
        evidence = [
            _text_item(row, row.available_at or row.observed_at).model_dump(mode="json")
            for row in rows
        ]
        early = compact_evidence(
            evidence,
            symbols=frozenset({"CAT"}),
            deep=frozenset({"CAT"}),
            as_of=datetime(2024, 4, 25, 22, tzinfo=UTC),
        )
        late = compact_evidence(
            evidence,
            symbols=frozenset({"CAT"}),
            deep=frozenset({"CAT"}),
            as_of=max(text.available_at, datetime.now(UTC)),
        )
        sec.update(
            {
                "received_at": text.available_at.isoformat(),
                "detected_earnings_release": "earnings release"
                in text.summary.casefold(),
                "contains_15_8": "15.8" in text.summary,
                "historical_excerpt_visible": any(
                    row["source_label"] == "sec-filing-text" for row in early
                ),
                "receipt_excerpt_visible": any(
                    row["source_label"] == "sec-filing-text" for row in late
                ),
            }
        )
    start = monotonic()
    fed: dict[str, object] = {"url": FED_URL}
    try:
        body = fetch_bytes(FED_URL)
        received = datetime.now(UTC)
        page = re.sub(
            r"\s+",
            " ",
            html.unescape(re.sub(r"<[^>]+>", " ", body.decode("utf-8", "replace"))),
        )
        if (
            "September 18, 2024" not in page
            or "For release at 2:00 p.m. EDT" not in page
        ):
            raise ValueError("the expected Fed release schedule was not present")
        release = datetime(
            2024, 9, 18, 14, tzinfo=ZoneInfo("America/New_York")
        ).astimezone(UTC)
        fed.update(
            {
                "body_sha256": hashlib.sha256(body).hexdigest(),
                "received_at": received.isoformat(),
                "stated_release_at": release.isoformat(),
                "conservative_available_at": max(received, release).isoformat(),
                "detected_fomc_statement": "FOMC statement" in page
                and "target range" in page,
                "historical_bytes_verified": False,
                "note": (
                    "The release time was read from the official page; "
                    "the current bytes were fetched retrospectively."
                ),
            }
        )
        (args.state / "fed-response.html").write_bytes(body)
    except (OSError, ValueError) as exc:
        fed["error"] = str(exc)
    fed["elapsed_seconds"] = monotonic() - start
    output = {"sec": sec, "fed": fed, "model_calls": 0}
    (args.state / "official-demonstration.json").write_text(
        json.dumps(output, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()

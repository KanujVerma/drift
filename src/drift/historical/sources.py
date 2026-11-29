"""Public inputs for one historical replay.

Alpaca is requested first with the stored paper credentials. A refusal is a
gap, not a guessed price. SEC companyfacts and submissions supply fundamentals
and filings. Yahoo chart bars are the labeled fallback for prices.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from drift.prospective.collect import USER_AGENT, cents, fetch_bytes

ALPACA_DATA_HOST = "https://data.alpaca.markets"
ALPACA_BARS_ROUTE = "/v2/stocks/bars"
Feed = Literal["sip", "iex"]
_SEC_METADATA = re.compile(
    r"(?:10-K/A|10-Q/A|8-K/A|10-K|10-Q|8-K) accession "
    r"(?P<accession>[A-Za-z0-9-]+)(?: report (?P<report>\d{4}-\d{2}-\d{2}))?\."
)
_EXCERPT_MARKER = re.compile(r"\bexcerpt(?:\s+from\s+[^:]{1,80})?\s*:", re.I)
_RECEIPT = re.compile(r"^excerpt received (\S+); sha256 ([0-9a-f]{64})$")
SEC_INPUT_METADATA_NOTE = (
    "SEC submissions row; not the full filing text; not origin authentication"
)
SEC_METADATA_NOTE = (
    "SEC metadata only; origin and historical availability are not authenticated; "
    "original free-text limitations omitted and further caveats may exist"
)
SEC_EXCERPT_NOTE = (
    "excerpt is not the full filing; receipt does not authenticate origin "
    "or earlier availability"
)
NEXT_SESSION_NOTE = (
    "available at the next session open; the source time is after that day's decision"
)


@dataclass(frozen=True)
class CorporateSplit:
    """One source split and the time its API response was received."""

    symbol: str
    ex_date: date
    source_id: str
    kind: str
    received_at: datetime


@dataclass(frozen=True)
class PriceBar:
    """One daily open and close. Volume is text, not a fill price."""

    symbol: str
    day: date
    open_price: str
    close_price: str
    volume: str | None
    source_label: str


@dataclass(frozen=True)
class TimedPriceBar(PriceBar):
    """Pilot-only bar with source receipt and corporate-action observations."""

    received_at: datetime | None = None
    splits: tuple[CorporateSplit, ...] = ()


@dataclass(frozen=True)
class TextInput:
    """A filing or fundamental whose clock is the source time."""

    evidence_id: str
    symbol: str
    kind: Literal["fundamental", "news"]
    observed_at: datetime
    summary: str
    source_label: str
    limitations: tuple[str, ...]
    document_name: str | None = None
    report_date: str | None = None
    available_at: datetime | None = None
    excerpt_received_at: datetime | None = None
    excerpt_sha256: str | None = None


def news_cutoff_gap(rows: tuple[TextInput, ...], cutoff: datetime) -> str | None:
    """Flag responses containing headlines unavailable at the decision cutoff."""
    if any(item.available_at is None or item.available_at > cutoff for item in rows):
        return (
            "News coverage at the decision cutoff is unverified; "
            "some headlines have later or unknown availability."
        )
    return None


def safe_filing_identity(source: object, identity: object, summary: object) -> bool:
    """Do not accept narrative under metadata or a relabelled SEC identity."""
    if not all(isinstance(value, str) for value in (source, identity, summary)):
        return False
    assert isinstance(source, str) and isinstance(identity, str)
    assert isinstance(summary, str)
    if source == "sec-submissions":
        parsed = _SEC_METADATA.fullmatch(summary)
        if parsed is None or identity != f"sec:filing:{parsed.group('accession')}":
            return False
        report = parsed.group("report")
        if report is not None:
            try:
                date.fromisoformat(report)
            except ValueError:
                return False
        return True
    if identity.startswith(("sec:filing:", "sec:excerpt:")):
        return source == "sec-filing-text"
    if source == "sec-filing-text":
        return False
    return _EXCERPT_MARKER.search(summary) is None


def has_excerpt_receipt(item: TextInput) -> bool:
    """Filing text requires its own receipt and a digest bound to the excerpt."""
    if not safe_filing_identity(item.source_label, item.evidence_id, item.summary):
        return False
    if item.source_label in {"sec-submissions", "sec-filing-text"}:
        if item.observed_at.tzinfo is None:
            return False
        if item.available_at is not None and (
            item.available_at.tzinfo is None or item.available_at < item.observed_at
        ):
            return False
    if item.source_label in {"sec-submissions", "sec-filing-text"} and any(
        not isinstance(value, str) or _EXCERPT_MARKER.search(value)
        for value in item.limitations
    ):
        return False
    if item.source_label == "sec-submissions" and item.limitations not in (
        (),
        (SEC_INPUT_METADATA_NOTE,),
        ("SEC submissions row",),
        (SEC_METADATA_NOTE,),
        (SEC_METADATA_NOTE, NEXT_SESSION_NOTE),
    ):
        return False
    if item.source_label.startswith("sec-") and item.kind != "news":
        return item.source_label not in {"sec-submissions", "sec-filing-text"}
    if item.source_label != "sec-filing-text":
        return True
    if (
        item.excerpt_received_at is None
        or item.excerpt_received_at.tzinfo is None
        or item.available_at is None
        or item.available_at.tzinfo is None
        or item.available_at < item.excerpt_received_at
    ):
        return False
    prefix, separator, excerpt = item.summary.partition(" Excerpt: ")
    parsed = _SEC_METADATA.fullmatch(prefix)
    if parsed is None:
        return False
    parent = f"sec:filing:{parsed.group('accession')}"
    if not safe_filing_identity("sec-submissions", parent, prefix):
        return False
    if item.evidence_id not in {parent, f"sec:excerpt:{item.symbol}:{parent}"}:
        return False
    expected = (
        SEC_METADATA_NOTE,
        SEC_EXCERPT_NOTE,
        f"excerpt received {item.excerpt_received_at.isoformat()}; "
        f"sha256 {item.excerpt_sha256}",
    )
    if item.limitations != expected:
        return False
    return bool(separator and excerpt and item.excerpt_sha256) and (
        hashlib.sha256(excerpt.encode()).hexdigest() == item.excerpt_sha256
    )


def safe_filing_row(item: Mapping[str, object], *, require_receipt: bool) -> bool:
    """Validate a serialized evidence row without trusting its source label alone."""
    if not require_receipt:
        return True  # Preserve the existing prospective compatibility path.
    source = item.get("source_label")
    identity = item.get("evidence_id")
    summary = item.get("summary")
    if not safe_filing_identity(source, identity, summary):
        return False
    if source in {"sec-submissions", "sec-filing-text"} and item.get("kind") != "news":
        return False
    if source in {"sec-submissions", "sec-filing-text"}:
        limitations = item.get("limitations", [])
        if not isinstance(limitations, list | tuple) or any(
            not isinstance(value, str) or _EXCERPT_MARKER.search(value)
            for value in limitations
        ):
            return False
        if source == "sec-submissions" and tuple(limitations) not in {
            (SEC_METADATA_NOTE,),
            (SEC_METADATA_NOTE, NEXT_SESSION_NOTE),
        }:
            return False
    if source in {"sec-submissions", "sec-filing-text"}:
        try:
            observed = datetime.fromisoformat(str(item.get("observed_at")))
            available = datetime.fromisoformat(str(item.get("available_at")))
        except ValueError:
            return False
        if observed.tzinfo is None or available.tzinfo is None or available < observed:
            return False
    if source != "sec-filing-text":
        return True
    limitations = item.get("limitations")
    if not isinstance(limitations, list | tuple):
        return False
    matches = [
        match
        for value in limitations
        if isinstance(value, str) and (match := _RECEIPT.fullmatch(value)) is not None
    ]
    if len(matches) != 1:
        return False
    expected = (SEC_METADATA_NOTE, SEC_EXCERPT_NOTE, matches[0].group(0))
    if tuple(limitations) not in {expected, (*expected, NEXT_SESSION_NOTE)}:
        return False
    try:
        received = datetime.fromisoformat(matches[0].group(1))
        observed = datetime.fromisoformat(str(item.get("observed_at")))
        available = datetime.fromisoformat(str(item.get("available_at")))
    except ValueError:
        return False
    if observed.tzinfo is None or available.tzinfo is None or received.tzinfo is None:
        return False
    if available < observed:
        return False
    symbol = item.get("symbol")
    if not all(isinstance(value, str) for value in (identity, source, summary, symbol)):
        return False
    assert isinstance(identity, str) and isinstance(source, str)
    assert isinstance(summary, str) and isinstance(symbol, str)
    return has_excerpt_receipt(
        TextInput(
            evidence_id=identity,
            symbol=symbol,
            kind="news",
            observed_at=observed,
            available_at=available,
            summary=summary,
            source_label=source,
            limitations=expected,
            excerpt_received_at=received,
            excerpt_sha256=matches[0].group(2),
        )
    )


def received_filing_excerpt(
    item: TextInput, text: str, received: datetime
) -> TextInput:
    """Keep exact text separate from metadata and gate it by its receipt."""
    if received.tzinfo is None or not text.strip():
        raise ValueError("filing excerpt requires text and a timezone-aware receipt")
    if item.source_label != "sec-submissions" or not has_excerpt_receipt(item):
        raise ValueError("filing excerpt requires valid SEC metadata")
    digest = hashlib.sha256(text.encode()).hexdigest()
    return replace(
        item,
        evidence_id=f"sec:excerpt:{item.symbol}:{item.evidence_id}",
        summary=f"{item.summary} Excerpt: {text}",
        source_label="sec-filing-text",
        excerpt_received_at=received,
        excerpt_sha256=digest,
        available_at=max(
            item.observed_at, item.available_at or item.observed_at, received
        ),
        limitations=(
            SEC_METADATA_NOTE,
            SEC_EXCERPT_NOTE,
            f"excerpt received {received.isoformat()}; sha256 {digest}",
        ),
    )


@dataclass(frozen=True)
class PriceBook:
    """Prices, the benchmark, and the gaps observed while collecting them."""

    bars: tuple[PriceBar, ...]
    benchmark: tuple[tuple[date, str], ...]
    benchmark_kind: Literal["sp500_total_return", "price_only_substitute"]
    benchmark_limitation: str
    price_limitation: str
    splits: frozenset[date]
    gaps: tuple[str, ...]


def entitled_feeds(statuses: dict[str, int | None]) -> tuple[Feed, ...]:
    """SIP before IEX, and only feeds whose probe can be parsed."""
    chosen: list[Feed] = []
    for feed in ("sip", "iex"):
        if alpaca_access_gap(statuses.get(feed), feed) is None:
            chosen.append(feed)
    return tuple(chosen)


def alpaca_access_gap(status: int | None, feed: str) -> str | None:
    """Describe an Alpaca refusal. ``None`` means that response can be parsed."""
    if status == 200:
        return None
    if status == 401:
        return (
            "Alpaca Market Data API returned HTTP 401 for the stored paper "
            f"credentials on feed {feed}. SIP entitlement, coverage, timestamps, "
            "and adjustment were not observable. No new credential was created."
        )
    if status == 403:
        return (
            "Alpaca Market Data API returned HTTP 403 for "
            f"feed {feed}. That feed is not entitled on the current account."
        )
    if status is None:
        return f"Alpaca Market Data API did not answer for feed {feed}."
    return f"Alpaca Market Data API returned HTTP {status} for feed {feed}."


def credential_names() -> tuple[str, str] | None:
    """Return which existing variable names are set, never their values."""
    pairs = (
        ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"),
        ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"),
    )
    env = dict(os.environ)
    env.update(_dotenv(Path(".env")))
    for key_name, secret_name in pairs:
        if env.get(key_name) and env.get(secret_name):
            return key_name, secret_name
    return None


def probe_alpaca() -> tuple[Feed | None, tuple[str, ...]]:
    """Try SIP, then IEX. The body is discarded; only the status is kept."""
    names = credential_names()
    if names is None:
        return None, (
            "Alpaca credentials are not in the environment or .env. "
            "No new credential was created.",
        )
    gaps: list[str] = []
    for feed in ("sip", "iex"):
        status = _alpaca_status(feed)
        gap = alpaca_access_gap(status, feed)
        if gap is None:
            return feed, tuple(gaps)
        gaps.append(gap)
    return None, tuple(gaps)


def parse_alpaca_bars(symbol: str, payload: object, feed: Feed) -> tuple[PriceBar, ...]:
    """Daily bars from ``GET /v2/stocks/bars``. Timestamps become New York dates."""
    if not isinstance(payload, dict):
        return ()
    bars = payload.get("bars")
    if not isinstance(bars, dict):
        return ()
    rows = bars.get(symbol)
    if not isinstance(rows, list):
        return ()
    parsed: list[PriceBar] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        stamp = item.get("t")
        if not isinstance(stamp, str):
            continue
        opened = cents(item.get("o"))
        closed = cents(item.get("c"))
        if opened is None or closed is None:
            continue
        observed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if observed.tzinfo is None:
            continue
        volume = item.get("v")
        volume_text = str(volume) if isinstance(volume, int | float) else None
        parsed.append(
            PriceBar(
                symbol=symbol,
                day=observed.astimezone(NY).date(),
                open_price=opened,
                close_price=closed,
                volume=volume_text,
                source_label=f"alpaca-bars-v2-{feed}-raw",
            )
        )
    return tuple(parsed)


def parse_yahoo_chart(symbol: str, payload: object) -> tuple[PriceBar, ...]:
    """Quote open and close from a Yahoo chart payload. Adjusted close is not used."""
    frame = _yahoo_frame(payload)
    if frame is None:
        return ()
    stamps, opens, closes, _adj, volumes = frame
    rows: list[PriceBar] = []
    for index, stamp in enumerate(stamps):
        if isinstance(stamp, bool) or not isinstance(stamp, int | float):
            continue
        opened = cents(opens[index]) if index < len(opens) else None
        closed = cents(closes[index]) if index < len(closes) else None
        if opened is None or closed is None:
            continue
        volume = volumes[index] if index < len(volumes) else None
        volume_text = str(volume) if isinstance(volume, int | float) else None
        observed = datetime.fromtimestamp(int(stamp), UTC)
        rows.append(
            PriceBar(
                symbol=symbol,
                day=observed.astimezone(NY).date(),
                open_price=opened,
                close_price=closed,
                volume=volume_text,
                source_label="yahoo-chart-v8",
            )
        )
    return tuple(rows)


def yahoo_adjustment_note(payload: object) -> str | None:
    """Return a note when quote close and adjusted close differ."""
    frame = _yahoo_frame(payload)
    if frame is None:
        return None
    _stamps, _opens, closes, adjusted, _volumes = frame
    for index, close in enumerate(closes):
        if index >= len(adjusted):
            continue
        left = cents(close)
        right = cents(adjusted[index])
        if left is not None and right is not None and left != right:
            return (
                "Yahoo quote close differs from adjusted close. "
                "The replay uses quote open and close, so dividends "
                "are not in the price."
            )
    return None


def yahoo_split_dates(payload: object) -> frozenset[date]:
    """Split dates declared by the chart payload."""
    if not isinstance(payload, dict):
        return frozenset()
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        return frozenset()
    result = chart.get("result")
    if not isinstance(result, list) or not result or not isinstance(result[0], dict):
        return frozenset()
    events = result[0].get("events")
    if not isinstance(events, dict):
        return frozenset()
    splits = events.get("splits")
    if not isinstance(splits, dict):
        return frozenset()
    found: set[date] = set()
    for value in splits.values():
        if not isinstance(value, dict):
            continue
        raw = value.get("date")
        if isinstance(raw, int | float) and not isinstance(raw, bool):
            found.add(datetime.fromtimestamp(int(raw), UTC).astimezone(NY).date())
            continue
        text = value.get("splitDate") or value.get("date")
        if isinstance(text, str):
            found.add(date.fromisoformat(text[:10]))
    return frozenset(found)


def parse_company_facts(symbol: str, payload: object) -> tuple[TextInput, ...]:
    """Revenue and diluted EPS rows with their filed dates. Ambiguous rows are kept."""
    if not isinstance(payload, dict):
        return ()
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        return ()
    gaap = facts.get("us-gaap")
    if not isinstance(gaap, dict):
        return ()
    chosen: list[TextInput] = []
    concepts = (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "EarningsPerShareDiluted",
        "NetIncomeLoss",
        "OperatingIncomeLoss",
        "Assets",
        "Liabilities",
    )
    for concept in concepts:
        block = gaap.get(concept)
        if not isinstance(block, dict):
            continue
        units = block.get("units")
        if not isinstance(units, dict):
            continue
        for unit, rows in units.items():
            if not isinstance(unit, str) or not isinstance(rows, list):
                continue
            for row in rows:
                item = _fact_row(symbol, concept, unit, row)
                if item is not None:
                    chosen.append(item)
    return tuple(chosen)


def parse_submission_filings(symbol: str, payload: object) -> tuple[TextInput, ...]:
    """10-K, 10-Q, and 8-K rows from one SEC submissions document."""
    recent = _recent_table(payload)
    if recent is None:
        return ()
    forms = recent.get("form")
    accessions = recent.get("accessionNumber")
    filed = recent.get("acceptanceDateTime")
    if not isinstance(forms, list) or not isinstance(accessions, list):
        return ()
    if not isinstance(filed, list):
        filed = []
    documents = recent.get("primaryDocument")
    reports = recent.get("reportDate")
    rows: list[TextInput] = []
    allowed = {"10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A"}
    for index, form in enumerate(forms):
        if not isinstance(form, str) or form not in allowed:
            continue
        if index >= len(accessions) or not isinstance(accessions[index], str):
            continue
        raw_time = filed[index] if index < len(filed) else None
        observed = _filing_time(raw_time)
        if observed is None:
            continue
        accession = accessions[index]
        document = _column(documents, index)
        report = _report_date(_column(reports, index))
        report_text = f" report {report}" if report is not None else ""
        rows.append(
            TextInput(
                evidence_id=f"sec:filing:{accession}",
                symbol=symbol,
                kind="news",
                observed_at=observed,
                summary=f"{form} accession {accession}{report_text}.",
                source_label="sec-submissions",
                limitations=(SEC_INPUT_METADATA_NOTE,),
                document_name=document,
                report_date=report,
            )
        )
    return tuple(rows)


def submission_file_names(payload: object) -> tuple[str, ...]:
    """Older submission file names declared beside the recent table."""
    if not isinstance(payload, dict):
        return ()
    filings = payload.get("filings")
    if not isinstance(filings, dict):
        return ()
    files = filings.get("files")
    if not isinstance(files, list):
        return ()
    names: list[str] = []
    for item in files:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return tuple(names)


def benchmark_level(text: str) -> Decimal | None:
    """Parse one positive level. Unusable text is absence, not zero."""
    parsed = cents(text)
    if parsed is None:
        return None
    return Decimal(parsed)


def restamp_companyfact(observed: datetime, source_label: str) -> datetime:
    """Replace a cached 21:00 UTC companyfacts stamp with the filed-date close.

    Older caches placed the value at 21:00 UTC, which can fall before the
    end of the filed New York date. Filings with an acceptance clock are left
    alone.
    """
    if source_label != "sec-companyfacts":
        return observed
    utc = observed.astimezone(UTC)
    if utc.hour == 21 and utc.minute == 0 and utc.second == 0 and utc.microsecond == 0:
        return _filed_date_close(utc.date().isoformat())
    return observed


def _filed_date_close(filed: str) -> datetime:
    """End of the filed New York date. The acceptance clock is not in the row."""
    day = date.fromisoformat(filed)
    return datetime(day.year, day.month, day.day, 23, 59, tzinfo=NY)


def _fact_row(symbol: str, concept: str, unit: str, row: object) -> TextInput | None:
    if not isinstance(row, dict):
        return None
    end = row.get("end")
    filed = row.get("filed")
    form = row.get("form")
    value = row.get("val")
    start = row.get("start")
    start_key = "none"
    start_text = ""
    if isinstance(start, str):
        try:
            date.fromisoformat(start[:10])
        except ValueError:
            start_key = "none"
        else:
            start_key = start[:10]
            start_text = f" period start {start_key}"
    if (
        not isinstance(end, str)
        or not isinstance(filed, str)
        or not isinstance(form, str)
    ):
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    observed = _filed_date_close(filed)
    return TextInput(
        evidence_id=(
            f"sec:fact:{symbol}:{concept}:{end}:{start_key}:{filed}:{form}:{unit}"
        ),
        symbol=symbol,
        kind="fundamental",
        observed_at=observed,
        summary=(
            f"{concept} {value} {unit} period end {end}{start_text} "
            f"form {form} filed {filed}."
        ),
        source_label="sec-companyfacts",
        limitations=(
            "SEC companyfacts value is available at the end of the filed "
            "New York date because the acceptance clock is not in the row; "
            "the row may not say which period it is; not origin authentication",
        ),
    )


def _recent_table(payload: object) -> dict[str, object] | None:
    if not isinstance(payload, dict):
        return None
    filings = payload.get("filings")
    if isinstance(filings, dict):
        recent = filings.get("recent")
        if isinstance(recent, dict):
            return recent
    if isinstance(payload.get("form"), list):
        return payload
    return None


def _column(values: object, index: int) -> str | None:
    if not isinstance(values, list) or index >= len(values):
        return None
    item = values[index]
    if not isinstance(item, str) or item == "":
        return None
    return item


def _report_date(value: str | None) -> str | None:
    if value is None or len(value) < 10:
        return None
    try:
        date.fromisoformat(value[:10])
    except ValueError:
        return None
    return value[:10]


def _filing_time(value: object) -> datetime | None:
    if not isinstance(value, str) or value == "":
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _yahoo_frame(
    payload: object,
) -> tuple[list[object], list[object], list[object], list[object], list[object]] | None:
    if not isinstance(payload, dict):
        return None
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        return None
    result = chart.get("result")
    if not isinstance(result, list) or not result or not isinstance(result[0], dict):
        return None
    first = result[0]
    stamps = first.get("timestamp")
    indicators = first.get("indicators")
    if not isinstance(stamps, list) or not isinstance(indicators, dict):
        return None
    quote = indicators.get("quote")
    if not isinstance(quote, list) or not quote or not isinstance(quote[0], dict):
        return None
    opens = quote[0].get("open")
    closes = quote[0].get("close")
    volumes = quote[0].get("volume")
    if not isinstance(opens, list) or not isinstance(closes, list):
        return None
    adjusted_rows = indicators.get("adjclose")
    adjusted: list[object] = []
    if (
        isinstance(adjusted_rows, list)
        and adjusted_rows
        and isinstance(adjusted_rows[0], dict)
    ):
        raw = adjusted_rows[0].get("adjclose")
        if isinstance(raw, list):
            adjusted = raw
    volume_rows = volumes if isinstance(volumes, list) else []
    return stamps, opens, closes, adjusted, volume_rows


def _alpaca_status(feed: Feed) -> int | None:
    names = credential_names()
    if names is None:
        return None
    env = dict(os.environ)
    env.update(_dotenv(Path(".env")))
    key = env[names[0]]
    secret = env[names[1]]
    query = urllib.parse.urlencode(
        {
            "symbols": "AAPL",
            "timeframe": "1Day",
            "start": "2024-11-01T00:00:00Z",
            "end": "2024-11-05T00:00:00Z",
            "adjustment": "raw",
            "feed": feed,
            "limit": "2",
        }
    )
    request = urllib.request.Request(
        f"{ALPACA_DATA_HOST}{ALPACA_BARS_ROUTE}?{query}",
        headers={
            "APCA-API-KEY-ID": key,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
            status = response.status
            return status if isinstance(status, int) else None
    except urllib.error.HTTPError as error:
        return error.code
    except OSError, urllib.error.URLError:
        return None


def _dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    found: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, value = stripped.split("=", 1)
        found[name] = value.strip().strip('"').strip("'")
    return found


NY = ZoneInfo("America/New_York")


def load_cached_json(path: Path) -> object:
    """Read one cached response. The caller treats a missing file as a gap."""
    return json.loads(path.read_text(encoding="utf-8"))


def cache_bytes(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


def fetch_json(url: str) -> tuple[object | None, str | None]:
    """GET JSON. A network or parse failure is a gap string."""
    try:
        body = fetch_bytes(url)
    except (OSError, urllib.error.URLError) as error:
        return None, str(error)
    try:
        return json.loads(body), None
    except json.JSONDecodeError as error:
        return None, str(error)


def filing_excerpt(body: str, limit: int = 900) -> str:
    """Visible text from one filing, preferring the item that states the event."""
    cleaned = re.sub(r"(?is)<(script|style)\b.*?>.*?</\1>", " ", body)
    cleaned = re.sub(r"(?is)<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    lowered = cleaned.casefold()
    for marker in ("item 2.02", "item 1.01", "item 8.01", "item 7"):
        at = lowered.find(marker)
        if at >= 0:
            return cleaned[at : at + limit]
    return cleaned[:limit]


def filing_archive_url(cik: str, accession: str, document: str) -> str:
    """SEC archive URL for one primary document. The CIK is unpadded."""
    return (
        "https://www.sec.gov/Archives/edgar/data/"
        f"{int(cik)}/{accession.replace('-', '')}/{document}"
    )


def parse_alpaca_corporate_actions(payload: object) -> tuple[frozenset[date], int]:
    """Split ex-dates and the count of cash dividends. Dividends are not prices."""
    if not isinstance(payload, dict):
        return frozenset(), 0
    actions = payload.get("corporate_actions")
    if not isinstance(actions, dict):
        return frozenset(), 0
    splits: set[date] = set()
    for key in ("forward_splits", "reverse_splits"):
        group = actions.get(key)
        if not isinstance(group, list):
            continue
        for item in group:
            if not isinstance(item, dict) or not isinstance(item.get("ex_date"), str):
                continue
            try:
                splits.add(date.fromisoformat(item["ex_date"][:10]))
            except ValueError:
                continue
    dividends = actions.get("cash_dividends")
    count = 0
    if isinstance(dividends, list):
        count = sum(isinstance(item, dict) for item in dividends)
    return frozenset(splits), count


def parse_alpaca_news(
    payload: object, allowed: frozenset[str]
) -> tuple[TextInput, ...]:
    """Headlines attributed only to symbols named on the article."""
    if not isinstance(payload, dict):
        return ()
    rows = payload.get("news")
    if not isinstance(rows, list):
        return ()
    found: list[TextInput] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        headline = item.get("headline")
        created = _filing_time(item.get("created_at"))
        updated = _filing_time(item.get("updated_at"))
        symbols = item.get("symbols")
        if created is None or not isinstance(headline, str) or headline.strip() == "":
            continue
        if isinstance(raw_id, bool) or not isinstance(raw_id, int | str):
            continue
        if not isinstance(symbols, list):
            continue
        blurb = item.get("summary")
        text = headline.strip()
        if isinstance(blurb, str) and blurb.strip():
            text = f"{text} {blurb.strip()}"
        for symbol in symbols:
            if not isinstance(symbol, str) or symbol not in allowed:
                continue
            available = created
            if updated is not None and updated > created:
                available = updated
            found.append(
                TextInput(
                    evidence_id=f"alpaca:news:{raw_id}:{symbol}",
                    symbol=symbol,
                    kind="news",
                    observed_at=created,
                    available_at=available,
                    summary=text[:400],
                    source_label="alpaca-news",
                    limitations=(
                        "Alpaca news headline; not the full article; "
                        "not origin authentication",
                    ),
                )
            )
    return tuple(found)


def load_alpaca_bars(
    symbols: tuple[str, ...],
    start: str,
    end: str,
    *,
    preferred_feed: Feed | None = None,
    check_adjustments: bool = True,
    capture_receipt: bool = False,
    corporate_action_receipts: list[datetime] | None = None,
) -> tuple[str | None, tuple[PriceBar, ...], tuple[str, ...], str, frozenset[date]]:
    """SIP first, then IEX. Raw bars only. A refusal does not invent a price."""
    if credential_names() is None:
        return (
            None,
            (),
            (
                "Alpaca credentials are not in the environment or .env. "
                "No new credential was created.",
            ),
            "",
            frozenset(),
        )
    gaps: list[str] = []
    statuses: dict[str, int | None] = {}
    chosen: Feed | None = None
    for feed in ("sip", "iex"):
        status = _alpaca_status(feed)
        statuses[feed] = status
        gap = alpaca_access_gap(status, feed)
        if gap is None and chosen is None:
            chosen = feed
        elif gap is not None:
            gaps.append(gap)
    candidates = entitled_feeds(statuses)
    if preferred_feed is not None:
        candidates = tuple(feed for feed in candidates if feed == preferred_feed)
        if not candidates:
            gaps.append(f"The selected Alpaca {preferred_feed} feed is unavailable.")
    if not candidates:
        return None, (), tuple(gaps), "", frozenset()
    chosen = None
    bars: tuple[PriceBar, ...] = ()
    for feed in candidates:
        fetched, error = (
            _paged_bars(symbols, start, end, feed, capture_receipt=True)
            if capture_receipt
            else _paged_bars(symbols, start, end, feed)
        )
        present = {bar.symbol for bar in fetched}
        covered = bool(fetched) and all(symbol in present for symbol in symbols)
        if error is None and covered:
            chosen = feed
            bars = fetched
            break
        gaps.append(
            error or f"Alpaca feed {feed} did not cover every requested symbol."
        )
    if chosen is None:
        return None, (), tuple(gaps), "", frozenset()
    note = (
        f"Feed check SIP HTTP {statuses['sip']}, IEX HTTP {statuses['iex']}. "
        f"Book uses Alpaca {chosen} daily bars, adjustment=raw, "
        "rounded half-up to cents. Not dividend-adjusted."
    )
    if check_adjustments and _adjustment_changes(symbols[0], chosen):
        note += " Alpaca adjustment=all changed a sampled close versus raw."
    if capture_receipt:
        splits, dividends, action_gap, split_details = _pilot_corporate_actions(
            symbols, start, end, receipts=corporate_action_receipts
        )
    else:
        splits, dividends, action_gap = _corporate_actions(symbols, start, end)
        split_details = ()
    if action_gap is not None:
        gaps.append(action_gap)
        if corporate_action_receipts is not None:
            corporate_action_receipts.clear()
    if dividends:
        note += f" {dividends} cash dividends were observed and are not credited."
    if capture_receipt:
        bars = tuple(
            replace(
                bar,
                splits=tuple(
                    item for item in split_details if item.symbol == bar.symbol
                ),
            )
            if isinstance(bar, TimedPriceBar)
            else bar
            for bar in bars
        )
    return chosen, bars, tuple(gaps), note, splits


def load_alpaca_news(
    symbols: tuple[str, ...],
    start: str,
    end: str,
    allowed: frozenset[str],
    decision_cutoffs: tuple[datetime, ...] = (),
) -> tuple[tuple[TextInput, ...], str | None]:
    """Headlines in one window. An empty page is a coverage gap, not silence."""
    if credential_names() is None:
        return (), (
            "Alpaca credentials are not in the environment or .env. "
            "No new credential was created."
        )
    found: list[TextInput] = []
    if any(
        cutoff.tzinfo is None or cutoff.utcoffset() is None
        for cutoff in decision_cutoffs
    ):
        raise ValueError("news decision cutoffs must be timezone-aware")
    late_page = False
    token: str | None = None
    seen_tokens: set[str] = set()
    for _page in range(5):
        query = {
            "symbols": ",".join(symbols),
            "start": start,
            "end": end,
            "limit": "50",
        }
        if token is not None:
            query["page_token"] = token
        payload, status, received_at = _alpaca_json_timed("/v1beta1/news", query)
        if status != 200 or payload is None:
            return tuple(found), f"Alpaca news returned HTTP {status}."
        if (
            received_at is None
            or received_at.tzinfo is None
            or received_at.utcoffset() is None
        ):
            return tuple(found), "Alpaca news page has no valid receipt time."
        late_page = late_page or any(
            received_at > cutoff for cutoff in decision_cutoffs
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("news"), list):
            return tuple(found), "Alpaca news page has an invalid response shape."
        found.extend(
            replace(
                item,
                available_at=max(item.available_at or item.observed_at, received_at),
                limitations=item.limitations
                + (
                    f"headline received {received_at.isoformat()}; "
                    "earlier availability and historical bytes are not authenticated",
                ),
            )
            for item in parse_alpaca_news(payload, allowed)
        )
        raw_token = payload.get("next_page_token")
        if raw_token is not None and not isinstance(raw_token, str):
            return tuple(found), "Alpaca news returned an invalid continuation token."
        if not raw_token:
            if not found:
                return (), (
                    "Alpaca news returned no articles for this window. "
                    "An empty page is not proof that nothing was published."
                )
            if late_page:
                return (
                    tuple(found),
                    "News page received after a decision cutoff; "
                    "coverage at that cutoff is unverified.",
                )
            return tuple(found), None
        if raw_token in seen_tokens:
            gap = "Alpaca news repeated a page token; coverage incomplete."
            return tuple(found), gap
        seen_tokens.add(raw_token)
        token = raw_token
    return tuple(found), "Alpaca news results were truncated at five pages."


def _paged_bars(
    symbols: tuple[str, ...],
    start: str,
    end: str,
    feed: Feed,
    *,
    capture_receipt: bool = False,
) -> tuple[tuple[PriceBar, ...], str | None]:
    rows: list[PriceBar] = []
    token: str | None = None
    seen_tokens: set[str] = set()
    for _page in range(20):
        query = {
            "adjustment": "raw",
            "end": end,
            "feed": feed,
            "limit": "10000",
            "start": start,
            "symbols": ",".join(symbols),
            "timeframe": "1Day",
        }
        if token is not None:
            query["page_token"] = token
        if capture_receipt:
            payload, status, received_at = _alpaca_json_timed(ALPACA_BARS_ROUTE, query)
        else:
            payload, status = _alpaca_json(ALPACA_BARS_ROUTE, query)
            received_at = None
        if status != 200 or payload is None:
            return tuple(rows), f"Alpaca bars returned HTTP {status} for feed {feed}."
        if capture_receipt:
            if (
                not isinstance(payload, dict)
                or not isinstance(payload.get("bars"), dict)
                or "next_page_token" not in payload
            ):
                return (), f"Alpaca bars returned a malformed page for feed {feed}."
            page_bars = payload["bars"]
            for symbol, entries in page_bars.items():
                if symbol not in symbols or not isinstance(entries, list):
                    return (), f"Alpaca bars returned a malformed page for feed {feed}."
                try:
                    parsed = parse_alpaca_bars(symbol, payload, feed)
                except TypeError, ValueError:
                    return (), f"Alpaca bars returned malformed rows for feed {feed}."
                if len(parsed) != len(entries):
                    return (), f"Alpaca bars returned malformed rows for feed {feed}."
        if isinstance(payload, dict):
            bars = payload.get("bars")
            if isinstance(bars, dict):
                for symbol in symbols:
                    for bar in parse_alpaca_bars(symbol, payload, feed):
                        rows.append(
                            TimedPriceBar(
                                bar.symbol,
                                bar.day,
                                bar.open_price,
                                bar.close_price,
                                bar.volume,
                                bar.source_label,
                                received_at,
                            )
                            if capture_receipt
                            else bar
                        )
        raw_token = (
            payload.get("next_page_token") if isinstance(payload, dict) else None
        )
        if (
            capture_receipt
            and raw_token is not None
            and (not isinstance(raw_token, str) or not raw_token)
        ):
            return (), f"Alpaca bars returned a malformed page token for feed {feed}."
        if not isinstance(raw_token, str) or raw_token == "":
            return tuple(rows), None
        if capture_receipt and raw_token in seen_tokens:
            return (), f"Alpaca bars repeated a page token for feed {feed}."
        seen_tokens.add(raw_token)
        token = raw_token
    return tuple(rows), f"Alpaca bars for feed {feed} were truncated."


def _adjustment_changes(symbol: str, feed: Feed) -> bool:
    query = {
        "end": "2024-11-08T00:00:00Z",
        "feed": feed,
        "limit": "5",
        "start": "2024-11-01T00:00:00Z",
        "symbols": symbol,
        "timeframe": "1Day",
    }
    raw_query = dict(query)
    raw_query["adjustment"] = "raw"
    all_query = dict(query)
    all_query["adjustment"] = "all"
    raw, raw_status = _alpaca_json(ALPACA_BARS_ROUTE, raw_query)
    adjusted, adjusted_status = _alpaca_json(ALPACA_BARS_ROUTE, all_query)
    if raw_status != 200 or adjusted_status != 200:
        return False
    left = {bar.day: bar.close_price for bar in parse_alpaca_bars(symbol, raw, feed)}
    right = {
        bar.day: bar.close_price for bar in parse_alpaca_bars(symbol, adjusted, feed)
    }
    return any(left[day] != right[day] for day in set(left) & set(right))


def _corporate_actions(
    symbols: tuple[str, ...], start: str, end: str
) -> tuple[frozenset[date], int, str | None]:
    payload, status = _alpaca_json(
        "/v1/corporate-actions",
        {
            "end": end[:10],
            "limit": "1000",
            "start": start[:10],
            "symbols": ",".join(symbols),
            "types": "forward_split,reverse_split,cash_dividend",
        },
    )
    if status != 200 or payload is None:
        return frozenset(), 0, f"Alpaca corporate actions returned HTTP {status}."
    splits, dividends = parse_alpaca_corporate_actions(payload)
    return splits, dividends, None


def _pilot_corporate_actions(
    symbols: tuple[str, ...],
    start: str,
    end: str,
    *,
    receipts: list[datetime] | None = None,
) -> tuple[frozenset[date], int, str | None, tuple[CorporateSplit, ...]]:
    dates: set[date] = set()
    dividends = 0
    details: dict[tuple[str, date], CorporateSplit] = {}
    token: str | None = None
    seen_tokens: set[str] = set()
    for _page in range(20):
        query = {
            "end": end[:10],
            "limit": "1000",
            "start": start[:10],
            "symbols": ",".join(symbols),
            "data_quality": "all",
            "types": "forward_split,reverse_split,unit_split,cash_dividend",
        }
        if token is not None:
            query["page_token"] = token
        payload, status, received = _alpaca_json_timed("/v1/corporate-actions", query)
        if receipts is not None and received is not None:
            receipts.append(received)
        if status != 200 or not isinstance(payload, dict) or received is None:
            return (
                frozenset(dates),
                dividends,
                f"Alpaca corporate actions returned HTTP {status}.",
                tuple(details.values()),
            )
        actions = payload.get("corporate_actions")
        if not isinstance(actions, dict) or "next_page_token" not in payload:
            return (
                frozenset(dates),
                dividends,
                "Alpaca corporate actions response is incomplete.",
                tuple(details.values()),
            )
        page_dates, page_dividends = parse_alpaca_corporate_actions(payload)
        dates.update(page_dates)
        dividends += page_dividends
        for key in ("forward_splits", "reverse_splits", "unit_splits"):
            entries = actions.get(key, [])
            if not isinstance(entries, list):
                return (
                    frozenset(dates),
                    dividends,
                    "Alpaca corporate actions split rows are incomplete.",
                    tuple(details.values()),
                )
            for entry in entries:
                if not isinstance(entry, dict):
                    return (
                        frozenset(dates),
                        dividends,
                        "Alpaca corporate actions split row is invalid.",
                        tuple(details.values()),
                    )
                identifier = entry.get("id")
                symbol: object
                symbols_for_entry: list[object]
                if key == "unit_splits":
                    old_symbol, new_symbol = (
                        entry.get("old_symbol"),
                        entry.get("new_symbol"),
                    )
                    alternate = entry.get("alternate_symbol")
                    ex_date = entry.get("effective_date")
                    if not isinstance(old_symbol, str) or not isinstance(
                        new_symbol, str
                    ):
                        return (
                            frozenset(dates),
                            dividends,
                            "Alpaca unit split attribution is incomplete.",
                            tuple(details.values()),
                        )
                    matches = {
                        value for value in (old_symbol, new_symbol) if value in symbols
                    }
                    if (
                        not matches
                        or old_symbol != new_symbol
                        or alternate not in (None, "", old_symbol)
                    ):
                        return (
                            frozenset(dates),
                            dividends,
                            "Alpaca unit split attribution is incomplete.",
                            tuple(details.values()),
                        )
                    symbols_for_entry = list[object](sorted(matches))
                    symbol = symbols_for_entry[0]
                else:
                    symbol, ex_date = entry.get("symbol"), entry.get("ex_date")
                    new_symbol = entry.get("new_symbol")
                    if new_symbol not in (None, "", symbol):
                        return (
                            frozenset(dates),
                            dividends,
                            "Alpaca split changes ticker and requires "
                            "identity reconciliation.",
                            tuple(details.values()),
                        )
                    symbols_for_entry = [symbol]
                if (
                    not isinstance(symbol, str)
                    or symbol not in symbols
                    or not isinstance(ex_date, str)
                    or not isinstance(identifier, str)
                    or not identifier
                ):
                    return (
                        frozenset(dates),
                        dividends,
                        "Alpaca corporate actions split identity is incomplete.",
                        tuple(details.values()),
                    )
                try:
                    day = date.fromisoformat(ex_date)
                except ValueError:
                    return (
                        frozenset(dates),
                        dividends,
                        "Alpaca corporate actions split ex-date is invalid.",
                        tuple(details.values()),
                    )
                for affected in symbols_for_entry:
                    assert isinstance(affected, str)
                    record = CorporateSplit(
                        affected, day, identifier, key.removesuffix("s"), received
                    )
                    dates.add(day)
                    prior = details.get((affected, day))
                    if prior is not None and (
                        prior.source_id != identifier or prior.kind != record.kind
                    ):
                        return (
                            frozenset(dates),
                            dividends,
                            "Alpaca corporate actions contain conflicting splits.",
                            tuple(details.values()),
                        )
                    if prior is None:
                        details[(affected, day)] = record
        next_token = payload.get("next_page_token")
        if next_token is None:
            return frozenset(dates), dividends, None, tuple(details.values())
        if (
            not isinstance(next_token, str)
            or not next_token
            or next_token in seen_tokens
        ):
            return (
                frozenset(dates),
                dividends,
                "Alpaca corporate actions pagination is invalid.",
                tuple(details.values()),
            )
        seen_tokens.add(next_token)
        token = next_token
    return (
        frozenset(dates),
        dividends,
        "Alpaca corporate actions results were truncated.",
        tuple(details.values()),
    )


def _alpaca_json(path: str, query: dict[str, str]) -> tuple[object | None, int | None]:
    payload, status, _received = _alpaca_json_timed(path, query)
    return payload, status


def _alpaca_json_timed(
    path: str, query: dict[str, str]
) -> tuple[object | None, int | None, datetime | None]:
    names = credential_names()
    if names is None:
        return None, None, None
    env = dict(os.environ)
    env.update(_dotenv(Path(".env")))
    request = urllib.request.Request(
        f"{ALPACA_DATA_HOST}{path}?{urllib.parse.urlencode(query)}",
        headers={
            "APCA-API-KEY-ID": env[names[0]],
            "APCA-API-SECRET-KEY": env[names[1]],
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            status = response.status if isinstance(response.status, int) else None
            body = response.read()
            received_at = datetime.now(UTC)
            return json.loads(body.decode("utf-8")), status, received_at
    except urllib.error.HTTPError as error:
        return None, error.code, None
    except OSError, UnicodeError, urllib.error.URLError, json.JSONDecodeError:
        return None, None, None

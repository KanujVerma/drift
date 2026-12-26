"""Read-only issuer investigations. Fresh SEC receipts never enter frozen reviews."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
import time
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from drift.historical.sources import filing_archive_url
from drift.manager.brief import _time, brief
from drift.prospective.collect import fetch_bytes
from drift.research.universe import universe_by_symbol

Row = dict[str, Any]
TAGS = {
    "sales": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ),
    "operating_income": ("OperatingIncomeLoss",),
    "operating_cash": ("NetCashProvidedByUsedInOperatingActivities",),
    "investment": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
    ),
    "net_income": ("NetIncomeLoss",),
}


def _period(row: Row) -> tuple[date, date]:
    return date.fromisoformat(row["start"]), date.fromisoformat(row["end"])


def _pair(
    rows: list[Row], period: tuple[date, date]
) -> tuple[int, int, tuple[date, date]] | None:
    start, end = period
    values: dict[tuple[date, date], set[int]] = {}
    for row in rows:
        a, b = _period(row)
        if (a, b) != period and not (
            358 <= (start - a).days <= 372
            and 358 <= (end - b).days <= 372
            and abs(((end - start) - (b - a)).days) <= 7
        ):
            continue
        if type(row["val"]) is not int:
            raise ValueError("expected integer USD facts")
        values.setdefault((a, b), set()).add(row["val"])
    if period not in values or len(values) < 2:
        return None
    if len(values) != 2 or any(len(v) != 1 for v in values.values()):
        raise ValueError("ambiguous comparison or conflicting USD values")
    return next(iter(values[period])), next(iter(values[min(values)])), min(values)


def _pct(a: int, b: int) -> str | None:
    return str(round(Decimal(a) * 100 / b, 2)) if b > 0 else None


def analyze(symbol: str, payload: Row, received: datetime) -> Row:
    """Use one filing, its best covered current period and its own prior-year column."""
    name = universe_by_symbol()[symbol]
    if name.kind != "stock" or int(payload["cik"]) != int(name.cik):
        raise ValueError("issuer mismatch")
    if received.tzinfo is None:
        raise ValueError("receipt requires timezone")
    gaap = payload["facts"]["us-gaap"]
    facts = {
        tag: [
            r
            for r in gaap.get(tag, {}).get("units", {}).get("USD", [])
            if r.get("form") in {"10-Q", "10-K", "10-Q/A", "10-K/A"}
            and r.get("start")
            and date.fromisoformat(r["filed"]) <= received.astimezone(UTC).date()
        ]
        for tags in TAGS.values()
        for tag in tags
    }
    rows = [r for group in facts.values() for r in group]
    if not rows:
        raise ValueError("no covered filing")
    end = max(_period(r)[1] for r in rows)
    latest = max(r["filed"] for r in rows if _period(r)[1] == end)
    ids = {r["accn"] for r in rows if r["filed"] == latest and _period(r)[1] == end}
    if len(ids) != 1:
        raise ValueError("ambiguous filing")
    accession = ids.pop()
    starts = {
        _period(r)[0]
        for r in rows
        if r["accn"] == accession
        and _period(r)[1] == end
        and 75 <= (end - _period(r)[0]).days <= 375
    }
    if not starts or end > date.fromisoformat(latest):
        raise ValueError("unexpected reporting period")
    candidates: dict[date, Row] = {}
    for start in sorted(starts):
        metrics: Row = {}
        for key, tags in TAGS.items():
            for tag in tags:
                eligible = [
                    r
                    for r in facts[tag]
                    if r["accn"] == accession and r["filed"] == latest
                ]
                pair = _pair(eligible, (start, end))
                if pair is None:
                    continue
                current, prior, old = pair
                metrics[key] = dict(
                    tag=tag,
                    current=current,
                    prior=prior,
                    prior_period=[str(x) for x in old],
                    change_pct=_pct(current - prior, prior),
                )
                break
        candidates[start] = metrics
    start = max(starts, key=lambda d: (len(candidates[d]), d))
    metrics = candidates[start]
    if len({tuple(v["prior_period"]) for v in metrics.values()}) > 1:
        raise ValueError("incompatible prior periods")
    gaps = [key for key in TAGS if key not in metrics]
    signals: Row = {}
    if "sales" in metrics and "operating_income" in metrics:
        signals["operating_margin_pct"] = {
            k: _pct(metrics["operating_income"][k], metrics["sales"][k])
            for k in ("current", "prior")
        }
    if "operating_cash" in metrics and "investment" in metrics:
        if min(metrics["investment"][k] for k in ("current", "prior")) < 0:
            raise ValueError("unexpected investment sign")
        signals["cash_after_investment_usd"] = {
            k: metrics["operating_cash"][k] - metrics["investment"][k]
            for k in ("current", "prior")
        }
    if "net_income" in metrics and "operating_income" in metrics:
        signals["net_less_operating_usd"] = {
            k: metrics["net_income"][k] - metrics["operating_income"][k]
            for k in ("current", "prior")
        }
    if "cash_after_investment_usd" in signals:
        signals["cash_bridge_usd"] = {
            k: metrics[k]["current"] - metrics[k]["prior"]
            for k in ("operating_cash", "investment")
        }
    questions = []
    cash = signals.get("cash_after_investment_usd")
    if cash and (cash["current"] < 0 or cash["current"] < cash["prior"]):
        questions.append(
            "Cash after investment is negative or fell. Check whether "
            "capacity commitments are backed by contracted demand and "
            "when utilization should rise."
        )
    if signals.get("net_less_operating_usd", {}).get("current", 0) > 0:
        questions.append(
            "Net income exceeds operating income. Reconcile tax and "
            "non-operating gains before relying on earnings multiples."
        )
    margin = signals.get("operating_margin_pct")
    if (
        margin
        and margin["current"]
        and margin["prior"]
        and Decimal(margin["current"]) < Decimal(margin["prior"])
    ):
        questions.append(
            "Operating margin fell. Check segment mix and recurring "
            "costs before extrapolating sales growth."
        )
    if cash and cash["current"] > cash["prior"]:
        questions.append(
            "Check whether cash growth survives normalization of "
            "working capital and temporary spending delays."
        )
    stale = (received.astimezone(UTC).date() - end).days > 150
    return dict(
        symbol=symbol,
        period=[str(start), str(end)],
        filed=latest,
        accession=accession,
        filing=(
            f"https://www.sec.gov/Archives/edgar/data/{int(name.cik)}/"
            f"{accession.replace('-', '')}/{accession}-index.html"
        ),
        received_at=received.isoformat(),
        metrics_usd=metrics,
        signals=signals,
        gaps=gaps,
        older_than_150_days=stale,
        questions=questions,
        next_check=(
            "At the next filing compare matched-period margin and cash "
            "after investment. Verify capital spending definitions and "
            "working capital effects."
        ),
    )


def _receipt(path: Path, url: str, refresh: bool) -> Row:
    if refresh:
        if path.exists():
            raise ValueError("use a new receipt directory")
        time.sleep(0.25)
        raw = fetch_bytes(url, timeout=15)
        receipt = dict(
            url=url,
            received=datetime.now(UTC).isoformat(),
            sha256=hashlib.sha256(raw).hexdigest(),
            raw=raw.decode(),
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x") as f:
            json.dump(receipt, f)
    saved: Row = json.loads(path.read_text())
    if (
        saved["url"] != url
        or hashlib.sha256(saved["raw"].encode()).hexdigest() != saved["sha256"]
    ):
        raise ValueError("receipt mismatch")
    return saved


def _visible(body: str, *, tables: bool = False) -> str:
    if not tables:
        body = re.sub(r"(?is)<table\b.*?</table>", " ", body)
    clean = re.sub(r"(?is)<(script|style|ix:header|ix:hidden)\b.*?</\1>", " ", body)
    clean = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", clean)).split())
    return clean


def _passages(body: str) -> dict[str, str]:
    clean = _visible(body)
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", clean)
    result = {}
    for topic, terms in {
        "investment": (
            "capital expenditures",
            "capital investments",
            "cash capex",
            "additions to property and equipment",
        ),
        "demand": ("demand for", "remaining performance obligations", "sales volume"),
        "risk": (
            "could adversely",
            "may adversely",
            "may negatively",
            "could negatively",
        ),
        "cash": (
            "operating cash flow",
            "cash provided by operating",
            "working capital",
        ),
        "nonoperating": (
            "non-operating",
            "other income (expense)",
            "marketable equity",
            "equity investments in private",
            "valuation gain",
            "valuation loss",
            "upward adjustments",
            "impairment",
        ),
    }.items():
        choices = [
            s
            for s in sentences
            if 60 <= len(s) <= 850 and any(t in s.lower() for t in terms)
        ]
        if choices:
            result[topic] = max(
                choices,
                key=lambda s: (
                    "cash capital expenditures were" in s.lower(),
                    "remaining performance obligations" in s.lower(),
                    "upward adjustments" in s.lower(),
                    "preferred stock" in s.lower() or "convertible" in s.lower(),
                    "billion" in s.lower() or "million" in s.lower(),
                    "$" in s or "%" in s,
                    "non-operating" in s.lower(),
                    any(c.isdigit() for c in s),
                    "increased" in s or "decreased" in s,
                ),
            )
    return result


def _exhibit_links(raw_html: str, primary_doc: str) -> tuple[list[str], int]:
    """Return prioritized non-opinion exhibit HTML filenames and total exhibit count."""
    all_seen: list[str] = []
    all_lower: set[str] = set()
    primary_lower = primary_doc.lower()
    fetchable: list[str] = []
    for name in re.findall(
        r'href=["\']([A-Za-z0-9_.-]+\.html?)["\']', raw_html, re.IGNORECASE
    ):
        lower = name.lower()
        if lower == primary_lower or lower in all_lower:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.html?", name, re.IGNORECASE):
            continue
        all_lower.add(lower)
        all_seen.append(name)
        if re.search(r"(?:^|[^a-z])(?:exhibit|dex|ex)[-_.]?5", name, re.IGNORECASE):
            continue
        fetchable.append(name)

    tier_99_2 = [
        n
        for n in fetchable
        if re.search(r"(?:ex|exhibit|dex)[-_.]?99[-_.]?2(?:\D|$)", n, re.IGNORECASE)
    ]
    tier_99_1 = [
        n
        for n in fetchable
        if n not in tier_99_2
        and re.search(r"(?:ex|exhibit|dex)[-_.]?99[-_.]?1(?:\D|$)", n, re.IGNORECASE)
    ]
    tier_99_other = [
        n
        for n in fetchable
        if n not in tier_99_2
        and n not in tier_99_1
        and re.search(r"(?:ex|exhibit|dex)[-_.]?99", n, re.IGNORECASE)
    ]
    if tier_99_2 or tier_99_1 or tier_99_other:
        return tier_99_2 + tier_99_1 + tier_99_other, len(all_seen)
    return (
        [
            n
            for n in fetchable
            if re.search(r"(?:ex|exhibit|dex)[-_.]?4[-_.]?1(?:\D|$)", n, re.IGNORECASE)
        ],
        len(all_seen),
    )


def _exhibit_excerpt(raw_html: str) -> str:
    text = _visible(raw_html, tables=True)
    match = re.search(
        r"(?i)(initial conversion|conversion rate|conversion price|"
        r"capped call|aggregate principal|interest rate|net proceeds)",
        text,
    )
    if not match:
        return text[:1200]
    start = max(0, match.start() - 200)
    return text[start : start + 1200]


def _filing(folder: Path, symbol: str, report: Row, refresh: bool) -> Row:
    cik = universe_by_symbol()[symbol].cik
    meta = _receipt(
        folder / f"{symbol}-submissions.json",
        f"https://data.sec.gov/submissions/CIK{cik}.json",
        refresh,
    )
    recent = json.loads(meta["raw"])
    if int(recent["cik"]) != int(cik):
        raise ValueError("filing issuer mismatch")
    records = recent["filings"]["recent"]
    accession = report["accession"]
    if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
        raise ValueError("invalid accession")
    i = records["accessionNumber"].index(accession)
    doc = records["primaryDocument"][i]
    if (
        not re.fullmatch(r"[A-Za-z0-9_.-]+\.html?", doc)
        or records["reportDate"][i] != report["period"][1]
        or records["filingDate"][i] != report["filed"]
    ):
        raise ValueError("document mismatch")
    receipt = _receipt(
        folder / f"{symbol}-document.json",
        filing_archive_url(cik, accession, doc),
        refresh,
    )
    passages = _passages(receipt["raw"])
    if not passages:
        raise ValueError("no matching narrative")
    return dict(
        url=receipt["url"],
        received_at=receipt["received"],
        sha256=receipt["sha256"],
        untrusted_excerpts=passages,
        missing_topics=sorted(
            {"demand", "investment", "risk", "cash", "nonoperating"} - passages.keys()
        ),
    )


def _event_topic(items: str | list[str], text: str) -> str:
    if "5.07" in items:
        return "shareholder vote"
    if "5.02" in items:
        return "management or board"
    if "2.02" in items:
        return "results update"
    if "convertible" in text.lower() and "notes" in text.lower():
        return "convertible financing: check potential dilution"
    if "underwriting agreement" in text.lower() or "offering of" in text.lower():
        return "financing: check terms and use of proceeds"
    return "requires review"


def _events(folder: Path, symbol: str, report: Row, refresh: bool) -> Row:
    """Follow recent disclosures without treating an exhibit pointer as evidence."""
    cik = universe_by_symbol()[symbol].cik
    meta = _receipt(
        folder / f"{symbol}-submissions.json",
        f"https://data.sec.gov/submissions/CIK{cik}.json",
        False,
    )
    saved = json.loads(meta["raw"])
    if int(saved["cik"]) != int(cik):
        raise ValueError("issuer mismatch")
    recent = saved["filings"]["recent"]
    through = _time(meta["received"]).date()
    indexes = [
        i
        for i, form in enumerate(recent["form"])
        if form in {"8-K", "8-K/A"}
        and report["filed"] <= recent["filingDate"][i] <= through.isoformat()
    ]
    indexes.sort(key=lambda i: recent["acceptanceDateTime"][i], reverse=True)
    items = []
    for i in indexes[:3]:
        doc = recent["primaryDocument"][i]
        accession = recent["accessionNumber"][i]
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+\.html?", doc
        ):
            raise ValueError("invalid disclosure path")
        url = filing_archive_url(cik, accession, doc)
        entry: Row = dict(
            url=url,
            accession=accession,
            items=recent["items"][i],
            filed=recent["filingDate"][i],
            exhibits_unreviewed="9.01" in recent["items"][i],
        )
        try:
            receipt = _receipt(folder / f"{symbol}-{accession}.json", url, refresh)
            text = _visible(receipt["raw"], tables=True)
            match = re.search(r"(?i)\bitem\s+[1-9]\.\d{2}\b", text)
            if not match:
                raise ValueError("disclosure text not located")
            entry.update(
                topic=_event_topic(
                    entry["items"], text[match.start() : match.start() + 900]
                ),
                untrusted_excerpt=text[match.start() : match.start() + 900],
                received_at=receipt["received"],
                sha256=receipt["sha256"],
            )
            links, total_exhibits = _exhibit_links(receipt["raw"], doc)
            if total_exhibits:
                exhibits: list[Row] = []
                fetched = 0
                for ex_name in links[:2]:
                    ex_url = filing_archive_url(cik, accession, ex_name)
                    ex_entry: Row = {"file": ex_name, "url": ex_url}
                    try:
                        ex_receipt = _receipt(
                            folder / f"{symbol}-{accession}-{ex_name}.json",
                            ex_url,
                            refresh,
                        )
                        ex_entry.update(
                            received_at=ex_receipt["received"],
                            sha256=ex_receipt["sha256"],
                            untrusted_excerpt=_exhibit_excerpt(ex_receipt["raw"]),
                        )
                        fetched += 1
                    except (
                        OSError,
                        ValueError,
                        KeyError,
                        TypeError,
                        AttributeError,
                    ) as ex_error:
                        ex_entry["gap"] = str(ex_error)[:160]
                    exhibits.append(ex_entry)
                remaining = max(0, total_exhibits - fetched)
                entry["exhibits"] = exhibits
                entry["unreviewed_exhibits"] = remaining
                entry["exhibits_unreviewed"] = remaining > 0
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            entry["gap"] = str(error)[:160]
        items.append(entry)
    return dict(
        through=meta["received"],
        unreviewed_count=len(indexes) - len(items),
        disclosures=items,
    )


def case(report: Row) -> Row:
    """Build a falsifiable operating case without conflating growth and valuation."""
    hypothesis: str | None
    strengths: list[str] = []
    challenges: list[str] = []
    gaps = list(report["gaps"])
    if report["older_than_150_days"]:
        gaps.append("period end more than 150 days old")
    if "document" not in report:
        gaps.append("filing narrative unavailable")
    follow = report.get("follow_up", {})
    if not follow or follow.get("unreviewed_count"):
        gaps.append("Disclosure coverage incomplete.")
    if any(
        x.get("gap") or x.get("exhibits_unreviewed")
        for x in follow.get("disclosures", [])
    ):
        gaps.append("Review outstanding disclosures or exhibits.")
    sales = report["metrics_usd"].get("sales", {}).get("change_pct")
    if sales is not None and Decimal(sales) != 0:
        (strengths if Decimal(sales) > 0 else challenges).append(
            f"Sales changed {sales}% year over year."
        )
    margin = report["signals"].get("operating_margin_pct", {})
    if margin.get("current") and margin.get("prior"):
        delta = Decimal(margin["current"]) - Decimal(margin["prior"])
        if delta:
            (strengths if delta > 0 else challenges).append(
                f"Operating margin moved {delta:+} percentage points."
            )
    cash = report["signals"].get("cash_after_investment_usd")
    if cash:
        delta_cash = cash["current"] - cash["prior"]
        if delta_cash:
            (strengths if delta_cash > 0 else challenges).append(
                f"Cash after investment changed by {delta_cash:+,} USD."
            )
        if cash["current"] < 0:
            challenges.append(
                "Operating cash did not cover the selected investment measure."
            )
        if (
            report["metrics_usd"]["investment"]["tag"]
            == "PaymentsToAcquireProductiveAssets"
        ):
            gaps.append("Reconcile productive asset purchases with issuer cash capex.")
    if cash and cash["current"] < cash["prior"] and sales and Decimal(sales) > 0:
        hypothesis = "Expansion may be consuming cash ahead of demand."
        counter = "Growth may require permanently higher spending per dollar of sales."
        test = "Check for improved cash generation while sales still grow."
    elif (
        margin.get("current")
        and margin.get("prior")
        and Decimal(margin["current"]) < Decimal(margin["prior"])
    ):
        hypothesis = "Margin pressure may be temporary."
        counter = "Pricing or product mix may have deteriorated structurally."
        test = "Does the annual margin gap close without a sales decline?"
    else:
        hypothesis = (
            "Reported cash improvement may persist."
            if cash and cash["current"] > cash["prior"]
            else None
        )
        counter = "Working capital timing or deferred investment can flatter cash."
        test = (
            "Compare operating cash and spending separately on the next matched period."
        )
    return dict(
        support=strengths,
        challenge=challenges,
        unresolved=gaps,
        hypothesis=hypothesis,
        counterargument=counter,
        next_filing_test=test,
        status="incomplete" if gaps else "requires thesis review",
    )


def investigate(
    context: Row,
    folder: Path,
    suggestions: tuple[str, ...] = (),
    *,
    refresh: bool = False,
    max_candidates: int = 1,
    all_stocks: bool = False,
) -> Row:
    plan = brief(context, suggestions)
    names = universe_by_symbol()
    ordered = [q["symbol"] for q in plan["questions"]]
    if max_candidates < 0:
        raise ValueError("max_candidates must be nonnegative")
    if max_candidates > 1:
        ordered.extend(plan["top_candidates"][:max_candidates])
    if all_stocks:
        allowed = set(context["mandate"]["allowed_symbols"])
        ordered.extend(
            s for s in sorted(names) if names[s].kind == "stock" and s in allowed
        )
    ordered.extend(suggestions)
    symbols = list(dict.fromkeys(ordered))
    reports: Row = {}
    for symbol in symbols:
        if symbol not in names or symbol not in context["mandate"]["allowed_symbols"]:
            reports[symbol] = {"gap": "outside mandate: research escalation only"}
            continue
        if names[symbol].kind == "etf":
            reports[symbol] = {
                "gap": "ETF requires fund and macro evidence",
                "review": next(
                    (q for q in plan["questions"] if q["symbol"] == symbol), None
                ),
            }
            continue
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{names[symbol].cik}.json"
        path = folder / f"{symbol}.json"
        try:
            receipt = _receipt(path, url, refresh)
            reports[symbol] = analyze(
                symbol,
                json.loads(receipt["raw"]),
                datetime.fromisoformat(receipt["received"]),
            )
            reports[symbol]["sha256"] = receipt["sha256"]
            reports[symbol]["review"] = next(
                (q for q in plan["questions"] if q["symbol"] == symbol), None
            )
            try:
                reports[symbol]["document"] = _filing(
                    folder, symbol, reports[symbol], refresh
                )
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                AttributeError,
            ) as error:
                reports[symbol]["document_gap"] = str(error)[:160]
            try:
                reports[symbol]["follow_up"] = _events(
                    folder, symbol, reports[symbol], refresh
                )
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                IndexError,
                AttributeError,
            ) as error:
                reports[symbol]["follow_up_gap"] = str(error)[:160]
            reports[symbol]["case"] = case(reports[symbol])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            reports[symbol] = {"gap": str(error)[:160]}
    return dict(
        selection_as_of=plan["as_of"],
        priority=plan["research_priority"],
        challenge=plan["challenge_first"],
        issuers=reports,
        limits=(
            "Separate research snapshot. No historical decision use. "
            "Periods may differ across issuers. Cash after investment "
            "is a proxy, not issuer-defined free cash flow. No "
            "valuation or trade authorization."
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("receipts", type=Path)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--top-candidates", type=int, default=1)
    parser.add_argument("--all-stocks", action="store_true")
    args = parser.parse_args()
    data = json.load(sys.stdin)
    print(
        json.dumps(
            investigate(
                data["context"],
                args.receipts,
                tuple(data.get("suggestions", [])),
                refresh=args.refresh,
                max_candidates=args.top_candidates,
                all_stocks=args.all_stocks,
            ),
            indent=2,
        )
    )

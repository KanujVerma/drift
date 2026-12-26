import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from drift.manager.issuer import _passages, _receipt, analyze

NOW = datetime(2026, 12, 25, tzinfo=UTC)


def fact(year: int, value: int, start: str = "07-01") -> dict[str, Any]:
    return dict(
        start=f"{year}-{start}",
        end=f"{year}-09-30",
        form="10-Q",
        filed="2026-10-30",
        accn="0001018724-26-000040",
        val=value,
    )


def payload() -> dict[str, Any]:
    facts = {
        k: {"units": {"USD": [fact(2025, a), fact(2026, b)]}}
        for k, a, b in [
            ("Revenues", 100, 120),
            ("OperatingIncomeLoss", 20, 30),
            ("PaymentsToAcquireProductiveAssets", 15, 60),
            ("NetCashProvidedByUsedInOperatingActivities", 35, 40),
        ]
    }
    return {"cik": 1018724, "facts": {"us-gaap": facts}}


def test_filing_period_and_bridge() -> None:
    data = payload()
    rows = data["facts"]["us-gaap"]["Revenues"]["units"]["USD"]
    rows.extend(
        [
            fact(2026, 300, "01-01"),
            fact(2025, 275, "01-01"),
            dict(fact(2026, 999), filed="2027-01-01"),
        ]
    )
    report = analyze("AMZN", data, NOW)
    assert report["period"][0] == "2026-07-01"
    assert report["signals"]["operating_margin_pct"] == dict(
        current="25.00", prior="20.00"
    )
    assert report["signals"]["cash_after_investment_usd"] == dict(current=-20, prior=20)
    assert report["gaps"] == ["net_income"]
    assert report["questions"]
    rows.append(fact(2026, 121))
    with pytest.raises(ValueError, match="conflicting"):
        analyze("AMZN", data, NOW)


def test_no_cross_filing_or_issuer() -> None:
    data = payload()
    with pytest.raises(ValueError, match="issuer"):
        analyze("MSFT", data, NOW)
    row = data["facts"]["us-gaap"]["OperatingIncomeLoss"]["units"]["USD"][0]
    row.update(accn="older", filed="2025-10-30")
    assert "operating_income" in analyze("AMZN", data, NOW)["gaps"]


def test_receipt_and_excerpts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Capital expenditures increased by 20 percent as we added new capacity."
    body = "<script>" + text + "</script><table>" + text + "</table>"
    assert not _passages(body)
    assert _passages(body + "<p>" + text + "</p>")["investment"] == text
    path = tmp_path / "a.json"
    monkeypatch.setattr("drift.manager.issuer.fetch_bytes", lambda *a, **k: b"abc")
    receipt = _receipt(path, "test", True)
    assert _receipt(path, "test", False) == receipt
    with pytest.raises(ValueError, match="new receipt"):
        _receipt(path, "test", True)
    path.write_text(json.dumps(dict(receipt, raw="altered")))
    with pytest.raises(ValueError, match="mismatch"):
        _receipt(path, "test", False)


def test_growth_challenge_and_research_gap() -> None:
    from drift.manager.issuer import case

    report = analyze("AMZN", payload(), NOW)
    result = case(report)
    assert "Expansion" in result["hypothesis"]
    assert len(result["support"]) == 2
    assert len(result["challenge"]) == 2
    assert "filing narrative unavailable" in result["unresolved"]
    assert result["status"] == "incomplete"


def test_table_disclosure_and_bounded_follow_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from drift.manager.issuer import _events

    ids = [f"0001018724-26-{i:06}" for i in range(4)]
    records = dict(
        accessionNumber=ids,
        form=["8-K"] * 4,
        filingDate=["2020-11-01"] * 4,
        acceptanceDateTime=[f"2020-11-01T0{i}:00:00Z" for i in range(4)],
        primaryDocument=["amzn.htm"] * 4,
        items=["8.01,9.01"] * 4,
    )

    def fetch(url: str, **kwargs: object) -> bytes:
        if "submissions" in url:
            return json.dumps(dict(cik=1018724, filings=dict(recent=records))).encode()
        return b"<table>ITEM 8.01. Issued convertible notes.</table>"

    monkeypatch.setattr("drift.manager.issuer.fetch_bytes", fetch)
    monkeypatch.setattr("drift.manager.issuer.time.sleep", lambda _: None)
    _receipt(
        tmp_path / "AMZN-submissions.json",
        "https://data.sec.gov/submissions/CIK0001018724.json",
        True,
    )
    events = _events(tmp_path, "AMZN", {"filed": "2020-10-30"}, True)
    assert events["unreviewed_count"] == 1
    first = events["disclosures"][0]
    assert first["accession"] == ids[-1] and first["exhibits_unreviewed"]
    assert "dilution" in first["topic"]


def test_nonoperating_passage_and_exhibit_extraction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from drift.manager.issuer import _events, _exhibit_excerpt, _exhibit_links

    note = (
        "The upward adjustments relating to equity investments in private "
        "companies of $62.9 billion reflect nonvoting preferred stock in Anthropic."
    )
    assert _passages(f"<p>{note}</p>")["nonoperating"] == note

    html_8k = (
        '<a href="amzn.htm">self</a>'
        '<a href="ex4-1.htm">ind</a>'
        '<a href="ex5-1.htm">op</a>'
        '<a href="ex99-1.htm">launch</a>'
        '<a href="ex99-2.htm">pricing</a>'
        '<a href="ex99-2.htm">dup</a>'
    )
    assert _exhibit_links(html_8k, "amzn.htm") == (
        ["ex99-2.htm", "ex99-1.htm"],
        4,
    )
    assert _exhibit_links(
        '<a href="ex5a.htm">op</a><a href="ex4-1.htm">ind</a>', "a"
    ) == (["ex4-1.htm"], 2)
    ex_text = (
        "x" * 300
        + " initial conversion rate of 3.2 shares per $1,000 note "
        + "y" * 1500
    )
    assert "initial conversion rate" in _exhibit_excerpt(f"<p>{ex_text}</p>")

    records = dict(
        accessionNumber=["0001018724-26-000001"],
        form=["8-K"],
        filingDate=["2026-12-04"],
        acceptanceDateTime=["2026-12-04T20:00:00Z"],
        primaryDocument=["amzn.htm"],
        items=["8.01,9.01"],
    )

    def fetch(url: str, **kwargs: object) -> bytes:
        if "submissions" in url:
            return json.dumps(dict(cik=1018724, filings=dict(recent=records))).encode()
        if url.endswith("amzn.htm"):
            return (
                b"<p>ITEM 8.01. Convertible notes.</p>"
                b'<a href="ex99-1.htm">1</a><a href="ex99-2.htm">2</a>'
                b'<a href="ex4-1.htm">3</a><a href="ex10-1.HTM">4</a>'
            )
        return b"<p>Initial conversion price is $310.00 per share.</p>"

    monkeypatch.setattr("drift.manager.issuer.fetch_bytes", fetch)
    monkeypatch.setattr("drift.manager.issuer.time.sleep", lambda _: None)
    _receipt(
        tmp_path / "AMZN-submissions.json",
        "https://data.sec.gov/submissions/CIK0001018724.json",
        True,
    )
    events = _events(tmp_path, "AMZN", {"filed": "2026-10-30"}, True)
    disc = events["disclosures"][0]
    assert [e["file"] for e in disc["exhibits"]] == ["ex99-2.htm", "ex99-1.htm"]
    assert "$310.00" in disc["exhibits"][0]["untrusted_excerpt"]
    assert disc["unreviewed_exhibits"] == 2
    assert disc["exhibits_unreviewed"] is True


def test_exhibit_offline_missing_is_graceful(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from drift.manager.issuer import _events

    records = dict(
        accessionNumber=["0001018724-26-000001"],
        form=["8-K"],
        filingDate=["2026-12-04"],
        acceptanceDateTime=["2026-12-04T20:00:00Z"],
        primaryDocument=["amzn.htm"],
        items=["8.01,9.01"],
    )

    def fetch(url: str, **kwargs: object) -> bytes:
        if "submissions" in url:
            return json.dumps(dict(cik=1018724, filings=dict(recent=records))).encode()
        return b'<p>ITEM 8.01. Convertible notes.</p><a href="ex99-2.htm">2</a>'

    monkeypatch.setattr("drift.manager.issuer.fetch_bytes", fetch)
    monkeypatch.setattr("drift.manager.issuer.time.sleep", lambda _: None)
    _receipt(
        tmp_path / "AMZN-submissions.json",
        "https://data.sec.gov/submissions/CIK0001018724.json",
        True,
    )
    _receipt(
        tmp_path / "AMZN-0001018724-26-000001.json",
        "https://www.sec.gov/Archives/edgar/data/1018724/000101872426000001/amzn.htm",
        True,
    )
    events = _events(tmp_path, "AMZN", {"filed": "2026-10-30"}, False)
    disc = events["disclosures"][0]
    assert "gap" in disc["exhibits"][0]
    assert disc["exhibits_unreviewed"] is True
    assert disc["unreviewed_exhibits"] == 1

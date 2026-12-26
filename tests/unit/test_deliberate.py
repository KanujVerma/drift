import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from drift.historical.learning import QuotaDeferred
from drift.manager import deliberate as d
from drift.manager.valuation import scenarios

Row = dict[str, Any]


def example() -> tuple[Row, Row]:
    data = {
        "symbols": ["ABC"],
        "options": ["ABC", "CASH"],
        "book_head": "test",
        "sources": {
            "BOOK": {"as_of": "2026-12-24T18:00:00Z", "cash": "151", "fee": "1"},
            "ABC.facts": {},
            "XYZ.facts": {},
            "ABC.events": {"gap": "unavailable"},
            "ABC.valuation": {
                "close": {"price": "100"},
                "model": scenarios(Decimal(100), Decimal(5), Decimal(1)),
            },
        },
    }
    case = dict(
        symbol="ABC",
        bull=dict(reasoning="Fixture growth case", sources=["ABC.facts"]),
        bear=dict(reasoning="Fixture lower margin", sources=["ABC.facts"]),
        verdict=dict(reasoning="Fixture uncertain value", sources=["ABC.valuation"]),
        upside=dict(exit_pe=25, haircut_pct="0.00", growth_pct="10.00"),
        downside=dict(exit_pe=15, haircut_pct="25.00", growth_pct="-5.00"),
        reversal="Fixture revenue reversal",
        next_check="Fixture next quarterly filing",
    )
    answer = dict(
        cases=[case],
        preferred="ABC",
        runner_up="CASH",
        rationale=dict(
            reasoning="Fixture compares with cash", sources=["BOOK", "ABC.valuation"]
        ),
        strongest_objection=dict(
            reasoning="Fixture weak cash conversion", sources=["ABC.facts", "BOOK"]
        ),
        change_my_mind="Fixture switch to cash",
    )
    return data, answer


@pytest.mark.parametrize("source", ["XYZ.facts", "ABC.events", "ABC.missing", "BOOK"])
def test_source_scope(source: str) -> None:
    data, answer = example()
    answer["cases"][0]["bull"]["sources"] = [source]
    with pytest.raises(ValueError, match="issuer citation"):
        d.validate(data, json.dumps(answer))


@pytest.mark.parametrize(
    "mutation",
    [
        "same",
        "order",
        "foreign",
        "missing",
        "duplicate",
        "reverse",
        "onesided",
        "no_valuation",
    ],
)
def test_invalid_decisions(mutation: str) -> None:
    data, answer = example()
    case = answer["cases"][0]
    if mutation == "same":
        answer["runner_up"] = "ABC"
    if mutation == "order":
        answer["orders"] = []
    if mutation == "foreign":
        answer["preferred"] = "XYZ"
    if mutation == "missing":
        answer["cases"] = []
    if mutation == "duplicate":
        answer["cases"].append(case)
    if mutation == "reverse":
        case["upside"] = case["downside"]
    if mutation == "onesided":
        answer["rationale"]["sources"] = ["BOOK"]
    if mutation == "no_valuation":
        case["verdict"]["sources"] = ["ABC.facts"]
    with pytest.raises(ValueError):
        d.validate(data, json.dumps(answer))


def test_reproducible_and_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, answer = example()

    def fixture(directory: Path, day: object, digest: str, body: bytes) -> str:
        assert hashlib.sha256(body).hexdigest() == digest
        return json.dumps(answer)

    monkeypatch.setattr(d, "_generate", fixture)
    prepared = d.run(data, tmp_path)
    result = d.run(data, tmp_path, True)
    assert result["comparison_cash_remaining"] == "50"
    assert result["scenario_results"]["ABC"]["upside"]["total_return_pct"] == "63.74"
    assert result == d.run(data, tmp_path, True)
    Path(prepared["request"]).write_text("changed")
    with pytest.raises(ValueError, match="changed"):
        d.run(data, tmp_path, True)


def test_quota_no_memo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*args: object) -> str:
        raise QuotaDeferred("reserve")

    monkeypatch.setattr(d, "_generate", blocked)
    assert d.run(example()[0], tmp_path, True)["status"] == "deferred"
    assert not list(tmp_path.rglob("memo.json"))


def test_duplicate_keys() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        d.validate(example()[0], '{"cases":[],"cases":[]}')


def test_status_and_timeout_never_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, _ = example()
    folder = tmp_path / "study"
    assert d.status(data, folder)["status"] == "unprepared"
    assert not folder.exists()

    def timeout(*args: object) -> str:
        raise ValueError("turn/start: the standalone Codex worker timed out")

    monkeypatch.setattr(d, "_generate", timeout)
    assert d.run(data, folder, True)["status"] == "timeout"
    assert d.status(data, folder)["status"] == "unclaimed"
    assert not list(folder.rglob("memo.json"))


def test_packet_includes_existing_holding_theses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    research = {
        "selection_as_of": "2026-12-10T15:10:00+00:00",
        "issuers": {
            "MSFT": {
                "period": ["2026-07-01", "2026-09-30"],
                "metrics_usd": {},
                "signals": {},
                "filing": "https://sec.example/msft",
                "gaps": [],
                "received_at": "2026-12-26T10:00:00+00:00",
                "sha256": "a" * 64,
                "older_than_150_days": False,
                "document": {"untrusted_excerpts": {}},
                "follow_up": {"disclosures": []},
                "review": {
                    "prior_thesis": "Hold two shares for cloud exposure.",
                    "checks": [
                        {
                            "condition": {
                                "kind": "narrative",
                                "text": "Capacity delay",
                            },
                            "triggered_at_close": None,
                        }
                    ],
                },
            },
            "SPY": {
                "gap": "ETF requires fund and macro evidence",
                "review": {
                    "prior_thesis": "Hold broad equity baseline.",
                    "checks": [],
                },
            },
        },
    }
    valuation = {
        "nav": "5000.00",
        "years": 3,
        "as_of": "2026-12-24T18:00:00+00:00",
        "hurdle_pct": "10.00",
        "limits": "Test limits.",
        "comparisons": [],
        "results": {
            "MSFT": {
                "filing": "https://sec.example/msft",
                "received": "2026-12-26T10:00:00+00:00",
                "cash_after_one_share": "2000.00",
                "close": {"price": "400.00"},
                "model": scenarios(Decimal(400), Decimal(20), Decimal(1)),
                "judgment": {"disposition": "omit"},
            },
            "SPY": {"gap": "ETF requires fund and macro evidence"},
        },
    }
    monkeypatch.setattr(d, "investigate", lambda *args, **kwargs: research)
    monkeypatch.setattr(d, "evaluate", lambda *args, **kwargs: valuation)
    book = {
        "head": "head1",
        "cash": "2401.00",
        "fee": "1",
        "holdings": {"MSFT": 2, "SPY": 3},
        "closes": [],
    }
    out = d.packet({"context": {}}, tmp_path, book)
    assert out["sources"]["MSFT.position"] == {
        "prior_thesis": "Hold two shares for cloud exposure.",
        "reassess_if": [{"kind": "narrative", "text": "Capacity delay"}],
    }
    assert sorted(out["sources"]["BOOK"]["existing_theses"]) == ["MSFT", "SPY"]
    assert out["sources"]["BOOK"]["cash_weight_pct"] == "48.02"
    assert "judgment" not in out["sources"]["MSFT.valuation"]


def test_packet_forwards_candidate_flags_and_prompt_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[int, bool]] = []

    def fake_investigate(
        context: Any, folder: Path, suggestions: Any, **kwargs: Any
    ) -> dict[str, Any]:
        seen.append((kwargs["max_candidates"], kwargs["all_stocks"]))
        return {"selection_as_of": "2026-12-10T15:10:00+00:00", "issuers": {}}

    def fake_evaluate(
        inputs: Any, folder: Path, book: Any, **kwargs: Any
    ) -> dict[str, Any]:
        seen.append((kwargs["max_candidates"], kwargs["all_stocks"]))
        return {
            "nav": "5000.00",
            "years": 3,
            "as_of": "2026-12-24T18:00:00+00:00",
            "hurdle_pct": "10.00",
            "limits": "Test limits.",
            "comparisons": [],
            "results": {
                "MSFT": {
                    "filing": "https://sec.example/msft",
                    "received": "2026-12-26T10:00:00+00:00",
                    "cash_after_one_share": "2000.00",
                    "close": {"price": "400.00"},
                    "model": scenarios(Decimal(400), Decimal(20), Decimal(1)),
                    "judgment": {"disposition": "omit"},
                }
            },
        }

    monkeypatch.setattr(d, "investigate", fake_investigate)
    monkeypatch.setattr(d, "evaluate", fake_evaluate)
    with pytest.raises(KeyError):
        d.packet(
            {"context": {}},
            tmp_path,
            {"head": "h", "cash": "2000", "fee": "1", "holdings": {}, "closes": []},
            max_candidates=3,
            all_stocks=True,
        )
    assert seen == [(3, True), (3, True)]
    text = d.prompt(example()[0]).decode()
    assert "nonoperating" in text
    assert "8-K exhibit" in text
    assert "annualized_interim_proxy" in text
    assert "dividend-inclusive" in text

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from drift.historical.learning import QuotaDeferred
from drift.manager import portfolio_plan as pp
from drift.manager.valuation import scenarios

Row = dict[str, Any]


def example() -> tuple[Row, Row]:
    data: Row = {
        "symbols": ["ABC"],
        "options": ["ABC", "CASH"],
        "book_head": "test-head",
        "sources": {
            "BOOK": {
                "as_of": "2026-12-24T18:00:00+00:00",
                "cash": "500.00",
                "fee": "1",
                "nav": "1000.00",
                "hurdle_pct": "10.00",
                "min_cash_pct": "10.00",
                "max_stock_weight_pct": "25.00",
                "max_etf_weight_pct": "40.00",
                "holdings": {"SPY": 2},
                "positions": {
                    "ABC": {
                        "kind": "stock",
                        "price": "100.00",
                        "current_shares": 0,
                        "current_weight_pct": "0.00",
                        "one_share_weight_pct": "10.00",
                        "max_weight_pct": "25.00",
                    },
                    "SPY": {
                        "kind": "etf",
                        "price": "250.00",
                        "current_shares": 2,
                        "current_weight_pct": "50.00",
                        "one_share_weight_pct": "25.00",
                        "max_weight_pct": "40.00",
                        "holding_tax_basis": {
                            "cost_basis_per_share": "200.00",
                            "opened_at": "2026-12-03",
                            "holding_days": 21,
                            "tax_term": "short_term",
                            "unrealized_gain_per_share": "50.00",
                        },
                    },
                },
            },
            "ABC.facts": {},
            "ABC.valuation": {
                "close": {"price": "100.00"},
                "model": scenarios(Decimal(100), Decimal(5), Decimal(1)),
            },
        },
    }
    case = dict(
        symbol="ABC",
        bull=dict(reasoning="Fixture bull revenue case", sources=["ABC.facts"]),
        bear=dict(reasoning="Fixture bear margin case", sources=["ABC.facts"]),
        verdict=dict(reasoning="Fixture valuation verdict", sources=["ABC.valuation"]),
        upside=dict(exit_pe=25, haircut_pct="0.00", growth_pct="10.00"),
        downside=dict(exit_pe=15, haircut_pct="25.00", growth_pct="-5.00"),
        reversal="Fixture reversal threshold",
        next_check="Fixture next quarterly filing",
    )
    answer = dict(
        cases=[case],
        actions=[
            dict(
                symbol="ABC",
                action="buy",
                target_weight_pct="20.00",
                reasoning="Initiate 2 shares of ABC.",
                sources=["BOOK", "ABC.valuation"],
                exit_trigger="Revenue growth falls below zero.",
                next_check="Next quarterly report.",
            ),
            dict(
                symbol="SPY",
                action="trim",
                target_weight_pct="25.00",
                reasoning="Trim one SPY share to reduce concentration.",
                sources=["BOOK"],
                tax_justification="Beats estimated short-term tax hit on gain.",
                exit_trigger="S&P thesis breaks materially.",
                next_check="Monthly macro review.",
            ),
        ],
        portfolio_summary=dict(
            reasoning="Rotate one SPY share into two ABC shares with cash buffer.",
            sources=["BOOK", "ABC.valuation"],
        ),
        strongest_objection=dict(
            reasoning="Realizing short-term gain on SPY carries immediate tax drag.",
            sources=["BOOK", "ABC.facts"],
        ),
        change_my_mind="Reverse if ABC margins compress in the next filing.",
    )
    return data, answer


def test_reconcile_tax_guard_and_sizing() -> None:
    data, answer = example()
    result = pp.reconcile_plan(data, json.dumps(answer))
    assert result["trades_count"] == 2
    assert result["total_fees_usd"] == "2.00"
    assert result["total_estimated_stcg_tax_usd"] == "17.50"
    assert result["cash_after"] == "548.00"
    by_sym = {r["symbol"]: r for r in result["before_after"]}
    assert by_sym["ABC"]["target_shares"] == 2
    assert by_sym["SPY"]["target_shares"] == 1

    answer["actions"][1]["tax_justification"] = None
    with pytest.raises(ValueError, match="tax_justification"):
        pp.reconcile_plan(data, json.dumps(answer))


def test_invalid_weights_direction_and_citations() -> None:
    data, answer = example()
    answer["actions"][0]["target_weight_pct"] = "30.00"
    with pytest.raises(ValueError, match="Weight out of range"):
        pp.reconcile_plan(data, json.dumps(answer))

    data, answer = example()
    answer["actions"][0]["target_weight_pct"] = "0.00"
    with pytest.raises(ValueError, match="zero shares"):
        pp.reconcile_plan(data, json.dumps(answer))

    data, answer = example()
    answer["actions"][1]["sources"] = ["ABC.facts"]
    with pytest.raises(ValueError, match="ETF action"):
        pp.reconcile_plan(data, json.dumps(answer))

    data, answer = example()
    answer["actions"].pop()
    with pytest.raises(ValueError, match="Every held symbol"):
        pp.reconcile_plan(data, json.dumps(answer))


def test_run_writes_json_md_and_handles_quota_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data, answer = example()

    def fixture(directory: Path, day: object, digest: str, body: bytes) -> str:
        assert hashlib.sha256(body).hexdigest() == digest
        return json.dumps(answer)

    monkeypatch.setattr(pp, "_generate", fixture)
    result = pp.run(data, tmp_path, True)
    md = (tmp_path / result["request_sha256"] / "plan.md").read_text()
    assert "| ABC | buy | 0 -> 2 |" in md
    assert "Est. STCG tax: $17.50" in md
    assert result == pp.run(data, tmp_path, True)

    folder_q = tmp_path / "quota"
    monkeypatch.setattr(
        pp, "_generate", lambda *a: (_ for _ in ()).throw(QuotaDeferred("limit"))
    )
    assert pp.run(data, folder_q, True)["status"] == "deferred"
    assert not list(folder_q.rglob("plan.json"))

    folder_t = tmp_path / "timeout"
    monkeypatch.setattr(
        pp,
        "_generate",
        lambda *a: (_ for _ in ()).throw(
            ValueError("turn/start: the standalone Codex worker timed out")
        ),
    )
    assert pp.run(data, folder_t, True)["status"] == "timeout"
    assert not list(folder_t.rglob("plan.json"))


def test_hold_tolerance_and_clamping() -> None:
    data, answer = example()
    data["sources"]["BOOK"]["cash"] = "150.00"
    data["sources"]["BOOK"]["nav"] = "650.00"
    data["sources"]["BOOK"]["positions"]["SPY"]["current_weight_pct"] = "76.92"
    data["sources"]["BOOK"]["positions"]["SPY"]["max_weight_pct"] = "80.00"
    answer["actions"][1] = dict(
        symbol="SPY",
        action="hold",
        target_weight_pct="40.00",
        reasoning="Hold SPY at current share count.",
        sources=["BOOK"],
        exit_trigger="Macro worsens sharply.",
        next_check="Next payroll report.",
    )
    with pytest.raises(ValueError, match="Hold weight deviates"):
        pp.reconcile_plan(data, json.dumps(answer))

    data, answer = example()
    data["sources"]["BOOK"]["cash"] = "199.00"
    data["sources"]["BOOK"]["nav"] = "1000.00"
    data["sources"]["BOOK"]["min_cash_pct"] = "0.00"
    answer["actions"][1] = dict(
        symbol="SPY",
        action="hold",
        target_weight_pct="50.00",
        reasoning="Hold SPY while buying ABC.",
        sources=["BOOK"],
        exit_trigger="Macro worsens sharply.",
        next_check="Next payroll report.",
    )
    res = pp.reconcile_plan(data, json.dumps(answer))
    abc = next(r for r in res["before_after"] if r["symbol"] == "ABC")
    assert abc["target_shares"] == 1
    assert abc["clamped"] is True
    assert res["cash_after"] == "98.00"


def test_rounded_cap_and_min_cash_floor_enforced() -> None:
    data, answer = example()
    data["sources"]["BOOK"]["cash"] = "1000.00"
    data["sources"]["BOOK"]["nav"] = "1000.00"
    data["sources"]["BOOK"]["min_cash_pct"] = "30.00"
    data["sources"]["BOOK"]["holdings"] = {}
    data["sources"]["BOOK"]["positions"]["ABC"]["price"] = "400.00"
    data["sources"]["BOOK"]["positions"]["ABC"]["one_share_weight_pct"] = "40.00"
    answer["actions"] = [
        dict(
            symbol="ABC",
            action="buy",
            target_weight_pct="25.00",
            reasoning="Try buying one share that rounds past 25% cap.",
            sources=["BOOK", "ABC.valuation"],
            exit_trigger="Revenue slows sharply.",
            next_check="Next quarterly report.",
        )
    ]
    with pytest.raises(ValueError, match="Rounded weight"):
        pp.reconcile_plan(data, json.dumps(answer))

    data["sources"]["BOOK"]["positions"]["ABC"]["price"] = "240.00"
    data["sources"]["BOOK"]["positions"]["ABC"]["one_share_weight_pct"] = "24.00"
    data["sources"]["BOOK"]["cash"] = "500.00"
    data["sources"]["BOOK"]["nav"] = "1000.00"
    data["sources"]["BOOK"]["min_cash_pct"] = "30.00"
    with pytest.raises(ValueError, match="min_cash_pct"):
        pp.reconcile_plan(data, json.dumps(answer))


def test_holding_tax_basis_resets_on_sell_and_ignores_future() -> None:
    from datetime import date
    from decimal import Decimal as D

    inputs: Row = {
        "context": {
            "book": {
                "holdings": [
                    {
                        "symbol": "XOM",
                        "quantity": 6,
                        "basis_status": "known",
                        "cost_basis": "960.00",
                    }
                ]
            },
            "decisions": [
                {
                    "symbol": "XOM",
                    "action": "buy",
                    "status": "accepted",
                    "sealed_at": "2024-01-01T15:00:00+00:00",
                },
                {
                    "symbol": "XOM",
                    "action": "sell",
                    "status": "accepted",
                    "sealed_at": "2026-11-01T15:00:00+00:00",
                },
                {
                    "symbol": "XOM",
                    "action": "buy",
                    "status": "accepted",
                    "sealed_at": "2026-12-10T15:00:00+00:00",
                },
                {
                    "symbol": "XOM",
                    "action": "buy",
                    "status": "accepted",
                    "sealed_at": "2027-01-05T15:00:00+00:00",
                },
            ],
        }
    }
    basis = pp._holding_tax_basis(
        inputs, {"holdings": {"XOM": 6}}, {"XOM": D("170")}, date(2026, 12, 24)
    )["XOM"]
    assert basis["opened_at"] == "2026-12-10"
    assert basis["holding_days"] == 14
    assert basis["tax_term"] == "short_term"
    assert basis["unrealized_gain_per_share"] == "10.0000"

    same_stamp = [
        {
            "symbol": "MSFT",
            "action": "buy",
            "status": "accepted",
            "sealed_at": "2026-12-03T15:39:22+00:00",
        },
        {
            "symbol": "XOM",
            "action": "buy",
            "status": "accepted",
            "sealed_at": "2026-12-03T15:39:22+00:00",
        },
    ]
    multi = pp._holding_tax_basis(
        {"context": {"book": {"holdings": []}, "decisions": same_stamp}},
        {"holdings": {"MSFT": 2, "XOM": 6}},
        {"MSFT": D("466"), "XOM": D("160")},
        date(2026, 12, 24),
    )
    assert multi["MSFT"]["opened_at"] == "2026-12-03"
    assert multi["XOM"]["opened_at"] == "2026-12-03"


def test_clamps_rounded_buy_and_add_to_cap() -> None:
    data, answer = example()
    data["sources"]["BOOK"]["cash"] = "1000.00"
    data["sources"]["BOOK"]["nav"] = "1000.00"
    data["sources"]["BOOK"]["holdings"] = {}
    data["sources"]["BOOK"]["positions"]["ABC"]["price"] = "85.00"
    data["sources"]["BOOK"]["positions"]["ABC"]["one_share_weight_pct"] = "8.50"
    answer["actions"] = [
        dict(
            symbol="ABC",
            action="buy",
            target_weight_pct="25.00",
            reasoning="Buy ABC up to cap without rounding breach.",
            sources=["BOOK", "ABC.valuation"],
            exit_trigger="Revenue slows sharply.",
            next_check="Next quarterly report.",
        )
    ]
    res = pp.reconcile_plan(data, json.dumps(answer))
    abc = res["before_after"][0]
    assert abc["target_shares"] == 2
    assert abc["clamped"] is True
    assert Decimal(abc["actual_after_weight_pct"]) <= Decimal("25.00")

    data["sources"]["BOOK"]["cash"] = "915.00"
    data["sources"]["BOOK"]["holdings"] = {"ABC": 1}
    data["sources"]["BOOK"]["positions"]["ABC"]["current_shares"] = 1
    data["sources"]["BOOK"]["positions"]["ABC"]["current_weight_pct"] = "8.50"
    answer["actions"][0]["action"] = "add"
    res_add = pp.reconcile_plan(data, json.dumps(answer))
    abc_add = res_add["before_after"][0]
    assert abc_add["target_shares"] == 2
    assert abc_add["delta_shares"] == 1
    assert abc_add["clamped"] is True
    assert Decimal(abc_add["actual_after_weight_pct"]) <= Decimal("25.00")

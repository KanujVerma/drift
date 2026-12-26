from decimal import Decimal as D
from typing import Any

import pytest

from drift.manager.valuation import earnings, relative, scenarios


def fixture() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    report = dict(
        symbol="MSFT",
        filed="2026-10-30",
        accession="q",
        period=["2026-07-01", "2026-09-30"],
    )
    rows: list[dict[str, Any]] = [
        dict(
            form="10-K",
            accn="fy",
            start="2025-07-01",
            end="2026-06-30",
            filed="2026-08-01",
            val="10",
        ),
        dict(
            form="10-Q",
            accn="q",
            start="2025-07-01",
            end="2025-09-30",
            filed="2026-10-30",
            val="2",
        ),
        dict(
            form="10-Q",
            accn="q",
            start="2026-07-01",
            end="2026-09-30",
            filed="2026-10-30",
            val="3",
        ),
    ]
    return (
        report,
        dict(
            cik=789019,
            facts={
                "us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": rows}}}
            },
        ),
        rows,
    )


def test_annual_plus_stub_minus_prior_and_conflicts() -> None:
    report, payload, rows = fixture()
    rows.append(dict(rows[-1], filed="2027-01-01", val="99"))
    assert earnings(report, payload)["eps"] == "11"
    rows.append(dict(rows[2], val="4"))
    with pytest.raises(ValueError, match="ambiguous"):
        earnings(report, payload)


@pytest.mark.parametrize(
    "change", [dict(start="2025-08-01"), dict(accn="other"), dict(val="14")]
)
def test_incompatible_or_nonpositive(change: dict[str, str]) -> None:
    report, payload, rows = fixture()
    rows[1].update(change)
    with pytest.raises(ValueError):
        earnings(report, payload)


def test_fee_and_hurdle_math() -> None:
    grid = scenarios(D(100), D(5), D(0))["grid"]
    assert grid[2]["required_growth_pct"] == "10.00"
    assert grid[2]["clears_at_ten_pct"]
    assert grid[2]["outcomes"][2]["max_entry_at_hurdle"] == "100.00"
    assert grid[3]["clears_at_ten_pct"] is False
    one = scenarios(D(100), D(5), D(1), 1, D(0))["grid"][2]
    assert one["required_growth_pct"] == "2.00"
    assert one["outcomes"][1]["pnl_vs_idle_cash"] == "-2.00"
    with pytest.raises(ValueError):
        scenarios(D("NaN"), D(5), D(1))


def test_earnings_switch_point() -> None:
    def row(price: str, shares: int) -> dict[str, Any]:
        return dict(
            shares=shares,
            basis=dict(eps="5"),
            close=dict(price=price),
            cash_after_one_share="1",
        )

    (pair,) = relative(
        {"new": row("90", 0), "held": row("100", 1), "other": {"gap": "missing"}}
    )
    assert pair["candidate_discount_pct"] == "10.00"
    assert pair["eps_at_equal_pe"] == "4.500"
    assert not pair["cheaper_after_25pct_eps_cut"]


def test_interim_proxy_eps_and_dividends() -> None:
    from drift.manager.valuation import dividends

    report = dict(
        symbol="XOM",
        filed="2026-11-02",
        accession="0002115436-26-000020",
        period=["2026-07-01", "2026-09-30"],
    )
    eps_rows = [
        dict(
            form="10-Q",
            accn="0002115436-26-000020",
            start="2026-01-01",
            end="2026-09-30",
            filed="2026-11-02",
            val="8.18",
        ),
        dict(
            form="10-Q",
            accn="0002115436-26-000020",
            start="2026-07-01",
            end="2026-09-30",
            filed="2026-11-02",
            val="3.72",
        ),
    ]
    div_rows = [
        dict(
            form="10-Q",
            accn="0002115436-26-000020",
            start="2026-01-01",
            end="2026-09-30",
            filed="2026-11-02",
            val="3.09",
        )
    ]
    payload: dict[str, Any] = {
        "cik": 2115436,
        "facts": {
            "us-gaap": {
                "EarningsPerShareDiluted": {"units": {"USD/shares": eps_rows}},
                "CommonStockDividendsPerShareCashPaid": {
                    "units": {"USD/shares": div_rows}
                },
            }
        },
    }
    with pytest.raises(ValueError, match="No annual EPS"):
        earnings(report, payload)
    proxy = earnings(report, payload, allow_interim_proxy=True)
    assert proxy["basis_kind"] == "annualized_interim_proxy"
    assert D(proxy["eps"]) == D("10.9067")
    div = dividends(report, payload)
    assert div["basis_kind"] == "annualized_interim_proxy"
    assert D(div["annual_dps"]) == D("4.12")
    assert div["tag"] == "CommonStockDividendsPerShareCashPaid"

    no_div = dividends(report, {"cik": 2115436, "facts": {"us-gaap": {}}})
    assert no_div["annual_dps"] == "0"
    assert no_div["basis_kind"] == "none_reported"

    one_q_payload: dict[str, Any] = {
        "cik": 2115436,
        "facts": {
            "us-gaap": {
                "CommonStockDividendsPerShareDeclared": {
                    "units": {
                        "USD/shares": [
                            dict(
                                form="10-Q",
                                accn="0002115436-26-000020",
                                start="2026-07-01",
                                end="2026-09-30",
                                filed="2026-11-02",
                                val="1.03",
                            )
                        ]
                    }
                }
            }
        },
    }
    assert dividends(report, one_q_payload)["basis_kind"] == "none_reported"

    stale_10k_payload: dict[str, Any] = {
        "cik": 2115436,
        "facts": {
            "us-gaap": {
                "CommonStockDividendsPerShareDeclared": {
                    "units": {
                        "USD/shares": [
                            dict(
                                form="10-K",
                                accn="old-fy",
                                start="2023-01-01",
                                end="2023-12-31",
                                filed="2024-02-20",
                                val="3.64",
                            )
                        ]
                    }
                }
            }
        },
    }
    assert dividends(report, stale_10k_payload)["basis_kind"] == "none_reported"


def test_evaluate_enforces_min_cash_after(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from drift.manager import valuation as val

    report, payload, _ = fixture()
    raw = json.dumps(payload)
    monkeypatch.setattr(
        val,
        "investigate",
        lambda *args, **kwargs: {
            "selection_as_of": "2026-12-10T15:10:00+00:00",
            "issuers": {
                "MSFT": {
                    **report,
                    "sha256": "abc",
                    "filing": "https://sec.example/msft",
                    "received_at": "2026-12-26T10:00:00+00:00",
                    "older_than_150_days": False,
                    "signals": {},
                    "case": {
                        "unresolved": [],
                        "next_filing_test": "x",
                        "counterargument": "y",
                    },
                }
            },
        },
    )
    monkeypatch.setattr(
        val, "_receipt", lambda *args, **kwargs: {"sha256": "abc", "raw": raw}
    )
    inputs = {"context": {"mandate": {"min_cash_after": "200"}}}
    book = {
        "head": "h",
        "cash": "250",
        "fee": "1",
        "holdings": {},
        "closes": [
            {
                "symbol": "MSFT",
                "price": "100",
                "at": "2026-12-24T18:00:00+00:00",
                "id": "x:MSFT:close:2026-12-24",
            }
        ],
    }
    out = val.evaluate(inputs, tmp_path, book)
    assert out["results"]["MSFT"]["cash_after_one_share"] is None
    assert "components" in out["results"]["MSFT"]["dividend"]


def test_dividend_inclusive_scenarios() -> None:
    without = scenarios(D(100), D(5), D(1), 3, D(".10"), D(0))["grid"][2]
    with_div = scenarios(D(100), D(5), D(1), 3, D(".10"), D(4))["grid"][2]
    assert D(with_div["outcomes"][2]["pnl_vs_idle_cash"]) == D(
        without["outcomes"][2]["pnl_vs_idle_cash"]
    ) + D(12)
    assert D(with_div["required_growth_pct"]) < D(without["required_growth_pct"])
    huge_div = scenarios(D(100), D(5), D(1), 3, D(".10"), D(60))["grid"][2]
    assert huge_div["required_growth_pct"] is None
    assert huge_div["clears_at_ten_pct"] is True
    assert huge_div["required_terminal_eps"] == "0"

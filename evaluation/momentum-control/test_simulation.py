"""Boundaries of the exploratory, no-model accounting."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from simulation import COHORT, _load_inputs, _rank, simulate


def test_capped_control_accounts_for_split_and_unpaid_dividend() -> None:
    bars = {
        "SPY": {
            "2023-01-03": ("100", "100"),
            "2023-01-04": ("50", "50"),
            "2023-01-05": ("49", "49"),
        }
    }
    actions = [
        {"type": "split", "symbol": "SPY", "ex_date": "2023-01-04", "ratio": "2"},
        {
            "type": "dividend",
            "symbol": "SPY",
            "ex_date": "2023-01-05",
            "payable_date": "2023-01-10",
            "rate": "1",
        },
    ]
    result = simulate(bars, bars, actions, 2023, "limited_spy", 0)
    assert result["shares"]["SPY"] == 48
    assert result["cash"] == Decimal("7599")
    assert result["receivable"] == Decimal("48")
    assert result["ending_equity"] == Decimal("9999")
    assert result["fills"] == 1


def test_open_purchase_on_ex_date_has_no_dividend_entitlement() -> None:
    bars = {"SPY": {"2023-01-03": ("100", "100")}}
    actions = [
        {
            "type": "dividend",
            "symbol": "SPY",
            "ex_date": "2023-01-03",
            "payable_date": "2023-01-10",
            "rate": "1",
        }
    ]
    result = simulate(bars, bars, actions, 2023, "limited_spy", 0)
    assert result["receivable"] == 0
    assert result["ending_equity"] == Decimal("9999")


def test_ambiguous_same_day_dividends_are_not_double_credited() -> None:
    bars = {"SPY": {"2023-01-03": ("100", "100"), "2023-01-04": ("100", "100")}}
    dividend = {
        "type": "dividend",
        "symbol": "SPY",
        "ex_date": "2023-01-04",
        "payable_date": "2023-01-10",
        "rate": "1",
    }
    result = simulate(bars, bars, [dividend, dict(dividend)], 2023, "limited_spy", 0)
    assert result["indeterminate"]
    assert result["receivable"] == 0
    assert any(
        "ambiguous" in warning and "SPY" in warning for warning in result["warnings"]
    )


def test_rank_does_not_use_a_price_after_the_signal_cutoff() -> None:
    adjusted = {
        "AAPL": {"2022-01-31": ("10", "10"), "2022-12-30": ("20", "20")},
        "MSFT": {"2022-01-31": ("10", "10"), "2022-12-30": ("15", "15")},
    }
    before = _rank(adjusted, date(2023, 1, 31))
    adjusted["MSFT"]["2023-02-01"] = ("1000", "1000")
    assert before == ["AAPL", "MSFT"]
    assert _rank(adjusted, date(2023, 1, 31)) == before


def test_restricted_cohort_excludes_unverified_identity_from_ranking() -> None:
    adjusted = {
        "LIN": {"2022-01-31": ("10", "10"), "2022-12-30": ("30", "30")},
        "AAPL": {"2022-01-31": ("10", "10"), "2022-12-30": ("20", "20")},
    }
    assert _rank(adjusted, date(2023, 1, 31), cohort=("AAPL",)) == ["AAPL"]


def test_restricted_cohort_excludes_identity_from_book_and_warnings() -> None:
    bars = {
        symbol: {
            "2021-12-31": ("10", "10"),
            "2022-11-30": ("12", "12"),
            "2022-12-30": ("13", "13"),
            "2023-01-03": ("13", "13"),
            "2023-03-01": ("13", "13"),
        }
        for symbol in COHORT
    }
    cohort = tuple(symbol for symbol in COHORT if symbol != "LIN")
    actions = [{"type": "unresolved", "symbol": "LIN", "ex_date": "2023-03-01"}]
    result = simulate(bars, bars, actions, 2023, "momentum", 0, cohort)
    assert result["fills"] > 0
    assert all(fill["symbol"] != "LIN" for fill in result["transactions"])
    assert not any("LIN identity" in warning for warning in result["warnings"])


def test_one_missing_rank_endpoint_is_reported_when_other_names_can_trade() -> None:
    bars = {
        symbol: {
            "2020-12-31": ("10", "10"),
            "2021-11-30": ("12", "12"),
            "2021-12-31": ("13", "13"),
            "2022-01-03": ("13", "13"),
        }
        for symbol in COHORT
    }
    adjusted = {symbol: dict(rows) for symbol, rows in bars.items()}
    del adjusted["CAT"]["2020-12-31"]
    result = simulate(bars, adjusted, [], 2022, "momentum", 0)
    assert result["fills"] > 0
    assert result["indeterminate"]
    assert any(
        "CAT" in warning and "2021-12-31" in warning for warning in result["warnings"]
    )


def test_insufficient_ranking_marks_cash_book_indeterminate() -> None:
    bars = {symbol: {"2022-01-03": ("10", "10")} for symbol in COHORT}
    result = simulate(bars, {}, [], 2022, "momentum", 0)
    assert result["fills"] == 0
    assert result["indeterminate"]
    assert any("momentum" in warning for warning in result["warnings"])


def test_insufficient_ranking_marks_held_book_indeterminate() -> None:
    bars = {
        symbol: {
            "2020-12-31": ("10", "10"),
            "2021-11-30": ("12", "12"),
            "2021-12-31": ("13", "13"),
            "2022-01-03": ("13", "13"),
            "2022-01-31": ("13", "13"),
            "2022-02-01": ("13", "13"),
        }
        for symbol in COHORT
    }
    adjusted = {symbol: dict(rows) for symbol, rows in bars.items()}
    for symbol in COHORT[:3]:
        adjusted[symbol]["2021-01-29"] = ("10", "10")
    result = simulate(bars, adjusted, [], 2022, "momentum", 0)
    assert result["fills"] == 4 and len(result["shares"]) == 4
    assert result["indeterminate"]
    assert any("2022-01-31" in warning for warning in result["warnings"])


def test_basket_with_missing_initial_open_is_indeterminate() -> None:
    bars = {
        symbol: {"2023-01-03": ("100", "100")} for symbol in ("SPY", "AAPL", "MSFT")
    }
    result = simulate(bars, bars, [], 2023, "basket", 0)
    assert result["fills"] == 0
    assert (
        "missing required open on 2023-01-03; rebalance skipped" in result["warnings"]
    )
    assert result["indeterminate"]


@pytest.mark.parametrize("missing_day", ["2023-01-03", "2023-02-01"])
def test_momentum_with_missing_initial_or_held_open_is_indeterminate(
    missing_day: str,
) -> None:
    cohort = ("AAPL", "CAT", "JPM", "MSFT", "SPY")
    rows = {
        "2021-12-30": ("10", "10"),
        "2022-01-31": ("10", "10"),
        "2022-11-30": ("12", "12"),
        "2022-12-30": ("13", "13"),
        "2023-01-03": ("13", "13"),
        "2023-01-31": ("13", "13"),
        "2023-02-01": ("13", "13"),
    }
    adjusted = {symbol: dict(rows) for symbol in cohort}
    bars = {symbol: dict(rows) for symbol in cohort}
    del bars["AAPL"][missing_day]
    result = simulate(bars, adjusted, [], 2023, "momentum", 0, cohort)
    if missing_day == "2023-02-01":
        assert result["shares"]["AAPL"] > 0
    assert all(fill["day"] != missing_day for fill in result["transactions"])
    assert (
        f"missing required open on {missing_day}; rebalance skipped"
        in result["warnings"]
    )
    assert result["indeterminate"]


@pytest.mark.parametrize("kind", ["stock_mergers", "cash_mergers"])
def test_identified_acquirer_merger_for_cohort_is_reported(
    tmp_path: Path, kind: str
) -> None:
    bar = {"t": "2022-01-03T05:00:00Z", "o": 10, "c": 10}
    for symbol in COHORT:
        for adjustment in ("raw", "split"):
            (tmp_path / f"{symbol}-{adjustment}.json").write_text(
                json.dumps({"next_page_token": None, "bars": [bar]}), encoding="utf-8"
            )
    action = {
        "acquiree_symbol": "CAT",
        "acquirer_symbol": "XOM",
        "effective_date": "2022-06-01",
        "id": "fixture",
    }
    (tmp_path / "corporate-actions.json").write_text(
        json.dumps({"next_page_token": None, "corporate_actions": {kind: [action]}}),
        encoding="utf-8",
    )
    (tmp_path / "corporate-actions-late-payments.json").write_text(
        json.dumps({"next_page_token": None, "cash_dividends": []}), encoding="utf-8"
    )
    _raw, _adjusted, actions, _hashes = _load_inputs(tmp_path)
    assert {"type": "unresolved", "symbol": "CAT", "ex_date": "2022-06-01"} in actions

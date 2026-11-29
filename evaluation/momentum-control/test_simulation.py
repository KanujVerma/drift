"""Boundaries of the exploratory, no-model accounting."""

from datetime import date
from decimal import Decimal

from simulation import _rank, simulate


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


def test_rank_does_not_use_a_price_after_the_signal_cutoff() -> None:
    adjusted = {
        "AAPL": {"2022-01-31": ("10", "10"), "2022-12-30": ("20", "20")},
        "MSFT": {"2022-01-31": ("10", "10"), "2022-12-30": ("15", "15")},
    }
    before = _rank(adjusted, date(2023, 1, 31))
    adjusted["MSFT"]["2023-02-01"] = ("1000", "1000")
    assert before == ["AAPL", "MSFT"]
    assert _rank(adjusted, date(2023, 1, 31)) == before

"""Study-cost quotes are simulation-only and do not mutate portfolio books."""

from pathlib import Path

import pytest
from test_manager_cycle import _mandate, _packet, _proposal

from drift.ledger.sqlite import SQLiteLedger
from drift.manager.service import PortfolioManager


def _book(tmp_path: Path) -> Path:
    path = tmp_path / "study.sqlite"
    mandate = _mandate().model_copy(update={"min_cash_after": "2000"})
    PortfolioManager.open(path, _packet(), mandate)
    return path


def test_basis_point_costs_are_included_in_position_limit(tmp_path):
    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    head = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    flat = quote_study_fill(path, "buy", "ACME", 25, "99.9", 0)
    primary = quote_study_fill(path, "buy", "ACME", 25, "99.9", 10)
    sensitivity = quote_study_fill(path, "buy", "ACME", 25, "99.9", 25)
    assert flat["total_fee"] == "1" and flat["passes_quoted_limits"] is True
    assert primary["total_fee"] == "3.4975" and primary["passes_quoted_limits"] is False
    assert (
        sensitivity["total_fee"] == "7.24375"
        and sensitivity["passes_quoted_limits"] is False
    )
    assert any("unsafe_position_limit" in reason for reason in primary["reasons"])
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == head


def test_study_quote_rejects_unapproved_scenario_and_oversell(tmp_path):
    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    with pytest.raises(ValueError, match="scenario"):
        quote_study_fill(path, "buy", "ACME", 1, "100", 15)
    with pytest.raises(ValueError, match="order"):
        quote_study_fill(path, "buy", "ACME", 1.5, "100", 10)
    result = quote_study_fill(path, "sell", "ACME", 1, "100", 10)
    assert result["passes_quoted_limits"] is False
    assert any("unsafe_oversell" in reason for reason in result["reasons"])


def test_sell_quote_uses_the_book_holdings_and_remains_nonexecuting(tmp_path):
    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    manager = PortfolioManager.recover(path)
    assert manager.propose(_proposal())["status"] == "accepted"
    head = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    result = quote_study_fill(path, "sell", "ACME", 10, "110", 10)
    assert result["passes_quoted_limits"] is True
    assert result["total_fee"] == "2.1"
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == head


def test_cash_floor_uses_total_cost_including_basis_points(tmp_path):
    from drift.information.study_costs import quote_study_fill

    path = tmp_path / "study.sqlite"
    packet = _packet()
    packet = packet.model_copy(
        update={
            "portfolio_context": packet.portfolio_context.model_copy(
                update={"cash": "2002"}
            )
        }
    )
    mandate = _mandate().model_copy(update={"min_cash_after": "2000"})
    PortfolioManager.open(path, packet, mandate)
    flat = quote_study_fill(path, "buy", "ACME", 1, "1", 0)
    primary = quote_study_fill(path, "buy", "ACME", 1, "1", 10)
    assert flat["passes_quoted_limits"] is True
    assert primary["passes_quoted_limits"] is False
    assert primary["total_fee"] == "1.001"
    assert any("unsafe_cash" in reason for reason in primary["reasons"])


def test_fee_quote_is_independent_of_ambient_decimal_precision(tmp_path):
    from decimal import localcontext

    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    with localcontext() as context:
        context.prec = 4
        result = quote_study_fill(path, "buy", "ACME", 25, "99.9", 10)
    assert result["total_fee"] == "3.4975"
    assert result["passes_quoted_limits"] is False


def test_study_quote_refuses_a_book_in_a_pilot_shaped_directory(tmp_path):
    from drift.information.study_costs import quote_study_fill

    observation = tmp_path / "observation"
    observation.mkdir()
    path = observation / "sol.sqlite"
    mandate = _mandate().model_copy(update={"min_cash_after": "2000"})
    PortfolioManager.open(path, _packet(), mandate)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="prospective|pilot"):
        quote_study_fill(path, "buy", "ACME", 1, "100", 10)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before

"""Study-cost quotes are simulation-only and do not mutate portfolio books."""

from pathlib import Path
from typing import Any, cast

import pytest
from test_manager_cycle import _mandate, _packet, _proposal

from drift.ledger.sqlite import SQLiteLedger
from drift.manager.service import PortfolioManager


def _mapping(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    assert all(isinstance(key, str) for key in value)
    return cast(dict[str, Any], value)


def _reasons(value: object) -> list[str]:
    assert isinstance(value, list)
    assert all(isinstance(item, str) for item in value)
    return cast(list[str], value)


def _book(tmp_path: Path) -> Path:
    path = tmp_path / "study.sqlite"
    mandate = _mandate().model_copy(update={"min_cash_after": "2000"})
    PortfolioManager.open(path, _packet(), mandate)
    return path


def test_basis_point_costs_are_included_in_position_limit(tmp_path: Path) -> None:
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
    assert any(
        "unsafe_position_limit" in reason for reason in _reasons(primary["reasons"])
    )
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == head


def test_study_quote_rejects_unapproved_scenario_and_oversell(tmp_path: Path) -> None:
    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    with pytest.raises(ValueError, match="scenario"):
        quote_study_fill(path, "buy", "ACME", 1, "100", 15)
    with pytest.raises(ValueError, match="order"):
        quote_study_fill(path, "buy", "ACME", cast(Any, 1.5), "100", 10)
    result = quote_study_fill(path, "sell", "ACME", 1, "100", 10)
    assert result["passes_quoted_limits"] is False
    assert any("unsafe_oversell" in reason for reason in _reasons(result["reasons"]))


def test_sell_quote_uses_the_book_holdings_and_remains_nonexecuting(
    tmp_path: Path,
) -> None:
    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    manager = PortfolioManager.recover(path)
    assert _mapping(manager.propose(_proposal()))["status"] == "accepted"
    head = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    result = quote_study_fill(path, "sell", "ACME", 10, "110", 10)
    assert result["passes_quoted_limits"] is True
    assert result["total_fee"] == "2.1"
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == head


def test_cash_floor_uses_total_cost_including_basis_points(tmp_path: Path) -> None:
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
    assert any("unsafe_cash" in reason for reason in _reasons(primary["reasons"]))


def test_fee_quote_is_independent_of_ambient_decimal_precision(tmp_path: Path) -> None:
    from decimal import localcontext

    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    with localcontext() as context:
        context.prec = 4
        result = quote_study_fill(path, "buy", "ACME", 25, "99.9", 10)
    assert result["total_fee"] == "3.4975"
    assert result["passes_quoted_limits"] is False


def test_study_quote_refuses_a_book_in_a_pilot_shaped_directory(tmp_path: Path) -> None:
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


def test_study_quote_refuses_rounded_notional_at_extreme_precision(
    tmp_path: Path,
) -> None:
    from drift.information.study_costs import quote_study_fill

    path = _book(tmp_path)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises((ValueError, OverflowError)):
        quote_study_fill(
            path, "buy", "ACME", 99999, "99999999999999999999999999999999", 10
        )
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


def test_unsettled_cash_claim_is_not_spendable_in_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The current manager ledger has no claim events; inject a real kernel state."""
    from test_evaluator_portfolio import _claim, _kernel

    import drift.information.study_costs as costs
    from drift.domain.events import AuditEvent
    from drift.manager.book import replay

    path = _book(tmp_path)
    kernel = _kernel("2002")
    kernel.record_claim(_claim(quantity=100, per_share="50"))
    original_replay = replay

    def with_unsettled_claim(events: tuple[AuditEvent, ...]) -> Any:
        packet, mandate, packet_hash, mandate_hash, book_id, _ = original_replay(events)
        return packet, mandate, packet_hash, mandate_hash, book_id, kernel

    monkeypatch.setattr(costs, "replay", with_unsettled_claim)
    result = costs.quote_study_fill(path, "buy", "ACME", 1, "1", 10)
    assert kernel.state.pending_claims_value == 5000
    assert result["passes_quoted_limits"] is False
    assert any("unsafe_cash" in reason for reason in _reasons(result["reasons"]))


def test_source_bound_cost_quote_requires_a_causal_recorded_trade(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    from test_manager_cycle import BUY_AT, BUY_ID

    from drift.information.study_costs import quote_recorded_trade
    from drift.manager.models import EvidenceItem

    trade_at = datetime(2026, 1, 6, 15, 0, tzinfo=UTC)
    trade = EvidenceItem(
        evidence_id="study-trade",
        kind="observation",
        symbol="ACME",
        observed_at=trade_at,
        available_at=trade_at + timedelta(seconds=1),
        limitations=("synthetic trade; not origin authenticated",),
        summary="Synthetic trade",
        source_label="fixture",
        price="99.9",
        price_role="trade",
    )
    packet = _packet()
    packet = packet.model_copy(update={"evidence": packet.evidence + (trade,)})
    mandate = _mandate().model_copy(
        update={
            "min_cash_after": "2000",
            "fill_price_source": "post_decision_execution",
        }
    )
    path = tmp_path / "study.sqlite"
    manager, _ = PortfolioManager.open(path, packet, mandate)
    assert _mapping(manager.propose(_proposal()))["status"] == "accepted"
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="available"):
        quote_recorded_trade(path, BUY_ID, "study-trade", trade_at, 10)
    quoted = quote_recorded_trade(
        path, BUY_ID, "study-trade", trade_at + timedelta(seconds=1), 10
    )
    assert quoted["quoted_price"] == "99.9"
    assert quoted["evidence_id"] == "study-trade"
    assert quoted["evidence_sha256"]
    assert quoted["book_head"] == before
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before
    assert BUY_AT < trade_at
    assert (
        _mapping(manager.execute_pending(trade_at + timedelta(seconds=1)))["status"]
        == "filled"
    )
    with pytest.raises(ValueError, match="after the cutoff"):
        quote_recorded_trade(path, BUY_ID, "study-trade", trade_at, 10)
    with pytest.raises(ValueError, match="settlement"):
        quote_recorded_trade(
            path, BUY_ID, "study-trade", trade_at + timedelta(seconds=1), 10
        )


@pytest.mark.parametrize(
    "case", ["wrong_symbol", "wrong_role", "same_session", "late_receipt"]
)
def test_recorded_trade_quote_rejects_wrong_or_noncausal_evidence(
    tmp_path: Path, case: str
) -> None:
    from datetime import UTC, datetime, timedelta

    from test_manager_cycle import BUY_ID

    from drift.information.study_costs import quote_recorded_trade
    from drift.manager.models import EvidenceItem

    when = datetime(2026, 1, 6, 15, tzinfo=UTC)
    fields = {
        "evidence_id": "candidate",
        "kind": "observation",
        "symbol": "ACME",
        "observed_at": when,
        "available_at": when + timedelta(seconds=1),
        "limitations": ("synthetic",),
        "summary": "Synthetic trade",
        "source_label": "fixture",
        "price": "99.9",
        "price_role": "trade",
    }
    if case == "wrong_symbol":
        fields["symbol"] = "BETA"
    elif case == "wrong_role":
        fields["price_role"] = "close"
    elif case == "same_session":
        fields["observed_at"] = datetime(2026, 1, 5, 17, tzinfo=UTC)
        fields["available_at"] = datetime(2026, 1, 5, 17, 1, tzinfo=UTC)
    else:
        fields["available_at"] = datetime(2026, 1, 6, 21, 1, tzinfo=UTC)
    packet = _packet()
    packet = packet.model_copy(
        update={"evidence": packet.evidence + (EvidenceItem.model_validate(fields),)}
    )
    mandate = _mandate().model_copy(
        update={
            "min_cash_after": "2000",
            "fill_price_source": "post_decision_execution",
        }
    )
    path = tmp_path / "study.sqlite"
    manager, _ = PortfolioManager.open(path, packet, mandate)
    assert _mapping(manager.propose(_proposal()))["status"] == "accepted"
    with pytest.raises(ValueError, match="observation"):
        quote_recorded_trade(
            path, BUY_ID, "candidate", datetime(2026, 1, 6, 22, tzinfo=UTC), 10
        )


def test_recorded_trade_quote_reports_cutoff_state_after_intervening_fill(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    from test_manager_cycle import BUY_AT, BUY_ID

    from drift.information.study_costs import quote_recorded_trade
    from drift.manager.models import EvidenceItem
    from drift.memory.recorder import deterministic_memory_uuid7

    observed = datetime(2026, 1, 6, 15, tzinfo=UTC)
    later = observed + timedelta(minutes=15)

    def trade(identity: str, when: datetime, price: str) -> EvidenceItem:
        return EvidenceItem(
            evidence_id=identity,
            kind="observation",
            symbol="ACME",
            observed_at=when,
            available_at=when + timedelta(seconds=1),
            limitations=("synthetic",),
            summary="Synthetic trade",
            source_label="fixture",
            price=price,
            price_role="trade",
        )

    packet = _packet()
    packet = packet.model_copy(
        update={
            "evidence": packet.evidence
            + (
                trade("target-trade", observed, "99.9"),
                trade("other-trade", later, "100"),
            )
        }
    )
    mandate = _mandate().model_copy(
        update={
            "min_cash_after": "2000",
            "fill_price_source": "post_decision_execution",
        }
    )
    path = tmp_path / "study.sqlite"
    manager, _ = PortfolioManager.open(path, packet, mandate)
    assert _mapping(manager.propose(_proposal(quantity=15)))["status"] == "accepted"
    other_id = deterministic_memory_uuid7("intervening-proposal")
    assert (
        _mapping(
            manager.propose(
                _proposal(proposal_id=other_id, as_of=BUY_AT + timedelta(minutes=1))
            )
        )["status"]
        == "accepted"
    )
    early = quote_recorded_trade(
        path, BUY_ID, "target-trade", observed + timedelta(seconds=1), 10
    )
    assert early["passes_quoted_limits"] is True
    filled_at = later + timedelta(seconds=1)
    assert (
        _mapping(
            manager.execute_pending(
                filled_at,
                execution_after={str(other_id): observed + timedelta(minutes=10)},
            )
        )["status"]
        == "filled"
    )
    after = quote_recorded_trade(path, BUY_ID, "target-trade", filled_at, 10)
    assert after["passes_quoted_limits"] is False
    assert after["book_state_as_of"] == filled_at.isoformat()
    basis = after["book_state_basis"]
    assert isinstance(basis, str) and "cutoff" in basis

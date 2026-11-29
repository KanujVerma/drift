"""Experimental post-close decisions do not extend market sessions."""

from datetime import UTC, datetime, timedelta

import pytest
from test_manager_cycle import _mandate, _packet, _proposal

from drift.manager.service import PortfolioManager


def _study_mandate():
    from drift.manager.models import INFORMATION_POST_CLOSE

    base = _mandate()
    return base.model_copy(
        update={
            "fill_price_source": "post_decision_execution",
            "min_cash_after": "2000",
            "acknowledgements": base.acknowledgements + (INFORMATION_POST_CLOSE,),
        }
    )


def test_study_postclose_decision_waits_for_next_session(tmp_path):
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, _ = PortfolioManager.open(
        tmp_path / "study.sqlite", _packet(), _study_mandate()
    )
    result = manager.propose(_proposal(as_of=cutoff))
    assert result["status"] == "accepted"
    assert result["fill"] is None
    assert any("pending_execution" in reason for reason in result["reasons"])
    assert manager.execute_pending(cutoff)["status"] == "rejected"


def test_postclose_decision_is_opt_in_and_exact_cutoff(tmp_path):
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    original, _ = PortfolioManager.open(
        tmp_path / "original.sqlite", _packet(), _mandate()
    )
    assert original.propose(_proposal(as_of=cutoff))["status"] == "rejected"
    study, _ = PortfolioManager.open(
        tmp_path / "study.sqlite", _packet(), _study_mandate()
    )
    assert (
        study.propose(_proposal(as_of=cutoff + timedelta(minutes=1)))["status"]
        == "rejected"
    )


def test_study_rejects_intraday_and_second_distinct_cutoff_decision(tmp_path):
    from test_manager_cycle import BUY_AT

    from drift.memory.recorder import deterministic_memory_uuid7

    study, _ = PortfolioManager.open(
        tmp_path / "study.sqlite", _packet(), _study_mandate()
    )
    intraday = study.propose(_proposal(as_of=BUY_AT))
    assert intraday["status"] == "rejected"
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    first = study.propose(
        _proposal(proposal_id=deterministic_memory_uuid7("first-study"), as_of=cutoff)
    )
    assert first["status"] == "accepted"
    second = study.propose(
        _proposal(proposal_id=deterministic_memory_uuid7("second-study"), as_of=cutoff)
    )
    assert second["status"] == "rejected"
    assert any("one study decision" in reason for reason in second["reasons"])
    live = study.propose(
        _proposal(
            proposal_id=deterministic_memory_uuid7("live-study"),
            as_of=cutoff,
            execution="live",
        )
    )
    assert live["status"] == "escalated" and live["fill"] is None


@pytest.mark.parametrize(
    "cutoff",
    [
        datetime(2026, 1, 5, 21, 59, tzinfo=UTC),
        datetime(2026, 1, 5, 22, 0, 1, tzinfo=UTC),
        datetime(2026, 1, 4, 22, tzinfo=UTC),
        datetime(2026, 1, 6, 22, tzinfo=UTC),
    ],
)
def test_study_rejects_non_cutoff_non_session_and_missing_next_session(
    tmp_path, cutoff
):
    study, _ = PortfolioManager.open(
        tmp_path / "study.sqlite", _packet(), _study_mandate()
    )
    assert study.propose(_proposal(as_of=cutoff))["status"] == "rejected"


def test_pilot_mandate_cannot_enable_study_postclose(tmp_path):
    from drift.manager.models import PROSPECTIVE_READINESS

    mandate = _study_mandate()
    mandate = mandate.model_copy(
        update={"acknowledgements": mandate.acknowledgements + (PROSPECTIVE_READINESS,)}
    )
    path = tmp_path / "study.sqlite"
    with pytest.raises(ValueError, match="pilot"):
        PortfolioManager.open(path, _packet(), mandate)
    assert not path.exists()


def test_study_marker_cannot_open_a_pilot_shaped_path(tmp_path):
    directory = tmp_path / "observation"
    directory.mkdir()
    path = directory / "sol.sqlite"
    with pytest.raises(ValueError, match="prospective|pilot"):
        PortfolioManager.open(path, _packet(), _study_mandate())
    assert not path.exists()


@pytest.mark.parametrize("name", ["sol.sqlite", "terra.sqlite"])
def test_study_marker_refuses_standalone_readiness_path_before_writes(tmp_path, name):
    directory = tmp_path / "readiness"
    directory.mkdir()
    path = directory / name
    with pytest.raises(ValueError, match="pilot"):
        PortfolioManager.open(path, _packet(), _study_mandate())
    assert not path.exists()
    assert not (tmp_path / ".pilot.lock").exists()


@pytest.mark.parametrize("name", ["sol.sqlite", "terra.sqlite"])
def test_recovered_study_in_standalone_readiness_refuses_before_lock(tmp_path, name):
    import shutil

    from drift.ledger.sqlite import SQLiteLedger

    outside = tmp_path / "study.sqlite"
    PortfolioManager.open(outside, _packet(), _study_mandate())
    directory = tmp_path / "readiness"
    directory.mkdir()
    copied = directory / name
    shutil.copy2(outside, copied)
    before = SQLiteLedger.open_existing(copied).verified_events()[-1].event_hash
    manager = PortfolioManager.recover(copied)
    with pytest.raises(ValueError, match="pilot"):
        manager.propose(_proposal(as_of=datetime(2026, 1, 5, 22, tzinfo=UTC)))
    assert not (tmp_path / ".pilot.lock").exists()
    assert SQLiteLedger.open_existing(copied).verified_events()[-1].event_hash == before


def test_study_marker_with_pilot_mandate_fails_before_pilot_lock_creation(tmp_path):
    from drift.manager.models import PROSPECTIVE_READINESS

    directory = tmp_path / "observation"
    directory.mkdir()
    path = directory / "sol.sqlite"
    mandate = _study_mandate()
    mandate = mandate.model_copy(
        update={"acknowledgements": mandate.acknowledgements + (PROSPECTIVE_READINESS,)}
    )
    with pytest.raises(ValueError, match="pilot"):
        PortfolioManager.open(path, _packet(), mandate)
    assert not path.exists()
    assert not (tmp_path / ".pilot.lock").exists()


def test_recovered_study_book_in_pilot_path_fails_before_lock_or_mutation(tmp_path):
    import shutil

    from drift.ledger.sqlite import SQLiteLedger

    outside = tmp_path / "study.sqlite"
    PortfolioManager.open(outside, _packet(), _study_mandate())
    directory = tmp_path / "observation"
    directory.mkdir()
    copied = directory / "sol.sqlite"
    shutil.copy2(outside, copied)
    before = SQLiteLedger.open_existing(copied).verified_events()[-1].event_hash
    manager = PortfolioManager.recover(copied)
    with pytest.raises(ValueError, match="prospective|pilot|read-only"):
        manager.propose(_proposal(as_of=datetime(2026, 1, 5, 22, tzinfo=UTC)))
    assert not (tmp_path / ".pilot.lock").exists()
    assert SQLiteLedger.open_existing(copied).verified_events()[-1].event_hash == before


def test_study_marker_cannot_enable_immediate_fill(tmp_path):
    mandate = _study_mandate().model_copy(
        update={"fill_price_source": "cited_observation_price"}
    )
    path = tmp_path / "study.sqlite"
    with pytest.raises(ValueError, match="immediate"):
        PortfolioManager.open(path, _packet(), mandate)
    assert not path.exists()


def test_postclose_research_decision_can_be_quoted_against_next_session(tmp_path):
    from test_information_decision import _feed
    from test_manager_cycle import BUY_ID

    from drift.information.decision import prepare_review, submit_reviewed_proposal
    from drift.information.study_costs import quote_recorded_trade
    from drift.information.workflow import Store
    from drift.manager.models import EvidenceItem

    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    observed = datetime(2026, 1, 6, 15, tzinfo=UTC)
    trade = EvidenceItem(
        evidence_id="synthetic-next-trade",
        kind="observation",
        symbol="ACME",
        observed_at=observed,
        available_at=observed + timedelta(seconds=1),
        limitations=("synthetic, not authenticated",),
        summary="Synthetic next trade",
        source_label="fixture",
        price="99.9",
        price_role="trade",
    )
    packet = _packet()
    packet = packet.model_copy(update={"evidence": packet.evidence + (trade,)})
    path = tmp_path / "study.sqlite"
    PortfolioManager.open(path, packet, _study_mandate())
    received = datetime(2026, 1, 5, 21, 30, tzinfo=UTC)
    body, event = _feed("postclose", "Synthetic announcement", received)
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, received, (event,))
        prepared = prepare_review(store, path, BUY_ID, cutoff, "daily", symbol="ACME")
    item = prepared["context"]["research_information"]["evidence"][0]
    proposal = _proposal(
        as_of=cutoff, evidence_ids=(item["manager_evidence_id"], "ev-close")
    )
    result = submit_reviewed_proposal(path, proposal)
    assert result["status"] == "accepted" and result["fill"] is None
    quote = quote_recorded_trade(
        path, BUY_ID, trade.evidence_id, observed + timedelta(seconds=1), 10
    )
    assert quote["quoted_price"] == "99.9"
    from drift.ledger.sqlite import SQLiteLedger

    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    outcome = PortfolioManager.recover(path).execute_pending(
        observed + timedelta(seconds=1)
    )
    assert outcome["status"] == "rejected"
    assert any("study cost" in reason for reason in outcome["reasons"])
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before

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


def _study_with_synthetic_holding(
    tmp_path, close_observed, close_available, *, session_close=None, max_age_hours=72
):
    """Seed a synthetic fill directly: the study execution path is still disabled."""
    from test_manager_cycle import ACME, BUY_AT

    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import (
        FILL,
        append_manager_event,
        apply_fill_json,
        replay,
        take_snapshot,
    )
    from drift.manager.models import EvidenceItem

    packet = _packet()
    close = EvidenceItem(
        evidence_id="synthetic-session-close",
        kind="observation",
        symbol="ACME",
        observed_at=close_observed,
        available_at=close_available,
        limitations=("Synthetic fixture; source origin is not authenticated.",),
        summary="Synthetic closing price",
        source_label="fixture",
        price="110",
        price_role="close",
    )
    if session_close is not None:
        first_session = packet.sessions[0].model_copy(
            update={"closed_at": session_close}
        )
        packet = packet.model_copy(
            update={"sessions": (first_session, *packet.sessions[1:])}
        )
    packet = packet.model_copy(update={"evidence": (close,)})
    path = tmp_path / "study.sqlite"
    mandate = _study_mandate().model_copy(
        update={"max_evidence_age_hours": max_age_hours}
    )
    manager, _ = PortfolioManager.open(path, packet, mandate)
    ledger = SQLiteLedger(path, create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, kernel = replay(events)
    fill = {
        "fill_price": "100",
        "quantity": 10,
        "security_id": str(ACME),
        "side": "buy",
        "transaction_costs": "1",
    }
    apply_fill_json(kernel, fill)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=FILL,
        dedup_key="synthetic-test-fill",
        timestamp=BUY_AT,
        payload={
            "status": "filled",
            "advances": [],
            "fill": fill,
            "mark": None,
            "snapshot": take_snapshot(kernel, packet),
        },
        expected_previous_hash=events[-1].event_hash,
    )
    return manager, ledger


def test_study_marks_close_received_after_market_close_before_review_cutoff(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, _ = _study_with_synthetic_holding(
        tmp_path, close, close + timedelta(minutes=5)
    )
    result = manager.mark(cutoff - timedelta(seconds=1))
    assert result["status"] == "marked"
    context = manager.context(cutoff)
    assert context["book"]["valuation"] == "marked"
    assert context["book"]["net_asset_value"] == "10099"
    assert any("corporate action" in item for item in context["limitations"])
    assert manager.report(cutoff)["net_asset_value"] is None


def test_study_refuses_a_close_observed_before_the_actual_close(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, ledger = _study_with_synthetic_holding(
        tmp_path, close - timedelta(minutes=1), close
    )
    before = ledger.verified_events()[-1].event_hash
    result = manager.mark(cutoff - timedelta(seconds=1))
    assert result["status"] == "rejected"
    assert any("no close observation" in reason for reason in result["reasons"])
    assert ledger.verified_events()[-1].event_hash == before


def test_study_does_not_use_close_available_after_cutoff(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, ledger = _study_with_synthetic_holding(
        tmp_path, close, cutoff + timedelta(seconds=1)
    )
    before = ledger.verified_events()[-1].event_hash
    result = manager.mark(cutoff - timedelta(seconds=1))
    assert result["status"] == "rejected"
    assert any("no close observation" in reason for reason in result["reasons"])
    assert ledger.verified_events()[-1].event_hash == before
    assert manager.context(cutoff)["book"]["net_asset_value"] is None


def test_study_mark_waits_for_evidence_even_when_it_arrives_before_cutoff(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    available = close + timedelta(minutes=45)
    manager, ledger = _study_with_synthetic_holding(tmp_path, close, available)
    before = ledger.verified_events()[-1].event_hash
    early = manager.mark(close + timedelta(minutes=30))
    assert early["status"] == "rejected"
    assert any("no close observation" in reason for reason in early["reasons"])
    assert ledger.verified_events()[-1].event_hash == before
    assert manager.mark(available)["status"] == "marked"


def test_study_mark_does_not_extend_review_time_or_reuse_the_mark(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, ledger = _study_with_synthetic_holding(
        tmp_path, close, close + timedelta(minutes=5)
    )
    before = ledger.verified_events()[-1].event_hash
    assert manager.mark(close)["status"] == "rejected"
    assert ledger.verified_events()[-1].event_hash == before
    assert manager.mark(cutoff - timedelta(seconds=1))["status"] == "marked"
    assert (
        manager.context(cutoff + timedelta(seconds=1))["book"]["net_asset_value"]
        is None
    )


def test_postclose_review_retains_provisional_mark_in_decision_context(tmp_path):
    from test_information_decision import _feed
    from test_manager_cycle import BUY_ID

    from drift.information.decision import prepare_review
    from drift.information.workflow import Store

    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, _ = _study_with_synthetic_holding(
        tmp_path, close, close + timedelta(minutes=5)
    )
    assert manager.mark(cutoff - timedelta(seconds=1))["status"] == "marked"
    body, event = _feed("postclose-mark", "Synthetic release", close)
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, close, (event,))
        prepared = prepare_review(
            store, tmp_path / "study.sqlite", BUY_ID, cutoff, "daily", symbol="ACME"
        )
    context = prepared["context"]
    assert context["book"]["net_asset_value"] == "10099"
    assert any("corporate action" in item for item in context["limitations"])


def test_cutoff_mark_refusal_preserves_new_research_review(tmp_path):
    from test_information_decision import _feed
    from test_manager_cycle import BUY_ID

    from drift.information.decision import prepare_review
    from drift.information.workflow import Store

    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, ledger = _study_with_synthetic_holding(
        tmp_path, close, close + timedelta(minutes=5)
    )
    before = ledger.verified_events()[-1].event_hash
    assert manager.mark(cutoff)["status"] == "rejected"
    assert ledger.verified_events()[-1].event_hash == before
    body, event = _feed("cutoff-mark-refusal", "Synthetic release", close)
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, close, (event,))
        prepared = prepare_review(
            store, tmp_path / "study.sqlite", BUY_ID, cutoff, "daily", symbol="ACME"
        )
    assert prepared["context"]["research_information"]["evidence"]
    assert prepared["context"]["book"]["net_asset_value"] is None


def test_early_close_mark_is_unavailable_when_stale_at_review(tmp_path):
    from test_information_decision import _feed
    from test_manager_cycle import BUY_ID

    from drift.information.decision import prepare_review
    from drift.information.workflow import Store

    close = datetime(2026, 1, 5, 18, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, _ = _study_with_synthetic_holding(
        tmp_path, close, close, session_close=close, max_age_hours=1
    )
    assert manager.mark(close + timedelta(minutes=1))["status"] == "marked"
    book = manager.context(cutoff)["book"]
    assert book["valuation"] == "unavailable"
    assert book["net_asset_value"] is None
    assert "fresh" in book["valuation_reason"]
    body, event = _feed("early-close", "Synthetic release", close)
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, close, (event,))
        prepared = prepare_review(
            store, tmp_path / "study.sqlite", BUY_ID, cutoff, "daily", symbol="ACME"
        )
    assert prepared["context"]["book"]["net_asset_value"] is None


def test_close_mark_is_fresh_at_exact_evidence_age_limit(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, _ = _study_with_synthetic_holding(tmp_path, close, close, max_age_hours=1)
    assert manager.mark(cutoff - timedelta(seconds=1))["status"] == "marked"
    assert manager.context(cutoff)["book"]["net_asset_value"] == "10099"


def _seed_synthetic_mark(ledger, when, *, corrupt_hash=False):
    """Build a synthetic legacy or malformed mark without using the mark API."""
    from test_manager_cycle import ACME

    from drift.manager.book import (
        MARK,
        append_manager_event,
        apply_mark_json,
        evidence_hash,
        packet_through,
        replay,
        take_snapshot,
    )

    events = ledger.verified_events()
    _, _, _, _, book_id, kernel = replay(events)
    packet = packet_through(events)
    close = packet.evidence[0]
    rows = [
        {
            "close_price": close.price,
            "evidence_hash": "0" * 64 if corrupt_hash else evidence_hash(close),
            "evidence_id": close.evidence_id,
            "security_id": str(ACME),
        }
    ]
    apply_mark_json(kernel, rows)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=MARK,
        dedup_key="synthetic-test-mark",
        timestamp=when,
        payload={
            "advances": [],
            "fill": None,
            "mark": rows,
            "snapshot": take_snapshot(kernel, packet),
        },
        expected_previous_hash=events[-1].event_hash,
    )


def test_historical_cutoff_mark_is_not_accepted_or_silently_rewritten(tmp_path):
    from test_information_decision import _feed
    from test_manager_cycle import BUY_ID

    from drift.information.decision import prepare_review
    from drift.information.workflow import Store

    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, ledger = _study_with_synthetic_holding(tmp_path, close, close)
    _seed_synthetic_mark(ledger, cutoff)
    before = ledger.verified_events()[-1].event_hash
    assert manager.context(cutoff)["book"]["net_asset_value"] is None
    body, event = _feed("old-cutoff-mark", "Synthetic release", close)
    with Store(tmp_path / "research.sqlite") as store:
        store.record("fed", body, close, (event,))
        with pytest.raises(ValueError, match="research evidence ingestion failed"):
            prepare_review(
                store, tmp_path / "study.sqlite", BUY_ID, cutoff, "daily", symbol="ACME"
            )
    assert ledger.verified_events()[-1].event_hash == before


def test_study_review_refuses_mark_with_mismatched_evidence_hash(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, ledger = _study_with_synthetic_holding(tmp_path, close, close)
    _seed_synthetic_mark(ledger, cutoff - timedelta(minutes=1), corrupt_hash=True)
    assert manager.context(cutoff)["book"]["net_asset_value"] is None


def test_study_review_refuses_mark_made_before_evidence_was_available(tmp_path):
    close = datetime(2026, 1, 5, 21, tzinfo=UTC)
    cutoff = datetime(2026, 1, 5, 22, tzinfo=UTC)
    manager, ledger = _study_with_synthetic_holding(
        tmp_path, close, close + timedelta(minutes=45)
    )
    _seed_synthetic_mark(ledger, close + timedelta(minutes=30))
    assert manager.context(cutoff)["book"]["net_asset_value"] is None

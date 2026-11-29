"""Synthetic, isolated fee-accounting examples; no source or execution proof."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from test_information_postclose import _study_mandate
from test_information_request_budget import CUTOFF
from test_manager_cycle import BUY_ID, OPEN, _packet, _proposal

from drift.information.decision import prepare_review
from drift.information.study_model import (
    reserve_request,
    submit_reserved_scripted_proposal,
)
from drift.information.workflow import Store
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.models import EvidenceItem
from drift.manager.service import PortfolioManager
from drift.prospective.trade_identity import canonical_trade_id

OBSERVED = datetime(2026, 1, 6, 15, tzinfo=UTC)
RECEIVED = OBSERVED + timedelta(seconds=1)
RECORDED = RECEIVED + timedelta(seconds=1)
STAMP = "2026-01-06T15:00:00Z"


def _setup(
    tmp_path,
    bps=10,
    quantity=10,
    *,
    forged_config=False,
    direct_inference=None,
    next_close=False,
    extra_evidence=(),
):
    from drift.information.study_execution import configure_exploratory_costs

    identity = canonical_trade_id("iex", "ACME", STAMP, "V", 42)
    trade = EvidenceItem(
        evidence_id=identity,
        kind="observation",
        symbol="ACME",
        observed_at=OBSERVED,
        available_at=RECEIVED,
        limitations=("Synthetic, not authenticated.",),
        summary="Synthetic trade",
        source_label="alpaca-trades-v2-iex",
        price="99.9",
        price_role="trade",
    )
    packet = _packet().model_copy(
        update={"evidence": _packet().evidence + (trade,) + extra_evidence}
    )
    if next_close:
        from datetime import date

        from test_manager_cycle import _session

        closing = datetime(2026, 1, 6, 21, tzinfo=UTC)
        close_item = EvidenceItem(
            evidence_id="synthetic-next-close",
            kind="observation",
            symbol="ACME",
            observed_at=closing,
            available_at=closing + timedelta(minutes=1),
            limitations=("Synthetic, origin not authenticated.",),
            summary="Synthetic close",
            source_label="fixture",
            price="110",
            price_role="close",
        )
        packet = packet.model_copy(
            update={
                "sessions": packet.sessions + (_session(date(2026, 1, 7)),),
                "evidence": packet.evidence + (close_item,),
            }
        )
    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, packet, _study_mandate())
    if forged_config:
        from drift.manager.book import (
            INFORMATION_COST_CONFIG,
            append_manager_event,
            replay,
        )

        ledger = SQLiteLedger(path, create_schema=False)
        events = ledger.verified_events()
        _, _, _, _, book_id, _ = replay(events)
        append_manager_event(
            ledger,
            book_id=book_id,
            event_type=INFORMATION_COST_CONFIG,
            dedup_key="information-cost-config",
            timestamp=OPEN - timedelta(seconds=1),
            payload={
                "basis_points": bps,
                "feed": "iex",
                "flat_fee": "1",
                "mode": "exploratory_unverified",
                "limitations": ["Synthetic malformed profile."],
            },
            expected_previous_hash=events[-1].event_hash,
        )
    else:
        configure_exploratory_costs(
            path,
            basis_points=bps,
            feed="iex",
            configured_at=OPEN + timedelta(seconds=1),
        )
    with Store(tmp_path / "research.sqlite") as store:
        prepare_review(store, path, BUY_ID, CUTOFF, "daily", symbol="ACME")
    if direct_inference is None:
        reserve_request(path, CUTOFF + timedelta(seconds=1))
        submit_reserved_scripted_proposal(
            path,
            _proposal(as_of=CUTOFF, quantity=quantity),
            recorded_at=CUTOFF + timedelta(seconds=2),
        )
    else:
        model_identity = (
            "gpt-6.2-sol" if direct_inference == "native_supervised" else None
        )
        result = PortfolioManager.recover(path).propose(
            _proposal(
                as_of=CUTOFF,
                quantity=quantity,
                inference=direct_inference,
                model_identity=model_identity,
            )
        )
        assert result["status"] == "accepted"
    body = json.dumps(
        {
            "trades": {
                "ACME": [
                    {"t": STAMP, "p": 99.9, "s": 10, "i": 42, "x": "V", "c": ["@"]}
                ]
            },
            "next_page_token": None,
        }
    ).encode()
    return path, identity, body


@pytest.mark.parametrize(
    "bps,fee,cash",
    [(0, "1", "9000"), (10, "1.999", "8999.001"), (25, "3.4975", "8997.5025")],
)
def test_provisional_fill_replays_fixed_cost_scenario(tmp_path, bps, fee, cash):
    from drift.information.study_execution import record_exploratory_fill
    from drift.manager.book import replay, thaw

    path, identity, body = _setup(tmp_path, bps=bps)
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1]
    result = record_exploratory_fill(
        path, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    assert result["status"] == "filled_provisional"
    assert result["total_fee"] == fee
    assert any("not authenticated" in item for item in result["limitations"])
    events = ledger.verified_events()
    assert events[-1].event_type == "manager.fill" and events[-1].timestamp == RECORDED
    assert ledger.events_after(before.event_id) == (events[-1],)
    assert Decimal(thaw(events[-1].payload)["fill"]["transaction_costs"]) == Decimal(
        fee
    )
    _, _, _, _, _, kernel = replay(events)
    assert kernel.state.cash_balance == Decimal(cash)
    assert kernel.state.cumulative_transaction_costs == Decimal(fee)
    assert len(kernel.state.holdings) == 1 and kernel.state.holdings[0].quantity == 10
    with pytest.raises(ValueError):
        record_exploratory_fill(
            path,
            BUY_ID,
            identity,
            body=body,
            received_at=RECEIVED,
            recorded_at=RECORDED + timedelta(seconds=1),
        )
    assert ledger.verified_events()[-1].event_hash == events[-1].event_hash


def test_provisional_fill_refuses_unmatched_body_without_ledger_change(tmp_path):
    from drift.information.study_execution import record_exploratory_fill

    path, identity, body = _setup(tmp_path)
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError):
        record_exploratory_fill(
            path,
            BUY_ID,
            identity,
            body=body.replace(b"99.9", b"100.0"),
            received_at=RECEIVED,
            recorded_at=RECORDED,
        )
    assert ledger.verified_events()[-1].event_hash == before


def test_provisional_fill_refuses_risk_limit_without_ledger_change(tmp_path):
    from drift.information.study_execution import record_exploratory_fill

    path, identity, body = _setup(tmp_path, quantity=25)
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    outcome = record_exploratory_fill(
        path, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    assert outcome["status"] == "rejected"
    assert ledger.verified_events()[-1].event_hash == before


def test_cost_scenario_is_fixed_before_any_review(tmp_path):
    from drift.information.study_execution import configure_exploratory_costs

    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, _packet(), _study_mandate())
    configure_exploratory_costs(
        path, basis_points=10, feed="iex", configured_at=OPEN + timedelta(seconds=1)
    )
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError):
        configure_exploratory_costs(
            path, basis_points=25, feed="iex", configured_at=OPEN + timedelta(seconds=2)
        )
    assert ledger.verified_events()[-1].event_hash == before


def test_provisional_fill_refuses_configuration_before_opening_event(tmp_path):
    from drift.information.study_execution import record_exploratory_fill

    path, identity, body = _setup(tmp_path, forged_config=True)
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="configuration"):
        record_exploratory_fill(
            path,
            BUY_ID,
            identity,
            body=body,
            received_at=RECEIVED,
            recorded_at=RECORDED,
        )
    assert ledger.verified_events()[-1].event_hash == before


def test_later_invalidation_makes_provisional_fill_valuation_unavailable(tmp_path):
    from drift.information.study_execution import record_exploratory_fill
    from drift.manager.models import IngestBatch

    path, identity, body = _setup(tmp_path)
    record_exploratory_fill(
        path, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    notice_at = RECORDED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{identity}:incorrect",
        kind="news",
        symbol="ACME",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic invalidation",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, not authenticated.",),
    )
    manager = PortfolioManager.recover(path)
    assert manager.ingest(IngestBatch(evidence=(notice,)))["status"] == "ingested"
    context = manager.context(notice_at)
    report = manager.report(notice_at)
    assert context["book"]["net_asset_value"] is None
    assert "invalidated" in context["book"]["valuation_reason"]
    assert context["book"]["realized_gross_pnl"] is None
    assert context["book"]["realized_net_pnl"] is None
    assert context["decisions"][0]["status"] == "invalidated"
    assert context["decisions"][0]["fill"] is None
    assert (
        report["net_asset_value"] is None
        and "invalidated" in report["valuation_reason"]
    )
    assert any("provisional" in item.lower() for item in context["limitations"])
    assert any("provisional" in item.lower() for item in report["limitations"])


def test_ambiguous_notice_hides_provisional_book_state_and_blocks_new_decisions(
    tmp_path,
):
    from drift.information.study_execution import record_exploratory_fill
    from drift.manager.models import IngestBatch
    from drift.memory.recorder import deterministic_memory_uuid7

    path, identity, body = _setup(tmp_path)
    record_exploratory_fill(
        path, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    notice_at = RECORDED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id="unparseable-provider-notice",
        kind="news",
        symbol="BETA",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic ambiguous notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, not authenticated.",),
    )
    manager = PortfolioManager.recover(path)
    assert manager.ingest(IngestBatch(evidence=(notice,)))["status"] == "ingested"
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    context = manager.context(notice_at)
    report = manager.report(notice_at)
    assert context["book"]["cash"] is None and context["book"]["holdings"] is None
    assert context["book"]["realized_gross_pnl"] is None
    assert context["book"]["realized_net_pnl"] is None
    assert report["cash"] is None and report["positions"] is None
    assert context["decisions"][0]["settlement_status"] == "unavailable"
    assert context["decisions"][0]["fill"] is None
    next_cutoff = datetime(2026, 1, 6, 22, tzinfo=UTC)
    result = manager.propose(
        _proposal(
            as_of=next_cutoff, proposal_id=deterministic_memory_uuid7("after-ambiguous")
        )
    )
    assert result["status"] == "rejected" and result["snapshot"] is None
    assert ledger.verified_events()[-1].event_hash == before


def test_two_synthetic_books_use_same_inputs_but_keep_independent_ledgers(tmp_path):
    from drift.information.study_execution import record_exploratory_fill
    from drift.manager.book import replay

    left_dir, right_dir = tmp_path / "left", tmp_path / "right"
    left_dir.mkdir()
    right_dir.mkdir()
    left, left_id, left_body = _setup(left_dir)
    right, right_id, right_body = _setup(right_dir)
    assert left_id == right_id and left_body == right_body
    right_ledger = SQLiteLedger.open_existing(right)
    before_right = right_ledger.verified_events()[-1].event_hash
    left_result = record_exploratory_fill(
        left,
        BUY_ID,
        left_id,
        body=left_body,
        received_at=RECEIVED,
        recorded_at=RECORDED,
    )
    assert right_ledger.verified_events()[-1].event_hash == before_right
    right_result = record_exploratory_fill(
        right,
        BUY_ID,
        right_id,
        body=right_body,
        received_at=RECEIVED,
        recorded_at=RECORDED,
    )
    assert left_result["total_fee"] == right_result["total_fee"] == "1.999"
    left_state = replay(SQLiteLedger.open_existing(left).verified_events())[-1].state
    right_state = replay(right_ledger.verified_events())[-1].state
    assert left_state.cash_balance == right_state.cash_balance == Decimal("8999.001")
    assert left_state.holdings == right_state.holdings


def test_cost_configuration_cannot_be_added_after_review(tmp_path):
    from drift.information.study_execution import configure_exploratory_costs

    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, _packet(), _study_mandate())
    with Store(tmp_path / "research.sqlite") as store:
        prepare_review(store, path, BUY_ID, CUTOFF, "daily", symbol="ACME")
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="before"):
        configure_exploratory_costs(
            path, basis_points=10, feed="iex", configured_at=OPEN + timedelta(seconds=1)
        )
    assert ledger.verified_events()[-1].event_hash == before


@pytest.mark.parametrize(
    "buy_quantity,sell_quantity,nonterminating,cent_basis",
    [(10, 5, False, False), (3, 1, True, False), (3, 1, False, True)],
)
def test_provisional_buy_then_partial_sale_accounts_for_both_fees(
    tmp_path, buy_quantity, sell_quantity, nonterminating, cent_basis
):
    from datetime import date

    from test_manager_cycle import _session

    from drift.information.study_execution import (
        configure_exploratory_costs,
        record_exploratory_fill,
    )
    from drift.manager.book import replay
    from drift.memory.recorder import deterministic_memory_uuid7

    second_observed = datetime(2026, 1, 7, 15, tzinfo=UTC)
    second_received = second_observed + timedelta(seconds=1)
    second_stamp = "2026-01-07T15:00:00Z"
    buy_id = canonical_trade_id("iex", "ACME", STAMP, "V", 42)
    sell_id = canonical_trade_id("iex", "ACME", second_stamp, "V", 43)
    buy_trade = EvidenceItem(
        evidence_id=buy_id,
        kind="observation",
        symbol="ACME",
        observed_at=OBSERVED,
        available_at=RECEIVED,
        limitations=("Synthetic.",),
        summary="Synthetic buy trade",
        source_label="alpaca-trades-v2-iex",
        price="99.9",
        price_role="trade",
    )
    sell_trade = EvidenceItem(
        evidence_id=sell_id,
        kind="observation",
        symbol="ACME",
        observed_at=second_observed,
        available_at=second_received,
        limitations=("Synthetic.",),
        summary="Synthetic sell trade",
        source_label="alpaca-trades-v2-iex",
        price="110",
        price_role="trade",
    )
    packet = _packet().model_copy(
        update={
            "sessions": _packet().sessions + (_session(date(2026, 1, 7)),),
            "evidence": _packet().evidence + (buy_trade, sell_trade),
        }
    )
    if cent_basis:
        from drift.manager.models import CENT_BASIS_ALLOCATION

        packet = packet.model_copy(
            update={"limitations": packet.limitations + (CENT_BASIS_ALLOCATION,)}
        )
    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, packet, _study_mandate())
    configure_exploratory_costs(
        path, basis_points=10, feed="iex", configured_at=OPEN + timedelta(seconds=1)
    )
    with Store(tmp_path / "research.sqlite") as store:
        prepare_review(store, path, BUY_ID, CUTOFF, "daily", symbol="ACME")
    reserve_request(path, CUTOFF + timedelta(seconds=1))
    submit_reserved_scripted_proposal(
        path,
        _proposal(as_of=CUTOFF, quantity=buy_quantity),
        recorded_at=CUTOFF + timedelta(seconds=2),
    )
    buy_body = json.dumps(
        {
            "trades": {
                "ACME": [
                    {"t": STAMP, "p": 99.9, "s": 10, "i": 42, "x": "V", "c": ["@"]}
                ]
            },
            "next_page_token": None,
        }
    ).encode()
    record_exploratory_fill(
        path, BUY_ID, buy_id, body=buy_body, received_at=RECEIVED, recorded_at=RECORDED
    )
    sell_cutoff = datetime(2026, 1, 6, 22, tzinfo=UTC)
    sell_proposal_id = deterministic_memory_uuid7("synthetic-partial-sale")
    with Store(tmp_path / "research.sqlite") as store:
        prepare_review(
            store, path, sell_proposal_id, sell_cutoff, "daily", symbol="ACME"
        )
    reserve_request(path, sell_cutoff + timedelta(seconds=1))
    sell = _proposal(
        as_of=sell_cutoff,
        proposal_id=sell_proposal_id,
        action="sell",
        quantity=sell_quantity,
        evidence_ids=("ev-fund", "ev-tue-close"),
    )
    assert (
        submit_reserved_scripted_proposal(
            path, sell, recorded_at=sell_cutoff + timedelta(seconds=2)
        )["decision"]["status"]
        == "accepted"
    )
    sell_body = json.dumps(
        {
            "trades": {
                "ACME": [
                    {
                        "t": second_stamp,
                        "p": 110,
                        "s": 10,
                        "i": 43,
                        "x": "V",
                        "c": ["@"],
                    }
                ]
            },
            "next_page_token": None,
        }
    ).encode()
    if nonterminating:
        ledger = SQLiteLedger.open_existing(path)
        before = ledger.verified_events()[-1].event_hash
        with pytest.raises(ValueError, match="exact"):
            record_exploratory_fill(
                path,
                sell_proposal_id,
                sell_id,
                body=sell_body,
                received_at=second_received,
                recorded_at=second_received + timedelta(seconds=1),
            )
        assert ledger.verified_events()[-1].event_hash == before
        return
    outcome = record_exploratory_fill(
        path,
        sell_proposal_id,
        sell_id,
        body=sell_body,
        received_at=second_received,
        recorded_at=second_received + timedelta(seconds=1),
    )
    kernel = replay(SQLiteLedger.open_existing(path).verified_events())[-1]
    if cent_basis:
        assert outcome["total_fee"] == "1.11"
        assert kernel.state.cash_balance == Decimal("9807.8903")
        assert kernel.state.cumulative_transaction_costs == Decimal("2.4097")
        assert kernel.state.holdings[0].quantity == 2
        assert kernel.state.holdings[0].cost_basis == Decimal("200.6697")
        assert kernel.state.realized_net_pnl == Decimal("8.56")
    else:
        assert outcome["total_fee"] == "1.55"
        assert kernel.state.cash_balance == Decimal("9547.451")
        assert kernel.state.cumulative_transaction_costs == Decimal("3.549")
        assert kernel.state.holdings[0].quantity == 5
        assert kernel.state.holdings[0].cost_basis == Decimal("500.4995")
        assert kernel.state.realized_net_pnl == Decimal("47.9505")


@pytest.mark.parametrize("inference", ["scripted", "native_supervised"])
def test_provisional_fill_refuses_unreserved_direct_decisions(tmp_path, inference):
    from drift.information.study_execution import record_exploratory_fill

    path, identity, body = _setup(tmp_path, direct_inference=inference)
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="reserved scripted"):
        record_exploratory_fill(
            path,
            BUY_ID,
            identity,
            body=body,
            received_at=RECEIVED,
            recorded_at=RECORDED,
        )
    assert ledger.verified_events()[-1].event_hash == before


def test_provisional_fill_replays_its_own_prefix_when_later_event_arrives(
    tmp_path, monkeypatch
):
    from test_manager_cycle import ACME

    from drift.information import study_execution
    from drift.manager.book import (
        FILL,
        append_manager_event,
        apply_fill_json,
        packet_through,
        replay,
        take_snapshot,
    )

    path, identity, body = _setup(tmp_path)
    original = study_execution.append_manager_event

    def append_with_later_event(ledger, **kwargs):
        event = original(ledger, **kwargs)
        if kwargs.get("event_type") == FILL:
            events = ledger.verified_events()
            packet = packet_through(events)
            _, _, _, _, book_id, kernel = replay(events)
            fill = {
                "fill_price": "99.9",
                "quantity": 1,
                "security_id": str(ACME),
                "side": "buy",
                "transaction_costs": "1",
            }
            apply_fill_json(kernel, fill)
            append_manager_event(
                ledger,
                book_id=book_id,
                event_type=FILL,
                dedup_key="synthetic-concurrent-fill",
                timestamp=RECORDED + timedelta(seconds=1),
                payload={
                    "status": "filled",
                    "advances": [],
                    "fill": fill,
                    "mark": None,
                    "snapshot": take_snapshot(kernel, packet),
                },
                expected_previous_hash=events[-1].event_hash,
            )
        return event

    monkeypatch.setattr(
        study_execution, "append_manager_event", append_with_later_event
    )
    outcome = study_execution.record_exploratory_fill(
        path, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    events = SQLiteLedger.open_existing(path).verified_events()
    assert outcome["status"] == "filled_provisional"
    assert events[-2].event_hash == outcome["fill_hash"]
    assert events[-1].deduplication_key == "synthetic-concurrent-fill"


def test_concurrent_provisional_fills_cannot_double_spend(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from drift.errors import DuplicateEventError, LedgerIntegrityError
    from drift.information.study_execution import record_exploratory_fill
    from drift.manager.book import replay

    path, identity, body = _setup(tmp_path)

    def attempt():
        try:
            return record_exploratory_fill(
                path,
                BUY_ID,
                identity,
                body=body,
                received_at=RECEIVED,
                recorded_at=RECORDED,
            )
        except (ValueError, DuplicateEventError, LedgerIntegrityError) as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert (
        sum(
            isinstance(item, dict) and item["status"] == "filled_provisional"
            for item in results
        )
        == 1
    )
    events = SQLiteLedger.open_existing(path).verified_events()
    assert sum(event.event_type == "manager.fill" for event in events) == 1
    assert replay(events)[-1].state.cash_balance == Decimal("8999.001")


def test_invalidated_provisional_book_refuses_later_mark_and_review(tmp_path):
    from drift.information.study_execution import record_exploratory_fill
    from drift.manager.models import IngestBatch
    from drift.memory.recorder import deterministic_memory_uuid7

    path, identity, body = _setup(tmp_path, next_close=True)
    record_exploratory_fill(
        path, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    notice_at = RECORDED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{identity}:incorrect",
        kind="news",
        symbol="ACME",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic invalidation",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, not authenticated.",),
    )
    manager = PortfolioManager.recover(path)
    assert manager.ingest(IngestBatch(evidence=(notice,)))["status"] == "ingested"
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    mark = manager.mark(datetime(2026, 1, 6, 21, 30, tzinfo=UTC))
    assert mark["status"] == "rejected"
    assert any("invalid" in reason for reason in mark["reasons"])
    assert ledger.verified_events()[-1].event_hash == before
    with Store(tmp_path / "research.sqlite") as store:
        with pytest.raises(ValueError, match="invalid|ambiguous"):
            prepare_review(
                store,
                path,
                deterministic_memory_uuid7("after-invalid-fill"),
                datetime(2026, 1, 6, 22, tzinfo=UTC),
                "daily",
                symbol="ACME",
            )
    assert ledger.verified_events()[-1].event_hash == before


def test_known_split_between_decision_and_trade_blocks_provisional_fill(tmp_path):
    from drift.information.study_execution import record_exploratory_fill

    seen = OBSERVED - timedelta(minutes=1)
    split = EvidenceItem(
        evidence_id="alpaca:split:ACME:2026-01-06",
        kind="news",
        symbol="ACME",
        observed_at=seen,
        available_at=seen,
        summary="Synthetic split",
        source_label="alpaca-corporate-action",
        limitations=("Synthetic, source not authenticated.",),
    )
    path, identity, body = _setup(tmp_path, extra_evidence=(split,))
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="split"):
        record_exploratory_fill(
            path,
            BUY_ID,
            identity,
            body=body,
            received_at=RECEIVED,
            recorded_at=RECORDED,
        )
    assert ledger.verified_events()[-1].event_hash == before


def test_late_split_notice_makes_crossing_provisional_fill_unavailable(tmp_path):
    from drift.information.study_execution import record_exploratory_fill
    from drift.manager.models import IngestBatch

    path, identity, body = _setup(tmp_path)
    record_exploratory_fill(
        path, BUY_ID, identity, body=body, received_at=RECEIVED, recorded_at=RECORDED
    )
    seen = RECORDED + timedelta(seconds=1)
    split = EvidenceItem(
        evidence_id="alpaca:split:ACME:2026-01-06",
        kind="news",
        symbol="ACME",
        observed_at=seen,
        available_at=seen,
        summary="Synthetic late split",
        source_label="alpaca-corporate-action",
        limitations=("Synthetic, source not authenticated.",),
    )
    manager = PortfolioManager.recover(path)
    assert manager.ingest(IngestBatch(evidence=(split,)))["status"] == "ingested"
    context = manager.context(seen)
    report = manager.report(seen)
    assert (
        context["book"]["cash"] is None
        and "split" in context["book"]["valuation_reason"]
    )
    assert report["cash"] is None and "split" in report["valuation_reason"]


def test_concurrent_cost_configuration_seals_only_one_scenario(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from drift.errors import DuplicateEventError, LedgerIntegrityError
    from drift.information.study_execution import configure_exploratory_costs

    path = tmp_path / "book.sqlite"
    PortfolioManager.open(path, _packet(), _study_mandate())

    def attempt(bps):
        try:
            return configure_exploratory_costs(
                path,
                basis_points=bps,
                feed="iex",
                configured_at=OPEN + timedelta(seconds=1),
            )
        except (ValueError, DuplicateEventError, LedgerIntegrityError) as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, [10, 25]))
    assert (
        sum(
            isinstance(result, dict) and result["status"] == "configured_provisional"
            for result in results
        )
        == 1
    )
    events = SQLiteLedger.open_existing(path).verified_events()
    assert sum(event.event_type == "information.cost_config" for event in events) == 1

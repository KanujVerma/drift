"""Portfolio state transitions through the paper adapter with a fake HTTP broker."""

import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from test_paper import ASSET, NOW, ORDER, SESSION, FakePaper, ready
from test_paper import sealed as sealed
from test_prospective_whole import (
    START,
    approve,
    call,
    clock,
    evidence,
    ingest,
    open_book,
    packet,
)

from drift import paper, paper_portfolio
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import Json, thaw
from drift.memory.recorder import deterministic_memory_uuid7
from drift.prospective import whole

SECOND_ASSET = "656eada3-ba98-4c04-8dd7-12e27d7af24e"
SECOND_ORDER = "bdb050f7-0709-4acf-a3a3-f678109ef2d4"
THIRD_ORDER = "bdb050f7-0709-4acf-a3a3-f678109ef2d5"
OTHER_ORDER = "bdb050f7-0709-4acf-a3a3-f678109ef2d6"
BROKER_CLOCK = NOW - timedelta(seconds=2)
BROKER_CREATED = NOW - timedelta(seconds=1)


class PortfolioBroker(FakePaper):
    def __init__(self, base: FakePaper) -> None:
        super().__init__()
        self.trial = base
        self.cash = "99849.70"
        self.buying_power: str | None = None
        self.portfolio_order: dict[str, Json] | None = None
        self.fills: list[dict[str, Json]] = []
        self.portfolio_positions: list[dict[str, Json]] = []
        self.extra_activity = False
        self.malformed_activity = False
        self.lose_response = True
        self.lookup_ready = False
        self.order_id = SECOND_ORDER
        self.anchor_position = True
        self.anchor_mark = "151"
        self.post_filled_sale = False
        self.cancels = 0

    def request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "paper-api.alpaca.markets"
        path = request.url.path
        self.requests.append((request.method, path))
        if request.method == "POST":
            assert path == "/v2/orders"
            self.posts += 1
            payload = json.loads(request.content)
            self.portfolio_order = {
                **payload,
                "id": self.order_id,
                "asset_id": ASSET if payload["symbol"] == "XOM" else SECOND_ASSET,
                "created_at": BROKER_CREATED.isoformat(),
                "updated_at": NOW.isoformat(),
                "status": "new",
                "filled_qty": "0",
                "filled_avg_price": None,
            }
            if self.post_filled_sale:
                self.portfolio_order.update(
                    status="filled", filled_qty="1", filled_avg_price="151"
                )
            if self.lose_response:
                raise httpx.ReadTimeout("response lost")
            return httpx.Response(200, json=self.portfolio_order)
        if request.method == "DELETE":
            assert self.portfolio_order is not None
            assert path == f"/v2/orders/{self.portfolio_order['id']}"
            self.cancels += 1
            self.portfolio_order["status"] = "canceled"
            raise httpx.ReadTimeout("cancel response lost")
        assert request.method == "GET"
        if path == "/v2/clock":
            return httpx.Response(
                200,
                json=self.trial.request(request).json()
                | {"timestamp": BROKER_CLOCK.isoformat()},
            )
        if path == "/v2/account":
            limits = (
                {} if self.buying_power is None else {"buying_power": self.buying_power}
            )
            return httpx.Response(
                200,
                json=self.trial.request(request).json() | {"cash": self.cash} | limits,
            )
        if path == "/v2/positions":
            return httpx.Response(
                200,
                json=[
                    row | {"market_value": self.anchor_mark}
                    for row in self.trial.request(request).json()
                    if self.anchor_position
                ]
                + self.portfolio_positions,
            )
        if path == "/v2/account/activities":
            trial = self.trial.order()
            rows = [
                {
                    "id": "mock-activity",
                    "activity_type": "FILL",
                    "side": "buy",
                    "order_id": ORDER,
                    "symbol": "XOM",
                    "qty": "1",
                    "price": "150.30",
                    "transaction_time": trial["created_at"],
                },
                *self.fills,
            ]
            if self.extra_activity:
                rows.append({"id": "external", "activity_type": "DIV"})
            if self.malformed_activity:
                return httpx.Response(
                    200,
                    content=json.dumps(rows)[:-1]
                    + ', {"id":"malformed","activity_type":"DIV","net_amount":1e400}]',
                )
            return httpx.Response(200, json=rows)
        if path == "/v2/orders":
            return httpx.Response(
                200,
                json=[{"id": self.portfolio_order["id"]}]
                if self.portfolio_order
                and self.lookup_ready
                and self.portfolio_order["status"] in paper.OPEN
                else [],
            )
        if path == "/v2/orders:by_client_order_id":
            client_id = request.url.params["client_order_id"]
            if client_id == self.trial.order()["client_order_id"]:
                return self.trial.request(request)
            if (
                self.portfolio_order
                and self.lookup_ready
                and self.portfolio_order["client_order_id"] == client_id
            ):
                return httpx.Response(200, json=self.portfolio_order)
            return httpx.Response(404)
        if path == "/v2/assets/MSFT":
            return httpx.Response(
                200,
                json={
                    "symbol": "MSFT",
                    "class": "us_equity",
                    "tradable": True,
                    "status": "active",
                    "id": SECOND_ASSET,
                },
            )
        return self.trial.request(request)


@pytest.mark.parametrize(
    "scenario", ["unmapped", "non-fill", "malformed", "trial-fill"]
)
def test_initial_cli_status_preserves_unmapped_fill(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    sealed: tuple[Path, UUID],
    scenario: str,
) -> None:
    state = tmp_path / "paper-state"
    state.mkdir(mode=0o700)
    base = FakePaper()
    http, trial, approval = ready(base, state, sealed)
    with closing(http):
        paper.dispatch(http, trial, approval, lambda: NOW)
        assert paper.status(http, trial, NOW)["status"] == "reconciled"
    trial.path.rename(state / paper.BOOK)
    broker = PortfolioBroker(base)
    broker.fills.append(
        {
            "id": "unmapped",
            "activity_type": "FILL",
            "order_id": ORDER if scenario == "trial-fill" else OTHER_ORDER,
        }
    )
    broker.extra_activity = scenario == "non-fill"
    broker.malformed_activity = scenario == "malformed"
    client = httpx.Client
    monkeypatch.setattr(paper, "DEFAULT_STATE", state)
    monkeypatch.setattr(
        paper, "credential_names", lambda: ("DRIFT_TEST_KEY", "DRIFT_TEST_SECRET")
    )
    monkeypatch.setenv("DRIFT_TEST_KEY", "fake")
    monkeypatch.setenv("DRIFT_TEST_SECRET", "fake")
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(broker.request)),
    )
    args = ["--state", str(state), "portfolio-status"]
    assert paper.main(args) == 2
    assert capsys.readouterr().err
    broker.fills.clear()
    broker.extra_activity = False
    broker.malformed_activity = False
    assert paper.main(args) == 2
    assert "activity regressed" in capsys.readouterr().err
    assert broker.posts == 0


@pytest.mark.parametrize("sell_fills", [False, True])
def test_portfolio_recovers_partial_buy_cancel_and_resumes_with_sell(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sell_fills: bool
) -> None:
    source_state = open_book(tmp_path, capsys)
    decision_time = START + timedelta(minutes=1)
    stage = approve(
        source_state, capsys, decision_time, [("XOM", "buy", 1), ("MSFT", "buy", 3)]
    )
    call(source_state, capsys, "resume-stage", stage, *clock(decision_time))
    traded_at = START + timedelta(minutes=2)
    ingest(
        source_state,
        capsys,
        items=(
            evidence("XOM", "trade", traded_at, price="150"),
            evidence("MSFT", "trade", traded_at, price="120"),
        ),
    )
    call(source_state, capsys, "settle", *clock(traded_at))
    sell_time = SESSION + timedelta(minutes=1)
    stage = approve(
        source_state, capsys, sell_time, [("XOM", "sell", 1), ("MSFT", "hold", 0)]
    )
    assert (
        call(source_state, capsys, "resume-stage", stage, *clock(sell_time))["status"]
        == "sealed"
    )
    source = source_state / whole.BOOK
    source_events = SQLiteLedger.open_existing(source).verified_events()
    proposals = {
        (entry.proposal.symbol, entry.proposal.action): UUID(key)
        for key, (_, entry) in whole.sealed_actions(source_events, NOW).items()
    }
    alternate = packet()
    alternate = alternate.model_copy(
        update={
            "instruments": tuple(
                instrument.model_copy(
                    update={"security_id": deterministic_memory_uuid7("alternate:XOM")}
                )
                if instrument.symbol == "XOM"
                else instrument
                for instrument in alternate.instruments
            ),
        }
    )
    alternate_inputs = tmp_path / "alternate-packet.json"
    alternate_inputs.write_text(alternate.model_dump_json())
    alternate_state = tmp_path / "alternate-source"
    call(alternate_state, capsys, "open", str(alternate_inputs))
    stage = approve(alternate_state, capsys, decision_time, [("XOM", "buy", 1)])
    call(alternate_state, capsys, "resume-stage", stage, *clock(decision_time))
    alternate_source = alternate_state / whole.BOOK
    (alternate_proposal_id,) = whole.sealed_actions(
        SQLiteLedger.open_existing(alternate_source).verified_events(), NOW
    )
    base = FakePaper()
    trial_http, trial, approval = ready(
        base, tmp_path, (source, proposals["XOM", "buy"])
    )
    with closing(trial_http):
        paper.dispatch(trial_http, trial, approval, lambda: NOW)
        assert paper.status(trial_http, trial, NOW)["status"] == "reconciled"
    trial_hashes = [event.event_hash for event in trial.verified_events()]
    journal_path = tmp_path / "portfolio.sqlite"
    SQLiteLedger(journal_path)
    broker = PortfolioBroker(base)

    def approve_order(digest: str) -> paper.PaperApproval:
        return approval.model_copy(update={"intent_sha256": digest})

    with httpx.Client(transport=httpx.MockTransport(broker.request)) as http:

        def operate(operation: str, **kwargs: Any) -> dict[str, Json]:
            return paper_portfolio.run(
                http,
                trial,
                SQLiteLedger(journal_path, create_schema=False),
                operation,
                lambda: NOW,
                **kwargs,
            )

        opening = operate("portfolio-status")
        assert opening["holdings"] == {"XOM": 1}
        assert opening["sleeve_cash"] == "2849.7"
        assert opening["pending_buy_notional"] == "0"
        with pytest.raises(ValueError, match="conflicting instrument identity"):
            operate(
                "portfolio-prepare",
                source=alternate_source,
                proposal_id=UUID(alternate_proposal_id),
                day=SESSION.date(),
                limit="150",
                quantity=1,
            )
        broker.anchor_mark = "0.30"
        with pytest.raises(ValueError, match="sleeve loss"):
            operate(
                "portfolio-prepare",
                source=source,
                proposal_id=proposals["MSFT", "buy"],
                day=SESSION.date(),
                limit="120",
                quantity=2,
            )
        broker.anchor_mark = "151"
        prepared = operate(
            "portfolio-prepare",
            source=source,
            proposal_id=proposals["MSFT", "buy"],
            day=SESSION.date(),
            limit="120",
            quantity=3,
        )
        digest = prepared["approval_digest"]
        assert isinstance(digest, str)
        assert operate("portfolio-status")["prepared_order"] == prepared
        approved = approve_order(digest)
        broker.buying_power = "0"
        with pytest.raises(ValueError, match="paper account buying power"):
            operate("portfolio-dispatch", approval=approved)
        assert broker.posts == 0
        assert operate("portfolio-status")["prepared_order"] == prepared
        broker.buying_power = None
        with pytest.raises(ValueError, match="outcome unconfirmed"):
            operate("portfolio-dispatch", approval=approved)
        assert operate("portfolio-status")["status"] == "submission_unknown"
        with pytest.raises(ValueError, match="no unattempted"):
            operate("portfolio-dispatch", approval=approved)
        assert broker.posts == 1
        assert broker.portfolio_order is not None

        broker.lookup_ready = True
        if sell_fills:
            assert operate("portfolio-status")["status"] == "reconciled_open_order"
        broker.portfolio_order.update(
            status="partially_filled",
            filled_qty="1",
            filled_avg_price="119",
        )
        broker.cash = "99730.70"
        broker.fills.append(
            {
                "id": "partial",
                "activity_type": "FILL",
                "side": "buy",
                "order_id": SECOND_ORDER,
                "symbol": "MSFT",
                "qty": "1",
                "price": "119",
                "transaction_time": NOW.isoformat(),
            }
        )
        broker.portfolio_positions.append(
            {
                "symbol": "MSFT",
                "asset_id": SECOND_ASSET,
                "side": "long",
                "qty": "1",
                "market_value": "120",
                "cost_basis": "119",
            }
        )
        if sell_fills:
            broker.lookup_ready = False
            unknown = operate("portfolio-status")
            assert unknown["status"] == "submission_unknown"
            assert unknown["holdings"] == {"XOM": 1, "MSFT": 1}
            broker.lookup_ready = True
        partial = operate("portfolio-status")
        assert partial["status"] == "reconciled_open_order"
        assert partial["holdings"] == {"XOM": 1, "MSFT": 1}
        assert partial["sleeve_cash"] == "2730.7"
        assert partial["pending_buy_notional"] == "240"
        assert partial["gross_exposure_with_pending_buys"] == "511"
        broker.portfolio_order.update(
            status="new", filled_qty="0", filled_avg_price=None
        )
        with pytest.raises(ValueError, match="broker order evidence regressed"):
            operate("portfolio-status")
        broker.portfolio_order.update(
            status="partially_filled", filled_qty="1", filled_avg_price="119"
        )
        cancel = paper_portfolio.CancelApproval(
            decision="approve_cancel_order",
            intent_sha256=digest,
            approved_by="fixture owner",
            approved_at=NOW,
            broker_order_id=UUID(SECOND_ORDER),
            owner_reply_sha256="c" * 64,
        )
        with pytest.raises(ValueError, match="cancellation unconfirmed"):
            operate("portfolio-cancel", cancellation=cancel)
        if sell_fills:
            first_fill = broker.fills[0]
            late_fill = first_fill | {"id": "late-partial"}
            broker.cash = "99611.70"
            broker.portfolio_positions[0].update(
                qty="2", market_value="240", cost_basis="238"
            )
            broker.fills[:] = [late_fill]
            with pytest.raises(ValueError, match="activity regressed"):
                operate("portfolio-status")
            broker.fills[:] = [first_fill, late_fill]
            with pytest.raises(
                ValueError, match="fill activity and order quantity disagree"
            ):
                operate("portfolio-status")
            broker.fills.pop()
            broker.cash = "99730.70"
            broker.portfolio_positions[0].update(
                qty="1", market_value="120", cost_basis="119"
            )
            with pytest.raises(ValueError, match="activity regressed"):
                operate("portfolio-status")
            broker.fills.append(late_fill)
            broker.cash = "99611.70"
            broker.portfolio_positions[0].update(
                qty="2", market_value="240", cost_basis="238"
            )
            broker.portfolio_order.update(
                filled_qty="2", updated_at=(NOW + timedelta(microseconds=1)).isoformat()
            )
        terminal = operate("portfolio-status")
        assert terminal["status"] == "reconciled_idle"
        assert terminal["last_broker_status"] == "canceled"
        journal = SQLiteLedger(journal_path, create_schema=False)
        assert [e.event_type for e in journal.verified_events()] == [
            paper.PREPARED,
            paper.ATTEMPTED,
            *([paper_portfolio.OBSERVED] if sell_fills else []),
            paper_portfolio.ACTIVITIES_OBSERVED,
            paper_portfolio.OBSERVED,
            paper_portfolio.CANCEL_ATTEMPT,
            *([paper_portfolio.ACTIVITIES_OBSERVED] if sell_fills else []),
            paper_portfolio.OBSERVED,
            *([paper_portfolio.OBSERVED] if sell_fills else []),
            paper_portfolio.SETTLED,
        ]
        assert operate("portfolio-status")["holdings"] == terminal["holdings"]

        canceled = dict(broker.portfolio_order)
        prior_lookup_available = True

        def with_history(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v2/orders:by_client_order_id" and (
                request.url.params["client_order_id"] == canceled["client_order_id"]
            ):
                return (
                    httpx.Response(200, json=canceled)
                    if prior_lookup_available
                    else httpx.Response(404)
                )
            return broker.request(request)

        broker.lose_response = False
        broker.order_id = THIRD_ORDER
        broker.post_filled_sale = sell_fills
        with httpx.Client(transport=httpx.MockTransport(with_history)) as sell_http:
            prepared_sell = paper_portfolio.run(
                sell_http,
                trial,
                journal,
                "portfolio-prepare",
                lambda: NOW,
                source=source,
                proposal_id=proposals["XOM", "sell"],
                day=SESSION.date(),
                limit="150",
                quantity=1,
            )
            assert isinstance(prepared_sell["approval_digest"], str)
            sell_approval = approve_order(prepared_sell["approval_digest"])
            paper_portfolio.run(
                sell_http,
                trial,
                journal,
                "portfolio-dispatch",
                lambda: NOW,
                approval=sell_approval,
            )
            assert broker.portfolio_order is not None
            broker.portfolio_order["id"] = OTHER_ORDER
            with pytest.raises(ValueError, match="broker order identity changed"):
                paper_portfolio.run(
                    sell_http, trial, journal, "portfolio-status", lambda: NOW
                )
            broker.portfolio_order["id"] = THIRD_ORDER
            broker.portfolio_order["created_at"] = (
                BROKER_CLOCK - timedelta(seconds=1)
            ).isoformat()
            with pytest.raises(ValueError, match="predates the recorded attempt"):
                paper_portfolio.run(
                    sell_http, trial, journal, "portfolio-status", lambda: NOW
                )
            broker.portfolio_order["created_at"] = BROKER_CREATED.isoformat()
            if sell_fills:
                broker.portfolio_order.update(
                    status="canceled", filled_qty="0", filled_avg_price=None
                )
                with pytest.raises(ValueError, match="broker order evidence regressed"):
                    paper_portfolio.run(
                        sell_http, trial, journal, "portfolio-status", lambda: NOW
                    )
                broker.portfolio_order.update(
                    status="filled", filled_qty="1", filled_avg_price="151"
                )
                broker.fills.append(
                    {
                        "id": "sale",
                        "activity_type": "FILL",
                        "side": "sell",
                        "order_id": THIRD_ORDER,
                        "symbol": "XOM",
                        "qty": "1",
                        "price": "151",
                        "transaction_time": NOW.isoformat(),
                    }
                )
                broker.cash = "99762.70"
                broker.anchor_position = False
                prior_lookup_available = False
                with pytest.raises(
                    ValueError, match="previously reconciled paper order"
                ):
                    paper_portfolio.run(
                        sell_http, trial, journal, "portfolio-status", lambda: NOW
                    )
                observations = [
                    event
                    for event in journal.verified_events()
                    if event.event_type == paper_portfolio.ACTIVITIES_OBSERVED
                ]
                assert (
                    paper._rows(thaw(observations[-1].payload)["activities"])[0]["id"]
                    == "sale"
                )
                prior_lookup_available = True
            else:
                broker.portfolio_order.update(
                    status="rejected", filled_qty="0", filled_avg_price=None
                )
            observed = paper_portfolio.run(
                sell_http, trial, journal, "portfolio-status", lambda: NOW
            )
            assert observed["last_broker_status"] == (
                "filled" if sell_fills else "rejected"
            )
            assert observed["holdings"] == (
                {"MSFT": 2} if sell_fills else terminal["holdings"]
            )
            broker.extra_activity = True
            with pytest.raises(ValueError, match="non-fill activity"):
                paper_portfolio.run(
                    sell_http, trial, journal, "portfolio-status", lambda: NOW
                )

    assert broker.posts == 2
    assert broker.cancels == 1
    assert [e.event_hash for e in trial.verified_events()] == trial_hashes

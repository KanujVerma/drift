"""One-shot paper execution with a fake HTTP broker and real Drift ledgers."""

import json
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from test_prospective_whole import START, approve, call, clock, open_book

from drift import paper
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import Json
from drift.prospective import whole

ACCOUNT = "7d5d4400-73d9-475a-be41-a289ed5281fb"
ASSET = "f801fbf0-fecb-4c8f-b514-58c5e5162539"
ORDER = "bdb050f7-0709-4acf-a3a3-f678109ef2d3"
SESSION = START + timedelta(days=1)
NOW = SESSION + timedelta(minutes=5)


class FakePaper:
    def __init__(self) -> None:
        self.payload: dict[str, Json] | None = None
        self.posts = 0
        self.mode = "filled"
        self.account = ACCOUNT
        self.open = True
        self.readback = True
        self.now = NOW
        self.requests: list[tuple[str, str]] = []

    def order(self, *, accepted: bool = False) -> dict[str, Json]:
        assert self.payload is not None
        if accepted or self.mode == "open":
            order_status, qty, avg = "new", "0", None
        elif self.mode == "expired":
            order_status, qty, avg = "expired", "0", None
        else:
            order_status, qty, avg = "filled", "1", "150.30"
        return {
            **self.payload,
            "status": order_status,
            "id": ORDER,
            "asset_id": ASSET,
            "filled_qty": qty,
            "filled_avg_price": avg,
            "created_at": NOW.isoformat(),
            "updated_at": NOW.isoformat(),
        }

    def request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "paper-api.alpaca.markets"
        assert request.url.scheme == "https"
        path = request.url.path
        self.requests.append((request.method, path))
        if request.method == "POST":
            assert path == "/v2/orders"
            self.posts += 1
            self.payload = json.loads(request.content)
            if self.mode == "redirect":
                return httpx.Response(
                    307, headers={"Location": "https://other.invalid/"}
                )
            if self.mode == "unknown":
                raise httpx.ReadTimeout("lost response")
            return httpx.Response(200, json=self.order(accepted=True))

        assert request.method == "GET"
        filled = self.payload is not None and (
            self.mode in {"filled", "unknown"} and self.readback
        )
        if path == "/v2/account":
            payload: object = {
                "id": self.account,
                "account_number": "PA-FIXTURE",
                "cash": "99849.70" if filled else "100000.00",
                "buying_power": "100000.00",
                "currency": "USD",
                "status": "ACTIVE",
                "trading_blocked": False,
                "account_blocked": False,
            }
        elif path == "/v2/assets/XOM":
            payload = {
                "id": ASSET,
                "symbol": "XOM",
                "class": "us_equity",
                "tradable": True,
                "status": "active",
            }
        elif path == "/v2/clock":
            payload = {"timestamp": self.now.isoformat(), "is_open": self.open}
        elif path == "/v2/calendar":
            payload = [
                {"date": SESSION.date().isoformat(), "open": "09:30", "close": "16:00"}
            ]
        elif path == "/v2/orders:by_client_order_id":
            if self.payload is None or not self.readback:
                return httpx.Response(404, json={"code": 40410000})
            assert (
                request.url.params["client_order_id"] == self.payload["client_order_id"]
            )
            payload = self.order()
        elif path == "/v2/orders":
            payload = [{"id": ORDER}] if self.payload and self.mode == "open" else []
        elif path == "/v2/positions":
            payload = (
                [
                    {
                        "asset_id": ASSET,
                        "symbol": "XOM",
                        "qty": "1",
                        "cost_basis": "150.30",
                        "side": "long",
                    }
                ]
                if filled
                else []
            )
        elif path == "/v2/account/activities/FILL":
            payload = (
                [
                    {
                        "id": "mock-activity",
                        "order_id": ORDER,
                        "side": "buy",
                        "qty": "1",
                        "price": "150.30",
                        "symbol": "XOM",
                        "transaction_time": NOW.isoformat(),
                    }
                ]
                if filled
                else []
            )
        else:
            pytest.fail(f"unexpected fake paper request {path}")
        return httpx.Response(200, json=payload)


@pytest.fixture
def sealed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[Path, UUID]:
    state = open_book(tmp_path, capsys)
    decision_time = START + timedelta(minutes=1)
    stage = approve(state, capsys, decision_time, [("XOM", "buy", 3)])
    result = call(state, capsys, "resume-stage", stage, *clock(decision_time))
    assert result["status"] == "sealed"
    path = state / "whole-portfolio-v1.sqlite"
    events = SQLiteLedger.open_existing(path).verified_events()
    proposals = whole.sealed_actions(events, NOW)
    return path, UUID(next(iter(proposals)))


def ready(
    fake: FakePaper,
    tmp_path: Path,
    sealed: tuple[Path, UUID],
) -> tuple[httpx.Client, SQLiteLedger, paper.PaperApproval]:
    http = httpx.Client(
        transport=httpx.MockTransport(fake.request), follow_redirects=False
    )
    ledger = SQLiteLedger(tmp_path / "paper.sqlite")
    path, proposal = sealed
    receipt = paper.prepare(
        http,
        ledger,
        source=path,
        proposal_id=proposal,
        day=SESSION.date(),
        limit="171.00",
        now=NOW,
    )
    order = receipt["order"]
    assert isinstance(order, dict)
    assert order == {
        "client_order_id": order["client_order_id"],
        "symbol": "XOM",
        "qty": "1",
        "side": "buy",
        "type": "limit",
        "time_in_force": "day",
        "limit_price": "171",
        "extended_hours": False,
        "order_class": "simple",
    }
    assert all(method == "GET" for method, _ in fake.requests)
    digest = receipt["approval_digest"]
    assert isinstance(digest, str)
    approval = paper.PaperApproval(
        decision="approve_one_order",
        intent_sha256=digest,
        approved_by="fixture owner",
        approved_at=NOW,
        owner_reply_sha256="b" * 64,
    )
    return http, ledger, approval


def test_paper_fill_reopens_and_reconciles_once(
    tmp_path: Path, sealed: tuple[Path, UUID]
) -> None:
    broker = FakePaper()
    original = SQLiteLedger.open_existing(sealed[0]).verified_events()
    http, ledger, approval = ready(broker, tmp_path, sealed)
    with closing(http):
        submitted = paper.dispatch(http, ledger, approval, lambda: NOW)
    assert submitted["status"] == "submitted"
    restart = SQLiteLedger(ledger.path, create_schema=False)
    with httpx.Client(transport=httpx.MockTransport(broker.request)) as fresh:
        result = paper.status(fresh, restart, NOW)
        assert result["status"] == "reconciled"
        assert result["expected_cash"] == "99849.7"
        assert result["expected_position_qty"] == 1
        assert result["activity_id"] == "mock-activity"
        assert paper.status(fresh, restart, NOW) == result
        with pytest.raises(ValueError, match="already attempted"):
            paper.dispatch(fresh, restart, approval, lambda: NOW)
    assert broker.posts == 1
    assert [event.event_type for event in restart.verified_events()] == [
        paper.PREPARED,
        paper.ATTEMPTED,
        paper.SUBMISSION,
        paper.RECONCILIATION,
    ]
    assert SQLiteLedger.open_existing(sealed[0]).verified_events() == original


def test_lost_post_response_recovers_by_client_id_without_retry(
    tmp_path: Path, sealed: tuple[Path, UUID]
) -> None:
    broker = FakePaper()
    broker.mode = "unknown"
    http, ledger, approval = ready(broker, tmp_path, sealed)
    with (
        closing(http),
        pytest.raises(ValueError, match="submission outcome unconfirmed"),
    ):
        paper.dispatch(http, ledger, approval, lambda: NOW)
    broker.readback = False
    restart = SQLiteLedger(ledger.path, create_schema=False)
    with httpx.Client(transport=httpx.MockTransport(broker.request)) as fresh:
        assert paper.status(fresh, restart, NOW)["status"] == "submission_unknown"
        with pytest.raises(ValueError, match="already attempted"):
            paper.dispatch(fresh, restart, approval, lambda: NOW)
        broker.readback = True
        assert paper.status(fresh, restart, NOW)["status"] == "reconciled"
    assert broker.posts == 1


def test_order_approval_account_and_regular_session_are_required(
    tmp_path: Path, sealed: tuple[Path, UUID]
) -> None:
    broker = FakePaper()
    http, ledger, approval = ready(broker, tmp_path, sealed)
    with closing(http):
        with pytest.raises(ValueError, match="does not match"):
            paper.dispatch(
                http,
                ledger,
                approval.model_copy(update={"intent_sha256": "c" * 64}),
                lambda: NOW,
            )
        broker.account = ORDER
        with pytest.raises(ValueError, match="different account"):
            paper.dispatch(http, ledger, approval, lambda: NOW)
        broker.account = ACCOUNT
        broker.open = False
        with pytest.raises(ValueError, match="regular market session"):
            paper.dispatch(http, ledger, approval, lambda: NOW)
    assert broker.posts == 0
    assert len(ledger.verified_events()) == 1


def test_redirect_is_not_followed_and_attempt_cannot_retry(
    tmp_path: Path, sealed: tuple[Path, UUID]
) -> None:
    broker = FakePaper()
    broker.mode = "redirect"
    http, ledger, approval = ready(broker, tmp_path, sealed)
    with closing(http):
        with pytest.raises(ValueError, match="HTTP 307"):
            paper.dispatch(http, ledger, approval, lambda: NOW)
        with pytest.raises(ValueError, match="already attempted"):
            paper.dispatch(http, ledger, approval, lambda: NOW)
    assert broker.posts == 1


def test_session_can_close_between_attempt_and_post(
    tmp_path: Path, sealed: tuple[Path, UUID]
) -> None:
    broker = FakePaper()
    http, ledger, approval = ready(broker, tmp_path, sealed)
    moments = iter((NOW, NOW, SESSION.replace(hour=21, minute=1)))
    with closing(http):
        with pytest.raises(ValueError, match="recorded attempt"):
            paper.dispatch(http, ledger, approval, lambda: next(moments))
        with pytest.raises(ValueError, match="already attempted"):
            paper.dispatch(http, ledger, approval, lambda: NOW)
        restarted = SQLiteLedger(ledger.path, create_schema=False)
        assert paper.status(http, restarted, NOW)["status"] == "expired_before_post"
    assert broker.posts == 0
    assert [event.event_type for event in ledger.verified_events()] == [
        paper.PREPARED,
        paper.ATTEMPTED,
        paper.EXPIRED_BEFORE_POST,
    ]


def test_unsealed_buy_cannot_prepare_even_after_supervisor_review(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    moment = START + timedelta(minutes=1)
    approve(state, capsys, moment, [("XOM", "buy", 3)])
    plan = json.loads((state.parent / "plan.json").read_text())
    proposal = UUID(plan["actions"][0]["proposal"]["proposal_id"])
    fake = FakePaper()
    with httpx.Client(transport=httpx.MockTransport(fake.request)) as http:
        with pytest.raises(ValueError, match="not sealed"):
            paper.prepare(
                http,
                SQLiteLedger(tmp_path / "paper.sqlite"),
                source=state / whole.BOOK,
                proposal_id=proposal,
                day=SESSION.date(),
                limit="171.00",
                now=NOW,
            )
    assert not fake.requests


def test_cli_refuses_an_alternative_state_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    alternate = tmp_path / "other-copy"
    assert paper.main(["--state", str(alternate), "status"]) == 2
    assert "fixed private journal" in capsys.readouterr().err
    assert not alternate.exists()


def test_preparation_digest_alone_cannot_authorize_dispatch() -> None:
    with pytest.raises(SystemExit) as error:
        paper.main(["dispatch", "--approve", "c" * 64])
    assert error.value.code == 2


def test_day_order_can_expire_flat_after_restart(
    tmp_path: Path, sealed: tuple[Path, UUID]
) -> None:
    broker = FakePaper()
    broker.mode = "open"
    http, ledger, approval = ready(broker, tmp_path, sealed)
    with closing(http):
        paper.dispatch(http, ledger, approval, lambda: NOW)
        result = paper.status(http, ledger, NOW)
    assert result["status"] == "reconciled"
    assert result["expected_position_qty"] == 0
    assert result["open_orders_match"] is True
    broker.mode = "expired"
    restarted = SQLiteLedger(ledger.path, create_schema=False)
    with httpx.Client(transport=httpx.MockTransport(broker.request)) as fresh:
        result = paper.status(fresh, restarted, NOW + timedelta(hours=8))
    order = result["broker_order"]
    assert isinstance(order, dict)
    assert order["status"] == "expired"
    assert result["status"] == "reconciled"
    assert result["expected_cash"] == "100000"
    assert result["expected_position_qty"] == 0
    assert broker.posts == 1


def test_portfolio_order_accepts_partial_and_canceled_remaining(
    tmp_path: Path, sealed: tuple[Path, UUID]
) -> None:
    fake = FakePaper()
    source, proposal_id = sealed
    with httpx.Client(transport=httpx.MockTransport(fake.request)) as http:
        journal = SQLiteLedger(tmp_path / "portfolio-partial.sqlite")
        paper.prepare(
            http,
            journal,
            source=source,
            proposal_id=proposal_id,
            day=SESSION.date(),
            limit="171",
            now=NOW,
        )
        intent = paper._intent(journal.verified_events()).model_copy(
            update={"quantity": 3}
        )
        fake.payload = intent.order()
        observation = fake.order() | {"status": "partially_filled", "filled_qty": "1"}
        assert (
            paper._order_readback(intent, paper._object(observation))["filled_qty"]
            == "1"
        )
        observation["status"] = "canceled"
        assert (
            paper._order_readback(intent, paper._object(observation))["status"]
            == "canceled"
        )
        observation["status"] = "filled"
        with pytest.raises(ValueError, match="inconsistent"):
            paper._order_readback(intent, paper._object(observation))

"""Bounded standing paper dispatch using a verified live fixture and a fake broker."""

import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid7

import httpx
import pytest
from test_paper import NOW, SESSION, FakePaper, ready
from test_paper import sealed as sealed
from test_paper_portfolio import (
    SECOND_ASSET,
    SECOND_ORDER,
    THIRD_ORDER,
    PortfolioBroker,
)
from test_prospective_whole import START, call, plan_document
from test_prospective_whole_live import (
    PRIOR,
    SOURCE,
    TRADE_SOURCE,
    market,
    stage_live_plan,
)
from test_prospective_window import _nyse_html

from drift import paper, paper_portfolio, paper_standing
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import WHOLE_RESEARCH, Json, model_json, thaw
from drift.manager.models import EvidenceItem
from drift.prospective import __main__, whole, whole_market, window
from drift.prospective.collect import Trade
from drift.prospective.trade_identity import canonical_trade_id

DAY = SESSION + timedelta(days=1)
ENTRY = DAY + timedelta(minutes=5)
APPROVED = NOW + timedelta(minutes=1)


class StandingBroker(PortfolioBroker):
    def __init__(self, base: FakePaper) -> None:
        super().__init__(base)
        self.at = NOW
        self.past: dict[str, Json] = {}
        self.ask = 101.5
        self.bid = 101.4
        self.condition = "R"
        self.quote_age = timedelta(seconds=1)
        self.on_quote: Callable[[], None] = lambda: None

    def request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "data.alpaca.markets":
            assert request.method == "GET" and request.url.params["feed"] == "iex"
            self.on_quote()
            return httpx.Response(
                200,
                json={
                    "symbol": path.split("/")[3],
                    "quote": {
                        "t": (self.at - self.quote_age).isoformat(),
                        "ap": self.ask,
                        "bp": self.bid,
                        "as": 10,
                        "bs": 10,
                        "c": [self.condition],
                    },
                },
            )
        if self.at != NOW and path == "/v2/clock":
            return httpx.Response(
                200,
                json={
                    "timestamp": (self.at - timedelta(seconds=2)).isoformat(),
                    "is_open": True,
                },
            )
        if self.at != NOW and path == "/v2/calendar":
            return httpx.Response(
                200,
                json=[
                    {
                        "date": request.url.params["start"],
                        "open": "09:30",
                        "close": "16:00",
                    },
                ],
            )
        if path in {"/v2/assets/AAPL", "/v2/assets/SPY"}:
            return httpx.Response(
                200,
                json={
                    "symbol": path.rsplit("/", 1)[1],
                    "id": "08d32610-9de9-4970-9e08-e91317ff3b3f"
                    if path.endswith("AAPL")
                    else "08d32610-9de9-4970-9e08-e91317ff3b3e",
                    "class": "us_equity",
                    "tradable": True,
                    "status": "active",
                },
            )
        if path == "/v2/orders:by_client_order_id" and self.past:
            if request.url.params["client_order_id"] == self.past["client_order_id"]:
                return httpx.Response(200, json=self.past)
        if self.at != NOW and request.method == "POST":
            assert (
                request.url.host == "paper-api.alpaca.markets" and path == "/v2/orders"
            )
            self.posts += 1
            order = json.loads(request.content)
            self.portfolio_order = {
                **order,
                "asset_id": "08d32610-9de9-4970-9e08-e91317ff3b3f",
                "id": THIRD_ORDER,
                "created_at": self.at.isoformat(),
                "updated_at": self.at.isoformat(),
                "status": "new",
                "filled_qty": "0",
                "filled_avg_price": None,
            }
            if self.lose_response:
                self.lookup_ready = False
                raise httpx.ReadTimeout("standing response lost")
            return httpx.Response(200, json=self.portfolio_order)
        return super().request(request)


@dataclass
class Rehearsal:
    state: Path
    source: Path
    journal: SQLiteLedger
    trial: SQLiteLedger
    broker: StandingBroker
    proposals: dict[str, UUID]
    mandate: paper.StandingMandate

    def run(self, operation: str, **options: Any) -> dict[str, Json]:
        with httpx.Client(transport=httpx.MockTransport(self.broker.request)) as client:
            return paper_portfolio.run(
                client,
                self.trial,
                self.journal,
                operation,
                lambda: self.broker.at,
                **options,
            )

    def prepare(self, symbol: str = "AAPL", limit: str = "102") -> None:
        self.run(
            "portfolio-prepare",
            source=self.source,
            proposal_id=self.proposals[symbol],
            day=self.broker.at.date(),
            limit=limit,
            quantity=1,
        )

    def set_mandate(self, mandate: paper.StandingMandate) -> None:
        path = self.state / paper_standing.MANDATE_FILE
        path.write_text(mandate.model_dump_json())
        path.chmod(0o600)


@pytest.fixture
def rehearsal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    sealed: tuple[Path, UUID],
) -> Rehearsal:
    paper_state = tmp_path / "paper-buys"
    paper_state.mkdir(mode=0o700)
    monkeypatch.setattr(paper, "DEFAULT_STATE", paper_state)
    base = FakePaper()
    client, trial, approval = ready(base, paper_state, sealed)
    with closing(client):
        paper.dispatch(client, trial, approval, lambda: NOW)
        assert paper.status(client, trial, NOW)["status"] == "reconciled"
    broker = StandingBroker(base)
    ledger = SQLiteLedger(paper_state / paper_portfolio.BOOK)
    source = tmp_path / "live"
    now = PRIOR.replace(hour=22)

    def collect(**_: Any) -> Any:
        current = market(now)
        if now.date() == DAY.date():
            observed = now - timedelta(seconds=8)
            trade = Trade(
                "MSFT",
                observed,
                now - timedelta(seconds=3),
                "100",
                TRADE_SOURCE,
                canonical_trade_id("iex", "MSFT", observed.isoformat(), "V", 1),
            )
            current = replace(current, trades=(trade,))
        if now.date() in {SESSION.date(), DAY.date()}:
            return replace(
                current,
                bars=tuple(
                    replace(bar, observed_at=now - timedelta(days=1))
                    for bar in current.bars
                ),
            )
        return current

    monkeypatch.setattr(window, "_clock", lambda: now)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), now))
    monkeypatch.setattr(whole_market, "_clock", lambda: now)
    monkeypatch.setattr(whole_market, "collect_live", collect)
    monkeypatch.setattr(__main__, "_moment", lambda _: now)
    call(source, capsys, "configure-live", "--start", START.date().isoformat())
    call(source, capsys, "prepare-live")
    now = START + timedelta(minutes=1)
    call(source, capsys, "open-live")
    path = source / whole.BOOK
    book_id = SQLiteLedger.open_existing(path).verified_events()[0].entity_id
    (tmp_path / "scheduled.json").write_text(
        json.dumps(
            {
                "state": str(source),
                "book_id": str(book_id),
                "owner_thread_id": "fixture",
                "project_id": "fixture",
                "coordinator_provider": "fixture",
                "tasks": {},
            }
        )
    )

    def seal(*symbols: str) -> dict[str, UUID]:
        nonlocal now
        review = call(source, capsys, "context")
        actions = [(symbol, "buy", 1) for symbol in symbols]
        if now.date() == DAY.date():
            actions.append(("MSFT", "hold", 0))
        plan = plan_document(review, actions)
        for leg in plan["actions"]:
            row = leg["proposal"]
            previous = (now - timedelta(days=1)).date()
            row["evidence_ids"] = [f"{SOURCE}:{row['symbol']}:close:{previous}"]
            row["exit_conditions"] = [{"kind": "price_below", "threshold": "95"}]
        stage = stage_live_plan(source, capsys, now, monkeypatch, review, plan)[
            "stage_hash"
        ]
        if now.date() == DAY.date():
            now += timedelta(seconds=5)
        call(
            source,
            capsys,
            "review-stage",
            stage,
            "--actor",
            "owner",
            "--decision",
            "approve",
            "--rationale",
            "Review the exact simulated proposal.",
        )
        assert call(source, capsys, "resume-stage", stage)["status"] == "sealed"
        return {
            row["proposal"]["symbol"]: UUID(row["proposal"]["proposal_id"])
            for row in plan["actions"]
        }

    now = NOW - timedelta(seconds=10)
    call(source, capsys, "collect-live")
    prior = seal("MSFT")
    broker.lookup_ready = True
    broker.lose_response = False
    with httpx.Client(transport=httpx.MockTransport(broker.request)) as client:
        prepared = paper_portfolio.run(
            client,
            trial,
            ledger,
            "portfolio-prepare",
            lambda: NOW,
            source=path,
            proposal_id=prior["MSFT"],
            day=SESSION.date(),
            limit="102",
            quantity=1,
        )
        exact = approval.model_copy(
            update={"intent_sha256": prepared["approval_digest"]}
        )
        paper_portfolio.run(
            client,
            trial,
            ledger,
            "portfolio-dispatch",
            lambda: NOW,
            approval=exact,
            qualify_standing=True,
        )
        assert broker.portfolio_order is not None
        broker.portfolio_order.update(
            status="filled", filled_qty="1", filled_avg_price="99"
        )
        broker.cash = "99750.70"
        broker.portfolio_positions = [
            {
                "symbol": "MSFT",
                "asset_id": SECOND_ASSET,
                "side": "long",
                "qty": "1",
                "market_value": "100",
                "cost_basis": "99",
            }
        ]
        broker.fills.append(
            {
                "id": "qualified-fill",
                "activity_type": "FILL",
                "side": "buy",
                "order_id": SECOND_ORDER,
                "symbol": "MSFT",
                "qty": "1",
                "price": "99",
                "transaction_time": NOW.isoformat(),
            }
        )
        qualification = paper_portfolio.run(
            client, trial, ledger, "portfolio-status", lambda: NOW
        )
        assert isinstance(proof := qualification["standing_qualifying_buy_sha256"], str)
        assert qualification["standing_qualifying_book_id"] == str(book_id)
        broker.past = dict(broker.portfolio_order)

    now = ENTRY
    call(source, capsys, "collect-live")
    call(source, capsys, "settle")
    proposals = seal("AAPL", "SPY")
    mandate = paper.StandingMandate(
        decision="approve_30_day_paper_buys_v1",
        account_fingerprint=paper._intent(trial.verified_events()).account_fingerprint,
        prospective_book_id=book_id,
        qualifying_buy_sha256=proof,
        approved_by="owner",
        approved_at=APPROVED,
        owner_reply_sha256="c" * 64,
    )
    broker.at = ENTRY + timedelta(seconds=15)
    return Rehearsal(paper_state, path, ledger, trial, broker, proposals, mandate)


def test_standing_buy_submits_once_and_blocks_second_buy_after_terminal(
    rehearsal: Rehearsal,
) -> None:
    rehearsal.set_mandate(rehearsal.mandate)
    rehearsal.prepare()
    production = rehearsal.source.read_bytes()
    result = rehearsal.run("portfolio-standing-buy")
    assert result["status"] == "submitted" and rehearsal.broker.posts == 2
    recorded = rehearsal.journal.verified_events()[-2]
    assert recorded.event_type == paper.ATTEMPTED
    receipt = paper._object(thaw(recorded.payload)["standing_evidence"])
    assert receipt["price_ceiling"] == "102" and receipt["ask"] == "101.5"
    with pytest.raises(ValueError, match="no unattempted"):
        rehearsal.run("portfolio-standing-buy")
    assert rehearsal.broker.portfolio_order is not None
    rehearsal.broker.portfolio_order.update(status="expired")
    assert rehearsal.run("portfolio-status")["status"] == "reconciled_idle"
    rehearsal.prepare("SPY")
    with pytest.raises(ValueError, match="already has a paper sleeve buy attempt"):
        rehearsal.run("portfolio-standing-buy")
    assert rehearsal.broker.posts == 2
    assert rehearsal.source.read_bytes() == production


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("no-activation", "private owner mandate"),
        ("no-qualified-buy", "reconciled supervised sleeve buy"),
        ("different-book", "reconciled supervised sleeve buy for this book"),
        ("expired", "mandate is inactive"),
        ("expired-before-claim", "mandate is inactive"),
        ("expired-after-claim", "mandate is inactive"),
        ("stale-thesis", "thesis is missing, stale or superseded"),
        ("changed-research", "requires review of changed evidence"),
        ("same-time-research", "requires review of changed evidence"),
        ("changed-price", "ask exceeds the prepared limit"),
        ("stale-quote", "quote is stale"),
        ("pre-seal-quote", "quote is stale"),
        ("late-stale-quote", "quote is stale"),
        ("expired-at-post", "quote expired before submission"),
        ("nonfirm-quote", "regular firm quote"),
        ("reassessment", "price reassessment condition"),
        ("over-reference", "exceeds the cited"),
        ("buying-power", "buying power is below"),
        ("late-buying-power", "buying power is below"),
        ("drawdown", "loss, exposure"),
        ("late-drawdown", "loss, exposure"),
        ("late-position-cap", "loss, exposure"),
        ("stop", "owner stop"),
        ("late-stop", "owner stop"),
        ("source-missing", "prospective ledger became unavailable"),
        ("revoked", "private owner mandate"),
    ],
)
def test_standing_refusals_send_no_post(
    rehearsal: Rehearsal,
    scenario: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if scenario == "stale-thesis":
        rehearsal.broker.at += timedelta(days=1)
    rehearsal.prepare(limit="103" if scenario == "over-reference" else "102")
    if scenario != "no-activation":
        updates: dict[str, Any] = {}
        if scenario == "expired":
            updates["approved_at"] = ENTRY - timedelta(days=30)
        if scenario == "no-qualified-buy":
            updates["qualifying_buy_sha256"] = "a" * 64
        if scenario == "different-book":
            updates["prospective_book_id"] = uuid7()
        rehearsal.set_mandate(rehearsal.mandate.model_copy(update=updates))
    broker = rehearsal.broker
    stop = rehearsal.state / paper.STOP_FILE
    if scenario == "changed-price":
        broker.ask = 103
    if scenario == "stale-quote":
        broker.quote_age = timedelta(seconds=31)
    if scenario == "pre-seal-quote":
        broker.quote_age = timedelta(seconds=12)
    if scenario == "nonfirm-quote":
        broker.condition = "H"
    if scenario == "reassessment":
        broker.bid, broker.ask = 94, 94.5
    if scenario == "buying-power":
        broker.buying_power = "0"
    if scenario == "late-buying-power":
        broker.on_quote = lambda: setattr(broker, "buying_power", "0")

    def reach_drawdown() -> None:
        broker.anchor_mark = "1"
        broker.portfolio_positions[0]["market_value"] = "98.3"

    if scenario == "drawdown":
        reach_drawdown()
    if scenario == "late-drawdown":
        broker.on_quote = reach_drawdown
    if scenario == "late-position-cap":
        broker.on_quote = lambda: setattr(broker, "anchor_mark", "901")
    if scenario == "stop":
        stop.symlink_to(rehearsal.state / "absent-target")
    moved_source = rehearsal.source.with_suffix(".parked-fixture")
    if scenario in {"late-stop", "late-stale-quote", "source-missing"}:
        original = paper._record

        def stop_after_attempt(*args: Any) -> Any:
            event = original(*args)
            if event.event_type == paper.ATTEMPTED:
                if scenario == "late-stop":
                    stop.touch()
                elif scenario == "source-missing":
                    rehearsal.source.rename(moved_source)
                else:
                    broker.at += timedelta(seconds=31)
            return event

        monkeypatch.setattr(paper, "_record", stop_after_attempt)
    if scenario in {"expired-at-post", "expired-before-claim", "expired-after-claim"}:
        read_mandate = paper_standing.load_mandate
        reads = 0

        def advance_after_final_read(*args: Any) -> paper.StandingMandate:
            nonlocal reads
            mandate = read_mandate(*args)
            reads += 1
            if reads == 3 and scenario == "expired-at-post":
                broker.at += timedelta(seconds=30)
            if (reads, scenario) in {
                (2, "expired-before-claim"),
                (3, "expired-after-claim"),
            }:
                broker.at = mandate.approved_at + timedelta(days=30)
            return mandate

        monkeypatch.setattr(paper_standing, "load_mandate", advance_after_final_read)
    if scenario == "revoked":
        broker.on_quote = (rehearsal.state / paper_standing.MANDATE_FILE).unlink
    if scenario in {"changed-research", "same-time-research"}:
        live = SQLiteLedger(rehearsal.source, create_schema=False)
        available = ENTRY if scenario == "same-time-research" else broker.at
        evidence = EvidenceItem(
            evidence_id="fixture:changed:issuer",
            kind="news",
            symbol="AAPL",
            observed_at=available,
            available_at=available,
            summary="New issuer news",
            limitations=("fixture only",),
            source_label="issuer fixture",
        )
        rows = live.verified_events()
        whole._append(
            live,
            rows,
            WHOLE_RESEARCH,
            broker.at,
            {"evidence": [model_json(evidence)], "benchmark": []},
        )
    with pytest.raises(ValueError, match=reason):
        rehearsal.run("portfolio-standing-buy")
    if scenario == "source-missing":
        moved_source.rename(rehearsal.source)
    assert broker.posts == 1
    if scenario in {
        "late-stop",
        "late-buying-power",
        "late-stale-quote",
        "late-drawdown",
        "late-position-cap",
        "source-missing",
        "expired-at-post",
        "expired-after-claim",
    }:
        assert (
            rehearsal.journal.verified_events()[-1].event_type
            == paper.BLOCKED_BEFORE_POST
        )
        assert rehearsal.run("portfolio-status")["status"] == "reconciled_idle"
    if scenario == "expired-before-claim":
        assert rehearsal.journal.verified_events()[-1].event_type == paper.PREPARED
        assert rehearsal.run("portfolio-status")["status"] == "reconciled_idle"


def test_unknown_standing_post_stops_all_retries(rehearsal: Rehearsal) -> None:
    rehearsal.set_mandate(rehearsal.mandate)
    rehearsal.prepare()
    rehearsal.broker.lose_response = True
    with pytest.raises(ValueError, match="submission outcome unconfirmed"):
        rehearsal.run("portfolio-standing-buy")
    assert rehearsal.run("portfolio-status")["status"] == "submission_unknown"
    with pytest.raises(ValueError, match="no unattempted"):
        rehearsal.run("portfolio-standing-buy")
    assert rehearsal.broker.posts == 2

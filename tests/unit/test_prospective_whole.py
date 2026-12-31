"""Exercise the supervised whole-book path through the prospective command."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from drift.manager.models import (
    CENT_BASIS_ALLOCATION,
    REQUIRED_CONTEXT_LIMITATIONS,
    REQUIRED_PACKET_LIMITATIONS,
    BenchmarkPoint,
    EvidenceItem,
    Instrument,
    PortfolioContext,
    ResearchPacket,
    SimulationSession,
)
from drift.memory.recorder import deterministic_memory_uuid7
from drift.prospective.__main__ import main
from drift.prospective.config import MODELS, TRADING_SYMBOLS

START = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
SYMBOLS = TRADING_SYMBOLS


def evidence(
    symbol: str,
    role: str,
    when: datetime,
    *,
    price: str | None = None,
    available: datetime | None = None,
) -> EvidenceItem:
    return EvidenceItem.model_validate(
        {
            "evidence_id": f"fixture:{symbol}:{role}:{when.isoformat()}",
            "kind": "fundamental" if role == "research" else "observation",
            "symbol": symbol,
            "observed_at": when,
            "available_at": available or when,
            "limitations": ("synthetic local input",),
            "summary": f"Synthetic {role} record for {symbol}.",
            "source_label": "synthetic fixture",
            "price": price,
            "price_role": role if price is not None else None,
        }
    )


def packet() -> ResearchPacket:
    sessions = tuple(
        SimulationSession(
            local_date=day.date(),
            opened_at=day,
            closed_at=day.replace(hour=21, minute=0),
        )
        for day in (START + timedelta(days=i) for i in range(4))
    )
    return ResearchPacket(
        instruments=tuple(
            Instrument(
                symbol=symbol,
                security_id=deterministic_memory_uuid7(f"whole-test:{symbol}"),
                name=symbol,
            )
            for symbol in SYMBOLS
        ),
        sessions=sessions,
        evidence=tuple(evidence(symbol, "research", START) for symbol in SYMBOLS),
        portfolio_context=PortfolioContext(
            as_of=START,
            positions=(),
            cash="10000",
            limitations=REQUIRED_CONTEXT_LIMITATIONS,
        ),
        limitations=REQUIRED_PACKET_LIMITATIONS + (CENT_BASIS_ALLOCATION,),
        benchmark=(
            BenchmarkPoint(
                available_at=START - timedelta(hours=1),
                level="100",
                series_kind="sp500_total_return",
                limitations=("synthetic index level",),
            ),
        ),
        settlement_only_dates=(sessions[-1].local_date,),
    )


def call(
    state: Path, capsys: pytest.CaptureFixture[str], operation: str, *args: str
) -> Any:
    code = main(["--state", str(state), "whole", operation, *args])
    output = capsys.readouterr()
    assert code == 0, output.err
    return json.loads(output.out)


def test_whole_book_opens_separately_and_seals_a_cash_hold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    inputs = tmp_path / "packet.json"
    inputs.write_text(packet().model_dump_json())
    assert call(state, capsys, "open", str(inputs))["status"] == "opened"
    now = START + timedelta(minutes=1)
    clock = ("--now", now.isoformat())
    review = call(state, capsys, "context", *clock)
    assert review["context"]["book"]["cash"] == "10000"
    assert review["receipt"]["model_identity"] == MODELS["sol"]
    assert '{"kind":"price_below","threshold":"424"}' in review["instruction"]
    assert "Omit trailing fractional zeros" in review["instruction"]
    proposal = tmp_path / "plan.json"
    proposal.write_text(
        json.dumps(
            {
                "receipt_hash": review["receipt"]["review_hash"],
                "thesis": "Hold cash while comparing the authorized names.",
                "actions": [],
            }
        )
    )
    stage = call(state, capsys, "stage", str(proposal), *clock)
    call(
        state,
        capsys,
        "review-stage",
        stage["stage_hash"],
        "--actor",
        "fixture operator",
        "--decision",
        "approve",
        "--rationale",
        "Reviewed the complete cash book.",
        *clock,
    )
    result = call(state, capsys, "resume-stage", stage["stage_hash"], *clock)
    assert result["status"] == "sealed"
    assert result == call(state, capsys, "resume-stage", stage["stage_hash"], *clock)
    assert call(state, capsys, "settle", *clock)["execution"]["status"] == "idle"


def clock(at: datetime) -> tuple[str, str]:
    return "--now", at.isoformat()


def refuse(
    state: Path, capsys: pytest.CaptureFixture[str], expected: str, *args: str
) -> None:
    assert main(["--state", str(state), "whole", *args]) == 2
    assert expected in capsys.readouterr().err


def open_book(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    inputs = tmp_path / "packet.json"
    inputs.write_text(packet().model_dump_json())
    state = tmp_path / "state"
    assert call(state, capsys, "open", str(inputs))["status"] == "opened"
    return state


def plan_document(review: Any, actions: list[tuple[str, str, int]]) -> dict[str, Any]:
    receipt = review["receipt"]
    return {
        "receipt_hash": receipt["review_hash"],
        "thesis": "Manage the book and its available cash together.",
        "actions": [
            {
                "horizon": "One to three sessions",
                "proposal": {
                    "proposal_id": receipt["proposal_ids"][symbol],
                    "as_of": receipt["as_of"],
                    "action": action,
                    "symbol": symbol,
                    "quantity": quantity,
                    "thesis": f"Reviewed fixture thesis for {symbol}.",
                    "evidence_ids": []
                    if action == "hold"
                    else [evidence(symbol, "research", START).evidence_id],
                    "uncertainty": "Synthetic input with no origin attestation.",
                    "allocation_reasoning": "Allocate after accounting for the fee.",
                    "exit_conditions": [
                        {"kind": "narrative", "text": "Review after the next close."}
                    ],
                    "execution": "simulation",
                    "inference": "native_supervised",
                    "model_identity": receipt["model_identity"],
                },
            }
            for symbol, action, quantity in actions
        ],
    }


def approve(
    state: Path,
    capsys: pytest.CaptureFixture[str],
    at: datetime,
    actions: list[tuple[str, str, int]],
) -> str:
    review = call(state, capsys, "context", *clock(at))
    path = state.parent / "plan.json"
    path.write_text(json.dumps(plan_document(review, actions)))
    stage_hash: str = call(state, capsys, "stage", str(path), *clock(at))["stage_hash"]
    call(
        state,
        capsys,
        "review-stage",
        stage_hash,
        "--actor",
        "fixture operator",
        "--decision",
        "approve",
        "--rationale",
        "Reviewed each action and the exact plan.",
        *clock(at),
    )
    return stage_hash


def ingest(
    state: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    items: tuple[EvidenceItem, ...] = (),
    points: tuple[BenchmarkPoint, ...] = (),
) -> None:
    from drift.manager.models import IngestBatch

    batch = IngestBatch(evidence=items, benchmark=points)
    path = state.parent / "batch.json"
    path.write_text(batch.model_dump_json())
    assert call(state, capsys, "ingest", str(path))["status"] == "ingested"


def test_multiple_fills_rebalance_and_resume_after_interruption(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager import service
    from drift.manager.book import DECISION, FILL, append_manager_event
    from drift.prospective.whole import BOOK

    state = open_book(tmp_path, capsys)
    raw_append = append_manager_event
    keys: list[str] = []

    def interrupt_second(event_type: str) -> Any:
        def interrupted(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("event_type") == event_type:
                keys.append(kwargs["dedup_key"])
                if len(keys) == 2:
                    raise OSError("fixture interruption")
            return raw_append(*args, **kwargs)

        return interrupted

    first = START + timedelta(minutes=1)
    initial = [(name, "buy", 24) for name in ("AAPL", "AMZN", "CAT", "MSFT")]
    stage = approve(state, capsys, first, initial)
    with monkeypatch.context() as patch:
        patch.setattr(service, "append_manager_event", interrupt_second(DECISION))
        refuse(
            state, capsys, "fixture interruption", "resume-stage", stage, *clock(first)
        )
    assert call(state, capsys, "inspect-stage", *clock(first))["applying"]
    refuse(state, capsys, "resume or abort", "settle", *clock(first))
    manager = service.PortfolioManager.recover(state / BOOK)
    from drift.manager.models import IngestBatch

    later = first + timedelta(seconds=10)
    batch = IngestBatch(evidence=(evidence("AAPL", "trade", later, price="100"),))
    with pytest.raises(ValueError, match="resume or abort"):
        manager.ingest(batch)
    with pytest.raises(ValueError, match="resume or abort"):
        manager.mark(later)
    with pytest.raises(ValueError, match="resume or abort"):
        manager.execute_pending(later)
    assert call(state, capsys, "status", *clock(first))["context"]["decisions"] == []
    sealed_at = first + timedelta(minutes=1)
    result = call(state, capsys, "resume-stage", stage, *clock(sealed_at))
    assert len(result["decision_hashes"]) == 4
    assert result == call(state, capsys, "resume-stage", stage, *clock(sealed_at))

    received = sealed_at + timedelta(seconds=30)
    ingest(
        state,
        capsys,
        items=(
            evidence("AAPL", "trade", sealed_at, price="1", available=received),
            evidence("AMZN", "trade", first, price="1", available=received),
        ),
    )
    pending = call(state, capsys, "settle", *clock(received))["execution"]
    assert len(pending["results"]) == 4
    assert {item["status"] for item in pending["results"]} == {"pending"}

    observed = received + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        items=tuple(
            evidence(symbol, "trade", observed, price="100") for symbol, _, _ in initial
        ),
    )
    keys.clear()
    with monkeypatch.context() as patch:
        patch.setattr(service, "append_manager_event", interrupt_second(FILL))
        refuse(state, capsys, "fixture interruption", "settle", *clock(observed))
    initial_cash = call(state, capsys, "status", *clock(observed))["report"]["cash"]
    assert initial_cash == "7599"
    retried = call(state, capsys, "settle", *clock(observed))
    assert len(retried["execution"]["results"]) == 3
    assert retried["report"]["cash"] == "396"
    assert retried["report"]["cumulative_simulation_transaction_costs"] == "4"
    assert (
        call(state, capsys, "settle", *clock(observed))["execution"]["status"] == "idle"
    )

    next_day = first + timedelta(days=1)
    rebalance = approve(
        state,
        capsys,
        next_day,
        [
            ("AAPL", "sell", 10),
            ("AMZN", "sell", 1),
            ("CAT", "hold", 0),
            ("MSFT", "buy", 1),
            ("XOM", "buy", 9),
        ],
    )
    call(state, capsys, "resume-stage", rebalance, *clock(next_day))
    traded = next_day + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        items=tuple(
            evidence(symbol, "trade", traded, price="50" if symbol == "MSFT" else "100")
            for symbol in ("XOM", "MSFT", "AAPL", "AMZN")
        ),
    )
    rebalanced = call(state, capsys, "settle", *clock(traded))
    fills = [x["fill"] for x in rebalanced["execution"]["results"]]
    assert [fill["side"] for fill in fills] == ["sell", "sell", "buy", "buy"]
    assert rebalanced["report"]["cash"] == "542"
    assert rebalanced["report"]["cumulative_simulation_transaction_costs"] == "8"
    assert rebalanced["report"]["net_asset_value"] is None

    market_close = next_day.replace(hour=21, minute=0)
    ingest(
        state,
        capsys,
        items=tuple(
            evidence(symbol, "close", market_close, price="100")
            for symbol in ("AAPL", "AMZN", "CAT", "MSFT", "XOM")
        ),
        points=(
            BenchmarkPoint(
                available_at=market_close,
                session_date=market_close.date(),
                level="101",
                series_kind="sp500_total_return",
                limitations=("synthetic index level",),
            ),
        ),
    )
    assert call(state, capsys, "mark", *clock(market_close))["status"] == "marked"
    final = call(state, capsys, "status", *clock(market_close))
    assert final["report"]["net_asset_value"] == "10042"
    assert final["report"]["benchmark_relative"]["series_kind"] == "sp500_total_return"
    assert final["report"]["benchmark_relative"]["series_change"] == "0.01"
    positions = {row["symbol"]: row["quantity"] for row in final["report"]["positions"]}
    assert positions == {"AAPL": 14, "AMZN": 23, "CAT": 24, "MSFT": 25, "XOM": 9}
    prior = call(state, capsys, "context", *clock(next_day + timedelta(days=1)))[
        "context"
    ]
    assert len(prior["decisions"]) == 9
    assert all(row["horizon"] == "One to three sessions" for row in prior["decisions"])
    assert all(row["exit_conditions"] for row in prior["decisions"])


def test_rejects_incomplete_cross_symbol_and_oversell_plans(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    at = START + timedelta(minutes=1)
    stage = approve(state, capsys, at, [("AAPL", "buy", 2), ("MSFT", "buy", 2)])
    call(state, capsys, "resume-stage", stage, *clock(at))
    now = at + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        items=tuple(
            evidence(symbol, "trade", now, price="100") for symbol in ("AAPL", "MSFT")
        ),
    )
    call(state, capsys, "settle", *clock(now))

    now += timedelta(minutes=1)
    review = call(state, capsys, "context", *clock(now))
    path = state.parent / "plan.json"
    path.write_text(json.dumps(plan_document(review, [("AAPL", "hold", 0)])))
    refuse(state, capsys, "every held position", "stage", str(path), *clock(now))
    forged = plan_document(review, [("AAPL", "sell", 1), ("MSFT", "hold", 0)])
    forged["actions"][0]["proposal"]["evidence_ids"] = [
        evidence("MSFT", "research", START).evidence_id
    ]
    path.write_text(json.dumps(forged))
    refuse(state, capsys, "outside its symbol", "stage", str(path), *clock(now))
    forged["actions"][0]["proposal"]["evidence_ids"] = ["future-evidence"]
    path.write_text(json.dumps(forged))
    refuse(state, capsys, "outside its symbol", "stage", str(path), *clock(now))

    # The valid AAPL sell is recorded first. The oversell keeps both legs unsealed.
    stage = approve(state, capsys, now, [("AAPL", "sell", 1), ("MSFT", "sell", 3)])
    refused = call(state, capsys, "resume-stage", stage, *clock(now))
    assert refused["status"] == "rejected"
    assert "unsafe_oversell" in refused["action"]["reasons"][0]
    assert refused == call(state, capsys, "resume-stage", stage, *clock(now))
    now += timedelta(minutes=1)
    ingest(state, capsys, items=(evidence("AAPL", "trade", now, price="100"),))
    snapshot = call(state, capsys, "settle", *clock(now))
    assert snapshot["execution"]["status"] == "idle"
    assert snapshot["report"]["cash"] == "9598"
    assert len(call(state, capsys, "status", *clock(now))["context"]["decisions"]) == 2
    now += timedelta(minutes=1)
    valid = approve(state, capsys, now, [("AAPL", "hold", 0), ("MSFT", "hold", 0)])
    assert call(state, capsys, "resume-stage", valid, *clock(now))["status"] == "sealed"


def test_later_sale_cannot_fund_earlier_buy_and_missing_leg_expires(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    at = START + timedelta(minutes=1)
    held = ("AAPL", "AMZN", "CAT", "MSFT")
    stage = approve(state, capsys, at, [(symbol, "buy", 24) for symbol in held])
    call(state, capsys, "resume-stage", stage, *clock(at))
    traded = at + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        items=tuple(evidence(symbol, "trade", traded, price="100") for symbol in held),
    )
    call(state, capsys, "settle", *clock(traded))

    at += timedelta(minutes=3)
    stage = approve(
        state,
        capsys,
        at,
        [
            ("AAPL", "sell", 10),
            ("AMZN", "buy", 1),
            ("CAT", "hold", 0),
            ("MSFT", "hold", 0),
            ("XOM", "buy", 4),
            ("JNJ", "buy", 1),
        ],
    )
    call(state, capsys, "resume-stage", stage, *clock(at))
    traded = at + timedelta(minutes=1)
    available = traded + timedelta(seconds=10)
    ingest(
        state,
        capsys,
        items=(
            evidence("XOM", "trade", traded, price="99", available=available),
            evidence("AAPL", "trade", available, price="100"),
            evidence("AMZN", "trade", available, price="101"),
        ),
    )
    settled = call(state, capsys, "settle", *clock(available))
    results = settled["execution"]["results"]
    assert results[0]["reasons"][0].startswith("unsafe_cash")
    assert results[1]["status"] == "filled"
    assert results[2]["reasons"][0].startswith("unsafe_position_limit")
    assert results[3]["status"] == "pending"
    assert settled["report"]["cash"] == "1395"
    assert settled["report"]["cumulative_simulation_transaction_costs"] == "5"

    # A print received later with an earlier observation cannot use the sale's proceeds.
    too_late = available + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        items=(evidence("JNJ", "trade", traded, price="100", available=too_late),),
    )
    assert (
        call(state, capsys, "settle", *clock(too_late))["execution"]["status"]
        == "pending"
    )
    refuse(state, capsys, "settle the previous plan", "context", *clock(too_late))
    after_deadline = at + timedelta(days=2)
    expired = call(state, capsys, "settle", *clock(after_deadline))["execution"]
    assert len(expired["results"]) == 1
    assert expired["results"][0]["reasons"][0].startswith("execution_expired")
    assert (
        call(state, capsys, "settle", *clock(after_deadline))["execution"]["status"]
        == "idle"
    )


def test_benchmark_prefers_complete_eligible_series_and_preserves_cash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = tmp_path / "packet.json"
    opening = packet()
    fallback = BenchmarkPoint(
        available_at=START - timedelta(hours=2),
        level="50",
        series_kind="price_only_substitute",
        limitations=("synthetic price-only series",),
    )
    inputs.write_text(
        opening.model_copy(
            update={"benchmark": (fallback, *opening.benchmark)}
        ).model_dump_json()
    )
    state = tmp_path / "state"
    call(state, capsys, "open", str(inputs))
    at = START + timedelta(minutes=1)
    assert (
        call(state, capsys, "status", *clock(at))["report"]["benchmark_relative"][
            "status"
        ]
        == "unavailable"
    )
    at = START.replace(hour=21, minute=0)
    ingest(
        state,
        capsys,
        points=(
            fallback.model_copy(
                update={"available_at": at, "session_date": at.date(), "level": "55"}
            ),
        ),
    )
    report = call(state, capsys, "status", *clock(at))["report"]
    assert report["cash"] == "10000"
    assert report["exposure"] == "0"
    comparison = report["benchmark_relative"]
    assert comparison["series_kind"] == "price_only_substitute"
    assert "price-only" in comparison["series_label"]
    assert comparison["series_change"] == "0.1"
    assert comparison["portfolio_change"] == "0"
    later = at + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        points=(
            opening.benchmark[0].model_copy(
                update={
                    "available_at": later,
                    "session_date": later.date(),
                    "level": "103",
                }
            ),
        ),
    )
    report = call(state, capsys, "status", *clock(later))["report"]
    comparison = report["benchmark_relative"]
    assert comparison["series_kind"] == "sp500_total_return"
    assert comparison["series_change"] == "0.03"
    assert comparison["portfolio_change"] == "0"


def test_whole_and_v06_state_directories_cannot_be_shared(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    assert main(["--state", str(state), "status", "--role", "observation"]) == 2
    assert "use the whole command" in capsys.readouterr().err
    old = tmp_path / "old"
    (old / "observation").mkdir(parents=True)
    refuse(
        old, capsys, "separate state directory", "open", str(tmp_path / "packet.json")
    )
    assert not (old / ".pilot.lock").exists()


def test_exact_fee_inclusive_cash_boundary_can_reach_full_exposure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    at = START + timedelta(minutes=1)
    held = ("AAPL", "AMZN", "CAT", "MSFT")
    stage = approve(state, capsys, at, [(symbol, "buy", 1) for symbol in held])
    call(state, capsys, "resume-stage", stage, *clock(at))
    now = at + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        items=tuple(evidence(symbol, "trade", now, price="2499") for symbol in held),
    )
    settled = call(state, capsys, "settle", *clock(now))["report"]
    assert settled["cash"] == "0"
    assert settled["cumulative_simulation_transaction_costs"] == "4"
    now = at.replace(hour=21, minute=0)
    ingest(
        state,
        capsys,
        items=tuple(evidence(symbol, "close", now, price="2499") for symbol in held),
    )
    call(state, capsys, "mark", *clock(now))
    report = call(state, capsys, "status", *clock(now))["report"]
    assert report["net_asset_value"] == "9996"
    assert report["exposure"] == "1"


def test_valid_plan_after_manual_abort(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    at = START + timedelta(minutes=1)
    call(state, capsys, "context", *clock(at))
    call(state, capsys, "abort-stage", "--reason", "Reassess the plan.", *clock(at))
    at += timedelta(minutes=1)
    stage = approve(state, capsys, at, [("AAPL", "buy", 1)])
    assert call(state, capsys, "resume-stage", stage, *clock(at))["status"] == "sealed"


@pytest.mark.parametrize("hour", [18, 21])
def test_whole_close_uses_exchange_session_and_receipt_cutoff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hour: int
) -> None:
    original = packet()
    close = START.replace(hour=hour, minute=0)
    sessions = (
        original.sessions[0].model_copy(update={"closed_at": close}),
        *original.sessions[1:],
    )
    path = tmp_path / "packet.json"
    path.write_text(
        original.model_copy(update={"sessions": sessions}).model_dump_json()
    )
    state = tmp_path / "state"
    call(state, capsys, "open", str(path))
    at = START + timedelta(minutes=1)
    stage = approve(state, capsys, at, [("AAPL", "buy", 1)])
    call(state, capsys, "resume-stage", stage, *clock(at))
    traded = at + timedelta(minutes=1)
    ingest(state, capsys, items=(evidence("AAPL", "trade", traded, price="100"),))
    call(state, capsys, "settle", *clock(traded))
    intraday = close - timedelta(minutes=1)
    ingest(state, capsys, items=(evidence("AAPL", "close", intraday, price="200"),))
    assert call(state, capsys, "mark", *clock(close))["status"] == "rejected"
    received = close + timedelta(seconds=1)
    ingest(
        state,
        capsys,
        items=(evidence("AAPL", "close", close, price="102", available=received),),
    )
    assert call(state, capsys, "mark", *clock(received))["status"] == "marked"
    report = call(state, capsys, "status", *clock(received))["report"]
    assert report["net_asset_value"] == "10001"
    assert report["benchmark_relative"]["status"] == "unavailable"
    delayed = close + timedelta(hours=2)
    ingest(
        state,
        capsys,
        points=(
            BenchmarkPoint.model_validate(
                {
                    "available_at": delayed,
                    "session_date": close.date(),
                    "level": "101",
                    "series_kind": "sp500_total_return",
                    "limitations": ("fixture",),
                }
            ),
        ),
    )
    report = call(state, capsys, "status", *clock(delayed))["report"]
    assert report["benchmark_relative"]["status"] == "available"
    assert report["benchmark_relative"]["end_session"] == close.date().isoformat()
    next_open = sessions[1].opened_at
    assert (
        call(state, capsys, "status", *clock(next_open))["report"][
            "benchmark_relative"
        ]["status"]
        == "unavailable"
    )


def test_whole_outcome_keeps_settlement_evidence_and_reasons(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    at = START + timedelta(minutes=1)
    stage = approve(state, capsys, at, [("AAPL", "buy", 1), ("MSFT", "buy", 30)])
    assert call(state, capsys, "resume-stage", stage, *clock(at))["status"] == "sealed"
    traded = at + timedelta(minutes=1)
    items = tuple(
        evidence(symbol, "trade", traded, price="100") for symbol in ("AAPL", "MSFT")
    )
    ingest(state, capsys, items=items)
    call(state, capsys, "settle", *clock(traded))
    rows = {
        row["symbol"]: row
        for row in call(state, capsys, "status", *clock(traded))["context"]["decisions"]
    }
    for item in items:
        row = rows[item.symbol]
        assert row["settlement_price_evidence_id"] == item.evidence_id
        assert row["settlement_reasons"] != row["reasons"]
    assert rows["AAPL"]["settlement_status"] == "filled"
    assert rows["MSFT"]["settlement_status"] == "rejected"


def test_whole_settles_after_close_with_regular_session_print_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = open_book(tmp_path, capsys)
    close = packet().sessions[0].closed_at
    decided = close - timedelta(minutes=1)
    stage = approve(state, capsys, decided, [("AAPL", "buy", 1), ("MSFT", "buy", 1)])
    call(state, capsys, "resume-stage", stage, *clock(decided))
    received = close + timedelta(seconds=2)
    regular = evidence(
        "AAPL", "trade", close - timedelta(seconds=1), price="100", available=received
    )
    extended = evidence(
        "MSFT", "trade", close + timedelta(seconds=1), price="110", available=received
    )
    ingest(state, capsys, items=(regular, extended))
    snapshot = call(state, capsys, "settle", *clock(received))
    assert snapshot["report"]["cash"] == "9899"
    assert snapshot["report"]["positions"][0]["symbol"] == "AAPL"
    assert [row["status"] for row in snapshot["execution"]["results"]] == [
        "filled",
        "pending",
    ]


def alpaca_evidence(
    symbol: str, stamp: str, available: datetime, *, price: str = "100"
) -> EvidenceItem:
    return evidence(
        symbol, "trade", datetime.fromisoformat(stamp), price=price, available=available
    ).model_copy(update={"evidence_id": f"alpaca-trades-v2-iex:{symbol}:{stamp}:V:1"})


@pytest.mark.parametrize("same_nanosecond", [False, True])
def test_whole_sale_funds_buy_only_at_true_source_time_tie(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], same_nanosecond: bool
) -> None:
    state = open_book(tmp_path, capsys)
    held = ("AAPL", "AMZN", "CAT", "MSFT")
    at = START + timedelta(minutes=1)
    stage = approve(state, capsys, at, [(symbol, "buy", 24) for symbol in held])
    call(state, capsys, "resume-stage", stage, *clock(at))
    traded = at + timedelta(minutes=1)
    ingest(
        state,
        capsys,
        items=tuple(evidence(symbol, "trade", traded, price="100") for symbol in held),
    )
    assert call(state, capsys, "settle", *clock(traded))["report"]["cash"] == "396"

    at += timedelta(minutes=3)
    stage = approve(
        state,
        capsys,
        at,
        [("AAPL", "sell", 10), ("XOM", "buy", 4)]
        + [(symbol, "hold", 0) for symbol in held[1:]],
    )
    call(state, capsys, "resume-stage", stage, *clock(at))
    receipt = at + timedelta(minutes=2)
    buy_stamp = "2026-12-01T14:35:00.123456001Z"
    sale_stamp = buy_stamp if same_nanosecond else "2026-12-01T14:35:00.123456999Z"
    buy = alpaca_evidence("XOM", buy_stamp, receipt, price="99")
    sale = alpaca_evidence("AAPL", sale_stamp, receipt)
    ingest(state, capsys, items=(sale, buy))

    settled = call(state, capsys, "settle", *clock(receipt))
    assert settled["report"]["cash"] == ("998" if same_nanosecond else "1395")
    statuses = [row["status"] for row in settled["execution"]["results"]]
    assert statuses == (
        ["filled", "filled"] if same_nanosecond else ["rejected", "filled"]
    )
    replayed = call(state, capsys, "settle", *clock(receipt))
    assert replayed["execution"]["status"] == "idle"
    assert replayed["report"] == settled["report"]
    context = call(state, capsys, "status", *clock(receipt))["context"]
    retained = {row.get("settlement_price_evidence_id") for row in context["decisions"]}
    assert {buy.evidence_id, sale.evidence_id} <= retained


@pytest.mark.parametrize("next_session", [False, True])
def test_whole_late_settlement_respects_trade_and_receipt_deadlines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], next_session: bool
) -> None:
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import FILL
    from drift.prospective.whole import BOOK

    state = open_book(tmp_path, capsys)
    decided = START + timedelta(minutes=1)
    stage = approve(
        state,
        capsys,
        decided,
        [
            (symbol, "buy", 1)
            for symbol in ("AAPL", "AMZN", "CAT", "MSFT", "JNJ", "XOM", "JPM")
        ],
    )
    call(state, capsys, "resume-stage", stage, *clock(decided))
    early = decided + timedelta(minutes=1)
    ingest(state, capsys, items=(evidence("AAPL", "trade", early, price="100"),))
    assert call(state, capsys, "settle", *clock(early))["report"]["cash"] == "9899"

    deadline = packet().sessions[1].closed_at
    timely = evidence("AMZN", "trade", deadline, price="102")
    canceled = alpaca_evidence("CAT", "2026-12-02T20:59:59.000000001Z", deadline)
    jpm = evidence("JPM", "trade", deadline, price="100")
    ingest(state, capsys, items=(timely, canceled, jpm))

    late = deadline + timedelta(seconds=1)
    notice = evidence("CAT", "research", late).model_copy(
        update={
            "evidence_id": f"alpaca:trade-invalid:{canceled.evidence_id}:canceled",
            "source_label": "alpaca-trade-invalidation",
            "kind": "news",
        }
    )
    split = evidence("JPM", "research", late).model_copy(
        update={
            "evidence_id": f"alpaca:split:JPM:{deadline.date()}",
            "source_label": "alpaca-corporate-action",
            "kind": "news",
        }
    )
    ingest(
        state,
        capsys,
        items=(
            notice,
            split,
            evidence("MSFT", "trade", deadline, price="100", available=late),
        ),
    )
    # XOM's observation time exceeds this leg's deadline, even in a later session.
    after = (packet().sessions[2].opened_at if next_session else late) + timedelta(
        seconds=1
    )
    ingest(state, capsys, items=(evidence("XOM", "trade", after, price="100"),))
    outcome = call(state, capsys, "settle", *clock(after))
    assert outcome["report"]["cash"] == "9796"
    assert [row["status"] for row in outcome["execution"]["results"]] == [
        "filled",
        *(["rejected"] * 5),
    ]
    context = call(state, capsys, "status", *clock(after))["context"]
    legs = {row["symbol"]: row for row in context["decisions"]}
    assert legs["AMZN"]["settlement_price_evidence_id"] == timely.evidence_id
    for symbol in ("CAT", "JNJ", "JPM", "MSFT", "XOM"):
        assert legs[symbol]["settlement_reasons"][0].startswith("execution_expired")
    ledger = SQLiteLedger.open_existing(state / BOOK)
    fills = [event for event in ledger.verified_events() if event.event_type == FILL]
    assert [event.timestamp for event in fills] == [early, *([after] * 6)]
    assert call(state, capsys, "settle", *clock(after))["execution"]["status"] == "idle"
    assert [
        event for event in ledger.verified_events() if event.event_type == FILL
    ] == fills


@pytest.mark.parametrize("kind", ["split", "invalidation"])
def test_whole_context_invalidates_unadjusted_split_and_invalidated_execution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    from drift.manager.service import PortfolioManager
    from drift.prospective.whole import BOOK

    state = open_book(tmp_path, capsys)
    decided = START + timedelta(minutes=1)
    stage = approve(state, capsys, decided, [("AAPL", "buy", 1)])
    call(state, capsys, "resume-stage", stage, *clock(decided))
    traded = decided + timedelta(minutes=1)
    trade = alpaca_evidence("AAPL", traded.isoformat().replace("+00:00", "Z"), traded)
    close_at = packet().sessions[0].closed_at
    ingest(state, capsys, items=(trade,))
    ingest(state, capsys, items=(evidence("AAPL", "close", close_at, price="102"),))
    assert call(state, capsys, "settle", *clock(close_at))["report"]["cash"] == "9899"
    manager = PortfolioManager.recover(state / BOOK)
    mark_result = manager.mark(close_at)
    assert isinstance(mark_result, dict) and mark_result["status"] == "marked", (
        mark_result
    )
    marked = manager.context(close_at)
    assert isinstance(marked, dict) and isinstance(marked["book"], dict)
    assert marked["book"]["marked"] is True
    assert marked["book"]["valuation"] == "marked"

    notice_at = packet().sessions[1].opened_at
    notice = (
        evidence("AAPL", "research", notice_at).model_copy(
            update={
                "evidence_id": f"alpaca:split:AAPL:{notice_at.date()}",
                "source_label": "alpaca-corporate-action",
                "kind": "news",
            }
        )
        if kind == "split"
        else evidence("AAPL", "research", notice_at).model_copy(
            update={
                "evidence_id": f"alpaca:trade-invalid:{trade.evidence_id}:canceled",
                "source_label": "alpaca-trade-invalidation",
                "kind": "news",
            }
        )
    )
    ingest(state, capsys, items=(notice,))
    invalidated = PortfolioManager.recover(state / BOOK).context(notice_at)
    assert isinstance(invalidated, dict) and isinstance(invalidated["book"], dict)
    book = invalidated["book"]
    assert book["marked"] is False
    assert book["valuation"] == "unavailable"
    assert book["net_asset_value"] is None
    expected = "unadjusted split affects AAPL" if kind == "split" else "invalidated"
    assert expected in str(book["valuation_reason"])


def test_whole_context_prunes_only_stale_nondurable_news(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.service import PortfolioManager
    from drift.prospective import whole
    from drift.prospective.whole import BOOK

    state = open_book(tmp_path, capsys)
    now = START + timedelta(days=20)
    stale_at = now - timedelta(hours=400)
    fresh_at = now - timedelta(hours=2)
    stale_items = (
        EvidenceItem.model_validate(
            {
                "evidence_id": "news:AAPL:stale",
                "kind": "news",
                "symbol": "AAPL",
                "observed_at": stale_at,
                "available_at": stale_at,
                "limitations": ("headline",),
                "summary": "Expired RSS headline",
                "source_label": "yahoo-rss",
            }
        ),
        EvidenceItem.model_validate(
            {
                "evidence_id": "sec:filing:0001-26-000001",
                "kind": "news",
                "symbol": "AAPL",
                "observed_at": stale_at,
                "available_at": stale_at,
                "limitations": ("sec",),
                "summary": "8-K filing",
                "source_label": "sec-submissions",
            }
        ),
        EvidenceItem.model_validate(
            {
                "evidence_id": "alpaca:split:AAPL:2026-12-02",
                "kind": "news",
                "symbol": "AAPL",
                "observed_at": stale_at,
                "available_at": stale_at,
                "limitations": ("split",),
                "summary": "Split notice",
                "source_label": "alpaca-corporate-action",
            }
        ),
        EvidenceItem.model_validate(
            {
                "evidence_id": "alpaca:trade-invalid:fake:canceled",
                "kind": "news",
                "symbol": "AAPL",
                "observed_at": stale_at,
                "available_at": stale_at,
                "limitations": ("invalid",),
                "summary": "Invalidation notice",
                "source_label": "alpaca-trade-invalidation",
            }
        ),
        EvidenceItem.model_validate(
            {
                "evidence_id": "sec:fact:AAPL:old",
                "kind": "fundamental",
                "symbol": "AAPL",
                "observed_at": stale_at,
                "available_at": stale_at,
                "limitations": ("sec fact",),
                "summary": "Revenues 100",
                "source_label": "sec-companyfacts-pilot",
            }
        ),
        EvidenceItem.model_validate(
            {
                "evidence_id": "fixture:AAPL:close:old",
                "kind": "observation",
                "symbol": "AAPL",
                "observed_at": stale_at,
                "available_at": stale_at,
                "limitations": ("close",),
                "summary": "Old close",
                "source_label": "alpaca-bars-v2-iex-raw",
                "price": "100",
                "price_role": "close",
            }
        ),
    )
    fresh_items = (
        EvidenceItem.model_validate(
            {
                "evidence_id": "news:AAPL:fresh",
                "kind": "news",
                "symbol": "AAPL",
                "observed_at": fresh_at,
                "available_at": fresh_at,
                "limitations": ("headline",),
                "summary": "Fresh RSS headline",
                "source_label": "yahoo-rss",
            }
        ),
    )
    ingest(state, capsys, items=stale_items)
    ingest(state, capsys, items=fresh_items)
    ledger = SQLiteLedger.open_existing(state / BOOK)
    events = ledger.verified_events()
    ctx = whole._context(PortfolioManager(ledger), events, now)
    assert ctx["omitted_stale_news_count"] == 1
    assert isinstance(ctx["evidence"], list)
    ids = {row["evidence_id"] for row in ctx["evidence"] if isinstance(row, dict)}
    assert "news:AAPL:stale" not in ids
    for kept in (
        "news:AAPL:fresh",
        "sec:filing:0001-26-000001",
        "alpaca:split:AAPL:2026-12-02",
        "alpaca:trade-invalid:fake:canceled",
        "sec:fact:AAPL:old",
        "fixture:AAPL:close:old",
    ):
        assert kept in ids

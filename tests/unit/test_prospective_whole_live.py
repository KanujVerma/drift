"""Drive the whole live CLI with controlled wall time and source responses."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid7

import pytest
from test_prospective_whole import START, call, plan_document, refuse
from test_prospective_window import _nyse_html

from drift.historical import sources
from drift.historical.sources import TimedPriceBar
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    PROSPECTIVE_SEAL,
    PROSPECTIVE_STAGE,
    WHOLE_MARKET,
    identity_hash,
    packet_through,
    thaw,
)
from drift.manager.service import PortfolioManager
from drift.prospective import (
    __main__,
    collect,
    native_plan,
    whole,
    whole_market,
    window,
)
from drift.prospective.collect import Bar, Collection, Trade, TradeInvalidation
from drift.prospective.config import TRADING_SYMBOLS
from drift.prospective.trade_identity import canonical_trade_id
from drift.prospective.whole import BOOK, PortfolioPlan

PRIOR = START - timedelta(days=1)
CLOSE = START.replace(hour=21, minute=0)
SOURCE = "alpaca-bars-v2-iex-raw"
TRADE_SOURCE = "alpaca-trades-v2-iex"


def market(now: datetime, *, closed: bool = False) -> Collection:
    observed = START if closed else PRIOR
    return Collection(
        collected_at=now,
        bars=tuple(
            Bar(
                symbol=symbol,
                observed_at=observed,
                open_price="100",
                close_price="102",
                fetched_at=now - timedelta(seconds=3),
                source_label=SOURCE,
                covered_until=now - timedelta(seconds=4),
            )
            for symbol in TRADING_SYMBOLS
        ),
        filings=(),
        facts=(),
        headlines=(),
        benchmark_level="101" if closed else "100",
        benchmark_kind="sp500_total_return",
        benchmark_limitation="fixture data",
        benchmark_fetched_at=now,
        benchmark_session_date=observed.date(),
        gaps=("SIP HTTP 403", "SPY companyfacts unavailable"),
        sources=(SOURCE, "benchmark:sp500_total_return"),
        corporate_actions_complete=True,
        corporate_actions_received_at=now - timedelta(seconds=1),
    )


def write_inline_trace(
    path: Path, thread: dict[str, Any], prompt: str, answer: str
) -> str:
    turn = thread["turns"][0]
    turn_id = turn["id"]
    rows = [
        (
            "session_meta",
            {"id": thread["id"], "model_provider": thread["modelProvider"]},
        ),
        ("event_msg", {"type": "task_started", "turn_id": turn_id}),
        (
            "turn_context",
            {"turn_id": turn_id, "model": thread["model"], "effort": "xhigh"},
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "phase": "final_answer",
                "content": [{"type": "output_text", "text": answer}],
            },
        ),
        (
            "event_msg",
            {"type": "task_complete", "turn_id": turn_id, "last_agent_message": answer},
        ),
    ]
    raw = "".join(
        json.dumps({"type": kind, "payload": payload}) + "\n" for kind, payload in rows
    ).encode()
    path.write_bytes(raw)
    thread["path"] = str(path)
    return hashlib.sha256(raw).hexdigest()


def test_identical_claim_race_does_not_grant_a_second_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = uuid7()
    args = (tmp_path, START.date(), "a" * 64, session_id, b"prompt", START)
    assert native_plan.claim_turn(*args)["status"] == "claimed"
    monkeypatch.setattr(native_plan, "load_claim", lambda *_: None)
    assert native_plan.claim_turn(*args)["status"] == "already_claimed"


@pytest.mark.parametrize("model_provider", ["openai", "openai_token_sharing"])
def test_source_verified_live_cli_with_native_evidence_and_restart(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    model_provider: str,
) -> None:
    now = PRIOR.replace(hour=22)
    current = market(now)
    requests: list[dict[str, Any]] = []

    def fetch(**kwargs: Any) -> Collection:
        requests.append(kwargs)
        return current

    monkeypatch.setattr(window, "_clock", lambda: now)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), now))
    monkeypatch.setattr(whole_market, "_clock", lambda: now)
    monkeypatch.setattr(whole_market, "collect_live", fetch)
    monkeypatch.setattr(__main__, "_moment", lambda _: now)

    state = tmp_path / "live"
    opened_at = call(
        state, capsys, "configure-live", "--start", START.date().isoformat()
    )
    assert datetime.fromisoformat(opened_at["open_at"]) == START
    assert call(state, capsys, "prepare-live")["status"] == "prepared"
    assert call(state, capsys, "prepare-live")["status"] == "already_prepared"
    assert len(requests) == 1
    refuse(state, capsys, "first session", "open-live")
    now = START + timedelta(minutes=1)
    opened = call(state, capsys, "open-live")
    assert datetime.fromisoformat(opened["opened_at"]) == now
    assert call(state, capsys, "open-live")["opened_at"] == opened["opened_at"]
    refuse(state, capsys, "wall clock", "context", "--now", now.isoformat())
    refuse(state, capsys, "corporate-action coverage", "context")

    now += timedelta(minutes=1)
    current = market(now)
    assert call(state, capsys, "collect-live")["market"]["gaps"] == list(current.gaps)
    assert requests[-1]["preferred_feed"] == "iex"
    assert call(state, capsys, "screen")["status"] == "screening"

    native_path = tmp_path / "research.json"
    url = "https://www.sec.gov/Archives/example"
    native_runtime = {
        "engine": "codex",
        "model": "gpt-6.2-sol",
        "reasoning_effort": "xhigh",
        "session_id": "fixture-native-session",
        "trace_sha256": "a" * 64,
    }
    native: dict[str, Any] = {
        "vetted_by": "fixture operator",
        "rationale": "Verified the original release.",
        "items": [
            {
                "symbol": "AAPL",
                "kind": "fundamental",
                "canonical_url": url,
                "observed_at": (now - timedelta(minutes=5)).isoformat(),
                "received_at": (now + timedelta(seconds=1)).isoformat(),
                "summary": "Synthetic issuer release for the regression.",
                "limitations": [
                    "Synthetic fixture. No independently observed issuer filing."
                ],
            }
        ],
        "runtime": {
            **native_runtime,
            "completed_at": (now + timedelta(seconds=2)).isoformat(),
        },
    }
    native_path.write_text(json.dumps(native))
    refuse(state, capsys, "completed within", "ingest-research", str(native_path))
    now += timedelta(seconds=3)
    invalid = {**native["items"][0], "canonical_url": url + "#section"}
    native_path.write_text(json.dumps({**native, "items": [invalid]}))
    refuse(state, capsys, "canonical public HTTPS", "ingest-research", str(native_path))
    native_path.write_text(json.dumps(native))
    evidence_receipt = call(state, capsys, "ingest-research", str(native_path))
    assert (
        call(state, capsys, "ingest-research", str(native_path))["status"]
        == "duplicate"
    )

    now += timedelta(seconds=1)
    review = call(state, capsys, "context")
    assert "Omit trailing fractional zeros" not in review["instruction"]
    assert (
        review["context"]["research_receipts"][0]["event_hash"]
        == evidence_receipt["event_hash"]
    )
    research = next(
        row for row in review["context"]["evidence"] if row.get("source_url") == url
    )
    assert datetime.fromisoformat(research["available_at"]) == now - timedelta(
        seconds=1
    )
    plan = plan_document(review, [("AAPL", "buy", 1)])
    plan["actions"][0]["proposal"]["evidence_ids"] = [research["evidence_id"]]
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan))
    now += timedelta(seconds=1)
    assert call(state, capsys, "context")["receipt"] == review["receipt"]
    refuse(state, capsys, "runtime receipt", "stage", str(plan_file))

    runtime = {
        **native_runtime,
        "completed_at": now.isoformat(),
        "receipt_hash": review["receipt"]["review_hash"],
        "plan_sha256": "b" * 64,
    }
    runtime_file = tmp_path / "runtime.json"
    runtime_file.write_text(json.dumps(runtime))
    refuse(
        state,
        capsys,
        "bind this exact",
        "stage",
        str(plan_file),
        "--runtime",
        str(runtime_file),
    )
    runtime["plan_sha256"] = identity_hash(
        PortfolioPlan.model_validate_json(plan_file.read_bytes())
    )
    session_id = uuid7()
    runtime["session_id"] = str(session_id)
    runtime_file.write_text(json.dumps(runtime))
    refuse(
        state,
        capsys,
        "previously claimed native turn",
        "stage",
        str(plan_file),
        "--runtime",
        str(runtime_file),
    )
    prompt = tmp_path / "prompt.txt"
    prompt.write_text(
        "Use this review.\n" + json.dumps(review, indent=2, sort_keys=True) + "\n"
    )
    claim_args: tuple[str, ...] = ("claim-turn", str(session_id), str(prompt))
    other_provider = "openai_token_sharing" if model_provider == "openai" else "openai"
    if model_provider == "openai_token_sharing":
        claim_args += ("--model-provider", model_provider)
    claimed = call(state, capsys, *claim_args)
    assert claimed["status"] == "claimed"
    if model_provider == "openai":
        assert "model_provider" not in claimed["claim"]
    else:
        assert claimed["claim"]["model_provider"] == model_provider
    assert call(state, capsys, *claim_args)["status"] == "already_claimed"
    refuse(state, capsys, "already claimed", "claim-turn", str(uuid7()), str(prompt))
    refuse(
        state,
        capsys,
        "already claimed",
        "claim-turn",
        str(session_id),
        str(prompt),
        "--model-provider",
        other_provider,
    )

    thread: dict[str, Any] = {
        "id": str(session_id),
        "model": "gpt-6.2-sol",
        "modelProvider": model_provider,
        "reasoningEffort": "xhigh",
        "turns": [],
    }
    reads = []

    def read_native(requested: Any) -> dict[str, Any]:
        reads.append(requested)
        return thread

    monkeypatch.setattr(native_plan, "_thread_read", read_native)
    day = now.date().isoformat()
    claim = native_plan.load_claim(state, now.date())
    assert claim is not None
    retained_reply = state / f"plan-reply-{day}.json"
    retained_reply.write_text(
        native_plan.TurnReply(
            claim=claim,
            turn_id=uuid7(),
            started_at=now - timedelta(days=1),
            completed_at=now,
            answer=plan_file.read_text(),
        ).model_dump_json()
    )
    refuse(state, capsys, "sole turn", "recover-turn", day)
    retained_reply.unlink()
    turn_id = str(uuid7())
    answer = plan_file.read_text()
    thread["turns"] = [
        {
            "id": turn_id,
            "status": "completed",
            "startedAt": int(now.timestamp()),
            "completedAt": int(now.timestamp()),
            "itemsView": "full",
            "items": [
                {
                    "type": "userMessage",
                    "content": [{"type": "text", "text": prompt.read_text()}],
                },
                {"type": "agentMessage", "phase": "final_answer", "text": answer},
            ],
        }
    ]
    trace = write_inline_trace(
        state / "test-trace.jsonl", thread, prompt.read_text(), answer
    )
    runtime["trace_sha256"] = trace
    runtime_file.write_text(json.dumps(runtime))
    thread["modelProvider"] = other_provider
    refuse(state, capsys, "sole turn", "recover-turn", day)
    assert not retained_reply.exists()
    thread["modelProvider"] = model_provider
    with monkeypatch.context() as failed:
        failed_turn = {
            **thread["turns"][0],
            "status": "failed",
            "error": {"message": "You have reached the plan usage limit"},
            "items": thread["turns"][0]["items"][:1],
        }
        failed.setitem(thread, "turns", [failed_turn])
        refuse(state, capsys, "original native turn is unresolved", "recover-turn", day)
        refuse(
            state,
            capsys,
            "original native turn is unresolved",
            "stage",
            str(plan_file),
            "--runtime",
            str(runtime_file),
        )
        assert not retained_reply.exists()
        assert call(state, capsys, "inspect-stage")["stage_hash"] is None
        assert call(state, capsys, *claim_args)["status"] == "already_claimed"
    recovered = call(state, capsys, "recover-turn", day)
    assert (recovered["turn_id"], recovered["answer"]) == (turn_id, answer)
    assert call(state, capsys, "recover-turn", day) == recovered
    assert reads == [session_id] * 6
    recovery = native_plan.recover_reply
    with monkeypatch.context() as late:
        late.setattr(
            native_plan,
            "recover_reply",
            lambda *args: recovery(*args).model_copy(
                update={"started_at": now.replace(hour=16, minute=10)}
            ),
        )
        refuse(
            state,
            capsys,
            "started after",
            "stage",
            str(plan_file),
            "--runtime",
            str(runtime_file),
        )
    plan_file.write_text(answer + "\n")
    refuse(
        state,
        capsys,
        "differs from the original",
        "stage",
        str(plan_file),
        "--runtime",
        str(runtime_file),
    )
    plan_file.write_text(answer)
    with monkeypatch.context() as prior_release:
        if model_provider == "openai":
            original_append = whole._append

            def record_legacy_stage(*args: Any) -> Any:
                if args[2] == PROSPECTIVE_STAGE:
                    body = args[4]
                    body["native_reply_sha256"] = identity_hash(
                        native_plan.TurnReply.model_validate_json(
                            json.dumps(recovered)
                        ).model_copy(update={"trace_sha256": None})
                    )
                    body["native_runtime"]["trace_sha256"] = "a" * 64
                return original_append(*args)

            prior_release.setattr(whole, "_append", record_legacy_stage)
        stage = call(
            state, capsys, "stage", str(plan_file), "--runtime", str(runtime_file)
        )["stage_hash"]
    inspected = call(state, capsys, "inspect-stage")["stage"]
    assert inspected["native_runtime"]["trace_sha256"] == (
        "a" * 64 if model_provider == "openai" else trace
    )
    assert inspected["native_turn_id"] == turn_id
    expected_reply = native_plan.TurnReply.model_validate_json(json.dumps(recovered))
    if model_provider == "openai":
        expected_reply = expected_reply.model_copy(update={"trace_sha256": None})
    assert inspected["native_reply_sha256"] == identity_hash(expected_reply)
    if model_provider == "openai":
        args = ("stage", str(plan_file), "--runtime", str(runtime_file))
        assert call(state, capsys, *args)["stage_hash"] == stage
        runtime_file.write_text(json.dumps({**runtime, "trace_sha256": "a" * 64}))
        assert call(state, capsys, *args)["stage_hash"] == stage
    now += timedelta(seconds=1)
    call(
        state,
        capsys,
        "review-stage",
        stage,
        "--actor",
        "operator",
        "--decision",
        "approve",
        "--rationale",
        "Reviewed exact plan and source.",
    )
    sealed = call(state, capsys, "resume-stage", stage)
    assert sealed["status"] == "sealed"
    assert call(state, capsys, "resume-stage", stage) == sealed
    refuse(state, capsys, "already sealed on this decision date", "context")
    seal_time = datetime.fromisoformat(sealed["sealed_at"])

    now = seal_time + timedelta(seconds=10)
    traded = seal_time + timedelta(seconds=2)
    identity = (
        f"{TRADE_SOURCE}:AAPL:{traded.strftime('%Y-%m-%dT%H:%M:%S.000000000Z')}:V:17"
    )
    trades = (
        Trade(
            "AAPL", traded, now - timedelta(seconds=2), "100", TRADE_SOURCE, identity
        ),
    )
    current = replace(market(now), trades=trades, corporate_actions_complete=False)
    collected = call(state, capsys, "collect-live")
    (request,) = requests[-1]["trade_requests"]
    assert (request.symbol, request.sealed_at, request.action) == (
        "AAPL",
        seal_time,
        "buy",
    )
    assert collected["new_evidence"] == 1
    assert (
        call(state, capsys, "settle")["execution"]["status"]
        == "corporate_actions_unavailable"
    )
    now += timedelta(minutes=1)
    current = replace(market(now), trades=trades)
    assert call(state, capsys, "collect-live")["new_evidence"] == 0
    assert call(state, capsys, "settle")["report"]["cash"] == "9899"
    assert PortfolioManager.recover(state / BOOK)
    with pytest.raises(ValueError, match="live book writes"):
        PortfolioManager.recover(state / BOOK).mark(now)

    now = CLOSE - timedelta(hours=3)
    refuse(state, capsys, "decision cutoff", "context")
    assert call(state, capsys, "screen")["status"] == "screening"
    assert call(state, capsys, "resume-stage", stage) == sealed

    now = CLOSE + timedelta(minutes=5)
    current = market(now, closed=True)
    assert call(state, capsys, "collect-live")["new_benchmark_points"] == 1
    assert call(state, capsys, "mark")["status"] == "marked"
    report = call(state, capsys, "status")["report"]
    assert report["net_asset_value"] == "10001"
    assert report["benchmark_relative"]["end_session"] == CLOSE.date().isoformat()

    now += timedelta(minutes=1)
    current = replace(
        market(now, closed=True),
        trade_invalidations=(
            TradeInvalidation(
                "AAPL", identity, now - timedelta(seconds=2), "incorrect"
            ),
        ),
    )
    assert call(state, capsys, "collect-live")["new_benchmark_points"] == 0
    assert requests[-1]["excluded_trades"] == frozenset({identity})
    assert (
        call(state, capsys, "status")["report"]["valuation_reason"]
        == "an executed trade was later invalidated"
    )
    events = SQLiteLedger.open_existing(state / BOOK).verified_events()
    assert len([event for event in events if event.event_type == WHOLE_MARKET]) == 5
    assert any(
        item.source_label == "alpaca-trade-invalidation"
        for item in packet_through(events).evidence
    )
    assert thaw(events[0].payload)["packet_hash"]


def test_live_benchmark_retains_source_close_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received = CLOSE + timedelta(seconds=1)
    last_published = CLOSE - timedelta(seconds=1)
    payload: dict[str, Any] = {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketTime": int(last_published.timestamp())},
                    "timestamp": [int(day.timestamp()) for day in (PRIOR, START)],
                    "indicators": {
                        "quote": [{"open": [100, 101], "close": [102, 103]}]
                    },
                }
            ],
        }
    }
    monkeypatch.setattr(collect, "_read_json", lambda *_: (payload, None, received))
    value, _, _, _, fetched, session = collect._benchmark_with_session(
        None, require_publisher_close=True
    )
    assert (value, session, fetched) == ("102", PRIOR.date(), received)

    payload["chart"]["result"][0]["meta"]["regularMarketTime"] = int(CLOSE.timestamp())
    value, _, _, _, fetched, session = collect._benchmark_with_session(
        None, require_publisher_close=True
    )
    assert (value, session, fetched) == ("103", CLOSE.date(), received)


def mock_live_sources(
    monkeypatch: pytest.MonkeyPatch,
    clock: Callable[[], datetime],
    *,
    trades: dict[str, list[dict[str, Any]]],
    charts: dict[str, tuple[datetime, int]],
) -> None:
    monkeypatch.setattr(window, "_clock", clock)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), clock()))
    monkeypatch.setattr(whole_market, "_clock", clock)
    monkeypatch.setattr(__main__, "_moment", lambda _: clock())
    monkeypatch.setattr(
        whole_market,
        "collect_live",
        lambda **kwargs: collect.collect_live(clock() - timedelta(seconds=5), **kwargs),
    )
    collect_into = whole_market.collect_into

    def collect_timed(*args: Any) -> dict[str, object]:
        if whole_market._clock is not clock:
            return collect_into(*args)
        # The provider receipts fall between command start and completion.
        finished = clock()
        ticks = iter((finished - timedelta(seconds=5), finished))
        with monkeypatch.context() as collecting:
            collecting.setattr(whole_market, "_clock", lambda: next(ticks))
            return collect_into(*args)

    monkeypatch.setattr(whole_market, "collect_into", collect_timed)

    def bars(
        symbols: tuple[str, ...],
        *_: str,
        corporate_action_receipts: list[datetime],
        **_kwargs: object,
    ) -> tuple[object, ...]:
        received = clock() - timedelta(seconds=3)
        corporate_action_receipts.append(received)
        return (
            "iex",
            tuple(
                TimedPriceBar(
                    symbol, PRIOR.date(), "100", "101", "10", SOURCE, received
                )
                for symbol in symbols
            ),
            (),
            "",
            frozenset(),
        )

    def corporate_actions(
        *_: object, receipts: list[datetime], **_kwargs: object
    ) -> tuple[object, ...]:
        receipts.append(clock() - timedelta(seconds=1))
        return frozenset(), 0, None, ()

    def alpaca(path: str, query: dict[str, str]) -> tuple[object, int, datetime]:
        assert path == "/v2/stocks/trades"
        start, end = [datetime.fromisoformat(query[k]) for k in ("start", "end")]
        symbol = query["symbols"]
        rows = [
            row
            for row in trades.get(symbol, ())
            if start <= datetime.fromisoformat(row["t"]) <= end
        ]
        return (
            {"trades": {symbol: rows}, "next_page_token": None},
            200,
            clock() - timedelta(seconds=2),
        )

    def read_json(url: str, _: datetime | None) -> tuple[object, str | None, datetime]:
        if "/chart/" not in url:
            return None, "fixture gap", clock()
        symbol = "SPY" if "/SPY?" in url else "SP500TR"
        if symbol not in charts:
            return None, "fixture chart unavailable", clock()
        day, level = charts[symbol]
        result = {
            "meta": {
                "regularMarketTime": int(day.replace(hour=21, minute=0).timestamp())
            },
            "timestamp": [int(day.timestamp())],
            "indicators": {"quote": [{"open": [level], "close": [level]}]},
        }
        return {"chart": {"result": [result]}}, None, clock()

    monkeypatch.setattr(sources, "load_alpaca_bars", bars)
    monkeypatch.setattr(sources, "_pilot_corporate_actions", corporate_actions)
    monkeypatch.setattr(sources, "_alpaca_json_timed", alpaca)
    monkeypatch.setattr(collect, "_read_json", read_json)
    monkeypatch.setattr(
        collect, "_read_bytes", lambda *_: (b"", "fixture gap", clock())
    )
    monkeypatch.setattr(collect, "sleep", lambda _: None)


def stage_live_plan(
    state: Path,
    capsys: pytest.CaptureFixture[str],
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    review: Any,
    plan: Any,
) -> Any:
    session_id = str(uuid7())
    turn_id = str(uuid7())
    prompt = json.dumps(review, indent=2, sort_keys=True) + "\n"
    prompt_file = state.parent / "fixture-live-prompt.txt"
    prompt_file.write_text(prompt)
    assert (
        call(state, capsys, "claim-turn", session_id, str(prompt_file))["status"]
        == "claimed"
    )
    answer = json.dumps(plan)
    plan_file = state.parent / "fixture-live-plan.json"
    plan_file.write_text(answer)
    runtime_file = state.parent / "fixture-live-runtime.json"
    stamp = int(now.timestamp())
    transcript = {
        "id": session_id,
        "model": "gpt-6.2-sol",
        "modelProvider": "openai",
        "reasoningEffort": "xhigh",
        "turns": [
            {
                "id": turn_id,
                "status": "completed",
                "itemsView": "full",
                "startedAt": stamp,
                "completedAt": stamp,
                "items": [
                    {
                        "type": "userMessage",
                        "content": [{"type": "text", "text": prompt}],
                    },
                    {"type": "agentMessage", "phase": "final_answer", "text": answer},
                ],
            }
        ],
    }
    trace = write_inline_trace(
        state / f"test-trace-{session_id}.jsonl", transcript, prompt, answer
    )
    runtime_file.write_text(
        json.dumps(
            {
                "engine": "codex",
                "model": "gpt-6.2-sol",
                "reasoning_effort": "xhigh",
                "session_id": session_id,
                "trace_sha256": trace,
                "completed_at": now.isoformat(),
                "receipt_hash": plan["receipt_hash"],
                "plan_sha256": identity_hash(PortfolioPlan.model_validate_json(answer)),
            }
        )
    )
    monkeypatch.setattr(native_plan, "_thread_read", lambda _: transcript)
    return call(state, capsys, "stage", str(plan_file), "--runtime", str(runtime_file))


def seal_live_buys(
    state: Path,
    capsys: pytest.CaptureFixture[str],
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
    *symbols: str,
) -> None:
    review = call(state, capsys, "context")
    plan = plan_document(review, [(symbol, "buy", 1) for symbol in symbols])
    for action in plan["actions"]:
        proposal = action["proposal"]
        proposal["evidence_ids"] = [
            f"{SOURCE}:{proposal['symbol']}:close:{PRIOR.date()}"
        ]
    stage = stage_live_plan(state, capsys, now, monkeypatch, review, plan)
    stage_hash = stage["stage_hash"]
    call(
        state,
        capsys,
        "review-stage",
        stage_hash,
        "--actor",
        "operator",
        "--decision",
        "approve",
        "--rationale",
        "Verified the exact fixture plan.",
    )
    assert call(state, capsys, "resume-stage", stage_hash)["status"] == "sealed"


def test_live_delayed_leg_can_advance_past_an_older_print_and_keep_a_true_tie(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = PRIOR.replace(hour=22)
    trades: dict[str, list[dict[str, Any]]] = {}
    mock_live_sources(
        monkeypatch, lambda: now, trades=trades, charts={"SP500TR": (PRIOR, 100)}
    )
    state = tmp_path / "live"
    call(state, capsys, "configure-live", "--start", START.date().isoformat())
    call(state, capsys, "prepare-live")
    now = START + timedelta(minutes=1)
    call(state, capsys, "open-live")
    now += timedelta(minutes=1)
    call(state, capsys, "collect-live")
    seal_live_buys(state, capsys, now, monkeypatch, "AAPL", "MSFT")

    def row(nanoseconds: str, identity: int, price: int) -> dict[str, Any]:
        return {
            "t": f"2026-12-01T14:35:00.{nanoseconds}Z",
            "p": price,
            "i": identity,
            "s": 100,
            "x": "V",
            "c": ["@"],
        }

    first = row("123456500", 1, 100)
    trades["AAPL"] = [first]
    now = START + timedelta(minutes=6)
    call(state, capsys, "collect-live")
    partial = call(state, capsys, "settle")
    assert partial["report"]["cash"] == "9899"
    assert [r["status"] for r in partial["execution"]["results"]] == [
        "filled",
        "pending",
    ]

    old = row("123455999", 2, 90)
    correction = dict(row("123456000", 8, 91), u="canceled")
    trades["MSFT"] = [
        old,
        correction,
        row("123456001", 9, 92),
        row("123456500", 3, 101),
        row("123456999", 4, 102),
    ]
    ledger = SQLiteLedger.open_existing(state / BOOK)
    assert PortfolioManager.recover(state / BOOK)
    now += timedelta(seconds=20)
    call(state, capsys, "collect-live")
    retained = packet_through(ledger.verified_events())
    assert any(
        item.evidence_id
        == f"alpaca:trade-invalid:{TRADE_SOURCE}:MSFT:{correction['t']}:V:8:canceled"
        for item in retained.evidence
    )
    settled = call(state, capsys, "settle")
    assert settled["report"]["cash"] == "9797"
    assert settled["execution"]["results"][0]["fill"]["price_evidence_id"] == (
        f"{TRADE_SOURCE}:MSFT:2026-12-01T14:35:00.123456500Z:V:3"
    )
    assert call(state, capsys, "settle")["execution"]["status"] == "idle"

    trades["MSFT"].insert(1, dict(old, u="canceled"))
    trades["AAPL"].append(dict(first, u="incorrect"))
    now += timedelta(seconds=20)
    call(state, capsys, "collect-live")
    retained = packet_through(ledger.verified_events())
    assert {
        f"alpaca:trade-invalid:{TRADE_SOURCE}:MSFT:{old['t']}:V:2:canceled",
        f"alpaca:trade-invalid:{TRADE_SOURCE}:AAPL:{first['t']}:V:1:incorrect",
    } <= {item.evidence_id for item in retained.evidence}
    assert call(state, capsys, "status")["report"]["valuation_reason"] == (
        "an executed trade was later invalidated"
    )


@pytest.mark.parametrize("spy_close_arrives", [True, False])
def test_live_spy_opening_compares_only_with_a_received_spy_close(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    spy_close_arrives: bool,
) -> None:
    now = PRIOR.replace(hour=22)
    charts = {"SPY": (PRIOR, 100)}
    mock_live_sources(monkeypatch, lambda: now, trades={}, charts=charts)
    state = tmp_path / "live"
    call(state, capsys, "configure-live", "--start", START.date().isoformat())
    call(state, capsys, "prepare-live")
    opening_bytes = (state / whole_market.CAPTURE).read_bytes()
    now = START + timedelta(minutes=1)
    call(state, capsys, "open-live")

    charts["SP500TR"] = (START, 8000)
    if spy_close_arrives:
        charts["SPY"] = (START, 103)
    now = CLOSE + timedelta(minutes=5)
    call(state, capsys, "collect-live")
    comparison = call(state, capsys, "status")["report"]["benchmark_relative"]
    if spy_close_arrives:
        assert comparison["series_kind"] == "price_only_substitute"
        assert comparison["series_change"] == "0.03"
        assert comparison["baseline_session"] == PRIOR.date().isoformat()
        assert comparison["end_session"] == START.date().isoformat()
        assert datetime.fromisoformat(
            comparison["baseline_available_at"]
        ) == PRIOR.replace(hour=22)
    else:
        assert comparison["status"] == "unavailable"
    assert (state / whole_market.CAPTURE).read_bytes() == opening_bytes


@pytest.mark.parametrize("whole_first", [True, False])
def test_configuration_rechecks_state_kind_after_lock_acquisition(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    whole_first: bool,
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    from drift.prospective import locking

    now = PRIOR.replace(hour=22)
    monkeypatch.setattr(window, "_clock", lambda: now)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), now))
    state = tmp_path / "state"
    base = ["--state", str(state)]
    start = ["--start", START.date().isoformat()]
    live = [*base, "whole", "configure-live", *start]
    legacy = [*base, "configure-window", *start]
    first, second = (live, legacy) if whole_first else (legacy, live)
    lock = locking.pilot_lock

    @contextmanager
    def interleave(path: Path) -> Iterator[None]:
        # The first CLI acquires and releases the lock before the stale precheck
        # in the second CLI would otherwise proceed to initialization.
        with monkeypatch.context() as override:
            override.setattr(locking, "pilot_lock", lock)
            result = __main__.main(first)
            assert result == 0, capsys.readouterr().err
            capsys.readouterr()
        with lock(path):
            yield

    monkeypatch.setattr(locking, "pilot_lock", interleave)
    assert __main__.main(second) == 2
    assert whole_market.configured(state) == whole_first
    assert (state / "window.json").exists() != whole_first


def _open_and_seal_live_aapl(
    state: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    trades: dict[str, list[dict[str, Any]]],
) -> datetime:
    clock = [PRIOR.replace(hour=22)]
    mock_live_sources(
        monkeypatch, lambda: clock[0], trades=trades, charts={"SP500TR": (PRIOR, 100)}
    )
    call(state, capsys, "configure-live", "--start", START.date().isoformat())
    call(state, capsys, "prepare-live")
    clock[0] = START + timedelta(minutes=1)
    call(state, capsys, "open-live")
    clock[0] += timedelta(minutes=1)
    call(state, capsys, "collect-live")
    seal_live_buys(state, capsys, clock[0], monkeypatch, "AAPL")
    return clock[0]


@pytest.mark.parametrize("elapsed_seconds", [1, 3])
def test_live_close_crossing_keeps_only_prints_received_by_deadline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    elapsed_seconds: int,
) -> None:
    now = PRIOR.replace(hour=22)
    trades: dict[str, list[dict[str, Any]]] = {}
    state = tmp_path / "live"
    now = _open_and_seal_live_aapl(state, capsys, monkeypatch, trades)
    mock_live_sources(
        monkeypatch, lambda: now, trades=trades, charts={"SP500TR": (PRIOR, 100)}
    )

    deadline = CLOSE + timedelta(days=1)
    trades["AAPL"] = [
        {
            "t": (deadline - timedelta(seconds=30)).isoformat(),
            "p": 100,
            "i": 1,
            "s": 100,
            "x": "V",
            "c": ["@"],
        }
    ]
    now = deadline + timedelta(seconds=elapsed_seconds)
    with monkeypatch.context() as crossing:
        ticks = iter((deadline, now))
        crossing.setattr(whole_market, "_clock", lambda: next(ticks))
        collected = call(state, capsys, "collect-live")
    timely = elapsed_seconds == 1  # The trade response precedes market receipt by 2s.
    assert collected["new_evidence"] == int(timely)
    outcome = call(state, capsys, "settle")
    if timely:
        assert outcome["execution"]["status"] == "pending"
        assert outcome["report"]["cash"] == "10000"
        now += timedelta(seconds=10)
        assert call(state, capsys, "collect-live")["new_evidence"] == 0
        outcome = call(state, capsys, "settle")
    assert outcome["execution"]["status"] == ("filled" if timely else "rejected")
    assert outcome["report"]["cash"] == ("9899" if timely else "10000")


@pytest.mark.parametrize(
    "lookup",
    [
        "canceled",
        "clean",
        "crossed",
        "omitted",
        "http_error",
        "failed_after_clean",
        "incomplete",
        "missing",
        "changed",
        "stale_receipt",
    ],
)
def test_live_post_cutoff_requires_complete_check_of_retained_print(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    lookup: str,
) -> None:
    now = PRIOR.replace(hour=22)
    trades: dict[str, list[dict[str, Any]]] = {}
    state = tmp_path / "live"
    now = _open_and_seal_live_aapl(state, capsys, monkeypatch, trades)
    mock_live_sources(
        monkeypatch, lambda: now, trades=trades, charts={"SP500TR": (PRIOR, 100)}
    )

    deadline = CLOSE + timedelta(days=1)
    stamp = (deadline - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    quote = {"t": stamp, "p": 100, "i": 1, "s": 100, "x": "V", "c": ["@"]}
    identity = canonical_trade_id("iex", "AAPL", stamp, "V", 1)
    trades["AAPL"] = [quote]
    now = deadline - timedelta(seconds=10)
    assert call(state, capsys, "collect-live")["new_evidence"] == 1

    now = deadline + timedelta(seconds=30)
    if lookup == "failed_after_clean":
        clean = call(state, capsys, "collect-live")
        assert identity in clean["market"]["trade_correction_receipts"]
        now += timedelta(seconds=10)
    if lookup == "canceled":
        trades["AAPL"].append(dict(quote, u="canceled"))
    elif lookup == "missing":
        trades["AAPL"] = [dict(quote, i=2)]
    elif lookup == "changed":
        trades["AAPL"].append(dict(quote, p=105))
    elif lookup == "clean":
        trades["AAPL"].extend(
            [
                dict(quote, i=2, u="canceled"),
                dict(quote, t=(deadline - timedelta(seconds=2)).isoformat(), i=3),
            ]
        )
    fetch = sources._alpaca_json_timed
    queries: list[dict[str, str]] = []

    def response(path: str, query: dict[str, str]) -> tuple[object, int, datetime]:
        queries.append(query)
        if lookup in ("http_error", "failed_after_clean"):
            return None, 503, now
        if lookup == "incomplete":
            page = int(query.get("page_token", "0"))
            return (
                {
                    "trades": {"AAPL": [quote] if page == 0 else []},
                    "next_page_token": str(page + 1),
                },
                200,
                now,
            )
        payload, status, receipt = fetch(path, query)
        assert status is not None and receipt is not None
        if lookup == "stale_receipt":
            receipt = deadline - timedelta(seconds=1)
        return payload, status, receipt

    if lookup != "omitted":
        with monkeypatch.context() as provider:
            provider.setattr(sources, "_alpaca_json_timed", response)
            if lookup == "crossed":
                ticks = iter((deadline - timedelta(seconds=1), now))
                provider.setattr(whole_market, "_clock", lambda: next(ticks))
            collection = call(state, capsys, "collect-live")
        assert collection["new_evidence"] == int(lookup == "canceled")
        if lookup == "crossed":
            assert datetime.fromisoformat(queries[-1]["end"]) == deadline
        else:
            assert len(queries) == (5 if lookup == "incomplete" else 1)
            assert all(
                datetime.fromisoformat(query["end"]) < deadline for query in queries
            )

    outcome = call(state, capsys, "settle")
    if lookup == "canceled":
        assert outcome["execution"]["status"] == "rejected"
        ledger = SQLiteLedger.open_existing(state / BOOK)
        (notice,) = [
            item
            for item in packet_through(ledger.verified_events()).evidence
            if item.evidence_id == f"alpaca:trade-invalid:{identity}:canceled"
        ]
        assert notice.available_at == now - timedelta(seconds=2)
    elif lookup not in ("clean", "crossed"):
        assert outcome["execution"]["status"] == "pending"
        assert outcome["report"]["cash"] == "10000"
        now += timedelta(seconds=10)
        trades["AAPL"] = [quote]
        call(state, capsys, "collect-live")
        outcome = call(state, capsys, "settle")
    if lookup != "canceled":
        assert outcome["execution"]["status"] == "filled"
        assert (
            outcome["execution"]["results"][0]["fill"]["price_evidence_id"] == identity
        )
    assert outcome["report"]["cash"] == ("10000" if lookup == "canceled" else "9899")


@pytest.mark.parametrize("canceled", [False, True])
def test_live_interrupted_correction_refresh_requires_a_complete_retry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    canceled: bool,
) -> None:
    now = PRIOR.replace(hour=22)
    trades: dict[str, list[dict[str, Any]]] = {}
    state = tmp_path / "live"
    now = _open_and_seal_live_aapl(state, capsys, monkeypatch, trades)
    mock_live_sources(
        monkeypatch, lambda: now, trades=trades, charts={"SP500TR": (PRIOR, 100)}
    )

    deadline = CLOSE + timedelta(days=1)
    stamp = (deadline - timedelta(seconds=30)).isoformat()
    quote = {"t": stamp, "p": 100, "i": 1, "s": 100, "x": "V", "c": ["@"]}
    identity = canonical_trade_id("iex", "AAPL", stamp, "V", 1)
    trades["AAPL"] = [quote]
    now = deadline - timedelta(seconds=10)
    trade_received_at = now - timedelta(seconds=2)
    assert call(state, capsys, "collect-live")["new_evidence"] == 1
    now = deadline + timedelta(seconds=30)
    clean = call(state, capsys, "collect-live")
    assert identity in clean["market"]["trade_correction_receipts"]

    now += timedelta(seconds=10)
    if canceled:
        trades["AAPL"].append(dict(quote, u="canceled"))

    def interrupt_after_trades(*_args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as interrupted:
        interrupted.setattr(collect, "_read_json", interrupt_after_trades)
        with pytest.raises(KeyboardInterrupt):
            call(state, capsys, "collect-live")

    def assert_pending() -> None:
        outcome = call(state, capsys, "settle")
        assert outcome["execution"]["status"] == "pending"
        assert outcome["execution"]["results"][0]["reasons"] == [
            "post-cutoff trade correction check is unavailable"
        ]
        assert outcome["report"]["cash"] == "10000"

    assert_pending()
    now += timedelta(seconds=10)
    with monkeypatch.context() as unavailable:
        unavailable.setattr(sources, "_alpaca_json_timed", lambda *_: (None, 503, None))
        retry = call(state, capsys, "collect-live")
    assert any("HTTP 503" in gap for gap in retry["market"]["gaps"])
    assert_pending()

    now += timedelta(seconds=10)
    retry = call(state, capsys, "collect-live")
    outcome = call(state, capsys, "settle")
    if canceled:
        assert retry["new_evidence"] == 1
        assert outcome["execution"]["status"] == "rejected"
        assert outcome["report"]["cash"] == "10000"
    else:
        receipt = retry["market"]["trade_correction_receipts"][identity]
        assert datetime.fromisoformat(receipt) == now - timedelta(seconds=2)
        assert outcome["execution"]["status"] == "filled"
        fill = outcome["execution"]["results"][0]["fill"]
        assert fill["price_evidence_id"] == identity
        assert outcome["report"]["cash"] == "9899"

    ledger = SQLiteLedger.open_existing(state / BOOK)
    trade = next(
        item
        for item in packet_through(ledger.verified_events()).evidence
        if item.evidence_id == identity
    )
    assert trade.available_at == trade_received_at


def test_live_interrupted_seal_expires_and_collection_continues(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = PRIOR.replace(hour=22)
    mock_live_sources(
        monkeypatch, lambda: now, trades={}, charts={"SP500TR": (PRIOR, 100)}
    )
    state = tmp_path / "live"
    call(state, capsys, "configure-live", "--start", START.date().isoformat())
    call(state, capsys, "prepare-live")
    now = START + timedelta(minutes=3)
    call(state, capsys, "open-live")
    now += timedelta(minutes=1)
    call(state, capsys, "collect-live")
    original_append = whole._append

    def interrupt_seal(*args: Any, **kwargs: Any) -> Any:
        if args[2] == PROSPECTIVE_SEAL:
            raise RuntimeError("interrupted before seal")
        return original_append(*args, **kwargs)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(whole, "_append", interrupt_seal)
        with pytest.raises(RuntimeError, match="interrupted before seal"):
            seal_live_buys(state, capsys, now, monkeypatch, "AAPL")
    stage = call(state, capsys, "inspect-stage")
    assert stage["applying"]
    refuse(state, capsys, "resume or abort", "collect-live")
    now = CLOSE - timedelta(hours=3)
    refuse(state, capsys, "decision cutoff", "resume-stage", stage["stage_hash"])
    collect_into = whole_market.collect_into

    def collect_after_abort(*args: Any) -> dict[str, object]:
        nonlocal now
        now += timedelta(seconds=10)
        return collect_into(*args)

    monkeypatch.setattr(whole_market, "collect_into", collect_after_abort)
    call(state, capsys, "collect-live")
    expired = call(state, capsys, "inspect-stage")
    assert expired["abort"]["reason"] == "decision window expired before seal"
    assert not expired["applying"]
    assert expired["seal_hash"] is None
    assert call(state, capsys, "settle")["execution"]["status"] == "idle"


def test_file_claim_binds_stage_to_recovered_native_trace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = PRIOR.replace(hour=22)
    monkeypatch.setattr(window, "_clock", lambda: now)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), now))
    monkeypatch.setattr(whole_market, "_clock", lambda: now)
    monkeypatch.setattr(whole_market, "collect_live", lambda **_: market(now))
    monkeypatch.setattr(__main__, "_moment", lambda _: now)
    state = tmp_path / "file-live"
    call(state, capsys, "configure-live", "--start", START.date().isoformat())
    call(state, capsys, "prepare-live")
    now = START + timedelta(minutes=2)
    call(state, capsys, "open-live")
    now += timedelta(seconds=10)
    call(state, capsys, "collect-live")
    review = call(state, capsys, "context")
    claimed = call(state, capsys, "claim-file-turn")
    assert claimed["status"] == "claimed"
    assert "message" not in call(state, capsys, "claim-file-turn")
    claim = native_plan.load_claim(state, now.date())
    assert claim is not None and claim.frozen_file is not None
    assert json.loads(claim.frozen_file.path.read_bytes()) == review
    answer = json.dumps(plan_document(review, []))
    plan = tmp_path / "plan.json"
    plan.write_text(answer)
    session = uuid7()
    trace = "a" * 64
    now += timedelta(seconds=1)
    completed = now.replace(microsecond=0)
    monkeypatch.setattr(
        native_plan,
        "recover_reply",
        lambda *_: native_plan.TurnReply(
            claim=claim,
            session_id=session,
            turn_id=session,
            started_at=completed,
            completed_at=completed,
            answer=answer,
            trace_sha256=trace,
        ),
    )
    receipt = tmp_path / "runtime.json"
    runtime = {
        "engine": "codex",
        "model": "gpt-6.2-sol",
        "reasoning_effort": "xhigh",
        "session_id": str(session),
        "completed_at": completed.isoformat(),
        "receipt_hash": claim.review_hash,
        "plan_sha256": identity_hash(PortfolioPlan.model_validate_json(answer)),
        "trace_sha256": "b" * 64,
    }
    args = ("stage", str(plan), "--runtime", str(receipt))
    receipt.write_text(json.dumps(runtime))
    refuse(state, capsys, "runtime differs", *args)
    receipt.write_text(
        json.dumps({**runtime, "trace_sha256": trace, "session_id": str(uuid7())})
    )
    refuse(state, capsys, "runtime differs", *args)
    receipt.write_text(json.dumps({**runtime, "trace_sha256": trace}))
    assert call(state, capsys, *args)["stage_hash"]


def test_whole_live_context_invalidates_missing_corporate_action_coverage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    trades: dict[str, list[dict[str, Any]]] = {}
    state = tmp_path / "live-coverage"
    now = _open_and_seal_live_aapl(state, capsys, monkeypatch, trades)
    mock_live_sources(
        monkeypatch, lambda: now, trades=trades, charts={"SP500TR": (PRIOR, 100)}
    )
    stamp = (now + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
    trades["AAPL"] = [{"t": stamp, "p": 100, "i": 1, "s": 100, "x": "V", "c": ["@"]}]
    now += timedelta(seconds=20)
    call(state, capsys, "collect-live")
    assert call(state, capsys, "settle")["execution"]["status"] == "filled"

    next_session_at = START + timedelta(days=1, minutes=5)
    context = PortfolioManager.recover(state / BOOK).context(next_session_at)
    assert isinstance(context, dict) and isinstance(context["book"], dict)
    book = context["book"]
    assert book["marked"] is False
    assert book["valuation"] == "unavailable"
    assert book["net_asset_value"] is None
    assert "corporate action coverage" in str(book["valuation_reason"])

"""Drive the whole live CLI with controlled wall time and source responses."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_prospective_whole import START, call, plan_document, refuse
from test_prospective_window import _nyse_html

from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import WHOLE_MARKET, identity_hash, packet_through, thaw
from drift.manager.service import PortfolioManager
from drift.prospective import __main__, whole_market, window
from drift.prospective.collect import Bar, Collection, Trade, TradeInvalidation
from drift.prospective.config import TRADING_SYMBOLS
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


def test_source_verified_live_cli_with_native_evidence_and_restart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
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
    runtime_file.write_text(json.dumps(runtime))
    stage = call(
        state, capsys, "stage", str(plan_file), "--runtime", str(runtime_file)
    )["stage_hash"]
    assert (
        call(state, capsys, "inspect-stage")["stage"]["native_runtime"]["trace_sha256"]
        == "a" * 64
    )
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
    assert requests[-1]["trade_requests"] == (("AAPL", seal_time),)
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
    from drift.prospective import collect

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

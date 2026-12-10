"""Exercise calendar extension through a distinct live-style CLI session."""

import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_prospective_whole import START, call, plan_document, refuse
from test_prospective_whole_live import (
    CLOSE,
    PRIOR,
    TRADE_SOURCE,
    market,
    stage_live_plan,
)
from test_prospective_window import _nyse_html

from drift.errors import LedgerIntegrityError
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    MARK,
    WHOLE_RESEARCH,
    WHOLE_WINDOW_EXTENSION,
    load_inputs,
    model_json,
    packet_through,
    replay,
)
from drift.manager.service import PortfolioManager, _whole_fill_deadline
from drift.prospective import __main__, whole, whole_market, window
from drift.prospective.collect import SplitObservation, Trade
from drift.prospective.whole import BOOK


@pytest.mark.parametrize(
    "split_timing", ["none", "before_extension", "after_extension", "research"]
)
def test_live_extension_preserves_original_history_and_retries_without_appending(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    split_timing: str,
) -> None:
    now = PRIOR.replace(hour=22)
    current = market(now)
    source = _nyse_html()
    monkeypatch.setattr(window, "_clock", lambda: now)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (source, now))
    monkeypatch.setattr(whole_market, "_clock", lambda: now)
    monkeypatch.setattr(whole_market, "collect_live", lambda **_: current)
    monkeypatch.setattr(__main__, "_moment", lambda _: now)

    state = tmp_path / "live"
    configured = call(state, capsys, "configure-live")
    call(state, capsys, "prepare-live")
    now = START + timedelta(minutes=1)
    call(state, capsys, "open-live")
    qualification = tmp_path / "qualified.json"
    qualification.write_text("[]")
    args = (
        "extend-live",
        "--parent",
        configured["window_binding"],
        "--actor",
        "fixture supervisor",
        "--qualification",
        str(qualification),
    )
    refuse(state, capsys, "existing settlement tail", *args)

    def seal(actions: list[tuple[str, str, int]]) -> dict[str, Any]:
        review = call(state, capsys, "context")
        document = plan_document(review, actions)
        for action in document["actions"]:
            proposal = action["proposal"]
            if proposal["action"] != "hold":
                proposal["evidence_ids"] = [
                    next(
                        row["evidence_id"]
                        for row in review["context"]["evidence"]
                        if row["symbol"] == proposal["symbol"]
                        and row["price_role"] == "close"
                    )
                ]
        staged = stage_live_plan(state, capsys, now, monkeypatch, review, document)
        call(
            state,
            capsys,
            "review-stage",
            staged["stage_hash"],
            "--actor",
            "fixture supervisor",
            "--decision",
            "approve",
            "--rationale",
            "Validated source and plan.",
        )
        result: dict[str, Any] = call(
            state, capsys, "resume-stage", staged["stage_hash"]
        )
        return result

    current = market(now + timedelta(minutes=1))
    now = current.collected_at
    call(state, capsys, "collect-live")
    original_seal = seal([("AAPL", "buy", 1)])
    observed = now + timedelta(seconds=2)
    now = CLOSE + timedelta(minutes=5)
    current = market(now, closed=True)
    call(state, capsys, "collect-live")
    assert call(state, capsys, "mark")["status"] == "marked"
    ledger = SQLiteLedger.open_existing(state / BOOK)
    stale_mark = ledger.verified_events()[-1]
    assert stale_mark.event_type == MARK

    now += timedelta(minutes=5)
    trade_id = (
        f"{TRADE_SOURCE}:AAPL:{observed.strftime('%Y-%m-%dT%H:%M:%S.000000000Z')}:V:17"
    )
    current = replace(
        market(now, closed=True),
        trades=(
            Trade(
                "AAPL",
                observed,
                now - timedelta(seconds=2),
                "100",
                TRADE_SOURCE,
                trade_id,
            ),
        ),
    )
    call(state, capsys, "collect-live")
    assert call(state, capsys, "settle")["report"]["cash"] == "9899"

    opening_close = now
    prefix = ledger.verified_events()
    original_runtime = call(state, capsys, "inspect-stage")["stage"]["native_runtime"]
    receipt = {
        "session": START.date().isoformat(),
        "seal_hash": original_seal["seal_hash"],
        "native_session_id": original_runtime["session_id"],
        "native_trace_sha256": original_runtime["trace_sha256"],
        "verified_by": "fixture supervisor",
        "included_chatgpt_only": True,
        "additional_charge": False,
    }
    receipt_body = json.dumps(receipt).encode()
    receipt_sha = hashlib.sha256(receipt_body).hexdigest()
    receipt_name = f"subscription-{receipt_sha}.json"
    receipt_path = tmp_path / receipt_name
    qualified = {
        "session": receipt["session"],
        "seal_hash": receipt["seal_hash"],
        "mark_hash": stale_mark.event_hash,
        "subscription_receipt_sha256": receipt_sha,
    }
    original_packet, *_ = load_inputs(prefix)
    original_window = (state / whole_market.CALENDAR / "window.json").read_bytes()
    original_capture = (state / whole_market.CAPTURE).read_bytes()
    original_report = call(state, capsys, "status")["report"]
    tail = original_packet.sessions[-1].closed_at
    now = tail + timedelta(minutes=45)

    qualification.write_text(json.dumps([qualified]))
    refuse(state, capsys, "lacks an eligible seal and mark", *args)
    assert ledger.verified_events() == prefix

    now = opening_close
    assert call(state, capsys, "mark")["status"] == "marked"
    prefix = ledger.verified_events()
    mark = prefix[-1]
    assert mark.event_type == MARK
    qualified["mark_hash"] = mark.event_hash
    original_report = call(state, capsys, "status")["report"]
    if split_timing != "none":
        session = original_packet.sessions[1]
        now = session.opened_at + timedelta(minutes=3)
        current = market(now)
        call(state, capsys, "collect-live")
        later_seal = seal([("AAPL", "hold", 0)])
        now = session.closed_at + timedelta(minutes=5)
        base = market(now, closed=True)
        current = replace(
            base,
            bars=tuple(
                replace(bar, observed_at=session.opened_at) for bar in base.bars
            ),
            benchmark_session_date=session.local_date,
        )
        call(state, capsys, "collect-live")
        assert call(state, capsys, "mark")["status"] == "marked"
        later_mark = ledger.verified_events()[-1]
        later_runtime = call(state, capsys, "inspect-stage")["stage"]["native_runtime"]
        later_receipt = {
            **receipt,
            "session": session.local_date.isoformat(),
            "seal_hash": later_seal["seal_hash"],
            "native_session_id": later_runtime["session_id"],
            "native_trace_sha256": later_runtime["trace_sha256"],
        }
        later_body = json.dumps(later_receipt).encode()
        later_digest = hashlib.sha256(later_body).hexdigest()
        (tmp_path / f"subscription-{later_digest}.json").write_bytes(later_body)
        later_qualified = {
            "session": later_receipt["session"],
            "seal_hash": later_seal["seal_hash"],
            "mark_hash": later_mark.event_hash,
            "subscription_receipt_sha256": later_digest,
        }
        now += timedelta(minutes=1)
        if split_timing in {"after_extension", "research"}:
            receipt_path.write_bytes(receipt_body)
            now = tail + timedelta(minutes=45)
            qualification.write_text(json.dumps([qualified, later_qualified]))
            first = call(state, capsys, *args)
            assert first["qualified_count"] == 2
            effective = packet_through(ledger.verified_events())
            now = effective.sessions[
                len(original_packet.sessions)
            ].opened_at + timedelta(minutes=2)
            current = market(now)
            tail = effective.sessions[-1].closed_at
            args = (args[0], args[1], first["extension_hash"], *args[3:])
        if split_timing == "research":
            writer = SQLiteLedger(state / BOOK, create_schema=False)
            whole._append(
                writer,
                ledger.verified_events(),
                WHOLE_RESEARCH,
                now,
                {
                    "evidence": [
                        {
                            "evidence_id": f"alpaca:split:AAPL:{session.local_date}",
                            "kind": "news",
                            "symbol": "AAPL",
                            "observed_at": now.isoformat(),
                            "available_at": now.isoformat(),
                            "summary": "Split claim stored in a research receipt.",
                            "source_label": "alpaca-corporate-action",
                            "limitations": ["Synthetic research fixture"],
                        }
                    ],
                    "benchmark": [],
                },
            )
            prefix = ledger.verified_events()
            now = tail + timedelta(minutes=45)
            prior = whole_market._extension_event(prefix[-2])
            unsupported = prior.model_copy(
                update={
                    "previous_extension_hash": prefix[-2].event_hash,
                    "source_received_at": now,
                    "qualified_sessions": prior.qualified_sessions[:1],
                    "split_invalidated_sessions": prior.qualified_sessions[1:],
                    "sessions": whole_market._future_sessions(
                        window.parse_nyse_calendar(source),
                        after=effective.sessions[-1].local_date,
                        since=now,
                        count=24,
                    ),
                }
            )
            payload = model_json(unsupported)
            assert isinstance(payload, dict)
            whole._append(writer, prefix, WHOLE_WINDOW_EXTENSION, now, payload)
            with pytest.raises(
                LedgerIntegrityError, match="invalid whole-portfolio"
            ) as error:
                replay(ledger.verified_events())
            assert str(error.value.__cause__) == "split disqualification lacks evidence"
            return
        current = replace(
            current,
            collected_at=now,
            corporate_actions_received_at=now,
            splits=(
                SplitObservation(
                    "AAPL", session.local_date, "fixture-split", "forward_split", now
                ),
            ),
        )
        call(state, capsys, "collect-live")
        assert call(state, capsys, "status")["report"]["net_asset_value"] is None
        prefix = ledger.verified_events()
        now = tail + timedelta(minutes=45)
        qualification.write_text(json.dumps([qualified, later_qualified]))
        refuse(state, capsys, "unadjusted split affects", *args)
        if split_timing == "after_extension":
            qualification.write_text("[]")
            refuse(
                state, capsys, "retain the original certified session evidence", *args
            )
        assert ledger.verified_events() == prefix
        receipt_path.write_bytes(receipt_body)
        qualification.write_text(json.dumps([qualified]))
        assert call(state, capsys, *args)["qualified_count"] == 1
        updated = ledger.verified_events()
        assert updated[:-1] == prefix
        event = whole_market._extension_event(updated[-1])
        assert [row.mark_hash for row in event.split_invalidated_sessions] == (
            [later_mark.event_hash] if split_timing == "after_extension" else []
        )
        assert len(packet_through(updated).sessions) > len(
            packet_through(prefix).sessions
        )
        return

    now = tail + timedelta(minutes=45)

    qualification.write_text(json.dumps([{**qualified, "mark_hash": "b" * 64}]))
    refuse(state, capsys, "lacks an eligible seal and mark", *args)
    qualification.write_text(json.dumps([qualified, qualified]))
    refuse(state, capsys, "lacks an eligible seal and mark", *args)
    qualification.write_text(json.dumps([qualified]))
    wrong_parent = (args[0], args[1], "f" * 64, *args[3:])
    refuse(state, capsys, "parent no longer matches", *wrong_parent)
    refuse(state, capsys, "subscription receipt is missing", *args)
    receipt_path.write_bytes(receipt_body + b" ")
    refuse(state, capsys, "subscription receipt hash mismatch", *args)
    wrong = json.dumps({**receipt, "native_session_id": "different"}).encode()
    wrong_sha = hashlib.sha256(wrong).hexdigest()
    (tmp_path / f"subscription-{wrong_sha}.json").write_bytes(wrong)
    qualification.write_text(
        json.dumps([{**qualified, "subscription_receipt_sha256": wrong_sha}])
    )
    refuse(state, capsys, "does not match the sealed native plan", *args)
    qualification.write_text(json.dumps([qualified]))
    receipt_path.write_bytes(receipt_body)

    source = source.replace(
        b"<p>Each market will close early at 1:00 p.m. "
        b"on Thursday, December 24, 2026.</p>",
        b"",
    )
    refuse(state, capsys, "NYSE calendar changed", *args)
    assert ledger.verified_events() == prefix
    source = _nyse_html().replace(
        b"</table>", b"</table><!-- revised source capture -->"
    )

    with monkeypatch.context() as fault:

        def crash_before_append(*_args: object) -> None:
            raise RuntimeError("fixture interrupted before commit")

        fault.setattr(whole, "_append", crash_before_append)
        with pytest.raises(RuntimeError, match="interrupted before commit"):
            call(state, capsys, *args)
    assert ledger.verified_events() == prefix

    activated = call(state, capsys, *args)
    assert activated["status"] == "extended"
    assert activated["qualified_count"] == 1
    next_decisions = activated["decision_dates"]
    assert len(next_decisions) == 19
    assert len(activated["settlement_dates"]) == 5
    extended = ledger.verified_events()
    assert extended[:-1] == prefix
    assert call(state, capsys, *args) == {
        "status": "already_extended",
        "extension_hash": activated["extension_hash"],
    }
    assert ledger.verified_events() == extended
    assert (
        state / whole_market.CALENDAR / "window.json"
    ).read_bytes() == original_window
    assert (state / whole_market.CAPTURE).read_bytes() == original_capture
    assert (
        PortfolioManager.recover(state / BOOK).report(opening_close) == original_report
    )
    assert replay(extended, until=opening_close)[0] == original_packet
    assert (
        packet_through(extended, until=now, inclusive=False).sessions
        == original_packet.sessions
    )
    effective, _, original_hash, _, book_id, _ = replay(extended)
    assert book_id == prefix[0].entity_id
    assert original_hash == load_inputs(prefix)[2]
    assert (
        effective.sessions[: len(original_packet.sessions)] == original_packet.sessions
    )
    assert effective.settlement_only_dates[:5] == original_packet.settlement_only_dates
    assert _whole_fill_deadline(effective, START) == _whole_fill_deadline(
        original_packet, START
    )

    archived = state / whole_market.CALENDAR / receipt_name
    assert archived.read_bytes() == receipt_body
    archived.write_bytes(receipt_body + b" ")
    refuse(state, capsys, "subscription receipt hash mismatch", "status")
    archived.write_bytes(receipt_body)

    extension_source = (
        state
        / whole_market.CALENDAR
        / (
            "nyse-calendar-"
            + whole_market._extension_event(extended[-1]).source_sha256
            + ".html"
        )
    )
    extension_source.write_bytes(b"damaged fixture source")
    refuse(state, capsys, "source or opening files changed", "status")
    extension_source.write_bytes(source)

    first_day = date.fromisoformat(next_decisions[0])
    first_session = next(
        session for session in effective.sessions if session.local_date == first_day
    )
    assert first_session.opened_at > tail
    now = first_session.opened_at + timedelta(minutes=2)
    current = market(now)
    call(state, capsys, "collect-live")
    assert seal([("AAPL", "hold", 0)])["status"] == "sealed"
    assert call(state, capsys, "status")["report"]["cash"] == "9899"
    assert ledger.verified_events()[: len(prefix)] == prefix

    now = effective.sessions[-1].closed_at + timedelta(minutes=45)
    next_args = (args[0], args[1], activated["extension_hash"], *args[3:])
    for revised in ([], [{**qualified, "subscription_receipt_sha256": "f" * 64}]):
        qualification.write_text(json.dumps(revised))
        refuse(
            state, capsys, "retain the original certified session evidence", *next_args
        )
    qualification.write_text(json.dumps([qualified]))
    second = call(state, capsys, *next_args)
    assert second["qualified_count"] == 1
    assert second["extension_hash"] != activated["extension_hash"]
    assert call(state, capsys, *next_args)["status"] == "already_extended"

    events = ledger.verified_events()
    tail_session = packet_through(events).sessions[-1]
    now = tail_session.closed_at + timedelta(minutes=45)
    prior = whole_market._extension_event(events[-1])
    unsupported = prior.model_copy(
        update={
            "previous_extension_hash": second["extension_hash"],
            "source_received_at": now,
            "qualified_sessions": (),
            "split_invalidated_sessions": prior.qualified_sessions,
            "sessions": whole_market._future_sessions(
                window.parse_nyse_calendar(source),
                after=tail_session.local_date,
                since=now,
                count=25,
            ),
        }
    )
    payload = model_json(unsupported)
    assert isinstance(payload, dict)
    with whole_market.live_scope(state):
        whole._append(
            SQLiteLedger(state / BOOK, create_schema=False),
            events,
            WHOLE_WINDOW_EXTENSION,
            now,
            payload,
        )
    altered = ledger.verified_events()
    assert altered[:-1] == events
    with pytest.raises(LedgerIntegrityError, match="invalid whole-portfolio") as error:
        replay(altered)
    assert str(error.value.__cause__) == "split disqualification lacks evidence"


def test_live_cash_book_can_retain_canonical_dated_close(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = PRIOR.replace(hour=22)
    monkeypatch.setattr(window, "_clock", lambda: now)
    monkeypatch.setattr(window, "_fetch_nyse", lambda: (_nyse_html(), now))
    monkeypatch.setattr(whole_market, "_clock", lambda: now)
    monkeypatch.setattr(__main__, "_moment", lambda _: now)
    monkeypatch.setattr(
        whole_market, "collect_live", lambda **_: market(now, closed=now > CLOSE)
    )
    state = tmp_path / "cash"
    call(state, capsys, "configure-live")
    call(state, capsys, "prepare-live")
    now = START + timedelta(minutes=1)
    call(state, capsys, "open-live")
    now = CLOSE + timedelta(minutes=45)
    call(state, capsys, "collect-live")
    assert call(state, capsys, "mark")["status"] == "marked"
    assert call(state, capsys, "mark")["status"] == "duplicate"
    result = call(state, capsys, "status")["report"]
    assert result["net_asset_value"] == "10000"
    assert result["benchmark_relative"]["end_session"] == START.date().isoformat()

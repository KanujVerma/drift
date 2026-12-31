"""Catch green scheduler results masking failed simulation operations."""

import json
from datetime import date, datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from drift.prospective.window import NYSECalendar

health = import_module("scripts.drift_health")
radar = import_module("scripts.drift_radar")

NOW = datetime(2026, 12, 15, 13, 30, tzinfo=health.CENTRAL)


def sample(now: datetime = NOW, morning: str = "startup") -> dict[str, Any]:
    return dict(
        checked=int(now.timestamp()),
        day=now.date().isoformat(),
        active=True,
        instance="a" * 32,
        restarts=5,
        window=True,
        reserve=True,
        tasks=True,
        phases={"morning": morning, "close": "scheduled"},
        decision=True,
        nav="9677.93",
        marked="2026-12-14",
        reviews=1,
        fills=0,
    )


@pytest.mark.parametrize(
    ("line", "code", "needle"),
    [
        (
            "native planner bootstrap instructions changed",
            "startup",
            "instructions changed",
        ),
        (
            "action cites evidence outside its symbol in the saved review",
            "citation",
            "cited the wrong holding",
        ),
        (
            "NYSE calendar could not be verified: unrecognized row",
            "calendar",
            "Exchange calendar verification failed",
        ),
        (
            "planner input too large before claim: 1100000 > 1048576",
            "input_limit",
            "exceeded Codex’s 1 MB limit",
        ),
        ("turn/start: Codex RPC error -32602", "input_limit", "1 MB limit"),
        (
            "turn/start: standalone Codex RPC failed (code -32602)",
            "input_limit",
            "1 MB limit",
        ),
        ("other/method: Codex RPC error -32602", "failed", "The run failed."),
        (
            "the verified NYSE session is absent from or differs from the book",
            "calendar",
            "Exchange calendar verification failed",
        ),
        (
            "Alpaca calendar redirected outside its authorized origin",
            "calendar",
            "Exchange calendar verification failed",
        ),
        (
            "unsupported calendar source",
            "calendar",
            "Exchange calendar verification failed",
        ),
        ("private information", "failed", "The run failed."),
    ],
)
def test_completed_t3_turn_cannot_clear_refusal(
    tmp_path: Path, line: str, code: str, needle: str
) -> None:
    session = str(uuid4())
    folder = tmp_path / ".codex/sessions/2026/12/15"
    folder.mkdir(parents=True)
    raw = {
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call_output",
            "output": "Drift command reached. Operation failed. "
            "Drift simulation escalation: " + line,
        },
    }
    (folder / f"rollout-test-{session}.jsonl").write_text(json.dumps(raw))
    result = health.receipt(tmp_path, session, NOW.date())
    assert (
        health.outcome("morning", timedelta(minutes=10), "completed", result, False)
        == code
    )
    _, msg = radar.update(sample(morning=result), {}, NOW)
    assert msg.startswith("🔴") and line not in msg and needle in msg
    assert "Morning was successful" not in msg


def test_session_outcome_requires_both_receipt_and_book() -> None:
    elapsed = timedelta(minutes=21)
    assert (
        health.outcome("morning", elapsed, "completed", "verified", False) == "unsealed"
    )
    assert (
        health.outcome("close", elapsed, "completed", "verified", False) == "unmarked"
    )
    assert health.outcome("morning", elapsed, "completed", "unknown", True) == "unknown"
    assert (
        health.outcome("morning", elapsed, "completed", "verified", True) == "verified"
    )
    assert health.outcome("close", elapsed, None, "unknown", True) == "missing"
    assert health.outcome("close", elapsed, "running", "unknown", False) == "late"
    assert (
        health.outcome("learning", elapsed, "completed", "deferred", True) == "deferred"
    )


def test_market_clock_distinguishes_closures_and_learning() -> None:
    early = date(2026, 12, 24)
    holiday = date(2026, 12, 25)
    calendar = NYSECalendar((2026,), (holiday,), (early,))
    assert health.due(calendar, early)["early-close"].strftime("%H:%M") == "12:45"
    assert not health.due(calendar, holiday)
    assert not health.due(calendar, date(2026, 12, 19))
    assert list(health.due(calendar, date(2026, 12, 18))) == [
        "morning",
        "close",
        "learning",
    ]


def test_single_alert_and_recovery_across_days_and_restarts() -> None:
    state, msg = radar.update(sample(), {}, NOW)
    assert "Morning decision missed" in msg and "Dec 14" in msg
    assert not radar.update(sample(), state, NOW)[1]
    state, msg = radar.update({**sample(), "instance": "b" * 32}, state, NOW)
    assert not msg
    state, msg = radar.update({**sample(), "instance": "c" * 32}, state, NOW)
    assert "restarted" in msg and "Azure memory" in msg
    later = NOW.replace(hour=17, minute=45)
    daily = sample(later)
    daily.update(
        instance="b" * 32,
        phases={"morning": "startup", "close": "verified"},
        marked="2026-12-15",
    )
    state, msg = radar.update(daily, state, later)
    assert "Daily summary" in msg and "🔴" in msg
    assert not radar.update(daily, state, later)[1]
    before = (NOW + timedelta(days=1)).replace(hour=8)
    assert not radar.update(
        {**sample(before, "scheduled"), "instance": "b" * 32}, state, before
    )[1]
    after = before.replace(hour=10)
    state, msg = radar.update(
        {**sample(after, "verified"), "instance": "b" * 32}, state, after
    )
    assert not msg
    assert state["open"] == {}


def test_missing_or_stale_collector_alerts_without_overwriting_missing_decision() -> (
    None
):
    state, _ = radar.update(sample(), {}, NOW)
    state, msg = radar.update(sample(), state, NOW + timedelta(minutes=5))
    assert "unavailable" in msg and "Morning" in state["open"]
    assert not radar.update({}, state, NOW + timedelta(minutes=10))[1]


def test_delivery_retries_the_same_notice_then_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, str]] = []

    def post(secret: dict[str, str], message: str, nonce: str) -> str:
        assert secret["token"] not in message
        sent.append((message, nonce))
        if len(sent) == 1:
            raise TimeoutError
        return "42"

    path = tmp_path / "state.json"
    monkeypatch.setattr(radar, "deliver", post)
    token = {"token": "private secret"}
    with pytest.raises(TimeoutError):
        radar.publish(path, sample(), NOW, token)
    assert "private secret" not in path.read_text()
    radar.publish(path, sample(), NOW, token)
    radar.publish(path, sample(), NOW, token)
    assert len(sent) == 2 and sent[0] == sent[1]
    assert json.loads(path.read_text())["receipt"] == "42"


def test_isolated_publisher_parses_on_ubuntu_python() -> None:
    import ast

    assert radar.__file__ is not None
    ast.parse(Path(radar.__file__).read_text(), feature_version=(3, 12))


def test_service_recovery_and_expired_reserve_are_independent() -> None:
    observed = sample(morning="verified")
    state, _ = radar.update(observed, {}, NOW)
    state, msg = radar.update(
        {**observed, "active": False, "reserve": False}, state, NOW
    )
    assert "service is unavailable" in msg and "reserve is missing" in msg
    state, msg = radar.update({**observed, "reserve": False}, state, NOW)
    assert not msg and "T3" in state["resolved"]
    assert "Memory" in state["open"]


def test_ignored_input_cannot_be_forwarded() -> None:
    data = sample(morning="@everyone raw URL")
    data["extra"] = "secret material"
    _, msg = radar.update(data, {}, NOW)
    assert "couldn’t be verified" in msg
    assert "secret" not in msg and "@everyone" not in msg


def test_only_evening_summary_announces_success_even_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "status.json"
    state, _ = radar.update(sample(), {}, NOW)
    radar.save(path, {**state, "receipt": "123"})
    sent: list[str] = []

    def post(secret: dict[str, str], message: str, nonce: str) -> str:
        sent.append(message)
        return "456"

    monkeypatch.setattr(radar, "deliver", post)
    data = sample(morning="verified")
    assert not radar.update(data, {}, NOW)[1]
    radar.publish(path, data, NOW, {})
    assert not sent
    assert json.loads(path.read_bytes())["receipt"] == "123"
    assert not json.loads(path.read_bytes())["open"]
    later = NOW.replace(hour=17, minute=45)
    data.update(
        checked=int(later.timestamp()),
        actions={"buy": 0, "sell": 0, "hold": 4},
        marked=data["day"],
        daily_return="0.015",
    )
    data["phases"]["close"] = "verified"
    for _ in range(2):
        radar.publish(path, data, later, {})
    assert len(sent) == 1
    assert "Morning was successful. Held 4 positions." in sent[0]
    assert "+1.50%" in sent[0] and "No action needed" in sent[0]
    assert "restarts" not in sent[0] and "Reviews" not in sent[0]


def test_card_uses_one_read_only_link_and_validates_receipt(tmp_path: Path) -> None:
    link = tmp_path / "report-url"
    url = f"https://app.t3.codes/threads/{uuid4()}/thread%3Aproject%3A{uuid4()}%3A{uuid4()}"
    for bad in (
        url + "?prompt=run",
        url + "#send",
        url.replace("app.t3.codes", "elsewhere.example"),
    ):
        link.write_text(bad)
        assert radar.report_link(link) is None
    link.write_text(url)
    _, message = radar.update(sample(), {}, NOW)
    card = radar.card(message, radar.report_link(link))
    (row,) = card["components"]
    (button,) = row["components"]
    assert button == {"type": 2, "style": 5, "label": "Open in T3", "url": url}
    assert "custom_id" not in button and card["allowed_mentions"] == {"parse": []}
    ack = json.loads(json.dumps(dict(card, id="42", channel_id="123")))
    assert radar.confirmed(ack, card, "123")
    ack["components"][0]["components"][0]["url"] += "?prompt=rerun"
    assert not radar.confirmed(ack, card, "123")
    assert "components" not in radar.card(message, None)


def test_plan_does_not_imply_execution_or_today_valuation() -> None:
    at = NOW.replace(hour=17, minute=45)
    data = sample(at, "verified")
    data.update(actions={"buy": 1, "sell": 2, "hold": 1}, daily_return="0.5")
    data["phases"]["close"] = "unmarked"
    _, msg = radar.update(data, {}, at)
    assert "Plan · 1 buy, 2 sells, 1 hold" in msg
    assert "No simulated trades" in msg and "Last close · Dec 14" in msg
    assert "+50%" not in msg and "No action needed" not in msg
    assert "🔴" in msg
    data["decision"] = False
    _, msg = radar.update(data, {}, at)
    assert "Settlement finished" in msg and "Morning was successful" not in msg


@pytest.mark.parametrize(
    ("inner", "expected"),
    [
        (
            "Drift command reached. Operation failed. "
            "native planner bootstrap instructions changed",
            "startup",
        ),
        (
            "Drift command reached. Operation failed. "
            "turn/start: Codex RPC error -32602",
            "input_limit",
        ),
        (
            "Drift command reached. Operation failed. "
            "NYSE calendar could not be verified",
            "calendar",
        ),
        (
            "Closing NAV for 2026-12-30 is $9,918.53.\n"
            "Timer verified. Drift operation succeeded (reported).",
            "verified",
        ),
    ],
)
def test_receipt_parses_structured_and_chunked_tool_output(
    tmp_path: Path, inner: str, expected: str
) -> None:
    session = str(uuid4())
    folder = tmp_path / ".codex/sessions/2026/12/30"
    folder.mkdir(parents=True)
    raw = {
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call_output",
            "output": [
                {"type": "input_text", "text": "Script completed\nOutput:\n"},
                {
                    "type": "input_text",
                    "text": json.dumps({"chunk_id": "abc", "output": inner}),
                },
            ],
        },
    }
    (folder / f"rollout-chunk-{session}.jsonl").write_text(json.dumps(raw))
    assert health.receipt(tmp_path, session, date(2026, 12, 30)) == expected

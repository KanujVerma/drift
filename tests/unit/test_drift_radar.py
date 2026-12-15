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
    ("line", "code"),
    [
        ("native planner bootstrap instructions changed", "startup"),
        ("action cites evidence outside its symbol in the saved review", "citation"),
        ("private information", "failed"),
    ],
)
def test_completed_t3_turn_cannot_clear_refusal(
    tmp_path: Path, line: str, code: str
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
    assert "Needs review" in msg and line not in msg
    assert "decision sealed" not in msg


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
    assert "Monitoring started" in msg and "2026-12-14" in msg
    assert not radar.update(sample(), state, NOW)[1]
    state, msg = radar.update({**sample(), "instance": "b" * 32}, state, NOW)
    assert "restarted" in msg
    later = NOW.replace(hour=17, minute=45)
    daily = sample(later)
    daily.update(
        instance="b" * 32,
        phases={"morning": "startup", "close": "verified"},
        marked="2026-12-15",
    )
    state, msg = radar.update(daily, state, later)
    assert "Daily health" in msg and "Needs review" in msg
    assert not radar.update(daily, state, later)[1]
    before = (NOW + timedelta(days=1)).replace(hour=8)
    assert not radar.update(
        {**sample(before, "scheduled"), "instance": "b" * 32}, state, before
    )[1]
    after = before.replace(hour=10)
    state, msg = radar.update(
        {**sample(after, "verified"), "instance": "b" * 32}, state, after
    )
    assert "Recovery" in msg and "decision sealed" in msg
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
    assert "service unavailable" in msg and "reserve missing" in msg
    state, msg = radar.update({**observed, "reserve": False}, state, NOW)
    assert "Recovered · T3" in msg and "reserve missing" in msg
    assert "Memory" in state["open"]


def test_ignored_input_cannot_be_forwarded() -> None:
    data = sample(morning="@everyone raw URL")
    data["extra"] = "secret material"
    _, msg = radar.update(data, {}, NOW)
    assert "receipt unavailable" in msg
    assert "secret" not in msg and "@everyone" not in msg

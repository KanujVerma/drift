"""Bounded historical coordination with the real offline whole-book gateway."""

import json
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import uuid7

import pytest
from test_prospective_whole import START, evidence, packet

from drift.historical import learning
from drift.manager.models import IngestBatch, SimulationSession
from drift.prospective import native_plan, native_worker, whole
from drift.prospective.config import TRADING_SYMBOLS

CANDIDATE = {
    "status": "held_out_replay_candidate",
    "largest_entry": {
        "symbol": "XOM",
        "seal_hash": "1" * 64,
        "fill_hash": "2" * 64,
        "price_evidence_id": "example:price",
        "reference_price": "100",
        "simulated_fill_price": "106",
        "difference_usd": "30",
    },
}


def _case(offset: int, category: str) -> learning.Scenario:
    opened = START + timedelta(days=offset)
    sessions = tuple(
        SimulationSession(
            local_date=day.date(), opened_at=day, closed_at=day + timedelta(hours=6)
        )
        for day in (opened, opened + timedelta(days=1))
    )
    first, second = sessions
    original = packet()
    primary = evidence("XOM", "research", opened).model_copy(
        update={"source_url": "https://www.sec.gov/example"}
    )
    closing_history = tuple(
        evidence(
            symbol, "close", opened - timedelta(days=index), price=str(100 - index)
        )
        for symbol in learning.ETF_SYMBOLS
        for index in range(1, 23)
    )
    opening = original.model_copy(
        update={
            "sessions": sessions,
            "portfolio_context": original.portfolio_context.model_copy(
                update={"as_of": opened}
            ),
            "evidence": (primary, *closing_history),
            "settlement_only_dates": (second.local_date,),
        }
    )

    def batch(at: datetime, role: str, price: str) -> IngestBatch:
        return IngestBatch(
            evidence=tuple(
                evidence(
                    symbol, role, at, price=price, available=at + timedelta(seconds=1)
                ).model_copy(
                    update={
                        "evidence_id": f"iex:{symbol}:{role}:{at.date()}",
                        "source_label": learning.IEX_BAR_SOURCE,
                    }
                )
                for symbol in TRADING_SYMBOLS
            ),
        )

    return learning.Scenario(
        category=category,
        opening=opening,
        decision=batch(first.opened_at, "trade", "100"),
        execution=batch(second.opened_at, "trade", "101"),
        valuation=batch(second.closed_at, "close", "102"),
        source_hashes={"fixture": "1" * 64},
    )


def _state(root: Path) -> Path:
    state = root / "learning"
    state.mkdir(mode=0o700)
    pool = state / "cases"
    pool.mkdir()
    for case in (_case(0, "first"), _case(35, "second")):
        (pool / f"{case.day}.json").write_text(case.model_dump_json())
    return state


def test_insufficient_evidence_and_fresh_cases_spend_nothing(tmp_path: Path) -> None:
    state = tmp_path / "learning"
    missing = learning.run(state, {"status": "insufficient_evidence"})
    assert missing["status"] == "insufficient_evidence"
    assert "No experiment inference was requested" in missing["owner_summary"]
    no_candidate = learning.run(state, {"status": "no_candidate"})
    assert no_candidate["status"] == "no_candidate"
    assert "with usable cited prices" in no_candidate["owner_summary"]
    assert "No experiment inference was requested" in no_candidate["owner_summary"]
    deferred = learning.run(state, CANDIDATE)
    assert deferred["status"] == "insufficient_fresh_cases"
    assert deferred["eligible_cases"] == 0
    assert "0 of 2 required fresh historical cases" in deferred["owner_summary"]
    assert not list(state.glob("*/protocol.json"))


def test_learning_refuses_an_existing_whole_book(tmp_path: Path) -> None:
    (tmp_path / whole.BOOK).touch()
    with pytest.raises(ValueError, match="separate research directory"):
        learning.run(tmp_path, CANDIDATE)
    assert not (tmp_path / ".pilot.lock").exists()


def test_learning_refuses_prices_labeled_as_a_different_feed() -> None:
    document = _case(0, "first").model_dump(mode="json")
    document["execution"]["evidence"][0]["source_label"] = "alpaca-bars-v2-sip-raw"
    with pytest.raises(ValueError, match="complete dated IEX price batch"):
        learning.Scenario.model_validate_json(json.dumps(document))


def test_learning_refuses_a_study_symlink_into_another_book(tmp_path: Path) -> None:
    research = _state(tmp_path)
    prospective = tmp_path / "prospective"
    prospective.mkdir()
    (prospective / whole.BOOK).write_bytes(b"original book")
    (research / "marginal-allocation-v1").symlink_to(
        prospective, target_is_directory=True
    )
    with pytest.raises(ValueError, match="study evidence must be local"):
        learning.run(research, CANDIDATE)
    assert list(prospective.iterdir()) == [prospective / whole.BOOK]


def test_learning_freezes_before_inference_and_never_retests_terminal_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _state(tmp_path)
    received: list[tuple[str, str]] = []
    ready = False

    def fake_generate(
        directory: Path, day: date, protocol_hash: str, prompt: bytes
    ) -> str:
        study = state / "marginal-allocation-v1"
        assert learning._digest((study / "protocol.json").read_bytes()) == protocol_hash
        if not ready:
            raise learning.QuotaDeferred("allowance refused")
        received.append((day.isoformat(), directory.name))
        context = json.loads(prompt[prompt.index(b"\n{") + 1 :])
        if directory.name == "judge":
            return json.dumps(
                {
                    label: {
                        "accurate": True,
                        "driver": False,
                        "alternative": False,
                        "reversal": False,
                        "rationale": "No comparison supported",
                    }
                    for label in context["inputs"]
                }
            )
        return json.dumps(
            {
                "receipt_hash": context["receipt"]["review_hash"],
                "thesis": "Cash hold.",
                "actions": [],
            }
        )

    monkeypatch.setattr(learning, "_generate", fake_generate)
    deferred = learning.run(state, CANDIDATE)
    assert deferred["status"] == "quota_deferred"
    assert "allowance refused" in deferred["owner_summary"]
    assert "0 completed worker turns" in deferred["owner_summary"]
    assert received == []
    with monkeypatch.context() as changed_gate:
        changed_gate.setattr(learning, "DOWNSIDE_TOLERANCE", Decimal("50"))
        with pytest.raises(ValueError, match="frozen protocol"):
            learning.run(state, CANDIDATE)
    ready = True
    result = learning.run(state, {"status": "no_candidate"})
    assert result["status"] == "completed"
    assert result["disposition"] == "reject"
    assert len(received) == 5
    for row in result["cases"]:
        assert row["baseline"]["pnl"] == row["lesson"]["pnl"] == "0"
        assert row["spy"]["pnl"] == "18"
        assert row["spy"]["fees"] == "1"
    repeated = learning.run(state, CANDIDATE)
    assert repeated["status"] == "already_evaluated"
    assert result["owner_summary"] in repeated["owner_summary"]
    assert "Reasoning score 0/3 to 0/3" in result["owner_summary"]
    assert len(received) == 5


@pytest.mark.parametrize("weekly,short", [(87, 12), (60, 84)])
def test_reserve_refuses_either_window(weekly: int, short: int) -> None:
    now = datetime(2030, 6, 1, tzinfo=UTC)
    reset = int((now + timedelta(days=1)).timestamp())
    response = {
        "ordinaryUsageAllowed": True,
        "rateLimitsByLimitId": {"codex": {}},
        "rateLimits": {
            "limitId": "codex",
            "primary": {
                "usedPercent": weekly,
                "windowDurationMins": 10080,
                "resetsAt": reset,
            },
            "secondary": {
                "usedPercent": short,
                "windowDurationMins": 300,
                "resetsAt": reset,
            },
            "spendControlReached": False,
            "individualLimit": None,
            "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        },
    }

    class FakeWorker:
        def call(self, method: str, _: Any) -> dict[str, Any]:
            assert method == "account/rateLimits/read"
            return response

    with pytest.raises(learning.QuotaDeferred, match="reserve"):
        learning._quota(cast(native_worker.WorkerSession, FakeWorker()), now)


def test_existing_claim_recovers_without_a_second_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = date(2030, 1, 2)
    directory = tmp_path / "turn"
    prompt = b"frozen offline prompt"
    study = "b" * 64
    session_id, turn_id = uuid7(), uuid7()
    calls = 0

    def configure(
        cwd: Path, request_id: Any, frozen: bytes
    ) -> native_worker.WorkerConfiguration:
        return native_worker.WorkerConfiguration(
            request_id=request_id,
            cwd=cwd,
            binary=tmp_path / "worker",
            review_sha256=learning._digest(frozen),
            instructions_sha256="c" * 64,
            bootstrap_sha256="d" * 64,
            disabled_mcp_servers=(),
        )

    class TestWorker:
        def start(self, _: Any) -> Any:
            return session_id, native_worker.WorkerUsage(used_percent=(5.0,))

        def plan(self, session: Any, text: bytes) -> Any:
            nonlocal calls
            assert session == session_id and text == prompt
            calls += 1
            return turn_id, native_worker.WorkerUsage(used_percent=(6.0,))

    @contextmanager
    def worker(_: Any) -> Any:
        yield TestWorker()

    def recover(_: Path, __: date, claim: native_plan.TurnClaim) -> Any:
        assert claim.session_id == session_id
        if calls == 1 and not recovered:
            raise InterruptedError("interrupted after completion receipt")
        return type("Reply", (), {"answer": "original reply"})()

    monkeypatch.setattr(native_worker, "configuration", configure)
    monkeypatch.setattr(native_worker, "open_worker", worker)
    monkeypatch.setattr(learning, "_quota", lambda *_: {"windows": []})
    monkeypatch.setattr(native_plan, "recover_reply", recover)
    recovered = False
    with pytest.raises(InterruptedError):
        learning._generate(directory, day, study, prompt)
    assert (directory / f"plan-worker-completion-{day}.json").is_file()
    recovered = True
    assert learning._generate(directory, day, study, prompt) == "original reply"
    assert calls == 1

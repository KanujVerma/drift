"""Reserve one native plan turn and recover the original reply without inference."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import threading
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from drift.domain.common import UUID7, FrozenModel, SHA256Hash, UTCDateTime
from drift.prospective.window import _immutable_write

type ModelProvider = Literal["openai", "openai_token_sharing"]


class TurnClaim(FrozenModel):
    session_id: UUID7
    review_hash: SHA256Hash
    prompt_sha256: SHA256Hash
    claimed_at: UTCDateTime
    model_provider: ModelProvider = Field(
        "openai", exclude_if=lambda value: value == "openai"
    )


class TurnReply(FrozenModel):
    claim: TurnClaim
    turn_id: UUID7
    started_at: UTCDateTime
    completed_at: UTCDateTime
    answer: str


def claim_path(state: Path, day: date) -> Path:
    return state / f"plan-turn-{day.isoformat()}.json"


def claim_turn(
    state: Path,
    day: date,
    review_hash: str,
    session_id: UUID,
    prompt: bytes,
    now: datetime,
    model_provider: ModelProvider = "openai",
) -> dict[str, Any]:
    path = claim_path(state, day)
    prior = load_claim(state, day)
    digest = hashlib.sha256(prompt).hexdigest()
    if prior is not None:
        if (
            prior.review_hash,
            prior.session_id,
            prior.prompt_sha256,
            prior.model_provider,
        ) != (
            review_hash,
            session_id,
            digest,
            model_provider,
        ):
            raise ValueError("a different native turn is already claimed for this date")
        return {"status": "already_claimed", "claim": prior.model_dump(mode="json")}
    claim = TurnClaim(
        session_id=session_id,
        review_hash=review_hash,
        prompt_sha256=digest,
        claimed_at=now,
        model_provider=model_provider,
    )
    created = _immutable_write(path, claim.model_dump_json().encode())
    status = "claimed" if created else "already_claimed"
    return {"status": status, "claim": claim.model_dump(mode="json")}


def load_claim(state: Path, day: date) -> TurnClaim | None:
    path = claim_path(state, day)
    if not path.exists():
        return None
    return TurnClaim.model_validate_json(path.read_bytes())


def recover_reply(state: Path, day: date, claim: TurnClaim) -> TurnReply:
    path = state / f"plan-reply-{day.isoformat()}.json"
    thread = _thread_read(claim.session_id)
    turns = thread["turns"]
    if (
        thread["id"] != str(claim.session_id)
        or thread["model"] != "gpt-6.2-sol"
        or thread["modelProvider"] != claim.model_provider
        or thread["reasoningEffort"] != "xhigh"
        or len(turns) != 1
    ):
        raise ValueError(
            "native thread lacks a sole turn with the configured Sol route"
        )
    (turn,) = turns
    if turn["status"] != "completed" or turn.get("itemsView") != "full":
        raise ValueError("the original native turn is unresolved")
    started = _when(turn.get("startedAt"))
    completed = _when(turn.get("completedAt"))
    if started < claim.claimed_at.replace(microsecond=0) or completed < started:
        raise ValueError("native turn timestamps do not match the claim")
    inputs = [item for item in turn["items"] if item["type"] == "userMessage"]
    if len(inputs) != 1 or len(inputs[0]["content"]) != 1:
        raise ValueError("native turn does not contain the exact claimed input")
    (source,) = inputs[0]["content"]
    if (
        source.get("type") != "text"
        or hashlib.sha256(source["text"].encode()).hexdigest() != claim.prompt_sha256
    ):
        raise ValueError("native turn does not contain the exact claimed input")
    if any(
        item["type"] not in {"userMessage", "reasoning", "agentMessage"}
        for item in turn["items"]
    ):
        raise ValueError("native planning turn contains an unexpected tool action")
    finals = [
        item["text"]
        for item in turn["items"]
        if item["type"] == "agentMessage" and item.get("phase") == "final_answer"
    ]
    if len(finals) != 1 or not finals[0].strip():
        raise ValueError("native final answer is unavailable or ambiguous")
    reply = TurnReply(
        claim=claim,
        turn_id=UUID(turn["id"]),
        started_at=started,
        completed_at=completed,
        answer=finals[0],
    )
    if path.exists() and TurnReply.model_validate_json(path.read_bytes()) != reply:
        raise ValueError("the retained reply differs from the original native reply")
    if not path.exists():
        _immutable_write(path, reply.model_dump_json().encode())
    return reply


def _when(stamp: object) -> datetime:
    if type(stamp) is not int or stamp < 0:
        raise ValueError("native turn timestamp is unavailable")
    return datetime.fromtimestamp(stamp, UTC)


def _thread_read(session_id: UUID) -> dict[str, Any]:
    """Call only the local read RPC, with no route to start or resume a turn."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"}
    }
    with subprocess.Popen(
        ["codex", "app-server", "-c", 'forced_login_method="chatgpt"'],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        assert process.stdin is not None and process.stdout is not None
        incoming: queue.Queue[bytes] = queue.Queue()
        output = process.stdout

        def read() -> None:
            for line in output:
                incoming.put(line)
            incoming.put(b"")

        threading.Thread(target=read, daemon=True).start()
        deadline = time.monotonic() + 15

        def send(
            method: Literal["initialize", "initialized", "thread/read"],
            params: dict[str, Any],
            request_id: int | None = None,
        ) -> None:
            request: dict[str, Any] = {"method": method, "params": params}
            if request_id is not None:
                request["id"] = request_id
            assert process.stdin is not None
            process.stdin.write(json.dumps(request).encode() + b"\n")
            process.stdin.flush()

        def receive(request_id: int) -> dict[str, Any]:
            while remaining := max(0, deadline - time.monotonic()):
                try:
                    raw = incoming.get(timeout=remaining)
                except queue.Empty:
                    break
                if not raw:
                    break
                response = json.loads(raw)
                if response.get("id") == request_id:
                    result = response.get("result")
                    if not isinstance(result, dict):
                        raise ValueError(
                            "Codex could not read the original native thread"
                        )
                    return result
            raise ValueError("Codex did not return the original native thread")

        try:
            send(
                "initialize",
                {"clientInfo": {"name": "drift_recovery", "version": "1.0"}},
                1,
            )
            receive(1)
            send("initialized", {})
            send("thread/read", {"threadId": str(session_id), "includeTurns": True}, 2)
            thread = receive(2).get("thread")
            if not isinstance(thread, dict):
                raise ValueError("Codex did not return a thread record")
            return thread
        finally:
            process.kill()

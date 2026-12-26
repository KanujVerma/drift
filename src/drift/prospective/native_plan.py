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
from uuid import UUID, uuid7

from pydantic import Field, model_validator

from drift.domain.common import UUID7, FrozenModel, SHA256Hash, UTCDateTime
from drift.prospective.file_review import AuthorityRead, FileReview, verify_delivery
from drift.prospective.native_worker import (
    WorkerConfiguration,
    WorkerUsage,
    verify_inline_trace,
)
from drift.prospective.window import _immutable_write

type ModelProvider = Literal["openai", "openai_token_sharing"]


class TurnClaim(FrozenModel):
    session_id: UUID7 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    frozen_file: FileReview | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    review_hash: SHA256Hash
    prompt_sha256: SHA256Hash
    claimed_at: UTCDateTime
    model_provider: ModelProvider = Field(
        "openai", exclude_if=lambda value: value == "openai"
    )
    worker: WorkerConfiguration | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    usage_before: WorkerUsage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    timer_message_id: str | None = Field(
        default=None,
        pattern=r"^scheduled-task-message:scheduled-task:[0-9a-f-]{36}:\d+:scheduled$",
        exclude_if=lambda value: value is None,
    )
    experiment_sha256: SHA256Hash | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_identity(self) -> TurnClaim:
        worker_origins = sum(
            value is not None
            for value in (self.timer_message_id, self.experiment_sha256)
        )
        if (
            (self.session_id is None) == (self.frozen_file is None)
            or (
                self.frozen_file is not None
                and self.model_provider != "openai_token_sharing"
            )
            or (self.worker is None) != (self.usage_before is None)
            or worker_origins != int(self.worker is not None)
            or (
                self.worker is not None
                and (self.session_id is None or self.model_provider != "openai")
            )
        ):
            raise ValueError(
                "claim requires a native session or a managed frozen review"
            )
        return self


class TurnReply(FrozenModel):
    claim: TurnClaim
    session_id: UUID7 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    turn_id: UUID7
    started_at: UTCDateTime
    completed_at: UTCDateTime
    answer: str
    trace_sha256: SHA256Hash | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    usage_after: WorkerUsage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkerCompletion(FrozenModel):
    session_id: UUID7
    turn_id: UUID7
    usage_after: WorkerUsage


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
    *,
    worker: WorkerConfiguration | None = None,
    usage_before: WorkerUsage | None = None,
    timer_message_id: str | None = None,
    experiment_sha256: str | None = None,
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
            prior.worker,
            prior.usage_before,
            prior.timer_message_id,
            prior.experiment_sha256,
        ) != (
            review_hash,
            session_id,
            digest,
            model_provider,
            worker,
            usage_before,
            timer_message_id,
            experiment_sha256,
        ):
            raise ValueError("a different native turn is already claimed for this date")
        return {"status": "already_claimed", "claim": prior.model_dump(mode="json")}
    claim = TurnClaim(
        session_id=session_id,
        review_hash=review_hash,
        prompt_sha256=digest,
        claimed_at=now,
        model_provider=model_provider,
        worker=worker,
        usage_before=usage_before,
        timer_message_id=timer_message_id,
        experiment_sha256=experiment_sha256,
    )
    created = _immutable_write(path, claim.model_dump_json().encode())
    if created:
        _sync_state(state)
    status = "claimed" if created else "already_claimed"
    return {"status": status, "claim": claim.model_dump(mode="json")}


def claim_file_turn(
    state: Path,
    day: date,
    review_hash: str,
    receipt: bytes,
    now: datetime,
    *,
    timer_task_id: str | None = None,
    authority: AuthorityRead | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    prior = load_claim(state, day)
    resolved_cwd = (cwd or Path.cwd()).resolve()
    if prior is not None:
        if (
            prior.frozen_file is None
            or prior.review_hash != review_hash
            or prior.frozen_file.read_frozen() != receipt
            or prior.frozen_file.timer_task_id != timer_task_id
            or prior.frozen_file.authority != authority
            or prior.frozen_file.cwd != resolved_cwd
        ):
            raise ValueError("a different native turn is already claimed for this date")
        return {"status": "already_claimed", "claim": prior.model_dump(mode="json")}
    digest = hashlib.sha256(receipt).hexdigest()
    path = state.resolve() / f"frozen-review-{day.isoformat()}-{digest}.json"
    _immutable_write(path, receipt)
    file = FileReview(
        request_id=uuid7(),
        path=path,
        sha256=digest,
        cwd=resolved_cwd,
        timer_task_id=timer_task_id,
        authority=authority,
    )
    message = file.prompt()
    claim = TurnClaim(
        frozen_file=file,
        review_hash=review_hash,
        prompt_sha256=hashlib.sha256(
            (file.native_prefix + message).encode()
        ).hexdigest(),
        claimed_at=now,
        model_provider="openai_token_sharing",
    )
    if not _immutable_write(claim_path(state, day), claim.model_dump_json().encode()):
        return {"status": "already_claimed", "claim": claim.model_dump(mode="json")}
    _sync_state(state)
    return {
        "status": "claimed",
        "claim": claim.model_dump(mode="json"),
        "message": message,
    }


def _sync_state(state: Path) -> None:
    directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def record_worker_completion(
    state: Path, day: date, session: UUID, turn: UUID, usage: WorkerUsage
) -> None:
    completion = WorkerCompletion(session_id=session, turn_id=turn, usage_after=usage)
    _immutable_write(
        state / f"plan-worker-completion-{day}.json",
        completion.model_dump_json().encode(),
    )
    _sync_state(state)


def load_claim(state: Path, day: date) -> TurnClaim | None:
    path = claim_path(state, day)
    if not path.exists():
        return None
    return TurnClaim.model_validate_json(path.read_bytes())


def recover_reply(
    state: Path, day: date, claim: TurnClaim, *, frozen: bytes | None = None
) -> TurnReply:
    path = state / f"plan-reply-{day.isoformat()}.json"
    file = claim.frozen_file
    session = (
        claim.session_id if file is None else _find_file_session(file, claim.claimed_at)
    )
    assert session is not None
    thread = _thread_read(session)
    turns = thread["turns"]
    if (
        thread["id"] != str(session)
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
    if (
        claim.worker is not None
        and frozen is not None
        and (claim.worker.prompt(frozen) != source["text"].encode())
    ):
        raise ValueError("the original worker input differs from the frozen review")
    if file is None and any(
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
    (answer,) = finals
    trace_sha256 = (
        verify_delivery(file, thread, turn, answer)
        if file is not None
        else verify_inline_trace(
            thread, turn, claim.prompt_sha256, answer, claim.worker
        )
    )
    usage_after = None
    if claim.worker is not None:
        completion = WorkerCompletion.model_validate_json(
            (state / f"plan-worker-completion-{day}.json").read_bytes()
        )
        if (completion.session_id, str(completion.turn_id)) != (session, turn["id"]):
            raise ValueError("worker completion does not match the exact native turn")
        usage_after = completion.usage_after
    reply = TurnReply(
        claim=claim,
        session_id=session if file is not None else None,
        turn_id=UUID(turn["id"]),
        started_at=started,
        completed_at=completed,
        answer=answer,
        trace_sha256=trace_sha256,
        usage_after=usage_after,
    )
    if path.exists():
        saved = TurnReply.model_validate_json(path.read_bytes())
        if saved != reply and not (
            file is None
            and claim.worker is None
            and saved == reply.model_copy(update={"trace_sha256": None})
        ):
            raise ValueError(
                "the retained reply differs from the original native reply"
            )
    else:
        _immutable_write(path, reply.model_dump_json().encode())
        _sync_state(state)
    return reply


def _when(stamp: object) -> datetime:
    if type(stamp) is not int or stamp < 0:
        raise ValueError("native turn timestamp is unavailable")
    return datetime.fromtimestamp(stamp, UTC)


def _find_file_session(file: FileReview, claimed_at: datetime) -> UUID:
    matches: set[UUID] = set()
    earliest = int(claimed_at.timestamp())
    for archived in (False, True):
        cursor = None
        while True:
            page = _history_read(
                "thread/list",
                {
                    "cwd": str(file.cwd),
                    "modelProviders": ["openai_token_sharing"],
                    "sourceKinds": ["vscode", "appServer"],
                    "sortKey": "created_at",
                    "useStateDbOnly": True,
                    "archived": archived,
                    "cursor": cursor,
                },
            )
            rows = page["data"]
            for row in rows:
                if row["createdAt"] < earliest:
                    break
                if (row.get("preview") or "").startswith(
                    file.native_prefix + file.marker
                ):
                    matches.add(UUID(row["id"]))
            next_cursor = page["nextCursor"]
            if next_cursor is None or not rows or rows[-1]["createdAt"] < earliest:
                break
            if cursor == next_cursor:
                raise ValueError("Codex history pagination did not advance")
            cursor = next_cursor
    if len(matches) != 1:
        raise ValueError("the frozen review does not match exactly one native session")
    return matches.pop()


def _thread_read(session_id: UUID) -> dict[str, Any]:
    thread = _history_read(
        "thread/read", {"threadId": str(session_id), "includeTurns": True}
    ).get("thread")
    if not isinstance(thread, dict):
        raise ValueError("Codex did not return a thread record")
    return thread


def _history_read(
    method: Literal["thread/read", "thread/list"], params: dict[str, Any]
) -> dict[str, Any]:
    """Read local history without starting or resuming a turn."""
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
            method: Literal["initialize", "initialized", "thread/read", "thread/list"],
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
            send(method, params, 2)
            return receive(2)
        finally:
            process.kill()

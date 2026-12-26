"""Exercise file-backed recovery through native claim and history readback."""

from __future__ import annotations

import json
import shlex
import sqlite3
import subprocess
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid7

import pytest

from drift.prospective import native_plan
from drift.prospective.file_review import AuthorityRead, _direct_owner_message, _poll
from drift.prospective.window import _immutable_write


@pytest.fixture
def managed_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    now = datetime.now(UTC)
    day = now.date()
    body = (
        '{"plan_schema":{}, "evidence":[\n"'
        + "a" * 14_500
        + '",\n"'
        + "b" * 14_500
        + '"]}\n'
    ).encode()
    claimed = native_plan.claim_file_turn(tmp_path, day, "a" * 64, body, now)
    assert claimed["status"] == "claimed"
    claim = native_plan.load_claim(tmp_path, day)
    assert claim is not None and claim.frozen_file is not None
    file = claim.frozen_file
    output = subprocess.run(
        shlex.split(file.reader),
        input=b"\n",
        capture_output=True,
        check=True,
    ).stdout.decode()
    first, second = output.split("BEGIN FROZEN REVIEW PAGE 2/", 1)
    second = "BEGIN FROZEN REVIEW PAGE 2/" + second
    native = uuid7()
    turn = uuid7()
    started = int(now.timestamp()) + 2
    answer = '{"receipt_hash":"frozen","actions":[]}'
    path = tmp_path / "rollout.jsonl"

    def event(kind: str, **fields: Any) -> dict[str, Any]:
        return {
            "type": "event_msg",
            "payload": {"type": kind, "turn_id": str(turn), **fields},
        }

    def response(kind: str, **fields: Any) -> dict[str, Any]:
        return {"type": "response_item", "payload": {"type": kind, **fields}}

    rows = [
        event("task_started"),
        {
            "type": "turn_context",
            "payload": {
                "turn_id": str(turn),
                "approval_policy": "untrusted",
                "model": "gpt-6.2-sol",
                "effort": "xhigh",
                "approvals_reviewer": "user",
                "cwd": str(file.cwd),
                "sandbox_policy": {"type": "read-only"},
                "permission_profile": {
                    "network": "restricted",
                    "file_system": {
                        "type": "restricted",
                        "entries": [{"access": "read"}],
                    },
                },
            },
        },
        response(
            "custom_tool_call",
            name="exec",
            status="completed",
            call_id="start",
            input=file.reader_cell(),
        ),
        response(
            "custom_tool_call_output",
            call_id="start",
            output="Script running with cell ID g3:1\nOutput:\n",
        ),
        response(
            "function_call",
            name="wait",
            status="completed",
            call_id="wait",
            arguments='{"cell_id":"g3:1","yield_time_ms":1000}',
        ),
        response(
            "function_call_output",
            call_id="wait",
            output=[{"type": "input_text", "text": first.replace("\n", "\r\r\n")}],
        ),
        response(
            "custom_tool_call",
            name="exec",
            status="completed",
            call_id="page",
            input=_poll("\n"),
        ),
        response(
            "custom_tool_call_output",
            call_id="page",
            output=[{"type": "input_text", "text": second}],
        ),
        response(
            "message",
            role="assistant",
            phase="final_answer",
            content=[{"type": "output_text", "text": answer}],
        ),
        event("task_complete"),
    ]

    items: list[dict[str, Any]] = [
        {
            "type": "userMessage",
            "content": [
                {"type": "text", "text": file.native_prefix + claimed["message"]}
            ],
        },
        {
            "type": "commandExecution",
            "id": "cmd-pinned",
            "status": "completed",
            "exitCode": 0,
            "command": shlex.join(["/bin/zsh", "-c", file.reader]),
            "cwd": str(file.cwd),
        },
        {"type": "agentMessage", "phase": "final_answer", "text": answer},
    ]

    def write_history() -> None:
        prompt = response(
            "message",
            role="user",
            content=[{"type": "input_text", "text": items[0]["content"][0]["text"]}],
        )
        delivered = [*rows[:2], prompt, *rows[2:]]
        path.write_text("\n".join(json.dumps(row) for row in delivered) + "\n")

    write_history()
    thread = {
        "id": str(native),
        "path": str(path),
        "model": "gpt-6.2-sol",
        "modelProvider": "openai_token_sharing",
        "reasoningEffort": "xhigh",
        "turns": [
            {
                "id": str(turn),
                "status": "completed",
                "itemsView": "full",
                "startedAt": started,
                "completedAt": started + 1,
                "items": items,
            }
        ],
    }
    listed = [
        {
            "id": str(native),
            "preview": file.native_prefix + file.marker,
            "createdAt": started,
        }
    ]
    approvals = tmp_path / "userdata"
    approvals.mkdir()
    with sqlite3.connect(approvals / "statev2.sqlite") as db:
        db.executescript("""
          CREATE TABLE orchestration_v2_projection_provider_threads
            (provider_thread_id TEXT, payload_json TEXT);
          CREATE TABLE orchestration_v2_projection_provider_turns
            (provider_turn_id TEXT, provider_thread_id TEXT,
             thread_id TEXT, payload_json TEXT);
          CREATE TABLE orchestration_v2_projection_runtime_requests
            (provider_turn_id TEXT, thread_id TEXT, kind TEXT,
             status TEXT, payload_json TEXT);
        """)
        db.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?)",
            (
                "provider-thread",
                json.dumps({"nativeThreadRef": {"nativeId": str(native)}}),
            ),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?)",
            (
                "provider-turn",
                "provider-thread",
                "thread",
                json.dumps({"nativeTurnRef": {"nativeId": str(turn)}}),
            ),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests "
            "VALUES (?,?,?,?,?)",
            (
                "provider-turn",
                "thread",
                "command",
                "resolved",
                json.dumps(
                    {
                        "decision": "accept",
                        "nativeRequestRef": {"nativeId": "cmd-pinned"},
                    }
                ),
            ),
        )
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    monkeypatch.setattr(native_plan, "_thread_read", lambda session: thread)

    def list_history(method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "thread/list"
        assert params["modelProviders"] == ["openai_token_sharing"]
        assert params["cwd"] == str(file.cwd)
        return {"data": [] if params["archived"] else listed, "nextCursor": None}

    monkeypatch.setattr(native_plan, "_history_read", list_history)
    return dict(
        state=tmp_path,
        day=day,
        claim=claim,
        native=native,
        body=body,
        rows=rows,
        listed=listed,
        items=items,
        answer=answer,
        write_history=write_history,
    )


def recover(case: dict[str, Any]) -> native_plan.TurnReply:
    return native_plan.recover_reply(case["state"], case["day"], case["claim"])


def test_reader_output_may_arrive_in_model_visible_fragments(
    managed_review: dict[str, Any],
) -> None:
    case = managed_review
    rows = case["rows"]
    page = rows[-3]["payload"]["output"][0]["text"]
    rows[-3]["payload"]["output"][0]["text"] = page[:127]
    rows[-2:-2] = [
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "status": "completed",
                "call_id": "tail",
                "input": _poll(""),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "tail",
                "output": [
                    {
                        "type": "input_text",
                        "text": "Script completed\nWall time 0.0 seconds\nOutput:\n",
                    },
                    {"type": "input_text", "text": page[127:]},
                ],
            },
        },
    ]
    case["write_history"]()
    assert recover(case).answer == case["answer"]


def test_reader_preserves_output_before_wait(managed_review: dict[str, Any]) -> None:
    case = managed_review
    pending = case["rows"][3]["payload"]
    final = case["rows"][5]["payload"]["output"][0]
    page = final["text"]
    pending["output"] += page[:400]
    final["text"] = page[400:]
    case["write_history"]()
    assert recover(case).answer == case["answer"]


def test_exact_file_review_and_idempotent_claim(managed_review: dict[str, Any]) -> None:
    case = managed_review
    claim = case["claim"]
    repeated = native_plan.claim_file_turn(
        case["state"], case["day"], claim.review_hash, case["body"], claim.claimed_at
    )
    assert repeated["status"] == "already_claimed"
    assert "message" not in repeated
    reply = recover(case)
    assert reply.answer == case["answer"]
    assert reply.session_id == case["native"]
    assert reply.trace_sha256 is not None
    assert recover(case) == reply


@pytest.mark.parametrize(
    ("defect", "expected"),
    [
        ("changed_file", "differs from the claimed review"),
        ("extra_native_tool", "unrelated tool action"),
        ("full_access", "supervised read-only permissions"),
        ("t3_auto", "supervised read-only permissions"),
        ("missing_approval", "exact one-time T3 approval"),
        ("session_approval", "exact one-time T3 approval"),
        ("rewritten_cell", "unrelated tool action"),
        ("extra_raw_request", "ambiguous raw request"),
        ("extra_raw_instruction", "unexpected raw instruction"),
        ("unbound_bootstrap", "unexpected raw instruction"),
        ("filtered_page", "complete exact frozen review"),
        ("duplicated_page", "missing, reordered or duplicated"),
        ("compaction", "compacted the frozen review"),
        ("extra_session", "match exactly one native session"),
        ("extra_answer", "unavailable or ambiguous"),
        ("early_answer", "a tool after the final answer"),
    ],
)
def test_file_recovery_rejects_uncertain_delivery(
    managed_review: dict[str, Any], defect: str, expected: str
) -> None:
    case = managed_review
    rows = case["rows"]
    match defect:
        case "changed_file":
            case["claim"].frozen_file.path.write_text("different evidence")
        case "extra_native_tool":
            case["items"].append({"type": "webSearch"})
        case "session_approval":
            with sqlite3.connect(case["state"] / "userdata/statev2.sqlite") as db:
                db.execute(
                    "UPDATE orchestration_v2_projection_runtime_requests "
                    "SET payload_json=json_set(payload_json,'$.decision',?)",
                    ("acceptForSession",),
                )
        case "missing_approval":
            with sqlite3.connect(case["state"] / "userdata/statev2.sqlite") as db:
                db.execute("DELETE FROM orchestration_v2_projection_runtime_requests")
        case "full_access":
            rows[1]["payload"]["sandbox_policy"]["type"] = "danger-full-access"
        case "t3_auto":
            rows[1]["payload"].update(
                approval_policy="on-request",
                approvals_reviewer="auto_review",
                sandbox_policy={"type": "workspace-write"},
                permission_profile={
                    "network": "restricted",
                    "file_system": {
                        "type": "restricted",
                        "entries": [{"access": "read"}, {"access": "write"}],
                    },
                },
            )
        case "rewritten_cell":
            rows[2]["payload"]["input"] += " text('unrelated');"
        case "extra_raw_request" | "extra_raw_instruction" | "unbound_bootstrap":
            role = "user" if defect == "extra_raw_request" else "developer"
            rows.insert(
                1 if defect == "unbound_bootstrap" else 2,
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": role,
                        "content": [{"type": "input_text", "text": "unexpected input"}],
                    },
                },
            )
        case "filtered_page":
            rows[-3]["payload"]["output"] = "Page 2 read; summary only."
        case "duplicated_page":
            rows[-3]["payload"]["output"] *= 2
        case "compaction":
            rows.insert(-1, {"type": "compacted", "payload": {}})
        case "extra_session":
            case["listed"].append({**case["listed"][0], "id": str(uuid7())})
        case "early_answer":
            rows.insert(6, rows.pop(-2))
        case "extra_answer":
            case["items"].append(deepcopy(case["items"][-1]))
    case["write_history"]()
    with pytest.raises(ValueError, match=expected):
        recover(case)
    assert not (case["state"] / f"plan-reply-{case['day']}.json").exists()


def test_failed_claim_write_does_not_block_a_new_frozen_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    day = now.date()
    first = b'{"plan_schema": {}, "case":"first"}\n'
    second = b'{"plan_schema": {}, "case":"second"}\n'
    persist = _immutable_write

    def fail_claim(path: Path, data: bytes) -> bool:
        if path == native_plan.claim_path(tmp_path, day):
            raise OSError("claim unavailable")
        return persist(path, data)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(native_plan, "_immutable_write", fail_claim)
        with pytest.raises(OSError, match="claim unavailable"):
            native_plan.claim_file_turn(tmp_path, day, "a" * 64, first, now)
    assert native_plan.load_claim(tmp_path, day) is None
    result = native_plan.claim_file_turn(tmp_path, day, "b" * 64, second, now)
    assert result["status"] == "claimed"
    assert Path(result["claim"]["frozen_file"]["path"]).read_bytes() == second


def test_scheduled_envelope_requires_the_bound_timer_origin(
    managed_review: dict[str, Any],
) -> None:
    case = managed_review
    task_id = f"scheduled-task:{uuid7()}"
    claim = case["claim"]
    old = claim.frozen_file
    file = old.model_copy(update={"timer_task_id": task_id})
    prompt = file.native_prefix + file.prompt()

    case["claim"] = claim.model_copy(
        update={
            "frozen_file": file,
            "prompt_sha256": sha256(prompt.encode()).hexdigest(),
        }
    )
    case["items"][0]["content"][0]["text"] = prompt
    case["listed"][0]["preview"] = file.native_prefix + file.marker
    case["write_history"]()

    with sqlite3.connect(case["state"] / "userdata/statev2.sqlite") as db:
        db.executescript("""
          ALTER TABLE orchestration_v2_projection_provider_turns
            ADD COLUMN run_attempt_id TEXT;
          UPDATE orchestration_v2_projection_provider_turns
            SET run_attempt_id='attempt';
          CREATE TABLE orchestration_v2_projection_run_attempts
            (attempt_id TEXT, thread_id TEXT, run_id TEXT);
          INSERT INTO orchestration_v2_projection_run_attempts
            VALUES ('attempt','thread','run');
          CREATE TABLE orchestration_v2_projection_runs
            (run_id TEXT, payload_json TEXT);
        """)
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES ('run',?)",
            (
                json.dumps(
                    {"userMessageId": f"scheduled-task-message:{task_id}:1:manual"}
                ),
            ),
        )
        db.commit()
        with pytest.raises(ValueError, match="claimed timer"):
            recover(case)
        db.execute(
            "UPDATE orchestration_v2_projection_runs SET payload_json=?",
            (
                json.dumps(
                    {"userMessageId": f"scheduled-task-message:{task_id}:1:scheduled"}
                ),
            ),
        )

    assert recover(case).answer == case["answer"]


def test_scheduled_prompt_cannot_substitute_for_a_direct_owner_message() -> None:
    thread = "mcp:launch:owner"
    message_id = str(uuid7())
    item_id = f"turn-item:message:{message_id}"
    row = {
        "itemId": item_id,
        "messageId": message_id,
        "createdBy": "user",
        "type": "user_message",
        "creationSource": "web",
        "sourceThreadId": thread,
    }
    assert _direct_owner_message(row, AuthorityRead(thread_id=thread, item_id=item_id))
    scheduled_id = f"scheduled-task-message:scheduled-task:{uuid7()}:1:scheduled"
    scheduled = {
        **row,
        "messageId": scheduled_id,
        "itemId": f"turn-item:message:{scheduled_id}",
    }
    actual = AuthorityRead(thread_id=thread, item_id=scheduled["itemId"])
    assert not _direct_owner_message(scheduled, actual)


def test_claim_file_turn_rejects_mismatched_binding_fields(tmp_path: Path) -> None:
    from datetime import date

    day = date(2026, 11, 27)
    now = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
    body = b'{"plan_schema":{},"evidence":[]}'
    task_1 = f"scheduled-task:{uuid7()}"
    task_2 = f"scheduled-task:{uuid7()}"
    authority = AuthorityRead(thread_id="t1", item_id="i1")
    native_plan.claim_file_turn(
        tmp_path,
        day,
        "a" * 64,
        body,
        now,
        timer_task_id=task_1,
        authority=authority,
        cwd=tmp_path,
    )
    for bad_task, bad_authority, bad_cwd in (
        (task_2, authority, tmp_path),
        (task_1, AuthorityRead(thread_id="t2", item_id="i1"), tmp_path),
        (task_1, authority, tmp_path / "other"),
    ):
        with pytest.raises(ValueError, match="already claimed"):
            native_plan.claim_file_turn(
                tmp_path,
                day,
                "a" * 64,
                body,
                now,
                timer_task_id=bad_task,
                authority=bad_authority,
                cwd=bad_cwd,
            )

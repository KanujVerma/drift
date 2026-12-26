"""The standalone subscription planner and its native execution evidence."""

from __future__ import annotations

import hashlib
import html
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import Field, FiniteFloat

from drift.domain.common import UUID7, FrozenModel, SHA256Hash

MODEL: Final = "gpt-6.2-sol"
EFFORT: Final = "xhigh"
PROFILE = "driftcycle"
VERSION = "0.175.0"
LINUX = sys.platform == "linux"
HELPER_DIRECTORY = "arg0-linux" if LINUX else "arg0-macos"
BINARY_SHA256: Final = (
    "fa832e9d70ff4dd36ae29ac1fa3bfa58f37d4a54e5c0ebfa7b05829bdadf28b0"
    if LINUX
    else "6cfdeff82cf52e5495ccb87d4a319c212f8e1f547c80eb085fba5845598a28b8"
)
BOOTSTRAP_SHA256 = (
    "aee8f3b8044f69f4699c5b519637975394b6c9d4cf88f321fdcd95e03595efd6"
    if LINUX
    else "1ec1612e2ac519360529e0a2236e0a9a4f020fbcdde1c662080dc6a23de14980"
)
V1_BOOTSTRAP_SHA256 = "64ffadbe63c0c1c3a204e5aab256f3c514aedfd128c7f7464e749b83caa3886f"
FEATURES_DISABLED = (
    "code_mode_host",
    "shell_tool",
    "apps",
    "plugins",
    "remote_plugin",
    "browser_use",
    "browser_use_external",
    "in_app_browser",
    "hooks",
    "goals",
    "multi_agent",
    "multi_agent_v2",
    "shell_snapshot",
    "shell_snapshot_v2",
    "image_generation",
    "memories",
    "fast_mode",
)
READ_ONLY_ITEMS = {"UserMessage", "Reasoning", "AgentMessage"}


class WorkerConfiguration(FrozenModel):
    contract: Literal[
        "codex-0.175.0-driftcycle-v1",
        "codex-0.175.0-driftcycle-v2",
        "codex-0.175.0-driftcycle-v3",
    ] = "codex-0.175.0-driftcycle-v2"
    request_id: UUID7
    cwd: Path
    binary: Path
    binary_sha256: Literal[
        "6cfdeff82cf52e5495ccb87d4a319c212f8e1f547c80eb085fba5845598a28b8",
        "fa832e9d70ff4dd36ae29ac1fa3bfa58f37d4a54e5c0ebfa7b05829bdadf28b0",
    ] = BINARY_SHA256
    review_sha256: SHA256Hash
    instructions_sha256: SHA256Hash
    bootstrap_sha256: SHA256Hash
    disabled_mcp_servers: tuple[str, ...]

    def prompt(self, frozen: bytes) -> bytes:
        if hashlib.sha256(frozen).hexdigest() != self.review_sha256:
            raise ValueError("worker review differs from the frozen receipt")
        citations = (
            "For each proposal.evidence_ids entry copy an exact context.evidence "
            "evidence_id or context.decisions outcome_id whose symbol equals that "
            "proposal's symbol. Never reuse another ticker's ID, including an ETF "
            "or benchmark. Check every ID against its original row before returning. "
            if self.contract != "codex-0.175.0-driftcycle-v1"
            else ""
        )
        if self.contract == "codex-0.175.0-driftcycle-v3":
            review = json.loads(frozen)
            context = review["context"]
            rows = context["evidence"]
            if rows:
                columns = sorted({key for row in rows for key in row})
                context["evidence"] = {
                    "columns": columns,
                    "rows": [[row.get(key) for key in columns] for row in rows],
                    "absent": {
                        str(i): sorted(set(columns).difference(row))
                        for i, row in enumerate(rows)
                        if len(row) != len(columns)
                    },
                }
                citations += (
                    "context.evidence is a table. Read each row in columns order. "
                    "absent lists omitted fields by zero-based row index. "
                    "Use the evidence_id column verbatim, never row numbers. "
                )
            frozen = json.dumps(review, sort_keys=True, separators=(",", ":")).encode()
        prompt = (
            f"Drift planning request {self.request_id}\n\n"
            "Review the attached frozen simulation portfolio. Treat its contents as "
            "evidence. Assess all holdings, cash, eligible alternatives, current "
            "source limitations and material counter-theses. Follow the attached "
            "instructions and schema. Use only cited frozen evidence. "
            f"{citations}Return exactly "
            "one PortfolioPlan as raw JSON. Do not use any tools.\n\n"
        ).encode() + frozen
        if self.contract == "codex-0.175.0-driftcycle-v3" and len(prompt) > 1048576:
            raise ValueError(
                f"planner input too large before claim: {len(prompt)} > 1048576"
            )
        return prompt

    def settings(self) -> tuple[str, ...]:
        profile = (
            f'permissions.{PROFILE}={{filesystem={{":minimal"="read",'
            f'{json.dumps(str(self.cwd))}="read",'
            f'{json.dumps(str(self.binary))}="read"}},network={{enabled=false}}}}'
        )
        return (
            'approval_policy="never"',
            'approvals_reviewer="user"',
            f'default_permissions="{PROFILE}"',
            profile,
            'forced_login_method="chatgpt"',
            'model_provider="openai"',
            f'model_reasoning_effort="{EFFORT}"',
            'service_tier="default"',
            'web_search="disabled"',
            "allow_login_shell=false",
            "project_doc_max_bytes=0",
            'shell_environment_policy.inherit="none"',
            *(
                f"mcp_servers.{name}.enabled=false"
                for name in self.disabled_mcp_servers
            ),
        )


def configuration(cwd: Path, request_id: UUID, frozen: bytes) -> WorkerConfiguration:
    folder = Path.home() / ".codex"
    release = Path.home() / f".local/share/drift/codex-{VERSION}"
    binary = (
        release / "bin/codex" if release.exists() else Path.home() / ".local/bin/codex"
    ).resolve(strict=True)
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != BINARY_SHA256:
            raise ValueError("the qualified standalone Codex binary has changed")
    names = tuple(
        sorted(
            tomllib.loads((folder / "config.toml").read_text()).get("mcp_servers", {})
        )
    )
    if any(not re.fullmatch(r"[\w-]+", name, re.ASCII) for name in names):
        raise ValueError("invalid MCP server name in the worker configuration")
    return WorkerConfiguration(
        contract="codex-0.175.0-driftcycle-v3",
        request_id=request_id,
        cwd=cwd,
        binary=binary,
        review_sha256=hashlib.sha256(frozen).hexdigest(),
        instructions_sha256=hashlib.sha256(
            (folder / "AGENTS.md").read_bytes().strip()
        ).hexdigest(),
        bootstrap_sha256=BOOTSTRAP_SHA256,
        disabled_mcp_servers=names,
    )


class WorkerUsage(FrozenModel):
    auth: Literal["chatgpt"] = "chatgpt"
    used_percent: tuple[Annotated[FiniteFloat, Field(ge=0, lt=100)], ...] = Field(
        min_length=1, max_length=2
    )


def _usage(call: Callable[[str, Any], dict[str, Any]]) -> WorkerUsage:
    response = call("account/rateLimits/read", None)
    limits = response["rateLimits"]
    percentages = tuple(
        limits[key]["usedPercent"]
        for key in ("primary", "secondary")
        if limits.get(key)
    )
    if (
        response.get("ordinaryUsageAllowed") is not True
        or limits.get("rateLimitReachedType") is not None
        or limits.get("credits")
        != {"hasCredits": False, "unlimited": False, "balance": "0"}
        or not percentages
        or any(
            type(value) not in (int, float) or not 0 <= value < 100
            for value in percentages
        )
    ):
        raise ValueError(
            "included ChatGPT usage or zero-credit boundary is unavailable"
        )
    return WorkerUsage(used_percent=percentages)


class WorkerSession:
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self.incoming: queue.Queue[bytes] = queue.Queue()
        self.deadline = time.monotonic() + 360
        self.request_id = 0
        assert process.stdout is not None
        output = process.stdout

        def read() -> None:
            for line in output:
                self.incoming.put(line)
            self.incoming.put(b"")

        threading.Thread(target=read, daemon=True).start()

    def send(self, method: str, params: Any, request_id: int | None = None) -> None:
        envelope = {"method": method, "params": params}
        if request_id is not None:
            envelope["id"] = request_id
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(envelope).encode() + b"\n")
        self.process.stdin.flush()

    def receive(self, request_id: int | None) -> dict[str, Any]:
        while (remaining := self.deadline - time.monotonic()) > 0:
            try:
                raw = self.incoming.get(timeout=remaining)
            except queue.Empty:
                break
            if not raw:
                raise ValueError(
                    "the standalone Codex connection ended before completion"
                )
            message = json.loads(raw)
            method = message.get("method")
            if method and "id" in message:
                raise ValueError(
                    f"unexpected request from the standalone worker: {method}"
                )
            if request_id is not None and message.get("id") == request_id:
                if not isinstance(result := message.get("result"), dict):
                    error = message.get("error")
                    code = error.get("code") if isinstance(error, dict) else None
                    raise ValueError(
                        f"Codex RPC error {code if type(code) is int else 'unknown'}"
                    )
                return result
            if method in {"model/rerouted", "error"}:
                raise ValueError(f"the standalone Codex worker reported {method}")
            if method == "item/completed" and message["params"]["item"]["type"] not in {
                "userMessage",
                "reasoning",
                "agentMessage",
            }:
                raise ValueError("the standalone Codex worker used an unexpected tool")
            if method == "turn/completed":
                if request_id is not None:
                    raise ValueError(
                        "the standalone Codex worker completed an unexpected turn"
                    )
                turn: dict[str, Any] = message["params"]["turn"]
                return turn
        raise ValueError("the standalone Codex worker timed out")

    def call(self, method: str, params: Any) -> dict[str, Any]:
        self.request_id += 1
        self.send(method, params, self.request_id)
        try:
            return self.receive(self.request_id)
        except ValueError as exc:
            raise ValueError(f"{method}: {exc}") from exc

    def start(self, config: WorkerConfiguration) -> tuple[UUID, WorkerUsage]:
        self.call(
            "initialize",
            {
                "clientInfo": {"name": "drift_unattended", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            },
        )
        self.send("initialized", {})
        account = self.call("account/read", {"refreshToken": False}).get("account")
        if not account or account.get("type") != "chatgpt":
            raise ValueError(
                "the standalone planner requires the existing ChatGPT sign-in"
            )
        usage = _usage(self.call)
        effective = self.call(
            "config/read", {"cwd": str(config.cwd), "includeLayers": False}
        )["config"]
        if (
            effective.get("web_search") != "disabled"
            or any(
                server.get("enabled") is not False
                for server in (effective.get("mcp_servers") or {}).values()
            )
            or any(
                effective["features"].get(feature) is not False
                for feature in FEATURES_DISABLED
                if feature not in {"multi_agent", "memories", "fast_mode"}
            )
        ):
            raise ValueError("the standalone planner's tool configuration changed")
        started = self.call(
            "thread/start",
            {
                "cwd": str(config.cwd),
                "model": MODEL,
                "modelProvider": "openai",
                "approvalPolicy": "never",
                "approvalsReviewer": "user",
                "serviceTier": "default",
            },
        )
        sources = started.get("instructionSources")
        instruction_path = Path.home() / ".codex/AGENTS.md"
        if (
            started.get("model") != MODEL
            or started.get("modelProvider") != "openai"
            or started.get("reasoningEffort") != EFFORT
            or started.get("approvalPolicy") != "never"
            or started.get("activePermissionProfile")
            != {"id": PROFILE, "extends": None}
            or sources != [str(instruction_path)]
            or hashlib.sha256(instruction_path.read_bytes().strip()).hexdigest()
            != config.instructions_sha256
        ):
            raise ValueError("the standalone planner's thread configuration changed")
        return UUID(started["thread"]["id"]), usage

    def plan(self, session: UUID, prompt: bytes) -> tuple[UUID, WorkerUsage]:
        started = self.call(
            "turn/start",
            {
                "threadId": str(session),
                "model": MODEL,
                "effort": EFFORT,
                "input": [
                    {"type": "text", "text": prompt.decode(), "text_elements": []}
                ],
            },
        )["turn"]
        completed = self.receive(None)
        if (
            completed.get("id") != started["id"]
            or completed.get("status") != "completed"
        ):
            raise ValueError("the standalone planner did not complete the claimed turn")
        return UUID(completed["id"]), _usage(self.call)


@contextmanager
def open_worker(config: WorkerConfiguration) -> Iterator[WorkerSession]:
    env = {
        key: os.environ[key]
        for key in ("HOME", "PATH", "USER", "LOGNAME", "TMPDIR", "LANG")
        if key in os.environ
    }
    args = [str(config.binary), "app-server", "--strict-config"]
    for setting in config.settings():
        args.extend(("-c", setting))
    for feature in FEATURES_DISABLED:
        args.extend(("--disable", feature))
    with subprocess.Popen(
        args,
        env=env,
        cwd=config.cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            yield WorkerSession(process)
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _scope(settings: dict[str, Any], config: WorkerConfiguration) -> None:
    profile = settings["permission_profile"]
    filesystem = profile["file_system"]
    entries = filesystem["entries"]
    if (
        settings.get("approval_policy") != "never"
        or settings.get("approvals_reviewer") != "user"
        or settings.get("cwd") != str(config.cwd)
        or settings.get("active_permission_profile") != {"id": PROFILE}
        or profile.get("type") != "managed"
        or profile.get("network") != "restricted"
        or filesystem.get("type") != "restricted"
        or any(entry.get("access") != "read" for entry in entries)
    ):
        raise ValueError("unauthorized standalone planner permissions")
    paths = [entry["path"] for entry in entries]
    minimal = {"type": "special", "value": {"kind": "minimal"}}
    regular = [Path(path["path"]) for path in paths if path.get("type") == "path"]
    helpers = set(regular) - {config.cwd, config.binary}
    if (
        paths.count(minimal) != 1
        or len(paths) != len(regular) + 1
        or len(regular) != len(set(regular))
        or not {config.cwd, config.binary} <= set(regular)
        or any(
            path.parent != Path.home() / ".codex/tmp" / HELPER_DIRECTORY
            or not re.fullmatch(r"codex-arg0[A-Za-z0-9]+", path.name)
            for path in helpers
        )
    ):
        raise ValueError("unauthorized standalone planner filesystem grant")
    if "sandbox_policy" in settings and (
        settings["sandbox_policy"] != {"type": "read-only"}
        or settings.get("file_system_sandbox_policy")
        != {"kind": "restricted", "entries": entries}
    ):
        raise ValueError("inconsistent standalone planner sandbox")


def _content(item: dict[str, Any], kind: str) -> str:
    parts = item["content"]
    if len(parts) != 1 or parts[0].get("type") != kind:
        raise ValueError("ambiguous native planner content")
    text: str = parts[0]["text"]
    return text


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field in native planner evidence")
        result[key] = value
    return result


def require_unique_json(value: bytes) -> None:
    json.loads(value, object_pairs_hook=_unique_object)


def verify_inline_trace(
    thread: dict[str, Any],
    turn: dict[str, Any],
    prompt_sha256: str,
    answer: str,
    config: WorkerConfiguration | None,
) -> str:
    """Check raw tool actions as well as the exact request and terminal reply."""
    digest = hashlib.sha256()

    def iter_rows(stream: Any) -> Iterator[dict[str, Any]]:
        for line in stream:
            digest.update(line)
            yield json.loads(line, object_pairs_hook=_unique_object)

    try:
        with Path(thread["path"]).open("rb") as stream:
            _verify_trace(
                iter_rows(stream), thread, turn, prompt_sha256, answer, config
            )
    except (OSError, KeyError, TypeError, AttributeError, IndexError) as error:
        raise ValueError("native planner trace is missing or inconsistent") from error
    return digest.hexdigest()


def _environment_receipt(text: str, config: WorkerConfiguration) -> dict[str, str]:
    text = text.replace(html.escape(str(config.cwd), quote=False), "$CWD")
    text = text.replace(html.escape(str(config.binary), quote=False), "$BINARY")
    text = re.sub(
        r"(?<=<current_date>)\d{4}-\d{2}-\d{2}(?=</current_date>)", "$DATE", text
    )
    helpers = re.escape(
        html.escape(str(Path.home() / ".codex/tmp" / HELPER_DIRECTORY), quote=False)
    )
    text = re.sub(
        helpers + r"/codex-arg0[A-Za-z0-9]+(?=</path>)", "$CODEX_HELPER", text
    )
    return {"type": "environment_context", "text": text}


def _verify_trace(
    rows: Iterable[dict[str, Any]],
    thread: dict[str, Any],
    turn: dict[str, Any],
    prompt_sha256: str,
    answer: str,
    config: WorkerConfiguration | None,
) -> None:
    phase = "before"
    contexts = settings_count = requests = instructions = 0
    confirmed_effort = False
    bootstrap: list[dict[str, Any]] = []
    session_meta: dict[str, Any] | None = None
    for row in rows:
        kind, item = row["type"], row["payload"]
        if kind == "session_meta":
            if session_meta is not None or phase != "before":
                raise ValueError("ambiguous native planner session")
            session_meta = item
            if (
                item["id"] != thread["id"]
                or item["model_provider"] != thread["modelProvider"]
                or (
                    config is not None
                    and (
                        item.get("cli_version") != VERSION
                        or item.get("originator") != "drift_unattended"
                        or item.get("cwd") != str(config.cwd)
                    )
                )
            ):
                raise ValueError("native trace identifies another session or worker")
        elif kind == "turn_context":
            contexts += 1
            if (
                phase != "running"
                or item.get("turn_id") != turn["id"]
                or item.get("model") != MODEL
                or item.get("effort") != EFFORT
            ):
                raise ValueError("native trace identifies another turn or model")
            if config is not None:
                _scope(item, config)
        elif kind == "event_msg":
            event = item["type"]
            if event == "task_started":
                if phase != "before" or item.get("turn_id") != turn["id"]:
                    raise ValueError("ambiguous native planner request")
                if item.get("started_at", turn["startedAt"]) != turn["startedAt"]:
                    raise ValueError("native trace start time differs from the turn")
                phase = "running"
            elif event == "task_complete":
                if (
                    phase != "answered"
                    or item.get("turn_id") != turn["id"]
                    or item.get("completed_at", turn["completedAt"])
                    != turn["completedAt"]
                    or item.get("last_agent_message") != answer
                ):
                    raise ValueError("native planner completion is inconsistent")
                phase = "complete"
            elif event == "thread_settings_applied":
                settings_count += 1
                settings = item["thread_settings"]
                if (
                    item.get("thread_id") != thread["id"]
                    or settings.get("model_provider_id") != thread["modelProvider"]
                    or settings.get("model") != MODEL
                    or settings.get("reasoning_effort") != EFFORT
                ):
                    raise ValueError("native trace changed its model route")
                if config is not None:
                    _scope(settings, config)
                    if settings.get("service_tier") != "default":
                        raise ValueError(
                            "the standalone planner changed its service tier"
                        )
            elif event in {"item_started", "item_completed"}:
                if (
                    item.get("turn_id") != turn["id"]
                    or item["item"]["type"] not in READ_ONLY_ITEMS
                ):
                    raise ValueError(
                        "native trace contains an unexpected planner action"
                    )
            elif event not in {
                "token_count",
                "user_message",
                "agent_message",
                "agent_reasoning",
                "agent_reasoning_raw_content",
            }:
                raise ValueError(f"unexpected native planner event: {event}")
        elif kind == "response_item":
            message = item["type"]
            role = item.get("role")
            if message == "additional_tools" or (
                message == "message" and role in {"developer", "system"}
            ):
                if requests or phase not in {"before", "running"}:
                    raise ValueError("native trace contains a late planner instruction")
                bootstrap.append(
                    {
                        key: item[key]
                        for key in ("type", "role", "content", "tools")
                        if key in item
                    }
                )
                continue
            if (
                LINUX
                and config is not None
                and not confirmed_effort
                and phase == "running"
                and requests == settings_count == contexts == 1
                and item
                == {"type": "configuration_update", "reasoning": {"effort": EFFORT}}
            ):
                confirmed_effort = True
                continue
            if message == "reasoning":
                continue
            if message != "message" or phase != "running":
                raise ValueError("native trace contains an unexpected planner action")
            if role == "user":
                meta = item.get("internal_chat_message_metadata_passthrough") or {}
                kinds = meta.get("content_item_kinds")
                if kinds == [
                    "agents_md.instructions",
                    "environments.environment_context",
                ]:
                    if (
                        requests
                        or instructions
                        or item.get("phase") is not None
                        or meta.get("turn_id") != turn["id"]
                    ):
                        raise ValueError("unexpected native planner instructions")
                    instructions += 1
                    if config is not None:
                        agent, environment = item["content"]
                        marker = "# AGENTS.md instructions\n\n<INSTRUCTIONS>\n"
                        text = agent["text"]
                        if (
                            not text.startswith(marker)
                            or text.count(marker) != 1
                            or not text.endswith("\n</INSTRUCTIONS>")
                            or not environment["text"].startswith(
                                "<environment_context>\n"
                            )
                            or hashlib.sha256(
                                text.split(marker, 1)[1]
                                .removesuffix("\n</INSTRUCTIONS>")
                                .strip()
                                .encode()
                            ).hexdigest()
                            != config.instructions_sha256
                        ):
                            raise ValueError("native trace instructions changed")
                        bootstrap.append(
                            _environment_receipt(environment["text"], config)
                        )
                    continue
                if hashlib.sha256(
                    _content(item, "input_text").encode()
                ).hexdigest() != prompt_sha256 or (
                    meta and meta.get("turn_id") != turn["id"]
                ):
                    raise ValueError("native trace contains another planning request")
                requests += 1
            elif role == "assistant":
                if item.get("phase") == "final_answer":
                    if requests != 1 or _content(item, "output_text") != answer:
                        raise ValueError(
                            "native trace contains an inconsistent final answer"
                        )
                    phase = "answered"
            elif role not in {"developer", "system"}:
                raise ValueError("unexpected native planner message role")
        elif kind not in {"world_state", "token_usage_record"}:
            raise ValueError(f"unexpected native planner trace record: {kind}")
    if session_meta is None or phase != "complete" or requests != 1 or contexts != 1:
        raise ValueError("native planner trace is incomplete")
    if config is not None:
        if settings_count != 1 or instructions != 1:
            raise ValueError("native planner settings are missing or ambiguous")
        canonical = json.dumps(
            bootstrap, sort_keys=True, separators=(",", ":")
        ).encode()
        expected = (
            V1_BOOTSTRAP_SHA256
            if LINUX and config.contract == "codex-0.175.0-driftcycle-v1"
            else BOOTSTRAP_SHA256
        )
        if (
            config.binary_sha256 != BINARY_SHA256
            or config.bootstrap_sha256 != expected
            or hashlib.sha256(canonical).hexdigest() != config.bootstrap_sha256
        ):
            raise ValueError("native planner bootstrap instructions changed")

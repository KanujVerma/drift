"""Offline-only Responses adapter checks; no credentials or external calls."""

import base64
import hashlib
import json
import os
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from openai import OpenAI
from test_prospective_pilot_safety import collection
from test_prospective_single_sol import configured

from drift.ledger.sqlite import SQLiteLedger
from drift.manager.book import (
    PROSPECTIVE_REQUEST_ATTEMPT,
    PROSPECTIVE_REQUEST_COMPLETION,
    append_manager_event,
    thaw,
)
from drift.manager.service import PortfolioManager
from drift.prospective.collect import Bar
from drift.prospective.direct_responses import (
    PLAN_SCOPE,
    PlanSession,
    _record_attempt,
    _record_completion,
    _request,
    _require_no_extra_billing,
    live_request,
    load_session,
    saved_review,
    setup_billing,
    verify_session_identity,
)
from drift.prospective.locking import pilot_lock
from drift.prospective.run import apply_proposal, perform_daily, resolve_expired_review


@pytest.fixture
def review_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Any]:
    issued = configured(tmp_path, monkeypatch)
    bar = Bar(
        "AAPL",
        datetime(2026, 11, 25, 14, 30, tzinfo=UTC),
        "100",
        "101",
        issued,
        "alpaca-bars-v2-iex-raw",
        covered_until=issued,
    )
    perform_daily(
        tmp_path, "observation", issued, replace(collection(issued), bars=(bar,))
    )
    return tmp_path, saved_review(tmp_path)


def session() -> PlanSession:
    return PlanSession(
        token="fixture-oauth-token",
        subject="verified-subject",
        expected_subject="verified-subject",
        client_id="oaiapp_fixture",
        scopes=frozenset({PLAN_SCOPE}),
        expires_at=datetime(2026, 12, 2, tzinfo=UTC),
    )


def proposal(review: Any) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "proposal_id": review.proposal_id,
        "as_of": review.as_of.isoformat(),
        "action": "hold",
        "symbol": "AAPL",
        "quantity": 0,
        "thesis": "Insufficient evidence",
        "evidence_ids": [],
        "uncertainty": "Fixture",
        "allocation_reasoning": "Remain in cash",
        "exit_conditions": [],
        "execution": "simulation",
        "inference": "native_supervised",
        "model_identity": "codex/gpt-6.2-sol@xhigh",
    }


def completed(review: Any, **changes: Any) -> dict[str, Any]:
    response: dict[str, Any] = {
        "id": "response-fixture",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": "gpt-6.2-sol",
        "reasoning": {"effort": "xhigh"},
        "output": [
            {
                "id": "msg-fixture",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(proposal(review)),
                        "annotations": [],
                    }
                ],
            }
        ],
        "parallel_tool_calls": False,
        "tool_choice": "none",
        "tools": [],
    }
    response.update(changes)
    return {"type": "response.completed", "sequence_number": 1, "response": response}


def client_for(events: list[dict[str, Any]], calls: list[httpx.Request]) -> OpenAI:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"models": [{"slug": "gpt-6.2-sol", "visibility": "list"}]}
            )
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(
            200, text=data, headers={"content-type": "text/event-stream"}
        )

    return OpenAI(
        api_key="fixture-oauth-token",
        base_url="https://api.openai.com/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def invoke(client: OpenAI, review: Any, auth: PlanSession | None = None) -> Any:
    return _request(
        client, auth or session(), review, now=datetime(2026, 12, 1, tzinfo=UTC)
    )


def test_inline_context_and_completed_response(review_state: tuple[Path, Any]) -> None:
    _, review = review_state
    assert "comparison_claims" in review.instructions
    calls: list[httpx.Request] = []
    result = invoke(client_for([completed(review)], calls), review)
    assert result.proposal.action == "hold"
    assert result.review_hash == review.review_hash
    assert result.requested_model == result.observed_model == "gpt-6.2-sol"
    assert result.requested_effort == result.observed_effort == "xhigh"
    assert len(calls) == 2
    assert calls[0].headers["authorization"] == "Bearer fixture-oauth-token"
    body = json.loads(calls[1].content)
    assert body["model"] == "gpt-6.2-sol"
    assert body["reasoning"] == {"effort": "xhigh"}
    assert body["store"] is False and body["stream"] is True and body["tools"] == []
    assert "max_output_tokens" not in body
    assert json.loads(body["input"][0]["content"]) == review.context
    assert "Context file:" not in body["instructions"]


def test_old_saved_prompt_still_loads_after_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective import run

    issued = configured(tmp_path, monkeypatch)
    original_prompt = run.review_prompt

    def legacy_prompt(**kwargs: Any) -> str:
        kwargs["comparison_claims"] = False
        return original_prompt(**kwargs)

    monkeypatch.setattr(run, "review_prompt", legacy_prompt)
    bar = Bar(
        "AAPL",
        datetime(2026, 11, 25, 14, 30, tzinfo=UTC),
        "100",
        "101",
        issued,
        "alpaca-bars-v2-iex-raw",
        covered_until=issued,
    )
    perform_daily(
        tmp_path, "observation", issued, replace(collection(issued), bars=(bar,))
    )
    restored = saved_review(tmp_path)
    assert "comparison_claims" not in restored.instructions


@pytest.mark.parametrize("kind", ["response.failed", "response.incomplete", "error"])
def test_failed_or_incomplete_stream(review_state: tuple[Path, Any], kind: str) -> None:
    _, review = review_state
    event = completed(review)
    event["type"] = kind
    if kind == "error":
        event.update(
            {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}
        )
    with pytest.raises(ValueError):
        invoke(client_for([event], []), review)


@pytest.mark.parametrize(
    "events", [[], [{"type": "response.created", "sequence_number": 1}]]
)
def test_interrupted_stream(
    review_state: tuple[Path, Any], events: list[dict[str, Any]]
) -> None:
    _, review = review_state
    with pytest.raises(ValueError):
        invoke(client_for(events, []), review)


@pytest.mark.parametrize(
    "change",
    [
        {"model": "gpt-other"},
        {"reasoning": {"effort": "high"}},
        {"reasoning": None},
        {"output": [{"type": "function_call", "name": "unsafe"}]},
    ],
)
def test_unverified_completion(
    review_state: tuple[Path, Any], change: dict[str, Any]
) -> None:
    _, review = review_state
    with pytest.raises(ValueError):
        invoke(client_for([completed(review, **change)], []), review)


@pytest.mark.parametrize(
    "change",
    [
        {"token": ""},
        {"subject": "wrong"},
        {"scopes": frozenset()},
        {"expires_at": datetime(2026, 11, 30, tzinfo=UTC)},
    ],
)
def test_missing_or_wrong_authorization_stops_before_request(
    review_state: tuple[Path, Any], change: dict[str, Any]
) -> None:
    _, review = review_state
    calls: list[httpx.Request] = []
    with pytest.raises(ValueError):
        invoke(
            client_for([completed(review)], calls), review, replace(session(), **change)
        )
    assert not calls


def test_invalid_proposal_and_tampered_review(review_state: tuple[Path, Any]) -> None:
    state, review = review_state
    event = completed(review)
    event["response"]["output"][0]["content"][0]["text"] = '{"action":"buy"}'
    with pytest.raises(ValueError):
        invoke(client_for([event], []), review)
    context = state / "observation" / "sol" / "context.json"
    context.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="do not match"):
        saved_review(state)


def test_live_path_is_blocked_before_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session", lambda *a, **k: session()
    )

    def unexpected_client(*args: object, **kwargs: object) -> None:
        raise AssertionError("network client must not be created")

    monkeypatch.setattr("drift.prospective.direct_responses.OpenAI", unexpected_client)
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_session_identity",
        lambda *a: "fixture@example.com",
    )
    with pytest.raises(RuntimeError, match="no-extra-billing"):
        live_request(tmp_path, expected_subject="verified-subject")


def test_ambient_sdk_headers_stop_before_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session", lambda *a, **k: session()
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses._require_no_extra_billing", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_session_identity", lambda *a: None
    )
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "fixture: untrusted")
    with pytest.raises(RuntimeError, match="unsafe ambient"):
        live_request(tmp_path, expected_subject="verified-subject")


def test_uncited_context_cannot_be_invented(review_state: tuple[Path, Any]) -> None:
    _, review = review_state
    event = completed(review)
    value = proposal(review)
    value["evidence_ids"] = ["not-in-context"]
    value["exit_conditions"] = [{"kind": "narrative", "text": "Reassess."}]
    event["response"]["output"][0]["content"][0]["text"] = json.dumps(value)
    with pytest.raises(ValueError, match="outside the saved review"):
        invoke(client_for([event], []), review)


def test_reads_only_matching_private_drift_session(tmp_path: Path) -> None:
    directory = tmp_path / "drift-auth"
    directory.mkdir(mode=0o700)
    path = directory / "auth.json"
    value: dict[str, Any] = {
        "host_id": "urn:uuid:fixture",
        "registration": {"client_id": "oaiapp_fixture"},
        "account": {"client_id": "oaiapp_fixture", "subject": "verified-subject"},
        "tokens": {
            "access_token": "fixture-oauth-token",
            "id_token": "fixture-id-token",
            "scopes": [PLAN_SCOPE, "resource.invoke"],
            "expires_at": datetime(2026, 12, 2, tzinfo=UTC).timestamp(),
        },
    }
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    loaded = load_session(path, expected_subject="verified-subject", now=now)
    assert loaded.subject == "verified-subject"
    assert "fixture-oauth-token" not in repr(loaded)
    with pytest.raises(ValueError, match="account"):
        load_session(path, expected_subject="different-subject", now=now)
    value["tokens"]["access_token"] = "sk-paid-fixture"
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError, match="account"):
        load_session(path, expected_subject="verified-subject", now=now)
    os.chmod(path, 0o644)
    with pytest.raises(ValueError, match="not private"):
        load_session(path, expected_subject="verified-subject", now=now)


@pytest.mark.parametrize(
    "bad", [None, "bound", "wrong_hash", "subject", "audience", "signature", "expired"]
)
def test_saved_session_identity_is_verified_against_signing_key(
    bad: str | None,
) -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signing = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        if bad == "signature"
        else private
    )
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public.update({"kid": "fixture", "alg": "RS256", "use": "sig"})
    claims = {
        "iss": "https://auth.openai.com",
        "aud": "wrong" if bad == "audience" else "oaiapp_fixture",
        "sub": "wrong" if bad == "subject" else "verified-subject",
        "email": "fixture@example.com",
        "email_verified": True,
        "exp": datetime.now(UTC) + timedelta(seconds=-30 if bad == "expired" else 600),
    }
    if bad in {"bound", "wrong_hash"}:
        value = b"fixture-oauth-token" if bad == "bound" else b"different-token"
        claims["at_hash"] = (
            base64.urlsafe_b64encode(hashlib.sha256(value).digest()[:16])
            .rstrip(b"=")
            .decode()
        )
    token = jwt.encode(claims, signing, algorithm="RS256", headers={"kid": "fixture"})
    auth = replace(session(), id_token=token)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://auth.openai.com/.well-known/jwks.json"
        return httpx.Response(200, json={"keys": [public]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        if bad in {None, "bound"}:
            verify_session_identity(auth, http)
            if bad is None:
                # Without at_hash, this verifies the ID token, not token pairing.
                verify_session_identity(replace(auth, token="different-token"), http)
        else:
            with pytest.raises(ValueError, match="could not be verified"):
                verify_session_identity(auth, http)


def test_provider_usage_limit_is_sanitized(review_state: tuple[Path, Any]) -> None:
    _, review = review_state
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"models": [{"slug": "gpt-6.2-sol", "visibility": "list"}]}
            )
        return httpx.Response(
            429,
            json={
                "error": {
                    "code": "subscription_sharing_usage_limit_exceeded",
                    "message": "sensitive fixture text",
                    "type": "limit",
                }
            },
        )

    client = OpenAI(
        api_key="fixture-oauth-token",
        base_url="https://api.openai.com/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ValueError, match="plan request failed") as error:
        invoke(client, review)
    assert "sensitive fixture text" not in str(error.value)
    assert len(calls) == 2


def test_model_unavailable_stops_before_inference(
    review_state: tuple[Path, Any],
) -> None:
    _, review = review_state
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, json={"models": [{"slug": "other", "visibility": "list"}]}
        )

    client = OpenAI(
        api_key="fixture-oauth-token",
        base_url="https://api.openai.com/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ValueError, match="model unavailable"):
        invoke(client, review)
    assert len(calls) == 1


def test_proposal_reuses_submission_and_seal(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, review = review_state
    result = invoke(client_for([completed(review)], []), review)
    path = state / "generated-proposal.json"
    path.write_text(result.proposal.model_dump_json(), encoding="utf-8")
    clocks = iter(
        (
            review.as_of + timedelta(minutes=4, seconds=1),
            review.as_of + timedelta(minutes=4, seconds=2),
            review.as_of + timedelta(minutes=4, seconds=3),
            review.as_of + timedelta(minutes=4, seconds=4),
            review.as_of + timedelta(minutes=5),
            review.as_of + timedelta(minutes=5, seconds=1),
            review.as_of + timedelta(minutes=5, seconds=2),
            review.as_of + timedelta(minutes=5, seconds=3),
            review.as_of + timedelta(minutes=5, seconds=4),
        )
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return next(clocks)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)

    class RequestClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", RequestClock)
    with pilot_lock(state):
        attempt_hash = _record_attempt(state, review, session())
    evidence = {
        "route": result.route,
        "requested_model": result.requested_model,
        "observed_model": result.observed_model,
        "requested_effort": result.requested_effort,
        "observed_effort": result.observed_effort,
        "response_id": result.response_id,
        "account_subject_sha256": result.account_subject_sha256,
        "client_id": result.client_id,
        "review_hash": result.review_hash,
    }
    with pilot_lock(state):
        _record_completion(state, review, attempt_hash, result, evidence)
    from drift.prospective.run import record_supervisor_review, stage_proposal

    stage_hash = stage_proposal(state, "sol", path)
    record_supervisor_review(
        state,
        "sol",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Reviewed synthetic hold.",
        citations={},
    )
    original_propose = PortfolioManager.propose

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("interrupted after intent")

    monkeypatch.setattr(PortfolioManager, "propose", interrupted)
    with pytest.raises(RuntimeError, match="interrupted after intent"):
        apply_proposal(state, "observation", "sol", path, runtime_evidence=evidence)
    monkeypatch.setattr(PortfolioManager, "propose", original_propose)
    accepted = apply_proposal(
        state, "observation", "sol", path, runtime_evidence=evidence
    )
    assert isinstance(accepted, dict) and accepted["status"] == "accepted"
    ledger = SQLiteLedger.open_existing(state / "observation" / "sol.sqlite")
    events = ledger.verified_events()
    kinds = [event.event_type for event in events]
    assert kinds.index("manager.decision") < kinds.index("manager.prospective_seal")
    intent = next(
        event for event in events if event.event_type == "manager.prospective_intent"
    )
    assert thaw(intent.payload)["runtime_evidence"] == evidence
    duplicate = apply_proposal(
        state, "observation", "sol", path, runtime_evidence=evidence
    )
    assert isinstance(duplicate, dict) and duplicate["status"] == "duplicate"
    assert ledger.verified_events() == events
    with pytest.raises(ValueError, match="resolved|submitted"):
        saved_review(state)


@pytest.mark.parametrize(
    "defect", ["missing", "proposal", "evidence", "attempt", "duplicate"]
)
def test_submission_requires_matching_unique_completion(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    state, review = review_state
    result = invoke(client_for([completed(review)], []), review)
    path = state / "generated-proposal.json"
    path.write_text(result.proposal.model_dump_json(), encoding="utf-8")

    class RequestClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", RequestClock)
    with pilot_lock(state):
        attempt_hash = _record_attempt(state, review, session())
    evidence = {
        "route": result.route,
        "requested_model": result.requested_model,
        "observed_model": result.observed_model,
        "requested_effort": result.requested_effort,
        "observed_effort": result.observed_effort,
        "response_id": result.response_id,
        "account_subject_sha256": result.account_subject_sha256,
        "client_id": result.client_id,
        "review_hash": result.review_hash,
    }
    if defect != "missing":
        with pilot_lock(state):
            _record_completion(state, review, attempt_hash, result, evidence)
    ledger = SQLiteLedger(state / "observation" / "sol.sqlite", create_schema=False)
    if defect == "proposal":
        changed = proposal(review)
        changed["thesis"] = "Different proposal"
        path.write_text(json.dumps(changed), encoding="utf-8")
    elif defect == "evidence":
        evidence["response_id"] = "different-response"
    elif defect == "attempt":
        # A second matching attempt makes the original completion ambiguous.
        events = ledger.verified_events()
        attempt = next(e for e in events if e.event_hash == attempt_hash)
        append_manager_event(
            ledger,
            book_id=events[0].entity_id,
            event_type=PROSPECTIVE_REQUEST_ATTEMPT,
            dedup_key="other-attempt",
            timestamp=attempt.timestamp,
            payload=thaw(attempt.payload),
            expected_previous_hash=events[-1].event_hash,
        )
    elif defect == "duplicate":
        events = ledger.verified_events()
        original = next(
            e for e in events if e.event_type == PROSPECTIVE_REQUEST_COMPLETION
        )
        append_manager_event(
            ledger,
            book_id=events[0].entity_id,
            event_type=PROSPECTIVE_REQUEST_COMPLETION,
            dedup_key="other-completion",
            timestamp=original.timestamp,
            payload=thaw(original.payload),
            expected_previous_hash=events[-1].event_hash,
        )
    before = ledger.verified_events()
    with pytest.raises(ValueError, match="request (attempt|completion)"):
        apply_proposal(state, "observation", "sol", path, runtime_evidence=evidence)
    assert ledger.verified_events() == before
    assert not any(
        e.event_type
        in {
            "manager.prospective_intent",
            "manager.decision",
            "manager.prospective_seal",
        }
        for e in before
    )


@pytest.mark.parametrize(
    "defect",
    [
        "missing",
        "review",
        "subject",
        "client",
        "route",
        "proposal",
        "key",
        "type",
        "duplicate",
        "duplicate_review",
    ],
)
def test_runtime_evidence_requires_matching_unique_attempt(
    review_state: tuple[Path, Any], defect: str
) -> None:
    state, review = review_state
    path = state / "generated-proposal.json"
    path.write_text(json.dumps(proposal(review)), encoding="utf-8")
    subject_hash = hashlib.sha256(session().subject.encode()).hexdigest()
    evidence = {
        "route": "chatgpt-plan-responses",
        "requested_model": "gpt-6.2-sol",
        "observed_model": "gpt-6.2-sol",
        "requested_effort": "xhigh",
        "observed_effort": "xhigh",
        "response_id": "response-fixture",
        "account_subject_sha256": subject_hash,
        "client_id": session().client_id,
        "review_hash": review.review_hash,
    }
    payload = {
        "proposal_id": review.proposal_id,
        "review_hash": review.review_hash,
        "route": evidence["route"],
        "account_subject_sha256": subject_hash,
        "client_id": session().client_id,
    }
    field = {
        "review": "review_hash",
        "subject": "account_subject_sha256",
        "client": "client_id",
        "route": "route",
        "proposal": "proposal_id",
    }.get(defect)
    if field:
        payload[field] = "mismatch"
    ledger = SQLiteLedger(state / "observation" / "sol.sqlite", create_schema=False)
    if defect != "missing":
        events = ledger.verified_events()
        append_manager_event(
            ledger,
            book_id=events[0].entity_id,
            event_type="manager.prospective_intent"
            if defect == "type"
            else PROSPECTIVE_REQUEST_ATTEMPT,
            dedup_key="wrong-key"
            if defect == "key"
            else f"prospective-request-attempt:{review.proposal_id}",
            timestamp=review.as_of + timedelta(minutes=4),
            payload=payload,
            expected_previous_hash=events[-1].event_hash,
        )
        if defect in {"duplicate", "duplicate_review"}:
            events = ledger.verified_events()
            if defect == "duplicate_review":
                payload = {**payload, "proposal_id": "different-proposal"}
            append_manager_event(
                ledger,
                book_id=events[0].entity_id,
                event_type=PROSPECTIVE_REQUEST_ATTEMPT,
                dedup_key="duplicate-attempt",
                timestamp=review.as_of + timedelta(minutes=4),
                payload=payload,
                expected_previous_hash=events[-1].event_hash,
            )
    before = ledger.verified_events()
    with pytest.raises(ValueError, match="request attempt"):
        apply_proposal(state, "observation", "sol", path, runtime_evidence=evidence)
    assert ledger.verified_events() == before


def test_supervised_path_uses_shared_transport_and_persists_provenance(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, review = review_state
    calls: list[httpx.Request] = []
    auth = replace(session(), expires_at=review.as_of + timedelta(days=1))
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session", lambda *a, **k: auth
    )
    setup_dir = state / "setup-fixture"
    setup_dir.mkdir(mode=0o700)
    setup = setup_dir / "billing-setup.json"
    setup.write_text(
        json.dumps(
            {
                "version": 1,
                "subject": auth.subject,
                "client_id": auth.client_id,
                "verified_email": "fixture@example.com",
                "attestation": "personal-plan-no-app-credits-no-auto-reload",
            }
        )
    )
    setup.chmod(0o600)
    monkeypatch.setattr(
        "drift.prospective.direct_responses._billing_path", lambda: setup
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_session_identity",
        lambda *a: "fixture@example.com",
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_current_window", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.OpenAI",
        lambda **k: client_for([completed(review)], calls),
    )
    clocks = iter(
        (
            review.as_of + timedelta(minutes=5),
            review.as_of + timedelta(minutes=5, seconds=1),
            review.as_of + timedelta(minutes=5, seconds=2),
        )
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return next(clocks)

    monkeypatch.setattr("drift.prospective.run.datetime", Clock)

    class RequestClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", RequestClock)
    outcome = live_request(state, expected_subject="verified-subject")
    assert outcome["status"] == "pending_supervisor_review"
    assert outcome["runtime_evidence"]["response_id"] == "response-fixture"
    assert len(calls) == 2
    ledger = SQLiteLedger.open_existing(state / "observation" / "sol.sqlite")
    kinds = [event.event_type for event in ledger.verified_events()]
    assert "manager.prospective_request_completion" in kinds
    assert "manager.prospective_intent" not in kinds
    assert "manager.decision" not in kinds
    from drift.prospective.run import (
        record_supervisor_review,
        resume_staged,
        stage_proposal,
    )

    class ResumeClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=5)

    monkeypatch.setattr("drift.prospective.run.datetime", ResumeClock)
    stage_hash = stage_proposal(state, "sol")
    record_supervisor_review(
        state,
        "sol",
        stage_hash=stage_hash,
        actor="synthetic reviewer",
        decision="approve",
        rationale="Reviewed synthetic hold.",
        citations={},
    )
    resumed = resume_staged(state, "sol")
    assert isinstance(resumed, dict) and resumed["status"] == "accepted"
    intent = next(
        event
        for event in ledger.verified_events()
        if event.event_type == "manager.prospective_intent"
    )
    assert thaw(intent.payload)["runtime_evidence"] == outcome["runtime_evidence"]


@pytest.mark.parametrize("failure", [TimeoutError, SystemExit])
def test_ambiguous_attempt_survives_failure_and_blocks_retry(
    review_state: tuple[Path, Any],
    monkeypatch: pytest.MonkeyPatch,
    failure: type[BaseException],
) -> None:
    state, review = review_state
    auth = replace(session(), expires_at=review.as_of + timedelta(days=1))
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session", lambda *a, **k: auth
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses._require_no_extra_billing", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_session_identity", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_current_window", lambda *a: None
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", Clock)
    calls: list[httpx.Request] = []

    def interrupted(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"models": [{"slug": "gpt-6.2-sol", "visibility": "list"}]}
            )
        assert request.url.path == "/v1/responses"
        ledger = SQLiteLedger.open_existing(state / "observation" / "sol.sqlite")
        assert any(
            e.deduplication_key == f"prospective-request-attempt:{review.proposal_id}"
            for e in ledger.verified_events()
        )
        raise failure()

    def client(**kwargs: object) -> OpenAI:
        return OpenAI(
            api_key="fixture-oauth-token",
            base_url="https://api.openai.com/v1",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(interrupted)),
        )

    monkeypatch.setattr("drift.prospective.direct_responses.OpenAI", client)
    expected_error = ValueError if failure is TimeoutError else SystemExit
    with pytest.raises(expected_error):
        live_request(state, expected_subject="verified-subject")
    with pytest.raises(ValueError, match="already attempted"):
        live_request(state, expected_subject="verified-subject")
    assert [call.url.path for call in calls] == ["/v1/models", "/v1/responses"]
    path = state / "manual-proposal.json"
    path.write_text(json.dumps(proposal(review)), encoding="utf-8")
    with pytest.raises(ValueError, match="direct request attempted"):
        apply_proposal(state, "observation", "sol", path)
    ledger = SQLiteLedger.open_existing(state / "observation" / "sol.sqlite")
    before = ledger.verified_events()
    fabricated = {
        "route": "chatgpt-plan-responses",
        "requested_model": "gpt-6.2-sol",
        "observed_model": "gpt-6.2-sol",
        "requested_effort": "xhigh",
        "observed_effort": "xhigh",
        "response_id": "fabricated-response",
        "account_subject_sha256": hashlib.sha256(auth.subject.encode()).hexdigest(),
        "client_id": auth.client_id,
        "review_hash": review.review_hash,
    }
    with pytest.raises(ValueError, match="request completion"):
        apply_proposal(state, "observation", "sol", path, runtime_evidence=fabricated)
    assert ledger.verified_events() == before
    assert not any(
        event.event_type
        in {
            "manager.prospective_intent",
            "manager.decision",
            "manager.prospective_seal",
        }
        for event in before
    )

    class AfterCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(days=2)

    monkeypatch.setattr("drift.prospective.run.datetime", AfterCutoff)
    outcome = resolve_expired_review(
        state,
        "sol",
        review.proposal_id,
        "ambiguous request abandoned under supervision",
    )
    assert outcome["status"] == "expired"
    with pytest.raises(ValueError, match="resolved|submitted"):
        saved_review(state)


def test_interrupted_request_expires_and_next_session_creates_review(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from argparse import Namespace

    from drift.prospective.__main__ import _run
    from drift.prospective.run import pending_observation_reviews

    state, review = review_state
    auth = replace(session(), expires_at=review.as_of + timedelta(days=1))
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session", lambda *a, **k: auth
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses._require_no_extra_billing", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_session_identity", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_current_window", lambda *a: None
    )

    class RequestClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", RequestClock)
    calls: list[str] = []

    def interrupted(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"models": [{"slug": "gpt-6.2-sol", "visibility": "list"}]}
            )
        raise httpx.ReadTimeout("synthetic interruption", request=request)

    monkeypatch.setattr(
        "drift.prospective.direct_responses.OpenAI",
        lambda **kwargs: OpenAI(
            api_key="fixture-oauth-token",
            base_url="https://api.openai.com/v1",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(interrupted)),
        ),
    )
    with pytest.raises(ValueError):
        live_request(state, expected_subject="verified-subject")
    assert calls == ["/v1/models", "/v1/responses"]
    assert pending_observation_reviews(state) == ["sol"]

    cutoff = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)

    class BeforeCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return cutoff - timedelta(microseconds=1)

    monkeypatch.setattr("drift.prospective.run.datetime", BeforeCutoff)
    with pytest.raises(ValueError, match="has not passed its submission cutoff"):
        resolve_expired_review(state, "sol", review.proposal_id, "too early")
    assert pending_observation_reviews(state) == ["sol"]

    class CutoffClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return cutoff

    monkeypatch.setattr("drift.prospective.run.datetime", CutoffClock)
    resolved = _run(
        Namespace(
            command="resolve-expired",
            state=state,
            model="sol",
            proposal_id=review.proposal_id,
            reason="Synthetic interrupted request",
        )
    )
    assert resolved["status"] == "expired"
    assert pending_observation_reviews(state) == []
    ledger = SQLiteLedger.open_existing(state / "observation" / "sol.sqlite")
    expired = [
        e
        for e in ledger.verified_events()
        if e.deduplication_key == f"prospective-expired:{review.proposal_id}"
    ]
    assert len(expired) == 1 and expired[0].timestamp == cutoff

    next_review = datetime(2026, 12, 1, 16, tzinfo=UTC)

    class DailyClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return next_review

    monkeypatch.setattr("drift.prospective.__main__.datetime", DailyClock)
    next_bar = Bar(
        "AAPL",
        datetime(2026, 11, 30, 14, 30, tzinfo=UTC),
        "100",
        "101",
        next_review,
        "alpaca-bars-v2-iex-raw",
        covered_until=next_review,
    )
    monkeypatch.setattr(
        "drift.prospective.__main__.collect_live",
        lambda *a, **k: replace(collection(next_review), bars=(next_bar,)),
    )
    outcome = _run(
        Namespace(command="daily", role="observation", state=state, proposal=[])
    )
    assert outcome["status"] == "processed"
    later = saved_review(state)
    assert later.proposal_id != review.proposal_id
    assert later.as_of == next_review
    assert pending_observation_reviews(state) == ["sol"]
    events = ledger.verified_events()
    assert len([e for e in events if e.event_type == "manager.prospective_review"]) == 2
    assert len([e for e in events if e.event_type == PROSPECTIVE_REQUEST_ATTEMPT]) == 1
    assert not any(
        e.event_type
        in {
            "manager.decision",
            "manager.prospective_intent",
            "manager.prospective_seal",
            PROSPECTIVE_REQUEST_COMPLETION,
        }
        for e in events
    )


def test_parallel_requests_cannot_both_start(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, review = review_state
    auth = replace(session(), expires_at=review.as_of + timedelta(days=1))
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session", lambda *a, **k: auth
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses._require_no_extra_billing", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_session_identity", lambda *a: None
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_current_window", lambda *a: None
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", Clock)
    monkeypatch.setattr(
        "drift.prospective.direct_responses.OpenAI", lambda **k: client_for([], [])
    )
    entered, release = threading.Event(), threading.Event()

    def interrupted(*args: object, **kwargs: object) -> None:
        entered.set()
        assert release.wait(5)
        raise TimeoutError()

    monkeypatch.setattr("drift.prospective.direct_responses._request", interrupted)
    failures: list[BaseException] = []

    def first() -> None:
        try:
            live_request(state, expected_subject="verified-subject")
        except BaseException as error:
            failures.append(error)

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert entered.wait(5)
        with pytest.raises(ValueError, match="busy"):
            live_request(state, expected_subject="verified-subject")
    finally:
        release.set()
        thread.join(5)
    assert (
        not thread.is_alive()
        and len(failures) == 1
        and isinstance(failures[0], TimeoutError)
    )


def test_expired_review_does_not_record_an_attempt(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    state, review = review_state
    ledger = SQLiteLedger.open_existing(state / "observation" / "sol.sqlite")
    before = ledger.verified_events()

    class AfterCutoff(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(days=2)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", AfterCutoff)
    with pilot_lock(state), pytest.raises(ValueError, match="cutoff"):
        _record_attempt(state, review, session())
    assert ledger.verified_events() == before


def test_invalid_runtime_evidence_does_not_write_intent(
    review_state: tuple[Path, Any],
) -> None:
    state, review = review_state
    result = invoke(client_for([completed(review)], []), review)
    path = state / "generated-proposal.json"
    path.write_text(result.proposal.model_dump_json(), encoding="utf-8")
    ledger = SQLiteLedger.open_existing(state / "observation" / "sol.sqlite")
    before = ledger.verified_events()
    invalid = {
        "route": result.route,
        "requested_model": result.requested_model,
        "observed_model": "wrong-model",
        "requested_effort": result.requested_effort,
        "observed_effort": result.observed_effort,
        "response_id": result.response_id,
        "account_subject_sha256": result.account_subject_sha256,
        "client_id": result.client_id,
        "review_hash": result.review_hash,
    }
    with pytest.raises(ValueError, match="runtime evidence"):
        apply_proposal(state, "observation", "sol", path, runtime_evidence=invalid)
    assert ledger.verified_events() == before


@pytest.mark.parametrize(
    "email,verified",
    [
        (None, True),
        ("fixture@example.com", False),
        ("fixture@example.com", None),
        ("evil\n@example.com", True),
    ],
)
def test_identity_requires_safe_verified_email(
    email: str | None, verified: bool | None
) -> None:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    public.update({"kid": "fixture", "alg": "RS256", "use": "sig"})
    claims = {
        "iss": "https://auth.openai.com",
        "aud": "oaiapp_fixture",
        "sub": "verified-subject",
        "exp": datetime.now(UTC) + timedelta(minutes=5),
        "email": email,
        "email_verified": verified,
    }
    token = jwt.encode(claims, private, algorithm="RS256", headers={"kid": "fixture"})
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"keys": [public]})
        )
    ) as http:
        with pytest.raises(ValueError, match="lacks a usable verified email"):
            verify_session_identity(replace(session(), id_token=token), http)


def test_billing_setup_requires_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session",
        lambda *a, **k: pytest.fail("must not load session"),
    )
    with pytest.raises(RuntimeError, match="interactive terminal"):
        setup_billing(expected_subject="verified-subject")


@pytest.mark.parametrize(
    "answers,success",
    [
        (["different@example.com", "I CHECKED"], False),
        (["fixture@example.com", "yes"], False),
        (["fixture@example.com", "I CHECKED"], True),
    ],
)
def test_one_time_setup_binds_verified_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[str], success: bool
) -> None:
    import builtins

    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "billing-setup.json"
    auth = replace(session(), expires_at=datetime.now(UTC) + timedelta(hours=1))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr(
        "drift.prospective.direct_responses._billing_path", lambda: path
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.load_session", lambda *a, **k: auth
    )
    monkeypatch.setattr(
        "drift.prospective.direct_responses.verify_session_identity",
        lambda *a: "fixture@example.com",
    )
    responses = iter(answers)
    monkeypatch.setattr(builtins, "input", lambda _: next(responses))
    if not success:
        with pytest.raises(RuntimeError, match="not confirmed"):
            setup_billing(expected_subject=auth.subject)
        assert not path.exists()
        return
    setup_billing(expected_subject=auth.subject)
    assert path.stat().st_mode & 0o777 == 0o600
    _require_no_extra_billing(auth, "fixture@example.com")
    for changed, email in [
        (replace(auth, subject="other"), "fixture@example.com"),
        (replace(auth, client_id="oaiapp_other"), "fixture@example.com"),
        (auth, "other@example.com"),
    ]:
        with pytest.raises(RuntimeError, match="setup required"):
            _require_no_extra_billing(changed, email)
    path.chmod(0o644)
    with pytest.raises(RuntimeError, match="setup required"):
        _require_no_extra_billing(auth, "fixture@example.com")


def test_incomplete_direct_request_cannot_be_resolved_by_forged_rejection(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.manager.book import replay
    from drift.prospective.run import (
        pending_observation_reviews,
        record_supervisor_review,
    )

    state, review = review_state
    generated = invoke(client_for([completed(review)], []), review)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", Clock)
    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    with pilot_lock(state):
        _record_attempt(state, review, session())
    ledger = SQLiteLedger(state / "observation" / "sol.sqlite", create_schema=False)
    events = ledger.verified_events()
    _, _, _, _, book_id, _ = replay(events)
    staged = append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.prospective_stage",
        dedup_key=f"prospective-stage:{review.proposal_id}",
        timestamp=Clock.now(),
        payload={
            "proposal": json.loads(generated.proposal.model_dump_json()),
            "review_hash": review.review_hash,
        },
        expected_previous_hash=events[-1].event_hash,
    )
    before = ledger.verified_events()
    with pytest.raises(ValueError, match="invalid supervisor rejection"):
        record_supervisor_review(
            state,
            "sol",
            stage_hash=staged.event_hash,
            actor="synthetic reviewer",
            decision="reject",
            rationale="Synthetic rejection.",
            citations={},
        )
    assert ledger.verified_events() == before
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type="manager.prospective_supervisor_review",
        dedup_key=f"prospective-supervisor-review:{review.proposal_id}",
        timestamp=Clock.now(),
        payload={
            "stage_hash": staged.event_hash,
            "actor": "synthetic reviewer",
            "decision": "reject",
            "rationale": "Synthetic rejection.",
            "citations": {},
        },
        expected_previous_hash=before[-1].event_hash,
    )
    before = ledger.verified_events()
    with pytest.raises(ValueError, match="invalid supervisor rejection"):
        pending_observation_reviews(state)
    assert ledger.verified_events() == before
    assert not any(e.event_type == "manager.decision" for e in before)


def test_completed_direct_request_can_be_rejected_without_a_decision(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.prospective.run import (
        pending_observation_reviews,
        record_supervisor_review,
        stage_proposal,
        status_report,
    )

    state, review = review_state
    generated = invoke(client_for([completed(review)], []), review)
    path = state / "generated-proposal.json"
    path.write_text(generated.proposal.model_dump_json())

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", Clock)
    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    evidence = {
        "route": generated.route,
        "requested_model": generated.requested_model,
        "observed_model": generated.observed_model,
        "requested_effort": generated.requested_effort,
        "observed_effort": generated.observed_effort,
        "response_id": generated.response_id,
        "account_subject_sha256": generated.account_subject_sha256,
        "client_id": generated.client_id,
        "review_hash": generated.review_hash,
    }
    with pilot_lock(state):
        attempt = _record_attempt(state, review, session())
        _record_completion(state, review, attempt, generated, evidence)
    staged = stage_proposal(state, "sol", path)
    record_supervisor_review(
        state,
        "sol",
        stage_hash=staged,
        actor="synthetic reviewer",
        decision="reject",
        rationale="Synthetic rejection.",
        citations={},
    )
    assert pending_observation_reviews(state) == []
    report = status_report(state, "observation", Clock.now())
    assert report["supervisor_rejected_reviews"] == {"sol": 1}
    assert report["decision_records"] == {"sol": 0}


@pytest.mark.parametrize(
    "defect",
    [
        "completion_review",
        "completion_attempt",
        "completion_proposal",
        "stage_evidence",
        "duplicate_attempt",
        "incomplete_evidence",
        "wrong_model",
        "wrong_effort",
        "missing_response",
        "invalid_response",
        "invalid_client",
        "invalid_subject",
        "extra_field",
    ],
)
def test_rejection_fails_closed_on_inconsistent_direct_request_chain(
    review_state: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch, defect: str
) -> None:
    from drift.prospective.run import pending_observation_reviews

    state, review = review_state
    generated = invoke(client_for([completed(review)], []), review)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> Any:
            return review.as_of + timedelta(minutes=4)

    monkeypatch.setattr("drift.prospective.direct_responses.datetime", Clock)
    monkeypatch.setattr("drift.prospective.run.datetime", Clock)
    with pilot_lock(state):
        attempt_hash = _record_attempt(state, review, session())
    ledger = SQLiteLedger(state / "observation" / "sol.sqlite", create_schema=False)
    events = ledger.verified_events()
    raw = json.loads(generated.proposal.model_dump_json())
    evidence = {
        "route": generated.route,
        "requested_model": generated.requested_model,
        "observed_model": generated.observed_model,
        "requested_effort": generated.requested_effort,
        "observed_effort": generated.observed_effort,
        "response_id": generated.response_id,
        "account_subject_sha256": generated.account_subject_sha256,
        "client_id": generated.client_id,
        "review_hash": generated.review_hash,
    }
    if defect == "incomplete_evidence":
        evidence = {
            key: evidence[key]
            for key in ("route", "client_id", "account_subject_sha256", "review_hash")
        }
    elif defect == "wrong_model":
        evidence["observed_model"] = "other-model"
    elif defect == "wrong_effort":
        evidence["observed_effort"] = "low"
    elif defect == "missing_response":
        del evidence["response_id"]
    elif defect == "invalid_response":
        evidence["response_id"] = "x" * 201
    elif defect == "invalid_client":
        evidence["client_id"] = "bad-client"
    elif defect == "invalid_subject":
        evidence["account_subject_sha256"] = "invalid"
    elif defect == "extra_field":
        evidence["extra"] = "unexpected"
    completion_payload = {
        "proposal_id": review.proposal_id,
        "review_hash": review.review_hash,
        "attempt_hash": attempt_hash,
        "proposal": raw,
        "runtime_evidence": evidence,
    }
    if defect == "completion_review":
        completion_payload["review_hash"] = "wrong"
    elif defect == "completion_attempt":
        completion_payload["attempt_hash"] = "wrong"
    elif defect == "completion_proposal":
        completion_payload["proposal"] = {**raw, "thesis": "Changed"}
    completion = append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type=PROSPECTIVE_REQUEST_COMPLETION,
        dedup_key=f"prospective-request-completion:{review.proposal_id}",
        timestamp=Clock.now(),
        payload=completion_payload,
        expected_previous_hash=events[-1].event_hash,
    )
    staged_evidence = (
        {**evidence, "response_id": "wrong"} if defect == "stage_evidence" else evidence
    )
    stage = append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type="manager.prospective_stage",
        dedup_key=f"prospective-stage:{review.proposal_id}",
        timestamp=Clock.now(),
        payload={
            "proposal": raw,
            "review_hash": review.review_hash,
            "completion_hash": completion.event_hash,
            "runtime_evidence": staged_evidence,
        },
        expected_previous_hash=completion.event_hash,
    )
    if defect in {
        "incomplete_evidence",
        "wrong_model",
        "wrong_effort",
        "missing_response",
        "invalid_response",
        "invalid_client",
        "invalid_subject",
        "extra_field",
    }:
        from drift.prospective.run import record_supervisor_review

        before = ledger.verified_events()
        with pytest.raises(ValueError, match="invalid supervisor rejection"):
            record_supervisor_review(
                state,
                "sol",
                stage_hash=stage.event_hash,
                actor="reviewer",
                decision="reject",
                rationale="Synthetic rejection.",
                citations={},
            )
        assert ledger.verified_events() == before
    append_manager_event(
        ledger,
        book_id=events[0].entity_id,
        event_type="manager.prospective_supervisor_review",
        dedup_key=f"prospective-supervisor-review:{review.proposal_id}",
        timestamp=Clock.now(),
        payload={
            "stage_hash": stage.event_hash,
            "actor": "reviewer",
            "decision": "reject",
            "rationale": "Synthetic rejection.",
            "citations": {},
        },
        expected_previous_hash=stage.event_hash,
    )
    if defect == "duplicate_attempt":
        current = ledger.verified_events()
        first = next(e for e in current if e.event_hash == attempt_hash)
        append_manager_event(
            ledger,
            book_id=events[0].entity_id,
            event_type=PROSPECTIVE_REQUEST_ATTEMPT,
            dedup_key="duplicate-attempt",
            timestamp=Clock.now(),
            payload=thaw(first.payload),
            expected_previous_hash=current[-1].event_hash,
        )
    before = ledger.verified_events()
    with pytest.raises(ValueError, match="invalid supervisor rejection"):
        pending_observation_reviews(state)
    assert ledger.verified_events() == before

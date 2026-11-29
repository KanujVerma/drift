"""Offline validation and retention of a paired native completion.

No network request is made here. A receipt proves local consistency only, not
provider origin, source rights, actual account settings or a completed decision.
After a decision, structurally valid ingests may contain later information
unrelated to settlement; they do not change the saved review. This is not
permission to retain unlicensed content, and later control reviews are disabled.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from drift.domain.events import AuditEvent
from drift.information.paired_budget import _paired_state, _verify_budget_schema
from drift.manager.models import InvestmentProposal
from drift.prospective.config import MODELS
from drift.prospective.direct_responses import EFFORT, MODEL, GeneratedProposal
from drift.serialization.canonical import content_hash


def _require_matching_completed_account(
    db: sqlite3.Connection, subject_hash: str, client_id: str
) -> None:
    """Fail closed when retained receipts disagree on model or account."""
    for stored_json, stored_hash in db.execute(
        "SELECT receipt_json, receipt_hash FROM completions"
    ):
        try:
            previous = json.loads(stored_json)
        except TypeError, ValueError:
            raise ValueError("invalid earlier paired completion") from None
        if (
            not isinstance(previous, dict)
            or content_hash(previous) != stored_hash
            or previous.get("origin") != "synthetic_fixture"
            or previous.get("account_subject_sha256") != subject_hash
            or previous.get("client_id") != client_id
            or previous.get("requested_model") != MODEL
            or previous.get("observed_model") != MODEL
            or previous.get("requested_effort") != EFFORT
            or previous.get("observed_effort") != EFFORT
        ):
            raise ValueError("paired completion account or earlier receipt mismatch")


def _require_current_locked_snapshot(
    db: sqlite3.Connection, snapshot: dict[str, object], cutoff: datetime
) -> None:
    """Rebuild snapshot from the attached authority and both study ledgers."""
    attached = {
        name: filename for _, name, filename in db.execute("PRAGMA database_list")
    }
    if set(attached) != {"main", "price_book", "research_book"}:
        raise ValueError("invalid paired completion snapshot attachments")
    path = Path(attached["main"])
    rows = db.execute(
        "SELECT arm, path, device, inode, opening FROM books ORDER BY arm"
    ).fetchall()
    books = {row[0]: tuple(row[1:]) for row in rows}
    if len(rows) != 2 or set(books) != {"price", "research"}:
        raise ValueError("invalid paired completion snapshot books")
    for name in ("price", "research"):
        expected = Path(str(books[name][0]))
        if (
            expected != path.parent.resolve() / name / "book.sqlite"
            or Path(attached[f"{name}_book"]).resolve() != expected
        ):
            raise ValueError("invalid paired completion snapshot attachments")
    reviews = _paired_state(db, path, rows, books, cutoff)
    arm = snapshot.get("arm")
    if arm not in ("price", "research") or snapshot != {"arm": arm, **reviews[arm]}:
        raise ValueError("paired completion snapshot changed")


def _record_native_completion(
    db: sqlite3.Connection,
    snapshot: dict[str, object],
    result: GeneratedProposal,
    *,
    expected_subject_hash: str,
    expected_client_id: str,
    recorded_at: datetime,
) -> dict[str, object]:
    """Persist one synthetic fixture inside an active paired lock.

    It does not verify a session or billing, authenticate origin, or make a
    request. The receipt is always marked synthetic and cannot establish a
    provider-observed completion.
    """
    if not db.in_transaction:
        raise ValueError("active paired completion transaction required")
    _verify_budget_schema(db)
    context = snapshot.get("context")
    arm = snapshot.get("arm")
    review_hash = snapshot.get("review_hash")
    attempt_hash = snapshot.get("attempt_hash")
    context_hash = snapshot.get("context_sha256")
    cutoff_value = snapshot.get("as_of")
    attempt_value = snapshot.get("attempt_at")
    next_open_value = snapshot.get("next_open")
    if (
        arm not in ("research", "price")
        or not isinstance(context, dict)
        or not isinstance(review_hash, str)
        or not isinstance(attempt_hash, str)
        or not isinstance(context_hash, str)
        or content_hash(context) != context_hash
        or not all(
            isinstance(value, str)
            for value in (cutoff_value, attempt_value, next_open_value)
        )
        or recorded_at.tzinfo is None
        or recorded_at.utcoffset() is None
    ):
        raise ValueError("invalid paired completion snapshot")
    assert isinstance(cutoff_value, str)
    assert isinstance(attempt_value, str)
    assert isinstance(next_open_value, str)
    try:
        cutoff = datetime.fromisoformat(cutoff_value)
        attempt_at = datetime.fromisoformat(attempt_value)
        next_open = datetime.fromisoformat(next_open_value)
    except ValueError:
        raise ValueError("invalid paired completion time") from None
    if any(
        value.tzinfo is None or value.utcoffset() is None
        for value in (cutoff, attempt_at, next_open)
    ):
        raise ValueError("invalid paired completion time")
    recorded_at = recorded_at.astimezone(UTC)
    if not cutoff <= attempt_at < recorded_at < next_open:
        raise ValueError("invalid paired completion time")
    _require_current_locked_snapshot(db, snapshot, cutoff)
    proposal = result.proposal
    evidence = context.get("evidence")
    if not isinstance(evidence, list):
        raise ValueError("invalid paired completion evidence")
    visible = {
        row.get("evidence_id")
        for row in evidence
        if isinstance(row, dict) and isinstance(row.get("evidence_id"), str)
    }
    if (
        result.review_hash != review_hash
        or result.requested_model != MODEL
        or result.observed_model != MODEL
        or result.requested_effort != EFFORT
        or result.observed_effort != EFFORT
        or result.route != "chatgpt-plan-responses"
        or not isinstance(result.response_id, str)
        or not result.response_id
        or len(result.response_id) > 200
        or re.fullmatch(r"[0-9a-f]{64}", expected_subject_hash) is None
        or result.account_subject_sha256 != expected_subject_hash
        or not expected_client_id.startswith("oaiapp_")
        or result.client_id != expected_client_id
        or str(proposal.proposal_id) != snapshot.get("proposal_id")
        or proposal.symbol != snapshot.get("symbol")
        or proposal.as_of != cutoff
        or proposal.execution != "simulation"
        or proposal.inference != "native_supervised"
        or proposal.model_identity != MODELS["sol"]
        or proposal.system_cost is not None
        or not set(proposal.evidence_ids) <= visible
    ):
        raise ValueError("unverified paired completion")
    day = cutoff.astimezone(UTC).date().isoformat()
    dispatch = db.execute(
        "SELECT review_hash, attempt_hash, context_hash FROM dispatches "
        "WHERE day = ? AND arm = ?",
        (day, arm),
    ).fetchone()
    if dispatch != (review_hash, attempt_hash, context_hash):
        raise ValueError("paired completion dispatch mismatch")
    _require_matching_completed_account(db, expected_subject_hash, expected_client_id)
    receipt: dict[str, object] = {
        "version": 1,
        "origin": "synthetic_fixture",
        "arm": arm,
        "cutoff": cutoff.astimezone(UTC).isoformat(),
        "recorded_at": recorded_at.isoformat(),
        "review_hash": review_hash,
        "attempt_hash": attempt_hash,
        "context_sha256": context_hash,
        "route": result.route,
        "requested_model": result.requested_model,
        "observed_model": result.observed_model,
        "requested_effort": result.requested_effort,
        "observed_effort": result.observed_effort,
        "response_id": result.response_id,
        "account_subject_sha256": result.account_subject_sha256,
        "client_id": result.client_id,
        "proposal": proposal.model_dump(mode="json"),
    }
    try:
        db.execute(
            "INSERT INTO completions VALUES (?, ?, ?, ?, ?)",
            (
                day,
                arm,
                result.response_id,
                json.dumps(receipt, sort_keys=True, separators=(",", ":")),
                content_hash(receipt),
            ),
        )
    except sqlite3.IntegrityError:
        raise ValueError("paired completion already recorded") from None
    return receipt


def _load_validated_pair(
    budget_path: Path, cutoff: datetime, *, allow_settled_history: bool = False
) -> dict[str, tuple[InvestmentProposal, datetime, str]]:
    """Revalidate two locally recorded completions against their ledger prefixes.

    Receipts establish local consistency, not a provider signature or source rights.
    """
    from contextlib import closing

    from drift.information.decision import _validate_scripted_proposal
    from drift.information.paired_budget import (
        _book_identity,
        _open_budget,
        _require_initial_research,
        _reviewed_prices_match,
    )
    from drift.information.price_context import validate_first_price_review
    from drift.information.study_matching import compare_price_inputs
    from drift.information.study_model import _study_attempt_days
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import (
        DECISION,
        FILL,
        INFORMATION_REQUEST_ATTEMPT,
        INGEST,
        MARK,
        advance_dates,
        evidence_hash,
        identity_hash,
        packet_through,
        replay,
        security_for,
        symbol_for,
        thaw,
    )
    from drift.manager.models import EvidenceItem, IngestBatch
    from drift.manager.service import (
        _close_observation,
        _latest_fill_id,
        _session_bounds,
        _study_mark_session,
    )

    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("aware paired completion cutoff required")
    cutoff = cutoff.astimezone(UTC)
    budget_path = budget_path.resolve(strict=True)
    if budget_path.name != "budget.sqlite":
        raise ValueError("invalid paired completion authority")
    with closing(_open_budget(budget_path)) as db, db:
        _verify_budget_schema(db)
        rows = db.execute(
            "SELECT arm, path, device, inode, opening FROM books ORDER BY arm"
        ).fetchall()
        books = {row[0]: tuple(row[1:]) for row in rows}
        if len(rows) != 2 or set(books) != {"price", "research"}:
            raise ValueError("invalid paired completion books")
        for name in ("price", "research"):
            identity = books[name]
            book_path = Path(identity[0])
            if (
                book_path != budget_path.parent / name / "book.sqlite"
                or _book_identity(book_path) != identity
            ):
                raise ValueError("paired completion book changed")
            db.execute(
                f"ATTACH DATABASE ? AS {name}_book", (book_path.as_uri() + "?mode=rw",)
            )
        db.execute("BEGIN IMMEDIATE")
        _verify_budget_schema(db)
        info = budget_path.stat()
        if (
            db.execute("SELECT path, device, inode FROM authority").fetchall()
            != [(str(budget_path), info.st_dev, info.st_ino)]
            or db.execute(
                "SELECT arm, path, device, inode, opening FROM books ORDER BY arm"
            ).fetchall()
            != rows
        ):
            raise ValueError("paired completion authority changed")
        day = cutoff.date().isoformat()
        completion_rows = db.execute(
            "SELECT arm, response_id, receipt_json, receipt_hash "
            "FROM completions WHERE day = ?",
            (day,),
        ).fetchall()
        if len(completion_rows) != 2 or {row[0] for row in completion_rows} != {
            "price",
            "research",
        }:
            raise ValueError("both paired completions are required")
        contexts: dict[str, Mapping[str, object]] = {}
        symbols: dict[str, str] = {}
        proposals: dict[str, tuple[InvestmentProposal, datetime, str]] = {}
        deadlines: dict[str, datetime] = {}
        session_closes: dict[str, datetime] = {}
        security_ids: dict[str, str] = {}
        suffixes: dict[str, tuple[AuditEvent, ...]] = {}
        prefixes: dict[str, tuple[AuditEvent, ...]] = {}
        mapping: dict[str, str] = {}
        subject_hash = None
        client_id = None
        for name, response_id, stored, receipt_hash in completion_rows:
            try:
                receipt = json.loads(stored)
            except TypeError, ValueError:
                raise ValueError("invalid paired completion receipt") from None
            if (
                not isinstance(receipt, dict)
                or set(receipt)
                != {
                    "version",
                    "origin",
                    "arm",
                    "cutoff",
                    "recorded_at",
                    "review_hash",
                    "attempt_hash",
                    "context_sha256",
                    "route",
                    "requested_model",
                    "observed_model",
                    "requested_effort",
                    "observed_effort",
                    "response_id",
                    "account_subject_sha256",
                    "client_id",
                    "proposal",
                }
                or json.dumps(receipt, sort_keys=True, separators=(",", ":")) != stored
                or content_hash(receipt) != receipt_hash
                or receipt.get("version") != 1
                or receipt.get("origin") != "synthetic_fixture"
                or receipt.get("arm") != name
                or receipt.get("cutoff") != cutoff.isoformat()
                or receipt.get("response_id") != response_id
                or not isinstance(response_id, str)
                or not response_id
                or len(response_id) > 200
                or receipt.get("route") != "chatgpt-plan-responses"
                or receipt.get("requested_model") != MODEL
                or receipt.get("observed_model") != MODEL
                or receipt.get("requested_effort") != EFFORT
                or receipt.get("observed_effort") != EFFORT
            ):
                raise ValueError("invalid paired completion receipt")
            current_subject = receipt.get("account_subject_sha256")
            current_client = receipt.get("client_id")
            if (
                not isinstance(current_subject, str)
                or re.fullmatch(r"[0-9a-f]{64}", current_subject) is None
                or not isinstance(current_client, str)
                or not current_client.startswith("oaiapp_")
                or (subject_hash is not None and subject_hash != current_subject)
                or (client_id is not None and client_id != current_client)
            ):
                raise ValueError("paired completion account mismatch")
            subject_hash, client_id = current_subject, current_client
            book_path = Path(books[name][0])
            if _book_identity(book_path) != books[name]:
                raise ValueError("paired completion book changed")
            events = SQLiteLedger.open_existing(book_path).verified_events()
            indexes = [
                i
                for i, event in enumerate(events)
                if event.event_hash == receipt.get("attempt_hash")
            ]
            if len(indexes) != 1 or indexes[0] < 1:
                raise ValueError("paired completion attempt missing")
            index = indexes[0]
            attempt, review = events[index], events[index - 1]
            prefix = events[: index + 1]
            packet, mandate, *_ = replay(prefix)
            if (
                attempt.event_type != INFORMATION_REQUEST_ATTEMPT
                or review.event_hash != receipt.get("review_hash")
                or review.timestamp != cutoff
                or day not in _study_attempt_days(prefix, packet, mandate, book_path)
            ):
                raise ValueError("paired completion review mismatch")
            payload = thaw(review.payload)
            context = payload.get("context")
            if not isinstance(context, dict) or payload.get(
                "context_sha256"
            ) != receipt.get("context_sha256"):
                raise ValueError("paired completion context mismatch")
            if name == "price":
                mapping = validate_first_price_review(prefix[:-1])
            else:
                if payload.get("arm") == "price" or not isinstance(
                    context.get("research_information"), dict
                ):
                    raise ValueError("paired research completion mismatch")
                _require_initial_research(prefix[:-2], context, cutoff)
            dispatch = db.execute(
                "SELECT review_hash, attempt_hash, context_hash "
                "FROM dispatches WHERE day = ? AND arm = ?",
                (day, name),
            ).fetchone()
            if dispatch != (
                receipt.get("review_hash"),
                receipt.get("attempt_hash"),
                receipt.get("context_sha256"),
            ):
                raise ValueError("paired completion dispatch mismatch")
            try:
                proposal = InvestmentProposal.model_validate_json(
                    json.dumps(receipt.get("proposal"))
                )
                completed_at = datetime.fromisoformat(receipt["recorded_at"])
            except KeyError, TypeError, ValueError:
                raise ValueError("invalid paired completion proposal") from None
            next_open = min(
                session.opened_at
                for session in packet.sessions
                if session.opened_at > cutoff
            )
            if (
                completed_at.tzinfo is None
                or completed_at.utcoffset() is None
                or not attempt.timestamp < completed_at < next_open
                or proposal.inference != "native_supervised"
                or proposal.execution != "simulation"
                or proposal.model_identity != MODELS["sol"]
                or proposal.system_cost is not None
            ):
                raise ValueError("invalid paired completion proposal")
            surrogate = proposal.model_copy(
                update={"inference": "scripted", "model_identity": None}
            )
            _validate_scripted_proposal(payload, surrogate)
            if name == "price":
                proposal = proposal.model_copy(
                    update={
                        "evidence_ids": tuple(
                            mapping[item] for item in proposal.evidence_ids
                        )
                    }
                )
            contexts[name] = context
            symbols[name] = proposal.symbol
            proposals[name] = (proposal, completed_at, receipt_hash)
            deadlines[name] = next_open
            session_closes[name] = next(
                session.closed_at
                for session in packet.sessions
                if session.opened_at == next_open
            )
            security_ids[name] = str(security_for(packet, proposal.symbol))
            suffixes[name] = events[index + 1 :]
            prefixes[name] = prefix
        assert subject_hash is not None and client_id is not None
        _require_matching_completed_account(db, subject_hash, client_id)
        if symbols["price"] != symbols["research"] or not _reviewed_prices_match(
            contexts["price"], contexts["research"], mapping
        ):
            raise ValueError("paired completion contexts do not match")
        match = compare_price_inputs(
            Path(books["research"][0]), Path(books["price"][0]), cutoff
        )
        if match.get("status") != "matched_provisional":
            raise ValueError("paired completion prices are not matched")
        completion_time = max(row[1] for row in proposals.values())
        for name, suffix in suffixes.items():
            if not suffix:
                continue
            decision = suffix[0]
            if decision.event_type != DECISION:
                raise ValueError("paired completion decision history changed")
            decision_data = thaw(decision.payload)
            if (
                decision.timestamp <= completion_time
                or decision.timestamp >= deadlines[name]
                or decision_data.get("proposal")
                != proposals[name][0].model_dump(mode="json")
                or decision_data.get("information_completion_receipt_sha256")
                != proposals[name][2]
                or decision_data.get("information_completion_origin")
                != "synthetic_fixture"
                or (len(suffix) > 1 and not allow_settled_history)
            ):
                raise ValueError("paired completion decision history changed")
            previous = decision.timestamp
            settlement_seen = False
            settlement_status = None
            history = [*prefixes[name], decision]
            for later in suffix[1:]:
                if later.timestamp <= decision.timestamp or later.timestamp < previous:
                    raise ValueError("paired completion decision history time changed")
                data = thaw(later.payload)
                if later.event_type == MARK:
                    if (
                        not settlement_seen
                        or settlement_status != "filled"
                        or data.get("fill") is not None
                    ):
                        raise ValueError("invalid paired completion mark history")
                    history_tuple = tuple(history)
                    opening_packet, mark_mandate, _, _, _, kernel = replay(
                        history_tuple
                    )
                    visible = packet_through(history_tuple, until=later.timestamp)
                    book_path = Path(books[name][0])
                    target = _study_mark_session(
                        visible, mark_mandate, later.timestamp, book_path
                    )
                    if target is None or target < kernel.state.session_key.local_date:
                        raise ValueError("invalid paired completion mark time")
                    session_open, session_close = _session_bounds(visible, target)
                    expected_marks = []
                    for holding in kernel.state.holdings:
                        symbol = symbol_for(visible, holding.security_id)
                        item = _close_observation(
                            visible,
                            mark_mandate,
                            symbol,
                            as_of=later.timestamp,
                            session_open=session_open,
                            session_close=session_close,
                            opening_packet=opening_packet,
                        )
                        if not isinstance(item, EvidenceItem):
                            raise ValueError("invalid paired completion mark evidence")
                        expected_marks.append(
                            {
                                "close_price": item.price,
                                "evidence_hash": evidence_hash(item),
                                "evidence_id": item.evidence_id,
                                "security_id": str(holding.security_id),
                            }
                        )
                    if (
                        not expected_marks
                        or data.get("mark") != expected_marks
                        or data.get("advances")
                        != advance_dates(
                            visible, kernel.state.session_key.local_date, target
                        )
                        or later.deduplication_key
                        != f"mark:{target.isoformat()}:{_latest_fill_id(history_tuple)}"
                    ):
                        raise ValueError("invalid paired completion mark evidence")
                elif later.event_type == FILL:
                    order = proposals[name][0]
                    status = data.get("status")
                    fill = data.get("fill")
                    if (
                        settlement_seen
                        or decision_data.get("status") != "accepted"
                        or decision_data.get("fill_state") != "pending"
                        or order.action not in ("buy", "sell")
                        or later.deduplication_key != f"fill:{order.proposal_id}"
                        or data.get("proposal_id") != str(order.proposal_id)
                        or later.timestamp < deadlines[name]
                        or status not in ("filled", "rejected", "expired")
                    ):
                        raise ValueError("paired completion decision history changed")
                    if status == "filled":
                        evidence_id = data.get("price_evidence_id")
                        if (
                            not isinstance(fill, dict)
                            or fill.get("side") != order.action
                            or type(fill.get("quantity")) is not int
                            or fill.get("quantity") != order.quantity
                            or fill.get("security_id") != security_ids[name]
                            or not isinstance(evidence_id, str)
                            or not evidence_id
                            or fill.get("price_evidence_id") != evidence_id
                            or not isinstance(fill.get("fill_price"), str)
                            or not isinstance(fill.get("transaction_costs"), str)
                        ):
                            raise ValueError(
                                "paired completion decision history changed"
                            )
                    elif fill is not None:
                        raise ValueError("paired completion decision history changed")
                    if status in ("filled", "rejected"):
                        if later.timestamp > session_closes[name]:
                            raise ValueError(
                                "settlement is outside the next declared session"
                            )
                        source_hash = data.get("exploratory_receipt_sha256")
                        evidence_id = data.get("price_evidence_id")
                        if (
                            not isinstance(evidence_id, str)
                            or not evidence_id
                            or not isinstance(source_hash, str)
                            or re.fullmatch(r"[0-9a-f]{64}", source_hash) is None
                        ):
                            raise ValueError(
                                "paired completion decision history changed"
                            )
                    elif (
                        later.timestamp <= session_closes[name]
                        or data.get("price_evidence_id") is not None
                    ):
                        raise ValueError("paired completion decision history changed")
                    settlement_seen = True
                    settlement_status = status
                elif later.event_type == INGEST:
                    try:
                        batch = IngestBatch.model_validate_json(json.dumps(data))
                    except TypeError, ValueError:
                        raise ValueError("invalid paired completion ingest") from None
                    if (
                        batch.available_at != later.timestamp
                        or later.deduplication_key != f"ingest:{identity_hash(batch)}"
                    ):
                        raise ValueError("invalid paired completion ingest")
                else:
                    raise ValueError("paired completion decision history changed")
                previous = later.timestamp
                history.append(later)
        return proposals


def validate_native_for_book(
    book_path: Path,
    proposal: InvestmentProposal,
    recorded_at: datetime,
    *,
    allow_settled_history: bool = False,
) -> str:
    """Check a native decision against the fixed authority's two receipts."""
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise ValueError("native decision needs an aware recording time")
    resolved = book_path.resolve(strict=True)
    arm = resolved.parent.name
    if arm not in ("price", "research") or resolved.name != "book.sqlite":
        raise ValueError("native decision requires an isolated paired book")
    pair = _load_validated_pair(
        resolved.parent.parent / "budget.sqlite",
        proposal.as_of,
        allow_settled_history=allow_settled_history,
    )
    expected, _, receipt_hash = pair[arm]
    if proposal != expected or recorded_at <= max(row[1] for row in pair.values()):
        raise ValueError("native decision does not match its paired completion")
    return receipt_hash


def submit_paired_native(
    budget_path: Path, arm: str, cutoff: datetime, *, recorded_at: datetime
) -> dict[str, object]:
    """Submit a retained pair completion as an offline simulated decision.

    Receipt consistency is not proof of provider origin, actual time or rights.
    No model, broker or market-data request is made here.
    """
    from drift.information.decision import _book

    if arm not in ("price", "research"):
        raise ValueError("invalid paired decision arm")
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise ValueError("native decision needs an aware recording time")
    budget_path = budget_path.resolve(strict=True)
    pair = _load_validated_pair(budget_path, cutoff)
    proposal, _, receipt_hash = pair[arm]
    if recorded_at <= max(row[1] for row in pair.values()):
        raise ValueError("native decision must follow both paired completions")
    ledger, manager = _book(budget_path.parent / arm / "book.sqlite")
    events = ledger.verified_events()
    result = manager.propose(
        proposal,
        enforce_event_time=False,
        expected_review_head=events[-1].event_hash,
        recorded_at=recorded_at,
    )
    return {
        "decision": result,
        "receipt_sha256": receipt_hash,
        "receipt_origin": "synthetic_fixture",
        "limitations": [
            "Offline simulation; receipt and source origin are not authenticated.",
            "Caller-supplied clock; no model request occurs during submission.",
        ],
    }


@contextmanager
def native_submission_guard(
    book_path: Path, proposal: InvestmentProposal, recorded_at: datetime
) -> Iterator[str]:
    """Keep the authority and other ledger locked while a native decision appends.

    The selected ledger remains protected by its expected-head append. This
    guards ordinary SQLite writers, not hostile file replacement or provenance.
    """
    from contextlib import closing

    from drift.information.paired_budget import _book_identity, _open_budget
    from drift.ledger.sqlite import SQLiteLedger

    resolved = book_path.resolve(strict=True)
    arm = resolved.parent.name
    if arm not in ("price", "research") or resolved.name != "book.sqlite":
        raise ValueError("native decision requires an isolated paired book")
    other = "research" if arm == "price" else "price"
    root = resolved.parent.parent
    budget = root / "budget.sqlite"
    other_path = root / other / "book.sqlite"
    before = SQLiteLedger.open_existing(other_path).verified_events()[-1].event_hash
    pair = _load_validated_pair(budget, proposal.as_of)
    expected, _, selected_hash = pair[arm]
    if proposal != expected or recorded_at <= max(row[1] for row in pair.values()):
        raise ValueError("native decision does not match its paired completion")
    with closing(_open_budget(budget)) as db, db:
        _verify_budget_schema(db)
        rows = db.execute(
            "SELECT arm, path, device, inode, opening FROM books ORDER BY arm"
        ).fetchall()
        books = {row[0]: tuple(row[1:]) for row in rows}
        if len(rows) != 2 or set(books) != {"price", "research"}:
            raise ValueError("paired completion books changed")
        for name in ("price", "research"):
            expected_path = root / name / "book.sqlite"
            if (
                Path(str(books[name][0])) != expected_path
                or _book_identity(expected_path) != books[name]
            ):
                raise ValueError("paired completion book changed")
        db.execute(
            "ATTACH DATABASE ? AS other_book", (other_path.as_uri() + "?mode=rw",)
        )
        db.execute("BEGIN IMMEDIATE")
        _verify_budget_schema(db)
        info = budget.stat()
        if (
            db.execute("SELECT path, device, inode FROM authority").fetchall()
            != [(str(budget), info.st_dev, info.st_ino)]
            or db.execute(
                "SELECT arm, path, device, inode, opening FROM books ORDER BY arm"
            ).fetchall()
            != rows
        ):
            raise ValueError("paired completion authority changed")
        if _book_identity(other_path) != books[other] or (
            SQLiteLedger.open_existing(other_path).verified_events()[-1].event_hash
            != before
        ):
            raise ValueError("paired completion other book changed")
        day = proposal.as_of.astimezone(UTC).date().isoformat()
        receipts = db.execute(
            "SELECT arm, receipt_json, receipt_hash FROM completions WHERE day = ?",
            (day,),
        ).fetchall()
        if len(receipts) != 2 or {row[0] for row in receipts} != {"price", "research"}:
            raise ValueError("paired completions changed")
        for name, stored, receipt_hash in receipts:
            try:
                receipt = json.loads(stored)
            except TypeError, ValueError:
                raise ValueError("paired completion receipt changed") from None
            if (
                not isinstance(receipt, dict)
                or content_hash(receipt) != receipt_hash
                or receipt_hash != pair[name][2]
            ):
                raise ValueError("paired completion receipt changed")
            dispatch = db.execute(
                "SELECT review_hash, attempt_hash, context_hash "
                "FROM dispatches WHERE day = ? AND arm = ?",
                (day, name),
            ).fetchone()
            if dispatch != (
                receipt.get("review_hash"),
                receipt.get("attempt_hash"),
                receipt.get("context_sha256"),
            ):
                raise ValueError("paired completion dispatch changed")
        yield selected_hash

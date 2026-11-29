"""Shared offline attempt reservations for two separate study ledgers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_information_request_budget import CUTOFF
from test_information_study_matching import _books
from test_manager_cycle import BUY_ID

from drift.information.decision import prepare_review
from drift.information.price_context import prepare_price_review
from drift.information.study_model import reserve_request
from drift.information.workflow import Store
from drift.manager.models import ResearchPacket, SimulationMandate


def _reserved_books(tmp_path: Path) -> tuple[Path, Path]:
    a, b = _books(tmp_path)
    a.parent.rename(tmp_path / "research")
    b.parent.rename(tmp_path / "price")
    a = tmp_path / "research" / "book.sqlite"
    b = tmp_path / "price" / "book.sqlite"
    for index, path in enumerate((a, b)):
        if index == 0:
            with Store(tmp_path / f"research-{index}.sqlite") as store:
                prepare_review(store, path, BUY_ID, CUTOFF, "daily", symbol="ACME")
        else:
            prepare_price_review(path, BUY_ID, CUTOFF, symbol="ACME")
        reserve_request(path, CUTOFF + timedelta(seconds=1))
    return a, b


def test_shared_budget_persists_one_attempt_per_arm(tmp_path: Path) -> None:
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    first = reserve_pair_attempt(budget, "research", CUTOFF)
    second = reserve_pair_attempt(budget, "price", CUTOFF)
    assert first["arm"] == "research" and second["arm"] == "price"
    assert first["review_hash"] and second["review_hash"]
    for arm in ("research", "price"):
        with pytest.raises(ValueError, match="already"):
            reserve_pair_attempt(budget, arm, CUTOFF)


def test_shared_budget_concurrent_same_arm_is_consumed_once(tmp_path: Path) -> None:
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)

    def attempt(_: int) -> dict[str, str] | ValueError:
        try:
            return reserve_pair_attempt(budget, "price", CUTOFF)
        except ValueError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sum(isinstance(result, dict) for result in results) == 1


def test_shared_budget_refuses_same_ledger_or_replacement(tmp_path: Path) -> None:
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    with pytest.raises(ValueError, match="distinct"):
        create_budget(tmp_path / "bad.sqlite", research_book=a, price_book=a)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    replacement = tmp_path / "replacement.sqlite"
    replacement.write_bytes(b.read_bytes())
    b.unlink()
    replacement.rename(b)
    with pytest.raises(ValueError, match="changed"):
        reserve_pair_attempt(budget, "price", CUTOFF)


def test_shared_budget_requires_matching_reserved_cutoff(tmp_path: Path) -> None:
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    with pytest.raises(ValueError, match="cutoff"):
        reserve_pair_attempt(budget, "research", CUTOFF + timedelta(seconds=1))
    assert reserve_pair_attempt(budget, "research", CUTOFF)["arm"] == "research"


def test_shared_budget_refuses_insecure_permissions_and_existing_file(
    tmp_path: Path,
) -> None:
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    with pytest.raises(FileExistsError):
        create_budget(budget, research_book=a, price_book=b)
    budget.chmod(0o644)
    with pytest.raises(ValueError, match="budget file"):
        reserve_pair_attempt(budget, "research", CUTOFF)


def test_shared_budget_copy_cannot_be_used_as_a_fresh_authority(tmp_path: Path) -> None:
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    clone = tmp_path / "clone.sqlite"
    clone.write_bytes(budget.read_bytes())
    clone.chmod(0o600)
    with pytest.raises(ValueError, match="authority"):
        reserve_pair_attempt(clone, "price", CUTOFF)
    assert reserve_pair_attempt(budget, "price", CUTOFF)["arm"] == "price"


def test_shared_budget_refuses_missing_unique_constraint(tmp_path: Path) -> None:
    import sqlite3

    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    with sqlite3.connect(budget) as db:
        db.execute("DROP TABLE attempts")
        db.execute(
            "CREATE TABLE attempts (day TEXT NOT NULL, arm TEXT NOT NULL, "
            "review_hash TEXT NOT NULL, attempt_hash TEXT NOT NULL, "
            "context_hash TEXT NOT NULL)"
        )
    with pytest.raises(ValueError, match="schema"):
        reserve_pair_attempt(budget, "price", CUTOFF)


def test_shared_budget_holds_book_write_lock_until_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from drift.information import paired_budget
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import REFLECTION, append_manager_event

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    paired_budget.create_budget(budget, research_book=a, price_book=b)
    original = paired_budget._book_identity
    completed = threading.Event()
    calls = 0
    writers = []
    errors = []

    def write_event() -> None:
        try:
            ledger = SQLiteLedger(b, create_schema=False)
            events = ledger.verified_events()
            append_manager_event(
                ledger,
                book_id=events[0].entity_id,
                event_type=REFLECTION,
                dedup_key="concurrent-test",
                timestamp=CUTOFF + timedelta(seconds=2),
                payload={},
                expected_previous_hash=events[-1].event_hash,
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            completed.set()

    def identity_with_writer(path: Path) -> tuple[str, int, int, str]:
        nonlocal calls
        calls += 1
        result = original(path)
        if calls == 3:
            writer = threading.Thread(target=write_event)
            writers.append(writer)
            writer.start()
            assert not completed.wait(0.3), "ledger changed before budget commit"
        return result

    monkeypatch.setattr(paired_budget, "_book_identity", identity_with_writer)
    try:
        paired_budget.reserve_pair_attempt(budget, "price", CUTOFF)
    finally:
        for writer in writers:
            writer.join(timeout=10)
    assert completed.is_set()
    assert not errors


@pytest.mark.parametrize(
    "sql", ["DELETE FROM attempts", "UPDATE attempts SET arm = 'research'"]
)
def test_shared_attempts_cannot_be_deleted_or_rewritten(
    tmp_path: Path, sql: str
) -> None:
    import sqlite3

    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    reserve_pair_attempt(budget, "price", CUTOFF)
    with sqlite3.connect(budget) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute(sql)
    with pytest.raises(ValueError, match="already"):
        reserve_pair_attempt(budget, "price", CUTOFF)


def test_shared_attempt_cannot_be_replaced_by_insert(tmp_path: Path) -> None:
    import sqlite3

    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    reserve_pair_attempt(budget, "price", CUTOFF)
    with sqlite3.connect(budget) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT OR REPLACE INTO attempts VALUES (?, ?, ?, ?, ?)",
            (CUTOFF.date().isoformat(), "price", "fake", "fake", "fake"),
        )


def test_reservation_recovers_from_process_exit_before_and_after_commit(
    tmp_path: Path,
) -> None:
    import subprocess
    import sys

    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    script = """
import os, sys
from datetime import datetime
from pathlib import Path
from drift.information import paired_budget
original = paired_budget._book_identity
calls = 0
def interrupted(path):
    global calls
    calls += 1
    result = original(path)
    if calls == 3 and sys.argv[2] == "before":
        os._exit(23)
    return result
paired_budget._book_identity = interrupted
paired_budget.reserve_pair_attempt(
    Path(sys.argv[1]), "price", datetime.fromisoformat(sys.argv[3])
)
os._exit(24)
"""
    before = subprocess.run(
        [sys.executable, "-c", script, str(budget), "before", CUTOFF.isoformat()],
        check=False,
        timeout=15,
    )
    assert before.returncode == 23
    after = subprocess.run(
        [sys.executable, "-c", script, str(budget), "after", CUTOFF.isoformat()],
        check=False,
        timeout=15,
    )
    assert after.returncode == 24
    with pytest.raises(ValueError, match="already"):
        reserve_pair_attempt(budget, "price", CUTOFF)


def test_shared_budget_rejects_a_second_authority_for_the_same_pair(
    tmp_path: Path,
) -> None:
    from drift.information.paired_budget import create_budget

    a, b = _reserved_books(tmp_path)
    create_budget(tmp_path / "budget.sqlite", research_book=a, price_book=b)
    with pytest.raises(ValueError, match="authority location"):
        create_budget(tmp_path / "another.sqlite", research_book=a, price_book=b)


def test_paired_snapshot_requires_both_attempts_and_hides_research(
    tmp_path: Path,
) -> None:
    import json

    from drift.information.paired_budget import (
        create_budget,
        paired_request_snapshot,
        reserve_pair_attempt,
    )

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    reserve_pair_attempt(budget, "price", CUTOFF)
    with pytest.raises(ValueError, match="both.*attempt"):
        with paired_request_snapshot(budget, "price", CUTOFF):
            pass
    reserve_pair_attempt(budget, "research", CUTOFF)
    with paired_request_snapshot(budget, "price", CUTOFF) as snapshot:
        assert snapshot["arm"] == "price"
        assert snapshot["symbol"] == "ACME"
        assert "Filing excerpt" not in json.dumps(snapshot["context"])
        context = snapshot["context"]
        assert isinstance(context, dict)
        assert "research_information" not in context
        assert snapshot["review_hash"]
    with paired_request_snapshot(budget, "research", CUTOFF) as snapshot:
        assert snapshot["symbol"] == "ACME"
        context = snapshot["context"]
        assert isinstance(context, dict)
        assert "research_information" in context


def test_paired_snapshot_holds_both_books_until_release(tmp_path: Path) -> None:
    import threading

    from drift.information.paired_budget import (
        create_budget,
        paired_request_snapshot,
        reserve_pair_attempt,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import REFLECTION, append_manager_event

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    for arm in ("research", "price"):
        reserve_pair_attempt(budget, arm, CUTOFF)
    completed = threading.Event()
    errors = []

    def write_other_book() -> None:
        try:
            ledger = SQLiteLedger(a, create_schema=False)
            events = ledger.verified_events()
            append_manager_event(
                ledger,
                book_id=events[0].entity_id,
                event_type=REFLECTION,
                dedup_key="other-arm-concurrent-test",
                timestamp=CUTOFF + timedelta(seconds=2),
                payload={},
                expected_previous_hash=events[-1].event_hash,
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            completed.set()

    writer = None
    try:
        with paired_request_snapshot(budget, "price", CUTOFF):
            writer = threading.Thread(target=write_other_book)
            writer.start()
            assert not completed.wait(0.3)
    finally:
        if writer is not None:
            writer.join(timeout=10)
    assert completed.is_set()
    assert not errors
    with pytest.raises(ValueError, match="head.*changed"):
        with paired_request_snapshot(budget, "research", CUTOFF):
            pass


def test_paired_snapshot_cannot_dispatch_same_arm_twice(tmp_path: Path) -> None:
    from drift.information.paired_budget import (
        create_budget,
        paired_request_snapshot,
        reserve_pair_attempt,
    )

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    for arm in ("research", "price"):
        reserve_pair_attempt(budget, arm, CUTOFF)
    with paired_request_snapshot(budget, "price", CUTOFF):
        pass
    with pytest.raises(ValueError, match="already dispatched"):
        with paired_request_snapshot(budget, "price", CUTOFF):
            pass


def test_paired_dispatch_stays_spent_after_process_exit(tmp_path: Path) -> None:
    import subprocess
    import sys

    from drift.information.paired_budget import (
        create_budget,
        paired_request_snapshot,
        reserve_pair_attempt,
    )

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    for arm in ("research", "price"):
        reserve_pair_attempt(budget, arm, CUTOFF)
    script = """
import os, sys
from datetime import datetime
from pathlib import Path
from drift.information.paired_budget import paired_request_snapshot
with paired_request_snapshot(
    Path(sys.argv[1]), "price", datetime.fromisoformat(sys.argv[2])
):
    os._exit(33)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(budget), CUTOFF.isoformat()],
        check=False,
        timeout=15,
    )
    assert result.returncode == 33
    with pytest.raises(ValueError, match="already dispatched"):
        with paired_request_snapshot(budget, "price", CUTOFF):
            pass


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM dispatches",
        "UPDATE dispatches SET arm = 'research'",
        "INSERT OR REPLACE INTO dispatches SELECT * FROM dispatches",
    ],
)
def test_paired_dispatch_cannot_be_removed_or_replaced(
    tmp_path: Path, sql: str
) -> None:
    import sqlite3

    from drift.information.paired_budget import (
        create_budget,
        paired_request_snapshot,
        reserve_pair_attempt,
    )

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    for arm in ("research", "price"):
        reserve_pair_attempt(budget, arm, CUTOFF)
    with paired_request_snapshot(budget, "price", CUTOFF):
        pass
    with sqlite3.connect(budget) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute(sql)
    with pytest.raises(ValueError, match="already dispatched"):
        with paired_request_snapshot(budget, "price", CUTOFF):
            pass


def test_failed_post_commit_recheck_keeps_dispatch_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from drift.information import paired_budget

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    paired_budget.create_budget(budget, research_book=a, price_book=b)
    for arm in ("research", "price"):
        paired_budget.reserve_pair_attempt(budget, arm, CUTOFF)
    original = paired_budget._paired_state
    calls = 0

    def fail_on_recheck(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("synthetic post-commit failure")
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(paired_budget, "_paired_state", fail_on_recheck)
        with pytest.raises(ValueError, match="post-commit"):
            with paired_budget.paired_request_snapshot(budget, "price", CUTOFF):
                pass
    with pytest.raises(ValueError, match="already dispatched"):
        with paired_budget.paired_request_snapshot(budget, "price", CUTOFF):
            pass


def _custom_paired_reviews(
    tmp_path: Path,
    packet: ResearchPacket,
    mandate: SimulationMandate,
    research_symbol: str,
    price_symbol: str,
) -> Path:
    from test_manager_cycle import OPEN

    from drift.information.paired_budget import create_budget, reserve_pair_attempt
    from drift.information.study_execution import configure_exploratory_costs
    from drift.manager.service import PortfolioManager

    for name in ("research", "price"):
        (tmp_path / name).mkdir()
    a, b = tmp_path / "research" / "book.sqlite", tmp_path / "price" / "book.sqlite"
    for book in (a, b):
        PortfolioManager.open(book, packet, mandate)
        configure_exploratory_costs(
            book, basis_points=10, feed="iex", configured_at=OPEN + timedelta(seconds=1)
        )
    with Store(tmp_path / "cache.sqlite") as store:
        prepare_review(store, a, BUY_ID, CUTOFF, "daily", symbol=research_symbol)
    prepare_price_review(b, BUY_ID, CUTOFF, symbol=price_symbol)
    for book in (a, b):
        reserve_request(book, CUTOFF + timedelta(seconds=1))
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    for arm in ("research", "price"):
        reserve_pair_attempt(budget, arm, CUTOFF)
    return budget


@pytest.mark.parametrize("mutation", ["missing", "price", "time", "duplicate"])
def test_paired_snapshot_rejects_different_reviewed_price_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    import sqlite3

    from test_information_postclose import _study_mandate
    from test_manager_cycle import _packet

    from drift.information import decision
    from drift.information.paired_budget import paired_request_snapshot
    from drift.manager.book import INFORMATION_REVIEW, append_manager_event
    from drift.serialization.canonical import content_hash

    append = append_manager_event

    def omit_reviewed_price(*args: Any, **kwargs: Any) -> Any:
        if kwargs["event_type"] == INFORMATION_REVIEW:
            payload = kwargs["payload"]
            context = payload["context"]
            row = next(
                row
                for row in context["evidence"]
                if row.get("evidence_id") == "information:price-1"
            )
            if mutation == "missing":
                context["evidence"].remove(row)
            elif mutation == "price":
                row["price"] = "101"
            elif mutation == "time":
                row["available_at"] = "2026-01-05T15:01:00+00:00"
            else:
                context["evidence"].append(dict(row))
            payload["context_sha256"] = content_hash(context)
        return append(*args, **kwargs)

    monkeypatch.setattr(decision, "append_manager_event", omit_reviewed_price)

    packet = _packet()
    evidence = tuple(
        item.model_copy(update={"evidence_id": "information:price-1"})
        if item.evidence_id == "ev-close"
        else item
        for item in packet.evidence
    )
    packet = packet.model_copy(update={"evidence": evidence})
    budget = _custom_paired_reviews(tmp_path, packet, _study_mandate(), "ACME", "ACME")
    with pytest.raises(ValueError, match="reviewed price"):
        with paired_request_snapshot(budget, "price", CUTOFF):
            pass
    with sqlite3.connect(budget) as db:
        assert db.execute("SELECT COUNT(*) FROM dispatches").fetchone() == (0,)


def test_paired_snapshot_rejects_different_review_symbols(tmp_path: Path) -> None:
    import sqlite3

    from test_information_postclose import _study_mandate
    from test_manager_cycle import _packet

    from drift.information.paired_budget import paired_request_snapshot

    mandate = _study_mandate().model_copy(update={"allowed_symbols": ("ACME", "BETA")})
    budget = _custom_paired_reviews(tmp_path, _packet(), mandate, "ACME", "BETA")
    with pytest.raises(ValueError, match="review symbols"):
        with paired_request_snapshot(budget, "price", CUTOFF):
            pass
    with sqlite3.connect(budget) as db:
        assert db.execute("SELECT COUNT(*) FROM dispatches").fetchone() == (0,)


def test_research_review_retains_information_named_price_observation(
    tmp_path: Path,
) -> None:
    from test_information_postclose import _study_mandate
    from test_manager_cycle import _packet

    from drift.information.paired_budget import paired_request_snapshot

    packet = _packet()
    evidence = tuple(
        item.model_copy(update={"evidence_id": "information:price-1"})
        if item.evidence_id == "ev-close"
        else item
        for item in packet.evidence
    )
    packet = packet.model_copy(update={"evidence": evidence})
    budget = _custom_paired_reviews(tmp_path, packet, _study_mandate(), "ACME", "ACME")
    with paired_request_snapshot(budget, "research", CUTOFF) as snapshot:
        context = snapshot["context"]
        assert isinstance(context, dict)
        assert any(
            row.get("evidence_id") == "information:price-1"
            for row in context["evidence"]
        )


def test_paired_snapshot_rejects_research_book_with_hidden_prior_fill(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import ACME, OPEN

    from drift.information.paired_budget import (
        create_budget,
        paired_request_snapshot,
        reserve_pair_attempt,
    )
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import (
        MARK,
        Json,
        append_manager_event,
        apply_fill_json,
        replay,
        take_snapshot,
    )

    research, price = _books(tmp_path)
    research.parent.rename(tmp_path / "research")
    price.parent.rename(tmp_path / "price")
    research = tmp_path / "research" / "book.sqlite"
    price = tmp_path / "price" / "book.sqlite"
    ledger = SQLiteLedger(research, create_schema=False)
    events = ledger.verified_events()
    packet, _, _, _, book_id, kernel = replay(events)
    fill: dict[str, Json] = {
        "fill_price": "100",
        "quantity": 10,
        "security_id": str(ACME),
        "side": "buy",
        "transaction_costs": "1",
    }
    apply_fill_json(kernel, fill)
    append_manager_event(
        ledger,
        book_id=book_id,
        event_type=MARK,
        dedup_key="research-hidden-fill",
        timestamp=OPEN + timedelta(seconds=2),
        payload={
            "advances": [],
            "fill": fill,
            "mark": None,
            "snapshot": take_snapshot(kernel, packet),
        },
        expected_previous_hash=events[-1].event_hash,
    )
    with Store(tmp_path / "cache.sqlite") as store:
        prepare_review(store, research, BUY_ID, CUTOFF, "daily", symbol="ACME")
    prepare_price_review(price, BUY_ID, CUTOFF, symbol="ACME")
    for book in (research, price):
        reserve_request(book, CUTOFF + timedelta(seconds=1))
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=research, price_book=price)
    for arm in ("research", "price"):
        reserve_pair_attempt(budget, arm, CUTOFF)
    with pytest.raises(ValueError, match="research.*initial"):
        with paired_request_snapshot(budget, "research", CUTOFF):
            pass

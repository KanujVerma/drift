"""Shared offline attempt reservations for two separate study ledgers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from test_information_request_budget import CUTOFF
from test_information_study_matching import _books
from test_manager_cycle import BUY_ID

from drift.information.decision import prepare_review
from drift.information.price_context import prepare_price_review
from drift.information.study_model import reserve_request
from drift.information.workflow import Store


def _reserved_books(tmp_path):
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


def test_shared_budget_persists_one_attempt_per_arm(tmp_path):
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


def test_shared_budget_concurrent_same_arm_is_consumed_once(tmp_path):
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)

    def attempt(_):
        try:
            return reserve_pair_attempt(budget, "price", CUTOFF)
        except ValueError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sum(isinstance(result, dict) for result in results) == 1


def test_shared_budget_refuses_same_ledger_or_replacement(tmp_path):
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


def test_shared_budget_requires_matching_reserved_cutoff(tmp_path):
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    with pytest.raises(ValueError, match="cutoff"):
        reserve_pair_attempt(budget, "research", CUTOFF + timedelta(seconds=1))
    assert reserve_pair_attempt(budget, "research", CUTOFF)["arm"] == "research"


def test_shared_budget_refuses_insecure_permissions_and_existing_file(tmp_path):
    from drift.information.paired_budget import create_budget, reserve_pair_attempt

    a, b = _reserved_books(tmp_path)
    budget = tmp_path / "budget.sqlite"
    create_budget(budget, research_book=a, price_book=b)
    with pytest.raises(FileExistsError):
        create_budget(budget, research_book=a, price_book=b)
    budget.chmod(0o644)
    with pytest.raises(ValueError, match="budget file"):
        reserve_pair_attempt(budget, "research", CUTOFF)


def test_shared_budget_copy_cannot_be_used_as_a_fresh_authority(tmp_path):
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


def test_shared_budget_refuses_missing_unique_constraint(tmp_path):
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


def test_shared_budget_holds_book_write_lock_until_commit(tmp_path, monkeypatch):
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

    def write_event():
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

    def identity_with_writer(path):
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
def test_shared_attempts_cannot_be_deleted_or_rewritten(tmp_path, sql):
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


def test_shared_attempt_cannot_be_replaced_by_insert(tmp_path):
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


def test_reservation_recovers_from_process_exit_before_and_after_commit(tmp_path):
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


def test_shared_budget_rejects_a_second_authority_for_the_same_pair(tmp_path):
    from drift.information.paired_budget import create_budget

    a, b = _reserved_books(tmp_path)
    create_budget(tmp_path / "budget.sqlite", research_book=a, price_book=b)
    with pytest.raises(ValueError, match="authority location"):
        create_budget(tmp_path / "another.sqlite", research_book=a, price_book=b)

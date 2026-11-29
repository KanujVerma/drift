"""Shared offline attempt reservations for two separate study ledgers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from test_information_request_budget import CUTOFF
from test_information_study_matching import _books
from test_manager_cycle import BUY_ID

from drift.information.decision import prepare_review
from drift.information.study_model import reserve_request
from drift.information.workflow import Store


def _reserved_books(tmp_path):
    a, b = _books(tmp_path)
    for index, path in enumerate((a, b)):
        with Store(tmp_path / f"research-{index}.sqlite") as store:
            prepare_review(store, path, BUY_ID, CUTOFF, "daily", symbol="ACME")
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

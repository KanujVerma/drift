"""Read-only comparisons of synthetic, untrusted study inputs."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from test_information_postclose import _study_mandate
from test_information_request_budget import CUTOFF
from test_manager_cycle import OPEN, _packet

from drift.information.study_execution import configure_exploratory_costs
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.models import CENT_BASIS_ALLOCATION, BenchmarkPoint, EvidenceItem
from drift.manager.service import PortfolioManager


def _books(
    tmp_path: Path,
    *,
    extra: tuple[EvidenceItem, ...] = (),
    bps: int = 10,
    no_prices: bool = False,
    benchmark: tuple[BenchmarkPoint, ...] = (),
    left_cent: bool = False,
    right_cent: bool = False,
) -> tuple[Path, Path]:
    left = tmp_path / "left"
    right = tmp_path / "right"
    left.mkdir()
    right.mkdir()
    a, b = left / "book.sqlite", right / "book.sqlite"
    packet = _packet()
    if no_prices:
        packet = packet.model_copy(
            update={
                "evidence": tuple(
                    item for item in packet.evidence if item.kind != "observation"
                )
            }
        )
    left_packet = packet.model_copy(
        update={
            "limitations": packet.limitations
            + ((CENT_BASIS_ALLOCATION,) if left_cent else ())
        }
    )
    PortfolioManager.open(a, left_packet, _study_mandate())
    PortfolioManager.open(
        b,
        packet.model_copy(
            update={
                "evidence": packet.evidence + extra,
                "benchmark": benchmark,
                "limitations": packet.limitations
                + ((CENT_BASIS_ALLOCATION,) if right_cent else ()),
            }
        ),
        _study_mandate(),
    )
    for path, fee in ((a, 10), (b, bps)):
        configure_exploratory_costs(
            path,
            basis_points=fee,
            feed="iex",
            configured_at=OPEN + timedelta(seconds=1),
        )
    return a, b


def _extra(
    *,
    kind: Literal["fundamental", "observation", "news", "suggestion"] = "observation",
    source: str = "fixture",
    at: datetime = CUTOFF,
) -> EvidenceItem:
    return EvidenceItem(
        evidence_id="additional-input",
        kind=kind,
        symbol="ACME",
        observed_at=at,
        available_at=at,
        limitations=("Synthetic and unverified.",),
        summary="Synthetic input",
        source_label=source,
        price="99" if kind == "observation" else None,
        price_role="trade" if kind == "observation" else None,
    )


def test_identical_visible_inputs_match_without_mutation(tmp_path: Path) -> None:
    from drift.information.study_matching import compare_price_inputs

    left, right = _books(tmp_path)
    heads = [
        SQLiteLedger.open_existing(p).verified_events()[-1].event_hash
        for p in (left, right)
    ]
    result = compare_price_inputs(left, right, CUTOFF)
    assert result["status"] == "matched_provisional"
    count = result["price_count"]
    assert isinstance(count, int) and count > 0
    assert result["heads"] == heads
    limitations = result["limitations"]
    assert isinstance(limitations, list)
    assert any("unauthenticated" in value for value in limitations)
    assert heads == [
        SQLiteLedger.open_existing(p).verified_events()[-1].event_hash
        for p in (left, right)
    ]


@pytest.mark.parametrize(
    "source", ["fixture", "alpaca-trade-invalidation", "alpaca-corporate-action"]
)
def test_visible_price_or_quality_difference_is_reported(
    tmp_path: Path, source: str
) -> None:
    from drift.information.study_matching import compare_price_inputs

    kind: Literal["observation", "news"] = (
        "observation" if source == "fixture" else "news"
    )
    left, right = _books(tmp_path, extra=(_extra(kind=kind, source=source),))
    result = compare_price_inputs(left, right, CUTOFF)
    assert result["status"] == "mismatch"
    assert result["matched"] is False


def test_future_or_unrelated_research_is_not_a_price_difference(tmp_path: Path) -> None:
    from drift.information.study_matching import compare_price_inputs

    left, right = _books(
        tmp_path,
        extra=(
            _extra(at=CUTOFF + timedelta(seconds=1)),
            _extra(kind="news", source="ordinary-news", at=CUTOFF).model_copy(
                update={"evidence_id": "other-news"}
            ),
        ),
    )
    assert compare_price_inputs(left, right, CUTOFF)["status"] == "matched_provisional"


def test_different_cost_scenario_is_mismatch(tmp_path: Path) -> None:
    from drift.information.study_matching import compare_price_inputs

    left, right = _books(tmp_path, bps=25)
    assert compare_price_inputs(left, right, CUTOFF)["status"] == "mismatch"


def test_same_file_and_hardlink_cannot_be_paired(tmp_path: Path) -> None:
    from drift.information.study_matching import compare_price_inputs

    left, _ = _books(tmp_path)
    hardlink = tmp_path / "hardlink.sqlite"
    hardlink.hardlink_to(left)
    for right in (left, hardlink):
        with pytest.raises(ValueError, match="distinct"):
            compare_price_inputs(left, right, CUTOFF)


def test_cutoff_must_be_aware_and_declared(tmp_path: Path) -> None:
    from drift.information.study_matching import compare_price_inputs

    left, right = _books(tmp_path)
    for cutoff in (CUTOFF.replace(tzinfo=None), CUTOFF + timedelta(seconds=1)):
        with pytest.raises(ValueError):
            compare_price_inputs(left, right, cutoff)


def test_missing_visible_prices_are_incomplete(tmp_path: Path) -> None:
    from drift.information.study_matching import compare_price_inputs

    left, right = _books(tmp_path, no_prices=True)
    result = compare_price_inputs(left, right, CUTOFF)
    assert result["status"] == "incomplete"
    assert result["matched"] is False


def test_visible_benchmark_difference_is_a_mismatch(tmp_path: Path) -> None:
    from drift.information.study_matching import compare_price_inputs

    point = BenchmarkPoint(
        available_at=CUTOFF, level="100", limitations=("Synthetic benchmark.",)
    )
    left, right = _books(tmp_path, benchmark=(point,))
    result = compare_price_inputs(left, right, CUTOFF)
    assert result["status"] == "mismatch"
    reasons = result["reasons"]
    assert isinstance(reasons, list)
    assert "visible benchmark inputs differ" in reasons


@pytest.mark.parametrize(
    ("left_cent", "right_cent", "expected"),
    [
        (False, True, "mismatch"),
        (True, False, "mismatch"),
        (True, True, "matched_provisional"),
        (False, False, "matched_provisional"),
    ],
)
def test_effective_partial_sale_basis_rule_must_match(
    tmp_path: Path, left_cent: bool, right_cent: bool, expected: str
) -> None:
    from drift.information.study_matching import compare_price_inputs

    left, right = _books(tmp_path, left_cent=left_cent, right_cent=right_cent)
    result = compare_price_inputs(left, right, CUTOFF)
    assert result["status"] == expected
    if left_cent != right_cent:
        reasons = result["reasons"]
        assert isinstance(reasons, list)
        assert "partial-sale accounting rules differ" in reasons

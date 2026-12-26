from datetime import date, timedelta
from typing import Any

import pytest

from drift.manager.brief import brief, score
from drift.prospective.window import NYSECalendar

CAL = NYSECalendar((2026,), (), ())
DAYS = [
    date(2026, 12, 1) + timedelta(days=i)
    for i in range(16)
    if (date(2026, 12, 1) + timedelta(days=i)).weekday() < 5
]


def review(offset: int) -> dict[str, Any]:
    evidence = []
    for symbol, step in (("SPY", 1), ("A", 2), ("B", -1)):
        for i, day in enumerate(DAYS[offset : offset + 6]):
            stamp = CAL.close(day).isoformat()
            evidence.append(
                dict(
                    symbol=symbol,
                    kind="observation",
                    price_role="close",
                    price=str(100 + step * i),
                    available_at=stamp,
                    observed_at=stamp,
                    source_label="test",
                    evidence_id=f"{symbol}-{day}",
                )
            )
    return dict(
        as_of=CAL.close(DAYS[offset + 5]).isoformat()
        if offset
        else CAL.open(DAYS[6]).isoformat(),
        market=dict(gaps=[], corporate_actions_status="complete"),
        mandate=dict(
            allowed_symbols=["A", "B", "SPY"],
            max_evidence_age_hours=336,
            min_cash_after="0",
            fill_fee="1",
        ),
        book=dict(
            session=DAYS[offset + 5].isoformat(),
            cash="150",
            holdings=[dict(symbol="B", quantity=1)],
        ),
        evidence=evidence,
        decisions=[],
    )


def test_paired_outcome_and_suggestions() -> None:
    original = review(0)
    plan = brief(original, ("Z",))
    assert plan["research_priority"] == "A" and plan["challenge_first"] == "B"
    assert plan["suggestions"]["Z"].startswith("outside")
    result = score(original, review(6), CAL)
    assert result["vs_cash"] == "9" and result["vs_spy"] == "5.00"
    assert result["sessions"][0] == DAYS[6].isoformat()


def test_missing_and_future_data() -> None:
    original = review(0)
    original["evidence"][6]["available_at"] = CAL.close(DAYS[9]).isoformat()
    assert brief(original)["research_priority"] is None
    later = review(6)
    later["evidence"].pop(7)
    with pytest.raises(ValueError, match="incomplete"):
        score(review(0), later, CAL)
    later = review(6)
    later["evidence"].pop(1)
    with pytest.raises(ValueError, match="five later"):
        score(review(0), later, CAL)


def test_narrative_requires_review_and_price_check_is_strict() -> None:
    original = review(0)
    original["decisions"] = [
        dict(
            symbol="B",
            status="accepted",
            thesis="growth",
            sealed_at=CAL.close(DAYS[1]).isoformat(),
            exit_conditions=[
                dict(kind="narrative", text="verify guidance"),
                dict(kind="price_below", threshold="95"),
                dict(kind="price_below", threshold="96"),
            ],
        )
    ]
    candidate, held = brief(original)["questions"]
    assert candidate["cash_after_one_share"] == "39"
    assert [row["triggered_at_close"] for row in held["checks"]] == [None, False, True]
    assert held["one_share_reduction_pct"] == "100.00"

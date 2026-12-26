from drift.manager.alternatives import compare


def test_frozen_alternatives_exclude_future_and_conflicting_prices() -> None:
    now = "2026-12-24T15:00:00Z"
    later = "2026-12-24T15:01:00Z"
    price = dict(
        symbol="X",
        observed_at=now,
        available_at=now,
        evidence_id="x",
        kind="observation",
        price_role="close",
        price="10",
    )
    rows = [
        price,
        dict(price, available_at=later, price="2"),
        dict(price, observed_at=later, available_at=later, kind="news"),
    ]
    context = dict(
        as_of=now,
        mandate=dict(
            allowed_symbols=["X", "Y"],
            min_cash_after="5",
            fill_fee="1",
            max_evidence_age_hours=336,
        ),
        book=dict(cash="16", holdings=[dict(symbol="Y", quantity=1)]),
        market=dict(gaps=[]),
        decisions=[],
        evidence=rows,
    )
    x, y = compare(context)["comparisons"]
    assert x["cash_after_one_share"] == "5"
    assert not x["new_evidence"]
    assert y["shares"] == 1 and y["cash_after_one_share"] is None
    rows.append(dict(price, price="11", evidence_id="conflict"))
    assert compare(context)["comparisons"][0]["cash_after_one_share"] is None

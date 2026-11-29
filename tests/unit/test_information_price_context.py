"""The price-only view must not pass through arbitrary source text."""

import json
from datetime import timedelta
from pathlib import Path

from test_information_request_budget import CUTOFF
from test_information_study_matching import _books, _extra


def test_price_view_does_not_expose_research_or_observation_free_text(
    tmp_path: Path,
) -> None:
    from drift.information.price_context import price_context

    secret = "SECRET_NEWS_and_fundamental"
    extra = (
        _extra(kind="news").model_copy(update={"summary": secret}),
        _extra().model_copy(
            update={
                "evidence_id": secret,
                "summary": secret,
                "source_label": secret,
                "limitations": (secret,),
            }
        ),
        _extra().model_copy(
            update={
                "evidence_id": "future",
                "observed_at": CUTOFF + timedelta(seconds=1),
                "available_at": CUTOFF + timedelta(seconds=1),
            }
        ),
    )
    _, book = _books(tmp_path, extra=extra)
    view = price_context(book, CUTOFF)
    assert secret not in json.dumps(view)
    assert "future" not in json.dumps(view)
    prices = view["prices"]
    assert isinstance(prices, list)
    assert any(p["price"] == "99" for p in prices)
    assert all(
        set(p) == {"id", "symbol", "price", "role", "observed_at", "available_at"}
        for p in prices
    )


def test_price_view_is_read_only_and_requires_a_declared_aware_cutoff(
    tmp_path: Path,
) -> None:
    import pytest

    from drift.information.price_context import price_context
    from drift.ledger.sqlite import SQLiteLedger

    _, book = _books(tmp_path)
    before = SQLiteLedger.open_existing(book).verified_events()[-1].event_hash
    for cutoff in (CUTOFF.replace(tzinfo=None), CUTOFF + timedelta(seconds=1)):
        with pytest.raises(ValueError):
            price_context(book, cutoff)
    price_context(book, CUTOFF)
    assert SQLiteLedger.open_existing(book).verified_events()[-1].event_hash == before


def test_price_view_rejects_ambiguous_identical_price_rows(tmp_path: Path) -> None:
    import pytest

    from drift.information.price_context import price_context

    first = _extra().model_copy(update={"evidence_id": "first"})
    second = first.model_copy(update={"evidence_id": "second"})
    _, book = _books(tmp_path, extra=(first, second))
    with pytest.raises(ValueError, match="duplicate"):
        price_context(book, CUTOFF)


def test_price_view_refuses_opening_event_after_cutoff(tmp_path: Path) -> None:
    import pytest

    from drift.information.price_context import price_context
    from drift.ledger.sqlite import SQLiteLedger
    from drift.manager.book import append_manager_event, thaw

    original, _ = _books(tmp_path)
    opening = SQLiteLedger.open_existing(original).verified_events()[0]
    assert opening.deduplication_key is not None
    path = tmp_path / "future-opening.sqlite"
    ledger = SQLiteLedger(path)
    append_manager_event(
        ledger,
        book_id=opening.entity_id,
        event_type=opening.event_type,
        dedup_key=opening.deduplication_key,
        timestamp=CUTOFF + timedelta(seconds=1),
        payload=thaw(opening.payload),
    )
    with pytest.raises(ValueError, match="opening"):
        price_context(path, CUTOFF)


def test_equivalent_timestamp_offsets_are_duplicate_prices(tmp_path: Path) -> None:
    from datetime import timezone

    import pytest

    from drift.information.price_context import price_context

    first = _extra().model_copy(update={"evidence_id": "first"})
    offset = timezone(timedelta(hours=-5))
    second = first.model_copy(
        update={
            "evidence_id": "second",
            "observed_at": first.observed_at.astimezone(offset),
            "available_at": first.available_at.astimezone(offset),
        }
    )
    _, book = _books(tmp_path, extra=(first, second))
    with pytest.raises(ValueError, match="duplicate"):
        price_context(book, CUTOFF)


def test_price_view_includes_own_book_and_structured_decisions_without_narrative(
    tmp_path: Path,
) -> None:
    from test_manager_cycle import _proposal

    from drift.information.price_context import price_context
    from drift.manager.service import PortfolioManager

    _, book = _books(tmp_path)
    secret = "SECRET_research_story"
    manager = PortfolioManager.recover(book)
    result = manager.propose(_proposal(thesis=secret, uncertainty=secret))
    assert isinstance(result, dict)
    assert result["status"] == "rejected"
    view = price_context(book, CUTOFF)
    assert secret not in json.dumps(view)
    book_state = view["book"]
    assert isinstance(book_state, dict)
    assert book_state["cash"] == "10000"
    assert book_state["holdings"] == []
    assert view["decisions"] == [
        {
            "action": "buy",
            "symbol": "ACME",
            "as_of": _proposal().as_of.isoformat(),
            "status": "rejected",
        }
    ]

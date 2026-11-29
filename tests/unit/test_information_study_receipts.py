"""Synthetic trade response bytes must agree with the recorded study quote."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pytest
from test_information_request_budget import CUTOFF, _prepared
from test_manager_cycle import BUY_ID, _packet, _proposal

from drift.information.study_model import (
    reserve_request,
    submit_reserved_scripted_proposal,
)
from drift.ledger.sqlite import SQLiteLedger
from drift.manager.models import EvidenceItem
from drift.prospective.trade_identity import canonical_trade_id

OBSERVED = datetime(2026, 1, 6, 15, tzinfo=UTC)
RECEIVED = OBSERVED + timedelta(seconds=1)
STAMP = "2026-01-06T15:00:00Z"


def _case(
    tmp_path: Path,
    *,
    stamp: str = STAMP,
    received: datetime = RECEIVED,
    notices: tuple[EvidenceItem, ...] = (),
    source_symbol: str = "ACME",
    source_label: str = "alpaca-trades-v2-iex",
    source_id_override: str | None = None,
) -> tuple[Path, str, dict[str, Any]]:
    source_id = source_id_override or canonical_trade_id(
        "iex", source_symbol, stamp, "V", 42
    )
    trade = EvidenceItem(
        evidence_id=source_id,
        kind="observation",
        symbol="ACME",
        observed_at=OBSERVED,
        available_at=received,
        limitations=("Synthetic input; no authenticated source.",),
        summary="Synthetic trade",
        source_label=source_label,
        price="99.9",
        price_role="trade",
    )
    packet = _packet()
    packet = packet.model_copy(
        update={"evidence": packet.evidence + (trade,) + notices}
    )
    path, _ = _prepared(tmp_path, packet=packet)
    reserve_request(path, CUTOFF + timedelta(seconds=1))
    submit_reserved_scripted_proposal(
        path, _proposal(as_of=CUTOFF), recorded_at=CUTOFF + timedelta(seconds=2)
    )
    payload = {
        "trades": {
            "ACME": [{"t": stamp, "p": 99.9, "s": 10, "i": 42, "x": "V", "c": ["@"]}]
        },
        "next_page_token": None,
    }
    return path, source_id, payload


def _bytes(payload: object) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode()


def test_source_attributed_quote_matches_supplied_response_bytes(
    tmp_path: Path,
) -> None:
    import hashlib

    from drift.information.study_receipts import quote_from_trade_receipt

    path, source_id, payload = _case(tmp_path)
    raw = _bytes(payload)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    quote = quote_from_trade_receipt(
        path,
        BUY_ID,
        source_id,
        RECEIVED,
        10,
        body=raw,
        received_at=RECEIVED,
        feed="iex",
    )
    assert quote["quoted_price"] == "99.9"
    total_fee = quote["total_fee"]
    assert isinstance(total_fee, str)
    assert Decimal(total_fee) == Decimal("1.999")
    assert quote["body_sha256"] == hashlib.sha256(raw).hexdigest()
    limitations = quote["limitations"]
    assert isinstance(limitations, list)
    assert any("not authenticated" in item for item in limitations)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize(
    "change",
    [
        "price",
        "precision",
        "identity",
        "symbol",
        "canceled",
        "duplicate",
        "receipt_time",
        "feed",
    ],
)
def test_mismatched_receipt_cannot_support_quote(tmp_path: Path, change: str) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    path, source_id, payload = _case(tmp_path)
    row = payload["trades"]["ACME"][0]
    received = RECEIVED
    feed: Literal["iex", "sip"] = "iex"
    if change == "price":
        row["p"] = 100.0
    if change == "precision":
        row["p"] = 99.901
    if change == "identity":
        row["i"] = 43
    if change == "symbol":
        payload["trades"] = {"BETA": [row]}
    if change == "canceled":
        row["u"] = "canceled"
    if change == "duplicate":
        payload["trades"]["ACME"].append(dict(row))
    if change == "receipt_time":
        received += timedelta(seconds=1)
    if change == "feed":
        feed = "sip"
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            RECEIVED + timedelta(seconds=2),
            10,
            body=_bytes(payload),
            received_at=received,
            feed=feed,
        )
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize("status", ["canceled", "incorrect"])
def test_quote_refuses_recorded_trade_invalidation_at_its_availability(
    tmp_path: Path, status: str
) -> None:
    from drift.information.study_costs import quote_recorded_trade
    from drift.information.study_receipts import quote_from_trade_receipt

    source_id = canonical_trade_id("iex", "ACME", STAMP, "V", 42)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{source_id}:{status}",
        kind="news",
        symbol="ACME",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic invalidation",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic notice, origin unauthenticated.",),
    )
    path, _, payload = _case(tmp_path, notices=(notice,))
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    assert (
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            RECEIVED,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )["quoted_price"]
        == "99.9"
    )
    with pytest.raises(ValueError, match="invalidat"):
        quote_recorded_trade(path, BUY_ID, source_id, notice_at, 10)
    with pytest.raises(ValueError, match="invalidat"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            notice_at,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize(
    "stamp",
    ["2026-01-06T15:00:00.000000999Z", "2026-01-06T20:30:00.000000999+05:30"],
)
def test_trade_nanoseconds_after_receipt_are_not_truncated_into_availability(
    tmp_path: Path, stamp: str
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    path, source_id, payload = _case(tmp_path, stamp=stamp, received=OBSERVED)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="time|receipt"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            OBSERVED,
            10,
            body=_bytes(payload),
            received_at=OBSERVED,
            feed="iex",
        )
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize(
    "stamp",
    ["2026-01-06T15:00:00.000000999Z", "2026-01-06T20:30:00.000000999+05:30"],
)
def test_trade_nanoseconds_before_next_microsecond_receipt_are_accepted(
    tmp_path: Path, stamp: str
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    received = OBSERVED + timedelta(microseconds=1)
    path, source_id, payload = _case(tmp_path, stamp=stamp, received=received)
    quote = quote_from_trade_receipt(
        path,
        BUY_ID,
        source_id,
        received,
        10,
        body=_bytes(payload),
        received_at=received,
        feed="iex",
    )
    assert quote["quoted_price"] == "99.9"
    limitations = quote["limitations"]
    assert isinstance(limitations, list)
    assert any("nanosecond" in item for item in limitations)


@pytest.mark.parametrize(
    "notice_id", ["malformed-notice", "alpaca:trade-invalid:not-a-trade:corrected"]
)
def test_unreconciled_visible_notice_for_symbol_blocks_quote(
    tmp_path: Path, notice_id: str
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=notice_id,
        kind="news",
        symbol="ACME",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic ambiguous notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, not authenticated.",),
    )
    path, source_id, payload = _case(tmp_path, notices=(notice,))
    with pytest.raises(ValueError, match="invalidat"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            notice_at,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )


def test_matching_invalidation_is_not_ignored_when_notice_symbol_disagrees(
    tmp_path: Path,
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    source_id = canonical_trade_id("iex", "ACME", STAMP, "V", 42)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{source_id}:canceled",
        kind="news",
        symbol="BETA",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic mismatched-symbol notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, not authenticated.",),
    )
    path, _, payload = _case(tmp_path, notices=(notice,))
    with pytest.raises(ValueError, match="invalidat"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            notice_at,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )


def test_trade_at_exact_microsecond_receipt_is_not_rejected_as_future(
    tmp_path: Path,
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    path, source_id, payload = _case(tmp_path, received=OBSERVED)
    quote = quote_from_trade_receipt(
        path,
        BUY_ID,
        source_id,
        OBSERVED,
        10,
        body=_bytes(payload),
        received_at=OBSERVED,
        feed="iex",
    )
    assert quote["quoted_price"] == "99.9"


def test_unrelated_valid_invalidation_does_not_block_trade_quote(
    tmp_path: Path,
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    other_id = canonical_trade_id("iex", "ACME", STAMP, "V", 43)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{other_id}:incorrect",
        kind="news",
        symbol="ACME",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic other trade notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, not authenticated.",),
    )
    path, source_id, payload = _case(tmp_path, notices=(notice,))
    quote = quote_from_trade_receipt(
        path,
        BUY_ID,
        source_id,
        notice_at,
        10,
        body=_bytes(payload),
        received_at=RECEIVED,
        feed="iex",
    )
    assert quote["quoted_price"] == "99.9"


def test_recorded_quote_rejects_trade_identifier_for_another_symbol(
    tmp_path: Path,
) -> None:
    from drift.information.study_costs import quote_recorded_trade

    path, source_id, _ = _case(tmp_path, source_symbol="BETA")
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="identity.*symbol"):
        quote_recorded_trade(path, BUY_ID, source_id, RECEIVED, 10)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


def test_quote_refuses_invalidation_with_conflicting_symbol_metadata(
    tmp_path: Path,
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    other_id = canonical_trade_id("iex", "BETA", STAMP, "V", 43)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{other_id}:incorrect",
        kind="news",
        symbol="ACME",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic conflicting notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, not authenticated.",),
    )
    path, source_id, payload = _case(tmp_path, notices=(notice,))
    with pytest.raises(ValueError, match="invalidat.*symbol"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            notice_at,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )


def test_recorded_quote_rejects_nanosecond_trade_after_receipt_without_body(
    tmp_path: Path,
) -> None:
    from drift.information.study_costs import quote_recorded_trade

    stamp = "2026-01-06T15:00:00.000000999Z"
    path, source_id, _ = _case(tmp_path, stamp=stamp, received=OBSERVED)
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="trade.*time"):
        quote_recorded_trade(path, BUY_ID, source_id, OBSERVED, 10)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize("conflict", ["timestamp", "feed", "malformed"])
def test_recorded_quote_refuses_inconsistent_alpaca_identity(
    tmp_path: Path, conflict: str
) -> None:
    from drift.information.study_costs import quote_recorded_trade

    options: dict[str, dict[str, Any]] = {
        "timestamp": {"stamp": "2026-01-06T15:00:00.000001Z"},
        "feed": {"source_label": "alpaca-trades-v2-sip"},
        "malformed": {"source_id_override": "not-a-trade-id"},
    }
    path, source_id, _ = _case(tmp_path, **options[conflict])
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="trade identity|recorded trade identity"):
        quote_recorded_trade(path, BUY_ID, source_id, RECEIVED, 10)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize("notice_trade_id", [42, 43])
def test_unsupported_notice_with_relevant_canonical_symbol_blocks_both_quotes(
    tmp_path: Path, notice_trade_id: int
) -> None:
    from drift.information.study_costs import quote_recorded_trade
    from drift.information.study_receipts import quote_from_trade_receipt

    target_id = canonical_trade_id("iex", "ACME", STAMP, "V", 42)
    notice_id = canonical_trade_id("iex", "ACME", STAMP, "V", notice_trade_id)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{notice_id}:corrected",
        kind="news",
        symbol="BETA",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic unsupported notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, origin unauthenticated.",),
    )
    path, source_id, payload = _case(tmp_path, notices=(notice,))
    assert source_id == target_id
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    assert (
        quote_recorded_trade(path, BUY_ID, source_id, RECEIVED, 10)["quoted_price"]
        == "99.9"
    )
    with pytest.raises(ValueError, match="invalidat"):
        quote_recorded_trade(path, BUY_ID, source_id, notice_at, 10)
    with pytest.raises(ValueError, match="invalidat"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            notice_at,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )
    assert ledger.verified_events()[-1].event_hash == before


def test_unsupported_notice_for_unrelated_symbol_does_not_block_quote(
    tmp_path: Path,
) -> None:
    from drift.information.study_receipts import quote_from_trade_receipt

    other_id = canonical_trade_id("iex", "BETA", STAMP, "V", 43)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{other_id}:corrected",
        kind="news",
        symbol="BETA",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic unrelated notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, origin unauthenticated.",),
    )
    path, source_id, payload = _case(tmp_path, notices=(notice,))
    quote = quote_from_trade_receipt(
        path,
        BUY_ID,
        source_id,
        notice_at,
        10,
        body=_bytes(payload),
        received_at=RECEIVED,
        feed="iex",
    )
    assert quote["quoted_price"] == "99.9"


def test_unparseable_visible_notice_cannot_be_assumed_unrelated(tmp_path: Path) -> None:
    from drift.information.study_costs import quote_recorded_trade

    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id="unparseable-provider-notice",
        kind="news",
        symbol="BETA",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic ambiguous notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, origin unauthenticated.",),
    )
    path, source_id, _ = _case(tmp_path, notices=(notice,))
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="invalidat"):
        quote_recorded_trade(path, BUY_ID, source_id, notice_at, 10)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before


@pytest.mark.parametrize("embedded_symbol", ["", "aapl", "A-B", "123"])
@pytest.mark.parametrize("status", ["canceled", "incorrect", "corrected"])
def test_notice_without_valid_embedded_ticker_blocks_both_quotes(
    tmp_path: Path, embedded_symbol: str, status: str
) -> None:
    from drift.information.study_costs import quote_recorded_trade
    from drift.information.study_receipts import quote_from_trade_receipt

    bad_id = canonical_trade_id("iex", embedded_symbol, STAMP, "V", 42)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{bad_id}:{status}",
        kind="news",
        symbol="BETA",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic invalid identity",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, origin unauthenticated.",),
    )
    path, source_id, payload = _case(tmp_path, notices=(notice,))
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    assert (
        quote_recorded_trade(path, BUY_ID, source_id, RECEIVED, 10)["quoted_price"]
        == "99.9"
    )
    with pytest.raises(ValueError, match="invalidat"):
        quote_recorded_trade(path, BUY_ID, source_id, notice_at, 10)
    with pytest.raises(ValueError, match="invalidat"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            notice_at,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )
    assert ledger.verified_events()[-1].event_hash == before


@pytest.mark.parametrize("embedded_feed", ["", "unknown"])
def test_notice_with_unknown_feed_cannot_be_assumed_unrelated(
    tmp_path: Path, embedded_feed: str
) -> None:
    from drift.information.study_costs import quote_recorded_trade
    from drift.information.study_receipts import quote_from_trade_receipt

    bad_id = canonical_trade_id(embedded_feed, "ACME", STAMP, "V", 42)
    notice_at = RECEIVED + timedelta(seconds=1)
    notice = EvidenceItem(
        evidence_id=f"alpaca:trade-invalid:{bad_id}:canceled",
        kind="news",
        symbol="ACME",
        observed_at=notice_at,
        available_at=notice_at,
        summary="Synthetic unknown feed notice",
        source_label="alpaca-trade-invalidation",
        limitations=("Synthetic, origin unauthenticated.",),
    )
    path, source_id, payload = _case(tmp_path, notices=(notice,))
    ledger = SQLiteLedger.open_existing(path)
    before = ledger.verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="invalidat"):
        quote_recorded_trade(path, BUY_ID, source_id, notice_at, 10)
    with pytest.raises(ValueError, match="invalidat"):
        quote_from_trade_receipt(
            path,
            BUY_ID,
            source_id,
            notice_at,
            10,
            body=_bytes(payload),
            received_at=RECEIVED,
            feed="iex",
        )
    assert ledger.verified_events()[-1].event_hash == before


def test_recorded_quote_refuses_unsupported_canonical_feed(tmp_path: Path) -> None:
    from drift.information.study_costs import quote_recorded_trade

    identity = canonical_trade_id("unknown", "ACME", STAMP, "V", 42)
    path, source_id, _ = _case(
        tmp_path, source_id_override=identity, source_label="alpaca-trades-v2-unknown"
    )
    before = SQLiteLedger.open_existing(path).verified_events()[-1].event_hash
    with pytest.raises(ValueError, match="trade identity.*feed"):
        quote_recorded_trade(path, BUY_ID, source_id, RECEIVED, 10)
    assert SQLiteLedger.open_existing(path).verified_events()[-1].event_hash == before

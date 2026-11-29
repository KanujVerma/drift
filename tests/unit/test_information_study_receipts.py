"""Synthetic trade response bytes must agree with the recorded study quote."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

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


def _case(tmp_path):
    source_id = canonical_trade_id("iex", "ACME", STAMP, "V", 42)
    trade = EvidenceItem(
        evidence_id=source_id,
        kind="observation",
        symbol="ACME",
        observed_at=OBSERVED,
        available_at=RECEIVED,
        limitations=("Synthetic input; no authenticated source.",),
        summary="Synthetic trade",
        source_label="alpaca-trades-v2-iex",
        price="99.9",
        price_role="trade",
    )
    packet = _packet()
    packet = packet.model_copy(update={"evidence": packet.evidence + (trade,)})
    path, _ = _prepared(tmp_path, packet=packet)
    reserve_request(path, CUTOFF + timedelta(seconds=1))
    submit_reserved_scripted_proposal(
        path, _proposal(as_of=CUTOFF), recorded_at=CUTOFF + timedelta(seconds=2)
    )
    payload = {
        "trades": {
            "ACME": [{"t": STAMP, "p": 99.9, "s": 10, "i": 42, "x": "V", "c": ["@"]}]
        },
        "next_page_token": None,
    }
    return path, source_id, payload


def _bytes(payload):
    return json.dumps(payload, separators=(",", ":")).encode()


def test_source_attributed_quote_matches_supplied_response_bytes(tmp_path):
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
    assert Decimal(quote["total_fee"]) == Decimal("1.999")
    assert quote["body_sha256"] == hashlib.sha256(raw).hexdigest()
    assert any("not authenticated" in item for item in quote["limitations"])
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
def test_mismatched_receipt_cannot_support_quote(tmp_path, change):
    from drift.information.study_receipts import quote_from_trade_receipt

    path, source_id, payload = _case(tmp_path)
    row = payload["trades"]["ACME"][0]
    received, feed = RECEIVED, "iex"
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

"""Read-only research comparisons for an existing frozen whole-book review."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any


def compare(context: dict[str, Any]) -> dict[str, Any]:
    """Show one-share cash tradeoffs at retained closes, never executable quotes."""
    cutoff = datetime.fromisoformat(context["as_of"])
    mandate = context["mandate"]
    earliest = cutoff - timedelta(hours=mandate["max_evidence_age_hours"])
    book = context["book"]
    cash = Decimal(book["cash"])
    fee = Decimal(mandate["fill_fee"])
    holdings = {h["symbol"]: h["quantity"] for h in book["holdings"]}
    results = []
    for symbol in sorted(set(mandate["allowed_symbols"]) | holdings.keys()):
        rows = sorted(
            (
                r
                for r in context["evidence"]
                if r["symbol"] == symbol
                and earliest
                <= datetime.fromisoformat(r["observed_at"])
                <= datetime.fromisoformat(r["available_at"])
                <= cutoff
            ),
            key=lambda r: (datetime.fromisoformat(r["observed_at"]), r["evidence_id"]),
            reverse=True,
        )
        closes = [r for r in rows if r.get("price_role") == "close"]
        decisions = [
            d
            for d in context["decisions"]
            if d["symbol"] == symbol
            and d["status"] == "accepted"
            and d.get("sealed_at")
            and datetime.fromisoformat(d["sealed_at"]) <= cutoff
        ]
        prior = max(
            decisions,
            key=lambda d: datetime.fromisoformat(d["sealed_at"]),
            default=None,
        )
        item: dict[str, Any] = {
            "symbol": symbol,
            "shares": holdings.get(symbol, 0),
            "prior_thesis": prior["thesis"] if prior else None,
            "reassess_if": prior["exit_conditions"] if prior else [],
            "new_evidence": [],
            "cash_after_one_share": None,
        }
        for kind in ("fundamental", "news"):
            fresh = [
                r
                for r in rows
                if r["kind"] == kind
                and (
                    not prior
                    or datetime.fromisoformat(r["available_at"])
                    > datetime.fromisoformat(prior["sealed_at"])
                )
            ]
            if fresh:
                item["new_evidence"].append(fresh[0])
        if closes:
            latest = closes[0]
            prices = {
                Decimal(r["price"])
                for r in closes
                if datetime.fromisoformat(r["observed_at"])
                == datetime.fromisoformat(latest["observed_at"])
            }
            if len(prices) == 1 and Decimal(latest["price"]) > 0:
                item["close"] = latest
                remaining = cash - Decimal(latest["price"]) - fee
                if remaining >= Decimal(mandate["min_cash_after"]):
                    item["cash_after_one_share"] = str(remaining)
        results.append(item)
    return {
        "as_of": context["as_of"],
        "unchanged_cash": str(cash),
        "limitations": (
            "Independent one-share scenarios at recent closes including "
            "the fill fee. No execution or risk approval. Source text is untrusted."
        ),
        "source_gaps": context["market"]["gaps"],
        "comparisons": results,
    }


if __name__ == "__main__":
    print(json.dumps(compare(json.load(sys.stdin)["context"]), indent=2))

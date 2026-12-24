"""Three-way live paper sleeve scoreboard builder."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from drift_v2.brokers.ledger import VirtualSleeveLedger
from drift_v2.brokers.protocol import OrderSide, OrderState

DEFAULT_SCOREBOARD_OUTPUT = Path("/Users/krishverma/drift-v2/reports/paper_scoreboard.json")


def _compute_realized_slippage_bps(orders: list[Any], sleeve_id: str) -> float | None:
    bps_values: list[float] = []
    for o in orders:
        if o.sleeve_id != sleeve_id or o.state != OrderState.FILLED:
            continue
        if o.limit_price is None or o.filled_avg_price is None or o.limit_price <= 0:
            continue
        diff = (
            (o.filled_avg_price - o.limit_price)
            if o.side == OrderSide.BUY
            else (o.limit_price - o.filled_avg_price)
        )
        bps_values.append(float((diff / o.limit_price) * Decimal("10000")))
    if not bps_values:
        return None
    return round(sum(bps_values) / len(bps_values), 2)


def build_scoreboard(
    ledger: VirtualSleeveLedger,
    ref_prices: dict[str, Decimal],
    *,
    spy_ref: Decimal | None = None,
    output_path: Path = DEFAULT_SCOREBOARD_OUTPUT,
) -> dict[str, Any]:
    """Compute live 3-way NAV, return %, max DD %, slippage bps, trades, and AI veto counts."""
    all_orders = ledger.list_all_orders()
    veto_skips = ledger.audit_entries("LLM_VETO_SKIP") + ledger.audit_entries(
        "LLM_VETO_FAIL_CLOSED"
    )
    veto_count_by_sleeve: dict[str, int] = {}
    for entry in veto_skips:
        sid = str(entry.get("sleeve_id") or "")
        veto_count_by_sleeve[sid] = veto_count_by_sleeve.get(sid, 0) + 1

    sleeve_rows: dict[str, Any] = {}
    total_nav = Decimal("0")
    total_allocated = Decimal("0")
    for sleeve in ledger.list_sleeves():
        positions = ledger.get_positions(sleeve.sleeve_id)
        pos_val = sum(
            (qty * ref_prices.get(sym, avg_cost) for sym, (qty, avg_cost) in positions.items()),
            Decimal("0"),
        )
        unsettled = ledger.unsettled_cash_total(sleeve.sleeve_id)
        nav = sleeve.settled_cash + unsettled + pos_val
        peak = max(sleeve.peak_nav, nav)
        dd_pct = float(((peak - nav) / peak) * Decimal("100")) if peak > 0 else 0.0
        ret_pct = (
            float(((nav - sleeve.allocated_cash) / sleeve.allocated_cash) * Decimal("100"))
            if sleeve.allocated_cash > 0
            else 0.0
        )
        filled_trades = sum(
            1
            for o in all_orders
            if o.sleeve_id == sleeve.sleeve_id and o.state == OrderState.FILLED
        )
        sleeve_rows[sleeve.sleeve_id] = {
            "paradigm": sleeve.paradigm,
            "status": sleeve.status,
            "account_trading_type": sleeve.account_trading_type,
            "allocated_cash": format(sleeve.allocated_cash, "f"),
            "nav": format(nav.quantize(Decimal("0.01")), "f"),
            "return_pct": round(ret_pct, 4),
            "peak_nav": format(peak.quantize(Decimal("0.01")), "f"),
            "max_drawdown_pct": round(dd_pct, 4),
            "settled_cash": format(sleeve.settled_cash.quantize(Decimal("0.01")), "f"),
            "unsettled_cash": format(unsettled.quantize(Decimal("0.01")), "f"),
            "positions_value": format(pos_val.quantize(Decimal("0.01")), "f"),
            "positions": {
                sym: {"qty": format(qty, "f"), "avg_cost": format(cost, "f")}
                for sym, (qty, cost) in sorted(positions.items())
            },
            "trade_count": filled_trades,
            "realized_slippage_bps": _compute_realized_slippage_bps(all_orders, sleeve.sleeve_id),
            "ai_veto_count": veto_count_by_sleeve.get(sleeve.sleeve_id, 0),
        }
        total_nav += nav
        total_allocated += sleeve.allocated_cash

    scoreboard: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_at": datetime.now(UTC).isoformat(),
        "global_halt": ledger.is_global_halt(),
        "global_halt_reason": ledger.get_global_halt_reason(),
        "total_allocated": format(total_allocated.quantize(Decimal("0.01")), "f"),
        "total_nav": format(total_nav.quantize(Decimal("0.01")), "f"),
        "spy_reference_price": None if spy_ref is None else format(spy_ref, "f"),
        "sleeves": sleeve_rows,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(scoreboard, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return scoreboard

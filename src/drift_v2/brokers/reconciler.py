"""Live Alpaca Paper reconciliation with idempotent DIV/SPLIT handling and 2-strike halt."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from drift_v2.brokers.alpaca_paper import AlpacaPaperAdapter
from drift_v2.brokers.ledger import LedgerRejectionError, VirtualSleeveLedger

_ET_TZ = ZoneInfo("America/New_York")

RECONCILE_STRIKES_KEY = "RECONCILE_DRIFT_STRIKES"
UNALLOCATED_BUFFER_KEY = "UNALLOCATED_CASH_BUFFER"


@dataclass
class ReconcileReport:
    checked_at: datetime
    broker_equity: Decimal
    ledger_total_nav: Decimal
    unallocated_buffer: Decimal
    equity_diff: Decimal
    position_mismatches: dict[str, dict[str, str]] = field(default_factory=dict)
    orders_updated: int = 0
    dividends_credited: int = 0
    splits_applied: int = 0
    drift_strikes: int = 0
    global_halt_triggered: bool = False
    issues: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at.isoformat(),
            "broker_equity": format(self.broker_equity, "f"),
            "ledger_total_nav": format(self.ledger_total_nav, "f"),
            "unallocated_buffer": format(self.unallocated_buffer, "f"),
            "equity_diff": format(self.equity_diff, "f"),
            "position_mismatches": self.position_mismatches,
            "orders_updated": self.orders_updated,
            "dividends_credited": self.dividends_credited,
            "splits_applied": self.splits_applied,
            "drift_strikes": self.drift_strikes,
            "global_halt_triggered": self.global_halt_triggered,
            "issues": self.issues,
        }


async def reconcile_paper_account(
    adapter: AlpacaPaperAdapter,
    ledger: VirtualSleeveLedger,
    *,
    drift_tolerance: Decimal = Decimal("1.00"),
    unallocated_cash_buffer: Decimal | None = None,
    apply_activities: bool = True,
    halt_on_two_strikes: bool = True,
    as_of: datetime | None = None,
) -> ReconcileReport:
    """Reconcile live Alpaca Paper state against VirtualSleeveLedger.

    Credits DIV proportionally and applies SPLIT ratios idempotently via events_seen.
    Persists consecutive mismatch strikes in risk_state; latches GLOBAL_HALT on 2nd strike.
    """
    now = as_of or datetime.now(UTC)
    account = await adapter.get_account()
    broker_positions = await adapter.get_positions()
    recent_orders = await adapter.get_recent_orders(status="all", limit=500)

    orders_updated = 0
    recent_by_cid = {o.client_order_id: o for o in recent_orders if o.client_order_id}
    for local_ord in ledger.list_open_orders():
        remote = recent_by_cid.get(local_ord.client_order_id)
        if remote is None:
            continue
        if (
            remote.state != local_ord.state
            or remote.filled_qty != local_ord.filled_qty
            or remote.broker_order_id != local_ord.broker_order_id
        ):
            try:
                ledger.record_order_update(remote, trade_date=now.date())
                orders_updated += 1
            except LedgerRejectionError:
                continue

    dividends_credited = 0
    splits_applied = 0
    if apply_activities:
        activities = await adapter.get_account_activities(("DIV", "SPLIT"))
        pos_by_sym = ledger.all_positions_by_symbol()
        for act in activities:
            act_id = str(act.get("id", ""))
            act_type = str(act.get("activity_type", "")).upper()
            sym = str(act.get("symbol", "")).upper()
            if not act_id or not sym:
                continue
            owners = pos_by_sym.get(sym, {})
            if not owners:
                continue
            if act_type == "DIV":
                raw_amt = act.get("net_amount") or act.get("amount")
                if raw_amt is None:
                    continue
                total_amt = Decimal(str(raw_amt))
                total_qty = sum((q for q, _ in owners.values()), Decimal("0"))
                if total_qty <= 0:
                    continue
                for sid, (qty, _) in owners.items():
                    share = (total_amt * (qty / total_qty)).quantize(Decimal("0.01"))
                    if ledger.credit_dividend(sid, sym, share, f"DIV:{act_id}:{sid}", ts=now):
                        dividends_credited += 1
            elif act_type == "SPLIT":
                raw_ratio = act.get("ratio") or act.get("split_ratio")
                if raw_ratio is None:
                    continue
                ratio = Decimal(str(raw_ratio))
                for sid in owners:
                    if ledger.apply_split(sid, sym, ratio, f"SPLIT:{act_id}:{sid}", ts=now):
                        splits_applied += 1

    marks: dict[str, Decimal] = {
        p.symbol: p.market_price for p in broker_positions if p.market_price is not None
    }
    ledger_pos_by_sym = ledger.all_positions_by_symbol()
    broker_qty_by_sym = {p.symbol: p.qty for p in broker_positions if p.qty != 0}
    ledger_qty_by_sym = {
        sym: sum((q for q, _ in owners.values()), Decimal("0"))
        for sym, owners in ledger_pos_by_sym.items()
    }

    position_mismatches: dict[str, dict[str, str]] = {}
    for sym in sorted(set(broker_qty_by_sym) | set(ledger_qty_by_sym)):
        bq = broker_qty_by_sym.get(sym, Decimal("0"))
        lq = ledger_qty_by_sym.get(sym, Decimal("0"))
        if abs(bq - lq) > Decimal("0.000001"):
            position_mismatches[sym] = {
                "broker_qty": format(bq, "f"),
                "ledger_qty": format(lq, "f"),
            }

    sleeves = ledger.list_sleeves()
    sleeve_nav_total = Decimal("0")
    et_now = (now.replace(tzinfo=UTC) if now.tzinfo is None else now).astimezone(_ET_TZ)
    session_date = et_now.date()
    for sleeve in sleeves:
        positions = ledger.get_positions(sleeve.sleeve_id)
        pos_val = sum(
            (qty * marks.get(sym, avg_cost) for sym, (qty, avg_cost) in positions.items()),
            Decimal("0"),
        )
        nav = sleeve.settled_cash + ledger.unsettled_cash_total(sleeve.sleeve_id) + pos_val
        ledger.update_sleeve_nav(sleeve.sleeve_id, nav, session_date, ts=now)
        sleeve_nav_total += nav

    if unallocated_cash_buffer is not None:
        buffer = unallocated_cash_buffer
        ledger.set_risk_value(UNALLOCATED_BUFFER_KEY, format(buffer, "f"), ts=now)
    else:
        stored_buf = ledger.get_risk_value(UNALLOCATED_BUFFER_KEY)
        if stored_buf is not None:
            buffer = Decimal(stored_buf)
        else:
            allocated_total = sum((s.allocated_cash for s in sleeves), Decimal("0"))
            buffer = max(Decimal("0"), account.equity - allocated_total)
            ledger.set_risk_value(UNALLOCATED_BUFFER_KEY, format(buffer, "f"), ts=now)

    expected_equity = sleeve_nav_total + buffer
    equity_diff = account.equity - expected_equity
    issues: list[str] = []
    if position_mismatches:
        issues.append(f"position_mismatch:{sorted(position_mismatches.keys())}")
    if abs(equity_diff) > drift_tolerance:
        issues.append(f"equity_drift:{equity_diff:.2f}")

    global_halt_triggered = False
    if issues:
        prev_strikes = int(ledger.get_risk_value(RECONCILE_STRIKES_KEY) or "0")
        strikes = prev_strikes + 1
        ledger.set_risk_value(RECONCILE_STRIKES_KEY, str(strikes), ts=now)
        ledger.append_audit(
            "RECONCILE_DRIFT_DETECTED",
            {
                "strikes": strikes,
                "equity_diff": format(equity_diff, "f"),
                "position_mismatches": position_mismatches,
                "issues": issues,
            },
            ts=now,
        )
        if halt_on_two_strikes and strikes >= 2 and not ledger.is_global_halt():
            ledger.set_global_halt(
                f"Reconcile drift persisted {strikes} consecutive checks: {', '.join(issues)}",
                ts=now,
            )
            global_halt_triggered = True
    else:
        strikes = 0
        ledger.set_risk_value(RECONCILE_STRIKES_KEY, "0", ts=now)

    return ReconcileReport(
        checked_at=now,
        broker_equity=account.equity,
        ledger_total_nav=sleeve_nav_total,
        unallocated_buffer=buffer,
        equity_diff=equity_diff,
        position_mismatches=position_mismatches,
        orders_updated=orders_updated,
        dividends_credited=dividends_credited,
        splits_applied=splits_applied,
        drift_strikes=strikes,
        global_halt_triggered=global_halt_triggered,
        issues=issues,
    )

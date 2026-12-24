"""Three-paradigm forward paper runner sharing one VirtualSleeveLedger and BrokerAdapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from drift_v2.brokers.ledger import LedgerRejectionError, VirtualSleeveLedger
from drift_v2.brokers.protocol import (
    AccountTradingType,
    BrokerAdapter,
    BrokerAuthError,
    BrokerError,
    BrokerTimeoutError,
    MarketHoursMode,
    OrderConstraintError,
    OrderRecord,
    OrderSide,
    OrderSpec,
    OrderState,
    OrderType,
    TaxLotSelection,
    TimeInForce,
)


class Paradigm(StrEnum):
    DETERMINISTIC = "deterministic"
    HYBRID_AI_VETO = "hybrid_ai_veto"
    PURE_AI = "pure_ai"


class SleeveSignal(BaseModel):
    model_config = ConfigDict(frozen=True)

    sleeve_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    qty: Decimal | None = None
    notional: Decimal | None = None
    limit_price: Decimal | None = None
    reason: str = ""
    is_exit_or_stop: bool = False
    signal_id: str = ""
    depends_on: str | None = None
    market_hours: MarketHoursMode = "regular_hours"
    ref_id: str | None = None
    tax_lots: tuple[TaxLotSelection, ...] | None = None


class StrategyProvider(Protocol):
    async def generate_signals(
        self, sleeve_id: str, marks: dict[str, Decimal], session_date: date
    ) -> list[SleeveSignal]: ...


class LlmVetoClient(Protocol):
    async def should_allow_entry(
        self, signal: SleeveSignal, context: dict[str, Any]
    ) -> bool: ...


class PureAiClient(Protocol):
    async def decide(
        self, sleeve_id: str, marks: dict[str, Decimal], session_date: date
    ) -> list[SleeveSignal]: ...


@dataclass(frozen=True)
class PaperSleeveConfig:
    sleeve_id: str
    paradigm: Paradigm
    allocated_cash: Decimal
    max_gross_exposure: Decimal | None = None
    short_hold: bool = False
    account_trading_type: AccountTradingType = "cash"
    max_drawdown_pct: Decimal = Decimal("0.15")
    max_daily_loss_pct: Decimal = Decimal("0.03")
    strategy: StrategyProvider | None = None
    veto_client: LlmVetoClient | None = None
    ai_client: PureAiClient | None = None
    veto_timeout_seconds: float = 5.0
    ai_timeout_seconds: float = 10.0


@dataclass
class CycleReport:
    session_date: date
    halted: bool = False
    settled_cash_added: Decimal = Decimal("0")
    submitted: list[OrderRecord] = field(default_factory=list)
    skipped_veto: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class PaperRunner:
    """Runs deterministic, hybrid_ai_veto, and pure_ai sleeves side-by-side on one ledger."""

    def __init__(
        self,
        ledger: VirtualSleeveLedger,
        broker: BrokerAdapter,
        sleeves: list[PaperSleeveConfig],
        *,
        initial_session_date: date,
        max_orders_per_window: int = 10,
        rate_window_seconds: int = 60,
    ) -> None:
        self.ledger = ledger
        self.broker = broker
        self.sleeves = sleeves
        self._max_orders_per_window = max_orders_per_window
        self._rate_window_seconds = rate_window_seconds
        for cfg in sleeves:
            self._validate_config(cfg)
            ledger.register_sleeve(
                cfg.sleeve_id,
                cfg.paradigm.value,
                cfg.allocated_cash,
                session_date=initial_session_date,
                max_gross_exposure=cfg.max_gross_exposure,
                short_hold=cfg.short_hold,
                account_trading_type=cfg.account_trading_type,
                max_drawdown_pct=cfg.max_drawdown_pct,
                max_daily_loss_pct=cfg.max_daily_loss_pct,
            )

    @staticmethod
    def _validate_config(cfg: PaperSleeveConfig) -> None:
        if cfg.paradigm == Paradigm.DETERMINISTIC and cfg.strategy is None:
            raise ValueError(f"deterministic sleeve {cfg.sleeve_id} requires strategy")
        if cfg.paradigm == Paradigm.HYBRID_AI_VETO:
            if cfg.strategy is None or cfg.veto_client is None:
                raise ValueError(
                    f"hybrid_ai_veto sleeve {cfg.sleeve_id} requires strategy and veto_client"
                )
        if cfg.paradigm == Paradigm.PURE_AI and cfg.ai_client is None:
            raise ValueError(f"pure_ai sleeve {cfg.sleeve_id} requires ai_client")

    def _compute_nav(self, sleeve_id: str, marks: dict[str, Decimal]) -> Decimal:
        state = self.ledger.get_sleeve(sleeve_id)
        positions = self.ledger.get_positions(sleeve_id)
        pos_val = sum(
            (qty * marks.get(sym, avg_cost) for sym, (qty, avg_cost) in positions.items()),
            Decimal("0"),
        )
        return state.settled_cash + self.ledger.unsettled_cash_total(sleeve_id) + pos_val

    async def _get_approved_signals(
        self,
        cfg: PaperSleeveConfig,
        marks: dict[str, Decimal],
        session_date: date,
        as_of: datetime,
        report: CycleReport,
    ) -> list[SleeveSignal]:
        if cfg.paradigm == Paradigm.DETERMINISTIC:
            assert cfg.strategy is not None
            return await cfg.strategy.generate_signals(cfg.sleeve_id, marks, session_date)

        if cfg.paradigm == Paradigm.PURE_AI:
            assert cfg.ai_client is not None
            try:
                return await asyncio.wait_for(
                    cfg.ai_client.decide(cfg.sleeve_id, marks, session_date),
                    timeout=cfg.ai_timeout_seconds,
                )
            except Exception as exc:
                self.ledger.append_audit(
                    "PURE_AI_FAIL_CLOSED",
                    {"error": f"{type(exc).__name__}: {exc}"},
                    sleeve_id=cfg.sleeve_id,
                    ts=as_of,
                )
                report.errors.append(f"{cfg.sleeve_id}: pure_ai error {type(exc).__name__}")
                return []

        assert cfg.strategy is not None and cfg.veto_client is not None
        candidates = await cfg.strategy.generate_signals(cfg.sleeve_id, marks, session_date)
        approved: list[SleeveSignal] = []
        for sig in candidates:
            # Stops and exits NEVER call the LLM — deterministic exit path always runs.
            if sig.is_exit_or_stop or sig.side == OrderSide.SELL:
                approved.append(sig)
                continue
            try:
                allow = await asyncio.wait_for(
                    cfg.veto_client.should_allow_entry(
                        sig,
                        {
                            "session_date": session_date.isoformat(),
                            "marks": {k: format(v, "f") for k, v in marks.items()},
                        },
                    ),
                    timeout=cfg.veto_timeout_seconds,
                )
            except Exception as exc:
                self.ledger.append_audit(
                    "LLM_VETO_FAIL_CLOSED",
                    {
                        "symbol": sig.symbol,
                        "signal_id": sig.signal_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                    sleeve_id=cfg.sleeve_id,
                    ts=as_of,
                )
                report.skipped_veto.append(f"{cfg.sleeve_id}:{sig.symbol}:error")
                continue
            if not allow:
                self.ledger.append_audit(
                    "LLM_VETO_SKIP",
                    {"symbol": sig.symbol, "signal_id": sig.signal_id},
                    sleeve_id=cfg.sleeve_id,
                    ts=as_of,
                )
                report.skipped_veto.append(f"{cfg.sleeve_id}:{sig.symbol}:vetoed")
                continue
            approved.append(sig)
        return approved

    async def run_cycle(
        self,
        *,
        session_date: date,
        as_of: datetime,
        marks: dict[str, Decimal] | None = None,
    ) -> CycleReport:
        report = CycleReport(session_date=session_date)
        report.settled_cash_added = self.ledger.settle_due_cash(session_date, ts=as_of)

        if self.ledger.is_global_halt():
            report.halted = True
            return report

        mark_map: dict[str, Decimal] = dict(marks or {})
        if not mark_map:
            for pos in await self.broker.get_positions():
                if pos.market_price is not None:
                    mark_map[pos.symbol] = pos.market_price

        for cfg in self.sleeves:
            nav = self._compute_nav(cfg.sleeve_id, mark_map)
            sleeve_state = self.ledger.update_sleeve_nav(cfg.sleeve_id, nav, session_date, ts=as_of)
            if sleeve_state.status != "ACTIVE" or self.ledger.is_sleeve_halt(cfg.sleeve_id):
                report.blocked.append(f"{cfg.sleeve_id}:halted")
                continue
            if self.ledger.record_event_seen(
                "session_active", f"{cfg.sleeve_id}:{session_date.isoformat()}", ts=as_of
            ):
                self.ledger.append_audit(
                    "SESSION_ACTIVE",
                    {"session_date": session_date.isoformat()},
                    sleeve_id=cfg.sleeve_id,
                    ts=as_of,
                )

            signals = await self._get_approved_signals(cfg, mark_map, session_date, as_of, report)
            for sig in signals:
                spec = OrderSpec(
                    sleeve_id=cfg.sleeve_id,
                    symbol=sig.symbol,
                    side=sig.side,
                    order_type=sig.order_type,
                    qty=sig.qty,
                    notional=sig.notional,
                    limit_price=sig.limit_price,
                    time_in_force=TimeInForce.DAY,
                    market_hours=sig.market_hours,
                    signal_id=sig.signal_id,
                    ref_id=sig.ref_id,
                    tax_lots=sig.tax_lots,
                )
                try:
                    quote = await self.broker.get_latest_quote(spec.symbol)
                except BrokerAuthError as exc:
                    self.ledger.append_audit(
                        "BROKER_AUTH_ERROR",
                        {"symbol": spec.symbol, "stage": "quote", "error": str(exc)},
                        sleeve_id=cfg.sleeve_id,
                        ts=as_of,
                    )
                    report.halted = True
                    report.errors.append(f"auth_error:{exc}")
                    return report
                except BrokerTimeoutError as exc:
                    self.ledger.append_audit(
                        "QUOTE_TIMEOUT",
                        {"symbol": spec.symbol, "error": str(exc)},
                        sleeve_id=cfg.sleeve_id,
                        ts=as_of,
                    )
                    report.errors.append(f"{cfg.sleeve_id}:{spec.symbol}:quote_timeout")
                    continue
                except BrokerError as exc:
                    self.ledger.append_audit(
                        "QUOTE_ERROR",
                        {"symbol": spec.symbol, "error": str(exc)},
                        sleeve_id=cfg.sleeve_id,
                        ts=as_of,
                    )
                    report.errors.append(f"{cfg.sleeve_id}:{spec.symbol}:quote_error:{exc}")
                    continue
                ref_price = (
                    spec.limit_price
                    if spec.limit_price is not None
                    else (quote.ask if spec.side == OrderSide.BUY else quote.bid)
                )
                try:
                    reserved, created_new = self.ledger.reserve_order(
                        spec,
                        ref_price,
                        marks=mark_map,
                        as_of=as_of,
                        max_orders_per_window=self._max_orders_per_window,
                        rate_window_seconds=self._rate_window_seconds,
                        depends_on=sig.depends_on,
                    )
                except LedgerRejectionError as exc:
                    report.blocked.append(f"{cfg.sleeve_id}:{spec.symbol}:{exc}")
                    continue

                if not created_new:
                    report.blocked.append(
                        f"{cfg.sleeve_id}:{spec.client_order_id}:duplicate_{reserved.state.value}"
                    )
                    continue

                try:
                    record = await self.broker.submit_order(spec)
                except OrderConstraintError as exc:
                    rejected = reserved.model_copy(
                        update={"state": OrderState.REJECTED, "updated_at": as_of,
                                "message": str(exc)}
                    )
                    self.ledger.record_order_update(rejected, trade_date=session_date)
                    report.errors.append(f"{cfg.sleeve_id}:{spec.symbol}:constraint:{exc}")
                    continue
                except BrokerTimeoutError as exc:
                    unknown = reserved.model_copy(
                        update={"state": OrderState.UNKNOWN, "updated_at": as_of,
                                "message": str(exc)}
                    )
                    self.ledger.record_order_update(unknown, trade_date=session_date)
                    self.ledger.append_audit(
                        "ORDER_TIMEOUT_NEEDS_RECONCILE",
                        {"client_order_id": spec.client_order_id, "error": str(exc)},
                        sleeve_id=cfg.sleeve_id,
                        ts=as_of,
                    )
                    report.errors.append(f"{cfg.sleeve_id}:{spec.symbol}:timeout")
                    continue
                except BrokerAuthError as exc:
                    self.ledger.append_audit(
                        "BROKER_AUTH_ERROR",
                        {"client_order_id": spec.client_order_id, "error": str(exc)},
                        sleeve_id=cfg.sleeve_id,
                        ts=as_of,
                    )
                    report.halted = True
                    report.errors.append(f"auth_error:{exc}")
                    return report
                except BrokerError as exc:
                    unknown = reserved.model_copy(
                        update={"state": OrderState.UNKNOWN, "updated_at": as_of,
                                "message": str(exc)}
                    )
                    self.ledger.record_order_update(unknown, trade_date=session_date)
                    self.ledger.append_audit(
                        "ORDER_SUBMIT_ERROR_NEEDS_RECONCILE",
                        {"client_order_id": spec.client_order_id, "error": str(exc)},
                        sleeve_id=cfg.sleeve_id,
                        ts=as_of,
                    )
                    report.errors.append(f"{cfg.sleeve_id}:{spec.symbol}:broker_error:{exc}")
                    continue

                self.ledger.record_order_update(record, trade_date=session_date)
                report.submitted.append(record)
        return report

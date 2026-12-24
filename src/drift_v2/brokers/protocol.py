"""Unified async broker protocol, Decimal models, and shared order constraints."""

from __future__ import annotations

import hashlib
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

DEFAULT_MAX_FRACTIONAL_SPREAD_BPS = Decimal("25")
MAX_TAX_LOTS = 30
MAX_REF_ID_BYTES = 256

AccountTradingType = Literal["cash", "limited_margin", "margin"]
MarketHoursMode = Literal["regular_hours", "extended_hours", "all_day_hours"]


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    LIMIT = "limit"
    MARKET = "market"
    STOP_MARKET = "stop_market"
    STOP_LIMIT = "stop_limit"


class TimeInForce(StrEnum):
    """Day-only short-TTL orders; resting GTC orders are explicitly rejected."""

    DAY = "day"


class OrderState(StrEnum):
    NEW = "new"
    PENDING_NEW = "pending_new"
    PENDING_APPROVAL = "pending_approval"
    SUBMITTED = "submitted"
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


ACTIVE_ORDER_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.NEW,
        OrderState.PENDING_NEW,
        OrderState.PENDING_APPROVAL,
        OrderState.SUBMITTED,
        OrderState.OPEN,
        OrderState.PARTIALLY_FILLED,
        OrderState.UNKNOWN,
    }
)

TERMINAL_ORDER_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.FILLED,
        OrderState.CANCELED,
        OrderState.REJECTED,
        OrderState.EXPIRED,
    }
)


class BrokerError(RuntimeError):
    """Base error for broker operations."""


class BrokerAuthError(BrokerError):
    """Authentication or authorization failure; callers must not spin-retry."""


class BrokerTimeoutError(BrokerError):
    """Transport timeout; callers must reconcile open orders before retrying."""


class OrderConstraintError(ValueError):
    """Order violates broker-parity or Day-only constraints."""


class KillSwitchError(BrokerError):
    """Kill-switch could not complete its required cancel-before-revoke sequence."""


def _fmt_decimal(value: Decimal | None) -> str:
    if value is None:
        return ""
    normalized = value.normalize()
    if normalized == 0:
        return "0"
    return format(normalized, "f")


def make_client_order_id(
    *,
    sleeve_id: str,
    symbol: str,
    side: OrderSide,
    order_type: OrderType,
    qty: Decimal | None,
    notional: Decimal | None,
    limit_price: Decimal | None,
    time_in_force: TimeInForce,
    signal_id: str = "",
) -> str:
    """Build a deterministic client_order_id from normalized order intent fields."""
    canonical = "|".join(
        [
            sleeve_id.strip(),
            symbol.strip().upper(),
            side.value,
            order_type.value,
            _fmt_decimal(qty),
            _fmt_decimal(notional),
            _fmt_decimal(limit_price),
            time_in_force.value,
            signal_id.strip(),
        ]
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"dv2-{digest}"


class AccountSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    account_id: str
    equity: Decimal
    cash: Decimal
    buying_power: Decimal
    settled_cash: Decimal | None = None
    currency: str = "USD"
    as_of: datetime


class Position(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    qty: Decimal
    avg_cost: Decimal
    market_price: Decimal | None = None
    market_value: Decimal | None = None


class Quote(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: str
    bid: Decimal
    ask: Decimal
    last: Decimal | None = None
    as_of: datetime
    is_rth: bool

    @property
    def spread_bps(self) -> Decimal:
        if self.bid <= 0 or self.ask < self.bid:
            raise OrderConstraintError(
                f"Invalid quote for {self.symbol}: bid={self.bid}, ask={self.ask}"
            )
        mid = (self.bid + self.ask) / Decimal("2")
        return ((self.ask - self.bid) / mid) * Decimal("10000")


class BrokerClock(BaseModel):
    model_config = ConfigDict(frozen=True)

    is_open: bool
    timestamp: datetime
    next_open: datetime | None = None
    next_close: datetime | None = None


class TaxLotSelection(BaseModel):
    """Specific tax-lot relief item matching Robinhood place_equity_order tax_lots schema."""

    model_config = ConfigDict(frozen=True)

    open_lot_id: str
    quantity: Decimal

    @field_validator("open_lot_id")
    @classmethod
    def _non_empty_lot_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("open_lot_id must be non-empty")
        return cleaned

    @field_validator("quantity")
    @classmethod
    def _positive_quantity(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("tax_lot quantity must be > 0")
        return value


class OrderSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    sleeve_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    qty: Decimal | None = None
    notional: Decimal | None = None
    limit_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    market_hours: MarketHoursMode = "regular_hours"
    signal_id: str = ""
    client_order_id: str = ""
    ref_id: str | None = None
    tax_lots: tuple[TaxLotSelection, ...] | None = None

    @field_validator("symbol")
    @classmethod
    def _normalize_symbol(cls, value: str) -> str:
        symbol = value.strip().upper()
        if not symbol:
            raise ValueError("symbol must be non-empty")
        return symbol

    @field_validator("time_in_force", mode="before")
    @classmethod
    def _enforce_day_only(cls, value: object) -> TimeInForce:
        raw = value.value if isinstance(value, TimeInForce) else str(value).strip().lower()
        if raw != TimeInForce.DAY.value:
            raise ValueError(
                f"Only DAY time_in_force is permitted; rejected '{value}' (no resting GTC orders)"
            )
        return TimeInForce.DAY

    @model_validator(mode="after")
    def _validate_and_fill_id(self) -> OrderSpec:
        if (self.qty is None) == (self.notional is None):
            raise ValueError("Exactly one of qty or notional must be provided")
        if self.qty is not None and self.qty <= 0:
            raise ValueError("qty must be > 0")
        if self.notional is not None and self.notional <= 0:
            raise ValueError("notional must be > 0")
        if self.limit_price is not None and self.limit_price <= 0:
            raise ValueError("limit_price must be > 0")
        if self.ref_id is not None:
            if not self.ref_id.strip():
                raise ValueError("ref_id must be non-empty when provided")
            if len(self.ref_id.encode("utf-8")) > MAX_REF_ID_BYTES:
                raise ValueError(
                    f"ref_id exceeds {MAX_REF_ID_BYTES} UTF-8 bytes"
                )
        if not self.client_order_id:
            derived = make_client_order_id(
                sleeve_id=self.sleeve_id,
                symbol=self.symbol,
                side=self.side,
                order_type=self.order_type,
                qty=self.qty,
                notional=self.notional,
                limit_price=self.limit_price,
                time_in_force=self.time_in_force,
                signal_id=self.signal_id,
            )
            object.__setattr__(self, "client_order_id", derived)
        return self

    @property
    def is_fractional(self) -> bool:
        if self.notional is not None:
            return True
        assert self.qty is not None
        return self.qty != self.qty.to_integral_value()


class OrderRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    client_order_id: str
    broker_order_id: str | None = None
    sleeve_id: str | None = None
    symbol: str
    side: OrderSide
    order_type: OrderType
    qty: Decimal | None = None
    notional: Decimal | None = None
    limit_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    state: OrderState
    filled_qty: Decimal = Decimal("0")
    filled_avg_price: Decimal | None = None
    submitted_at: datetime
    updated_at: datetime
    message: str | None = None


def validate_tax_lots(spec: OrderSpec) -> None:
    """Enforce Robinhood place_equity_order tax_lots constraints."""
    if spec.tax_lots is None:
        return
    if len(spec.tax_lots) == 0:
        raise OrderConstraintError("tax_lots must be non-empty when provided")
    if len(spec.tax_lots) > MAX_TAX_LOTS:
        raise OrderConstraintError(
            f"tax_lots supports at most {MAX_TAX_LOTS} lots (got {len(spec.tax_lots)})"
        )
    if spec.side != OrderSide.SELL:
        raise OrderConstraintError("tax_lots is sell-only")
    if spec.notional is not None:
        raise OrderConstraintError("tax_lots is rejected on dollar_amount/notional orders")
    if spec.is_fractional:
        raise OrderConstraintError("tax_lots is rejected on fractional orders")
    if spec.order_type in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT):
        raise OrderConstraintError(
            f"tax_lots is rejected on {spec.order_type.value} orders"
        )
    if spec.market_hours != "regular_hours":
        raise OrderConstraintError(
            f"tax_lots requires regular_hours (got {spec.market_hours})"
        )
    seen_ids: set[str] = set()
    total_qty = Decimal("0")
    for lot in spec.tax_lots:
        if lot.open_lot_id in seen_ids:
            raise OrderConstraintError(f"Duplicate open_lot_id in tax_lots: {lot.open_lot_id}")
        seen_ids.add(lot.open_lot_id)
        if lot.quantity != lot.quantity.to_integral_value():
            raise OrderConstraintError(
                f"tax_lots quantity must be whole shares (got {lot.quantity})"
            )
        total_qty += lot.quantity
    assert spec.qty is not None
    if total_qty != spec.qty:
        raise OrderConstraintError(
            f"tax_lots quantity sum ({total_qty}) must equal order qty ({spec.qty})"
        )


def validate_broker_order_constraints(
    spec: OrderSpec,
    quote: Quote | None,
    *,
    max_fractional_spread_bps: Decimal = DEFAULT_MAX_FRACTIONAL_SPREAD_BPS,
    require_rth_for_fractional: bool = True,
) -> None:
    """Enforce Robinhood/Alpaca parity: whole-share LIMIT vs RTH spread-collared fractional MKT."""
    if spec.time_in_force != TimeInForce.DAY:
        raise OrderConstraintError(
            f"Only DAY orders allowed; got {spec.time_in_force.value}"
        )
    validate_tax_lots(spec)

    if not spec.is_fractional:
        if spec.order_type != OrderType.LIMIT:
            raise OrderConstraintError(
                f"Whole-share order for {spec.symbol} must be LIMIT (got {spec.order_type.value})"
            )
        if spec.limit_price is None or spec.limit_price <= 0:
            raise OrderConstraintError(
                f"Whole-share LIMIT order for {spec.symbol} requires positive limit_price"
            )
        return

    if spec.order_type != OrderType.MARKET:
        raise OrderConstraintError(
            f"Fractional order for {spec.symbol} must be MARKET (got {spec.order_type.value})"
        )
    if spec.limit_price is not None:
        raise OrderConstraintError(
            f"Fractional MARKET order for {spec.symbol} must not specify limit_price"
        )
    if quote is None:
        raise OrderConstraintError(
            f"Fractional MARKET order for {spec.symbol} requires a live quote for spread guard"
        )
    if require_rth_for_fractional and not quote.is_rth:
        raise OrderConstraintError(
            f"Fractional MARKET order for {spec.symbol} rejected outside RTH"
        )
    spread = quote.spread_bps
    if spread > max_fractional_spread_bps:
        raise OrderConstraintError(
            f"Fractional MARKET order for {spec.symbol} rejected: "
            f"spread {spread:.2f} bps exceeds max {max_fractional_spread_bps:.2f} bps"
        )


@runtime_checkable
class BrokerAdapter(Protocol):
    """Unified async broker interface implemented by Robinhood MCP and Alpaca paper adapters."""

    async def get_account(self) -> AccountSnapshot: ...

    async def get_positions(self) -> list[Position]: ...

    async def get_open_orders(self) -> list[OrderRecord]: ...

    async def get_latest_quote(self, symbol: str) -> Quote: ...

    async def submit_order(self, spec: OrderSpec) -> OrderRecord: ...

    async def cancel_order(self, broker_order_id: str) -> OrderRecord: ...

    async def cancel_all_orders(self) -> list[OrderRecord]: ...

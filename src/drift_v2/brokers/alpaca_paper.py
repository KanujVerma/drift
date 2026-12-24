"""Alpaca Paper async httpx adapter mirroring Robinhood's exact order constraints."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

from drift_v2.brokers.protocol import (
    DEFAULT_MAX_FRACTIONAL_SPREAD_BPS,
    AccountSnapshot,
    BrokerAuthError,
    BrokerClock,
    BrokerError,
    BrokerTimeoutError,
    OrderRecord,
    OrderSide,
    OrderSpec,
    OrderState,
    OrderType,
    Position,
    Quote,
    TimeInForce,
    validate_broker_order_constraints,
)

ALPACA_PAPER_BASE_URL = "https://paper-api.alpaca.markets"
ALPACA_DATA_BASE_URL = "https://data.alpaca.markets"
DEFAULT_ENV_PATH = Path(__file__).resolve().parents[3] / ".env"
_KEY_ENV_NAMES = ("APCA_API_KEY_ID", "ALPACA_API_KEY")
_SECRET_ENV_NAMES = ("APCA_API_SECRET_KEY", "ALPACA_SECRET_KEY")


def load_project_env(env_path: Path | None = None) -> bool:
    """Load project .env without overriding existing environment or printing values."""
    target = env_path if env_path is not None else DEFAULT_ENV_PATH
    if not target.exists():
        return False
    return bool(load_dotenv(dotenv_path=target, override=False))


def assert_alpaca_paper_url(base_url: str) -> None:
    """Strictly require https://paper-api.alpaca.markets (no live host or substring bypass)."""
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or parsed.hostname != "paper-api.alpaca.markets":
        raise ValueError(
            f"Refusing non-paper Alpaca base_url '{base_url}'; "
            "must be https://paper-api.alpaca.markets"
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _read_alpaca_credentials() -> tuple[str | None, str | None, str | None, str | None]:
    key_name = next((name for name in _KEY_ENV_NAMES if os.environ.get(name)), None)
    secret_name = next((name for name in _SECRET_ENV_NAMES if os.environ.get(name)), None)
    return (
        os.environ.get(key_name) if key_name else None,
        os.environ.get(secret_name) if secret_name else None,
        key_name,
        secret_name,
    )


def _parse_dt(raw: str | None) -> datetime:
    if not raw:
        return _utc_now()
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _parse_dec_opt(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    return Decimal(str(raw))


def _map_alpaca_state(raw: str) -> OrderState:
    val = raw.strip().lower()
    mapping = {
        "new": OrderState.OPEN,
        "accepted": OrderState.SUBMITTED,
        "accepted_for_bidding": OrderState.SUBMITTED,
        "pending_new": OrderState.PENDING_NEW,
        "partially_filled": OrderState.PARTIALLY_FILLED,
        "filled": OrderState.FILLED,
        "canceled": OrderState.CANCELED,
        "pending_cancel": OrderState.OPEN,
        "expired": OrderState.EXPIRED,
        "rejected": OrderState.REJECTED,
        "stopped": OrderState.CANCELED,
        "suspended": OrderState.UNKNOWN,
        "calculated": OrderState.OPEN,
    }
    return mapping.get(val, OrderState.UNKNOWN)


def probe_alpaca_paper_env() -> dict[str, Any]:
    """Report Alpaca paper credential presence (never secret values)."""
    key, secret, key_name, secret_name = _read_alpaca_credentials()
    configured = bool(key and secret)
    return {
        "base_url": ALPACA_PAPER_BASE_URL,
        "key_env_present": key_name,
        "secret_env_present": secret_name,
        "configured": configured,
        "status": "CONFIGURED" if configured else "NOT_CONFIGURED",
    }


class AlpacaPaperAdapter:
    """Async Alpaca paper-trading adapter enforcing Robinhood-parity order rules."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        base_url: str = ALPACA_PAPER_BASE_URL,
        data_url: str = ALPACA_DATA_BASE_URL,
        max_fractional_spread_bps: Decimal = DEFAULT_MAX_FRACTIONAL_SPREAD_BPS,
        timeout: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        assert_alpaca_paper_url(base_url)
        if api_key is None or api_secret is None:
            load_project_env()
        env_key, env_secret, _, _ = _read_alpaca_credentials()
        self._api_key = api_key if api_key is not None else env_key
        self._api_secret = api_secret if api_secret is not None else env_secret
        self._base_url = base_url.rstrip("/")
        self._data_url = data_url.rstrip("/")
        self._max_fractional_spread_bps = max_fractional_spread_bps
        self._timeout = timeout
        self._client = client
        self._owns_client = client is None
        self._auth_latched = False

    def _headers(self) -> dict[str, str]:
        if not self._api_key or not self._api_secret:
            raise BrokerAuthError("Alpaca paper API credentials not configured in env")
        return {
            "APCA-API-KEY-ID": self._api_key,
            "APCA-API-SECRET-KEY": self._api_secret,
            "Accept": "application/json",
        }

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        if self._auth_latched:
            raise BrokerAuthError("Alpaca auth latched after 401/403; no spin-retry")
        client = self._get_client()
        try:
            resp = await client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        except httpx.TimeoutException as exc:
            raise BrokerTimeoutError(f"Alpaca {method} {url} timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise BrokerError(f"Alpaca {method} {url} network error: {exc}") from exc

        if resp.status_code in (401, 403):
            self._auth_latched = True
            raise BrokerAuthError(f"Alpaca auth rejected ({resp.status_code})")
        if resp.status_code >= 400:
            raise BrokerError(f"Alpaca HTTP {resp.status_code}: {resp.text[:300]}")
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    async def get_clock(self) -> BrokerClock:
        data = await self._request("GET", f"{self._base_url}/v2/clock")
        return BrokerClock(
            is_open=bool(data["is_open"]),
            timestamp=_parse_dt(data.get("timestamp")),
            next_open=_parse_dt(data.get("next_open")) if data.get("next_open") else None,
            next_close=_parse_dt(data.get("next_close")) if data.get("next_close") else None,
        )

    async def get_calendar(self, start: date, end: date) -> list[dict[str, Any]]:
        data = await self._request(
            "GET",
            f"{self._base_url}/v2/calendar",
            params={"start": start.isoformat(), "end": end.isoformat()},
        )
        return list(data) if isinstance(data, list) else []

    async def get_account(self) -> AccountSnapshot:
        data = await self._request("GET", f"{self._base_url}/v2/account")
        return AccountSnapshot(
            account_id=str(data["id"]),
            equity=Decimal(str(data["equity"])),
            cash=Decimal(str(data["cash"])),
            buying_power=Decimal(str(data["buying_power"])),
            settled_cash=_parse_dec_opt(data.get("non_marginable_buying_power")),
            currency=str(data.get("currency", "USD")),
            as_of=_utc_now(),
        )

    async def get_positions(self) -> list[Position]:
        data = await self._request("GET", f"{self._base_url}/v2/positions")
        return [
            Position(
                symbol=str(p["symbol"]).upper(),
                qty=Decimal(str(p["qty"])),
                avg_cost=Decimal(str(p["avg_entry_price"])),
                market_price=_parse_dec_opt(p.get("current_price")),
                market_value=_parse_dec_opt(p.get("market_value")),
            )
            for p in data
        ]

    async def get_open_orders(self) -> list[OrderRecord]:
        data = await self._request(
            "GET",
            f"{self._base_url}/v2/orders",
            params={"status": "open", "direction": "desc", "limit": 500},
        )
        return [self._to_order_record(item) for item in data]

    async def get_recent_orders(
        self, *, status: str = "all", limit: int = 500
    ) -> list[OrderRecord]:
        data = await self._request(
            "GET",
            f"{self._base_url}/v2/orders",
            params={"status": status, "direction": "desc", "limit": limit},
        )
        return [self._to_order_record(item) for item in data]

    async def get_account_activities(
        self,
        activity_types: tuple[str, ...] = ("DIV", "SPLIT"),
        *,
        after: datetime | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"activity_types": ",".join(activity_types)}
        if after is not None:
            params["after"] = after.isoformat()
        data = await self._request(
            "GET", f"{self._base_url}/v2/account/activities", params=params
        )
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def get_daily_bars(
        self,
        symbol: str,
        *,
        start: date,
        end: date | None = None,
        feed: str = "iex",
        adjustment: str = "all",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Fetch daily OHLCV bars from Alpaca Market Data API with pagination."""
        sym = symbol.strip().upper()
        bars: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(10):
            params: dict[str, Any] = {
                "timeframe": "1Day",
                "start": start.isoformat(),
                "limit": limit,
                "feed": feed,
                "adjustment": adjustment,
            }
            if end is not None:
                params["end"] = end.isoformat()
            if page_token:
                params["page_token"] = page_token
            data = await self._request(
                "GET", f"{self._data_url}/v2/stocks/{sym}/bars", params=params
            )
            page_bars = data.get("bars") if isinstance(data, dict) else None
            if isinstance(page_bars, list):
                bars.extend(dict(b) for b in page_bars)
            next_tok = data.get("next_page_token") if isinstance(data, dict) else None
            if not next_tok:
                break
            page_token = str(next_tok)
        return bars

    async def get_latest_quote(self, symbol: str) -> Quote:
        sym = symbol.strip().upper()
        clock = await self.get_clock()
        data = await self._request("GET", f"{self._data_url}/v2/stocks/{sym}/quotes/latest")
        q = data.get("quote", data)
        return Quote(
            symbol=sym,
            bid=Decimal(str(q["bp"])),
            ask=Decimal(str(q["ap"])),
            last=None,
            as_of=_parse_dt(q.get("t")),
            is_rth=clock.is_open,
        )

    async def get_latest_bar_close(self, symbol: str) -> tuple[Decimal, datetime] | None:
        """Fetch latest daily bar close as an after-hours/weekend reference price."""
        sym = symbol.strip().upper()
        data = await self._request("GET", f"{self._data_url}/v2/stocks/{sym}/bars/latest")
        bar = data.get("bar") if isinstance(data, dict) else None
        if not isinstance(bar, dict) or bar.get("c") is None:
            return None
        return Decimal(str(bar["c"])), _parse_dt(bar.get("t"))

    async def submit_order(self, spec: OrderSpec) -> OrderRecord:
        quote = await self.get_latest_quote(spec.symbol) if spec.is_fractional else None
        validate_broker_order_constraints(
            spec,
            quote,
            max_fractional_spread_bps=self._max_fractional_spread_bps,
            require_rth_for_fractional=True,
        )
        body: dict[str, Any] = {
            "client_order_id": spec.client_order_id,
            "symbol": spec.symbol,
            "side": spec.side.value,
            "type": spec.order_type.value,
            "time_in_force": spec.time_in_force.value,
        }
        if spec.qty is not None:
            body["qty"] = format(spec.qty, "f")
        if spec.notional is not None:
            body["notional"] = format(spec.notional, "f")
        if spec.limit_price is not None:
            body["limit_price"] = format(spec.limit_price, "f")
        data = await self._request("POST", f"{self._base_url}/v2/orders", json_body=body)
        return self._to_order_record(data, sleeve_id=spec.sleeve_id)

    async def cancel_order(self, broker_order_id: str) -> OrderRecord:
        await self._request("DELETE", f"{self._base_url}/v2/orders/{broker_order_id}")
        data = await self._request("GET", f"{self._base_url}/v2/orders/{broker_order_id}")
        return self._to_order_record(data)

    async def cancel_all_orders(self) -> list[OrderRecord]:
        data = await self._request("DELETE", f"{self._base_url}/v2/orders")
        if not isinstance(data, list):
            return []
        results: list[OrderRecord] = []
        for item in data:
            body = item.get("body", item) if isinstance(item, dict) else {}
            if isinstance(body, dict) and body.get("symbol"):
                results.append(self._to_order_record(body))
        return results

    def _to_order_record(
        self, data: dict[str, Any], *, sleeve_id: str | None = None
    ) -> OrderRecord:
        return OrderRecord(
            client_order_id=str(data.get("client_order_id", "")),
            broker_order_id=str(data["id"]) if data.get("id") is not None else None,
            sleeve_id=sleeve_id,
            symbol=str(data["symbol"]).upper(),
            side=OrderSide(str(data["side"])),
            order_type=OrderType(str(data["type"])),
            qty=_parse_dec_opt(data.get("qty")),
            notional=_parse_dec_opt(data.get("notional")),
            limit_price=_parse_dec_opt(data.get("limit_price")),
            time_in_force=TimeInForce.DAY,
            state=_map_alpaca_state(str(data.get("status", "unknown"))),
            filled_qty=Decimal(str(data.get("filled_qty") or "0")),
            filled_avg_price=_parse_dec_opt(data.get("filled_avg_price")),
            submitted_at=_parse_dt(data.get("submitted_at") or data.get("created_at")),
            updated_at=_parse_dt(data.get("updated_at") or data.get("created_at")),
        )

"""Robinhood MCP OAuth 2.1 read-only discovery probe and BrokerAdapter implementation."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin, urlparse

import httpx
from mcp import ClientSession
from mcp.client.auth import TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from drift_v2.brokers.ledger import VirtualSleeveLedger
from drift_v2.brokers.protocol import (
    DEFAULT_MAX_FRACTIONAL_SPREAD_BPS,
    AccountSnapshot,
    BrokerAuthError,
    BrokerError,
    BrokerTimeoutError,
    KillSwitchError,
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

ROBINHOOD_MCP_URL = "https://agent.robinhood.com/mcp/trading"
ROBINHOOD_ORIGIN = "https://agent.robinhood.com"
_REDACTED_HEADER_NAMES: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
)
_RESOURCE_METADATA_RE = re.compile(r'resource_metadata="([^"]+)"', re.IGNORECASE)
_BEARER_SECRET_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def redact_headers(headers: httpx.Headers | dict[str, str]) -> dict[str, str]:
    """Copy HTTP headers while redacting cookies, tokens, and credentials."""
    clean: dict[str, str] = {}
    for key, value in headers.items():
        lower_key = key.lower()
        if lower_key in _REDACTED_HEADER_NAMES:
            clean[key] = "<REDACTED>"
        elif lower_key == "www-authenticate":
            clean[key] = value
        else:
            clean[key] = _BEARER_SECRET_RE.sub(r"\1<REDACTED>", value)
    return clean


def _parse_json_safe(response: httpx.Response) -> dict[str, Any] | None:
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _extract_resource_metadata_url(www_auth: str | None) -> str | None:
    if not www_auth:
        return None
    match = _RESOURCE_METADATA_RE.search(www_auth)
    return match.group(1) if match else None


async def probe_robinhood_mcp(
    url: str = ROBINHOOD_MCP_URL,
    *,
    timeout: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Perform a live read-only discovery probe against Robinhood MCP and OAuth 2.1 metadata."""
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    result: dict[str, Any] = {
        "probed_at": _utc_now().isoformat(),
        "endpoint": url,
        "mcp_sdk_imports": {
            "streamable_http_client": callable(streamable_http_client),
            "ClientSession": ClientSession is not None,
        },
        "checks": {},
        "oauth_protected_resource": None,
        "oauth_authorization_server": None,
        "capabilities": {},
        "auth_status": "UNKNOWN",
        "user_auth_steps": [],
    }

    async def _fetch(label: str, method: str, target: str, **kwargs: Any) -> httpx.Response | None:
        try:
            resp = await http.request(method, target, **kwargs)
            entry: dict[str, Any] = {
                "url": target,
                "method": method,
                "status_code": resp.status_code,
                "headers": redact_headers(resp.headers),
                "body_preview": _BEARER_SECRET_RE.sub(r"\1<REDACTED>", resp.text[:600]),
            }
            if "www-authenticate" in resp.headers:
                entry["www_authenticate"] = resp.headers["www-authenticate"]
            result["checks"][label] = entry
            return resp
        except httpx.HTTPError as exc:
            result["checks"][label] = {
                "url": target,
                "method": method,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            return None

    try:
        await _fetch(
            "mcp_get",
            "GET",
            url,
            headers={"Accept": "application/json, text/event-stream"},
        )
        init_resp = await _fetch(
            "mcp_initialize_post",
            "POST",
            url,
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "drift-v2-probe", "version": "0.1.0"},
                },
            },
        )

        www_auth = init_resp.headers.get("www-authenticate") if init_resp is not None else None
        prm_candidates: list[str] = []
        hinted_prm = _extract_resource_metadata_url(www_auth)
        if hinted_prm:
            prm_candidates.append(urljoin(origin, hinted_prm))
        prm_candidates.extend(
            [
                f"{origin}/.well-known/oauth-protected-resource{path}",
                f"{origin}/.well-known/oauth-protected-resource",
            ]
        )
        seen_prm: set[str] = set()
        for idx, prm_url in enumerate(prm_candidates):
            if prm_url in seen_prm:
                continue
            seen_prm.add(prm_url)
            resp = await _fetch(f"protected_resource_{idx}", "GET", prm_url)
            if resp is not None and resp.status_code == 200:
                doc = _parse_json_safe(resp)
                if doc is not None and result["oauth_protected_resource"] is None:
                    result["oauth_protected_resource"] = doc

        as_candidates: list[str] = [
            f"{origin}/.well-known/oauth-authorization-server",
            f"{origin}/.well-known/oauth-authorization-server{path}",
        ]
        prm = result["oauth_protected_resource"]
        if isinstance(prm, dict):
            for server in prm.get("authorization_servers", []):
                sp = urlparse(str(server))
                if sp.scheme and sp.netloc:
                    s_origin = f"{sp.scheme}://{sp.netloc}"
                    as_candidates.append(f"{s_origin}/.well-known/oauth-authorization-server")
        seen_as: set[str] = set()
        for idx, as_url in enumerate(as_candidates):
            if as_url in seen_as:
                continue
            seen_as.add(as_url)
            resp = await _fetch(f"authorization_server_{idx}", "GET", as_url)
            if resp is not None and resp.status_code == 200:
                doc = _parse_json_safe(resp)
                if doc is not None and result["oauth_authorization_server"] is None:
                    result["oauth_authorization_server"] = doc

        as_meta = result["oauth_authorization_server"] or {}
        grants = as_meta.get("grant_types_supported", []) if isinstance(as_meta, dict) else []
        pkce = (
            as_meta.get("code_challenge_methods_supported", []) if isinstance(as_meta, dict) else []
        )
        reg_ep = as_meta.get("registration_endpoint") if isinstance(as_meta, dict) else None
        rev_ep = as_meta.get("revocation_endpoint") if isinstance(as_meta, dict) else None
        result["capabilities"] = {
            "issuer": as_meta.get("issuer"),
            "authorization_endpoint": as_meta.get("authorization_endpoint"),
            "token_endpoint": as_meta.get("token_endpoint"),
            "registration_endpoint": reg_ep,
            "revocation_endpoint": rev_ep,
            "revocation_endpoint_advertised": bool(rev_ep),
            "dynamic_client_registration_supported": bool(reg_ep),
            "refresh_token_supported": "refresh_token" in grants,
            "pkce_s256_supported": "S256" in pkce,
            "token_endpoint_auth_methods_supported": as_meta.get(
                "token_endpoint_auth_methods_supported", []
            ),
            "scopes_supported": as_meta.get("scopes_supported", []),
        }

        if init_resp is None:
            result["auth_status"] = "UNREACHABLE"
        elif init_resp.status_code in (401, 403):
            result["auth_status"] = "NEEDS_USER_AUTH"
            steps = [
                "Enable Robinhood Trading MCP access on your Robinhood account if required.",
            ]
            if reg_ep:
                steps.append(f"Register a public PKCE client via DCR endpoint: {reg_ep}")
            if as_meta.get("authorization_endpoint"):
                steps.append(
                    "Complete interactive browser OAuth 2.1 Authorization Code + PKCE (S256) "
                    f"at {as_meta['authorization_endpoint']}"
                )
            if as_meta.get("token_endpoint"):
                steps.append(
                    f"Exchange authorization code for tokens at {as_meta['token_endpoint']} "
                    "and store tokens atomically with 0600 permissions via FileTokenStorage."
                )
            if not rev_ep:
                steps.append(
                    "Note: AS metadata does not advertise an RFC 7009 revocation_endpoint; "
                    "confirm Robinhood's revocation URL or wire user-side token revocation "
                    "into revoke_oauth_fn before live trading."
                )
            result["user_auth_steps"] = steps
        elif init_resp.status_code == 200:
            result["auth_status"] = "AUTHENTICATED_OR_OPEN"
        else:
            result["auth_status"] = f"HTTP_{init_resp.status_code}"
    finally:
        if owns_client:
            await http.aclose()

    return result


class FileTokenStorage(TokenStorage):
    """Atomic 0600 OAuth token and client-registration storage with optional encryption hooks."""

    def __init__(
        self,
        path: str | Path,
        *,
        encrypt_fn: Callable[[bytes], bytes] | None = None,
        decrypt_fn: Callable[[bytes], bytes] | None = None,
        strict_permissions: bool = True,
    ) -> None:
        self.path = Path(path)
        self._encrypt_fn = encrypt_fn
        self._decrypt_fn = decrypt_fn
        self._strict_permissions = strict_permissions

    def _read_bundle(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        if self._strict_permissions:
            mode = stat.S_IMODE(self.path.stat().st_mode)
            if mode & 0o077:
                raise BrokerAuthError(
                    f"Insecure token file permissions {oct(mode)} on {self.path}; expected 0600"
                )
        raw = self.path.read_bytes()
        if self._decrypt_fn is not None:
            raw = self._decrypt_fn(raw)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def _write_bundle(self, bundle: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(bundle, sort_keys=True).encode("utf-8")
        if self._encrypt_fn is not None:
            payload = self._encrypt_fn(payload)
        fd, tmp_name = tempfile.mkstemp(prefix=".rh_oauth_", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    async def get_tokens(self) -> OAuthToken | None:
        bundle = self._read_bundle()
        raw = bundle.get("tokens")
        return None if raw is None else OAuthToken.model_validate(raw)

    async def set_tokens(self, tokens: OAuthToken) -> None:
        bundle = self._read_bundle()
        bundle["tokens"] = tokens.model_dump(mode="json")
        self._write_bundle(bundle)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        bundle = self._read_bundle()
        raw = bundle.get("client_info")
        return None if raw is None else OAuthClientInformationFull.model_validate(raw)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        bundle = self._read_bundle()
        bundle["client_info"] = client_info.model_dump(mode="json")
        self._write_bundle(bundle)

    def wipe(self) -> None:
        if self.path.exists():
            self.path.unlink()


class McpToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class SessionMcpToolCaller:
    """Default MCP Streamable HTTP caller wrapping mcp==1.30.0 ClientSession."""

    def __init__(
        self,
        url: str = ROBINHOOD_MCP_URL,
        *,
        http_client: httpx.AsyncClient,
        timeout: float = 20.0,
    ) -> None:
        self.url = url
        self._http_client = http_client
        self._timeout = timeout

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            async with streamable_http_client(
                self.url, http_client=self._http_client
            ) as (read_stream, write_stream, _):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    res = await session.call_tool(name, arguments)
                    structured = res.structuredContent
                    if isinstance(structured, dict):
                        return dict(structured)
                    texts = [
                        getattr(item, "text", "")
                        for item in getattr(res, "content", [])
                        if hasattr(item, "text")
                    ]
                    joined = "\n".join(texts).strip()
                    if getattr(res, "isError", False):
                        if "401" in joined or "unauthorized" in joined.lower():
                            raise BrokerAuthError(f"Robinhood MCP unauthorized: {joined}")
                        raise BrokerError(f"Robinhood MCP tool error ({name}): {joined}")
                    parsed = json.loads(joined) if joined else {}
                    return parsed if isinstance(parsed, dict) else {"result": parsed}
        except httpx.TimeoutException as exc:
            raise BrokerTimeoutError(f"MCP tool {name} timed out: {exc}") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403):
                raise BrokerAuthError(
                    f"Robinhood MCP auth rejected ({exc.response.status_code})"
                ) from exc
            raise BrokerError(f"Robinhood MCP HTTP {exc.response.status_code}") from exc


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def find_duplicate_open_order(
    spec: OrderSpec,
    open_orders: list[OrderRecord],
    *,
    now: datetime,
    window_seconds: int = 120,
) -> OrderRecord | None:
    """Match an open order by client_order_id or (symbol, side, qty/notional, timestamp window)."""
    cutoff = _ensure_utc(now) - timedelta(seconds=window_seconds)
    expected_ref = spec.ref_id or spec.client_order_id
    for order in open_orders:
        if order.client_order_id and order.client_order_id in (
            spec.client_order_id,
            expected_ref,
        ):
            return order
        if _ensure_utc(order.submitted_at) < cutoff:
            continue
        if order.symbol != spec.symbol or order.side != spec.side:
            continue
        if spec.qty is not None and order.qty is not None and order.qty == spec.qty:
            return order
        if (
            spec.notional is not None
            and order.notional is not None
            and order.notional == spec.notional
        ):
            return order
    return None


@dataclass(frozen=True)
class KillSwitchResult:
    reason: str
    steps: list[str] = field(default_factory=list)
    canceled_count: int = 0
    remaining_open_orders: list[str] = field(default_factory=list)
    oauth_revoked: bool = False
    forced_revoke_alert: bool = False


def _map_order_state(raw: str) -> OrderState:
    val = raw.strip().lower().replace("-", "_").replace(" ", "_")
    mapping = {
        "new": OrderState.NEW,
        "pending_new": OrderState.PENDING_NEW,
        "queued": OrderState.PENDING_NEW,
        "pending_approval": OrderState.PENDING_APPROVAL,
        "awaiting_approval": OrderState.PENDING_APPROVAL,
        "anomaly_override": OrderState.PENDING_APPROVAL,
        "submitted": OrderState.SUBMITTED,
        "open": OrderState.OPEN,
        "unconfirmed": OrderState.SUBMITTED,
        "confirmed": OrderState.OPEN,
        "partially_filled": OrderState.PARTIALLY_FILLED,
        "filled": OrderState.FILLED,
        "canceled": OrderState.CANCELED,
        "cancelled": OrderState.CANCELED,
        "rejected": OrderState.REJECTED,
        "expired": OrderState.EXPIRED,
    }
    return mapping.get(val, OrderState.UNKNOWN)


def _parse_dt(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return _utc_now()


def _parse_dec_opt(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    return Decimal(str(raw))


class RobinhoodMcpAdapter:
    """BrokerAdapter wrapping Robinhood Trading MCP with strict auth, dedup, and kill-switch."""

    def __init__(
        self,
        tool_caller: McpToolCaller,
        *,
        ledger: VirtualSleeveLedger | None = None,
        token_storage: FileTokenStorage | None = None,
        revoke_oauth_fn: Callable[[], Awaitable[bool]] | None = None,
        max_fractional_spread_bps: Decimal = DEFAULT_MAX_FRACTIONAL_SPREAD_BPS,
        dedup_window_seconds: int = 120,
        max_retries_after_dedup: int = 1,
        now_fn: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._caller = tool_caller
        self._ledger = ledger
        self._token_storage = token_storage
        self._revoke_oauth_fn = revoke_oauth_fn
        self._max_fractional_spread_bps = max_fractional_spread_bps
        self._dedup_window_seconds = dedup_window_seconds
        self._max_retries_after_dedup = max_retries_after_dedup
        self._now_fn = now_fn
        self._auth_latched = False

    def reset_auth_latch(self) -> None:
        """Clear 401/403 latch only after explicit out-of-band user re-authentication."""
        self._auth_latched = False

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._auth_latched:
            raise BrokerAuthError("Robinhood MCP auth latched after 401/403; re-auth required")
        try:
            return await self._caller.call_tool(name, arguments)
        except BrokerAuthError:
            self._auth_latched = True
            raise
        except TimeoutError as exc:
            raise BrokerTimeoutError(f"Robinhood MCP tool {name} timed out: {exc}") from exc

    async def get_account(self) -> AccountSnapshot:
        data = await self._call("get_account", {})
        return AccountSnapshot(
            account_id=str(data.get("account_id", "robinhood-mcp")),
            equity=Decimal(str(data["equity"])),
            cash=Decimal(str(data["cash"])),
            buying_power=Decimal(str(data["buying_power"])),
            settled_cash=_parse_dec_opt(data.get("settled_cash")),
            currency=str(data.get("currency", "USD")),
            as_of=_parse_dt(data.get("as_of")),
        )

    async def get_positions(self) -> list[Position]:
        data = await self._call("get_positions", {})
        items = data.get("positions", [])
        return [
            Position(
                symbol=str(p["symbol"]).upper(),
                qty=Decimal(str(p["qty"])),
                avg_cost=Decimal(str(p["avg_cost"])),
                market_price=_parse_dec_opt(p.get("market_price")),
                market_value=_parse_dec_opt(p.get("market_value")),
            )
            for p in items
        ]

    async def get_open_orders(self) -> list[OrderRecord]:
        data = await self._call("get_open_orders", {})
        return [self._to_order_record(item) for item in data.get("orders", [])]

    async def get_latest_quote(self, symbol: str) -> Quote:
        sym = symbol.strip().upper()
        data = await self._call("get_latest_quote", {"symbol": sym})
        return Quote(
            symbol=sym,
            bid=Decimal(str(data["bid"])),
            ask=Decimal(str(data["ask"])),
            last=_parse_dec_opt(data.get("last")),
            as_of=_parse_dt(data.get("as_of")),
            is_rth=bool(data.get("is_rth", False)),
        )

    async def submit_order(self, spec: OrderSpec) -> OrderRecord:
        quote = await self.get_latest_quote(spec.symbol) if spec.is_fractional else None
        validate_broker_order_constraints(
            spec,
            quote,
            max_fractional_spread_bps=self._max_fractional_spread_bps,
            require_rth_for_fractional=True,
        )
        # Live Robinhood place_equity_order uses "gfd" (Good for day) + native ref_id idempotency.
        ref_id = spec.ref_id or spec.client_order_id
        payload: dict[str, Any] = {
            "client_order_id": spec.client_order_id,
            "ref_id": ref_id,
            "symbol": spec.symbol,
            "side": spec.side.value,
            "order_type": spec.order_type.value,
            "time_in_force": "gfd",
            "market_hours": spec.market_hours,
        }
        if spec.qty is not None:
            payload["qty"] = format(spec.qty, "f")
        if spec.notional is not None:
            payload["notional"] = format(spec.notional, "f")
        if spec.limit_price is not None:
            payload["limit_price"] = format(spec.limit_price, "f")
        if spec.tax_lots is not None:
            payload["tax_lots"] = [
                {
                    "open_lot_id": lot.open_lot_id,
                    "quantity": format(lot.quantity, "f"),
                }
                for lot in spec.tax_lots
            ]

        attempts = 0
        while True:
            try:
                data = await self._call("place_equity_order", payload)
                return self._to_order_record(data, fallback_spec=spec)
            except BrokerTimeoutError:
                open_orders = await self.get_open_orders()
                matched = find_duplicate_open_order(
                    spec,
                    open_orders,
                    now=self._now_fn(),
                    window_seconds=self._dedup_window_seconds,
                )
                if matched is not None:
                    return matched
                if attempts >= self._max_retries_after_dedup:
                    raise
                attempts += 1

    async def cancel_order(self, broker_order_id: str) -> OrderRecord:
        data = await self._call("cancel_order", {"order_id": broker_order_id})
        return self._to_order_record(data)

    async def cancel_all_orders(self) -> list[OrderRecord]:
        data = await self._call("cancel_all_orders", {})
        return [self._to_order_record(item) for item in data.get("orders", [])]

    async def trigger_kill_switch(
        self,
        reason: str,
        *,
        force_revoke_on_cancel_failure: bool = False,
    ) -> KillSwitchResult:
        """Strictly execute: (1) GLOBAL_HALT -> (2) cancel & verify empty -> (3) revoke OAuth."""
        if self._ledger is None:
            raise KillSwitchError("Ledger is required to latch GLOBAL_HALT before kill-switch")
        steps: list[str] = []
        self._ledger.set_global_halt(reason, ts=self._now_fn())
        steps.append("global_halt_latched")

        canceled_count = 0
        remaining_ids: list[str] = []
        cancel_error: str | None = None
        try:
            canceled = await self.cancel_all_orders()
            canceled_count = len(canceled)
            steps.append("cancel_all_orders")
            remaining = await self.get_open_orders()
            remaining_ids = [o.broker_order_id or o.client_order_id for o in remaining]
        except Exception as exc:
            cancel_error = f"{type(exc).__name__}: {exc}"

        if cancel_error is not None or remaining_ids:
            self._ledger.append_audit(
                "KILL_SWITCH_CANCEL_INCOMPLETE",
                {"reason": reason, "error": cancel_error, "remaining": remaining_ids},
                ts=self._now_fn(),
            )
            if not force_revoke_on_cancel_failure:
                raise KillSwitchError(
                    "Refusing to revoke OAuth before open orders are confirmed empty "
                    f"(error={cancel_error}, remaining={remaining_ids})"
                )
            self._ledger.append_audit(
                "KILL_SWITCH_FORCED_REVOKE_ALERT",
                {"severity": "CRITICAL", "reason": reason, "remaining": remaining_ids},
                ts=self._now_fn(),
            )
            forced = True
        else:
            steps.append("open_orders_verified_empty")
            forced = False

        oauth_revoked = False
        if self._revoke_oauth_fn is not None:
            oauth_revoked = bool(await self._revoke_oauth_fn())
            steps.append("oauth_revoked")
        if self._token_storage is not None:
            self._token_storage.wipe()
            steps.append("local_tokens_wiped")

        self._ledger.append_audit(
            "KILL_SWITCH_COMPLETED",
            {
                "reason": reason,
                "steps": steps,
                "canceled_count": canceled_count,
                "oauth_revoked": oauth_revoked,
                "forced_revoke_alert": forced,
            },
            ts=self._now_fn(),
        )
        return KillSwitchResult(
            reason=reason,
            steps=steps,
            canceled_count=canceled_count,
            remaining_open_orders=remaining_ids,
            oauth_revoked=oauth_revoked,
            forced_revoke_alert=forced,
        )

    def _to_order_record(
        self, data: dict[str, Any], fallback_spec: OrderSpec | None = None
    ) -> OrderRecord:
        now = self._now_fn()
        tif_raw = str(data.get("time_in_force", "gfd")).lower()
        msg_raw = None if data.get("message") is None else str(data["message"])
        if tif_raw not in ("day", "gfd"):
            warn = f"broker reported non-day tif={tif_raw}"
            msg_raw = warn if msg_raw is None else f"{msg_raw}; {warn}"
        return OrderRecord(
            client_order_id=str(
                data.get("client_order_id")
                or data.get("ref_id")
                or (fallback_spec.client_order_id if fallback_spec else "")
            ),
            broker_order_id=(
                None if data.get("broker_order_id", data.get("id")) is None
                else str(data.get("broker_order_id", data.get("id")))
            ),
            sleeve_id=fallback_spec.sleeve_id if fallback_spec else data.get("sleeve_id"),
            symbol=str(
                data.get("symbol") or (fallback_spec.symbol if fallback_spec else "")
            ).upper(),
            side=OrderSide(
                str(data.get("side") or (fallback_spec.side.value if fallback_spec else "buy"))
            ),
            order_type=OrderType(
                str(
                    data.get("order_type")
                    or (fallback_spec.order_type.value if fallback_spec else "limit")
                )
            ),
            qty=(
                parsed_qty
                if (parsed_qty := _parse_dec_opt(data.get("qty"))) is not None
                else (fallback_spec.qty if fallback_spec else None)
            ),
            notional=(
                parsed_notional
                if (parsed_notional := _parse_dec_opt(data.get("notional"))) is not None
                else (fallback_spec.notional if fallback_spec else None)
            ),
            limit_price=(
                parsed_limit
                if (parsed_limit := _parse_dec_opt(data.get("limit_price"))) is not None
                else (fallback_spec.limit_price if fallback_spec else None)
            ),
            time_in_force=TimeInForce.DAY,
            state=_map_order_state(str(data.get("state", data.get("status", "unknown")))),
            filled_qty=Decimal(str(data.get("filled_qty", "0"))),
            filled_avg_price=_parse_dec_opt(data.get("filled_avg_price")),
            submitted_at=_parse_dt(data.get("submitted_at", now)),
            updated_at=_parse_dt(data.get("updated_at", now)),
            message=msg_raw,
        )

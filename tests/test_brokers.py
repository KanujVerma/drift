"""Tests for M0 broker adapters, Robinhood MCP probe, SQLite WAL ledger, and paper runner."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.shared.auth import OAuthToken

from drift_v2.brokers.alpaca_paper import AlpacaPaperAdapter, probe_alpaca_paper_env
from drift_v2.brokers.cli import (
    DEFAULT_SLEEVE_UNIVERSES,
    run_paper_cycle,
    verify_disjoint_universes,
)
from drift_v2.brokers.cli import main as cli_main
from drift_v2.brokers.ledger import (
    DisjointTickerError,
    ExposureLimitError,
    GFVRiskError,
    LedgerRejectionError,
    PendingApprovalBlockedError,
    RateLimitError,
    VirtualSleeveLedger,
    next_trading_day,
)
from drift_v2.brokers.paper_runner import (
    PaperRunner,
    PaperSleeveConfig,
    Paradigm,
    SleeveSignal,
)
from drift_v2.brokers.protocol import (
    AccountSnapshot,
    BrokerAdapter,
    BrokerAuthError,
    BrokerError,
    BrokerTimeoutError,
    KillSwitchError,
    OrderConstraintError,
    OrderRecord,
    OrderSide,
    OrderSpec,
    OrderState,
    OrderType,
    Position,
    Quote,
    TaxLotSelection,
    TimeInForce,
    validate_tax_lots,
)
from drift_v2.brokers.robinhood_mcp import (
    FileTokenStorage,
    RobinhoodMcpAdapter,
    find_duplicate_open_order,
    probe_robinhood_mcp,
    redact_headers,
)

NOW = datetime(2026, 12, 18, 15, 0, 0, tzinfo=UTC)  # Friday during RTH
TRADE_DATE = date(2026, 12, 18)


def _tight_rth_quote(symbol: str = "SPY", *, is_rth: bool = True) -> Quote:
    return Quote(
        symbol=symbol,
        bid=Decimal("500.00"),
        ask=Decimal("500.20"),  # ~4 bps
        last=Decimal("500.10"),
        as_of=NOW,
        is_rth=is_rth,
    )


def _wide_rth_quote(symbol: str = "SPY") -> Quote:
    return Quote(
        symbol=symbol,
        bid=Decimal("500.00"),
        ask=Decimal("502.50"),  # ~50 bps > 25 bps collar
        last=Decimal("501.25"),
        as_of=NOW,
        is_rth=True,
    )


class FakeMcpToolCaller:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.quote: Quote = _tight_rth_quote()
        self.open_orders: list[dict[str, Any]] = []
        self.place_order_behavior: Any = None
        self.cancel_all_behavior: Any = None
        self.event_log: list[str] = []
        self.ledger_ref: VirtualSleeveLedger | None = None

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "get_latest_quote":
            return {
                "symbol": arguments["symbol"],
                "bid": str(self.quote.bid),
                "ask": str(self.quote.ask),
                "last": str(self.quote.last),
                "as_of": self.quote.as_of.isoformat(),
                "is_rth": self.quote.is_rth,
            }
        if name == "get_open_orders":
            self.event_log.append("get_open_orders")
            return {"orders": self.open_orders}
        if name == "place_equity_order":
            if callable(self.place_order_behavior):
                return dict(self.place_order_behavior(arguments))
            return {
                "broker_order_id": "rh-1",
                "client_order_id": arguments["client_order_id"],
                "ref_id": arguments.get("ref_id"),
                "symbol": arguments["symbol"],
                "side": arguments["side"],
                "order_type": arguments["order_type"],
                "qty": arguments.get("qty"),
                "notional": arguments.get("notional"),
                "limit_price": arguments.get("limit_price"),
                "time_in_force": arguments.get("time_in_force", "gfd"),
                "state": "open",
                "submitted_at": NOW.isoformat(),
                "updated_at": NOW.isoformat(),
            }
        if name == "cancel_all_orders":
            if self.ledger_ref is not None and self.ledger_ref.is_global_halt():
                self.event_log.append("cancel_all_orders_after_halt")
            else:
                self.event_log.append("cancel_all_orders_BEFORE_halt")
            if callable(self.cancel_all_behavior):
                return dict(self.cancel_all_behavior())
            self.open_orders = []
            return {"orders": []}
        if name == "cancel_order":
            return {
                "broker_order_id": arguments["order_id"],
                "client_order_id": "cid",
                "symbol": "SPY",
                "side": "buy",
                "order_type": "limit",
                "qty": "1",
                "limit_price": "500",
                "state": "canceled",
            }
        if name == "get_account":
            return {
                "account_id": "rh-acct",
                "equity": "10000",
                "cash": "10000",
                "buying_power": "10000",
                "settled_cash": "10000",
                "as_of": NOW.isoformat(),
            }
        if name == "get_positions":
            return {"positions": []}
        raise AssertionError(f"Unexpected MCP tool: {name}")


def _alpaca_mock_client(
    quote: Quote,
    *,
    status_override: int | None = None,
    auth_counter: list[int] | None = None,
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if auth_counter is not None:
            auth_counter.append(1)
        if status_override is not None:
            return httpx.Response(status_override, json={"message": "unauthorized"})
        path = request.url.path
        if path == "/v2/clock":
            return httpx.Response(
                200,
                json={
                    "is_open": quote.is_rth,
                    "timestamp": NOW.isoformat(),
                    "next_open": NOW.isoformat(),
                    "next_close": NOW.isoformat(),
                },
            )
        if path == "/v2/calendar":
            return httpx.Response(
                200, json=[{"date": "2026-12-18", "open": "09:30", "close": "16:00"}]
            )
        if path.startswith("/v2/stocks/") and path.endswith("/quotes/latest"):
            return httpx.Response(
                200,
                json={
                    "quote": {
                        "bp": float(quote.bid),
                        "ap": float(quote.ask),
                        "t": quote.as_of.isoformat(),
                    }
                },
            )
        if path == "/v2/orders" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "id": "alp-1",
                    "client_order_id": body["client_order_id"],
                    "symbol": body["symbol"],
                    "side": body["side"],
                    "type": body["type"],
                    "qty": body.get("qty"),
                    "notional": body.get("notional"),
                    "limit_price": body.get("limit_price"),
                    "time_in_force": body["time_in_force"],
                    "status": "new",
                    "filled_qty": "0",
                    "submitted_at": NOW.isoformat(),
                    "updated_at": NOW.isoformat(),
                },
            )
        if path == "/v2/orders" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "/v2/orders" and request.method == "DELETE":
            return httpx.Response(200, json=[])
        if path == "/v2/account":
            return httpx.Response(
                200,
                json={
                    "id": "paper-acct",
                    "equity": "25000.00",
                    "cash": "25000.00",
                    "buying_power": "25000.00",
                    "non_marginable_buying_power": "25000.00",
                    "currency": "USD",
                },
            )
        if path == "/v2/positions":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": f"unmocked {request.method} {path}"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_orderspec_rejects_gtc_and_normalizes_client_order_id() -> None:
    with pytest.raises(ValueError, match="DAY"):
        OrderSpec(
            sleeve_id="s1",
            symbol="spy",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("500"),
            time_in_force="gtc",  # type: ignore[arg-type]
        )

    a = OrderSpec(
        sleeve_id="s1",
        symbol="spy",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        qty=Decimal("10"),
        limit_price=Decimal("500.00"),
        signal_id="sig-1",
    )
    b = OrderSpec(
        sleeve_id="s1",
        symbol="SPY",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        qty=Decimal("10.00"),
        limit_price=Decimal("500"),
        signal_id="sig-1",
    )
    assert a.client_order_id == b.client_order_id
    assert a.time_in_force == TimeInForce.DAY


def test_protocol_conformance_and_alpaca_paper_url_guard() -> None:
    rh = RobinhoodMcpAdapter(FakeMcpToolCaller())
    alp = AlpacaPaperAdapter(
        api_key="test-key", api_secret="test-secret", client=_alpaca_mock_client(_tight_rth_quote())
    )
    assert isinstance(rh, BrokerAdapter)
    assert isinstance(alp, BrokerAdapter)

    with pytest.raises(ValueError, match="paper-api"):
        AlpacaPaperAdapter(
            api_key="k", api_secret="s", base_url="https://api.alpaca.markets"
        )
    with pytest.raises(ValueError, match="paper-api"):
        AlpacaPaperAdapter(
            api_key="k",
            api_secret="s",
            base_url="https://api.alpaca.markets/?x=paper-api.alpaca.markets",
        )


def test_robinhood_and_alpaca_order_type_and_spread_guards() -> None:
    async def run() -> None:
        caller = FakeMcpToolCaller()
        rh = RobinhoodMcpAdapter(caller, max_fractional_spread_bps=Decimal("25"))

        whole_mkt = OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            qty=Decimal("2"),
        )
        whole_lmt = OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("2"),
            limit_price=Decimal("500.00"),
        )
        frac_lmt = OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1.5"),
            limit_price=Decimal("500.00"),
        )
        frac_mkt = OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            qty=Decimal("1.5"),
        )
        notional_mkt = OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            notional=Decimal("250.00"),
        )

        # Robinhood checks
        caller.quote = _tight_rth_quote()
        with pytest.raises(OrderConstraintError, match="Whole-share.*LIMIT"):
            await rh.submit_order(whole_mkt)
        assert (await rh.submit_order(whole_lmt)).state == OrderState.OPEN
        with pytest.raises(OrderConstraintError, match="Fractional.*MARKET"):
            await rh.submit_order(frac_lmt)
        assert (await rh.submit_order(frac_mkt)).state == OrderState.OPEN
        assert (await rh.submit_order(notional_mkt)).state == OrderState.OPEN

        caller.quote = _tight_rth_quote(is_rth=False)
        with pytest.raises(OrderConstraintError, match="outside RTH"):
            await rh.submit_order(frac_mkt)

        caller.quote = _wide_rth_quote()
        with pytest.raises(OrderConstraintError, match="spread"):
            await rh.submit_order(frac_mkt)

        # Identical Alpaca mirror checks
        alp_tight = AlpacaPaperAdapter(
            api_key="k",
            api_secret="s",
            client=_alpaca_mock_client(_tight_rth_quote()),
            max_fractional_spread_bps=Decimal("25"),
        )
        with pytest.raises(OrderConstraintError, match="Whole-share.*LIMIT"):
            await alp_tight.submit_order(whole_mkt)
        assert (await alp_tight.submit_order(whole_lmt)).state == OrderState.OPEN
        with pytest.raises(OrderConstraintError, match="Fractional.*MARKET"):
            await alp_tight.submit_order(frac_lmt)
        assert (await alp_tight.submit_order(frac_mkt)).state == OrderState.OPEN
        assert (await alp_tight.submit_order(notional_mkt)).state == OrderState.OPEN

        alp_after_hours = AlpacaPaperAdapter(
            api_key="k",
            api_secret="s",
            client=_alpaca_mock_client(_tight_rth_quote(is_rth=False)),
        )
        with pytest.raises(OrderConstraintError, match="outside RTH"):
            await alp_after_hours.submit_order(frac_mkt)

        alp_wide = AlpacaPaperAdapter(
            api_key="k",
            api_secret="s",
            client=_alpaca_mock_client(_wide_rth_quote()),
            max_fractional_spread_bps=Decimal("25"),
        )
        with pytest.raises(OrderConstraintError, match="spread"):
            await alp_wide.submit_order(frac_mkt)

        assert (await alp_tight.get_calendar(TRADE_DATE, TRADE_DATE))[0]["date"] == "2026-12-18"
        assert (await alp_tight.get_account()).equity == Decimal("25000.00")

    asyncio.run(run())


def test_ledger_hwm_drawdown_and_rate_limit_persist_across_reopen(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite3"
    with VirtualSleeveLedger(db) as ledger:
        mode = ledger._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        sync = ledger._conn.execute("PRAGMA synchronous;").fetchone()[0]
        busy = ledger._conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert int(sync) == 2
        assert int(busy) == 5000

        ledger.register_sleeve(
            "core",
            "deterministic",
            Decimal("10000"),
            session_date=TRADE_DATE,
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.05"),
        )
        ledger.update_sleeve_nav("core", Decimal("12000"), TRADE_DATE, ts=NOW)
        # Consume rate limit window of 2 orders
        for i in range(2):
            spec = OrderSpec(
                sleeve_id="core",
                symbol=f"SYM{i}",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                qty=Decimal("1"),
                limit_price=Decimal("100"),
                signal_id=f"r-{i}",
            )
            ledger.reserve_order(
                spec, Decimal("100"), as_of=NOW, max_orders_per_window=2, rate_window_seconds=60
            )

    # Reopen from disk — HWM and rate limit MUST persist
    with VirtualSleeveLedger(db) as reopened:
        s3 = OrderSpec(
            sleeve_id="core",
            symbol="SYM2",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("100"),
            signal_id="r-2",
        )
        with pytest.raises(RateLimitError):
            reopened.reserve_order(
                s3,
                Decimal("100"),
                as_of=NOW + timedelta(seconds=10),
                max_orders_per_window=2,
                rate_window_seconds=60,
            )

        # Next trading day: daily loss only 4% vs session start 10400, but 16.67% off HWM 12000
        next_day = date(2026, 12, 21)
        state = reopened.update_sleeve_nav("core", Decimal("10000"), next_day, ts=NOW)
        assert state.peak_nav == Decimal("12000")
        assert state.status == "HALTED"
        assert reopened.is_sleeve_halt("core")

    with VirtualSleeveLedger(db) as reopened2:
        assert reopened2.is_sleeve_halt("core")
        with pytest.raises(LedgerRejectionError, match="SLEEVE_HALT"):
            reopened2.reserve_order(
                s3, Decimal("100"), as_of=NOW + timedelta(minutes=5), max_orders_per_window=10
            )
        assert reopened2.record_event_seen("mcp", "evt-1", ts=NOW) is True
        assert reopened2.record_event_seen("mcp", "evt-1", ts=NOW) is False

    with VirtualSleeveLedger(db) as reopened3:
        assert reopened3.record_event_seen("mcp", "evt-1", ts=NOW) is False


def test_ledger_t1_settlement_gfv_blocking_and_unsettled_overflow(tmp_path: Path) -> None:
    db = tmp_path / "t1.sqlite3"
    assert next_trading_day(date(2026, 12, 18)) == date(2026, 12, 21)  # Fri -> Mon

    with VirtualSleeveLedger(db) as ledger:
        ledger.register_sleeve(
            "short_mr", "deterministic", Decimal("1000"), session_date=TRADE_DATE, short_hold=True
        )
        buy = OrderSpec(
            sleeve_id="short_mr",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("2"),
            limit_price=Decimal("500"),
            signal_id="b1",
        )
        res, created = ledger.reserve_order(buy, Decimal("500"), as_of=NOW)
        assert created
        ledger.record_order_update(
            res.model_copy(
                update={
                    "broker_order_id": "b-1",
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("2"),
                    "filled_avg_price": Decimal("500"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        assert ledger.get_sleeve("short_mr").settled_cash == Decimal("0")

        sell = OrderSpec(
            sleeve_id="short_mr",
            symbol="SPY",
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            qty=Decimal("2"),
            limit_price=Decimal("500"),
            signal_id="s1",
        )
        sres, _ = ledger.reserve_order(sell, Decimal("500"), as_of=NOW)
        ledger.record_order_update(
            sres.model_copy(
                update={
                    "broker_order_id": "s-1",
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("2"),
                    "filled_avg_price": Decimal("500"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        assert ledger.get_sleeve("short_mr").settled_cash == Decimal("0")
        assert ledger.unsettled_cash_total("short_mr") == Decimal("1000")

        # Same-day re-buy on short_hold sleeve MUST be blocked (GFV risk)
        rebuy = OrderSpec(
            sleeve_id="short_mr",
            symbol="QQQ",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("400"),
            signal_id="b2",
        )
        with pytest.raises(GFVRiskError):
            ledger.reserve_order(
                rebuy, Decimal("400"), as_of=NOW, allow_unsettled_buy=True
            )
        assert ledger.audit_entries("GFV_BLOCKED")

        # Still unsettled on Sunday
        assert ledger.settle_due_cash(date(2026, 12, 20), ts=NOW) == Decimal("0")
        # Settles on Monday (T+1)
        assert ledger.settle_due_cash(date(2026, 12, 21), ts=NOW) == Decimal("1000")
        assert ledger.get_sleeve("short_mr").settled_cash == Decimal("1000")
        _, ok = ledger.reserve_order(rebuy, Decimal("400"), as_of=NOW)
        assert ok

        # Non-short-hold sleeve with allow_unsettled_buy deducts overflow cleanly (no phantom cash)
        ledger.register_sleeve(
            "swing", "deterministic", Decimal("1000"), session_date=TRADE_DATE, short_hold=False
        )
        sb = OrderSpec(
            sleeve_id="swing",
            symbol="IWM",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("5"),
            limit_price=Decimal("200"),
            signal_id="sb",
        )
        r_sb, _ = ledger.reserve_order(sb, Decimal("200"), as_of=NOW)
        ledger.record_order_update(
            r_sb.model_copy(
                update={
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("5"),
                    "filled_avg_price": Decimal("200"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        ss = OrderSpec(
            sleeve_id="swing",
            symbol="IWM",
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            qty=Decimal("5"),
            limit_price=Decimal("200"),
            signal_id="ss",
        )
        r_ss, _ = ledger.reserve_order(ss, Decimal("200"), as_of=NOW)
        ledger.record_order_update(
            r_ss.model_copy(
                update={
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("5"),
                    "filled_avg_price": Decimal("200"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        sb2 = OrderSpec(
            sleeve_id="swing",
            symbol="EFA",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("3"),
            limit_price=Decimal("100"),
            signal_id="sb2",
        )
        r_sb2, _ = ledger.reserve_order(
            sb2, Decimal("100"), as_of=NOW, allow_unsettled_buy=True
        )
        ledger.record_order_update(
            r_sb2.model_copy(
                update={
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("3"),
                    "filled_avg_price": Decimal("100"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        assert ledger.get_sleeve("swing").settled_cash == Decimal("0")
        assert ledger.unsettled_cash_total("swing") == Decimal("700")


def test_ledger_disjoint_tickers_and_open_reserved_notional_exposure(tmp_path: Path) -> None:
    db = tmp_path / "disjoint.sqlite3"
    with VirtualSleeveLedger(db) as ledger:
        ledger.register_sleeve(
            "a",
            "deterministic",
            Decimal("20000"),
            session_date=TRADE_DATE,
            max_gross_exposure=Decimal("10000"),
        )
        ledger.register_sleeve(
            "b",
            "pure_ai",
            Decimal("20000"),
            session_date=TRADE_DATE,
            max_gross_exposure=Decimal("10000"),
        )
        ord_a1 = OrderSpec(
            sleeve_id="a",
            symbol="VTI",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("20"),
            limit_price=Decimal("300"),  # $6,000 reserved
            signal_id="a1",
        )
        rec_a1, _ = ledger.reserve_order(ord_a1, Decimal("300"), as_of=NOW)
        assert ledger.reserved_buy_notional("a") == Decimal("6000")

        # Disjoint-ticker enforcement against open order
        ord_b = OrderSpec(
            sleeve_id="b",
            symbol="VTI",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("300"),
            signal_id="b1",
        )
        with pytest.raises(DisjointTickerError):
            ledger.reserve_order(ord_b, Decimal("300"), as_of=NOW)

        # Open reserved notional ($6,000) + burst ($5,000) > max_gross_exposure ($10,000)
        ord_a2 = OrderSpec(
            sleeve_id="a",
            symbol="VXUS",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("50"),
            limit_price=Decimal("100"),  # $5,000
            signal_id="a2",
        )
        with pytest.raises(ExposureLimitError):
            ledger.reserve_order(ord_a2, Decimal("100"), as_of=NOW)

        # Partial fill of 10 shares @ $300 leaves $3,000 reserved + $3,000 position = $6,000
        ledger.record_order_update(
            rec_a1.model_copy(
                update={
                    "state": OrderState.PARTIALLY_FILLED,
                    "filled_qty": Decimal("10"),
                    "filled_avg_price": Decimal("300"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        assert ledger.reserved_buy_notional("a") == Decimal("3000")
        assert ledger.get_sleeve("a").settled_cash == Decimal("17000")
        # Still blocks $5,000 burst because $3,000 position + $3,000 reserved + $5,000 = $11,000
        with pytest.raises(ExposureLimitError):
            ledger.reserve_order(ord_a2, Decimal("100"), as_of=NOW)


def test_pending_approval_halts_dependent_legs_without_resubmit(tmp_path: Path) -> None:
    db = tmp_path / "approval.sqlite3"
    with VirtualSleeveLedger(db) as ledger:
        ledger.register_sleeve(
            "rh", "deterministic", Decimal("10000"), session_date=TRADE_DATE
        )
        parent = OrderSpec(
            sleeve_id="rh",
            symbol="GLD",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("5"),
            limit_price=Decimal("200"),
            signal_id="p1",
        )
        rec, created = ledger.reserve_order(parent, Decimal("200"), as_of=NOW)
        assert created
        ledger.record_order_update(
            rec.model_copy(
                update={
                    "broker_order_id": "rh-pending-1",
                    "state": OrderState.PENDING_APPROVAL,
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        assert ledger.has_pending_approval("rh", "GLD")

        # Re-presenting the same intent returns existing PENDING_APPROVAL without resubmit
        again, created_again = ledger.reserve_order(parent, Decimal("200"), as_of=NOW)
        assert not created_again
        assert again.state == OrderState.PENDING_APPROVAL

        # Dependent leg on different symbol blocked
        child_other = OrderSpec(
            sleeve_id="rh",
            symbol="IEF",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("100"),
            signal_id="c1",
            client_order_id="child-1",
        )
        with pytest.raises(PendingApprovalBlockedError, match="pending_approval"):
            ledger.reserve_order(
                child_other, Decimal("100"), as_of=NOW, depends_on=parent.client_order_id
            )

        # New order on same symbol blocked
        same_sym = OrderSpec(
            sleeve_id="rh",
            symbol="GLD",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("200"),
            signal_id="p2",
        )
        with pytest.raises(PendingApprovalBlockedError, match="awaiting approval"):
            ledger.reserve_order(same_sym, Decimal("200"), as_of=NOW)


def test_robinhood_dedup_on_timeout_and_no_401_spin_retry() -> None:
    async def run() -> None:
        caller = FakeMcpToolCaller()
        rh = RobinhoodMcpAdapter(caller, now_fn=lambda: NOW, dedup_window_seconds=120)
        spec = OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("2"),
            limit_price=Decimal("500"),
            signal_id="timeout-1",
        )

        place_calls = 0

        def timeout_after_accept(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal place_calls
            place_calls += 1
            caller.open_orders = [
                {
                    "broker_order_id": "rh-ghost-1",
                    "client_order_id": "different-id-from-broker",
                    "symbol": args["symbol"],
                    "side": args["side"],
                    "order_type": args["order_type"],
                    "qty": args["qty"],
                    "limit_price": args["limit_price"],
                    "state": "open",
                    "submitted_at": (NOW - timedelta(seconds=10)).isoformat(),
                    "updated_at": NOW.isoformat(),
                }
            ]
            raise TimeoutError("read timed out")

        caller.place_order_behavior = timeout_after_accept
        deduped = await rh.submit_order(spec)
        assert deduped.broker_order_id == "rh-ghost-1"
        assert place_calls == 1  # Dedup caught it; NEVER retried!

        # 401/auth error latches immediately with zero spin-retry
        auth_calls = 0

        def raise_auth(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal auth_calls
            auth_calls += 1
            raise BrokerAuthError("401 unauthorized")

        caller.place_order_behavior = raise_auth
        with pytest.raises(BrokerAuthError):
            await rh.submit_order(spec)
        with pytest.raises(BrokerAuthError, match="latched"):
            await rh.get_account()
        assert auth_calls == 1

        # Alpaca also latches on 401 without spin-retry
        alp_counter: list[int] = []
        alp = AlpacaPaperAdapter(
            api_key="k",
            api_secret="s",
            client=_alpaca_mock_client(_tight_rth_quote(), status_override=401,
                                       auth_counter=alp_counter),
        )
        with pytest.raises(BrokerAuthError):
            await alp.get_account()
        with pytest.raises(BrokerAuthError, match="latched"):
            await alp.get_positions()
        assert len(alp_counter) == 1

    asyncio.run(run())


def test_kill_switch_cancel_before_revoke_ordering(tmp_path: Path) -> None:
    async def run() -> None:
        token_path = tmp_path / "tokens.json"
        # Simple reversible XOR cipher hook test
        storage = FileTokenStorage(
            token_path,
            encrypt_fn=lambda b: bytes(x ^ 0x5A for x in b),
            decrypt_fn=lambda b: bytes(x ^ 0x5A for x in b),
        )
        await storage.set_tokens(OAuthToken(access_token="secret-tok", token_type="Bearer"))
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
        assert (await storage.get_tokens()) is not None
        assert b"secret-tok" not in token_path.read_bytes()

        # Insecure permissions rejected
        os.chmod(token_path, 0o644)
        with pytest.raises(BrokerAuthError, match="Insecure"):
            await storage.get_tokens()
        os.chmod(token_path, 0o600)

        # Case 1: Happy path (GLOBAL_HALT -> cancel_all -> verified empty -> revoke)
        db1 = tmp_path / "ks1.sqlite3"
        with VirtualSleeveLedger(db1) as ledger:
            caller = FakeMcpToolCaller()
            caller.ledger_ref = ledger
            caller.open_orders = [{"broker_order_id": "o1", "symbol": "SPY", "side": "buy",
                                   "order_type": "limit", "qty": "1", "state": "open"}]
            revoked = False

            async def revoke() -> bool:
                nonlocal revoked
                assert ledger.is_global_halt()
                assert caller.open_orders == []
                caller.event_log.append("revoke_oauth")
                revoked = True
                return True

            rh = RobinhoodMcpAdapter(
                caller, ledger=ledger, token_storage=storage, revoke_oauth_fn=revoke,
                now_fn=lambda: NOW,
            )
            res = await rh.trigger_kill_switch("emergency")
            assert res.oauth_revoked is True
            assert revoked is True
            assert res.steps == [
                "global_halt_latched",
                "cancel_all_orders",
                "open_orders_verified_empty",
                "oauth_revoked",
                "local_tokens_wiped",
            ]
            assert caller.event_log == [
                "cancel_all_orders_after_halt",
                "get_open_orders",
                "revoke_oauth",
            ]
            assert not token_path.exists()

        # Case 2: Cancel fails -> refuse to revoke!
        db2 = tmp_path / "ks2.sqlite3"
        with VirtualSleeveLedger(db2) as ledger:
            caller = FakeMcpToolCaller()
            caller.ledger_ref = ledger
            revoke_called = False

            async def revoke_fail() -> bool:
                nonlocal revoke_called
                revoke_called = True
                return True

            def boom() -> dict[str, Any]:
                raise RuntimeError("cancel endpoint down")

            caller.cancel_all_behavior = boom
            rh = RobinhoodMcpAdapter(
                caller, ledger=ledger, revoke_oauth_fn=revoke_fail, now_fn=lambda: NOW
            )
            with pytest.raises(KillSwitchError, match="Refusing to revoke"):
                await rh.trigger_kill_switch("boom")
            assert ledger.is_global_halt()
            assert revoke_called is False

            # Case 3: Forced revoke alerts CRITICAL before revoking
            res_forced = await rh.trigger_kill_switch("boom", force_revoke_on_cancel_failure=True)
            assert res_forced.forced_revoke_alert is True
            assert revoke_called is True
            alerts = ledger.audit_entries("KILL_SWITCH_FORCED_REVOKE_ALERT")
            assert alerts and alerts[0]["payload"]["severity"] == "CRITICAL"

        # Case 4: Open order book still non-empty after cancel -> refuse to revoke!
        db3 = tmp_path / "ks3.sqlite3"
        with VirtualSleeveLedger(db3) as ledger:
            caller = FakeMcpToolCaller()
            caller.ledger_ref = ledger
            caller.open_orders = [{"broker_order_id": "stuck-1", "symbol": "SPY", "side": "buy",
                                   "order_type": "limit", "qty": "1", "state": "open"}]
            caller.cancel_all_behavior = lambda: {"orders": []}  # did not clear open_orders
            revoke_called = False

            async def revoke_never() -> bool:
                nonlocal revoke_called
                revoke_called = True
                return True

            rh = RobinhoodMcpAdapter(
                caller, ledger=ledger, revoke_oauth_fn=revoke_never, now_fn=lambda: NOW
            )
            with pytest.raises(KillSwitchError, match="stuck-1"):
                await rh.trigger_kill_switch("stuck")
            assert revoke_called is False

    asyncio.run(run())


def test_robinhood_probe_redaction_and_needs_user_auth() -> None:
    async def run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/mcp/trading" and request.method == "GET":
                return httpx.Response(405, headers={"Allow": "POST", "Set-Cookie": "sid=SECRET123"})
            if path == "/mcp/trading" and request.method == "POST":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Bearer resource_metadata='
                            '"https://agent.robinhood.com/.well-known/oauth-protected-resource/mcp/trading"'
                        ),
                        "Authorization": "Bearer TOPSECRET",
                    },
                    text="authentication required",
                )
            if "oauth-protected-resource" in path:
                return httpx.Response(
                    200,
                    json={
                        "resource": "https://agent.robinhood.com/mcp/trading",
                        "authorization_servers": ["https://agent.robinhood.com/mcp/trading"],
                        "scopes_supported": ["internal"],
                    },
                )
            if "oauth-authorization-server" in path:
                return httpx.Response(
                    200,
                    json={
                        "issuer": "https://agent.robinhood.com/mcp/trading",
                        "authorization_endpoint": "https://robinhood.com/oauth",
                        "token_endpoint": "https://api.robinhood.com/oauth2/token/",
                        "registration_endpoint": "https://agent.robinhood.com/oauth/trading/register",
                        "grant_types_supported": ["authorization_code", "refresh_token"],
                        "code_challenge_methods_supported": ["S256"],
                        "token_endpoint_auth_methods_supported": ["none"],
                    },
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            report = await probe_robinhood_mcp(client=client)

        dumped = json.dumps(report)
        assert "SECRET123" not in dumped
        assert "TOPSECRET" not in dumped
        assert report["auth_status"] == "NEEDS_USER_AUTH"
        assert report["capabilities"]["dynamic_client_registration_supported"] is True
        assert report["capabilities"]["refresh_token_supported"] is True
        assert report["capabilities"]["pkce_s256_supported"] is True
        assert report["capabilities"]["revocation_endpoint_advertised"] is False
        assert report["user_auth_steps"]

        clean = redact_headers({"Set-Cookie": "a=b", "X-Custom": "Bearer abc.def"})
        assert clean["Set-Cookie"] == "<REDACTED>"
        assert clean["X-Custom"] == "Bearer <REDACTED>"

        # Network error graceful handling
        def fail_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as bad_client:
            unreachable = await probe_robinhood_mcp(client=bad_client)
        assert unreachable["auth_status"] == "UNREACHABLE"

    asyncio.run(run())


def test_alpaca_env_probe_never_exposes_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "PKTESTSECRETKEY99")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "SUPERSECRETVAL88")
    info = probe_alpaca_paper_env()
    dumped = json.dumps(info)
    assert info["configured"] is True
    assert info["key_env_present"] == "APCA_API_KEY_ID"
    assert "PKTESTSECRETKEY99" not in dumped
    assert "SUPERSECRETVAL88" not in dumped


def test_paper_runner_three_paradigms_and_fail_closed_veto(tmp_path: Path) -> None:
    class StubBroker:
        def __init__(self) -> None:
            self.submitted: list[OrderSpec] = []
            self.approval_symbols: set[str] = {"GLD"}
            self.timeout_symbols: set[str] = set()

        async def get_account(self) -> AccountSnapshot:
            return AccountSnapshot(
                account_id="stub",
                equity=Decimal("30000"),
                cash=Decimal("30000"),
                buying_power=Decimal("30000"),
                as_of=NOW,
            )

        async def get_positions(self) -> list[Position]:
            return []

        async def get_open_orders(self) -> list[OrderRecord]:
            return []

        async def get_latest_quote(self, symbol: str) -> Quote:
            return _tight_rth_quote(symbol)

        async def submit_order(self, spec: OrderSpec) -> OrderRecord:
            self.submitted.append(spec)
            if spec.symbol in self.timeout_symbols:
                raise BrokerTimeoutError("timeout")
            state = (
                OrderState.PENDING_APPROVAL
                if spec.symbol in self.approval_symbols
                else OrderState.FILLED
            )
            return OrderRecord(
                client_order_id=spec.client_order_id,
                broker_order_id=f"b-{len(self.submitted)}",
                sleeve_id=spec.sleeve_id,
                symbol=spec.symbol,
                side=spec.side,
                order_type=spec.order_type,
                qty=spec.qty,
                limit_price=spec.limit_price,
                state=state,
                filled_qty=(
                    Decimal("0") if state != OrderState.FILLED else (spec.qty or Decimal("0"))
                ),
                filled_avg_price=spec.limit_price if state == OrderState.FILLED else None,
                submitted_at=NOW,
                updated_at=NOW,
            )

        async def cancel_order(self, broker_order_id: str) -> OrderRecord:
            raise NotImplementedError

        async def cancel_all_orders(self) -> list[OrderRecord]:
            return []

    class DetStrat:
        def __init__(self, sigs: list[SleeveSignal]) -> None:
            self.sigs = sigs

        async def generate_signals(
            self, sleeve_id: str, marks: dict[str, Decimal], session_date: date
        ) -> list[SleeveSignal]:
            return self.sigs

    class FailingVeto:
        def __init__(self) -> None:
            self.calls = 0

        async def should_allow_entry(
            self, signal: SleeveSignal, context: dict[str, Any]
        ) -> bool:
            self.calls += 1
            raise RuntimeError("LLM down")

    class StubPureAi:
        async def decide(
            self, sleeve_id: str, marks: dict[str, Decimal], session_date: date
        ) -> list[SleeveSignal]:
            return [
                SleeveSignal(
                    sleeve_id=sleeve_id,
                    symbol="GLD",
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    qty=Decimal("2"),
                    limit_price=Decimal("200"),
                    signal_id="ai-1",
                )
            ]

    async def run() -> None:
        db = tmp_path / "runner.sqlite3"
        broker = StubBroker()
        veto = FailingVeto()
        with VirtualSleeveLedger(db) as ledger:
            runner = PaperRunner(
                ledger,
                broker,
                [
                    PaperSleeveConfig(
                        sleeve_id="det",
                        paradigm=Paradigm.DETERMINISTIC,
                        allocated_cash=Decimal("10000"),
                        strategy=DetStrat(
                            [
                                SleeveSignal(
                                    sleeve_id="det",
                                    symbol="SPY",
                                    side=OrderSide.BUY,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("2"),
                                    limit_price=Decimal("500"),
                                    signal_id="d1",
                                )
                            ]
                        ),
                    ),
                    PaperSleeveConfig(
                        sleeve_id="hyb",
                        paradigm=Paradigm.HYBRID_AI_VETO,
                        allocated_cash=Decimal("10000"),
                        strategy=DetStrat(
                            [
                                SleeveSignal(
                                    sleeve_id="hyb",
                                    symbol="QQQ",
                                    side=OrderSide.BUY,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("1"),
                                    limit_price=Decimal("400"),
                                    signal_id="h-entry",
                                ),
                                SleeveSignal(
                                    sleeve_id="hyb",
                                    symbol="IWM",
                                    side=OrderSide.SELL,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("1"),
                                    limit_price=Decimal("200"),
                                    is_exit_or_stop=True,
                                    signal_id="h-stop",
                                ),
                            ]
                        ),
                        veto_client=veto,
                    ),
                    PaperSleeveConfig(
                        sleeve_id="ai",
                        paradigm=Paradigm.PURE_AI,
                        allocated_cash=Decimal("10000"),
                        ai_client=StubPureAi(),
                    ),
                ],
                initial_session_date=TRADE_DATE,
            )
            # Pre-seed 1 IWM share in hyb so stop SELL executes cleanly
            buy_iwm = OrderSpec(
                sleeve_id="hyb",
                symbol="IWM",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                qty=Decimal("1"),
                limit_price=Decimal("200"),
                signal_id="seed",
            )
            r_seed, _ = ledger.reserve_order(buy_iwm, Decimal("200"), as_of=NOW)
            ledger.record_order_update(
                r_seed.model_copy(
                    update={
                        "state": OrderState.FILLED,
                        "filled_qty": Decimal("1"),
                        "filled_avg_price": Decimal("200"),
                        "updated_at": NOW,
                    }
                ),
                trade_date=TRADE_DATE,
            )

            report = await runner.run_cycle(
                session_date=TRADE_DATE,
                as_of=NOW,
                marks={"SPY": Decimal("500"), "IWM": Decimal("200"), "GLD": Decimal("200")},
            )
            # Entry QQQ vetoed fail-closed; stop IWM NEVER called LLM (only 1 call for QQQ)
            assert veto.calls == 1
            assert any("hyb:QQQ:error" in s for s in report.skipped_veto)
            submitted_syms = {o.symbol for o in report.submitted}
            assert submitted_syms == {"SPY", "IWM", "GLD"}
            assert ledger.has_pending_approval("ai", "GLD")

            # Second cycle does NOT resubmit ai/GLD
            report2 = await runner.run_cycle(
                session_date=TRADE_DATE,
                as_of=NOW + timedelta(minutes=1),
                marks={"SPY": Decimal("500"), "IWM": Decimal("200"), "GLD": Decimal("200")},
            )
            assert all(o.symbol != "GLD" for o in report2.submitted)
            assert any("duplicate_pending_approval" in b for b in report2.blocked)

    asyncio.run(run())


def test_cli_probe_writes_json_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_probe() -> dict[str, Any]:
        return {
            "auth_status": "NEEDS_USER_AUTH",
            "capabilities": {"dynamic_client_registration_supported": True},
        }

    monkeypatch.setattr("drift_v2.brokers.cli.probe_robinhood_mcp", fake_probe)
    monkeypatch.setattr(
        "drift_v2.brokers.cli.probe_alpaca_paper_env",
        lambda: {"configured": False, "status": "NOT_CONFIGURED"},
    )
    out = tmp_path / "probe.json"
    code = cli_main(["probe", "--output", str(out)])
    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["robinhood_mcp"]["auth_status"] == "NEEDS_USER_AUTH"
    assert data["alpaca_paper"]["status"] == "NOT_CONFIGURED"


def test_ledger_order_update_guards_and_overdraft_alert(tmp_path: Path) -> None:
    db = tmp_path / "guards.sqlite3"
    with VirtualSleeveLedger(db) as ledger:
        ledger.register_sleeve(
            "s1", "deterministic", Decimal("1000"), session_date=TRADE_DATE
        )
        buy = OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("2"),
            limit_price=Decimal("500"),
            signal_id="g1",
        )
        res, _ = ledger.reserve_order(buy, Decimal("500"), as_of=NOW)

        # (1b) Reject fill with delta_qty > 0 and missing filled_avg_price
        with pytest.raises(LedgerRejectionError, match="missing filled_avg_price"):
            ledger.record_order_update(
                res.model_copy(
                    update={
                        "state": OrderState.PARTIALLY_FILLED,
                        "filled_qty": Decimal("1"),
                        "filled_avg_price": None,
                        "updated_at": NOW,
                    }
                ),
                trade_date=TRADE_DATE,
            )
        persisted = ledger.get_order(buy.client_order_id)
        assert persisted is not None and persisted.filled_qty == Decimal("0")
        assert ledger.audit_entries("ORDER_FILL_MISSING_AVG_PRICE")

        # Valid partial fill then full fill exceeding cash (slippage overdraft)
        ledger.record_order_update(
            res.model_copy(
                update={
                    "state": OrderState.PARTIALLY_FILLED,
                    "filled_qty": Decimal("1"),
                    "filled_avg_price": Decimal("500"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )

        # (1a) Reject non-monotonic filled_qty decrement
        with pytest.raises(LedgerRejectionError, match="Non-monotonic"):
            ledger.record_order_update(
                res.model_copy(
                    update={
                        "state": OrderState.PARTIALLY_FILLED,
                        "filled_qty": Decimal("0"),
                        "filled_avg_price": Decimal("500"),
                        "updated_at": NOW,
                    }
                ),
                trade_date=TRADE_DATE,
            )
        assert ledger.audit_entries("ORDER_FILL_REGRESSION_REJECTED")

        # (2) Slippage fill costs $1050 total vs $1000 cash -> -$50 settled_cash + alert
        ledger.record_order_update(
            res.model_copy(
                update={
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("2"),
                    "filled_avg_price": Decimal("525"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )
        assert ledger.get_sleeve("s1").settled_cash == Decimal("-50")
        alerts = ledger.audit_entries("CASH_OVERDRAFT_ALERT")
        assert alerts and alerts[0]["payload"]["overdraft"] == "50"

        # Exact terminal replay is idempotent no-op
        ledger.record_order_update(
            res.model_copy(
                update={
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("2"),
                    "filled_avg_price": Decimal("525"),
                    "updated_at": NOW,
                }
            ),
            trade_date=TRADE_DATE,
        )

        # (1a) Reject terminal state regression FILLED -> OPEN
        with pytest.raises(LedgerRejectionError, match="terminal order"):
            ledger.record_order_update(
                res.model_copy(
                    update={
                        "state": OrderState.OPEN,
                        "filled_qty": Decimal("2"),
                        "filled_avg_price": Decimal("525"),
                        "updated_at": NOW,
                    }
                ),
                trade_date=TRADE_DATE,
            )
        assert ledger.audit_entries("ORDER_TERMINAL_REGRESSION_REJECTED")


def test_paper_runner_handles_quote_and_submit_broker_errors(tmp_path: Path) -> None:
    class FlakyBroker:
        async def get_account(self) -> AccountSnapshot:
            return AccountSnapshot(
                account_id="stub",
                equity=Decimal("20000"),
                cash=Decimal("20000"),
                buying_power=Decimal("20000"),
                as_of=NOW,
            )

        async def get_positions(self) -> list[Position]:
            return []

        async def get_open_orders(self) -> list[OrderRecord]:
            return []

        async def get_latest_quote(self, symbol: str) -> Quote:
            if symbol == "QTME":
                raise BrokerTimeoutError("quote timeout")
            if symbol == "QERR":
                raise BrokerError("quote 503")
            return _tight_rth_quote(symbol)

        async def submit_order(self, spec: OrderSpec) -> OrderRecord:
            if spec.symbol == "BERR":
                raise BrokerError("500 internal error")
            return OrderRecord(
                client_order_id=spec.client_order_id,
                broker_order_id="ok-1",
                sleeve_id=spec.sleeve_id,
                symbol=spec.symbol,
                side=spec.side,
                order_type=spec.order_type,
                qty=spec.qty,
                limit_price=spec.limit_price,
                state=OrderState.FILLED,
                filled_qty=spec.qty or Decimal("0"),
                filled_avg_price=spec.limit_price,
                submitted_at=NOW,
                updated_at=NOW,
            )

        async def cancel_order(self, broker_order_id: str) -> OrderRecord:
            raise NotImplementedError

        async def cancel_all_orders(self) -> list[OrderRecord]:
            return []

    class MultiStrat:
        def __init__(self, sigs: list[SleeveSignal]) -> None:
            self._sigs = sigs

        async def generate_signals(
            self, sleeve_id: str, marks: dict[str, Decimal], session_date: date
        ) -> list[SleeveSignal]:
            return self._sigs

    async def run() -> None:
        db = tmp_path / "flaky.sqlite3"
        with VirtualSleeveLedger(db) as ledger:
            runner = PaperRunner(
                ledger,
                FlakyBroker(),
                [
                    PaperSleeveConfig(
                        sleeve_id="s1",
                        paradigm=Paradigm.DETERMINISTIC,
                        allocated_cash=Decimal("10000"),
                        strategy=MultiStrat(
                            [
                                SleeveSignal(
                                    sleeve_id="s1",
                                    symbol="QTME",
                                    side=OrderSide.BUY,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("1"),
                                    limit_price=Decimal("100"),
                                    signal_id="q1",
                                ),
                                SleeveSignal(
                                    sleeve_id="s1",
                                    symbol="QERR",
                                    side=OrderSide.BUY,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("1"),
                                    limit_price=Decimal("100"),
                                    signal_id="q2",
                                ),
                                SleeveSignal(
                                    sleeve_id="s1",
                                    symbol="BERR",
                                    side=OrderSide.BUY,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("1"),
                                    limit_price=Decimal("500"),
                                    signal_id="b1",
                                ),
                            ]
                        ),
                    ),
                    PaperSleeveConfig(
                        sleeve_id="s2",
                        paradigm=Paradigm.DETERMINISTIC,
                        allocated_cash=Decimal("10000"),
                        strategy=MultiStrat(
                            [
                                SleeveSignal(
                                    sleeve_id="s2",
                                    symbol="SPY",
                                    side=OrderSide.BUY,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("1"),
                                    limit_price=Decimal("500"),
                                    signal_id="ok1",
                                )
                            ]
                        ),
                    ),
                ],
                initial_session_date=TRADE_DATE,
            )
            report = await runner.run_cycle(session_date=TRADE_DATE, as_of=NOW, marks={})
            assert not report.halted
            assert any("quote_timeout" in e for e in report.errors)
            assert any("quote_error" in e for e in report.errors)
            assert any("broker_error" in e for e in report.errors)
            # s2 still executed cleanly after s1's BrokerError!
            assert [o.symbol for o in report.submitted] == ["SPY"]
            # BERR order transitioned to UNKNOWN (not stuck in pending_new)
            berr_spec = OrderSpec(
                sleeve_id="s1",
                symbol="BERR",
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                qty=Decimal("1"),
                limit_price=Decimal("500"),
                signal_id="b1",
            )
            berr_rec = ledger.get_order(berr_spec.client_order_id)
            assert berr_rec is not None and berr_rec.state == OrderState.UNKNOWN
            assert ledger.reserved_buy_notional("s1") == Decimal("500")
            assert ledger.audit_entries("ORDER_SUBMIT_ERROR_NEEDS_RECONCILE")

            # Quote auth error halts cleanly
            class QuoteAuthBroker(FlakyBroker):
                async def get_latest_quote(self, symbol: str) -> Quote:
                    raise BrokerAuthError("401 on quote")

            runner2 = PaperRunner(
                ledger,
                QuoteAuthBroker(),
                [
                    PaperSleeveConfig(
                        sleeve_id="s2",
                        paradigm=Paradigm.DETERMINISTIC,
                        allocated_cash=Decimal("10000"),
                        strategy=MultiStrat(
                            [
                                SleeveSignal(
                                    sleeve_id="s2",
                                    symbol="QQQ",
                                    side=OrderSide.BUY,
                                    order_type=OrderType.LIMIT,
                                    qty=Decimal("1"),
                                    limit_price=Decimal("400"),
                                    signal_id="qa1",
                                )
                            ]
                        ),
                    )
                ],
                initial_session_date=TRADE_DATE,
            )
            report2 = await runner2.run_cycle(session_date=TRADE_DATE, as_of=NOW, marks={})
            assert report2.halted is True
            assert any("auth_error" in e for e in report2.errors)

    asyncio.run(run())


def test_robinhood_naive_dt_dedup_and_zero_decimal_fallback() -> None:
    spec = OrderSpec(
        sleeve_id="s1",
        symbol="SPY",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        qty=Decimal("2"),
        limit_price=Decimal("500"),
        signal_id="nd1",
    )
    naive_order = OrderRecord(
        client_order_id="other",
        broker_order_id="rh-n1",
        symbol="SPY",
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        qty=Decimal("2"),
        limit_price=Decimal("500"),
        state=OrderState.OPEN,
        submitted_at=datetime(2026, 12, 18, 14, 59, 30),  # naive UTC
        updated_at=datetime(2026, 12, 18, 14, 59, 30),
    )
    matched = find_duplicate_open_order(spec, [naive_order], now=NOW, window_seconds=120)
    assert matched is not None and matched.broker_order_id == "rh-n1"

    rh = RobinhoodMcpAdapter(FakeMcpToolCaller(), now_fn=lambda: NOW)
    rec = rh._to_order_record({"qty": "0", "state": "open"}, fallback_spec=spec)
    assert rec.qty == Decimal("0")


def test_robinhood_ref_id_idempotency_and_tax_lots_validation() -> None:
    # ref_id > 256 UTF-8 bytes rejected
    with pytest.raises(ValueError, match="256"):
        OrderSpec(
            sleeve_id="s1",
            symbol="SPY",
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("500"),
            ref_id="x" * 257,
        )

    valid_sell = OrderSpec(
        sleeve_id="s1",
        symbol="SPY",
        side=OrderSide.SELL,
        order_type=OrderType.LIMIT,
        qty=Decimal("5"),
        limit_price=Decimal("500"),
        ref_id="stable-ref-123",
        market_hours="regular_hours",
        tax_lots=(
            TaxLotSelection(open_lot_id="lot-a", quantity=Decimal("2")),
            TaxLotSelection(open_lot_id="lot-b", quantity=Decimal("3")),
        ),
    )
    validate_tax_lots(valid_sell)

    # Reject buy, fractional, dollar_amount/notional, stop_market, stop_limit,
    # all_day_hours, extended_hours, >30 lots, sum mismatch, duplicate lot ID
    one_lot = (TaxLotSelection(open_lot_id="lot-1", quantity=Decimal("2")),)
    bad_specs = [
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("2"), limit_price=Decimal("500"), tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.MARKET,
            qty=Decimal("2.5"), tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.MARKET,
            notional=Decimal("500"), tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.STOP_MARKET,
            qty=Decimal("2"), tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.STOP_LIMIT,
            qty=Decimal("2"), limit_price=Decimal("490"), tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.LIMIT,
            qty=Decimal("2"), limit_price=Decimal("500"), market_hours="all_day_hours",
            tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.LIMIT,
            qty=Decimal("2"), limit_price=Decimal("500"), market_hours="extended_hours",
            tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.LIMIT,
            qty=Decimal("31"), limit_price=Decimal("500"),
            tax_lots=tuple(
                TaxLotSelection(open_lot_id=f"lot-{i}", quantity=Decimal("1")) for i in range(31)
            ),
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.LIMIT,
            qty=Decimal("3"), limit_price=Decimal("500"), tax_lots=one_lot,
        ),
        OrderSpec(
            sleeve_id="s1", symbol="SPY", side=OrderSide.SELL, order_type=OrderType.LIMIT,
            qty=Decimal("4"), limit_price=Decimal("500"),
            tax_lots=(
                TaxLotSelection(open_lot_id="dup", quantity=Decimal("2")),
                TaxLotSelection(open_lot_id="dup", quantity=Decimal("2")),
            ),
        ),
    ]
    for bad in bad_specs:
        with pytest.raises(OrderConstraintError):
            validate_tax_lots(bad)

    async def run() -> None:
        caller = FakeMcpToolCaller()
        seen_ref_ids: list[str] = []
        attempts = 0

        def flaky_place(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal attempts
            attempts += 1
            seen_ref_ids.append(str(args["ref_id"]))
            assert args["time_in_force"] == "gfd"
            assert args["market_hours"] == "regular_hours"
            assert args["tax_lots"] == [
                {"open_lot_id": "lot-a", "quantity": "2"},
                {"open_lot_id": "lot-b", "quantity": "3"},
            ]
            if attempts == 1:
                raise TimeoutError("transient timeout")
            return {
                "broker_order_id": "rh-lot-1",
                "client_order_id": args["client_order_id"],
                "ref_id": args["ref_id"],
                "symbol": args["symbol"],
                "side": args["side"],
                "order_type": args["order_type"],
                "qty": args["qty"],
                "limit_price": args["limit_price"],
                "time_in_force": "gfd",
                "state": "open",
            }

        caller.place_order_behavior = flaky_place
        rh = RobinhoodMcpAdapter(caller, now_fn=lambda: NOW, max_retries_after_dedup=1)
        rec = await rh.submit_order(valid_sell)
        assert rec.broker_order_id == "rh-lot-1"
        assert rec.time_in_force == TimeInForce.DAY
        assert rec.message is None
        assert seen_ref_ids == ["stable-ref-123", "stable-ref-123"]

    asyncio.run(run())


def test_ledger_limited_margin_vs_cash_gfv_and_migration(tmp_path: Path) -> None:
    import sqlite3

    # Verify idempotent ALTER TABLE migration for legacy sleeves table without column
    legacy_db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE sleeves (
            sleeve_id TEXT PRIMARY KEY,
            paradigm TEXT NOT NULL,
            peak_nav TEXT NOT NULL,
            session_start_nav TEXT NOT NULL,
            session_date TEXT NOT NULL,
            allocated_cash TEXT NOT NULL,
            settled_cash TEXT NOT NULL,
            status TEXT NOT NULL,
            short_hold INTEGER NOT NULL DEFAULT 0,
            max_drawdown_pct TEXT NOT NULL DEFAULT '0.15',
            max_daily_loss_pct TEXT NOT NULL DEFAULT '0.03',
            max_gross_exposure TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    with VirtualSleeveLedger(legacy_db) as ledger:
        for sid, acct_type in (("cash_s", "cash"), ("lm_s", "limited_margin")):
            ledger.register_sleeve(
                sid,
                "deterministic",
                Decimal("1000"),
                session_date=TRADE_DATE,
                short_hold=True,
                account_trading_type=acct_type,  # type: ignore[arg-type]
            )
            sym = "SPY" if sid == "cash_s" else "QQQ"
            buy = OrderSpec(
                sleeve_id=sid, symbol=sym, side=OrderSide.BUY, order_type=OrderType.LIMIT,
                qty=Decimal("2"), limit_price=Decimal("500"), signal_id=f"{sid}-b",
            )
            rb, _ = ledger.reserve_order(buy, Decimal("500"), as_of=NOW)
            ledger.record_order_update(
                rb.model_copy(
                    update={
                        "state": OrderState.FILLED,
                        "filled_qty": Decimal("2"),
                        "filled_avg_price": Decimal("500"),
                        "updated_at": NOW,
                    }
                ),
                trade_date=TRADE_DATE,
            )
            sell = OrderSpec(
                sleeve_id=sid, symbol=sym, side=OrderSide.SELL, order_type=OrderType.LIMIT,
                qty=Decimal("2"), limit_price=Decimal("500"), signal_id=f"{sid}-s",
            )
            rs, _ = ledger.reserve_order(sell, Decimal("500"), as_of=NOW)
            ledger.record_order_update(
                rs.model_copy(
                    update={
                        "state": OrderState.FILLED,
                        "filled_qty": Decimal("2"),
                        "filled_avg_price": Decimal("500"),
                        "updated_at": NOW,
                    }
                ),
                trade_date=TRADE_DATE,
            )

        # cash sleeve retains strict T+1 GFV blocking
        cash_rebuy = OrderSpec(
            sleeve_id="cash_s", symbol="IWM", side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("2"), limit_price=Decimal("200"), signal_id="cr1",
        )
        with pytest.raises(GFVRiskError):
            ledger.reserve_order(cash_rebuy, Decimal("200"), as_of=NOW, allow_unsettled_buy=True)

        # limited_margin sleeve rotates unsettled proceeds without false GFV block
        lm_rebuy = OrderSpec(
            sleeve_id="lm_s", symbol="EFA", side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("2"), limit_price=Decimal("200"), signal_id="lr1",
        )
        _, ok = ledger.reserve_order(lm_rebuy, Decimal("200"), as_of=NOW)
        assert ok
        assert ledger.audit_entries("UNSETTLED_ROTATION_MARGIN_OK")

        # limited_margin still blocks buying beyond settled + unsettled total cash
        lm_over = OrderSpec(
            sleeve_id="lm_s", symbol="GLD", side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("5"), limit_price=Decimal("200"), signal_id="lr2",
        )
        with pytest.raises(LedgerRejectionError, match="Insufficient total cash"):
            ledger.reserve_order(lm_over, Decimal("200"), as_of=NOW)


def test_paper_cycle_dry_run_disjoint_and_execute_host_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verify_disjoint_universes(DEFAULT_SLEEVE_UNIVERSES)
    posted_orders: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v2/orders" and request.method == "POST":
            posted_orders.append(request.url.path)
            return httpx.Response(500, json={"message": "must never POST in dry-run"})
        if path == "/v2/account":
            return httpx.Response(
                200,
                json={
                    "id": "paper-test",
                    "equity": "100000.00",
                    "cash": "100000.00",
                    "buying_power": "200000.00",
                    "non_marginable_buying_power": "100000.00",
                    "currency": "USD",
                },
            )
        if path == "/v2/clock":
            return httpx.Response(
                200,
                json={
                    "is_open": False,
                    "timestamp": NOW.isoformat(),
                    "next_open": "2026-12-21T14:30:00+00:00",
                    "next_close": "2026-12-21T21:00:00+00:00",
                },
            )
        if path == "/v2/positions":
            return httpx.Response(200, json=[])
        if path == "/v2/orders" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path.endswith("/quotes/latest"):
            # Simulate closed-market empty quote -> triggers bar-close fallback
            return httpx.Response(200, json={"quote": {"bp": 0, "ap": 0, "t": NOW.isoformat()}})
        if path.endswith("/bars/latest"):
            return httpx.Response(200, json={"bar": {"c": 100.0, "t": NOW.isoformat()}})
        return httpx.Response(404)

    async def run() -> None:
        monkeypatch.delenv("APCA_API_BASE_URL", raising=False)
        db = tmp_path / "sleeves.sqlite"
        out = tmp_path / "dryrun.json"
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        adapter = AlpacaPaperAdapter(api_key="test-key", api_secret="test-secret", client=client)
        try:
            import numpy as np
            import pandas as pd

            dates = pd.bdate_range("2025-12-01", periods=260)
            arr = np.linspace(100.0, 120.0, 260)
            bars_override = {
                t: pd.DataFrame(
                    {
                        "Open": arr * 0.999,
                        "High": arr * 1.005,
                        "Low": arr * 0.995,
                        "Close": arr,
                        "Volume": np.full(260, 1_000_000.0),
                    },
                    index=dates,
                )
                for u in DEFAULT_SLEEVE_UNIVERSES
                for t in u.tickers
            }
            report = await run_paper_cycle(
                execute=False,
                db_path=db,
                output_path=out,
                research_output=tmp_path / "research.json",
                decisions_path=tmp_path / "missing_ai.json",
                adapter=adapter,
                bars_override=bars_override,
                allow_yfinance=False,
                now_override=NOW,
            )
            assert posted_orders == []
            assert report["mode"] == "dry_run"
            assert report["executed_orders"] == 0
            assert report["alpaca_paper"]["allocated_to_sleeves"] == "90000"
            assert report["alpaca_paper"]["unallocated_cash_buffer"] == "10000.00"
            assert report["reference_prices"]["VTI"]["source"] == "after_hours_reference"
            assert len(report["proposed_orders"]) >= 3
            assert all(
                o["status"] in ("READY_DRY_RUN", "SKIPPED_AI_VETO_FAIL_CLOSED")
                for o in report["proposed_orders"]
            )
            # Real WAL ledger has 3 initialized limited_margin sleeves and 0 polluted orders
            with VirtualSleeveLedger(db) as ledger:
                assert len(ledger.list_sleeves()) == 3
                assert all(
                    s.account_trading_type == "limited_margin" for s in ledger.list_sleeves()
                )
                assert ledger.list_open_orders() == []

            # --execute skips cleanly while market is closed
            closed_exec = await run_paper_cycle(
                execute=True,
                db_path=db,
                output_path=out,
                research_output=tmp_path / "research.json",
                decisions_path=tmp_path / "missing_ai.json",
                adapter=adapter,
                bars_override=bars_override,
                allow_yfinance=False,
                now_override=NOW,
            )
            assert closed_exec["status"] == "SKIPPED_MARKET_CLOSED"
            assert posted_orders == []
        finally:
            await adapter.aclose()

        # --execute strictly refuses live host in APCA_API_BASE_URL
        monkeypatch.setenv("APCA_API_BASE_URL", "https://api.alpaca.markets")
        with pytest.raises(ValueError, match="paper-api"):
            await run_paper_cycle(execute=True, db_path=db, output_path=out)

    asyncio.run(run())

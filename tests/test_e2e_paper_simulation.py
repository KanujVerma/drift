"""5-day deterministic E2E paper simulation: real SQLite WAL ledger + mock Alpaca Paper."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from drift_v2.backtest.live_signals import (
    compute_passive_core_plus_ibit_targets,
    compute_sector_momentum_targets,
)
from drift_v2.brokers.ai_providers import (
    DirectApiDecisionProvider,
    FileDecisionProvider,
    ProposedSleeveOrder,
    SleevePlanDecision,
    VetoClientAdapter,
    build_pure_ai_signals_from_plan,
    validate_ai_decisions_file,
)
from drift_v2.brokers.alpaca_paper import AlpacaPaperAdapter
from drift_v2.brokers.cli import (
    DET_CORE_TICKERS,
    HYBRID_SECTOR_UNIVERSE,
    HYBRID_TICKERS,
    PURE_AI_TICKERS,
    SLEEVE_ALLOCATION_USD,
    CycleLockError,
    compute_delta_orders,
    cycle_file_lock,
    filter_execute_spread_collar,
    is_within_rth_execution_window,
    run_paper_cycle,
    update_hybrid_peaks,
)
from drift_v2.brokers.cli import main as cli_main
from drift_v2.brokers.ledger import LedgerRejectionError, VirtualSleeveLedger
from drift_v2.brokers.paper_runner import (
    PaperRunner,
    PaperSleeveConfig,
    Paradigm,
    SleeveSignal,
)
from drift_v2.brokers.protocol import (
    OrderSide,
    OrderState,
    OrderType,
)
from drift_v2.brokers.reconciler import reconcile_paper_account
from drift_v2.brokers.research_packet import compute_indicators
from drift_v2.brokers.scoreboard import build_scoreboard


def _make_bars(
    start_price: float, daily_drift: float, *, n: int = 260, crash_last: bool = False
) -> pd.DataFrame:
    dates = pd.bdate_range("2025-12-01", periods=n)
    closes = [start_price * ((1.0 + daily_drift) ** i) for i in range(n)]
    if crash_last:
        closes[-1] = closes[-2] * 0.78  # sharp drop triggers 3x ATR(14) trailing stop
    arr = np.array(closes, dtype=float)
    return pd.DataFrame(
        {
            "Open": arr * 0.999,
            "High": arr * 1.005,
            "Low": arr * 0.995,
            "Close": arr,
            "Volume": np.full(n, 1_000_000.0),
        },
        index=dates,
    )


class StatefulMockAlpaca:
    """In-memory mock Alpaca Paper broker with real cash/position/order/activity accounting."""

    def __init__(self, initial_cash: Decimal = Decimal("100000.00")) -> None:
        self.cash = initial_cash
        self.positions: dict[str, Decimal] = {}
        self.avg_costs: dict[str, Decimal] = {}
        self.market_prices: dict[str, Decimal] = {}
        self.orders: list[dict[str, Any]] = []
        self.activities: list[dict[str, Any]] = []
        self.now = datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)
        self.partial_fill_next = False
        self._seq = 0

    def equity(self) -> Decimal:
        pos_val = sum(
            (qty * self.market_prices[sym] for sym, qty in self.positions.items() if qty > 0),
            Decimal("0"),
        )
        return self.cash + pos_val

    def _fill_order(self, order: dict[str, Any], qty_to_fill: Decimal, px: Decimal) -> None:
        sym = str(order["symbol"])
        side = str(order["side"])
        if side == "buy":
            self.cash -= qty_to_fill * px
            old_q = self.positions.get(sym, Decimal("0"))
            old_c = self.avg_costs.get(sym, Decimal("0"))
            new_q = old_q + qty_to_fill
            self.avg_costs[sym] = ((old_q * old_c) + (qty_to_fill * px)) / new_q
            self.positions[sym] = new_q
        else:
            self.cash += qty_to_fill * px
            new_q = self.positions.get(sym, Decimal("0")) - qty_to_fill
            if new_q <= 0:
                self.positions.pop(sym, None)
                self.avg_costs.pop(sym, None)
            else:
                self.positions[sym] = new_q
        prev_filled = Decimal(str(order["filled_qty"]))
        prev_avg = Decimal(str(order["filled_avg_price"] or "0"))
        new_filled = prev_filled + qty_to_fill
        new_avg = ((prev_filled * prev_avg) + (qty_to_fill * px)) / new_filled
        order["filled_qty"] = format(new_filled, "f")
        order["filled_avg_price"] = format(new_avg, "f")
        total_qty = Decimal(str(order["qty"]))
        order["status"] = "filled" if new_filled >= total_qty else "partially_filled"
        order["updated_at"] = self.now.isoformat()

    def build_adapter(self) -> AlpacaPaperAdapter:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v2/clock":
                return httpx.Response(
                    200,
                    json={
                        "is_open": True,
                        "timestamp": self.now.isoformat(),
                        "next_open": self.now.isoformat(),
                        "next_close": self.now.isoformat(),
                    },
                )
            if path == "/v2/account":
                eq = self.equity()
                return httpx.Response(
                    200,
                    json={
                        "id": "sim-paper",
                        "equity": format(eq, "f"),
                        "cash": format(self.cash, "f"),
                        "buying_power": format(eq * Decimal("2"), "f"),
                        "non_marginable_buying_power": format(self.cash, "f"),
                        "currency": "USD",
                    },
                )
            if path == "/v2/positions":
                rows = [
                    {
                        "symbol": sym,
                        "qty": format(qty, "f"),
                        "avg_entry_price": format(self.avg_costs[sym], "f"),
                        "current_price": format(self.market_prices[sym], "f"),
                        "market_value": format(qty * self.market_prices[sym], "f"),
                    }
                    for sym, qty in sorted(self.positions.items())
                    if qty > 0
                ]
                return httpx.Response(200, json=rows)
            if path == "/v2/orders" and request.method == "POST":
                body = json.loads(request.content.decode("utf-8"))
                self._seq += 1
                sym = str(body["symbol"])
                px = self.market_prices[sym]
                order: dict[str, Any] = {
                    "id": f"alp-sim-{self._seq}",
                    "client_order_id": body["client_order_id"],
                    "symbol": sym,
                    "side": body["side"],
                    "type": body["type"],
                    "qty": body["qty"],
                    "limit_price": body.get("limit_price"),
                    "time_in_force": body["time_in_force"],
                    "status": "new",
                    "filled_qty": "0",
                    "filled_avg_price": None,
                    "submitted_at": self.now.isoformat(),
                    "updated_at": self.now.isoformat(),
                }
                total_q = Decimal(str(body["qty"]))
                if self.partial_fill_next and total_q >= Decimal("2"):
                    self.partial_fill_next = False
                    self._fill_order(order, Decimal("1"), px)
                else:
                    self._fill_order(order, total_q, px)
                self.orders.append(order)
                return httpx.Response(200, json=order)
            if path == "/v2/orders" and request.method == "GET":
                status = request.url.params.get("status", "open")
                if status == "open":
                    return httpx.Response(
                        200,
                        json=[o for o in self.orders if o["status"] in ("new", "partially_filled")],
                    )
                return httpx.Response(200, json=self.orders)
            if path == "/v2/orders" and request.method == "DELETE":
                canceled = []
                for o in self.orders:
                    if o["status"] in ("new", "partially_filled"):
                        o["status"] = "canceled"
                        canceled.append({"body": o})
                return httpx.Response(200, json=canceled)
            if path == "/v2/account/activities":
                return httpx.Response(200, json=self.activities)
            if path.startswith("/v2/stocks/") and path.endswith("/quotes/latest"):
                sym = path.split("/")[3]
                px = self.market_prices[sym]
                return httpx.Response(
                    200,
                    json={
                        "quote": {
                            "bp": float(px - Decimal("0.02")),
                            "ap": float(px + Decimal("0.02")),
                            "t": self.now.isoformat(),
                        }
                    },
                )
            return httpx.Response(404)

        return AlpacaPaperAdapter(
            api_key="sim-key",
            api_secret="sim-secret",
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )


def test_five_day_e2e_paper_simulation(tmp_path: Path) -> None:
    async def run() -> None:
        mock = StatefulMockAlpaca(Decimal("100000.00"))
        bars: dict[str, pd.DataFrame] = {
            "VTI": _make_bars(200.0, 0.0005),
            "SCHG": _make_bars(30.0, 0.0008),
            "IBIT": _make_bars(25.0, 0.0020),
            "SGOV": _make_bars(100.0, 0.0001),
            "XLK": _make_bars(100.0, 0.0018),
            "XLE": _make_bars(60.0, -0.0002),
            "XLF": _make_bars(50.0, 0.0012),
            "XLV": _make_bars(120.0, 0.0003),
            "XLI": _make_bars(110.0, 0.0002),
            "XLC": _make_bars(80.0, 0.0001),
            "BIL": _make_bars(91.0, 0.0001),
            "IWM": _make_bars(200.0, 0.0004),
            "EFA": _make_bars(80.0, 0.0002),
            "GLDM": _make_bars(60.0, 0.0005),
            "SHY": _make_bars(82.0, 0.0001),
        }
        for sym, df in bars.items():
            mock.market_prices[sym] = Decimal(str(round(float(df["Close"].iloc[-1]), 2)))

        # Verify indicator helper produces finite metrics
        ind = compute_indicators(bars["VTI"])
        assert ind["bar_count"] == 260 and ind["sma_200"] is not None

        adapter = mock.build_adapter()
        db_path = tmp_path / "sleeves.sqlite"
        decisions_path = tmp_path / "ai_decisions.json"
        decisions_path.write_text(
            json.dumps(
                {
                    "generated_at": mock.now.isoformat(),
                    "vetoes": {
                        "XLK": {"allow": True, "confidence": 0.9, "reason": "clean"},
                        "XLF": {"allow": True, "confidence": 0.85, "reason": "clean"},
                    },
                    "plans": {
                        "PURE_AI_PM": {
                            "orders": [
                                {
                                    "symbol": "GLDM",
                                    "side": "buy",
                                    "weight": 0.20,
                                    "reason": "gold ballast",
                                }
                            ],
                            "rationale": "defensive entry",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        file_provider = FileDecisionProvider(decisions_path, now_fn=lambda: mock.now)
        prices_series = {s: df["Close"].astype(float) for s, df in bars.items()}
        hl_frames = {s: df[["High", "Low", "Close"]].astype(float) for s, df in bars.items()}

        class StaticStrat:
            def __init__(self, sigs: list[SleeveSignal]) -> None:
                self._sigs = sigs

            async def generate_signals(
                self, sleeve_id: str, marks: dict[str, Decimal], s_date: date
            ) -> list[SleeveSignal]:
                return list(self._sigs)

        class StaticAi:
            def __init__(self, sigs: list[SleeveSignal]) -> None:
                self._sigs = sigs

            async def decide(
                self, sleeve_id: str, marks: dict[str, Decimal], s_date: date
            ) -> list[SleeveSignal]:
                return list(self._sigs)

        with VirtualSleeveLedger(
            db_path, default_account_trading_type="limited_margin"
        ) as ledger:
            # --- DAY 1: Initial deployment (with partial fill reconciled) ---
            day1 = date(2026, 12, 21)
            det_targets, det_meta = compute_passive_core_plus_ibit_targets(
                prices_series, None, high_low_by_sym=hl_frames
            )
            assert det_meta["should_rebalance"] is True
            hyb_targets, _, _ = compute_sector_momentum_targets(
                prices_series, hl_frames, None, {}, universe=HYBRID_SECTOR_UNIVERSE,
                cash_symbol="BIL",
            )
            det_sigs = compute_delta_orders(
                "DET_CORE_IBIT", det_targets, SLEEVE_ALLOCATION_USD, {}, mock.market_prices,
                universe=DET_CORE_TICKERS, session_date=day1,
            )
            hyb_sigs = compute_delta_orders(
                "HYBRID_CATALYST_AI", hyb_targets, SLEEVE_ALLOCATION_USD, {}, mock.market_prices,
                universe=HYBRID_TICKERS, session_date=day1,
            )
            ai_plan = await file_provider.plan_sleeve("PURE_AI_PM", {}, day1)
            ai_sigs = build_pure_ai_signals_from_plan(
                ai_plan,
                allowed_tickers=PURE_AI_TICKERS,
                allocated_cash=SLEEVE_ALLOCATION_USD,
                ref_prices=mock.market_prices,
                session_date=day1,
            )
            mock.partial_fill_next = True
            runner1 = PaperRunner(
                ledger,
                adapter,
                [
                    PaperSleeveConfig(
                        "DET_CORE_IBIT", Paradigm.DETERMINISTIC, SLEEVE_ALLOCATION_USD,
                        account_trading_type="limited_margin", strategy=StaticStrat(det_sigs),
                    ),
                    PaperSleeveConfig(
                        "HYBRID_CATALYST_AI", Paradigm.HYBRID_AI_VETO, SLEEVE_ALLOCATION_USD,
                        account_trading_type="limited_margin", strategy=StaticStrat(hyb_sigs),
                        veto_client=VetoClientAdapter(file_provider),
                    ),
                    PaperSleeveConfig(
                        "PURE_AI_PM", Paradigm.PURE_AI, SLEEVE_ALLOCATION_USD,
                        account_trading_type="limited_margin", ai_client=StaticAi(ai_sigs),
                    ),
                ],
                initial_session_date=day1,
            )
            rep1 = await runner1.run_cycle(
                session_date=day1, as_of=mock.now, marks=mock.market_prices
            )
            assert rep1.submitted and not rep1.errors
            # Complete the partial fill on the broker side, then reconcile
            for o in mock.orders:
                if o["status"] == "partially_filled":
                    rem = Decimal(str(o["qty"])) - Decimal(str(o["filled_qty"]))
                    mock._fill_order(o, rem, mock.market_prices[o["symbol"]])
            rec1 = await reconcile_paper_account(adapter, ledger, as_of=mock.now)
            assert rec1.equity_diff == Decimal("0.00")
            assert not rec1.position_mismatches
            assert rec1.drift_strikes == 0

            # --- DAY 2: Small drift (<10% deadband) -> 0 churn orders ---
            mock.now += timedelta(days=1)
            det_pos = ledger.get_positions("DET_CORE_IBIT")
            det_state = ledger.get_sleeve("DET_CORE_IBIT")
            mv_by_sym = {
                s: q * mock.market_prices[s] for s, (q, _) in det_pos.items()
            }
            det_nav = det_state.settled_cash + sum(mv_by_sym.values(), Decimal("0"))
            det_weights = {s: float(mv / det_nav) for s, mv in mv_by_sym.items()}
            _, det_meta2 = compute_passive_core_plus_ibit_targets(
                prices_series, det_weights, high_low_by_sym=hl_frames
            )
            assert det_meta2["should_rebalance"] is False
            assert det_meta2["rebalance_reason"] == "within_drift_band"

            # --- DAY 3: Timeout AI veto blocks new entry; 3x ATR stop SELL still executes! ---
            mock.now += timedelta(days=1)
            day3 = date(2026, 12, 23)
            bars_crash = dict(bars)
            bars_crash["XLK"] = _make_bars(100.0, 0.0018, crash_last=True)
            xlk_peak = float(bars["XLK"]["Close"].iloc[-1])
            mock.market_prices["XLK"] = Decimal(
                str(round(float(bars_crash["XLK"]["Close"].iloc[-1]), 2))
            )
            hyb_pos = ledger.get_positions("HYBRID_CATALYST_AI")
            assert "XLK" in hyb_pos
            _, actions3, _ = compute_sector_momentum_targets(
                {s: df["Close"].astype(float) for s, df in bars_crash.items()},
                {s: df[["High", "Low", "Close"]].astype(float) for s, df in bars_crash.items()},
                {s: float(q) for s, (q, _) in hyb_pos.items()},
                {"XLK": xlk_peak},
                universe=HYBRID_SECTOR_UNIVERSE,
                cash_symbol="BIL",
            )
            xlk_exit = [a for a in actions3 if a["symbol"] == "XLK" and a["is_exit"]]
            assert xlk_exit and xlk_exit[0]["reason"] == "atr_trailing_stop"

            class TimeoutVeto:
                def __init__(self) -> None:
                    self.calls = 0

                async def should_allow_entry(
                    self, signal: SleeveSignal, context: dict[str, Any]
                ) -> bool:
                    self.calls += 1
                    raise TimeoutError("LLM timeout")

            veto_timeout = TimeoutVeto()
            runner3 = PaperRunner(
                ledger,
                adapter,
                [
                    PaperSleeveConfig(
                        "HYBRID_CATALYST_AI", Paradigm.HYBRID_AI_VETO, SLEEVE_ALLOCATION_USD,
                        account_trading_type="limited_margin",
                        strategy=StaticStrat(
                            [
                                SleeveSignal(
                                    sleeve_id="HYBRID_CATALYST_AI", symbol="XLV",
                                    side=OrderSide.BUY, order_type=OrderType.LIMIT,
                                    qty=Decimal("2"), limit_price=mock.market_prices["XLV"],
                                    is_exit_or_stop=False, signal_id="d3-entry",
                                ),
                                SleeveSignal(
                                    sleeve_id="HYBRID_CATALYST_AI", symbol="XLK",
                                    side=OrderSide.SELL, order_type=OrderType.LIMIT,
                                    qty=hyb_pos["XLK"][0],
                                    limit_price=mock.market_prices["XLK"],
                                    reason="atr_trailing_stop",
                                    is_exit_or_stop=True, signal_id="d3-stop",
                                ),
                            ]
                        ),
                        veto_client=veto_timeout,
                    )
                ],
                initial_session_date=day1,
            )
            rep3 = await runner3.run_cycle(
                session_date=day3, as_of=mock.now, marks=mock.market_prices
            )
            assert veto_timeout.calls == 1  # Called ONLY for XLV entry, NEVER for XLK stop!
            assert any("XLV:error" in s for s in rep3.skipped_veto)
            assert [o.symbol for o in rep3.submitted] == ["XLK"]
            assert rep3.submitted[0].state == OrderState.FILLED

            # --- DAY 4: Monthly SGOV dividend + 2:1 GLDM split (both idempotent!) ---
            mock.now += timedelta(days=1)
            assert "SGOV" in ledger.get_positions("DET_CORE_IBIT")
            assert "GLDM" in ledger.get_positions("PURE_AI_PM")
            det_cash_before = ledger.get_sleeve("DET_CORE_IBIT").settled_cash
            gldm_qty_before = ledger.get_positions("PURE_AI_PM")["GLDM"][0]
            mock.cash += Decimal("42.50")
            mock.activities.append(
                {"id": "div-1", "activity_type": "DIV", "symbol": "SGOV", "net_amount": "42.50"}
            )
            mock.positions["GLDM"] = mock.positions["GLDM"] * Decimal("2")
            mock.market_prices["GLDM"] = mock.market_prices["GLDM"] / Decimal("2")
            mock.activities.append(
                {"id": "spl-1", "activity_type": "SPLIT", "symbol": "GLDM", "ratio": "2"}
            )
            rec4a = await reconcile_paper_account(adapter, ledger, as_of=mock.now)
            assert rec4a.dividends_credited == 1
            assert rec4a.splits_applied == 1
            assert rec4a.drift_strikes == 0
            assert not ledger.is_global_halt()
            assert ledger.get_sleeve("DET_CORE_IBIT").settled_cash == det_cash_before + Decimal(
                "42.50"
            )
            assert ledger.get_positions("PURE_AI_PM")["GLDM"][0] == gldm_qty_before * Decimal("2")

            # Replay reconcile -> zero double-credit, zero double-split
            rec4b = await reconcile_paper_account(adapter, ledger, as_of=mock.now)
            assert rec4b.dividends_credited == 0
            assert rec4b.splits_applied == 0
            assert rec4b.drift_strikes == 0

            # --- DAY 5: >$1.00 mismatch x2 consecutive reconciles latches GLOBAL_HALT ---
            mock.now += timedelta(days=1)
            mock.cash -= Decimal("5.00")
            rec5a = await reconcile_paper_account(adapter, ledger, as_of=mock.now)
            assert rec5a.drift_strikes == 1
            assert not rec5a.global_halt_triggered
            assert not ledger.is_global_halt()

            rec5b = await reconcile_paper_account(adapter, ledger, as_of=mock.now)
            assert rec5b.drift_strikes == 2
            assert rec5b.global_halt_triggered is True
            assert ledger.is_global_halt()

            # Scoreboard reflects all 3 sleeves, GLOBAL_HALT, trades, slippage, AI vetoes
            sb_path = tmp_path / "scoreboard.json"
            sb = build_scoreboard(
                ledger, mock.market_prices, spy_ref=Decimal("590.00"), output_path=sb_path
            )
            assert sb["global_halt"] is True
            assert set(sb["sleeves"].keys()) == {
                "DET_CORE_IBIT",
                "HYBRID_CATALYST_AI",
                "PURE_AI_PM",
            }
            assert sb["sleeves"]["HYBRID_CATALYST_AI"]["ai_veto_count"] >= 1
            assert sb["sleeves"]["DET_CORE_IBIT"]["trade_count"] >= 1
            assert sb["sleeves"]["DET_CORE_IBIT"]["realized_slippage_bps"] is not None

            # Verify ledger blocks new orders after GLOBAL_HALT
            with pytest.raises(LedgerRejectionError, match="GLOBAL_HALT"):
                from drift_v2.brokers.protocol import OrderSpec

                ledger.reserve_order(
                    OrderSpec(
                        sleeve_id="DET_CORE_IBIT", symbol="VTI", side=OrderSide.BUY,
                        order_type=OrderType.LIMIT, qty=Decimal("1"), limit_price=Decimal("200"),
                        signal_id="blocked-after-halt",
                    ),
                    Decimal("200"),
                    as_of=mock.now,
                )
        await adapter.aclose()

    import pytest

    asyncio.run(run())


def test_rth_window_handles_early_close_and_direct_api_fails_closed(
    monkeypatch: Any,
) -> None:
    # Normal Monday 09:34 ET (14:34 UTC) -> closed (before 09:35); 09:36 ET -> open
    ok_early, _ = is_within_rth_execution_window(datetime(2026, 12, 21, 14, 34, tzinfo=UTC))
    ok_open, _ = is_within_rth_execution_window(datetime(2026, 12, 21, 14, 36, tzinfo=UTC))
    # Dec 24, 2026 is NYSE 1:00 PM ET (18:00 UTC) early close!
    ok_xmas_eve_open, _ = is_within_rth_execution_window(datetime(2026, 12, 24, 17, 57, tzinfo=UTC))
    ok_xmas_eve_late, _ = is_within_rth_execution_window(datetime(2026, 12, 24, 17, 59, tzinfo=UTC))
    ok_weekend, _ = is_within_rth_execution_window(datetime(2026, 12, 19, 15, 0, tzinfo=UTC))
    assert not ok_early
    assert ok_open
    assert ok_xmas_eve_open
    assert not ok_xmas_eve_late
    assert not ok_weekend

    # DirectApiDecisionProvider fails closed on missing key & invalid JSON
    async def run() -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        sig = SleeveSignal(
            sleeve_id="HYBRID_CATALYST_AI", symbol="XLK", side=OrderSide.BUY,
            order_type=OrderType.LIMIT, qty=Decimal("1"), limit_price=Decimal("100"),
            signal_id="s1",
        )
        p = DirectApiDecisionProvider()
        v = await p.evaluate_veto(sig, {})
        assert v.allow is False and v.reason == "fail_closed_unavailable"

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake-key-123456")

        def bad_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="boom")

        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_handler)) as client:
            p2 = DirectApiDecisionProvider(client=client)
            v2 = await p2.evaluate_veto(sig, {})
            assert v2.allow is False and v2.reason == "fail_closed_unavailable"

    asyncio.run(run())


def test_spread_collar_fail_closed_peak_clearing_floor_and_et_date(tmp_path: Path) -> None:
    def _sig(sym: str) -> SleeveSignal:
        return SleeveSignal(
            sleeve_id="HYBRID_CATALYST_AI",
            symbol=sym,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            qty=Decimal("1"),
            limit_price=Decimal("100"),
            signal_id=f"c-{sym}",
        )

    sigs = [_sig("OK"), _sig("NONE"), _sig("AH"), _sig("WIDE")]
    refs: dict[str, dict[str, Any]] = {
        "OK": {"spread_bps": 10.0, "is_rth": True},
        "NONE": {"spread_bps": None, "is_rth": False},
        "AH": {"spread_bps": 5.0, "is_rth": False},
        "WIDE": {"spread_bps": 75.0, "is_rth": True},
    }
    kept, blocked = filter_execute_spread_collar(sigs, refs)
    assert [s.symbol for s in kept] == ["OK"]
    assert any("NONE:missing_quote_spread" in b for b in blocked)
    assert any("AH:non_rth_quote" in b for b in blocked)
    assert any("WIDE:spread_75.0_bps_gt_50" in b for b in blocked)

    # Clear exited/stopped/unheld symbols from HYBRID_PEAK_PRICES
    prev_peaks = {"XLK": 200.0, "XLV": 180.0, "XLF": 55.0}
    hyb_pos = {"XLK": (Decimal("5"), Decimal("190")), "XLV": (Decimal("5"), Decimal("170"))}
    hyb_actions = [
        {"symbol": "XLK", "peak_price": 200.0, "is_exit": True},
        {"symbol": "XLV", "peak_price": 185.0, "is_exit": False},
        {"symbol": "XLC", "peak_price": 120.0, "is_exit": False},
    ]
    new_peaks = update_hybrid_peaks(
        prev_peaks, hyb_actions, hyb_pos, {"XLK": "atr_trailing_stop"}
    )
    assert new_peaks == {"XLV": 185.0}

    # build_pure_ai_signals_from_plan uses ROUND_FLOOR (never overshoots allocation)
    plan = SleevePlanDecision(
        sleeve_id="PURE_AI_PM",
        orders=[ProposedSleeveOrder(symbol="IWM", side=OrderSide.BUY, weight=1.0, reason="test")],
        rationale="test",
        source="file",
    )
    ai_sigs = build_pure_ai_signals_from_plan(
        plan,
        allowed_tickers=PURE_AI_TICKERS,
        allocated_cash=Decimal("1000"),
        ref_prices={"IWM": Decimal("350")},  # 1000/350 = 2.857 -> floor=2 (not 3!)
        session_date=date(2026, 12, 18),
    )
    assert len(ai_sigs) == 1 and ai_sigs[0].qty == Decimal("2")

    # reconciler uses ET session date (Friday 2026-12-19T00:20Z -> 2026-12-18 ET!)
    async def run_et_check() -> None:
        mock = StatefulMockAlpaca(Decimal("100000.00"))
        adapter = mock.build_adapter()
        db = tmp_path / "et.sqlite"
        with VirtualSleeveLedger(db, default_account_trading_type="limited_margin") as ledger:
            ledger.register_sleeve(
                "DET_CORE_IBIT",
                "deterministic",
                Decimal("90000"),
                session_date=date(2026, 12, 18),
            )
            await reconcile_paper_account(
                adapter, ledger, as_of=datetime(2026, 12, 19, 0, 20, tzinfo=UTC)
            )
            assert ledger.get_sleeve("DET_CORE_IBIT").session_date == date(2026, 12, 18)
        await adapter.aclose()

    asyncio.run(run_et_check())


def test_flock_contention_stale_ai_ttl_provenance_and_cli_validator(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import pytest

    now_dt = datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)  # Monday RTH
    db_path = tmp_path / "sleeves.sqlite"
    lock_path = tmp_path / ".cycle.lock"

    # 1. flock contention guard blocks overlapping cycle cleanly
    with cycle_file_lock(lock_path):
        with pytest.raises(CycleLockError, match="already holds lock"):
            with cycle_file_lock(lock_path):
                pass
        code = cli_main(
            ["paper-cycle", "--dry-run", "--db", str(db_path), "--output", str(tmp_path / "o.json")]
        )
        assert code == 2

    # 2. Fresh valid ai_decisions.json passes validate-ai-decisions (exit 0)
    fresh_path = tmp_path / "fresh.json"
    fresh_ts = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    fresh_path.write_text(
        json.dumps(
            {
                "generated_at": fresh_ts,
                "vetoes": {
                    "XLK": {"allow": True, "confidence": 0.85, "reason": "ok"},
                    "XLC": {"allow": True, "confidence": 0.80, "reason": "ok"},
                    "XLV": {"allow": True, "confidence": 0.80, "reason": "ok"},
                },
                "plans": {
                    "PURE_AI_PM": {
                        "orders": [
                            {"symbol": "IWM", "side": "buy", "weight": 0.25, "reason": "r1"},
                            {"symbol": "GLDM", "side": "buy", "weight": 0.25, "reason": "r2"},
                        ],
                        "rationale": "balanced defensive",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["validate-ai-decisions", "--file", str(fresh_path)]) == 0

    # 3. Stale (>18h), missing generated_at, out-of-universe, and weight > 1.0 fail
    stale_path = tmp_path / "stale.json"
    stale_ts = (now_dt - timedelta(hours=19)).isoformat()
    stale_path.write_text(
        json.dumps(
            {
                "generated_at": stale_ts,
                "vetoes": {"XLK": {"allow": True, "confidence": 0.9, "reason": "old"}},
            }
        ),
        encoding="utf-8",
    )
    res_stale = validate_ai_decisions_file(stale_path, now=now_dt)
    assert not res_stale["valid"]
    assert any("stale_ai_decisions" in e for e in res_stale["errors"])
    assert cli_main(["validate-ai-decisions", "--file", str(stale_path)]) == 1

    bad_uni = tmp_path / "bad_uni.json"
    bad_uni.write_text(
        json.dumps(
            {
                "generated_at": fresh_ts,
                "vetoes": {"VTI": {"allow": True, "confidence": 0.9, "reason": "wrong sleeve"}},
                "plans": {
                    "PURE_AI_PM": {
                        "orders": [
                            {"symbol": "AAPL", "side": "buy", "weight": 0.7, "reason": "oou"},
                            {"symbol": "IWM", "side": "buy", "weight": 0.5, "reason": "over"},
                        ],
                        "rationale": "bad",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    res_bad = validate_ai_decisions_file(bad_uni)
    assert not res_bad["valid"]
    assert any("veto_out_of_universe:VTI" in e for e in res_bad["errors"])
    assert any("pure_ai_out_of_universe:AAPL" in e for e in res_bad["errors"])
    assert any("pure_ai_weight_exceeds_1.0" in e for e in res_bad["errors"])
    assert cli_main(["validate-ai-decisions", "--file", str(bad_uni)]) == 1

    # 4. FileDecisionProvider rejects stale & missing generated_at fail-closed
    async def run_ai_and_execute() -> None:
        sig = SleeveSignal(
            sleeve_id="HYBRID_CATALYST_AI", symbol="XLK", side=OrderSide.BUY,
            order_type=OrderType.LIMIT, qty=Decimal("1"), limit_price=Decimal("100"),
            signal_id="v1",
        )
        stale_prov = FileDecisionProvider(stale_path, now_fn=lambda: now_dt)
        dec = await stale_prov.evaluate_veto(sig, {})
        assert dec.allow is False and dec.reason == "stale_ai_decisions"
        plan = await stale_prov.plan_sleeve("PURE_AI_PM", {}, now_dt.date())
        assert plan.orders == [] and plan.rationale == "stale_ai_decisions"

        missing_ts = tmp_path / "no_ts.json"
        missing_ts.write_text(json.dumps({"vetoes": {"XLK": {"allow": True, "confidence": 1.0,
                                                             "reason": "x"}}}), encoding="utf-8")
        no_ts_prov = FileDecisionProvider(missing_ts, now_fn=lambda: now_dt)
        dec2 = await no_ts_prov.evaluate_veto(sig, {})
        assert dec2.allow is False and dec2.reason == "missing_generated_at"

        # Fresh file drives HYBRID + PURE_AI_PM on --execute and records audit_log provenance
        monkeypatch.delenv("APCA_API_BASE_URL", raising=False)
        mock = StatefulMockAlpaca(Decimal("100000.00"))
        mock.now = now_dt
        bars: dict[str, pd.DataFrame] = {
            t: _make_bars(100.0, 0.0010)
            for t in (*DET_CORE_TICKERS, *HYBRID_TICKERS, *PURE_AI_TICKERS)
        }
        for sym, df in bars.items():
            mock.market_prices[sym] = Decimal(str(round(float(df["Close"].iloc[-1]), 2)))
        fresh_exec = tmp_path / "fresh_exec.json"
        fresh_exec.write_text(
            json.dumps(
                {
                    "generated_at": (now_dt - timedelta(minutes=15)).isoformat(),
                    "vetoes": {
                        s: {"allow": True, "confidence": 0.9, "reason": "verified"}
                        for s in HYBRID_SECTOR_UNIVERSE
                    },
                    "plans": {
                        "PURE_AI_PM": {
                            "orders": [
                                {"symbol": "IWM", "side": "buy", "weight": 0.25, "reason": "go"}
                            ],
                            "rationale": "fresh AI plan",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        adapter = mock.build_adapter()
        try:
            exec_res = await run_paper_cycle(
                execute=True,
                db_path=tmp_path / "exec.sqlite",
                output_path=tmp_path / "out.json",
                research_output=tmp_path / "res.json",
                decisions_path=fresh_exec,
                adapter=adapter,
                bars_override=bars,
                allow_yfinance=False,
                now_override=now_dt,
            )
            assert exec_res["executed_orders"] > 0
            assert exec_res["ai_provenance"]["status"] == "fresh"
            assert exec_res["ai_provenance"]["plan_rationale"] == "fresh AI plan"
            assert exec_res["ai_provenance"]["veto_decisions"]
            submitted_sleeves = {o["sleeve_id"] for o in exec_res["submitted"]}
            assert "HYBRID_CATALYST_AI" in submitted_sleeves
            assert "PURE_AI_PM" in submitted_sleeves
            with VirtualSleeveLedger(tmp_path / "exec.sqlite") as ledger:
                prov_rows = ledger.audit_entries("AI_DECISION_PROVENANCE")
                assert len(prov_rows) == 1
                assert prov_rows[0]["payload"]["status"] == "fresh"
                assert prov_rows[0]["payload"]["plan_rationale"] == "fresh AI plan"
        finally:
            await adapter.aclose()

    asyncio.run(run_ai_and_execute())


def test_hybrid_peak_persistence_side_aware_pricing_and_stop_trigger(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # 1. compute_sector_momentum_targets emits peak_price on HOLD and ENTER
    dates = pd.bdate_range("2025-12-01", periods=260)
    idx = np.arange(len(dates), dtype="float64")
    xlv = pd.Series(100.0 * np.exp(0.0015 * idx), index=dates)
    xlc = pd.Series(80.0 * np.exp(0.0020 * idx), index=dates)
    xlk = pd.Series(100.0 * np.exp(-0.0010 * idx), index=dates)
    hl = {
        s: pd.DataFrame({"High": ser * 1.005, "Low": ser * 0.995}, index=dates)
        for s, ser in (("XLV", xlv), ("XLC", xlc), ("XLK", xlk))
    }
    _, actions, _ = compute_sector_momentum_targets(
        {"XLV": xlv, "XLC": xlc, "XLK": xlk},
        high_low_by_sym=hl,
        current_positions={"XLV": 10.0},
        peak_prices={"XLV": float(xlv.iloc[-1]) * 1.02},
        universe=("XLV", "XLC", "XLK"),
        top_k=2,
    )
    by_sym = {a["symbol"]: a for a in actions}
    assert by_sym["XLV"]["action"] == "HOLD"
    assert by_sym["XLV"]["peak_price"] == float(xlv.iloc[-1]) * 1.02
    assert by_sym["XLV"]["atr"] is not None and by_sym["XLV"]["stop_level"] is not None
    assert by_sym["XLC"]["action"] == "ENTER"
    assert by_sym["XLC"]["peak_price"] == float(xlc.iloc[-1])
    assert by_sym["XLC"]["stop_level"] is not None

    # update_hybrid_peaks never ratchets an active peak downward
    kept_peaks = update_hybrid_peaks(
        {"XLV": 200.0},
        [{"symbol": "XLV", "peak_price": 190.0, "is_exit": False}],
        {"XLV": (Decimal("5"), Decimal("180"))},
        {},
    )
    assert kept_peaks == {"XLV": 200.0}

    # 2. compute_delta_orders prices BUY at ask, regular SELL at bid, stop SELL at bid*0.999
    sigs = compute_delta_orders(
        "HYBRID_CATALYST_AI",
        {"XLC": 0.50, "XLV": 0.0, "XLF": 0.25},
        Decimal("10000"),
        {"XLV": (Decimal("10"), Decimal("100")), "XLF": (Decimal("60"), Decimal("50"))},
        {"XLC": Decimal("100.05"), "XLV": Decimal("100.05"), "XLF": Decimal("50.05")},
        universe=("XLC", "XLV", "XLF"),
        session_date=date(2026, 12, 22),
        exit_reasons={"XLV": "atr_trailing_stop"},
        bid_prices={"XLC": Decimal("99.95"), "XLV": Decimal("100.00"), "XLF": Decimal("50.00")},
        ask_prices={"XLC": Decimal("100.10"), "XLV": Decimal("100.10"), "XLF": Decimal("50.10")},
    )
    sig_map = {s.symbol: s for s in sigs}
    assert sig_map["XLC"].side == OrderSide.BUY and sig_map["XLC"].limit_price == Decimal("100.10")
    assert sig_map["XLF"].side == OrderSide.SELL and sig_map["XLF"].limit_price == Decimal("50.00")
    assert sig_map["XLV"].side == OrderSide.SELL and sig_map["XLV"].limit_price == Decimal("99.90")
    assert [s.side for s in sigs] == [OrderSide.SELL, OrderSide.SELL, OrderSide.BUY]

    # 3. run_paper_cycle seeds HYBRID_PEAK_PRICES from avg_cost and triggers stop after drop
    monkeypatch.delenv("APCA_API_BASE_URL", raising=False)
    now_dt = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    db_path = tmp_path / "peak_e2e.sqlite"
    bars_up: dict[str, pd.DataFrame] = {
        t: _make_bars(100.0, 0.0010)
        for t in (*DET_CORE_TICKERS, *HYBRID_TICKERS, *PURE_AI_TICKERS)
    }
    bars_up["XLV"] = _make_bars(100.0, 0.0018)
    xlv_last = round(float(bars_up["XLV"]["Close"].iloc[-1]), 2)
    with VirtualSleeveLedger(db_path, default_account_trading_type="limited_margin") as ledger:
        ledger.register_sleeve(
            "HYBRID_CATALYST_AI", "hybrid_ai_veto", SLEEVE_ALLOCATION_USD,
            session_date=date(2026, 12, 21), account_trading_type="limited_margin",
        )
        from drift_v2.brokers.protocol import OrderSpec

        sp = OrderSpec(
            sleeve_id="HYBRID_CATALYST_AI", symbol="XLV", side=OrderSide.BUY,
            order_type=OrderType.LIMIT, qty=Decimal("10"),
            limit_price=Decimal(str(xlv_last + 1.0)), signal_id="seed-xlv",
        )
        rec, _ = ledger.reserve_order(sp, sp.limit_price or Decimal("100"), as_of=now_dt)
        ledger.record_order_update(
            rec.model_copy(
                update={
                    "broker_order_id": "seed-b1",
                    "state": OrderState.FILLED,
                    "filled_qty": Decimal("10"),
                    "filled_avg_price": Decimal(str(xlv_last + 1.0)),
                    "updated_at": now_dt,
                }
            ),
            trade_date=date(2026, 12, 21),
        )

    mock = StatefulMockAlpaca(Decimal("100000.00"))
    mock.now = now_dt
    mock.positions["XLV"] = Decimal("10")
    mock.avg_costs["XLV"] = Decimal(str(xlv_last + 1.0))
    for sym, df in bars_up.items():
        mock.market_prices[sym] = Decimal(str(round(float(df["Close"].iloc[-1]), 2)))
    dec_path = tmp_path / "ai_peak.json"
    dec_path.write_text(
        json.dumps(
            {
                "generated_at": now_dt.isoformat(),
                "vetoes": {
                    s: {"allow": True, "confidence": 0.9, "reason": "ok"}
                    for s in HYBRID_SECTOR_UNIVERSE
                },
                "plans": {"PURE_AI_PM": {"orders": [], "rationale": "hold"}},
            }
        ),
        encoding="utf-8",
    )

    async def run_peak_cycle() -> None:
        adapter = mock.build_adapter()
        try:
            await run_paper_cycle(
                execute=True,
                db_path=db_path,
                output_path=tmp_path / "out.json",
                research_output=tmp_path / "res.json",
                decisions_path=dec_path,
                adapter=adapter,
                bars_override=bars_up,
                allow_yfinance=False,
                now_override=now_dt,
            )
            with VirtualSleeveLedger(db_path) as ledger:
                raw_peaks = ledger.get_risk_value("HYBRID_PEAK_PRICES")
                assert raw_peaks is not None
                peaks = json.loads(raw_peaks)
                assert "XLV" in peaks and peaks["XLV"] >= xlv_last + 1.0

            # Drop XLV ~5% (>3x ATR stop, <3% daily loss halt) -> stop SELL executes & clears peak
            bars_drop = dict(bars_up)
            drop_df = bars_up["XLV"].copy()
            drop_df.iloc[-1, drop_df.columns.get_loc("Close")] = drop_df["Close"].iloc[-2] * 0.95
            drop_df.iloc[-1, drop_df.columns.get_loc("Low")] = drop_df["Close"].iloc[-1] * 0.995
            drop_df.iloc[-1, drop_df.columns.get_loc("High")] = drop_df["Close"].iloc[-1] * 1.005
            bars_drop["XLV"] = drop_df
            mock.now = now_dt + timedelta(days=1)
            mock.market_prices["XLV"] = Decimal(
                str(round(float(bars_drop["XLV"]["Close"].iloc[-1]), 2))
            )
            rep_drop = await run_paper_cycle(
                execute=True,
                db_path=db_path,
                output_path=tmp_path / "out2.json",
                research_output=tmp_path / "res2.json",
                decisions_path=dec_path,
                adapter=adapter,
                bars_override=bars_drop,
                allow_yfinance=False,
                now_override=mock.now,
            )
            xlv_sells = [
                o for o in rep_drop["submitted"] if o["symbol"] == "XLV" and o["side"] == "sell"
            ]
            assert len(xlv_sells) == 1
            with VirtualSleeveLedger(db_path) as ledger:
                after_peaks = json.loads(ledger.get_risk_value("HYBRID_PEAK_PRICES") or "{}")
                assert "XLV" not in after_peaks
        finally:
            await adapter.aclose()

    asyncio.run(run_peak_cycle())


def test_pure_ai_delta_sizing_target_weights_and_vwo(tmp_path: Path) -> None:
    assert "VWO" in PURE_AI_TICKERS
    ref = {
        "SHY": Decimal("80.00"),
        "EFA": Decimal("100.00"),
        "VWO": Decimal("50.00"),
        "IWM": Decimal("250.00"),
        "GLDM": Decimal("70.00"),
    }
    bids = {k: v - Decimal("0.05") for k, v in ref.items()}
    asks = {k: v + Decimal("0.05") for k, v in ref.items()}
    held = {
        "SHY": (Decimal("240"), Decimal("80.00")),  # $19,200 (64%)
        "EFA": (Decimal("60"), Decimal("100.00")),  # $6,000 (20%)
        "IWM": (Decimal("12"), Decimal("250.00")),  # $3,000 (10%)
    }
    s_date = date(2026, 12, 22)

    # Empty orders + target_weights=None -> strict hold (never liquidates)
    empty_plan = SleevePlanDecision(sleeve_id="PURE_AI_PM", orders=[], rationale="hold", source="f")
    assert (
        build_pure_ai_signals_from_plan(
            empty_plan,
            allowed_tickers=PURE_AI_TICKERS,
            allocated_cash=Decimal("30000"),
            ref_prices=ref,
            session_date=s_date,
            held_positions=held,
            bid_prices=bids,
            ask_prices=asks,
        )
        == []
    )

    # Matching target_weights -> 0 orders
    same_plan = SleevePlanDecision(
        sleeve_id="PURE_AI_PM",
        target_weights={"SHY": 0.64, "EFA": 0.20, "IWM": 0.10},
        rationale="hold",
        source="f",
    )
    assert (
        build_pure_ai_signals_from_plan(
            same_plan,
            allowed_tickers=PURE_AI_TICKERS,
            allocated_cash=Decimal("30000"),
            ref_prices=ref,
            session_date=s_date,
            held_positions=held,
            bid_prices=bids,
            ask_prices=asks,
        )
        == []
    )

    # Rotate out of IWM into VWO and trim SHY -> sells before buys, bid/ask pricing
    rot_plan = SleevePlanDecision(
        sleeve_id="PURE_AI_PM",
        target_weights={"SHY": 0.50, "EFA": 0.20, "VWO": 0.20},
        rationale="add EM",
        source="f",
    )
    rot_sigs = build_pure_ai_signals_from_plan(
        rot_plan,
        allowed_tickers=PURE_AI_TICKERS,
        allocated_cash=Decimal("30000"),
        ref_prices=ref,
        session_date=s_date,
        held_positions=held,
        bid_prices=bids,
        ask_prices=asks,
    )
    assert [(s.symbol, s.side, s.qty, s.limit_price) for s in rot_sigs] == [
        ("IWM", OrderSide.SELL, Decimal("12"), Decimal("249.95")),
        ("SHY", OrderSide.SELL, Decimal("53"), Decimal("79.95")),
        ("VWO", OrderSide.BUY, Decimal("120"), Decimal("50.05")),
    ]

    # All-buy orders with held_positions also compute target-weight deltas
    buy_orders_plan = SleevePlanDecision(
        sleeve_id="PURE_AI_PM",
        orders=[
            ProposedSleeveOrder(symbol="SHY", side=OrderSide.BUY, weight=0.64, reason="keep"),
            ProposedSleeveOrder(symbol="EFA", side=OrderSide.BUY, weight=0.20, reason="keep"),
            ProposedSleeveOrder(symbol="IWM", side=OrderSide.BUY, weight=0.10, reason="keep"),
        ],
        rationale="keep",
        source="f",
    )
    assert (
        build_pure_ai_signals_from_plan(
            buy_orders_plan,
            allowed_tickers=PURE_AI_TICKERS,
            allocated_cash=Decimal("30000"),
            ref_prices=ref,
            session_date=s_date,
            held_positions=held,
            bid_prices=bids,
            ask_prices=asks,
        )
        == []
    )

    # validate_ai_decisions_file accepts VWO target_weights and rejects over-1.0 / OOU
    valid_tw = tmp_path / "tw_ok.json"
    valid_tw.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).isoformat(),
                "plans": {
                    "PURE_AI_PM": {
                        "target_weights": {"SHY": 0.55, "EFA": 0.20, "VWO": 0.15},
                        "rationale": "global",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    res_ok = validate_ai_decisions_file(valid_tw, pure_ai_tickers=PURE_AI_TICKERS)
    assert res_ok["valid"] is True and res_ok["pure_ai_total_weight"] == 0.9

    bad_tw = tmp_path / "tw_bad.json"
    bad_tw.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).isoformat(),
                "plans": {
                    "PURE_AI_PM": {
                        "target_weights": {"QQQ": 0.6, "VWO": 0.5},
                        "rationale": "bad",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    res_bad = validate_ai_decisions_file(bad_tw, pure_ai_tickers=PURE_AI_TICKERS)
    assert not res_bad["valid"]
    assert any("pure_ai_out_of_universe:QQQ" in e for e in res_bad["errors"])
    assert any("pure_ai_weight_exceeds_1.0" in e for e in res_bad["errors"])


def test_drop_incomplete_session_bar_and_adjustment_all() -> None:
    from drift_v2.brokers.research_packet import _drop_incomplete_session_bar

    dates = pd.to_datetime(["2026-12-21", "2026-12-22"])
    df = pd.DataFrame({"Close": [100.0, 99.0]}, index=dates)
    # 9:35 AM ET on Dec 22 -> drops Dec 22 partial bar
    morning = _drop_incomplete_session_bar(df, now_utc=datetime(2026, 12, 22, 14, 35, tzinfo=UTC))
    assert list(pd.to_datetime(morning.index).date) == [date(2026, 12, 21)]
    # 3:50 PM ET on Dec 22 (10m before 4:00 PM close) -> keeps Dec 22 bar
    close_win = _drop_incomplete_session_bar(df, now_utc=datetime(2026, 12, 22, 20, 50, tzinfo=UTC))
    assert list(pd.to_datetime(close_win.index).date) == [date(2026, 12, 21), date(2026, 12, 22)]

    # Dec 24 early close (1:00 PM ET = 18:00 UTC): 12:50 PM ET keeps Dec 24 bar
    xmas_df = pd.DataFrame(
        {"Close": [100.0, 101.0]},
        index=pd.to_datetime(["2026-12-23", "2026-12-24"]),
    )
    xmas_ok = _drop_incomplete_session_bar(
        xmas_df, now_utc=datetime(2026, 12, 24, 17, 50, tzinfo=UTC)
    )
    assert len(xmas_ok) == 2

    # AlpacaPaperAdapter.get_daily_bars defaults to adjustment="all"
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(200, json={"bars": [], "next_page_token": None})

    async def check_adj() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ad = AlpacaPaperAdapter(api_key="k", api_secret="s", client=client)
            await ad.get_daily_bars("VTI", start=date(2026, 12, 1))

    asyncio.run(check_adj())
    assert seen_params and seen_params[0]["adjustment"] == "all"

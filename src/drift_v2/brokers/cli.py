"""CLI entrypoints for M0 probe, research packet, reconcile, scoreboard, and 3-way cycles."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any

import exchange_calendars as xcals
import pandas as pd

from drift_v2.backtest.live_signals import (
    compute_passive_core_plus_ibit_targets,
    compute_sector_momentum_targets,
)
from drift_v2.brokers.ai_providers import (
    DEFAULT_AI_DECISIONS_PATH,
    DEFAULT_AI_DECISIONS_TTL_HOURS,
    FileDecisionProvider,
    VetoClientAdapter,
    build_pure_ai_signals_from_plan,
    default_decision_provider,
    validate_ai_decisions_file,
)
from drift_v2.brokers.alpaca_paper import (
    ALPACA_PAPER_BASE_URL,
    AlpacaPaperAdapter,
    assert_alpaca_paper_url,
    load_project_env,
    probe_alpaca_paper_env,
)
from drift_v2.brokers.ledger import LedgerRejectionError, VirtualSleeveLedger
from drift_v2.brokers.paper_runner import (
    PaperRunner,
    PaperSleeveConfig,
    Paradigm,
    SleeveSignal,
)
from drift_v2.brokers.protocol import (
    BrokerError,
    OrderConstraintError,
    OrderSide,
    OrderSpec,
    OrderType,
    Quote,
    TimeInForce,
    validate_broker_order_constraints,
)
from drift_v2.brokers.reconciler import reconcile_paper_account
from drift_v2.brokers.research_packet import (
    DEFAULT_RESEARCH_PACKET,
    EXTRA_RESEARCH_TICKERS,
    collect_research_packet,
)
from drift_v2.brokers.robinhood_mcp import probe_robinhood_mcp
from drift_v2.brokers.scoreboard import DEFAULT_SCOREBOARD_OUTPUT, build_scoreboard
from drift_v2.learning.loop import (
    DEFAULT_EXPERIMENT_LEDGER,
    DEFAULT_LEARNING_JSON,
    DEFAULT_LEARNING_MD,
    run_learning_review,
)

REPO_ROOT = Path("/Users/krishverma/drift-v2")
DEFAULT_PROBE_OUTPUT = REPO_ROOT / "reports" / "m0_broker_probe.json"
DEFAULT_PAPER_DB = REPO_ROOT / "paper_state" / "sleeves.sqlite"
DEFAULT_DRYRUN_OUTPUT = REPO_ROOT / "reports" / "paper_cycle_dryrun.json"
_SECRET_ENV_VARS = (
    "APCA_API_KEY_ID",
    "ALPACA_API_KEY",
    "APCA_API_SECRET_KEY",
    "ALPACA_SECRET_KEY",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
)
_XNYS_CAL: Any | None = None
MAX_EXECUTE_SPREAD_BPS = Decimal("50")
HYBRID_PEAKS_KEY = "HYBRID_PEAK_PRICES"


class CycleLockError(RuntimeError):
    """Raised when another paper cycle already holds paper_state/.cycle.lock."""


@contextmanager
def cycle_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire non-blocking exclusive flock to prevent overlapping scheduled cycles."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CycleLockError(
                f"Another paper cycle already holds lock {lock_path}; skipping overlap"
            ) from exc
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(f"pid={os.getpid()} ts={datetime.now(UTC).isoformat()}\n")
            handle.flush()
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

SLEEVE_ALLOCATION_USD = Decimal("30000")
DET_CORE_TICKERS: tuple[str, ...] = ("VTI", "SCHG", "IBIT", "SGOV")
HYBRID_SECTOR_UNIVERSE: tuple[str, ...] = ("XLK", "XLE", "XLF", "XLV", "XLI", "XLC")
HYBRID_TICKERS: tuple[str, ...] = (*HYBRID_SECTOR_UNIVERSE, "BIL")
PURE_AI_TICKERS: tuple[str, ...] = ("IWM", "EFA", "VWO", "GLDM", "SHY")


@dataclass(frozen=True)
class SleeveUniverse:
    sleeve_id: str
    paradigm: Paradigm
    allocated_cash: Decimal
    tickers: tuple[str, ...]


DEFAULT_SLEEVE_UNIVERSES: tuple[SleeveUniverse, ...] = (
    SleeveUniverse(
        sleeve_id="DET_CORE_IBIT",
        paradigm=Paradigm.DETERMINISTIC,
        allocated_cash=SLEEVE_ALLOCATION_USD,
        tickers=DET_CORE_TICKERS,
    ),
    SleeveUniverse(
        sleeve_id="HYBRID_CATALYST_AI",
        paradigm=Paradigm.HYBRID_AI_VETO,
        allocated_cash=SLEEVE_ALLOCATION_USD,
        tickers=HYBRID_TICKERS,
    ),
    SleeveUniverse(
        sleeve_id="PURE_AI_PM",
        paradigm=Paradigm.PURE_AI,
        allocated_cash=SLEEVE_ALLOCATION_USD,
        tickers=PURE_AI_TICKERS,
    ),
)


def _get_xnys() -> Any:
    global _XNYS_CAL
    if _XNYS_CAL is None:
        _XNYS_CAL = xcals.get_calendar("XNYS")
    return _XNYS_CAL


def is_within_rth_execution_window(
    now_utc: datetime,
    *,
    open_buffer_minutes: int = 5,
    close_buffer_minutes: int = 2,
) -> tuple[bool, str]:
    """Check dynamic XNYS session window [open+5m, close-2m], handling early closes."""
    cal = _get_xnys()
    ts = pd.Timestamp(now_utc)
    if ts.tz is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    # Convert to ET calendar date for session lookup
    et_date = ts.tz_convert("America/New_York").date().isoformat()
    if not bool(cal.is_session(et_date)):
        return False, f"non_trading_day:{et_date}"
    session_open = cal.session_open(et_date).tz_convert("UTC")
    session_close = cal.session_close(et_date).tz_convert("UTC")
    window_start = session_open + timedelta(minutes=open_buffer_minutes)
    window_end = session_close - timedelta(minutes=close_buffer_minutes)
    if ts < window_start:
        return False, f"before_window_open:{window_start.isoformat()}"
    if ts > window_end:
        return False, f"after_window_close:{window_end.isoformat()}"
    return True, f"open_until:{window_end.isoformat()}"


def verify_disjoint_universes(universes: tuple[SleeveUniverse, ...]) -> None:
    """Assert pairwise disjoint ticker sets across all virtual sleeves."""
    seen: dict[str, str] = {}
    for uni in universes:
        for ticker in uni.tickers:
            owner = seen.get(ticker)
            if owner is not None:
                raise ValueError(f"Ticker {ticker} duplicated across {owner} and {uni.sleeve_id}")
            seen[ticker] = uni.sleeve_id


def _assert_no_secrets_leaked(serialized: str) -> None:
    for name in _SECRET_ENV_VARS:
        val = os.environ.get(name, "")
        if len(val) >= 6 and val in serialized:
            raise RuntimeError(f"Refusing to write output containing value of {name}")


def _resolve_paper_base_url() -> str:
    env_base = os.environ.get("APCA_API_BASE_URL") or ALPACA_PAPER_BASE_URL
    assert_alpaca_paper_url(env_base)
    return env_base


def _round_penny(price: Decimal) -> Decimal:
    return price.quantize(Decimal("0.01"))


def _whole_share_qty(allocation_usd: Decimal, ref_price: Decimal) -> Decimal:
    if ref_price <= 0:
        return Decimal("0")
    return (allocation_usd / ref_price).to_integral_value(rounding=ROUND_FLOOR)


def compute_delta_orders(
    sleeve_id: str,
    target_weights: dict[str, float],
    sleeve_nav: Decimal,
    held_positions: dict[str, tuple[Decimal, Decimal]],
    ref_prices: dict[str, Decimal],
    *,
    universe: tuple[str, ...],
    session_date: date,
    drift_tol_dollars: Decimal = Decimal("100"),
    exit_reasons: dict[str, str] | None = None,
    bid_prices: dict[str, Decimal] | None = None,
    ask_prices: dict[str, Decimal] | None = None,
) -> list[SleeveSignal]:
    """Build whole-share DAY LIMIT delta orders (sells before buys); skip dust inside tolerance."""
    exits = exit_reasons or {}
    sells: list[SleeveSignal] = []
    buys: list[SleeveSignal] = []
    all_syms = sorted(set(universe) | set(held_positions.keys()) | set(target_weights.keys()))
    for sym in all_syms:
        price = ref_prices.get(sym)
        if price is None or price <= 0:
            continue
        weight = max(0.0, float(target_weights.get(sym, 0.0)))
        target_qty = _whole_share_qty(sleeve_nav * Decimal(str(weight)), price)
        held_qty = held_positions.get(sym, (Decimal("0"), Decimal("0")))[0]
        delta = target_qty - held_qty
        if delta == 0:
            continue
        is_explicit_exit = sym in exits or (delta < 0 and target_qty == 0)
        if not is_explicit_exit and abs(delta) * price < drift_tol_dollars:
            continue
        if delta < 0:
            base_px = (bid_prices or {}).get(sym, price)
            limit_px = (
                _round_penny(base_px * Decimal("0.999"))
                if sym in exits
                else _round_penny(base_px)
            )
            sells.append(
                SleeveSignal(
                    sleeve_id=sleeve_id,
                    symbol=sym,
                    side=OrderSide.SELL,
                    order_type=OrderType.LIMIT,
                    qty=abs(delta),
                    limit_price=limit_px,
                    reason=exits.get(sym, f"delta_sell target_weight={weight:.4f}"),
                    is_exit_or_stop=True,
                    signal_id=f"{sleeve_id}-{session_date.isoformat()}-sell-{sym}",
                )
            )
        else:
            base_px = (ask_prices or {}).get(sym, price)
            limit_px = _round_penny(base_px)
            buys.append(
                SleeveSignal(
                    sleeve_id=sleeve_id,
                    symbol=sym,
                    side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    qty=delta,
                    limit_price=limit_px,
                    reason=f"delta_buy target_weight={weight:.4f}",
                    is_exit_or_stop=False,
                    signal_id=f"{sleeve_id}-{session_date.isoformat()}-buy-{sym}",
                )
            )
    return [*sells, *buys]


def _format_sleeve_snapshot(ledger: VirtualSleeveLedger) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for sleeve in ledger.list_sleeves():
        positions = ledger.get_positions(sleeve.sleeve_id)
        rows.append(
            {
                "sleeve_id": sleeve.sleeve_id,
                "paradigm": sleeve.paradigm,
                "account_trading_type": sleeve.account_trading_type,
                "status": sleeve.status,
                "allocated_cash": format(sleeve.allocated_cash, "f"),
                "settled_cash": format(sleeve.settled_cash, "f"),
                "unsettled_cash": format(ledger.unsettled_cash_total(sleeve.sleeve_id), "f"),
                "peak_nav": format(sleeve.peak_nav, "f"),
                "session_start_nav": format(sleeve.session_start_nav, "f"),
                "session_date": sleeve.session_date.isoformat(),
                "max_drawdown_pct": format(sleeve.max_drawdown_pct, "f"),
                "max_daily_loss_pct": format(sleeve.max_daily_loss_pct, "f"),
                "max_gross_exposure": format(sleeve.max_gross_exposure, "f"),
                "positions": {
                    sym: {"qty": format(qty, "f"), "avg_cost": format(cost, "f")}
                    for sym, (qty, cost) in sorted(positions.items())
                },
                "reserved_buy_notional": format(
                    ledger.reserved_buy_notional(sleeve.sleeve_id), "f"
                ),
            }
        )
    return rows


def _ensure_default_sleeves(ledger: VirtualSleeveLedger, session_date: date) -> None:
    verify_disjoint_universes(DEFAULT_SLEEVE_UNIVERSES)
    for uni in DEFAULT_SLEEVE_UNIVERSES:
        ledger.register_sleeve(
            uni.sleeve_id,
            uni.paradigm.value,
            uni.allocated_cash,
            session_date=session_date,
            max_gross_exposure=uni.allocated_cash,
            short_hold=False,
            account_trading_type="limited_margin",
            max_drawdown_pct=Decimal("0.15"),
            max_daily_loss_pct=Decimal("0.03"),
        )


def _sleeve_nav_and_weights(
    ledger: VirtualSleeveLedger, sleeve_id: str, ref_prices: dict[str, Decimal]
) -> tuple[Decimal, dict[str, float]]:
    state = ledger.get_sleeve(sleeve_id)
    positions = ledger.get_positions(sleeve_id)
    mv_by_sym: dict[str, Decimal] = {
        sym: qty * ref_prices.get(sym, avg_cost)
        for sym, (qty, avg_cost) in positions.items()
    }
    nav = (
        state.settled_cash
        + ledger.unsettled_cash_total(sleeve_id)
        + sum(mv_by_sym.values(), Decimal("0"))
    )
    weights = {sym: float(mv / nav) for sym, mv in mv_by_sym.items()} if nav > 0 else {}
    return nav, weights


async def _fetch_reference_prices(
    adapter: AlpacaPaperAdapter,
    tickers: tuple[str, ...],
    *,
    clock_is_open: bool,
) -> dict[str, dict[str, Any]]:
    refs: dict[str, dict[str, Any]] = {}
    for sym in tickers:
        entry: dict[str, Any] = {"symbol": sym, "price": None, "source": "unavailable"}
        quote: Quote | None = None
        try:
            q = await adapter.get_latest_quote(sym)
            if q.bid > 0 and q.ask >= q.bid:
                quote = q
                spread_bps = float(q.spread_bps)
                entry = {
                    "symbol": sym,
                    "bid": format(q.bid, "f"),
                    "ask": format(q.ask, "f"),
                    "price": format(q.ask, "f"),
                    "spread_bps": round(spread_bps, 2),
                    "spread_collar_ok": spread_bps <= float(MAX_EXECUTE_SPREAD_BPS),
                    "as_of": q.as_of.isoformat(),
                    "is_rth": q.is_rth,
                    "source": "live_rth_quote" if clock_is_open else "after_hours_quote",
                }
        except BrokerError:
            quote = None

        if quote is None:
            try:
                bar = await adapter.get_latest_bar_close(sym)
                if bar is not None:
                    close_price, bar_ts = bar
                    entry = {
                        "symbol": sym,
                        "price": format(close_price, "f"),
                        "spread_bps": None,
                        "spread_collar_ok": False,
                        "as_of": bar_ts.isoformat(),
                        "is_rth": False,
                        "source": "after_hours_reference",
                    }
            except BrokerError as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
        refs[sym] = entry
    return refs


def _series_from_bars(bars_by_sym: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
    return {
        sym: df["Close"].astype(float)
        for sym, df in bars_by_sym.items()
        if not df.empty and "Close" in df.columns
    }


def _hl_from_bars(bars_by_sym: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    return {
        sym: df[["High", "Low", "Close"]].astype(float)
        for sym, df in bars_by_sym.items()
        if not df.empty and {"High", "Low", "Close"}.issubset(df.columns)
    }


def update_hybrid_peaks(
    prev_peaks: dict[str, float],
    hyb_actions: list[dict[str, Any]],
    hyb_pos: dict[str, tuple[Decimal, Decimal]],
    exit_reasons: dict[str, str],
) -> dict[str, float]:
    """Retain trailing-stop peaks only for currently held, non-exiting hybrid positions."""
    held_active = {
        sym for sym, (qty, _) in hyb_pos.items() if qty > 0 and sym not in exit_reasons
    }
    new_peaks: dict[str, float] = {
        sym: px for sym, px in prev_peaks.items() if sym in held_active
    }
    for act in hyb_actions:
        sym = str(act.get("symbol", ""))
        peak = act.get("peak_price")
        if sym in held_active and peak is not None:
            new_peaks[sym] = max(new_peaks.get(sym, 0.0), float(peak))
    return new_peaks


def filter_execute_spread_collar(
    sigs: list[SleeveSignal],
    refs: dict[str, dict[str, Any]],
    *,
    max_spread_bps: Decimal = MAX_EXECUTE_SPREAD_BPS,
) -> tuple[list[SleeveSignal], list[str]]:
    """Fail-closed RTH spread collar for --execute: require live RTH quote <= max_spread_bps."""
    kept: list[SleeveSignal] = []
    blocked_spread: list[str] = []
    for s in sigs:
        info = refs.get(s.symbol, {})
        spread = info.get("spread_bps")
        is_rth = bool(info.get("is_rth", False))
        if spread is None:
            blocked_spread.append(f"{s.sleeve_id}:{s.symbol}:missing_quote_spread")
            continue
        if not is_rth:
            blocked_spread.append(f"{s.sleeve_id}:{s.symbol}:non_rth_quote")
            continue
        if Decimal(str(spread)) > max_spread_bps:
            blocked_spread.append(
                f"{s.sleeve_id}:{s.symbol}:spread_{spread}_bps_gt_{max_spread_bps}"
            )
            continue
        kept.append(s)
    return kept, blocked_spread


def _load_peak_prices(ledger: VirtualSleeveLedger) -> dict[str, float]:
    raw = ledger.get_risk_value(HYBRID_PEAKS_KEY)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return {str(k): float(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


async def run_probe() -> dict[str, Any]:
    robinhood = await probe_robinhood_mcp()
    alpaca = probe_alpaca_paper_env()
    return {
        "schema_version": "1.0",
        "robinhood_mcp": robinhood,
        "alpaca_paper": alpaca,
    }


async def run_paper_status(*, db_path: Path = DEFAULT_PAPER_DB) -> dict[str, Any]:
    load_project_env()
    base_url = _resolve_paper_base_url()
    adapter = AlpacaPaperAdapter(base_url=base_url)
    try:
        account = await adapter.get_account()
        clock = await adapter.get_clock()
        positions = await adapter.get_positions()
        open_orders = await adapter.get_open_orders()
    finally:
        await adapter.aclose()

    ledger_info: dict[str, Any] = {"db_path": str(db_path), "initialized": db_path.exists()}
    if db_path.exists():
        with VirtualSleeveLedger(db_path) as ledger:
            ledger_info["global_halt"] = ledger.is_global_halt()
            ledger_info["global_halt_reason"] = ledger.get_global_halt_reason()
            ledger_info["sleeves"] = _format_sleeve_snapshot(ledger)
            ledger_info["open_orders"] = [
                o.model_dump(mode="json") for o in ledger.list_open_orders()
            ]
    return {
        "schema_version": "1.0",
        "checked_at": datetime.now(UTC).isoformat(),
        "alpaca_paper": {
            "base_url": base_url,
            "equity": format(account.equity, "f"),
            "cash": format(account.cash, "f"),
            "buying_power": format(account.buying_power, "f"),
            "settled_cash": (
                None if account.settled_cash is None else format(account.settled_cash, "f")
            ),
            "currency": account.currency,
            "clock": {
                "is_open": clock.is_open,
                "timestamp": clock.timestamp.isoformat(),
                "next_open": None if clock.next_open is None else clock.next_open.isoformat(),
                "next_close": None if clock.next_close is None else clock.next_close.isoformat(),
            },
            "positions_count": len(positions),
            "positions": [p.model_dump(mode="json") for p in positions],
            "open_orders_count": len(open_orders),
            "open_orders": [o.model_dump(mode="json") for o in open_orders],
        },
        "ledger": ledger_info,
    }


async def run_paper_cycle(
    *,
    execute: bool = False,
    db_path: Path = DEFAULT_PAPER_DB,
    output_path: Path = DEFAULT_DRYRUN_OUTPUT,
    research_output: Path = DEFAULT_RESEARCH_PACKET,
    decisions_path: Path = DEFAULT_AI_DECISIONS_PATH,
    adapter: AlpacaPaperAdapter | None = None,
    bars_override: dict[str, pd.DataFrame] | None = None,
    allow_yfinance: bool = True,
    sec_enabled: bool = False,
    now_override: datetime | None = None,
) -> dict[str, Any]:
    """Run live-signal 3-way Alpaca Paper cycle (dry-run default; execute strictly paper/RTH)."""
    load_project_env()
    base_url = _resolve_paper_base_url()
    verify_disjoint_universes(DEFAULT_SLEEVE_UNIVERSES)

    owns_adapter = adapter is None
    broker = adapter or AlpacaPaperAdapter(base_url=base_url)
    now = now_override or datetime.now(UTC)
    lock_path = db_path.parent / ".cycle.lock"
    try:
        with cycle_file_lock(lock_path):
            account = await broker.get_account()
            clock = await broker.get_clock()
            broker_positions = await broker.get_positions()
            broker_open_orders = await broker.get_open_orders()
            all_tickers = tuple(t for u in DEFAULT_SLEEVE_UNIVERSES for t in u.tickers)
            refs = await _fetch_reference_prices(broker, all_tickers, clock_is_open=clock.is_open)
            return await _run_paper_cycle_locked(
                execute=execute,
                db_path=db_path,
                output_path=output_path,
                research_output=research_output,
                decisions_path=decisions_path,
                broker=broker,
                base_url=base_url,
                account=account,
                clock=clock,
                broker_positions=broker_positions,
                broker_open_orders=broker_open_orders,
                all_tickers=all_tickers,
                refs=refs,
                now=now,
                bars_override=bars_override,
                allow_yfinance=allow_yfinance,
                sec_enabled=sec_enabled,
            )
    finally:
        if owns_adapter:
            await broker.aclose()


async def _run_paper_cycle_locked(
    *,
    execute: bool,
    db_path: Path,
    output_path: Path,
    research_output: Path,
    decisions_path: Path,
    broker: AlpacaPaperAdapter,
    base_url: str,
    account: Any,
    clock: Any,
    broker_positions: list[Any],
    broker_open_orders: list[Any],
    all_tickers: tuple[str, ...],
    refs: dict[str, dict[str, Any]],
    now: datetime,
    bars_override: dict[str, pd.DataFrame] | None,
    allow_yfinance: bool,
    sec_enabled: bool,
) -> dict[str, Any]:
    if True:

        if bars_override is not None:
            bars_by_sym = bars_override
            packet: dict[str, Any] = {"symbols": {}, "macro": {}, "sec_edgar": {"status": "mock"}}
        else:
            packet, bars_by_sym = await collect_research_packet(
                broker,
                (*all_tickers, *EXTRA_RESEARCH_TICKERS),
                output_path=research_output,
                allow_yfinance=allow_yfinance,
                sec_enabled=sec_enabled,
            )

        prices_series = _series_from_bars(bars_by_sym)
        hl_frames = _hl_from_bars(bars_by_sym)
        ref_dec: dict[str, Decimal] = {
            sym: Decimal(str(info["price"]))
            for sym, info in refs.items()
            if info["price"] is not None
        }
        bid_dec: dict[str, Decimal] = {
            sym: Decimal(str(info["bid"]))
            for sym, info in refs.items()
            if info.get("bid") is not None
        }
        ask_dec: dict[str, Decimal] = {
            sym: Decimal(str(info["ask"]))
            for sym, info in refs.items()
            if info.get("ask") is not None
        }
        # Fill missing reference prices from daily close for signal sizing in dry-run
        for sym, s in prices_series.items():
            if sym in all_tickers and sym not in ref_dec and not s.empty:
                ref_dec[sym] = Decimal(str(round(float(s.iloc[-1]), 2)))
                if refs.get(sym, {}).get("price") is None:
                    refs[sym] = {
                        "symbol": sym,
                        "price": format(ref_dec[sym], "f"),
                        "spread_bps": None,
                        "spread_collar_ok": False,
                        "is_rth": False,
                        "source": "daily_bar_close",
                    }

        session_date = clock.timestamp.date()
        provider = default_decision_provider(decisions_path, now_fn=lambda: now)
        veto_adapter = VetoClientAdapter(provider)

        with VirtualSleeveLedger(
            db_path, default_account_trading_type="limited_margin"
        ) as ledger:
            _ensure_default_sleeves(ledger, session_date)
            det_nav, det_weights = _sleeve_nav_and_weights(ledger, "DET_CORE_IBIT", ref_dec)
            hyb_nav, _ = _sleeve_nav_and_weights(ledger, "HYBRID_CATALYST_AI", ref_dec)
            ai_nav, _ = _sleeve_nav_and_weights(ledger, "PURE_AI_PM", ref_dec)

            det_pos = ledger.get_positions("DET_CORE_IBIT")
            hyb_pos = ledger.get_positions("HYBRID_CATALYST_AI")
            ai_pos = ledger.get_positions("PURE_AI_PM")
            peak_prices = _load_peak_prices(ledger)
            effective_peaks = {
                **{sym: float(avg_cost) for sym, (qty, avg_cost) in hyb_pos.items() if qty > 0},
                **peak_prices,
            }

            det_targets, det_meta = compute_passive_core_plus_ibit_targets(
                prices_series,
                det_weights if det_weights else None,
                high_low_by_sym=hl_frames,
            )
            hyb_targets, hyb_actions, hyb_meta = compute_sector_momentum_targets(
                prices_series,
                hl_frames,
                {sym: float(q) for sym, (q, _) in hyb_pos.items()},
                effective_peaks,
                universe=HYBRID_SECTOR_UNIVERSE,
                cash_symbol="BIL",
            )
            exit_reasons = {
                str(act["symbol"]): str(act["reason"])
                for act in hyb_actions
                if act.get("is_exit") is True
            }
            # Persist trailing-stop peaks only for held positions not exiting (clear stopped/exited)
            new_peaks = update_hybrid_peaks(effective_peaks, hyb_actions, hyb_pos, exit_reasons)
            if execute:
                ledger.set_risk_value(HYBRID_PEAKS_KEY, json.dumps(new_peaks), ts=now)

            det_signals = (
                compute_delta_orders(
                    "DET_CORE_IBIT",
                    det_targets,
                    det_nav,
                    det_pos,
                    ref_dec,
                    universe=DET_CORE_TICKERS,
                    session_date=session_date,
                    bid_prices=bid_dec,
                    ask_prices=ask_dec,
                )
                if det_meta.get("should_rebalance", True)
                else []
            )
            hyb_signals = compute_delta_orders(
                "HYBRID_CATALYST_AI",
                hyb_targets,
                hyb_nav,
                hyb_pos,
                ref_dec,
                universe=HYBRID_TICKERS,
                session_date=session_date,
                exit_reasons=exit_reasons,
                bid_prices=bid_dec,
                ask_prices=ask_dec,
            )
            ai_plan = await provider.plan_sleeve("PURE_AI_PM", packet, session_date)
            ai_signals = build_pure_ai_signals_from_plan(
                ai_plan,
                allowed_tickers=PURE_AI_TICKERS,
                allocated_cash=ai_nav,
                ref_prices=ref_dec,
                session_date=session_date,
                held_positions=ai_pos,
                bid_prices=bid_dec,
                ask_prices=ask_dec,
            )

            ledger_positions: dict[str, str] = {}
            for uni in DEFAULT_SLEEVE_UNIVERSES:
                for sym, (qty, _) in ledger.get_positions(uni.sleeve_id).items():
                    ledger_positions[sym] = f"{uni.sleeve_id}:{format(qty, 'f')}"
            broker_pos_map = {p.symbol: format(p.qty, "f") for p in broker_positions}
            reconciliation = {
                "matched": sorted(set(broker_pos_map) & set(ledger_positions)),
                "broker_only_positions": {
                    s: broker_pos_map[s]
                    for s in sorted(set(broker_pos_map) - set(ledger_positions))
                },
                "ledger_only_positions": {
                    s: ledger_positions[s]
                    for s in sorted(set(ledger_positions) - set(broker_pos_map))
                },
                "broker_open_orders_count": len(broker_open_orders),
            }
            sleeves_snapshot = _format_sleeve_snapshot(ledger)
            global_halt = ledger.is_global_halt()

        window_ok, window_reason = is_within_rth_execution_window(now)
        all_signals = [*det_signals, *hyb_signals, *ai_signals]

        if not execute:
            validated_orders: list[dict[str, Any]] = []
            sleeve_notes: list[dict[str, Any]] = [
                {
                    "sleeve_id": "DET_CORE_IBIT",
                    "status": "rebalance" if det_signals else "hold_within_band",
                    "targets": det_targets,
                    "meta": det_meta,
                },
                {
                    "sleeve_id": "HYBRID_CATALYST_AI",
                    "status": "evaluated",
                    "targets": hyb_targets,
                    "actions": hyb_actions,
                    "meta": hyb_meta,
                },
                {
                    "sleeve_id": "PURE_AI_PM",
                    "status": "plan_loaded" if ai_signals else ai_plan.rationale,
                    "provider_source": ai_plan.source,
                    "tickers": list(PURE_AI_TICKERS),
                },
            ]
            with tempfile.TemporaryDirectory(prefix="drift_dryrun_") as tmpdir:
                scratch_db = Path(tmpdir) / "sleeves.sqlite"
                shutil.copy2(db_path, scratch_db)
                with VirtualSleeveLedger(
                    scratch_db, default_account_trading_type="limited_margin"
                ) as sim_ledger:
                    for sig in all_signals:
                        if (
                            sig.sleeve_id == "HYBRID_CATALYST_AI"
                            and not sig.is_exit_or_stop
                            and sig.side == OrderSide.BUY
                        ):
                            allow = await veto_adapter.should_allow_entry(
                                sig, {"session_date": session_date.isoformat()}
                            )
                            if not allow:
                                validated_orders.append(
                                    {
                                        "sleeve_id": sig.sleeve_id,
                                        "symbol": sig.symbol,
                                        "side": sig.side.value,
                                        "qty": None if sig.qty is None else format(sig.qty, "f"),
                                        "status": "SKIPPED_AI_VETO_FAIL_CLOSED",
                                        "detail": "entry vetoed or provider unavailable",
                                    }
                                )
                                continue
                        spec = OrderSpec(
                            sleeve_id=sig.sleeve_id,
                            symbol=sig.symbol,
                            side=sig.side,
                            order_type=sig.order_type,
                            qty=sig.qty,
                            notional=sig.notional,
                            limit_price=sig.limit_price,
                            time_in_force=TimeInForce.DAY,
                            signal_id=sig.signal_id,
                        )
                        ref_info = refs.get(sig.symbol, {"source": "unavailable"})
                        status = "READY_DRY_RUN"
                        detail = sig.reason
                        if ref_info.get("spread_bps") is None:
                            detail = (
                                f"{detail}; note=missing live quote spread "
                                "(blocked on --execute)"
                            )
                        elif not ref_info.get("is_rth", False):
                            detail = (
                                f"{detail}; note=non-RTH quote "
                                f"(spread {ref_info['spread_bps']} bps; blocked on --execute)"
                            )
                        elif not ref_info.get("spread_collar_ok", False):
                            detail = (
                                f"{detail}; note=spread {ref_info['spread_bps']} bps "
                                f"> {MAX_EXECUTE_SPREAD_BPS} bps collar (blocked on --execute)"
                            )
                        try:
                            validate_broker_order_constraints(spec, None)
                            assert spec.limit_price is not None
                            sim_ledger.reserve_order(
                                spec, spec.limit_price, marks=ref_dec, as_of=now
                            )
                        except (OrderConstraintError, LedgerRejectionError) as exc:
                            status = "BLOCKED"
                            detail = f"{type(exc).__name__}: {exc}"
                        validated_orders.append(
                            {
                                "sleeve_id": spec.sleeve_id,
                                "symbol": spec.symbol,
                                "side": spec.side.value,
                                "order_type": spec.order_type.value,
                                "qty": None if spec.qty is None else format(spec.qty, "f"),
                                "limit_price": (
                                    None
                                    if spec.limit_price is None
                                    else format(spec.limit_price, "f")
                                ),
                                "time_in_force": spec.time_in_force.value,
                                "is_exit_or_stop": sig.is_exit_or_stop,
                                "client_order_id": spec.client_order_id,
                                "notional_estimate": (
                                    None
                                    if spec.qty is None or spec.limit_price is None
                                    else format(spec.qty * spec.limit_price, "f")
                                ),
                                "price_source": ref_info.get("source"),
                                "spread_bps": ref_info.get("spread_bps"),
                                "status": status,
                                "detail": detail,
                            }
                        )

            total_allocated = sum(
                (u.allocated_cash for u in DEFAULT_SLEEVE_UNIVERSES), Decimal("0")
            )
            ai_provenance = _extract_ai_provenance(provider, veto_adapter, ai_plan)
            report: dict[str, Any] = {
                "schema_version": "1.0",
                "mode": "dry_run",
                "executed_orders": 0,
                "ran_at": now.isoformat(),
                "rth_window": {"open": window_ok, "reason": window_reason},
                "max_execute_spread_bps": format(MAX_EXECUTE_SPREAD_BPS, "f"),
                "paper_db_path": str(db_path),
                "ai_provenance": ai_provenance,
                "alpaca_paper": {
                    "base_url": base_url,
                    "equity": format(account.equity, "f"),
                    "cash": format(account.cash, "f"),
                    "buying_power": format(account.buying_power, "f"),
                    "allocated_to_sleeves": format(total_allocated, "f"),
                    "unallocated_cash_buffer": format(account.cash - total_allocated, "f"),
                    "clock": {
                        "is_open": clock.is_open,
                        "timestamp": clock.timestamp.isoformat(),
                        "next_open": (
                            None if clock.next_open is None else clock.next_open.isoformat()
                        ),
                        "next_close": (
                            None if clock.next_close is None else clock.next_close.isoformat()
                        ),
                    },
                },
                "global_halt": global_halt,
                "disjoint_universes": {
                    u.sleeve_id: {
                        "paradigm": u.paradigm.value,
                        "allocated_cash": format(u.allocated_cash, "f"),
                        "account_trading_type": "limited_margin",
                        "tickers": list(u.tickers),
                    }
                    for u in DEFAULT_SLEEVE_UNIVERSES
                },
                "reference_prices": refs,
                "proposed_orders": validated_orders,
                "sleeve_notes": sleeve_notes,
                "reconciliation": reconciliation,
                "sleeves": sleeves_snapshot,
            }
            serialized = json.dumps(report, indent=2, sort_keys=True, default=str) + "\n"
            _assert_no_secrets_leaked(serialized)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(serialized, encoding="utf-8")
            return report

        # --execute path: strictly paper-api, RTH window, and <=50 bps spread collar.
        assert_alpaca_paper_url(base_url)
        if not clock.is_open or not window_ok:
            return {
                "schema_version": "1.0",
                "mode": "execute",
                "executed_orders": 0,
                "status": "SKIPPED_MARKET_CLOSED",
                "rth_window": {"open": window_ok, "reason": window_reason},
                "next_open": None if clock.next_open is None else clock.next_open.isoformat(),
            }

        det_exec, b1 = filter_execute_spread_collar(det_signals, refs)
        hyb_exec, b2 = filter_execute_spread_collar(hyb_signals, refs)
        ai_exec, b3 = filter_execute_spread_collar(ai_signals, refs)

        class _StaticStrat:
            def __init__(self, sigs: list[SleeveSignal]) -> None:
                self._sigs = sigs

            async def generate_signals(
                self, sleeve_id: str, marks: dict[str, Decimal], s_date: date
            ) -> list[SleeveSignal]:
                return list(self._sigs)

        class _StaticAi:
            def __init__(self, sigs: list[SleeveSignal]) -> None:
                self._sigs = sigs

            async def decide(
                self, sleeve_id: str, marks: dict[str, Decimal], s_date: date
            ) -> list[SleeveSignal]:
                return list(self._sigs)

        with VirtualSleeveLedger(
            db_path, default_account_trading_type="limited_margin"
        ) as ledger:
            runner = PaperRunner(
                ledger,
                broker,
                [
                    PaperSleeveConfig(
                        sleeve_id="DET_CORE_IBIT",
                        paradigm=Paradigm.DETERMINISTIC,
                        allocated_cash=SLEEVE_ALLOCATION_USD,
                        account_trading_type="limited_margin",
                        strategy=_StaticStrat(det_exec),
                    ),
                    PaperSleeveConfig(
                        sleeve_id="HYBRID_CATALYST_AI",
                        paradigm=Paradigm.HYBRID_AI_VETO,
                        allocated_cash=SLEEVE_ALLOCATION_USD,
                        account_trading_type="limited_margin",
                        strategy=_StaticStrat(hyb_exec),
                        veto_client=veto_adapter,
                    ),
                    PaperSleeveConfig(
                        sleeve_id="PURE_AI_PM",
                        paradigm=Paradigm.PURE_AI,
                        allocated_cash=SLEEVE_ALLOCATION_USD,
                        account_trading_type="limited_margin",
                        ai_client=_StaticAi(ai_exec),
                    ),
                ],
                initial_session_date=session_date,
            )
            cycle = await runner.run_cycle(session_date=session_date, as_of=now, marks=ref_dec)
            ai_provenance = _extract_ai_provenance(provider, veto_adapter, ai_plan)
            ledger.append_audit("AI_DECISION_PROVENANCE", ai_provenance, ts=now)
        return {
            "schema_version": "1.0",
            "mode": "execute",
            "executed_orders": len(cycle.submitted),
            "halted": cycle.halted,
            "ai_provenance": ai_provenance,
            "submitted": [o.model_dump(mode="json") for o in cycle.submitted],
            "skipped_veto": cycle.skipped_veto,
            "blocked": [*b1, *b2, *b3, *cycle.blocked],
            "errors": cycle.errors,
        }


def _extract_ai_provenance(
    provider: Any, veto_adapter: VetoClientAdapter, ai_plan: Any
) -> dict[str, Any]:
    if isinstance(provider, FileDecisionProvider):
        prov = dict(provider.last_provenance)
    else:
        prov = {
            "source": type(provider).__name__,
            "status": "non_file_provider",
            "generated_at": None,
            "age_hours": None,
        }
    prov["veto_decisions"] = {
        sym: dec.model_dump(mode="json") for sym, dec in veto_adapter.decisions
    }
    prov["plan_rationale"] = ai_plan.rationale
    prov["plan_orders_count"] = (
        len(ai_plan.target_weights) if ai_plan.target_weights is not None else len(ai_plan.orders)
    )
    return prov


async def run_collect_research(
    *,
    output_path: Path = DEFAULT_RESEARCH_PACKET,
    sec_enabled: bool = True,
) -> dict[str, Any]:
    load_project_env()
    adapter = AlpacaPaperAdapter(base_url=_resolve_paper_base_url())
    all_tickers = tuple(t for u in DEFAULT_SLEEVE_UNIVERSES for t in u.tickers)
    try:
        packet, _ = await collect_research_packet(
            adapter,
            (*all_tickers, *EXTRA_RESEARCH_TICKERS),
            output_path=output_path,
            sec_enabled=sec_enabled,
        )
        return packet
    finally:
        await adapter.aclose()


async def run_reconcile(*, db_path: Path = DEFAULT_PAPER_DB) -> dict[str, Any]:
    load_project_env()
    adapter = AlpacaPaperAdapter(base_url=_resolve_paper_base_url())
    lock_path = db_path.parent / ".cycle.lock"
    try:
        with cycle_file_lock(lock_path):
            with VirtualSleeveLedger(
                db_path, default_account_trading_type="limited_margin"
            ) as ledger:
                _ensure_default_sleeves(ledger, datetime.now(UTC).date())
                report = await reconcile_paper_account(adapter, ledger)
                return report.to_dict()
    finally:
        await adapter.aclose()


async def run_scoreboard(
    *,
    db_path: Path = DEFAULT_PAPER_DB,
    output_path: Path = DEFAULT_SCOREBOARD_OUTPUT,
) -> dict[str, Any]:
    load_project_env()
    adapter = AlpacaPaperAdapter(base_url=_resolve_paper_base_url())
    all_tickers = tuple(t for u in DEFAULT_SLEEVE_UNIVERSES for t in u.tickers)
    try:
        clock = await adapter.get_clock()
        refs = await _fetch_reference_prices(
            adapter, (*all_tickers, "SPY"), clock_is_open=clock.is_open
        )
    finally:
        await adapter.aclose()
    ref_dec = {
        sym: Decimal(str(info["price"]))
        for sym, info in refs.items()
        if info["price"] is not None
    }
    spy_ref = ref_dec.pop("SPY", None)
    with VirtualSleeveLedger(db_path, default_account_trading_type="limited_margin") as ledger:
        _ensure_default_sleeves(ledger, datetime.now(UTC).date())
        return build_scoreboard(ledger, ref_dec, spy_ref=spy_ref, output_path=output_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Drift v2 broker feasibility and paper CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    probe_cmd = sub.add_parser("probe", help="Run live read-only Robinhood MCP & Alpaca probe")
    probe_cmd.add_argument("--output", type=Path, default=DEFAULT_PROBE_OUTPUT)

    research_cmd = sub.add_parser("collect-research", help="Collect live daily research packet")
    research_cmd.add_argument("--output", type=Path, default=DEFAULT_RESEARCH_PACKET)
    research_cmd.add_argument("--no-sec", action="store_true")

    status_cmd = sub.add_parser("paper-status", help="Read live Alpaca Paper & WAL sleeve state")
    status_cmd.add_argument("--db", type=Path, default=DEFAULT_PAPER_DB)

    reconcile_cmd = sub.add_parser("reconcile", help="Reconcile Alpaca Paper vs WAL ledger")
    reconcile_cmd.add_argument("--db", type=Path, default=DEFAULT_PAPER_DB)

    board_cmd = sub.add_parser("scoreboard", help="Write 3-way live paper scoreboard JSON")
    board_cmd.add_argument("--db", type=Path, default=DEFAULT_PAPER_DB)
    board_cmd.add_argument("--output", type=Path, default=DEFAULT_SCOREBOARD_OUTPUT)

    cycle_cmd = sub.add_parser("paper-cycle", help="Run 3-way disjoint-sleeve Alpaca Paper cycle")
    mode_group = cycle_cmd.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true")
    mode_group.add_argument("--execute", action="store_true")
    cycle_cmd.add_argument("--db", type=Path, default=DEFAULT_PAPER_DB)
    cycle_cmd.add_argument("--output", type=Path, default=DEFAULT_DRYRUN_OUTPUT)
    cycle_cmd.add_argument("--research-output", type=Path, default=DEFAULT_RESEARCH_PACKET)
    cycle_cmd.add_argument(
        "--decisions-file",
        "--decisions",
        dest="decisions_file",
        type=Path,
        default=DEFAULT_AI_DECISIONS_PATH,
    )

    val_cmd = sub.add_parser(
        "validate-ai-decisions",
        help="Validate ai_decisions.json schema, <=18h UTC freshness, and disjoint tickers",
    )
    val_cmd.add_argument("--file", type=Path, default=DEFAULT_AI_DECISIONS_PATH)
    val_cmd.add_argument("--ttl-hours", type=float, default=DEFAULT_AI_DECISIONS_TTL_HOURS)

    learn_cmd = sub.add_parser(
        "learning-review",
        help="Read-only live attribution, counterfactual AI veto & governance review",
    )
    learn_cmd.add_argument("--db", type=Path, default=DEFAULT_PAPER_DB)
    learn_cmd.add_argument("--research", type=Path, default=DEFAULT_RESEARCH_PACKET)
    learn_cmd.add_argument("--ledger", type=Path, default=DEFAULT_EXPERIMENT_LEDGER)
    learn_cmd.add_argument("--out-json", type=Path, default=DEFAULT_LEARNING_JSON)
    learn_cmd.add_argument("--out-md", type=Path, default=DEFAULT_LEARNING_MD)
    learn_cmd.add_argument("--deployed-oos-cagr", type=float, default=None)
    learn_cmd.add_argument("--deployed-arm", type=str, default="PASSIVE_CORE_PLUS_IBIT_25")

    args = parser.parse_args(argv)
    if args.command == "probe":
        report = asyncio.run(run_probe())
        serialized = json.dumps(report, indent=2, sort_keys=True) + "\n"
        _assert_no_secrets_leaked(serialized)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized, encoding="utf-8")
        print(
            f"Wrote {args.output} | robinhood_mcp={report['robinhood_mcp']['auth_status']} | "
            f"alpaca_paper={report['alpaca_paper']['status']}"
        )
        return 0

    if args.command == "collect-research":
        packet = asyncio.run(
            run_collect_research(output_path=args.output, sec_enabled=not args.no_sec)
        )
        print(
            f"Wrote {args.output} | symbols={len(packet['symbols'])} | "
            f"sec={packet['sec_edgar']['status']}"
        )
        return 0

    if args.command == "paper-status":
        status_report = asyncio.run(run_paper_status(db_path=args.db))
        serialized = json.dumps(status_report, indent=2, sort_keys=True) + "\n"
        _assert_no_secrets_leaked(serialized)
        print(serialized, end="")
        return 0

    if args.command == "reconcile":
        try:
            rec = asyncio.run(run_reconcile(db_path=args.db))
        except CycleLockError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        serialized = json.dumps(rec, indent=2, sort_keys=True) + "\n"
        _assert_no_secrets_leaked(serialized)
        print(serialized, end="")
        return 0

    if args.command == "learning-review":
        review = run_learning_review(
            db_path=args.db,
            research_path=args.research,
            ledger_path=args.ledger,
            out_json=args.out_json,
            out_md=args.out_md,
            deployed_oos_cagr=args.deployed_oos_cagr,
            deployed_arm=args.deployed_arm,
        )
        print(
            f"Wrote {args.out_json} and {args.out_md} | "
            f"sleeves={len(review['sleeves'])} | "
            f"vetoes={review['ai_veto_attribution']['total_veto_events']} | "
            f"ledger={review['governance']['ledger_status']}"
        )
        return 0

    if args.command == "scoreboard":
        board = asyncio.run(run_scoreboard(db_path=args.db, output_path=args.output))
        print(
            f"Wrote {args.output} | total_nav={board['total_nav']} | "
            f"global_halt={board['global_halt']}"
        )
        return 0

    if args.command == "validate-ai-decisions":
        result = validate_ai_decisions_file(
            args.file,
            ttl_hours=float(args.ttl_hours),
            hybrid_tickers=HYBRID_SECTOR_UNIVERSE,
            pure_ai_tickers=PURE_AI_TICKERS,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["valid"] else 1

    if args.command == "paper-cycle":
        try:
            cycle_report = asyncio.run(
                run_paper_cycle(
                    execute=bool(args.execute),
                    db_path=args.db,
                    output_path=args.output,
                    research_output=args.research_output,
                    decisions_path=args.decisions_file,
                )
            )
        except CycleLockError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        serialized = json.dumps(cycle_report, indent=2, sort_keys=True, default=str) + "\n"
        _assert_no_secrets_leaked(serialized)
        if not args.execute:
            print(
                f"Wrote {args.output} | mode=dry_run | "
                f"proposed={len(cycle_report['proposed_orders'])} | "
                f"market_open={cycle_report['alpaca_paper']['clock']['is_open']} | "
                f"equity={cycle_report['alpaca_paper']['equity']}"
            )
        else:
            print(serialized, end="")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

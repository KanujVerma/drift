"""Strict zero-lookahead T+1 after-tax backtest engine."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

import numpy as np
import pandas as pd

from drift_v2.backtest.taxes import TaxLedger, TaxRates
from drift_v2.data.proxies import StitchedDataset

DEFAULT_SLIPPAGE_BPS: dict[str, float] = {
    "IBIT": 4.0,
    "ETHA": 4.0,
    "BTC-USD": 95.0,
    "ETH-USD": 95.0,
}


def default_slippage_bps(ticker: str) -> float:
    """Return 1x baseline one-way slippage in bps for a ticker."""
    return DEFAULT_SLIPPAGE_BPS.get(ticker.upper(), 3.0)


@dataclass
class MarketPanel:
    """Aligned read-only numpy arrays for fast, zero-lookahead backtest simulation."""

    dates: pd.DatetimeIndex
    tickers: tuple[str, ...]
    opens: dict[str, np.ndarray]
    highs: dict[str, np.ndarray]
    lows: dict[str, np.ndarray]
    closes: dict[str, np.ndarray]
    dividends: dict[str, np.ndarray]
    splits: dict[str, np.ndarray]
    total_return: dict[str, np.ndarray]
    dtb3_annual: np.ndarray
    slippage_bps: dict[str, float]
    volumes: dict[str, np.ndarray] = field(default_factory=dict)
    splits_already_applied: bool = True

    def __post_init__(self) -> None:
        # Enforce immutability so zero-copy slices inside MarketView cannot mutate history.
        for mapping in (
            self.opens,
            self.highs,
            self.lows,
            self.closes,
            self.dividends,
            self.splits,
            self.total_return,
            self.volumes,
        ):
            for arr in mapping.values():
                arr.setflags(write=False)
        self.dtb3_annual.setflags(write=False)


def _compute_causal_total_return(
    closes: np.ndarray,
    dividends: np.ndarray,
    splits: np.ndarray,
    splits_already_applied: bool,
) -> np.ndarray:
    """Build causal total-return index using only info available up to each session t."""
    n = len(closes)
    tr = np.full(n, np.nan, dtype="float64")
    started = False
    for t in range(n):
        c = closes[t]
        if not math.isfinite(c) or c <= 0.0:
            continue
        if not started:
            tr[t] = 1.0
            started = True
            continue
        prev_c = closes[t - 1]
        prev_tr = tr[t - 1]
        if not math.isfinite(prev_c) or prev_c <= 0.0 or not math.isfinite(prev_tr):
            tr[t] = 1.0
            continue
        div = dividends[t] if math.isfinite(dividends[t]) else 0.0
        sp = (
            splits[t]
            if (not splits_already_applied and math.isfinite(splits[t]) and splits[t] > 0.0)
            else 1.0
        )
        tr[t] = prev_tr * ((c * sp + div) / prev_c)
    return tr


def build_market_panel(
    frames: dict[str, pd.DataFrame],
    dtb3_pct: pd.Series,
    calendar_dates: pd.DatetimeIndex | None = None,
    slippage_overrides: dict[str, float] | None = None,
    splits_already_applied: bool = True,
) -> MarketPanel:
    """Align per-ticker OHLCV/dividend frames into a single read-only MarketPanel."""
    if not frames:
        raise ValueError("Cannot build MarketPanel from empty frames dict")
    if calendar_dates is None:
        idx = pd.DatetimeIndex([])
        for df in frames.values():
            idx = pd.DatetimeIndex(idx.union(pd.DatetimeIndex(df.index)))
        dates = pd.DatetimeIndex(idx.sort_values().unique())
    else:
        dates = pd.DatetimeIndex(calendar_dates.sort_values().unique())
    dates.name = "Date"

    opens: dict[str, np.ndarray] = {}
    highs: dict[str, np.ndarray] = {}
    lows: dict[str, np.ndarray] = {}
    closes: dict[str, np.ndarray] = {}
    dividends: dict[str, np.ndarray] = {}
    splits: dict[str, np.ndarray] = {}
    volumes: dict[str, np.ndarray] = {}
    total_return: dict[str, np.ndarray] = {}
    slip_map: dict[str, float] = {}

    tickers = tuple(sorted(frames.keys()))
    for sym in tickers:
        df = frames[sym].reindex(dates)
        o_arr = df["Open"].to_numpy(dtype="float64", copy=True)
        h_arr = df["High"].to_numpy(dtype="float64", copy=True)
        l_arr = df["Low"].to_numpy(dtype="float64", copy=True)
        c_arr = df["Close"].to_numpy(dtype="float64", copy=True)
        d_arr = np.nan_to_num(df["Dividends"].to_numpy(dtype="float64", copy=True), nan=0.0)
        s_arr = np.nan_to_num(df["Stock Splits"].to_numpy(dtype="float64", copy=True), nan=0.0)
        v_raw = (
            df["Volume"].to_numpy(dtype="float64", copy=True)
            if "Volume" in df.columns
            else np.zeros(len(dates), dtype="float64")
        )
        v_arr = np.nan_to_num(v_raw, nan=0.0)

        opens[sym] = o_arr
        highs[sym] = h_arr
        lows[sym] = l_arr
        closes[sym] = c_arr
        dividends[sym] = d_arr
        splits[sym] = s_arr
        volumes[sym] = v_arr
        total_return[sym] = _compute_causal_total_return(
            c_arr, d_arr, s_arr, splits_already_applied=splits_already_applied
        )
        if slippage_overrides and sym in slippage_overrides:
            slip_map[sym] = float(slippage_overrides[sym])
        else:
            slip_map[sym] = default_slippage_bps(sym)

    dtb3_aligned = dtb3_pct.reindex(dates, method="ffill").bfill().fillna(0.0)
    dtb3_annual = np.maximum(0.0, dtb3_aligned.to_numpy(dtype="float64", copy=True)) / 100.0

    return MarketPanel(
        dates=dates,
        tickers=tickers,
        opens=opens,
        highs=highs,
        lows=lows,
        closes=closes,
        dividends=dividends,
        splits=splits,
        total_return=total_return,
        dtb3_annual=dtb3_annual,
        slippage_bps=slip_map,
        volumes=volumes,
        splits_already_applied=splits_already_applied,
    )


def panel_from_stitched(
    dataset: StitchedDataset,
    tickers: tuple[str, ...] | None = None,
    use_24_7_crypto: bool = False,
) -> MarketPanel:
    """Create a MarketPanel from a StitchedDataset (either NYSE-aligned or 24/7 crypto)."""
    source = dataset.crypto_24_7_frames if use_24_7_crypto else dataset.nyse_frames
    selected = tickers if tickers is not None else tuple(sorted(source.keys()))
    subset = {sym: source[sym] for sym in selected if sym in source}
    if use_24_7_crypto:
        cal_dates: pd.DatetimeIndex | None = None
    else:
        cal_dates = pd.DatetimeIndex(subset["SPY"].index) if "SPY" in subset else None
    return build_market_panel(
        frames=subset,
        dtb3_pct=dataset.dtb3_daily_rate,
        calendar_dates=cal_dates,
        splits_already_applied=dataset.splits_already_applied,
    )


class MarketView:
    """Strictly causal view exposing data ONLY through session index ``t`` (inclusive)."""

    __slots__ = ("_panel", "_t", "_lots_snapshot")

    def __init__(
        self,
        panel: MarketPanel,
        t: int,
        lots_snapshot: Mapping[str, tuple[tuple[pd.Timestamp, float], ...]] | None = None,
    ) -> None:
        self._panel = panel
        self._t = t
        self._lots_snapshot = lots_snapshot

    def has_profitable_cliff_lot(
        self,
        sym: str,
        min_days: int = 300,
        max_days: int = 365,
    ) -> bool:
        """Return True if any currently held lot is profitable and aged in [min_days, max_days]."""
        if not self._lots_snapshot:
            return False
        lots = self._lots_snapshot.get(sym)
        if not lots:
            return False
        px = float(self._panel.closes[sym][self._t])
        if not math.isfinite(px) or px <= 0.0:
            return False
        cur_dt = self._panel.dates[self._t]
        for h_start, basis in lots:
            if px <= basis:
                continue
            age = (cur_dt - h_start).days
            if min_days <= age <= max_days:
                return True
        return False

    @property
    def t(self) -> int:
        return self._t

    @property
    def current_date(self) -> pd.Timestamp:
        return self._panel.dates[self._t]

    @property
    def prev_date(self) -> pd.Timestamp | None:
        return self._panel.dates[self._t - 1] if self._t > 0 else None

    @property
    def next_is_new_quarter(self) -> bool:
        return False

    def is_quarter_end(self) -> bool:
        if self._t + 1 >= len(self._panel.dates):
            return False
        cur = self._panel.dates[self._t]
        nxt = self._panel.dates[self._t + 1]
        return (nxt.year, nxt.quarter) != (cur.year, cur.quarter)

    def is_month_end(self) -> bool:
        if self._t + 1 >= len(self._panel.dates):
            return False
        cur = self._panel.dates[self._t]
        nxt = self._panel.dates[self._t + 1]
        return (nxt.year, nxt.month) != (cur.year, cur.month)

    def is_week_end(self) -> bool:
        if self._t + 1 >= len(self._panel.dates):
            return False
        cur_iso = self._panel.dates[self._t].isocalendar()
        nxt_iso = self._panel.dates[self._t + 1].isocalendar()
        return (nxt_iso.year, nxt_iso.week) != (cur_iso.year, cur_iso.week)

    def has_ticker(self, sym: str) -> bool:
        return sym in self._panel.closes

    def open(self, sym: str) -> np.ndarray:
        return self._panel.opens[sym][: self._t + 1]

    def high(self, sym: str) -> np.ndarray:
        return self._panel.highs[sym][: self._t + 1]

    def low(self, sym: str) -> np.ndarray:
        return self._panel.lows[sym][: self._t + 1]

    def close(self, sym: str) -> np.ndarray:
        return self._panel.closes[sym][: self._t + 1]

    def tr(self, sym: str) -> np.ndarray:
        return self._panel.total_return[sym][: self._t + 1]

    def volume(self, sym: str) -> np.ndarray:
        arr = self._panel.volumes.get(sym)
        if arr is None:
            return np.zeros(self._t + 1, dtype="float64")
        return arr[: self._t + 1]

    def dtb3_annual(self) -> np.ndarray:
        return self._panel.dtb3_annual[: self._t + 1]


class Strategy(Protocol):
    """Protocol implemented by all tournament strategies."""

    name: str

    def reset(self) -> None:
        """Reset any causal internal hysteresis/state before a new run."""
        ...

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        """Return target weights using ONLY ``view`` (<= Day T), or None to hold."""
        ...


@dataclass(frozen=True)
class BacktestConfig:
    """Simulation configuration for a single backtest run."""

    start_date: str
    end_date: str | None = None
    initial_capital: float = 10_000.0
    slippage_multiplier: float = 1.0
    taxes_enabled: bool = True
    tax_rates: TaxRates = field(default_factory=TaxRates)
    lot_selection: Literal["fifo", "tax_optimal"] = "fifo"
    ordinary_loss_offset_cap: float = 3000.0
    settled_cash_only: bool = False
    execution_timing: Literal["next_open", "same_close"] = "next_open"
    extra_leveraged_2x_financing: bool = False
    financing_rate_floor: float = 0.05
    leveraged_2x_tickers: frozenset[str] = frozenset({"SSO", "QLD"})
    cash_proxy_tickers: frozenset[str] = frozenset({"SGOV", "BIL"})
    rebalance_deadband: float = 0.0
    min_trade_notional: float = 1.0
    settle_offset_sessions: int = 1
    periods_per_year: float = 252.0


@dataclass
class BacktestResult:
    """Output series and audit counters from a single backtest simulation."""

    strategy_name: str
    equity: pd.Series
    cash: pd.Series
    gross_exposure: pd.Series
    leveraged_2x_exposure: pd.Series
    total_taxes_paid: float
    total_slippage_drag: float
    total_financing_drag: float
    total_dividends_received: float
    buy_notional: float
    sell_notional: float
    annual_turnover: float
    trade_count: int
    gfv_count: int
    settled_cash_blocked_notional: float
    wash_sales_count: int
    total_disallowed_loss: float
    final_tax_carryforward_st: float
    final_tax_carryforward_lt: float
    tax_years: dict[int, float]
    target_weight_history: dict[str, dict[str, float]] = field(default_factory=dict)


def run_backtest(
    panel: MarketPanel,
    strategy: Strategy,
    config: BacktestConfig,
) -> BacktestResult:
    """Run a strict zero-lookahead, FIFO/wash-sale, T+1 cash-settled backtest."""
    strategy.reset()
    dates = panel.dates
    start_ts = pd.Timestamp(config.start_date).normalize()
    end_ts = pd.Timestamp(config.end_date).normalize() if config.end_date else dates[-1]

    start_candidates = np.where(dates >= start_ts)[0]
    end_candidates = np.where(dates <= end_ts)[0]
    if len(start_candidates) == 0 or len(end_candidates) == 0:
        raise ValueError(f"Date range {start_ts.date()}..{end_ts.date()} outside panel")
    start_idx = int(start_candidates[0])
    end_idx = int(end_candidates[-1])
    if start_idx >= end_idx:
        raise ValueError("Backtest requires at least 2 sessions")

    tax_ledger = TaxLedger(
        rates=config.tax_rates,
        ordinary_loss_offset_cap=config.ordinary_loss_offset_cap,
        lot_selection=config.lot_selection,
    )
    settled_cash = float(config.initial_capital)
    # List of (settle_date, amount) representing T+1 unsettled sale proceeds.
    unsettled_buckets: list[tuple[pd.Timestamp, float]] = []

    slippage_drag = 0.0
    financing_drag = 0.0
    dividends_total = 0.0
    buy_notional = 0.0
    sell_notional = 0.0
    trade_count = 0
    gfv_count = 0
    blocked_notional = 0.0

    def _unsettled_total() -> float:
        return sum(amt for _, amt in unsettled_buckets)

    def _total_cash() -> float:
        return settled_cash + _unsettled_total()

    def _mature_cash(cur_date: pd.Timestamp) -> None:
        nonlocal settled_cash, unsettled_buckets
        still_unsettled: list[tuple[pd.Timestamp, float]] = []
        for sdate, amt in unsettled_buckets:
            if sdate <= cur_date:
                settled_cash += amt
            else:
                still_unsettled.append((sdate, amt))
        unsettled_buckets = still_unsettled

    def _settle_date_for(t_idx: int) -> pd.Timestamp:
        target = t_idx + config.settle_offset_sessions
        if target < len(dates):
            return dates[target]
        return dates[-1] + pd.Timedelta(days=1)

    def _consume_cash_for_buy(
        amount: float, cur_date: pd.Timestamp
    ) -> tuple[float, pd.Timestamp | None]:
        """Consume settled cash first, then unsettled cash if permitted.

        Returns ``(cash_used, unsettled_until_date_if_any)``.
        """
        nonlocal settled_cash, unsettled_buckets
        need = amount
        used_settled = min(max(0.0, settled_cash), need)
        settled_cash -= used_settled
        need -= used_settled
        unsettled_until: pd.Timestamp | None = None
        if need > 1e-12 and not config.settled_cash_only:
            # Consume earliest-settling buckets first.
            unsettled_buckets.sort(key=lambda x: x[0])
            new_buckets: list[tuple[pd.Timestamp, float]] = []
            for sdate, amt in unsettled_buckets:
                if need <= 1e-12:
                    new_buckets.append((sdate, amt))
                    continue
                take = min(amt, need)
                need -= take
                if unsettled_until is None or sdate > unsettled_until:
                    unsettled_until = sdate
                rem = amt - take
                if rem > 1e-12:
                    new_buckets.append((sdate, rem))
            unsettled_buckets = new_buckets
            if need > 1e-12:
                # Tiny rounding residual <= slippage precision drawn from settled_cash.
                used_extra = min(need, max(0.0, settled_cash))
                settled_cash -= used_extra
                need -= used_extra
        return amount - need, unsettled_until

    def _mark_nav(t_idx: int, price_map: dict[str, np.ndarray]) -> float:
        nav = _total_cash()
        for sym, lots in tax_ledger.lots.items():
            if not lots:
                continue
            qty = sum(lot.shares for lot in lots)
            if qty <= 1e-12:
                continue
            px = float(price_map[sym][t_idx])
            if math.isfinite(px) and px > 0.0:
                nav += qty * px
        return nav

    def _current_weights(t_idx: int, price_map: dict[str, np.ndarray]) -> dict[str, float]:
        nav = _mark_nav(t_idx, price_map)
        if nav <= 0.0:
            return {}
        w: dict[str, float] = {}
        for sym, lots in tax_ledger.lots.items():
            qty = sum(lot.shares for lot in lots)
            if qty <= 1e-12:
                continue
            px = float(price_map[sym][t_idx])
            if math.isfinite(px) and px > 0.0:
                w[sym] = (qty * px) / nav
        return w

    def _slip_frac(sym: str) -> float:
        return (panel.slippage_bps.get(sym, 3.0) * config.slippage_multiplier) / 10_000.0

    def _execute_rebalance(
        t_idx: int,
        targets: dict[str, float],
        price_map: dict[str, np.ndarray],
        is_initial: bool = False,
    ) -> None:
        nonlocal \
            slippage_drag, \
            buy_notional, \
            sell_notional, \
            trade_count, \
            gfv_count, \
            blocked_notional
        cur_date = dates[t_idx]
        nav = _mark_nav(t_idx, price_map)
        if nav <= 0.0:
            return

        # Clean & clamp target weights to cash-account limit (sum <= 1.0, non-negative).
        clean_t: dict[str, float] = {}
        for sym, wt in targets.items():
            if sym not in price_map or not math.isfinite(wt) or wt <= 0.0:
                continue
            px = float(price_map[sym][t_idx])
            if not math.isfinite(px) or px <= 0.0:
                continue
            clean_t[sym] = float(wt)
        total_w = sum(clean_t.values())
        if total_w > 1.0 + 1e-12:
            scale = 1.0 / total_w
            clean_t = {k: v * scale for k, v in clean_t.items()}

        held_syms = [
            s for s, lots in tax_ledger.lots.items() if sum(lot.shares for lot in lots) > 1e-12
        ]
        universe = sorted(set(held_syms) | set(clean_t.keys()))

        deltas: dict[str, float] = {}
        for sym in universe:
            px = float(price_map[sym][t_idx])
            if not math.isfinite(px) or px <= 0.0:
                continue
            cur_qty = tax_ledger.total_shares(sym)
            cur_val = cur_qty * px
            cur_w = cur_val / nav
            tgt_w = clean_t.get(sym, 0.0)
            if (
                not is_initial
                and config.rebalance_deadband > 0.0
                and tgt_w > 0.0
                and cur_w > 0.0
                and abs(tgt_w - cur_w) < config.rebalance_deadband
            ):
                continue
            diff = tgt_w * nav - cur_val
            if abs(diff) >= config.min_trade_notional:
                deltas[sym] = diff

        # Execute ALL sells first so proceeds enter T+1 unsettled_cash.
        settle_dt = _settle_date_for(t_idx)
        for sym, diff in deltas.items():
            if diff >= 0.0:
                continue
            px = float(price_map[sym][t_idx])
            sf = _slip_frac(sym)
            fill_px = px * (1.0 - sf)
            held_qty = tax_ledger.total_shares(sym)
            target_qty = held_qty if clean_t.get(sym, 0.0) == 0.0 else min(held_qty, (-diff) / px)
            if target_qty <= 1e-12:
                continue
            ev = tax_ledger.record_sell(sym, target_qty, fill_px, cur_date)
            if ev.shares_sold <= 1e-12:
                continue
            if ev.gfv_triggered:
                gfv_count += 1
            notional_mid = ev.shares_sold * px
            slippage_drag += notional_mid - ev.proceeds
            sell_notional += notional_mid
            trade_count += 1
            unsettled_buckets.append((settle_dt, ev.proceeds))

        # Execute buys within available cash (settled_cash only if required).
        buy_items = [(sym, diff) for sym, diff in deltas.items() if diff > 0.0]
        if not buy_items:
            return
        total_desired = sum(d for _, d in buy_items)
        avail_cash = max(0.0, settled_cash) if config.settled_cash_only else max(0.0, _total_cash())
        buy_scale = 1.0
        if total_desired > avail_cash:
            if config.settled_cash_only:
                blocked_notional += total_desired - avail_cash
            buy_scale = avail_cash / total_desired if total_desired > 0.0 else 0.0

        for sym, diff in buy_items:
            alloc = diff * buy_scale
            if alloc < config.min_trade_notional:
                continue
            px = float(price_map[sym][t_idx])
            sf = _slip_frac(sym)
            fill_px = px * (1.0 + sf)
            cash_used, uns_until = _consume_cash_for_buy(alloc, cur_date)
            if cash_used < config.min_trade_notional:
                continue
            shares = cash_used / fill_px
            if shares <= 1e-12:
                continue
            tax_ledger.record_buy(sym, shares, fill_px, cur_date, unsettled_until=uns_until)
            notional_mid = shares * px
            slippage_drag += cash_used - notional_mid
            buy_notional += notional_mid
            trade_count += 1

    def _pay_tax_bill(t_idx: int, tax_due: float) -> None:
        """Deduct settled year-end tax from cash first, then cash proxies, then pro-rata."""
        nonlocal settled_cash, unsettled_buckets, slippage_drag, sell_notional, trade_count
        if tax_due <= 1e-9:
            return
        cur_date = dates[t_idx]
        remaining = tax_due

        take_s = min(max(0.0, settled_cash), remaining)
        settled_cash -= take_s
        remaining -= take_s

        if remaining > 1e-9 and unsettled_buckets:
            unsettled_buckets.sort(key=lambda x: x[0])
            new_b: list[tuple[pd.Timestamp, float]] = []
            for sdate, amt in unsettled_buckets:
                if remaining <= 1e-9:
                    new_b.append((sdate, amt))
                    continue
                t_amt = min(amt, remaining)
                remaining -= t_amt
                if amt - t_amt > 1e-12:
                    new_b.append((sdate, amt - t_amt))
            unsettled_buckets = new_b

        if remaining <= 1e-9:
            return

        # Liquidate cash proxies first, then remaining holdings pro-rata at close.
        next_year = int(cur_date.year) + 1
        cash_syms = [
            s for s in sorted(config.cash_proxy_tickers) if tax_ledger.total_shares(s) > 1e-12
        ]
        for sym in cash_syms:
            if remaining <= 1e-9:
                break
            px = float(panel.closes[sym][t_idx])
            if not math.isfinite(px) or px <= 0.0:
                continue
            sf = _slip_frac(sym)
            fill_px = px * (1.0 - sf)
            held = tax_ledger.total_shares(sym)
            sell_qty = min(held, remaining / fill_px)
            ev = tax_ledger.record_sell(sym, sell_qty, fill_px, cur_date, force_tax_year=next_year)
            slippage_drag += ev.shares_sold * px - ev.proceeds
            sell_notional += ev.shares_sold * px
            trade_count += 1
            remaining -= ev.proceeds

        if remaining <= 1e-9:
            return

        other_syms = [
            s
            for s, lots in sorted(tax_ledger.lots.items())
            if s not in config.cash_proxy_tickers and sum(lot.shares for lot in lots) > 1e-12
        ]
        other_vals: dict[str, float] = {}
        for sym in other_syms:
            px = float(panel.closes[sym][t_idx])
            if math.isfinite(px) and px > 0.0:
                other_vals[sym] = tax_ledger.total_shares(sym) * px
        total_other = sum(other_vals.values())
        if total_other <= 1e-9:
            settled_cash -= remaining
            return
        frac = min(1.0, remaining / total_other)
        for sym, val in other_vals.items():
            px = float(panel.closes[sym][t_idx])
            sf = _slip_frac(sym)
            fill_px = px * (1.0 - sf)
            sell_qty = min(tax_ledger.total_shares(sym), (val * frac) / fill_px)
            ev = tax_ledger.record_sell(sym, sell_qty, fill_px, cur_date, force_tax_year=next_year)
            slippage_drag += ev.shares_sold * px - ev.proceeds
            sell_notional += ev.shares_sold * px
            trade_count += 1
            remaining -= ev.proceeds
        if remaining > 1e-6:
            settled_cash -= remaining

    def _sweep_cash_deficit(t_idx: int) -> None:
        """Liquidate cash proxy or tiny pro-rata slice on financing drag deficit."""
        nonlocal settled_cash, slippage_drag, sell_notional, trade_count
        if settled_cash >= -max(1.0, 0.002 * max(1.0, _mark_nav(t_idx, panel.closes))):
            return
        need = -settled_cash
        cur_date = dates[t_idx]
        held = [s for s in sorted(tax_ledger.lots.keys()) if tax_ledger.total_shares(s) > 1e-12]
        # Prefer cash proxies first.
        held.sort(key=lambda s: (0 if s in config.cash_proxy_tickers else 1, s))
        for sym in held:
            if need <= 1e-9:
                break
            px = float(panel.closes[sym][t_idx])
            if not math.isfinite(px) or px <= 0.0:
                continue
            sf = _slip_frac(sym)
            fill_px = px * (1.0 - sf)
            qty = min(tax_ledger.total_shares(sym), need / fill_px)
            ev = tax_ledger.record_sell(sym, qty, fill_px, cur_date)
            slippage_drag += ev.shares_sold * px - ev.proceeds
            sell_notional += ev.shares_sold * px
            trade_count += 1
            settled_cash += ev.proceeds
            need = max(0.0, -settled_cash)

    # Seed Day T-1 close signal so next_open deploys cleanly on start_idx Open.
    pending_targets: dict[str, float] | None = None
    is_first_deploy = True
    if config.execution_timing == "next_open" and start_idx > 0:
        init_view = MarketView(panel, start_idx - 1)
        pending_targets = strategy.generate_target_weights(init_view, {})

    n_out = end_idx - start_idx + 1
    out_dates = dates[start_idx : end_idx + 1]
    eq_arr = np.zeros(n_out, dtype="float64")
    cash_arr = np.zeros(n_out, dtype="float64")
    gross_arr = np.zeros(n_out, dtype="float64")
    lev2x_arr = np.zeros(n_out, dtype="float64")
    weight_history: dict[str, dict[str, float]] = {}

    def _lots_snapshot() -> dict[str, tuple[tuple[pd.Timestamp, float], ...]]:
        return {
            sym: tuple((lot.holding_period_start, lot.cost_basis_per_share) for lot in lots)
            for sym, lots in tax_ledger.lots.items()
            if lots
        }

    for step, t in enumerate(range(start_idx, end_idx + 1)):
        cur_date = dates[t]

        # 1. Apply splits only for unadjusted series (yfinance OHLC is split-adjusted).
        if not panel.splits_already_applied:
            for sym in list(tax_ledger.lots.keys()):
                sp = float(panel.splits[sym][t])
                if math.isfinite(sp) and sp > 0.0 and abs(sp - 1.0) > 1e-12:
                    tax_ledger.apply_split(sym, sp)

        # 2. Credit dividends on ex/pay date into settled cash.
        for sym, lots in tax_ledger.lots.items():
            if not lots:
                continue
            div = float(panel.dividends[sym][t])
            if math.isfinite(div) and div > 0.0:
                qty = sum(lot.shares for lot in lots)
                amt = qty * div
                if amt > 0.0:
                    settled_cash += amt
                    dividends_total += amt
                    tax_ledger.record_dividend(sym, amt, cur_date)

        # 3. Mature T+1 unsettled cash buckets.
        _mature_cash(cur_date)

        # 4. Execute prior day's signal at Day t Open (strict zero lookahead).
        if config.execution_timing == "next_open" and pending_targets is not None:
            _execute_rebalance(t, pending_targets, panel.opens, is_initial=is_first_deploy)
            is_first_deploy = False
            pending_targets = None

        # 5. Modern 5% financing rate stress on 2x leveraged excess leg (SSO/QLD).
        if config.extra_leveraged_2x_financing:
            extra_annual_rate = max(0.0, config.financing_rate_floor - float(panel.dtb3_annual[t]))
            if extra_annual_rate > 0.0:
                daily_drag_rate = extra_annual_rate / config.periods_per_year
                for sym in config.leveraged_2x_tickers:
                    if sym not in panel.closes:
                        continue
                    qty = tax_ledger.total_shares(sym)
                    if qty <= 1e-12:
                        continue
                    px = float(panel.closes[sym][t])
                    if math.isfinite(px) and px > 0.0:
                        drag = qty * px * daily_drag_rate
                        settled_cash -= drag
                        financing_drag += drag
                _sweep_cash_deficit(t)

        # 6. Sensitivity option: same-day close execution.
        if config.execution_timing == "same_close":
            view = MarketView(panel, t, _lots_snapshot())
            cw = _current_weights(t, panel.closes)
            tgt = strategy.generate_target_weights(view, cw)
            if tgt is not None:
                _execute_rebalance(t, tgt, panel.closes, is_initial=is_first_deploy)
                is_first_deploy = False

        # 7. Year-end (and final-session) realized tax settlement deducted from compounding equity.
        is_year_end = t == end_idx or int(dates[t + 1].year) > int(cur_date.year)
        if config.taxes_enabled and is_year_end:
            year_summary = tax_ledger.settle_year(int(cur_date.year))
            _pay_tax_bill(t, year_summary.tax_due)

        # 8. Mark-to-market at Day t Close.
        close_nav = _mark_nav(t, panel.closes)
        eq_arr[step] = max(0.0, close_nav)
        cash_arr[step] = _total_cash()
        if close_nav > 0.0:
            invested_val = 0.0
            lev_val = 0.0
            for sym, lots in tax_ledger.lots.items():
                qty = sum(lot.shares for lot in lots)
                if qty <= 1e-12:
                    continue
                px = float(panel.closes[sym][t])
                if math.isfinite(px) and px > 0.0:
                    val = qty * px
                    invested_val += val
                    if sym in config.leveraged_2x_tickers:
                        lev_val += val
            gross_arr[step] = invested_val / close_nav
            lev2x_arr[step] = lev_val / close_nav

        # 9. Generate Day t Close signal strictly from data <= t for Day t+1 Open.
        if config.execution_timing == "next_open" and t < end_idx:
            view = MarketView(panel, t, _lots_snapshot())
            cw = _current_weights(t, panel.closes)
            tgt = strategy.generate_target_weights(view, cw)
            if tgt is not None:
                pending_targets = tgt
                weight_history[cur_date.strftime("%Y-%m-%d")] = dict(tgt)

    eq_series = pd.Series(eq_arr, index=out_dates, name=strategy.name, dtype="float64")
    cash_series = pd.Series(cash_arr, index=out_dates, name="cash", dtype="float64")
    gross_series = pd.Series(gross_arr, index=out_dates, name="gross_exposure", dtype="float64")
    lev2x_series = pd.Series(lev2x_arr, index=out_dates, name="lev2x_exposure", dtype="float64")

    years = max(
        (out_dates[-1] - out_dates[0]).days / 365.25, len(out_dates) / config.periods_per_year
    )
    avg_nav = float(np.mean(eq_arr)) if len(eq_arr) else config.initial_capital
    # One-way annualized turnover = average(buys, sells) / avg_nav / years.
    annual_turnover = ((buy_notional + sell_notional) / 2.0) / max(1.0, avg_nav) / max(1e-6, years)

    return BacktestResult(
        strategy_name=strategy.name,
        equity=eq_series,
        cash=cash_series,
        gross_exposure=gross_series,
        leveraged_2x_exposure=lev2x_series,
        total_taxes_paid=tax_ledger.total_taxes_paid,
        total_slippage_drag=slippage_drag,
        total_financing_drag=financing_drag,
        total_dividends_received=dividends_total,
        buy_notional=buy_notional,
        sell_notional=sell_notional,
        annual_turnover=annual_turnover,
        trade_count=trade_count,
        gfv_count=gfv_count,
        settled_cash_blocked_notional=blocked_notional,
        wash_sales_count=tax_ledger.wash_sales_count,
        total_disallowed_loss=tax_ledger.total_disallowed_loss,
        final_tax_carryforward_st=tax_ledger.st_loss_cf,
        final_tax_carryforward_lt=tax_ledger.lt_loss_cf,
        tax_years={yr: s.tax_due for yr, s in sorted(tax_ledger.settled_years.items())},
        target_weight_history=weight_history,
    )

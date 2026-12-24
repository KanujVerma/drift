"""Pure, side-effect-free live signal calculators shared by backtest and Alpaca Paper runner.

All functions strictly consume data up to the last available observation (zero lookahead).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class SignalAction:
    """Typed action descriptor distinguishing deterministic exits from vetoable entries."""

    symbol: str
    action: str  # "ENTER", "EXIT", "HOLD"
    reason: str
    is_exit: bool
    target_weight: float
    close: float
    score: float | None = None
    peak_price: float | None = None
    atr: float | None = None
    stop_level: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean_series(series: pd.Series) -> tuple[np.ndarray, str | None]:
    clean = pd.to_numeric(series, errors="coerce").dropna()
    clean = clean[
        np.isfinite(clean.to_numpy(dtype="float64")) & (clean.to_numpy(dtype="float64") > 0.0)
    ]
    if clean.empty:
        return np.empty(0, dtype="float64"), None
    clean = clean.sort_index()
    last_dt = str(clean.index[-1])[:10]
    return clean.to_numpy(dtype="float64"), last_dt


def _aligned_hlc(
    close_series: pd.Series,
    hl_df: pd.DataFrame | None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, str | None]:
    c_clean = pd.to_numeric(close_series, errors="coerce").dropna().sort_index()
    c_clean = c_clean[
        np.isfinite(c_clean.to_numpy(dtype="float64")) & (c_clean.to_numpy(dtype="float64") > 0.0)
    ]
    if c_clean.empty:
        empty = np.empty(0, dtype="float64")
        return empty, empty, empty, None

    closes = c_clean.to_numpy(dtype="float64")
    if hl_df is not None and not hl_df.empty and "High" in hl_df.columns and "Low" in hl_df.columns:
        aligned = hl_df[["High", "Low"]].reindex(c_clean.index)
        highs = pd.to_numeric(aligned["High"], errors="coerce").to_numpy(dtype="float64")
        lows = pd.to_numeric(aligned["Low"], errors="coerce").to_numpy(dtype="float64")
        highs = np.where(np.isfinite(highs) & (highs > 0.0), highs, closes)
        lows = np.where(np.isfinite(lows) & (lows > 0.0), lows, closes)
    else:
        highs = closes.copy()
        lows = closes.copy()
    return highs, lows, closes, str(c_clean.index[-1])[:10]


def _ema_last(values: np.ndarray, span: int) -> float:
    if len(values) < span:
        return float("nan")
    tail = values[-min(len(values), max(span * 5, 120)) :]
    alpha = 2.0 / (float(span) + 1.0)
    ema = float(tail[0])
    for v in tail[1:]:
        ema = alpha * float(v) + (1.0 - alpha) * ema
    return ema


def _realized_vol(closes: np.ndarray, window: int, ann_factor: float = 252.0) -> float:
    if len(closes) < window + 1 or window < 2:
        return float("nan")
    sub = closes[-(window + 1) :]
    rets = sub[1:] / sub[:-1] - 1.0
    rets = rets[np.isfinite(rets)]
    if len(rets) < max(2, window // 2):
        return float("nan")
    return float(np.std(rets, ddof=1) * math.sqrt(ann_factor))


def _causal_donchian_state(
    closes: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    entry_win: int,
    exit_win: int,
) -> bool:
    """Evaluate stateful Donchian breakout causally up to the final bar."""
    min_len = max(entry_win, exit_win) + 1
    if len(closes) < min_len:
        return False
    state = False
    for i in range(min_len - 1, len(closes)):
        cur_c = float(closes[i])
        entry_hi = float(np.max(highs[i - entry_win : i]))
        exit_lo = float(np.min(lows[i - exit_win : i]))
        if cur_c >= entry_hi:
            state = True
        elif cur_c <= exit_lo:
            state = False
    return state


def _compute_atr(
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    period: int = 14,
) -> float:
    if len(closes) < period + 1:
        return float("nan")
    prev_c = closes[:-1]
    tr = np.maximum(
        highs[1:] - lows[1:],
        np.maximum(np.abs(highs[1:] - prev_c), np.abs(lows[1:] - prev_c)),
    )
    # Wilder smoothing over trailing true ranges.
    tail = tr[-min(len(tr), max(period * 6, 90)) :]
    atr = float(np.mean(tail[:period]))
    for val in tail[period:]:
        atr = (atr * (period - 1) + float(val)) / float(period)
    return atr


def compute_passive_core_plus_ibit_targets(
    prices_by_sym: Mapping[str, pd.Series],
    current_weights: Mapping[str, float] | None = None,
    *,
    core_vti_weight: float = 0.50,
    core_schg_weight: float = 0.25,
    ibit_sleeve_weight: float = 0.25,
    target_vol: float = 0.25,
    drift_band: float = 0.10,
    ibit_deadband: float = 0.05,
    ema_fast: int = 20,
    ema_slow: int = 60,
    donchian_entry: int = 60,
    donchian_exit: int = 20,
    vol_lookback: int = 20,
    high_low_by_sym: Mapping[str, pd.DataFrame] | None = None,
    ibit_symbol: str = "IBIT",
    cash_symbol: str = "SGOV",
) -> tuple[dict[str, float], dict[str, Any]]:
    """Compute M1.5 PASSIVE_CORE_PLUS_IBIT_25 target weights using causal data only.

    Core (VTI + SCHG) only rebalances when sleeve drift reaches ``drift_band``.
    Outside core drift breaches, only the IBIT / SGOV sleeve adjusts.
    """
    core_tgt = core_vti_weight + core_schg_weight
    ibit_series = prices_by_sym.get(ibit_symbol)
    ibit_hl = high_low_by_sym.get(ibit_symbol) if high_low_by_sym else None

    ema_sig = 0.0
    don_sig = 0.0
    rvol = float("nan")
    vol_scalar = 0.0
    trend_sig = 0.0
    as_of_date: str | None = None

    if ibit_series is not None:
        highs, lows, closes, as_of_date = _aligned_hlc(ibit_series, ibit_hl)
        need = max(ema_slow, donchian_entry + 1, vol_lookback + 1)
        if len(closes) >= need:
            ef = _ema_last(closes, ema_fast)
            es = _ema_last(closes, ema_slow)
            ema_sig = 1.0 if (math.isfinite(ef) and math.isfinite(es) and ef > es) else 0.0
            don_sig = (
                1.0
                if _causal_donchian_state(closes, highs, lows, donchian_entry, donchian_exit)
                else 0.0
            )
            trend_sig = 0.5 * ema_sig + 0.5 * don_sig
            rvol = _realized_vol(closes, vol_lookback, ann_factor=252.0)
            vol_scalar = (
                min(1.0, target_vol / rvol) if (math.isfinite(rvol) and rvol > 1e-4) else 0.0
            )

    tgt_ibit = ibit_sleeve_weight * trend_sig * vol_scalar
    cur_map = {
        k: max(0.0, float(v)) for k, v in (current_weights or {}).items() if math.isfinite(float(v))
    }
    cur_total = sum(cur_map.values())

    meta: dict[str, Any] = {
        "strategy": "PASSIVE_CORE_PLUS_IBIT_25",
        "as_of_date": as_of_date,
        "ibit_ema_signal": ema_sig,
        "ibit_donchian_signal": don_sig,
        "ibit_trend_signal": trend_sig,
        "ibit_rvol_20d": rvol if math.isfinite(rvol) else None,
        "ibit_vol_scalar": vol_scalar,
        "ibit_target_weight": tgt_ibit,
        "core_drift": 0.0,
        "should_rebalance": False,
        "rebalance_reason": "within_drift_band",
    }

    # Initial deployment (no existing holdings).
    if cur_total <= 1e-6:
        targets: dict[str, float] = {
            "VTI": core_vti_weight,
            "SCHG": core_schg_weight,
        }
        if tgt_ibit > 1e-4:
            targets[ibit_symbol] = tgt_ibit
        rem_cash = max(0.0, 1.0 - core_tgt - tgt_ibit)
        if rem_cash > 1e-4:
            targets[cash_symbol] = rem_cash
        meta["should_rebalance"] = True
        meta["rebalance_reason"] = "initial_deploy"
        return targets, meta

    cur_vti = cur_map.get("VTI", 0.0)
    cur_schg = cur_map.get("SCHG", 0.0)
    cur_ibit = cur_map.get(ibit_symbol, 0.0)
    cur_core = cur_vti + cur_schg
    core_drift = max(
        abs(cur_core - core_tgt),
        abs(cur_vti - core_vti_weight),
        abs(cur_schg - core_schg_weight),
    )
    meta["core_drift"] = core_drift

    if core_drift >= drift_band:
        targets = {"VTI": core_vti_weight, "SCHG": core_schg_weight}
        if tgt_ibit > 1e-4:
            targets[ibit_symbol] = tgt_ibit
        rem_cash = max(0.0, 1.0 - core_tgt - tgt_ibit)
        if rem_cash > 1e-4:
            targets[cash_symbol] = rem_cash
        meta["should_rebalance"] = True
        meta["rebalance_reason"] = "core_drift_breach"
        return targets, meta

    ibit_changed = (tgt_ibit == 0.0 and cur_ibit > 0.005) or (
        abs(tgt_ibit - cur_ibit) >= ibit_deadband
    )
    if ibit_changed:
        rem_budget = max(0.0, 1.0 - cur_core)
        clamped_ibit = min(tgt_ibit, rem_budget)
        targets = {}
        if cur_vti > 1e-4:
            targets["VTI"] = cur_vti
        if cur_schg > 1e-4:
            targets["SCHG"] = cur_schg
        if clamped_ibit > 1e-4:
            targets[ibit_symbol] = clamped_ibit
        rem_cash = max(0.0, rem_budget - clamped_ibit)
        if rem_cash > 1e-4:
            targets[cash_symbol] = rem_cash
        meta["should_rebalance"] = True
        meta["rebalance_reason"] = "ibit_sleeve_update"
        return targets, meta

    # No rebalance needed — return current weights unchanged.
    return dict(cur_map), meta


def compute_sector_momentum_targets(
    prices_by_sym: Mapping[str, pd.Series],
    high_low_by_sym: Mapping[str, pd.DataFrame] | None = None,
    current_positions: Mapping[str, float] | None = None,
    peak_prices: Mapping[str, float] | None = None,
    *,
    universe: tuple[str, ...] = ("XLK", "XLE", "XLF", "XLV", "XLI", "XLC"),
    cash_symbol: str = "BIL",
    top_k: int = 2,
    atr_period: int = 14,
    atr_stop_mult: float = 3.0,
    sma_filter: int = 200,
    mom_short: int = 63,
    mom_long: int = 126,
) -> tuple[dict[str, float], list[dict[str, Any]], dict[str, Any]]:
    """Compute causal 63d/126d risk-adjusted sector momentum + 3x ATR(14) trailing stops.

    All exits (ATR trailing stops, <200DMA breaks, rank exits) are emitted explicitly
    with ``is_exit=True`` so callers bypass any LLM veto strictly on risk exits.
    """
    pos_map = {k: float(v) for k, v in (current_positions or {}).items() if float(v) > 0.0}
    peaks_map = {k: float(v) for k, v in (peak_prices or {}).items() if math.isfinite(float(v))}

    scores: dict[str, float] = {}
    metrics_per_sym: dict[str, dict[str, Any]] = {}
    stopped_out: set[str] = set()
    actions: list[dict[str, Any]] = []
    as_of_dates: list[str] = []

    min_len = max(sma_filter, mom_long + 1, atr_period + 2)
    for sym in universe:
        ser = prices_by_sym.get(sym)
        if ser is None:
            continue
        hl_df = high_low_by_sym.get(sym) if high_low_by_sym else None
        highs, lows, closes, dt_last = _aligned_hlc(ser, hl_df)
        if dt_last:
            as_of_dates.append(dt_last)
        if len(closes) < min_len:
            metrics_per_sym[sym] = {"status": "insufficient_history", "rows": len(closes)}
            continue

        cur_c = float(closes[-1])
        sma_200 = float(np.mean(closes[-sma_filter:]))
        above_sma = cur_c > sma_200

        vol_s = _realized_vol(closes, mom_short, ann_factor=float(mom_short))
        vol_l = _realized_vol(closes, mom_long, ann_factor=float(mom_long))
        ret_s = float(cur_c / closes[-(mom_short + 1)] - 1.0)
        ret_l = float(cur_c / closes[-(mom_long + 1)] - 1.0)
        z_s = ret_s / max(vol_s, 1e-4) if math.isfinite(vol_s) else 0.0
        z_l = ret_l / max(vol_l, 1e-4) if math.isfinite(vol_l) else 0.0
        score = 0.5 * (z_s + z_l)

        atr_val = _compute_atr(highs, lows, closes, period=atr_period)
        held = sym in pos_map
        peak = max(peaks_map.get(sym, cur_c), cur_c)
        stop_level = (
            peak - atr_stop_mult * atr_val
            if (math.isfinite(atr_val) and atr_val > 0.0)
            else float("nan")
        )
        is_stopped = bool(held and math.isfinite(stop_level) and cur_c <= stop_level)
        if is_stopped:
            stopped_out.add(sym)

        metrics_per_sym[sym] = {
            "close": cur_c,
            "sma200": sma_200,
            "above_sma200": above_sma,
            "mom_63d": ret_s,
            "mom_126d": ret_l,
            "score": score,
            "atr_14": atr_val if math.isfinite(atr_val) else None,
            "peak_price": peak,
            "stop_level": stop_level if math.isfinite(stop_level) else None,
            "stopped_out": is_stopped,
        }
        if above_sma and score > 0.0 and not is_stopped:
            scores[sym] = score

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    selected = [sym for sym, _ in ranked[: max(0, top_k)]]
    slot_w = (1.0 / float(top_k)) if top_k > 0 else 0.0

    targets: dict[str, float] = {}
    used = 0.0
    for sym in selected:
        targets[sym] = slot_w
        used += slot_w
    cash_w = max(0.0, 1.0 - used)
    if cash_w > 1e-4:
        targets[cash_symbol] = cash_w

    # Emit deterministic exits first (stops ALWAYS carry is_exit=True).
    for sym in sorted(pos_map.keys()):
        if sym == cash_symbol or sym not in metrics_per_sym:
            continue
        info = metrics_per_sym[sym]
        if sym in stopped_out:
            actions.append(
                SignalAction(
                    symbol=sym,
                    action="EXIT",
                    reason="atr_trailing_stop",
                    is_exit=True,
                    target_weight=0.0,
                    close=float(info["close"]),
                    score=float(info["score"]),
                    peak_price=float(info["peak_price"]),
                    atr=info["atr_14"],
                    stop_level=info["stop_level"],
                ).to_dict()
            )
        elif not info.get("above_sma200", False):
            actions.append(
                SignalAction(
                    symbol=sym,
                    action="EXIT",
                    reason="below_sma200",
                    is_exit=True,
                    target_weight=0.0,
                    close=float(info["close"]),
                    score=float(info["score"]),
                ).to_dict()
            )
        elif sym not in selected:
            actions.append(
                SignalAction(
                    symbol=sym,
                    action="EXIT",
                    reason="rank_exit",
                    is_exit=True,
                    target_weight=0.0,
                    close=float(info["close"]),
                    score=float(info["score"]),
                ).to_dict()
            )
        else:
            actions.append(
                SignalAction(
                    symbol=sym,
                    action="HOLD",
                    reason="sector_momentum_top_k",
                    is_exit=False,
                    target_weight=slot_w,
                    close=float(info["close"]),
                    score=float(info["score"]),
                    peak_price=float(info["peak_price"]),
                    atr=info["atr_14"],
                    stop_level=info["stop_level"],
                ).to_dict()
            )

    # Emit vetoable new entries.
    for sym in selected:
        if sym in pos_map:
            continue
        info = metrics_per_sym[sym]
        actions.append(
            SignalAction(
                symbol=sym,
                action="ENTER",
                reason="sector_momentum_top_k",
                is_exit=False,
                target_weight=slot_w,
                close=float(info["close"]),
                score=float(info["score"]),
                peak_price=float(info["peak_price"]),
                atr=info["atr_14"],
                stop_level=info["stop_level"],
            ).to_dict()
        )

    meta: dict[str, Any] = {
        "strategy": "SECTOR_MOMENTUM_ATR_STOP",
        "as_of_date": max(as_of_dates) if as_of_dates else None,
        "selected": selected,
        "stopped_out": sorted(stopped_out),
        "ranked_scores": [{"symbol": s, "score": sc} for s, sc in ranked],
        "metrics_by_symbol": metrics_per_sym,
    }
    return targets, actions, meta

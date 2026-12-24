"""Strict expanding-window walk-forward out-of-sample (OOS) evaluation engine."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd

from drift_v2.backtest.engine import BacktestConfig, MarketPanel, MarketView, Strategy, run_backtest
from drift_v2.backtest.metrics import compute_return_metrics
from drift_v2.backtest.taxes import TaxRates


@dataclass(frozen=True)
class WalkForwardFold:
    """Single expanding-window OOS fold audit record (train strictly < test_year)."""

    test_year: int
    train_start: str
    train_end: str
    test_start: str
    test_end: str
    selected_config: str
    train_sharpe: float
    oos_return: float
    oos_sharpe: float
    candidate_train_sharpes: dict[str, float]


@dataclass
class WalkForwardResult:
    """Stitched out-of-sample equity curve, yearly OOS returns, and fold audit trail."""

    family_id: str
    oos_equity: pd.Series
    yearly_oos_returns: dict[int, float]
    folds: list[WalkForwardFold]
    candidate_count: int


def apply_annual_haircut(equity: pd.Series, annual_bps: float = 250.0) -> pd.Series:
    """Apply an explicit annualized haircut (e.g. 250 bps/yr survivorship penalty)."""
    if equity.empty or annual_bps == 0.0:
        return equity.copy()
    rate = annual_bps / 10_000.0
    t0 = equity.index[0]
    elapsed_yrs = (equity.index - t0).days.to_numpy(dtype="float64") / 365.25
    factor = np.power(max(1e-6, 1.0 - rate), elapsed_yrs)
    vals = equity.to_numpy(dtype="float64") * factor
    return pd.Series(vals, index=equity.index, name=f"{equity.name}_adj", dtype="float64")


def run_expanding_walk_forward(
    *,
    family_id: str,
    panel: MarketPanel,
    rf_daily: pd.Series,
    candidates: Sequence[tuple[str, Callable[[], Strategy]]],
    train_start_date: str,
    test_years: Sequence[int],
    initial_capital: float = 10_000.0,
    slippage_multiplier: float = 1.0,
    lot_selection: str = "tax_optimal",
) -> WalkForwardResult:
    """Train strictly on [train_start_date, (Y-1)-12-31], freeze winner, run unseen year Y."""
    if not candidates:
        raise ValueError(f"Walk-forward family {family_id} requires at least one candidate")

    panel_end = panel.dates[-1]
    lot_sel: Literal["fifo", "tax_optimal"] = (
        "tax_optimal" if lot_selection == "tax_optimal" else "fifo"
    )
    folds: list[WalkForwardFold] = []
    yearly_rets: dict[int, float] = {}
    stitched_parts: list[pd.Series] = []
    capital = float(initial_capital)

    for yr in sorted(test_years):
        train_end = f"{yr - 1}-12-31"
        test_start = f"{yr}-01-01"
        test_end_ts = min(pd.Timestamp(f"{yr}-12-31"), panel_end)
        test_end = test_end_ts.strftime("%Y-%m-%d")

        # Strict zero-lookahead invariant check.
        assert pd.Timestamp(train_end) < pd.Timestamp(test_start), (
            f"Train/test leakage detected: {train_end} >= {test_start}"
        )
        if pd.Timestamp(test_start) >= test_end_ts:
            continue

        # Train slice strictly < test_year.
        train_sharpes: dict[str, float] = {}
        best_id = candidates[0][0]
        best_factory = candidates[0][1]
        best_sh = -1e9

        for cid, factory in candidates:
            cfg_tr = BacktestConfig(
                start_date=train_start_date,
                end_date=train_end,
                initial_capital=initial_capital,
                slippage_multiplier=slippage_multiplier,
                taxes_enabled=True,
                tax_rates=TaxRates(),
                lot_selection=lot_sel,
            )
            res_tr = run_backtest(panel, factory(), cfg_tr)
            m_tr = compute_return_metrics(res_tr.equity, rf_daily=rf_daily)
            sh = float(m_tr.sharpe) if np.isfinite(m_tr.sharpe) else -1e9
            train_sharpes[cid] = sh
            if sh > best_sh:
                best_sh = sh
                best_id = cid
                best_factory = factory

        # Run frozen winner strictly on unseen year Y.
        cfg_oos = BacktestConfig(
            start_date=test_start,
            end_date=test_end,
            initial_capital=capital,
            slippage_multiplier=slippage_multiplier,
            taxes_enabled=True,
            tax_rates=TaxRates(),
            lot_selection=lot_sel,
        )
        res_oos = run_backtest(panel, best_factory(), cfg_oos)
        m_oos = compute_return_metrics(res_oos.equity, rf_daily=rf_daily)
        oos_eq = res_oos.equity
        oos_ret = float(oos_eq.iloc[-1] / capital - 1.0) if capital > 0.0 else 0.0
        capital = float(oos_eq.iloc[-1])

        stitched_parts.append(oos_eq)
        yearly_rets[int(yr)] = oos_ret
        folds.append(
            WalkForwardFold(
                test_year=int(yr),
                train_start=train_start_date,
                train_end=train_end,
                test_start=test_start,
                test_end=test_end,
                selected_config=best_id,
                train_sharpe=float(best_sh),
                oos_return=oos_ret,
                oos_sharpe=float(m_oos.sharpe),
                candidate_train_sharpes=train_sharpes,
            )
        )

    if stitched_parts:
        stitched = pd.concat(stitched_parts)
        stitched = stitched.loc[~stitched.index.duplicated(keep="last")].sort_index()
        stitched.name = f"{family_id}_OOS"
    else:
        stitched = pd.Series(dtype="float64", name=f"{family_id}_OOS")

    return WalkForwardResult(
        family_id=family_id,
        oos_equity=stitched,
        yearly_oos_returns=yearly_rets,
        folds=folds,
        candidate_count=len(candidates),
    )


def summarize_walk_forward(wf: WalkForwardResult, rf_daily: pd.Series) -> dict[str, Any]:
    """Serialize WalkForwardResult metrics and fold records cleanly."""
    m = compute_return_metrics(wf.oos_equity, rf_daily=rf_daily)
    return {
        "family_id": wf.family_id,
        "oos_start": m.start_date,
        "oos_end": m.end_date,
        "oos_cagr": m.cagr,
        "oos_sharpe": m.sharpe,
        "oos_max_dd": m.max_dd,
        "oos_calmar": m.calmar,
        "oos_end_value": m.end_value,
        "yearly_oos_returns": {str(k): v for k, v in sorted(wf.yearly_oos_returns.items())},
        "folds": [
            {
                "test_year": f.test_year,
                "train_start": f.train_start,
                "train_end": f.train_end,
                "test_start": f.test_start,
                "test_end": f.test_end,
                "selected_config": f.selected_config,
                "train_sharpe": f.train_sharpe,
                "oos_return": f.oos_return,
                "oos_sharpe": f.oos_sharpe,
            }
            for f in wf.folds
        ],
    }


@dataclass
class _YearlyFrozenSwitchStrategy:
    """Switches causally to the frozen strategy selected strictly before year Y.

    Preserves the active strategy instance (and its internal hysteresis/peak/init state)
    whenever the selected config ID is unchanged across a Jan 1 boundary.
    """

    name: str
    selected_by_year: dict[int, tuple[str, Callable[[], Strategy]]]
    _active_year: int | None = None
    _active_id: str | None = None
    _active_strategy: Strategy | None = None

    def reset(self) -> None:
        self._active_year = None
        self._active_id = None
        self._active_strategy = None

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        yr = int(view.current_date.year)
        if yr != self._active_year or self._active_strategy is None:
            entry = self.selected_by_year.get(yr)
            if entry is None:
                # For pre-OOS seed bar (Dec 31 of Y0-1), use first OOS year's frozen config;
                # for bars past test_years, hold nearest prior frozen year.
                prior = [y for y in self.selected_by_year if y <= yr]
                if prior:
                    entry = self.selected_by_year[max(prior)]
                elif self.selected_by_year:
                    entry = self.selected_by_year[min(self.selected_by_year)]
            if entry is None:
                return None
            sel_id, factory = entry
            if sel_id != self._active_id or self._active_strategy is None:
                self._active_strategy = factory()
                self._active_strategy.reset()
                self._active_id = sel_id
            self._active_year = yr
        return self._active_strategy.generate_target_weights(view, current_weights)


@dataclass
class ContinuousWalkForwardResult:
    """Continuous-lot carry-over OOS curve preserving cash, positions, and LTCG lot ages."""

    family_id: str
    oos_equity: pd.Series
    yearly_oos_returns: dict[int, float]
    folds: list[WalkForwardFold]
    annual_turnover: float
    total_taxes_paid: float
    total_slippage_drag: float
    gfv_count: int
    wash_sales_count: int
    taxes_enabled: bool


def run_continuous_lot_walk_forward(
    *,
    family_id: str,
    panel: MarketPanel,
    rf_daily: pd.Series,
    candidates: Sequence[tuple[str, Callable[[], Strategy]]],
    train_start_date: str,
    test_years: Sequence[int],
    initial_capital: float = 10_000.0,
    slippage_multiplier: float = 1.0,
    lot_selection: str = "tax_optimal",
    taxes_enabled: bool = True,
) -> ContinuousWalkForwardResult:
    """Expanding-window walk-forward carrying cash, positions, and tax lots across Jan 1.

    For each unseen year Y, candidate selection strictly uses [train_start_date, (Y-1)-12-31].
    The full OOS period then executes as ONE continuous ledger so >365d LTCG lots age
    realistically across year boundaries (or with taxes_enabled=False for Roth IRA mode).
    """
    if not candidates:
        raise ValueError(f"Continuous walk-forward {family_id} requires candidates")
    years_sorted = sorted(int(y) for y in test_years)
    lot_sel: Literal["fifo", "tax_optimal"] = (
        "tax_optimal" if lot_selection == "tax_optimal" else "fifo"
    )
    panel_end = panel.dates[-1]
    selected_by_year: dict[int, tuple[str, Callable[[], Strategy]]] = {}
    fold_meta: list[tuple[int, str, str, str, str, str, float, dict[str, float]]] = []

    for yr in years_sorted:
        train_end = f"{yr - 1}-12-31"
        test_start = f"{yr}-01-01"
        test_end_ts = min(pd.Timestamp(f"{yr}-12-31"), panel_end)
        test_end = test_end_ts.strftime("%Y-%m-%d")
        assert pd.Timestamp(train_end) < pd.Timestamp(test_start), (
            f"Train/test leakage detected: {train_end} >= {test_start}"
        )
        if pd.Timestamp(test_start) >= test_end_ts:
            continue

        if len(candidates) == 1:
            cid, factory = candidates[0]
            selected_by_year[yr] = (cid, factory)
            fold_meta.append((yr, train_start_date, train_end, test_start, test_end, cid, 0.0, {}))
            continue

        train_sharpes: dict[str, float] = {}
        best_id, best_factory = candidates[0]
        best_sh = -1e9
        for cid, factory in candidates:
            cfg_tr = BacktestConfig(
                start_date=train_start_date,
                end_date=train_end,
                initial_capital=initial_capital,
                slippage_multiplier=slippage_multiplier,
                taxes_enabled=taxes_enabled,
                tax_rates=TaxRates(),
                lot_selection=lot_sel,
            )
            res_tr = run_backtest(panel, factory(), cfg_tr)
            m_tr = compute_return_metrics(res_tr.equity, rf_daily=rf_daily)
            sh = float(m_tr.sharpe) if np.isfinite(m_tr.sharpe) else -1e9
            train_sharpes[cid] = sh
            if sh > best_sh:
                best_sh = sh
                best_id = cid
                best_factory = factory
        selected_by_year[yr] = (best_id, best_factory)
        fold_meta.append(
            (yr, train_start_date, train_end, test_start, test_end, best_id, best_sh, train_sharpes)
        )

    oos_start = f"{years_sorted[0]}-01-01"
    oos_end = min(pd.Timestamp(f"{years_sorted[-1]}-12-31"), panel_end).strftime("%Y-%m-%d")
    switcher = _YearlyFrozenSwitchStrategy(
        name=f"{family_id}_CONT_OOS",
        selected_by_year=selected_by_year,
    )
    res_all = run_backtest(
        panel,
        switcher,
        BacktestConfig(
            start_date=oos_start,
            end_date=oos_end,
            initial_capital=initial_capital,
            slippage_multiplier=slippage_multiplier,
            taxes_enabled=taxes_enabled,
            tax_rates=TaxRates(),
            lot_selection=lot_sel,
        ),
    )
    eq = res_all.equity
    yearly_rets: dict[int, float] = {}
    folds: list[WalkForwardFold] = []
    prev_end_val = float(initial_capital)
    for yr, tr_s, tr_e, te_s, te_e, sel_id, tr_sh, cand_map in fold_meta:
        sub = eq.loc[(eq.index >= pd.Timestamp(te_s)) & (eq.index <= pd.Timestamp(te_e))]
        if len(sub) < 2:
            continue
        yr_end_val = float(sub.iloc[-1])
        yr_ret = (yr_end_val / prev_end_val - 1.0) if prev_end_val > 0.0 else 0.0
        prev_end_val = yr_end_val
        m_sub = compute_return_metrics(sub, rf_daily=rf_daily)
        yearly_rets[yr] = yr_ret
        folds.append(
            WalkForwardFold(
                test_year=yr,
                train_start=tr_s,
                train_end=tr_e,
                test_start=te_s,
                test_end=te_e,
                selected_config=sel_id,
                train_sharpe=float(tr_sh),
                oos_return=yr_ret,
                oos_sharpe=float(m_sub.sharpe),
                candidate_train_sharpes=cand_map,
            )
        )

    return ContinuousWalkForwardResult(
        family_id=family_id,
        oos_equity=eq,
        yearly_oos_returns=yearly_rets,
        folds=folds,
        annual_turnover=res_all.annual_turnover,
        total_taxes_paid=res_all.total_taxes_paid,
        total_slippage_drag=res_all.total_slippage_drag,
        gfv_count=res_all.gfv_count,
        wash_sales_count=res_all.wash_sales_count,
        taxes_enabled=taxes_enabled,
    )


def summarize_continuous_wf(
    wf: ContinuousWalkForwardResult,
    rf_daily: pd.Series,
) -> dict[str, Any]:
    """Serialize ContinuousWalkForwardResult cleanly for JSON reports and ledger."""
    m = compute_return_metrics(wf.oos_equity, rf_daily=rf_daily)
    return {
        "family_id": wf.family_id,
        "taxes_enabled": wf.taxes_enabled,
        "oos_start": m.start_date,
        "oos_end": m.end_date,
        "oos_cagr": m.cagr,
        "oos_sharpe": m.sharpe,
        "oos_max_dd": m.max_dd,
        "oos_calmar": m.calmar,
        "oos_end_value": m.end_value,
        "annual_turnover": wf.annual_turnover,
        "total_taxes_paid": wf.total_taxes_paid,
        "total_slippage_drag": wf.total_slippage_drag,
        "gfv_count": wf.gfv_count,
        "wash_sales_count": wf.wash_sales_count,
        "yearly_oos_returns": {str(k): v for k, v in sorted(wf.yearly_oos_returns.items())},
        "folds": [
            {
                "test_year": f.test_year,
                "train_start": f.train_start,
                "train_end": f.train_end,
                "test_start": f.test_start,
                "test_end": f.test_end,
                "selected_config": f.selected_config,
                "train_sharpe": f.train_sharpe,
                "oos_return": f.oos_return,
                "oos_sharpe": f.oos_sharpe,
            }
            for f in wf.folds
        ],
    }

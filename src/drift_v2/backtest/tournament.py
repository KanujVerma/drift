"""M1 multi-strategy after-tax backtest tournament with DSR, PBO, stress & gates."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from drift_v2.backtest.engine import (
    BacktestConfig,
    BacktestResult,
    MarketPanel,
    Strategy,
    panel_from_stitched,
    run_backtest,
)
from drift_v2.backtest.metrics import (
    TRADING_DAYS_PER_YEAR,
    ReturnMetrics,
    compute_crisis_breakdown,
    compute_deflated_sharpe_ratio,
    compute_expected_max_null_sharpe,
    compute_pbo_cscv,
    compute_return_metrics,
    daily_rf_from_dtb3,
)
from drift_v2.backtest.strategies import (
    BuyAndHoldBenchmark,
    CombinedDisjointBlendStrategy,
    Core1xTrendStrategy,
    Core2xVolTrendStrategy,
    CryptoTrendStrategy,
    DriftingBuyAndHoldBenchmark,
    RebalancedBenchmark,
    ShortTermMeanRevStrategy,
)
from drift_v2.backtest.taxes import TaxRates
from drift_v2.data import DEFAULT_CACHE_DIR, build_stitched_dataset, fetch_all_data

REPO_ROOT = Path(__file__).resolve().parents[3]
REPORTS_DIR = REPO_ROOT / "reports"
TOURNAMENT_JSON_PATH = REPORTS_DIR / "m1_tournament.json"
REPORT_HTML_PATH = REPORTS_DIR / "m1_report.html"


def _sanitize_json(obj: Any) -> Any:
    """Recursively replace NaN/Inf floats with None for strict RFC-8259 JSON."""
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, np.floating):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    return obj


@dataclass(frozen=True)
class ArmSpec:
    """Specification for one tournament arm inside a comparison window."""

    arm_id: str
    label: str
    role: str  # "benchmark", "core", "core_2x", "crypto", "satellite", "blend"
    strategy: Strategy
    use_24_7_crypto: bool = False
    settled_cash_only: bool = False
    extra_leveraged_2x_financing: bool = False
    periods_per_year: float = 252.0
    notes: str = ""


@dataclass
class EvaluatedArm:
    """Full metrics, stress tests, perturbation robustness, and gate verdicts for one arm."""

    arm_id: str
    label: str
    role: str
    window: str
    periods_per_year: float
    notes: str
    after_tax_1x: dict[str, Any]
    pre_tax_1x: dict[str, Any]
    after_tax_2x: dict[str, Any]
    audit: dict[str, Any]
    crisis: dict[str, dict[str, float]]
    dsr_global: float
    dsr_window: float
    sr_star_global_ann: float
    pbo_window: float
    pbo_family: float | None
    perturb_count: int
    perturb_min_retention: float | None
    perturb_mean_retention: float | None
    perturb_median_retention: float | None
    perturb_sharpes: list[float]
    gates: dict[str, dict[str, Any]]
    all_gates_pass: bool
    equity_curve_1x: pd.Series = field(
        repr=False, default_factory=lambda: pd.Series(dtype="float64")
    )


def _metrics_dict(rm: ReturnMetrics) -> dict[str, Any]:
    return asdict(rm)


def _perturbation_variants(arm: ArmSpec) -> list[tuple[str, Strategy]]:
    """Generate deterministic +-25% parameter perturbation variants per active arm."""
    s = arm.strategy
    variants: list[tuple[str, Strategy]] = []
    if isinstance(s, Core1xTrendStrategy):
        for mult_lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            h_var = tuple(max(10, int(round(h * mult))) for h in s.horizons)
            variants.append(
                (
                    f"{arm.arm_id}_horiz_{mult_lbl}",
                    Core1xTrendStrategy(
                        name=f"{arm.arm_id}_horiz_{mult_lbl}",
                        risk_tickers=s.risk_tickers,
                        cash_proxy=s.cash_proxy,
                        horizons=h_var,
                        vol_lookback=s.vol_lookback,
                        ramp_z=s.ramp_z,
                        deadband=s.deadband,
                    ),
                )
            )
            variants.append(
                (
                    f"{arm.arm_id}_vol_{mult_lbl}",
                    Core1xTrendStrategy(
                        name=f"{arm.arm_id}_vol_{mult_lbl}",
                        risk_tickers=s.risk_tickers,
                        cash_proxy=s.cash_proxy,
                        horizons=s.horizons,
                        vol_lookback=max(5, int(round(s.vol_lookback * mult))),
                        ramp_z=s.ramp_z,
                        deadband=s.deadband,
                    ),
                )
            )
            variants.append(
                (
                    f"{arm.arm_id}_band_{mult_lbl}",
                    Core1xTrendStrategy(
                        name=f"{arm.arm_id}_band_{mult_lbl}",
                        risk_tickers=s.risk_tickers,
                        cash_proxy=s.cash_proxy,
                        horizons=s.horizons,
                        vol_lookback=s.vol_lookback,
                        ramp_z=s.ramp_z * mult,
                        deadband=s.deadband * mult,
                    ),
                )
            )
    elif isinstance(s, Core2xVolTrendStrategy):
        for mult_lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            variants.append(
                (
                    f"{arm.arm_id}_sma_{mult_lbl}",
                    Core2xVolTrendStrategy(
                        name=f"{arm.arm_id}_sma_{mult_lbl}",
                        pairs=s.pairs,
                        cash_proxy=s.cash_proxy,
                        sma_period=max(50, int(round(s.sma_period * mult))),
                        trend_band=s.trend_band,
                        vol_fast=s.vol_fast,
                        vol_slow=s.vol_slow,
                        vol_enter_2x=s.vol_enter_2x,
                        vol_stepdown_1x=s.vol_stepdown_1x,
                        vol_exit_cash=s.vol_exit_cash,
                        vol_reenter_1x=s.vol_reenter_1x,
                    ),
                )
            )
            variants.append(
                (
                    f"{arm.arm_id}_vthresh_{mult_lbl}",
                    Core2xVolTrendStrategy(
                        name=f"{arm.arm_id}_vthresh_{mult_lbl}",
                        pairs=s.pairs,
                        cash_proxy=s.cash_proxy,
                        sma_period=s.sma_period,
                        trend_band=s.trend_band * mult,
                        vol_fast=s.vol_fast,
                        vol_slow=s.vol_slow,
                        vol_enter_2x=s.vol_enter_2x * mult,
                        vol_stepdown_1x=s.vol_stepdown_1x * mult,
                        vol_exit_cash=s.vol_exit_cash * mult,
                        vol_reenter_1x=s.vol_reenter_1x * mult,
                    ),
                )
            )
            variants.append(
                (
                    f"{arm.arm_id}_vwin_{mult_lbl}",
                    Core2xVolTrendStrategy(
                        name=f"{arm.arm_id}_vwin_{mult_lbl}",
                        pairs=s.pairs,
                        cash_proxy=s.cash_proxy,
                        sma_period=s.sma_period,
                        trend_band=s.trend_band,
                        vol_fast=max(3, int(round(s.vol_fast * mult))),
                        vol_slow=max(10, int(round(s.vol_slow * mult))),
                        vol_enter_2x=s.vol_enter_2x,
                        vol_stepdown_1x=s.vol_stepdown_1x,
                        vol_exit_cash=s.vol_exit_cash,
                        vol_reenter_1x=s.vol_reenter_1x,
                    ),
                )
            )
    elif isinstance(s, CryptoTrendStrategy):
        for mult_lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            variants.append(
                (
                    f"{arm.arm_id}_ema_{mult_lbl}",
                    CryptoTrendStrategy(
                        name=f"{arm.arm_id}_ema_{mult_lbl}",
                        tickers=s.tickers,
                        cash_proxy=s.cash_proxy,
                        ema_fast=max(5, int(round(s.ema_fast * mult))),
                        ema_slow=max(20, int(round(s.ema_slow * mult))),
                        donchian_entry=s.donchian_entry,
                        donchian_exit=s.donchian_exit,
                        vol_lookback=s.vol_lookback,
                        target_vol=s.target_vol,
                        ann_factor=s.ann_factor,
                        deadband=s.deadband,
                    ),
                )
            )
            variants.append(
                (
                    f"{arm.arm_id}_don_{mult_lbl}",
                    CryptoTrendStrategy(
                        name=f"{arm.arm_id}_don_{mult_lbl}",
                        tickers=s.tickers,
                        cash_proxy=s.cash_proxy,
                        ema_fast=s.ema_fast,
                        ema_slow=s.ema_slow,
                        donchian_entry=max(15, int(round(s.donchian_entry * mult))),
                        donchian_exit=max(5, int(round(s.donchian_exit * mult))),
                        vol_lookback=s.vol_lookback,
                        target_vol=s.target_vol,
                        ann_factor=s.ann_factor,
                        deadband=s.deadband,
                    ),
                )
            )
            variants.append(
                (
                    f"{arm.arm_id}_tvol_{mult_lbl}",
                    CryptoTrendStrategy(
                        name=f"{arm.arm_id}_tvol_{mult_lbl}",
                        tickers=s.tickers,
                        cash_proxy=s.cash_proxy,
                        ema_fast=s.ema_fast,
                        ema_slow=s.ema_slow,
                        donchian_entry=s.donchian_entry,
                        donchian_exit=s.donchian_exit,
                        vol_lookback=max(10, int(round(s.vol_lookback * mult))),
                        target_vol=s.target_vol * mult,
                        ann_factor=s.ann_factor,
                        deadband=s.deadband,
                    ),
                )
            )
    elif isinstance(s, ShortTermMeanRevStrategy):
        for mult_lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            variants.append(
                (
                    f"{arm.arm_id}_thresh_{mult_lbl}",
                    ShortTermMeanRevStrategy(
                        name=f"{arm.arm_id}_thresh_{mult_lbl}",
                        tickers=s.tickers,
                        rsi_period=s.rsi_period,
                        rsi_entry=s.rsi_entry * mult,
                        ibs_entry=s.ibs_entry * mult,
                        trend_sma=s.trend_sma,
                        exit_sma=s.exit_sma,
                    ),
                )
            )
            variants.append(
                (
                    f"{arm.arm_id}_sma_{mult_lbl}",
                    ShortTermMeanRevStrategy(
                        name=f"{arm.arm_id}_sma_{mult_lbl}",
                        tickers=s.tickers,
                        rsi_period=s.rsi_period,
                        rsi_entry=s.rsi_entry,
                        ibs_entry=s.ibs_entry,
                        trend_sma=max(50, int(round(s.trend_sma * mult))),
                        exit_sma=max(2, int(round(s.exit_sma * mult))),
                    ),
                )
            )
    elif isinstance(s, CombinedDisjointBlendStrategy):
        for mult_lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            variants.append(
                (
                    f"{arm.arm_id}_bvol_{mult_lbl}",
                    CombinedDisjointBlendStrategy(
                        name=f"{arm.arm_id}_bvol_{mult_lbl}",
                        include_crypto=s.include_crypto,
                        crypto_tickers=s.crypto_tickers,
                        vol_lookback=max(20, int(round(s.vol_lookback * mult))),
                        deadband=s.deadband * mult,
                    ),
                )
            )
    return variants


def _build_window_arms(window_id: str) -> list[ArmSpec]:
    base_bms = [
        ArmSpec("BM_SPY", "SPY Buy & Hold", "benchmark", BuyAndHoldBenchmark("BM_SPY", "SPY")),
        ArmSpec(
            "BM_60_40",
            "60/40 SPY/IEF (Qtr +/-5%)",
            "benchmark",
            RebalancedBenchmark("BM_60_40", {"SPY": 0.60, "IEF": 0.40}, deadband=0.05),
        ),
        ArmSpec(
            "BM_50_50_SPY_QQQ",
            "50/50 SPY/QQQ Buy & Hold",
            "benchmark",
            DriftingBuyAndHoldBenchmark("BM_50_50_SPY_QQQ", {"SPY": 0.50, "QQQ": 0.50}),
        ),
    ]
    core_arms = [
        ArmSpec("CORE_1X_TREND", "Core 1x Multi-Horizon Trend", "core", Core1xTrendStrategy()),
        ArmSpec(
            "CORE_2X_VOL_TREND",
            "Core 2x Vol-Hysteresis Trend (SSO/QLD)",
            "core_2x",
            Core2xVolTrendStrategy(),
            notes="Actual historical SSO/QLD ETF curves",
        ),
        ArmSpec(
            "CORE_2X_MODERN_SOFR",
            "Core 2x Modern 5% SOFR Stress",
            "core_2x",
            Core2xVolTrendStrategy(name="CORE_2X_MODERN_SOFR"),
            extra_leveraged_2x_financing=True,
            notes="Deducts max(0, 5% - DTB3)/252 per $ of SSO/QLD held",
        ),
        ArmSpec(
            "SHORT_TERM_MEANREV",
            "Short-Term MeanRev (RSI2/IBS, T+1)",
            "satellite",
            ShortTermMeanRevStrategy(),
            settled_cash_only=True,
            notes="Settled cash only; STCG 35% + 30d wash sales; idle cash uninvested",
        ),
    ]

    if window_id == "full_2007":
        return (
            base_bms
            + core_arms
            + [
                ArmSpec(
                    "COMBINED_DISJOINT_BLEND",
                    "Disjoint Blend (Core1x+Core2x)",
                    "blend",
                    CombinedDisjointBlendStrategy("COMBINED_DISJOINT_BLEND", include_crypto=False),
                    notes="Disjoint tickers: VTI/VXUS/GLDM/SGOV + SSO/QLD/SPLG/QQQM/BIL",
                )
            ]
        )

    if window_id == "common_2015":
        return (
            base_bms
            + core_arms
            + [
                ArmSpec(
                    "CRYPTO_TREND_IBIT",
                    "Crypto Trend IBIT (4 bps)",
                    "crypto",
                    CryptoTrendStrategy("CRYPTO_TREND_IBIT", ("IBIT",), "SGOV"),
                    notes="BTC-USD-0.25%/yr proxy pre-2024-01-11, real IBIT after",
                ),
                ArmSpec(
                    "CRYPTO_TREND_SPOT_RH_BTC",
                    "Crypto Trend RH Spot BTC (95 bps, NYSE)",
                    "crypto",
                    CryptoTrendStrategy("CRYPTO_TREND_SPOT_RH_BTC", ("BTC-USD",), "SGOV"),
                    notes="NYSE-aligned BTC-USD with 95 bps/side (190 bps RT) RH spread",
                ),
                ArmSpec(
                    "CRYPTO_TREND_SPOT_RH_BTC_24_7",
                    "Crypto Trend RH Spot BTC (95 bps, 24/7)",
                    "crypto",
                    CryptoTrendStrategy(
                        "CRYPTO_TREND_SPOT_RH_BTC_24_7",
                        ("BTC-USD",),
                        None,
                        ann_factor=365.0,
                    ),
                    use_24_7_crypto=True,
                    periods_per_year=365.0,
                    notes=(
                        "24/7 continuous BTC-USD with 95 bps/side RH spread; idle cash uninvested"
                    ),
                ),
                ArmSpec(
                    "COMBINED_DISJOINT_BLEND",
                    "Disjoint Blend (1x+2x+IBIT)",
                    "blend",
                    CombinedDisjointBlendStrategy(
                        "COMBINED_DISJOINT_BLEND",
                        include_crypto=True,
                        crypto_tickers=("IBIT",),
                    ),
                    notes="Disjoint tickers: VTI/VXUS/GLDM/SGOV + SSO/QLD/SPLG/QQQM/BIL + IBIT",
                ),
            ]
        )

    # common_2018
    return (
        base_bms
        + core_arms
        + [
            ArmSpec(
                "CRYPTO_TREND_IBIT_ETHA",
                "Crypto Trend IBIT+ETHA (4 bps)",
                "crypto",
                CryptoTrendStrategy("CRYPTO_TREND_IBIT_ETHA", ("IBIT", "ETHA"), "SGOV"),
                notes="BTC/ETH -0.25%/yr ER proxies pre-launch, real IBIT/ETHA after",
            ),
            ArmSpec(
                "CRYPTO_TREND_SPOT_RH_BTC_ETH",
                "Crypto Trend RH Spot BTC+ETH (95 bps, NYSE)",
                "crypto",
                CryptoTrendStrategy("CRYPTO_TREND_SPOT_RH_BTC_ETH", ("BTC-USD", "ETH-USD"), "SGOV"),
                notes="NYSE-aligned BTC/ETH with 95 bps/side (190 bps RT) RH spread",
            ),
            ArmSpec(
                "CRYPTO_TREND_SPOT_RH_BTC_ETH_24_7",
                "Crypto Trend RH Spot BTC+ETH (95 bps, 24/7)",
                "crypto",
                CryptoTrendStrategy(
                    "CRYPTO_TREND_SPOT_RH_BTC_ETH_24_7",
                    ("BTC-USD", "ETH-USD"),
                    None,
                    ann_factor=365.0,
                ),
                use_24_7_crypto=True,
                periods_per_year=365.0,
                notes="24/7 continuous BTC/ETH with 95 bps/side RH spread; idle cash uninvested",
            ),
            ArmSpec(
                "COMBINED_DISJOINT_BLEND",
                "Disjoint Blend (1x+2x+IBIT+ETHA)",
                "blend",
                CombinedDisjointBlendStrategy(
                    "COMBINED_DISJOINT_BLEND",
                    include_crypto=True,
                    crypto_tickers=("IBIT", "ETHA"),
                ),
                notes="Disjoint tickers: VTI/VXUS/GLDM/SGOV + SSO/QLD/SPLG/QQQM/BIL + IBIT/ETHA",
            ),
        ]
    )


def _excess_return_array(
    equity: pd.Series,
    rf_daily: pd.Series,
    align_index: pd.DatetimeIndex | None = None,
) -> np.ndarray:
    eq = equity if align_index is None else equity.reindex(align_index).ffill().bfill()
    rets = eq.pct_change().iloc[1:].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    rf = rf_daily.reindex(rets.index).ffill().bfill().fillna(0.0)
    return (rets - rf).to_numpy(dtype="float64")


def _evaluate_gates(
    *,
    role: str,
    after_1x: dict[str, Any],
    after_2x: dict[str, Any],
    bm_spy_1x: dict[str, Any],
    bm_6040_1x: dict[str, Any],
    bm_spy_2x: dict[str, Any],
    dsr_global: float,
    pbo_window: float,
    perturb_min_ret: float | None,
    perturb_mean_ret: float | None,
    gfv_count: int,
) -> dict[str, dict[str, Any]]:
    if role == "benchmark":
        return {}
    min_sharpe = 0.75 if role in ("core", "core_2x") else 0.90
    max_dd_cap = -0.20 if role == "core" else -0.30

    sh = float(after_1x["sharpe"])
    dd = float(after_1x["max_dd"])
    cal = float(after_1x["calmar"])
    spy_cal = float(bm_spy_1x["calmar"])
    b60_cal = float(bm_6040_1x["calmar"])

    excess_2x_cagr = float(after_2x["cagr"]) - float(bm_spy_2x["cagr"])
    calmar_2x_adv = float(after_2x["calmar"]) - float(bm_spy_2x["calmar"])

    pert_val = perturb_mean_ret if perturb_mean_ret is not None else 0.0
    pert_pass = False
    # Enforce mean >= 75% and worst-case min >= 65% retention at +-25% perturbation.
    if perturb_min_ret is not None:
        pert_pass = pert_val >= 0.75 and perturb_min_ret >= 0.65

    return {
        "after_tax_sharpe": {
            "pass": sh >= min_sharpe,
            "value": sh,
            "threshold": f">= {min_sharpe:.2f}",
        },
        "calmar_beats_benchmarks": {
            "pass": cal > spy_cal and cal > b60_cal,
            "value": cal,
            "threshold": f"> SPY ({spy_cal:.2f}) & 60/40 ({b60_cal:.2f})",
        },
        "max_dd": {
            "pass": dd >= max_dd_cap,
            "value": dd,
            "threshold": f">= {max_dd_cap * 100:.0f}%",
        },
        "stress_2x_slippage": {
            "pass": excess_2x_cagr > 0.0 or calmar_2x_adv > 0.0,
            "value": excess_2x_cagr,
            "threshold": "excess CAGR > 0 or Calmar > SPY @ 2x slip",
        },
        "dsr_global": {
            "pass": dsr_global >= 0.95,
            "value": dsr_global,
            "threshold": ">= 0.95 (global N_total)",
        },
        "pbo_cscv": {
            "pass": pbo_window < 0.20,
            "value": pbo_window,
            "threshold": "< 0.20 (window CSCV S=16)",
        },
        "perturb_robustness": {
            "pass": pert_pass,
            "value": pert_val,
            "threshold": "mean >= 75% & min >= 65% @ +/-25%",
        },
        "gfv_zero": {
            "pass": gfv_count == 0,
            "value": float(gfv_count),
            "threshold": "== 0",
        },
    }


def _run_window(
    window_id: str,
    start_date: str,
    end_date: str,
    panel_nyse: MarketPanel,
    panel_24_7: MarketPanel,
    dtb3_pct: pd.Series,
    global_trial_daily_sharpes: list[float],
    nyse_ref_dates: pd.DatetimeIndex,
) -> tuple[dict[str, Any], list[EvaluatedArm], dict[str, dict[str, Any]]]:
    arms = _build_window_arms(window_id)
    rf_nyse = daily_rf_from_dtb3(dtb3_pct, panel_nyse.dates)
    rf_24_7 = daily_rf_from_dtb3(dtb3_pct, panel_24_7.dates)

    # First pass: run 1x after-tax, 1x pre-tax, 2x after-tax, and +-25% perturbation grid.
    raw_results: dict[str, dict[str, Any]] = {}
    window_trial_daily_sharpes: list[float] = []
    window_excess_cols: list[np.ndarray] = []
    ref_window_idx = nyse_ref_dates[
        (nyse_ref_dates >= pd.Timestamp(start_date)) & (nyse_ref_dates <= pd.Timestamp(end_date))
    ]

    for arm in arms:
        panel = panel_24_7 if arm.use_24_7_crypto else panel_nyse
        rf = rf_24_7 if arm.use_24_7_crypto else rf_nyse
        if arm.use_24_7_crypto:
            rf = (
                dtb3_pct.reindex(panel.dates, method="ffill").bfill().fillna(0.0) / 100.0 / 365.0
            ).astype("float64")

        cfg_1x = BacktestConfig(
            start_date=start_date,
            end_date=end_date,
            slippage_multiplier=1.0,
            taxes_enabled=True,
            tax_rates=TaxRates(),
            settled_cash_only=arm.settled_cash_only,
            extra_leveraged_2x_financing=arm.extra_leveraged_2x_financing,
            periods_per_year=arm.periods_per_year,
        )
        cfg_pre = BacktestConfig(
            start_date=start_date,
            end_date=end_date,
            slippage_multiplier=1.0,
            taxes_enabled=False,
            settled_cash_only=arm.settled_cash_only,
            extra_leveraged_2x_financing=arm.extra_leveraged_2x_financing,
            periods_per_year=arm.periods_per_year,
        )
        cfg_2x = BacktestConfig(
            start_date=start_date,
            end_date=end_date,
            slippage_multiplier=2.0,
            taxes_enabled=True,
            tax_rates=TaxRates(),
            settled_cash_only=arm.settled_cash_only,
            extra_leveraged_2x_financing=arm.extra_leveraged_2x_financing,
            periods_per_year=arm.periods_per_year,
        )

        res_1x: BacktestResult = run_backtest(panel, arm.strategy, cfg_1x)
        res_pre: BacktestResult = run_backtest(panel, arm.strategy, cfg_pre)
        res_2x: BacktestResult = run_backtest(panel, arm.strategy, cfg_2x)

        m_1x = compute_return_metrics(
            res_1x.equity, rf_daily=rf, periods_per_year=arm.periods_per_year
        )
        m_pre = compute_return_metrics(
            res_pre.equity, rf_daily=rf, periods_per_year=arm.periods_per_year
        )
        m_2x = compute_return_metrics(
            res_2x.equity, rf_daily=rf, periods_per_year=arm.periods_per_year
        )
        crisis = compute_crisis_breakdown(
            res_1x.equity, rf_daily=rf, periods_per_year=arm.periods_per_year
        )

        # Normalize daily Sharpe to NYSE-equivalent session units for cross-calendar DSR.
        sr_daily_equiv = m_1x.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR)
        window_trial_daily_sharpes.append(sr_daily_equiv)
        global_trial_daily_sharpes.append(sr_daily_equiv)

        if arm.role != "benchmark":
            ex_col = _excess_return_array(res_1x.equity, rf_nyse, align_index=ref_window_idx)
            window_excess_cols.append(ex_col)

        # +-25% parameter perturbation grid for active arms.
        perturb_sharpes: list[float] = []
        fam_excess_cols: list[np.ndarray] = []
        if arm.role != "benchmark":
            fam_excess_cols.append(
                _excess_return_array(res_1x.equity, rf_nyse, align_index=ref_window_idx)
            )
            for _vname, vstrat in _perturbation_variants(arm):
                vres = run_backtest(panel, vstrat, cfg_1x)
                vm = compute_return_metrics(
                    vres.equity, rf_daily=rf, periods_per_year=arm.periods_per_year
                )
                perturb_sharpes.append(vm.sharpe)
                vsr_equiv = vm.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR)
                window_trial_daily_sharpes.append(vsr_equiv)
                global_trial_daily_sharpes.append(vsr_equiv)
                vex_col = _excess_return_array(vres.equity, rf_nyse, align_index=ref_window_idx)
                window_excess_cols.append(vex_col)
                fam_excess_cols.append(vex_col)

        pbo_family: float | None = None
        if len(fam_excess_cols) >= 2:
            f_mat = np.column_stack(fam_excess_cols)
            pbo_family, _ = compute_pbo_cscv(f_mat, n_blocks=16)

        raw_results[arm.arm_id] = {
            "arm": arm,
            "res_1x": res_1x,
            "m_1x": m_1x,
            "m_pre": m_pre,
            "m_2x": m_2x,
            "crisis": crisis,
            "sr_daily_equiv": sr_daily_equiv,
            "perturb_sharpes": perturb_sharpes,
            "pbo_family": pbo_family,
        }

    # Compute window-level PBO across all active arms + perturbations.
    if len(window_excess_cols) >= 2:
        w_mat = np.column_stack(window_excess_cols)
        pbo_window, pbo_diag = compute_pbo_cscv(w_mat, n_blocks=16)
    else:
        pbo_window, pbo_diag = 1.0, {}

    _, sr_star_win = compute_expected_max_null_sharpe(window_trial_daily_sharpes)

    # Defer final DSR_global evaluation until all windows finish collecting N_total!
    win_summary = {
        "window_id": window_id,
        "start_date": start_date,
        "end_date": end_date,
        "window_trial_count": len(window_trial_daily_sharpes),
        "pbo_window": pbo_window,
        "pbo_diagnostics": pbo_diag,
        "sr_star_window_ann": sr_star_win * math.sqrt(TRADING_DAYS_PER_YEAR),
        "window_trial_daily_sharpes": window_trial_daily_sharpes,
    }
    return win_summary, [], raw_results


def _run_sensitivities(
    panel_nyse: MarketPanel,
    dtb3_pct: pd.Series,
    end_date: str,
) -> dict[str, Any]:
    """Run NIIT (+3.8%) and same-day close vs next-day open timing sensitivities."""
    rf = daily_rf_from_dtb3(dtb3_pct, panel_nyse.dates)
    sens: dict[str, Any] = {"niit_3_8pct": {}, "timing_same_close_vs_next_open": {}}

    for aid, strat in (
        ("BM_SPY", BuyAndHoldBenchmark("BM_SPY", "SPY")),
        ("CORE_1X_TREND", Core1xTrendStrategy()),
        ("CORE_2X_VOL_TREND", Core2xVolTrendStrategy()),
        ("SHORT_TERM_MEANREV", ShortTermMeanRevStrategy()),
    ):
        res_base = run_backtest(
            panel_nyse,
            strat,
            BacktestConfig(
                start_date="2007-06-01",
                end_date=end_date,
                settled_cash_only=(aid == "SHORT_TERM_MEANREV"),
            ),
        )
        res_niit = run_backtest(
            panel_nyse,
            strat,
            BacktestConfig(
                start_date="2007-06-01",
                end_date=end_date,
                tax_rates=TaxRates(include_niit=True),
                settled_cash_only=(aid == "SHORT_TERM_MEANREV"),
            ),
        )
        m_b = compute_return_metrics(res_base.equity, rf_daily=rf)
        m_n = compute_return_metrics(res_niit.equity, rf_daily=rf)
        sens["niit_3_8pct"][aid] = {
            "base_cagr": m_b.cagr,
            "niit_cagr": m_n.cagr,
            "base_sharpe": m_b.sharpe,
            "niit_sharpe": m_n.sharpe,
            "extra_taxes": res_niit.total_taxes_paid - res_base.total_taxes_paid,
        }

    for aid, strat in (
        ("CORE_2X_VOL_TREND", Core2xVolTrendStrategy()),
        ("SHORT_TERM_MEANREV", ShortTermMeanRevStrategy()),
    ):
        res_no = run_backtest(
            panel_nyse,
            strat,
            BacktestConfig(
                start_date="2007-06-01",
                end_date=end_date,
                execution_timing="next_open",
                settled_cash_only=(aid == "SHORT_TERM_MEANREV"),
            ),
        )
        res_sc = run_backtest(
            panel_nyse,
            strat,
            BacktestConfig(
                start_date="2007-06-01",
                end_date=end_date,
                execution_timing="same_close",
                settled_cash_only=(aid == "SHORT_TERM_MEANREV"),
            ),
        )
        m_no = compute_return_metrics(res_no.equity, rf_daily=rf)
        m_sc = compute_return_metrics(res_sc.equity, rf_daily=rf)
        sens["timing_same_close_vs_next_open"][aid] = {
            "next_open_cagr": m_no.cagr,
            "same_close_cagr": m_sc.cagr,
            "next_open_sharpe": m_no.sharpe,
            "same_close_sharpe": m_sc.sharpe,
            "illusion_delta_sharpe": m_sc.sharpe - m_no.sharpe,
        }

    return sens


def run_tournament(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    refresh_data: bool = False,
    output_json: Path = TOURNAMENT_JSON_PATH,
    output_html: Path = REPORT_HTML_PATH,
) -> dict[str, Any]:
    """Execute the full M1 multi-window tournament, compute DSR/PBO/gates, and write reports."""
    fetched = fetch_all_data(cache_dir=cache_dir, refresh=refresh_data)
    dataset = build_stitched_dataset(
        fetched, write_metadata_path=cache_dir / "proxies_metadata.json"
    )

    panel_nyse = panel_from_stitched(dataset, use_24_7_crypto=False)
    panel_24_7 = panel_from_stitched(dataset, use_24_7_crypto=True)
    end_date = panel_nyse.dates[-1].strftime("%Y-%m-%d")

    windows_cfg = (
        ("full_2007", "2007-06-01", end_date),
        ("common_2015", "2015-01-01", end_date),
        ("common_2018", "2018-01-01", end_date),
    )

    global_trial_daily_sharpes: list[float] = []
    win_summaries: dict[str, dict[str, Any]] = {}
    win_raws: dict[str, dict[str, dict[str, Any]]] = {}

    for wid, sdate, edate in windows_cfg:
        ws, _, raw = _run_window(
            window_id=wid,
            start_date=sdate,
            end_date=edate,
            panel_nyse=panel_nyse,
            panel_24_7=panel_24_7,
            dtb3_pct=dataset.dtb3_daily_rate,
            global_trial_daily_sharpes=global_trial_daily_sharpes,
            nyse_ref_dates=panel_nyse.dates,
        )
        win_summaries[wid] = ws
        win_raws[wid] = raw

    # True global N_total across ALL strategies and ALL parameter perturbations across ALL windows!
    n_total = len(global_trial_daily_sharpes)
    var_global, sr_star_global = compute_expected_max_null_sharpe(global_trial_daily_sharpes)

    evaluated_by_window: dict[str, list[EvaluatedArm]] = {}
    for wid, _, _ in windows_cfg:
        ws = win_summaries[wid]
        raw = win_raws[wid]
        _, sr_star_win = compute_expected_max_null_sharpe(ws["window_trial_daily_sharpes"])
        bm_spy_1x = _metrics_dict(raw["BM_SPY"]["m_1x"])
        bm_6040_1x = _metrics_dict(raw["BM_60_40"]["m_1x"])
        bm_spy_2x = _metrics_dict(raw["BM_SPY"]["m_2x"])

        eval_list: list[EvaluatedArm] = []
        for aid, bundle in raw.items():
            arm: ArmSpec = bundle["arm"]
            m_1x: ReturnMetrics = bundle["m_1x"]
            m_pre: ReturnMetrics = bundle["m_pre"]
            m_2x: ReturnMetrics = bundle["m_2x"]
            res_1x: BacktestResult = bundle["res_1x"]
            sr_daily_equiv = float(bundle["sr_daily_equiv"])

            dsr_g = compute_deflated_sharpe_ratio(
                candidate_sharpe=sr_daily_equiv,
                expected_max_null_sharpe=sr_star_global,
                sample_size_sessions=max(2, int(round(m_1x.years * TRADING_DAYS_PER_YEAR))),
                sample_skewness=m_1x.skewness,
                sample_kurtosis=m_1x.kurtosis,
            )
            dsr_w = compute_deflated_sharpe_ratio(
                candidate_sharpe=sr_daily_equiv,
                expected_max_null_sharpe=sr_star_win,
                sample_size_sessions=max(2, int(round(m_1x.years * TRADING_DAYS_PER_YEAR))),
                sample_skewness=m_1x.skewness,
                sample_kurtosis=m_1x.kurtosis,
            )

            p_sharpes: list[float] = bundle["perturb_sharpes"]
            p_min: float | None = None
            p_mean: float | None = None
            p_med: float | None = None
            if p_sharpes:
                if m_1x.sharpe > 1e-6:
                    ratios = [ps / m_1x.sharpe for ps in p_sharpes]
                else:
                    ratios = [0.0 for _ in p_sharpes]
                p_min = float(np.min(ratios))
                p_mean = float(np.mean(ratios))
                p_med = float(np.median(ratios))

            d_1x = _metrics_dict(m_1x)
            d_pre = _metrics_dict(m_pre)
            d_2x = _metrics_dict(m_2x)
            gates = _evaluate_gates(
                role=arm.role,
                after_1x=d_1x,
                after_2x=d_2x,
                bm_spy_1x=bm_spy_1x,
                bm_6040_1x=bm_6040_1x,
                bm_spy_2x=bm_spy_2x,
                dsr_global=dsr_g,
                pbo_window=float(ws["pbo_window"]),
                perturb_min_ret=p_min,
                perturb_mean_ret=p_mean,
                gfv_count=res_1x.gfv_count,
            )
            all_pass = bool(gates) and all(bool(g["pass"]) for g in gates.values())

            eval_list.append(
                EvaluatedArm(
                    arm_id=aid,
                    label=arm.label,
                    role=arm.role,
                    window=wid,
                    periods_per_year=arm.periods_per_year,
                    notes=arm.notes,
                    after_tax_1x=d_1x,
                    pre_tax_1x=d_pre,
                    after_tax_2x=d_2x,
                    audit={
                        "annual_turnover": res_1x.annual_turnover,
                        "trade_count": res_1x.trade_count,
                        "total_taxes_paid": res_1x.total_taxes_paid,
                        "total_slippage_drag": res_1x.total_slippage_drag,
                        "total_financing_drag": res_1x.total_financing_drag,
                        "total_dividends_received": res_1x.total_dividends_received,
                        "gfv_count": res_1x.gfv_count,
                        "settled_cash_blocked_notional": res_1x.settled_cash_blocked_notional,
                        "wash_sales_count": res_1x.wash_sales_count,
                        "total_disallowed_loss": res_1x.total_disallowed_loss,
                        "final_tax_cf_st": res_1x.final_tax_carryforward_st,
                        "final_tax_cf_lt": res_1x.final_tax_carryforward_lt,
                    },
                    crisis=bundle["crisis"],
                    dsr_global=dsr_g,
                    dsr_window=dsr_w,
                    sr_star_global_ann=sr_star_global * math.sqrt(TRADING_DAYS_PER_YEAR),
                    pbo_window=float(ws["pbo_window"]),
                    pbo_family=bundle["pbo_family"],
                    perturb_count=len(p_sharpes),
                    perturb_min_retention=p_min,
                    perturb_mean_retention=p_mean,
                    perturb_median_retention=p_med,
                    perturb_sharpes=p_sharpes,
                    gates=gates,
                    all_gates_pass=all_pass,
                    equity_curve_1x=res_1x.equity,
                )
            )
        evaluated_by_window[wid] = eval_list

    sensitivities = _run_sensitivities(panel_nyse, dataset.dtb3_daily_rate, end_date)

    # Assemble clean JSON payload (daily curves rendered in self-contained HTML).
    payload: dict[str, Any] = {
        "meta": {
            "generated_end_date": end_date,
            "initial_capital": 10_000.0,
            "execution_timing": "next_open",
            "tax_rates": {
                "stcg": 0.35,
                "ltcg_equity_and_crypto": 0.15,
                "ltcg_collectible_gold": 0.28,
                "ordinary_dividend_cash_proxy": 0.35,
                "qualified_dividend_equity": 0.15,
                "niit_surcharge_optional": 0.038,
                "wash_sale_days": 30,
                "ordinary_loss_offset_cap": 3000.0,
            },
            "slippage_bps_1x": {
                "liquid_etfs": 3.0,
                "crypto_etfs_ibit_etha": 4.0,
                "robinhood_spot_crypto": 95.0,
            },
            "n_total_trials": n_total,
            "global_trial_variance_daily": var_global,
            "sr_star_global_daily": sr_star_global,
            "sr_star_global_ann": sr_star_global * math.sqrt(TRADING_DAYS_PER_YEAR),
            "splits_already_applied_in_ohlc": dataset.splits_already_applied,
            "disjoint_blend_tickers": {
                "core_1x": ["VTI", "VXUS", "GLDM", "SGOV"],
                "core_2x": ["SSO", "QLD", "SPLG", "QQQM", "BIL"],
                "crypto": ["IBIT", "ETHA"],
                "overlap_count": 0,
            },
            "splg_rename_note": fetched.metadata["SPLG"].notes
            if "SPLG" in fetched.metadata
            else "",
        },
        "splices": [asdict(s) for s in dataset.splices],
        "windows": {},
        "sensitivities": sensitivities,
    }

    for wid, _, _ in windows_cfg:
        ws = win_summaries[wid]
        payload["windows"][wid] = {
            "start_date": ws["start_date"],
            "end_date": ws["end_date"],
            "window_trial_count": ws["window_trial_count"],
            "pbo_window": ws["pbo_window"],
            "pbo_diagnostics": ws["pbo_diagnostics"],
            "sr_star_window_ann": ws["sr_star_window_ann"],
            "arms": [
                {
                    "arm_id": ea.arm_id,
                    "label": ea.label,
                    "role": ea.role,
                    "window": ea.window,
                    "periods_per_year": ea.periods_per_year,
                    "notes": ea.notes,
                    "after_tax_1x": ea.after_tax_1x,
                    "pre_tax_1x": ea.pre_tax_1x,
                    "after_tax_2x": ea.after_tax_2x,
                    "audit": ea.audit,
                    "crisis": ea.crisis,
                    "dsr_global": ea.dsr_global,
                    "dsr_window": ea.dsr_window,
                    "pbo_window": ea.pbo_window,
                    "pbo_family": ea.pbo_family,
                    "perturb_count": ea.perturb_count,
                    "perturb_min_retention": ea.perturb_min_retention,
                    "perturb_mean_retention": ea.perturb_mean_retention,
                    "perturb_median_retention": ea.perturb_median_retention,
                    "perturb_sharpes": ea.perturb_sharpes,
                    "gates": ea.gates,
                    "all_gates_pass": ea.all_gates_pass,
                }
                for ea in evaluated_by_window[wid]
            ],
        }

    sanitized: dict[str, Any] = _sanitize_json(payload)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(sanitized, indent=2, allow_nan=False), encoding="utf-8")

    # Lazy import avoids circular dependency during module load.
    from drift_v2.backtest.report import render_html_report

    render_html_report(sanitized, evaluated_by_window, output_html)
    return sanitized


def main() -> None:
    payload = run_tournament()
    meta = payload["meta"]
    print(
        f"M1 Tournament Complete | End: {meta['generated_end_date']} "
        f"| N_total={meta['n_total_trials']} | SR*={meta['sr_star_global_ann']:.3f}"
    )
    for wid, wdata in payload["windows"].items():
        print(
            f"\n=== WINDOW: {wid} ({wdata['start_date']}..{wdata['end_date']}) "
            f"| PBO={wdata['pbo_window']:.3f} | K={wdata['window_trial_count']} ==="
        )
        print(
            f"{'Arm':34s} {'AT CAGR':>8s} {'PT CAGR':>8s} {'AT Sh':>7s} {'2x Sh':>7s} "
            f"{'MaxDD':>8s} {'Cal':>6s} {'DSR':>6s} {'PBOf':>6s} {'Pert%':>6s} "
            f"{'GFV':>4s} {'Gate':>5s}"
        )
        for a in wdata["arms"]:
            m1 = a["after_tax_1x"]
            mp = a["pre_tax_1x"]
            m2 = a["after_tax_2x"]
            aud = a["audit"]
            pbof = f"{a['pbo_family']:.2f}" if a["pbo_family"] is not None else "  - "
            pert = (
                f"{a['perturb_mean_retention'] * 100:.0f}%"
                if a["perturb_mean_retention"] is not None
                else "  - "
            )
            gate = "BM" if a["role"] == "benchmark" else ("PASS" if a["all_gates_pass"] else "FAIL")
            print(
                f"{a['arm_id']:34s} {m1['cagr'] * 100:7.2f}% {mp['cagr'] * 100:7.2f}% "
                f"{m1['sharpe']:7.2f} {m2['sharpe']:7.2f} {m1['max_dd'] * 100:7.2f}% "
                f"{m1['calmar']:6.2f} {a['dsr_global']:6.3f} {pbof:>6s} {pert:>6s} "
                f"{aud['gfv_count']:4d} {gate:>5s}"
            )


if __name__ == "__main__":
    main()

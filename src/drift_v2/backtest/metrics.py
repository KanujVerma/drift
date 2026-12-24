"""Performance metrics, crisis sub-periods, DSR (multiple testing), and PBO via CSCV."""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist

import numpy as np
import pandas as pd

EULER_MASCHERONI = 0.577215664901532860606512090082402431042
_NORMAL = NormalDist(mu=0.0, sigma=1.0)
TRADING_DAYS_PER_YEAR = 252.0

CRISIS_PERIODS: tuple[tuple[str, str, str], ...] = (
    ("2008_GFC", "2007-10-01", "2009-03-31"),
    ("2020_COVID", "2020-02-01", "2020-04-30"),
    ("2022_Bear", "2022-01-01", "2022-10-31"),
    ("2023_2026_Bull", "2023-01-01", "2099-12-31"),
)


def _finite(val: float, default: float = 0.0) -> float:
    return val if math.isfinite(val) else default


def compute_sample_moments(
    returns: Sequence[float] | np.ndarray,
) -> tuple[float, float, float, float]:
    """Compute (mean, sample_variance, skewness, kurtosis) matching drift multiple_testing.py.

    Returns (0, 0, 0, 3) for sample size < 2 or zero variance.
    """
    arr = np.asarray(returns, dtype="float64")
    arr = arr[np.isfinite(arr)]
    n = len(arr)
    if n < 2:
        return 0.0, 0.0, 0.0, 3.0

    mean = float(np.mean(arr))
    diffs = arr - mean
    sum_sq = float(np.sum(diffs * diffs))
    variance = sum_sq / float(n - 1)
    if variance <= 0.0 or not math.isfinite(variance):
        return _finite(mean), 0.0, 0.0, 3.0

    m2 = sum_sq / float(n)
    m2_std = math.sqrt(m2)
    if m2_std <= 0.0:
        return _finite(mean), 0.0, 0.0, 3.0

    m3 = float(np.mean(diffs**3))
    m4 = float(np.mean(diffs**4))
    skewness = m3 / (m2_std**3)
    kurtosis = m4 / (m2**2) if m2 > 0.0 else 3.0
    return _finite(mean), _finite(variance), _finite(skewness), _finite(kurtosis, 3.0)


def compute_expected_max_null_sharpe(trial_sharpe_ratios: Sequence[float]) -> tuple[float, float]:
    """Compute (trial_variance, expected_max_null_sharpe SR*) per Bailey & Lopez de Prado (2014).

    All trial Sharpes MUST be in the same frequency (per-session daily Sharpes when
    combined with ``sample_size_sessions`` in ``compute_deflated_sharpe_ratio``).
    """
    arr = np.asarray([s for s in trial_sharpe_ratios if math.isfinite(s)], dtype="float64")
    k = len(arr)
    if k <= 0:
        raise ValueError("trial_sharpe_ratios must not be empty")
    if k == 1:
        return 0.0, 0.0

    mean_sr = float(np.mean(arr))
    variance = float(np.sum((arr - mean_sr) ** 2) / float(k - 1))
    if variance <= 0.0 or not math.isfinite(variance):
        return 0.0, 0.0

    std_sr = math.sqrt(variance)
    p1 = max(1e-15, min(1.0 - 1e-15, 1.0 - (1.0 / k)))
    p2 = max(1e-15, min(1.0 - 1e-15, 1.0 - (1.0 / (k * math.e))))
    q1 = _NORMAL.inv_cdf(p1)
    q2 = _NORMAL.inv_cdf(p2)
    sr_star = std_sr * ((1.0 - EULER_MASCHERONI) * q1 + EULER_MASCHERONI * q2)
    return _finite(variance), _finite(sr_star)


def compute_deflated_sharpe_ratio(
    *,
    candidate_sharpe: float,
    expected_max_null_sharpe: float,
    sample_size_sessions: int,
    sample_skewness: float = 0.0,
    sample_kurtosis: float = 3.0,
) -> float:
    """Compute Deflated Sharpe Ratio probability in [0, 1] per Bailey & Lopez de Prado (2014).

    Pass per-session (non-annualized) Sharpe ratios when ``sample_size_sessions`` is
    the number of trading sessions.
    """
    if sample_size_sessions < 2:
        raise ValueError("sample_size_sessions must be at least 2")

    sr_f = _finite(candidate_sharpe)
    sr_star_f = _finite(expected_max_null_sharpe)
    gamma3_f = _finite(sample_skewness)
    gamma4_f = _finite(sample_kurtosis, 3.0)

    var_factor = 1.0 - gamma3_f * sr_f + ((gamma4_f - 1.0) / 4.0) * (sr_f**2)
    if not math.isfinite(var_factor) or var_factor <= 0.0:
        var_factor = 1e-8

    se_sr = math.sqrt(var_factor / float(sample_size_sessions - 1))
    if se_sr <= 0.0 or not math.isfinite(se_sr):
        se_sr = 1e-8

    z = (sr_f - sr_star_f) / se_sr
    return max(0.0, min(1.0, _NORMAL.cdf(z)))


def compute_pbo_cscv(
    returns_matrix: np.ndarray,
    n_blocks: int = 16,
) -> tuple[float, dict[str, float]]:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV.

    Args:
        returns_matrix: 2D array of shape (T, K) with aligned excess daily returns
            for K strategies/variants over T sessions.
        n_blocks: Number of equal contiguous time blocks (even integer, e.g. 16 or 12).

    Returns:
        (pbo, diagnostics_dict) where pbo is P(lambda <= 0) in [0, 1].
    """
    mat = np.asarray(returns_matrix, dtype="float64")
    if mat.ndim != 2 or mat.shape[1] < 2 or mat.shape[0] < 20:
        return 1.0, {"n_blocks": 0.0, "n_splits": 0.0, "median_logit": 0.0, "prob_loss_oos": 1.0}

    mat = np.where(np.isfinite(mat), mat, 0.0)
    t_len, k_cols = mat.shape

    s = min(n_blocks, max(4, (t_len // 15) * 2))
    if s % 2 == 1:
        s -= 1
    if s < 4:
        s = 4

    block_len = t_len // s
    trimmed = mat[: block_len * s, :]
    blocks = trimmed.reshape(s, block_len, k_cols)

    block_sum = np.sum(blocks, axis=1)  # (S, K)
    block_sq = np.sum(blocks * blocks, axis=1)  # (S, K)
    total_sum = np.sum(block_sum, axis=0)  # (K,)
    total_sq = np.sum(block_sq, axis=0)  # (K,)
    half_n = float((s // 2) * block_len)

    # Cap combinations gracefully if someone ever passes a huge S > 16.
    combos = list(itertools.combinations(range(s), s // 2))
    idx_arr = np.asarray(combos, dtype=np.intp)  # (C, S//2)

    is_sum = np.sum(block_sum[idx_arr], axis=1)  # (C, K)
    is_sq = np.sum(block_sq[idx_arr], axis=1)
    oos_sum = total_sum[None, :] - is_sum
    oos_sq = total_sq[None, :] - is_sq

    is_mean = is_sum / half_n
    oos_mean = oos_sum / half_n
    is_var = np.maximum(0.0, (is_sq - half_n * (is_mean**2)) / max(1.0, half_n - 1.0))
    oos_var = np.maximum(0.0, (oos_sq - half_n * (oos_mean**2)) / max(1.0, half_n - 1.0))

    with np.errstate(divide="ignore", invalid="ignore"):
        is_sr = np.where(is_var > 1e-18, is_mean / np.sqrt(is_var), -1e9)
        oos_sr = np.where(oos_var > 1e-18, oos_mean / np.sqrt(oos_var), 0.0)

    best_is_idx = np.argmax(is_sr, axis=1)  # (C,)
    rows = np.arange(len(combos))
    best_oos_sr = oos_sr[rows, best_is_idx]

    # Mid-rank relative position for ties: (#strictly less) + 0.5 * (#equal - 1) + 1.
    less = np.sum(oos_sr < best_oos_sr[:, None], axis=1)
    equal = np.sum(oos_sr == best_oos_sr[:, None], axis=1)
    rank_1 = less + 0.5 * (equal - 1.0) + 1.0
    omega = np.clip(rank_1 / float(k_cols + 1), 1e-9, 1.0 - 1e-9)
    logits = np.log(omega / (1.0 - omega))

    pbo = float(np.mean(logits <= 0.0))
    prob_loss_oos = float(np.mean(best_oos_sr <= 0.0))
    return _finite(pbo, 1.0), {
        "n_blocks": float(s),
        "n_splits": float(len(combos)),
        "median_logit": _finite(float(np.median(logits))),
        "prob_loss_oos": _finite(prob_loss_oos, 1.0),
    }


def daily_rf_from_dtb3(dtb3_pct: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Convert annualized DTB3 percent yield series to daily simple risk-free rate."""
    aligned = dtb3_pct.reindex(index, method="ffill").bfill().fillna(0.0)
    rates = np.maximum(0.0, aligned.to_numpy(dtype="float64")) / 100.0
    daily = rates / TRADING_DAYS_PER_YEAR
    return pd.Series(daily, index=index, dtype="float64", name="rf_daily")


@dataclass(frozen=True)
class ReturnMetrics:
    """Complete risk/return scorecard for an equity curve."""

    start_date: str
    end_date: str
    sessions: int
    years: float
    start_value: float
    end_value: float
    total_return: float
    cagr: float
    ann_vol: float
    sharpe_daily: float
    sharpe: float
    sharpe_rf0: float
    sortino: float
    calmar: float
    max_dd: float
    max_dd_duration_days: int
    skewness: float
    kurtosis: float


def compute_return_metrics(
    equity: pd.Series,
    rf_daily: pd.Series | None = None,
    periods_per_year: float = TRADING_DAYS_PER_YEAR,
) -> ReturnMetrics:
    """Compute risk-adjusted metrics safely with full zero-var / NaN / Inf guards."""
    clean_eq = equity.dropna().astype("float64")
    clean_eq = clean_eq[np.isfinite(clean_eq.to_numpy(dtype="float64"))]
    if len(clean_eq) < 2:
        return ReturnMetrics(
            "",
            "",
            len(clean_eq),
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0,
            0.0,
            3.0,
        )

    vals = clean_eq.to_numpy(dtype="float64")
    start_val = float(vals[0])
    end_val = float(vals[-1])
    total_ret = (end_val / start_val - 1.0) if start_val > 0.0 else 0.0
    cal_years = max(
        (clean_eq.index[-1] - clean_eq.index[0]).days / 365.25, len(clean_eq) / periods_per_year
    )
    cagr = (
        ((end_val / start_val) ** (1.0 / cal_years) - 1.0)
        if start_val > 0.0 and end_val > 0.0 and cal_years > 0.0
        else -1.0
        if end_val <= 0.0
        else 0.0
    )

    rets = clean_eq.pct_change().iloc[1:].replace([np.inf, -np.inf], np.nan).fillna(0.0)
    r_arr = rets.to_numpy(dtype="float64")
    if rf_daily is not None:
        rf_arr = rf_daily.reindex(rets.index).ffill().bfill().fillna(0.0).to_numpy(dtype="float64")
    else:
        rf_arr = np.zeros_like(r_arr)
    excess = r_arr - rf_arr

    ann_vol = float(np.std(r_arr, ddof=1) * math.sqrt(periods_per_year)) if len(r_arr) > 1 else 0.0
    ex_std = float(np.std(excess, ddof=1)) if len(excess) > 1 else 0.0
    r_std = float(np.std(r_arr, ddof=1)) if len(r_arr) > 1 else 0.0
    sharpe_daily = float(np.mean(excess) / ex_std) if ex_std > 1e-12 else 0.0
    sharpe_ann = sharpe_daily * math.sqrt(periods_per_year)
    sharpe_rf0 = (
        (float(np.mean(r_arr)) / r_std * math.sqrt(periods_per_year)) if r_std > 1e-12 else 0.0
    )

    downside = np.minimum(0.0, excess)
    dd_dev = math.sqrt(float(np.mean(downside * downside)))
    sortino = (
        float(np.mean(excess) * periods_per_year) / (dd_dev * math.sqrt(periods_per_year))
        if dd_dev > 1e-12
        else 0.0
    )

    running_max = np.maximum.accumulate(vals)
    drawdowns = np.where(running_max > 0.0, vals / running_max - 1.0, 0.0)
    max_dd = float(np.min(drawdowns))
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-9 else 0.0

    # Longest underwater duration in trading sessions.
    max_dur = 0
    cur_dur = 0
    for d in drawdowns:
        if d < -1e-12:
            cur_dur += 1
            if cur_dur > max_dur:
                max_dur = cur_dur
        else:
            cur_dur = 0

    _, _, skew, kurt = compute_sample_moments(excess)

    return ReturnMetrics(
        start_date=clean_eq.index[0].strftime("%Y-%m-%d"),
        end_date=clean_eq.index[-1].strftime("%Y-%m-%d"),
        sessions=len(clean_eq),
        years=_finite(cal_years),
        start_value=_finite(start_val),
        end_value=_finite(end_val),
        total_return=_finite(total_ret),
        cagr=_finite(cagr),
        ann_vol=_finite(ann_vol),
        sharpe_daily=_finite(sharpe_daily),
        sharpe=_finite(sharpe_ann),
        sharpe_rf0=_finite(sharpe_rf0),
        sortino=_finite(sortino),
        calmar=_finite(calmar),
        max_dd=_finite(max_dd),
        max_dd_duration_days=max_dur,
        skewness=_finite(skew),
        kurtosis=_finite(kurt, 3.0),
    )


def compute_crisis_breakdown(
    equity: pd.Series,
    rf_daily: pd.Series | None = None,
    periods_per_year: float = TRADING_DAYS_PER_YEAR,
) -> dict[str, dict[str, float]]:
    """Compute sub-period return metrics across canonical market regimes."""
    out: dict[str, dict[str, float]] = {}
    for label, s_str, e_str in CRISIS_PERIODS:
        s_ts = pd.Timestamp(s_str)
        e_ts = pd.Timestamp(e_str)
        sub = equity.loc[(equity.index >= s_ts) & (equity.index <= e_ts)]
        if len(sub) < 10:
            continue
        rm = compute_return_metrics(sub, rf_daily=rf_daily, periods_per_year=periods_per_year)
        out[label] = {
            "total_return": rm.total_return,
            "cagr": rm.cagr,
            "ann_vol": rm.ann_vol,
            "sharpe": rm.sharpe,
            "max_dd": rm.max_dd,
            "sessions": float(rm.sessions),
        }
    return out

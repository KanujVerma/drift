"""M1.5 tournament: SpecID tax-optimal relief, low-turnover weekly/monthly, vol-capped IBIT."""

from __future__ import annotations

import html
import json
import math
from dataclasses import asdict
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
import pandas as pd

from drift_v2.backtest.engine import (
    BacktestConfig,
    Strategy,
    panel_from_stitched,
    run_backtest,
)
from drift_v2.backtest.metrics import (
    EULER_MASCHERONI,
    TRADING_DAYS_PER_YEAR,
    compute_crisis_breakdown,
    compute_deflated_sharpe_ratio,
    compute_pbo_cscv,
    compute_return_metrics,
    daily_rf_from_dtb3,
)
from drift_v2.backtest.strategies import (
    BuyAndHoldBenchmark,
    Core2xSlowWeeklyStrategy,
    CryptoTrendStrategy,
    DriftingBuyAndHoldBenchmark,
    PassiveCorePlusIbitStrategy,
    RebalancedBenchmark,
    TaxSmartCore1xStrategy,
)
from drift_v2.backtest.taxes import TaxRates
from drift_v2.backtest.tournament import (
    REPORTS_DIR,
    TOURNAMENT_JSON_PATH,
    ArmSpec,
    _evaluate_gates,
    _excess_return_array,
    _metrics_dict,
    _sanitize_json,
)
from drift_v2.data import DEFAULT_CACHE_DIR, build_stitched_dataset, fetch_all_data

M15_JSON_PATH = REPORTS_DIR / "m15_tournament.json"
M15_HTML_PATH = REPORTS_DIR / "m15_inline_summary.html"
_NORMAL = NormalDist(mu=0.0, sigma=1.0)


def _pooled_expected_max_null_sharpe(
    m1_n: int,
    m1_var: float,
    m15_trial_sharpes: list[float],
) -> tuple[int, float, float]:
    """Compute cumulative SR* over N_total = m1_n + len(m15_trial_sharpes)."""
    arr = np.asarray([s for s in m15_trial_sharpes if math.isfinite(s)], dtype="float64")
    n2 = len(arr)
    k = m1_n + n2
    if k <= 1:
        return k, 0.0, 0.0
    v2 = float(np.var(arr, ddof=1)) if n2 > 1 else 0.0
    # Conservative pooled variance across M1 and M1.5 trials.
    denom = max(1, (m1_n - 1) + max(0, n2 - 1))
    v_pool = ((max(0, m1_n - 1) * m1_var) + (max(0, n2 - 1) * v2)) / float(denom)
    var_use = max(v_pool, v2, m1_var)
    if var_use <= 0.0 or not math.isfinite(var_use):
        return k, 0.0, 0.0
    p1 = max(1e-15, min(1.0 - 1e-15, 1.0 - (1.0 / k)))
    p2 = max(1e-15, min(1.0 - 1e-15, 1.0 - (1.0 / (k * math.e))))
    q1 = _NORMAL.inv_cdf(p1)
    q2 = _NORMAL.inv_cdf(p2)
    sr_star = math.sqrt(var_use) * ((1.0 - EULER_MASCHERONI) * q1 + EULER_MASCHERONI * q2)
    return k, var_use, sr_star


def _m15_perturbations(arm: ArmSpec) -> list[tuple[str, Strategy]]:
    """Deterministic +-25% parameter perturbation variants per active M1.5 arm."""
    s = arm.strategy
    out: list[tuple[str, Strategy]] = []
    if isinstance(s, CryptoTrendStrategy):
        for lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            out.append(
                (
                    f"{arm.arm_id}_tvol_{lbl}",
                    CryptoTrendStrategy(
                        name=f"{arm.arm_id}_tvol_{lbl}",
                        tickers=s.tickers,
                        cash_proxy=s.cash_proxy,
                        ema_fast=s.ema_fast,
                        ema_slow=s.ema_slow,
                        donchian_entry=s.donchian_entry,
                        donchian_exit=s.donchian_exit,
                        vol_lookback=max(10, int(round(s.vol_lookback * mult))),
                        target_vol=s.target_vol * mult,
                        deadband=s.deadband,
                    ),
                )
            )
            out.append(
                (
                    f"{arm.arm_id}_ema_{lbl}",
                    CryptoTrendStrategy(
                        name=f"{arm.arm_id}_ema_{lbl}",
                        tickers=s.tickers,
                        cash_proxy=s.cash_proxy,
                        ema_fast=max(5, int(round(s.ema_fast * mult))),
                        ema_slow=max(20, int(round(s.ema_slow * mult))),
                        donchian_entry=max(15, int(round(s.donchian_entry * mult))),
                        donchian_exit=max(5, int(round(s.donchian_exit * mult))),
                        vol_lookback=s.vol_lookback,
                        target_vol=s.target_vol,
                        deadband=s.deadband,
                    ),
                )
            )
    elif isinstance(s, PassiveCorePlusIbitStrategy):
        # Explicitly include 70/30 (and 80/20) core/IBIT split perturbations plus vol/band +-25%.
        out.append(
            (
                f"{arm.arm_id}_70_30",
                PassiveCorePlusIbitStrategy(
                    name=f"{arm.arm_id}_70_30",
                    vti_weight=0.70 * (2.0 / 3.0),
                    schg_weight=0.70 * (1.0 / 3.0),
                    ibit_sleeve_weight=0.30,
                    target_vol=s.target_vol,
                    sleeve_deadband=s.sleeve_deadband,
                ),
            )
        )
        out.append(
            (
                f"{arm.arm_id}_80_20",
                PassiveCorePlusIbitStrategy(
                    name=f"{arm.arm_id}_80_20",
                    vti_weight=0.80 * (2.0 / 3.0),
                    schg_weight=0.80 * (1.0 / 3.0),
                    ibit_sleeve_weight=0.20,
                    target_vol=s.target_vol,
                    sleeve_deadband=s.sleeve_deadband,
                ),
            )
        )
        for lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            out.append(
                (
                    f"{arm.arm_id}_tvol_{lbl}",
                    PassiveCorePlusIbitStrategy(
                        name=f"{arm.arm_id}_tvol_{lbl}",
                        vti_weight=s.vti_weight,
                        schg_weight=s.schg_weight,
                        ibit_sleeve_weight=s.ibit_sleeve_weight,
                        target_vol=s.target_vol * mult,
                        sleeve_deadband=s.sleeve_deadband * mult,
                    ),
                )
            )
    elif isinstance(s, Core2xSlowWeeklyStrategy):
        for lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            out.append(
                (
                    f"{arm.arm_id}_sma_{lbl}",
                    Core2xSlowWeeklyStrategy(
                        name=f"{arm.arm_id}_sma_{lbl}",
                        pairs=s.pairs,
                        cash_proxy=s.cash_proxy,
                        sma_period=max(50, int(round(s.sma_period * mult))),
                        trend_band=s.trend_band,
                        vol_lookback=s.vol_lookback,
                        vol_enter_2x=s.vol_enter_2x,
                        vol_stepdown_1x=s.vol_stepdown_1x,
                        vol_exit_cash=s.vol_exit_cash,
                        vol_reenter_1x=s.vol_reenter_1x,
                    ),
                )
            )
            out.append(
                (
                    f"{arm.arm_id}_vthresh_{lbl}",
                    Core2xSlowWeeklyStrategy(
                        name=f"{arm.arm_id}_vthresh_{lbl}",
                        pairs=s.pairs,
                        cash_proxy=s.cash_proxy,
                        sma_period=s.sma_period,
                        trend_band=s.trend_band * mult,
                        vol_lookback=max(10, int(round(s.vol_lookback * mult))),
                        vol_enter_2x=s.vol_enter_2x * mult,
                        vol_stepdown_1x=s.vol_stepdown_1x * mult,
                        vol_exit_cash=s.vol_exit_cash * mult,
                        vol_reenter_1x=s.vol_reenter_1x * mult,
                    ),
                )
            )
    elif isinstance(s, TaxSmartCore1xStrategy):
        for lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            h_var = tuple(max(10, int(round(h * mult))) for h in s.horizons)
            out.append(
                (
                    f"{arm.arm_id}_horiz_{lbl}",
                    TaxSmartCore1xStrategy(
                        name=f"{arm.arm_id}_horiz_{lbl}",
                        risk_tickers=s.risk_tickers,
                        cash_proxy=s.cash_proxy,
                        horizons=h_var,
                        vol_lookback=s.vol_lookback,
                        ramp_z=s.ramp_z,
                        deadband=s.deadband,
                    ),
                )
            )
            out.append(
                (
                    f"{arm.arm_id}_band_{lbl}",
                    TaxSmartCore1xStrategy(
                        name=f"{arm.arm_id}_band_{lbl}",
                        risk_tickers=s.risk_tickers,
                        cash_proxy=s.cash_proxy,
                        horizons=s.horizons,
                        vol_lookback=max(10, int(round(s.vol_lookback * mult))),
                        ramp_z=s.ramp_z * mult,
                        deadband=s.deadband * mult,
                    ),
                )
            )
    return out


def _m15_arms(window_id: str) -> list[ArmSpec]:
    bms = [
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
    eq_active = [
        ArmSpec(
            "TAX_SMART_CORE_1X",
            "Tax-Smart Core 1x (Monthly +/-15%, SpecID)",
            "core",
            TaxSmartCore1xStrategy(),
            notes="VTI/VXUS/GLDM/SGOV monthly-only +/-15% deadband, SpecID",
        ),
        ArmSpec(
            "CORE_2X_SLOW_WEEKLY",
            "Core 2x Slow Weekly (Friday 20d Vol, SpecID)",
            "core_2x",
            Core2xSlowWeeklyStrategy(),
            notes="Friday-close >200DMA+/-1% & slow 20d vol hysteresis, actual SSO/QLD",
        ),
        ArmSpec(
            "CORE_2X_SLOW_WEEKLY_SOFR",
            "Core 2x Slow Weekly 5% SOFR Stress",
            "core_2x",
            Core2xSlowWeeklyStrategy(name="CORE_2X_SLOW_WEEKLY_SOFR"),
            extra_leveraged_2x_financing=True,
            notes="Deducts max(0, 5% - DTB3)/252 on SSO/QLD exposure",
        ),
    ]
    if window_id == "full_2007":
        return bms + eq_active

    return (
        bms
        + [
            ArmSpec(
                "BM_IBIT",
                "IBIT Buy & Hold (BTC-USD-0.25% pre-2024)",
                "benchmark",
                BuyAndHoldBenchmark("BM_IBIT", "IBIT"),
            )
        ]
        + eq_active
        + [
            ArmSpec(
                "IBIT_TREND_VOLCAP_20",
                "IBIT Trend Vol-Cap 20% (SpecID)",
                "crypto",
                CryptoTrendStrategy(
                    name="IBIT_TREND_VOLCAP_20",
                    tickers=("IBIT",),
                    cash_proxy="SGOV",
                    target_vol=0.20,
                ),
                notes="20d/60d EMA+Donchian trend, 20% target vol cap, SGOV sweep, SpecID",
            ),
            ArmSpec(
                "IBIT_TREND_VOLCAP_25",
                "IBIT Trend Vol-Cap 25% (SpecID)",
                "crypto",
                CryptoTrendStrategy(
                    name="IBIT_TREND_VOLCAP_25",
                    tickers=("IBIT",),
                    cash_proxy="SGOV",
                    target_vol=0.25,
                ),
                notes="20d/60d EMA+Donchian trend, 25% target vol cap, SGOV sweep, SpecID",
            ),
            ArmSpec(
                "PASSIVE_CORE_PLUS_IBIT_25",
                "75% VTI/SCHG + 25% IBIT Vol-Cap (SpecID)",
                "blend",
                PassiveCorePlusIbitStrategy(),
                notes="50% VTI + 25% SCHG (+/-10% sleeve drift) + 25% vol-25% IBIT trend",
            ),
        ]
    )


def _render_m15_inline_html(
    payload: dict[str, Any],
    curves_2015: list[tuple[str, str, pd.Series]],
    output_path: Path,
) -> None:
    """Render compact <=728px, <950px T3-theme-native inline summary with zero outer card/CDN."""
    meta = payload["meta"]
    w15 = payload["windows"]["common_2015"]
    w07 = payload["windows"]["full_2007"]

    # Compact inline SVG chart (700 x 195).
    width, height = 700, 195
    pad_l, pad_r, pad_t, pad_b = 54, 14, 18, 26
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b
    all_t0 = min(s.index[0] for _, _, s in curves_2015 if len(s))
    all_t1 = max(s.index[-1] for _, _, s in curves_2015 if len(s))
    span_d = max(1.0, float((all_t1 - all_t0).days))
    ys: list[float] = []
    for _, _, s in curves_2015:
        arr = s.to_numpy(dtype="float64")
        arr = arr[np.isfinite(arr) & (arr > 0.0)]
        ys.extend(np.log10(arr).tolist())
    y_lo, y_hi = min(ys) - 0.04, max(ys) + 0.04

    def _x(ts: pd.Timestamp) -> float:
        return pad_l + (float((ts - all_t0).days) / span_d) * pw

    def _y(val: float) -> float:
        v = math.log10(max(val, 1e-6))
        return pad_t + ph - ((v - y_lo) / (y_hi - y_lo)) * ph

    svg_parts = [
        f"<svg viewBox='0 0 {width} {height}' style='width:100%;height:auto;display:block;' "
        "role='img' aria-label='M1.5 2015+ After-Tax Equity Curves (log)'>",
        f"<rect x='{pad_l}' y='{pad_t}' width='{pw}' height='{ph}' "
        "fill='none' stroke='var(--border)' stroke-width='1'/>",
    ]
    for i in range(4):
        frac = i / 3.0
        yv = y_lo + frac * (y_hi - y_lo)
        py = pad_t + ph - frac * ph
        dv = 10.0**yv
        lbl = f"${dv:,.0f}" if dv < 100_000 else f"${dv / 1000:,.0f}k"
        svg_parts.append(
            f"<line x1='{pad_l}' y1='{py:.1f}' x2='{pad_l + pw}' y2='{py:.1f}' "
            "stroke='var(--border)' stroke-opacity='0.45' stroke-width='1'/>"
        )
        svg_parts.append(
            f"<text x='{pad_l - 6}' y='{py + 3:.1f}' text-anchor='end' "
            "fill='var(--muted-foreground)' font-size='10' "
            f"font-family='var(--font-mono)'>{html.escape(lbl)}</text>"
        )
    for yr in (2015, 2018, 2021, 2024, 2026):
        ts = pd.Timestamp(f"{yr}-01-01")
        if all_t0 <= ts <= all_t1:
            px = _x(ts)
            svg_parts.append(
                f"<text x='{px:.1f}' y='{pad_t + ph + 16}' text-anchor='middle' "
                "fill='var(--muted-foreground)' font-size='10' "
                f"font-family='var(--font-mono)'>{yr}</text>"
            )
    for aid, color_var, ser in curves_2015:
        if len(ser) > 220:
            idx = np.unique(np.linspace(0, len(ser) - 1, 220).astype(int))
            ser = ser.iloc[idx]
        pts = [
            f"{_x(pd.Timestamp(str(dt))):.1f},{_y(float(v)):.1f}"
            for dt, v in ser.items()
            if math.isfinite(float(v)) and float(v) > 0.0
        ]
        if len(pts) >= 2:
            dash = " stroke-dasharray='4,2'" if aid.startswith("BM_") else ""
            sw = "2.0" if aid in ("PASSIVE_CORE_PLUS_IBIT_25", "IBIT_TREND_VOLCAP_25") else "1.4"
            svg_parts.append(
                f"<polyline fill='none' stroke='{color_var}' stroke-width='{sw}'{dash} "
                f"points='{' '.join(pts)}'/>"
            )
    svg_parts.append("</svg>")
    legend = "".join(
        "<span style='display:inline-flex;align-items:center;gap:4px;'>"
        f"<span style='width:10px;height:3px;background:{c};display:inline-block;'></span>"
        f"{html.escape(aid)}</span>"
        for aid, c, _ in curves_2015
    )

    def _rows(wdata: dict[str, Any]) -> str:
        out_r: list[str] = []
        for a in wdata["arms"]:
            m1 = a["after_tax_1x"]
            aud = a["audit"]
            fc = a.get("fifo_comparison")
            tax_delta = f"+${fc['specid_tax_savings']:,.0f}" if fc else "-"
            if fc and fc["specid_tax_savings"] < 0:
                tax_delta = f"-${abs(fc['specid_tax_savings']):,.0f}"
            sh_delta = f"{fc['specid_sharpe_delta']:+.2f}" if fc else "-"
            if a["role"] == "benchmark":
                gate_html = "<span class='bdg bm'>BM</span>"
            elif a["all_gates_pass"]:
                gate_html = "<span class='bdg ok'>PASS</span>"
            else:
                fails = [k for k, v in a["gates"].items() if not v["pass"]]
                short = {
                    "after_tax_sharpe": "Sh",
                    "calmar_beats_benchmarks": "Cal",
                    "max_dd": "DD",
                    "stress_2x_slippage": "2x",
                    "dsr_global": "DSR",
                    "pbo_cscv": "PBO",
                    "perturb_robustness": "Pert",
                    "gfv_zero": "GFV",
                }
                ftxt = ",".join(short.get(f, f) for f in fails[:4])
                gate_html = f"<span class='bdg no' title='{html.escape(ftxt)}'>FAIL</span>"
            out_r.append(
                "<tr>"
                f"<td class='nm'>{html.escape(a['arm_id'])}</td>"
                f"<td class='n'>{m1['cagr'] * 100:.1f}%</td>"
                f"<td class='n'>{m1['sharpe']:.2f}</td>"
                f"<td class='n'>{m1['max_dd'] * 100:.1f}%</td>"
                f"<td class='n'>{m1['calmar']:.2f}</td>"
                f"<td class='n'>{aud['annual_turnover']:.2f}x</td>"
                f"<td class='n'>{a['dsr_global']:.2f}</td>"
                f"<td class='n'>{tax_delta}</td>"
                f"<td class='n'>{sh_delta}</td>"
                f"<td class='c'>{gate_html}</td>"
                "</tr>"
            )
        return "".join(out_r)

    n_tot = meta["n_total_cumulative_trials"]
    sr_star = meta["sr_star_cumulative_ann"]
    pbo15 = w15["pbo_window"]
    pbo07 = w07["pbo_window"]

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>M1.5 SpecID Summary</title>
<style>
  * {{ box-sizing:border-box; }}
  html, body {{
    margin:0; padding:0; background:transparent; color:var(--foreground);
    font-family:var(--font-sans, system-ui, sans-serif); font-size:11px; line-height:1.3;
  }}
  .wrap {{ max-width:728px; width:100%; overflow:hidden; }}
  .kpis {{ display:grid; grid-template-columns:repeat(4,1fr); gap:6px; margin-bottom:8px; }}
  .k {{
    border:1px solid var(--border); border-radius:var(--radius, 6px);
    padding:6px 8px; background:var(--card, transparent);
  }}
  .kl {{
    font-size:9px; color:var(--muted-foreground);
    text-transform:uppercase; letter-spacing:0.04em;
  }}
  .kv {{ font-size:14px; font-weight:700; font-family:var(--font-mono, monospace); }}
  .box {{
    border:1px solid var(--border); border-radius:var(--radius, 6px);
    padding:6px 8px; margin-bottom:8px; background:var(--card, transparent);
  }}
  .hdr {{
    font-size:11px; font-weight:650; margin:0 0 4px 0;
    display:flex; justify-content:space-between; align-items:center;
  }}
  .sub {{ font-size:9.5px; color:var(--muted-foreground); font-weight:400; }}
  .leg {{
    display:flex; flex-wrap:wrap; gap:6px 10px; font-size:9.5px;
    color:var(--muted-foreground); margin-top:4px;
  }}
  table {{ width:100%; border-collapse:collapse; font-size:10px; table-layout:fixed; }}
  th, td {{
    padding:3px 4px; border-bottom:1px solid var(--border);
    white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
  }}
  th {{ color:var(--muted-foreground); font-weight:600; text-align:right; }}
  th:first-child {{ text-align:left; width:29%; }}
  th:last-child, td.c {{ text-align:center; width:8%; }}
  td.nm {{ font-weight:600; text-align:left; }}
  td.n {{ text-align:right; font-family:var(--font-mono, monospace); }}
  .bdg {{
    display:inline-block; padding:1px 4px; border-radius:999px;
    font-size:8.5px; font-weight:700;
  }}
  .ok {{ color:var(--success); border:1px solid var(--success); }}
  .no {{ color:var(--destructive); border:1px solid var(--destructive); }}
  .bm {{ color:var(--muted-foreground); border:1px solid var(--border); }}
  .ft {{ font-size:9.5px; color:var(--muted-foreground); margin-top:4px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="kpis">
    <div class="k"><div class="kl">Cumulative Trials</div><div class="kv">{n_tot}</div></div>
    <div class="k"><div class="kl">Null Max SR*</div><div class="kv">{sr_star:.3f}</div></div>
    <div class="k"><div class="kl">PBO (2015+)</div><div class="kv">{pbo15:.3f}</div></div>
    <div class="k"><div class="kl">PBO (2007+)</div><div class="kv">{pbo07:.3f}</div></div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>2015+ After-Tax Equity (Log, $10k Start — SpecID)</span>
      <span class="sub">Day T close → T+1 open • 2015-01-01..{meta["end_date"]}</span>
    </div>
    {"".join(svg_parts)}
    <div class="leg">{legend}</div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>Common Window 2015+ (SpecID vs FIFO Delta)</span>
      <span class="sub">Tax Saved = FIFO tax − SpecID tax • ShΔ = SpecID − FIFO</span>
    </div>
    <table><thead><tr>
      <th>Arm</th><th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Cal</th>
      <th>Turn</th><th>DSR</th><th>TaxSav</th><th>ShΔ</th><th>Gate</th>
    </tr></thead><tbody>{_rows(w15)}</tbody></table>
  </div>
  <div class="box">
    <div class="hdr">
      <span>Full Window 2007+ (Equity Arms, SpecID vs FIFO)</span>
      <span class="sub">2007-06-01..{meta["end_date"]} • Hard M1 Gates</span>
    </div>
    <table><thead><tr>
      <th>Arm</th><th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Cal</th>
      <th>Turn</th><th>DSR</th><th>TaxSav</th><th>ShΔ</th><th>Gate</th>
    </tr></thead><tbody>{_rows(w07)}</tbody></table>
  </div>
  <div class="ft">
    35% STCG / 15% LTCG / 28% GLDM / 35% SGOV div • 3 bps ETF / 4 bps IBIT •
    GFV=0 on all arms • M1 N=138 + M1.5 N={meta["m15_trials"]}.
  </div>
</div>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(doc, encoding="utf-8")


def run_m15_tournament(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    m1_json_path: Path = TOURNAMENT_JSON_PATH,
    output_json: Path = M15_JSON_PATH,
    output_html: Path = M15_HTML_PATH,
) -> dict[str, Any]:
    """Run M1.5 SpecID tournament with cumulative N_total = 138 + M1.5 trials."""
    m1_data = json.loads(m1_json_path.read_text(encoding="utf-8"))
    m1_n = int(m1_data["meta"]["n_total_trials"])
    m1_var = float(m1_data["meta"]["global_trial_variance_daily"])

    fetched = fetch_all_data(cache_dir=cache_dir, refresh=False)
    ds = build_stitched_dataset(fetched, write_metadata_path=cache_dir / "proxies_metadata.json")
    panel = panel_from_stitched(ds, use_24_7_crypto=False)
    end_date = panel.dates[-1].strftime("%Y-%m-%d")
    rf = daily_rf_from_dtb3(ds.dtb3_daily_rate, panel.dates)

    windows_cfg = (("full_2007", "2007-06-01", end_date), ("common_2015", "2015-01-01", end_date))
    m15_trial_daily_sharpes: list[float] = []
    win_summaries: dict[str, dict[str, Any]] = {}
    win_raws: dict[str, dict[str, dict[str, Any]]] = {}
    curves_2015: list[tuple[str, str, pd.Series]] = []

    color_map = {
        "BM_SPY": "var(--muted-foreground)",
        "BM_IBIT": "var(--chart-5)",
        "TAX_SMART_CORE_1X": "var(--chart-2)",
        "CORE_2X_SLOW_WEEKLY": "var(--chart-3)",
        "IBIT_TREND_VOLCAP_25": "var(--chart-4)",
        "PASSIVE_CORE_PLUS_IBIT_25": "var(--chart-1)",
    }

    for wid, sdate, edate in windows_cfg:
        arms = _m15_arms(wid)
        ref_idx = panel.dates[
            (panel.dates >= pd.Timestamp(sdate)) & (panel.dates <= pd.Timestamp(edate))
        ]
        raw: dict[str, dict[str, Any]] = {}
        win_ex_cols: list[np.ndarray] = []

        for arm in arms:
            cfg_spec = BacktestConfig(
                start_date=sdate,
                end_date=edate,
                slippage_multiplier=1.0,
                taxes_enabled=True,
                tax_rates=TaxRates(),
                lot_selection="tax_optimal",
                extra_leveraged_2x_financing=arm.extra_leveraged_2x_financing,
            )
            cfg_pre = BacktestConfig(
                start_date=sdate,
                end_date=edate,
                slippage_multiplier=1.0,
                taxes_enabled=False,
                extra_leveraged_2x_financing=arm.extra_leveraged_2x_financing,
            )
            cfg_2x = BacktestConfig(
                start_date=sdate,
                end_date=edate,
                slippage_multiplier=2.0,
                taxes_enabled=True,
                tax_rates=TaxRates(),
                lot_selection="tax_optimal",
                extra_leveraged_2x_financing=arm.extra_leveraged_2x_financing,
            )
            res_1x = run_backtest(panel, arm.strategy, cfg_spec)
            res_pre = run_backtest(panel, arm.strategy, cfg_pre)
            res_2x = run_backtest(panel, arm.strategy, cfg_2x)

            m_1x = compute_return_metrics(res_1x.equity, rf_daily=rf)
            m_pre = compute_return_metrics(res_pre.equity, rf_daily=rf)
            m_2x = compute_return_metrics(res_2x.equity, rf_daily=rf)
            crisis = compute_crisis_breakdown(res_1x.equity, rf_daily=rf)

            sr_daily = m_1x.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR)
            m15_trial_daily_sharpes.append(sr_daily)

            fifo_cmp: dict[str, float] | None = None
            perturb_sharpes: list[float] = []
            fam_ex_cols: list[np.ndarray] = []
            pbo_fam: float | None = None

            if arm.role != "benchmark":
                cfg_fifo = BacktestConfig(
                    start_date=sdate,
                    end_date=edate,
                    slippage_multiplier=1.0,
                    taxes_enabled=True,
                    tax_rates=TaxRates(),
                    lot_selection="fifo",
                    extra_leveraged_2x_financing=arm.extra_leveraged_2x_financing,
                )
                res_fifo = run_backtest(panel, arm.strategy, cfg_fifo)
                m_fifo = compute_return_metrics(res_fifo.equity, rf_daily=rf)
                fifo_cmp = {
                    "fifo_at_cagr": m_fifo.cagr,
                    "fifo_at_sharpe": m_fifo.sharpe,
                    "fifo_taxes_paid": res_fifo.total_taxes_paid,
                    "fifo_end_value": m_fifo.end_value,
                    "specid_tax_savings": res_fifo.total_taxes_paid - res_1x.total_taxes_paid,
                    "specid_cagr_delta": m_1x.cagr - m_fifo.cagr,
                    "specid_sharpe_delta": m_1x.sharpe - m_fifo.sharpe,
                }
                ex_col = _excess_return_array(res_1x.equity, rf, align_index=ref_idx)
                win_ex_cols.append(ex_col)
                fam_ex_cols.append(ex_col)

                for _vn, vs in _m15_perturbations(arm):
                    vr = run_backtest(panel, vs, cfg_spec)
                    vm = compute_return_metrics(vr.equity, rf_daily=rf)
                    perturb_sharpes.append(vm.sharpe)
                    m15_trial_daily_sharpes.append(vm.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR))
                    vx = _excess_return_array(vr.equity, rf, align_index=ref_idx)
                    win_ex_cols.append(vx)
                    fam_ex_cols.append(vx)

                if len(fam_ex_cols) >= 2:
                    pbo_fam, _ = compute_pbo_cscv(np.column_stack(fam_ex_cols), n_blocks=16)

            if wid == "common_2015" and arm.arm_id in color_map:
                curves_2015.append((arm.arm_id, color_map[arm.arm_id], res_1x.equity))

            raw[arm.arm_id] = {
                "arm": arm,
                "res_1x": res_1x,
                "m_1x": m_1x,
                "m_pre": m_pre,
                "m_2x": m_2x,
                "crisis": crisis,
                "sr_daily": sr_daily,
                "fifo_cmp": fifo_cmp,
                "perturb_sharpes": perturb_sharpes,
                "pbo_fam": pbo_fam,
            }

        pbo_win, pbo_diag = (
            compute_pbo_cscv(np.column_stack(win_ex_cols), n_blocks=16)
            if len(win_ex_cols) >= 2
            else (1.0, {})
        )
        win_summaries[wid] = {
            "start_date": sdate,
            "end_date": edate,
            "pbo_window": pbo_win,
            "pbo_diagnostics": pbo_diag,
        }
        win_raws[wid] = raw

    n_total, var_pool, sr_star_daily = _pooled_expected_max_null_sharpe(
        m1_n=m1_n, m1_var=m1_var, m15_trial_sharpes=m15_trial_daily_sharpes
    )
    sr_star_ann = sr_star_daily * math.sqrt(TRADING_DAYS_PER_YEAR)

    payload: dict[str, Any] = {
        "meta": {
            "round": "M1.5",
            "end_date": end_date,
            "lot_selection": "tax_optimal (SpecID: ST loss -> LT loss -> LT gain -> ST gain)",
            "m1_trials": m1_n,
            "m15_trials": len(m15_trial_daily_sharpes),
            "n_total_cumulative_trials": n_total,
            "pooled_trial_variance_daily": var_pool,
            "sr_star_cumulative_daily": sr_star_daily,
            "sr_star_cumulative_ann": sr_star_ann,
        },
        "splices": [asdict(s) for s in ds.splices],
        "windows": {},
    }

    for wid, _, _ in windows_cfg:
        ws = win_summaries[wid]
        raw = win_raws[wid]
        bm_spy_1x = _metrics_dict(raw["BM_SPY"]["m_1x"])
        bm_6040_1x = _metrics_dict(raw["BM_60_40"]["m_1x"])
        bm_spy_2x = _metrics_dict(raw["BM_SPY"]["m_2x"])

        arms_out: list[dict[str, Any]] = []
        for aid, bundle in raw.items():
            arm_spec: ArmSpec = bundle["arm"]
            m_1x = bundle["m_1x"]
            m_pre = bundle["m_pre"]
            m_2x = bundle["m_2x"]
            res_1x = bundle["res_1x"]

            dsr_cum = compute_deflated_sharpe_ratio(
                candidate_sharpe=float(bundle["sr_daily"]),
                expected_max_null_sharpe=sr_star_daily,
                sample_size_sessions=max(2, int(round(m_1x.years * TRADING_DAYS_PER_YEAR))),
                sample_skewness=m_1x.skewness,
                sample_kurtosis=m_1x.kurtosis,
            )
            ps_list: list[float] = bundle["perturb_sharpes"]
            p_min = p_mean = p_med = None
            if ps_list:
                ratios = (
                    [p / m_1x.sharpe for p in ps_list]
                    if m_1x.sharpe > 1e-6
                    else [0.0] * len(ps_list)
                )
                p_min = float(np.min(ratios))
                p_mean = float(np.mean(ratios))
                p_med = float(np.median(ratios))

            d_1x = _metrics_dict(m_1x)
            d_2x = _metrics_dict(m_2x)
            gates = _evaluate_gates(
                role=arm_spec.role,
                after_1x=d_1x,
                after_2x=d_2x,
                bm_spy_1x=bm_spy_1x,
                bm_6040_1x=bm_6040_1x,
                bm_spy_2x=bm_spy_2x,
                dsr_global=dsr_cum,
                pbo_window=float(ws["pbo_window"]),
                perturb_min_ret=p_min,
                perturb_mean_ret=p_mean,
                gfv_count=res_1x.gfv_count,
            )
            all_pass = bool(gates) and all(bool(g["pass"]) for g in gates.values())

            arms_out.append(
                {
                    "arm_id": aid,
                    "label": arm_spec.label,
                    "role": arm_spec.role,
                    "notes": arm_spec.notes,
                    "after_tax_1x": d_1x,
                    "pre_tax_1x": _metrics_dict(m_pre),
                    "after_tax_2x": d_2x,
                    "fifo_comparison": bundle["fifo_cmp"],
                    "audit": {
                        "annual_turnover": res_1x.annual_turnover,
                        "trade_count": res_1x.trade_count,
                        "total_taxes_paid": res_1x.total_taxes_paid,
                        "total_slippage_drag": res_1x.total_slippage_drag,
                        "total_financing_drag": res_1x.total_financing_drag,
                        "total_dividends_received": res_1x.total_dividends_received,
                        "gfv_count": res_1x.gfv_count,
                        "wash_sales_count": res_1x.wash_sales_count,
                        "total_disallowed_loss": res_1x.total_disallowed_loss,
                    },
                    "crisis": bundle["crisis"],
                    "dsr_global": dsr_cum,
                    "pbo_window": float(ws["pbo_window"]),
                    "pbo_family": bundle["pbo_fam"],
                    "perturb_count": len(ps_list),
                    "perturb_min_retention": p_min,
                    "perturb_mean_retention": p_mean,
                    "perturb_median_retention": p_med,
                    "perturb_sharpes": ps_list,
                    "gates": gates,
                    "all_gates_pass": all_pass,
                }
            )
        payload["windows"][wid] = {
            "start_date": ws["start_date"],
            "end_date": ws["end_date"],
            "pbo_window": ws["pbo_window"],
            "pbo_diagnostics": ws["pbo_diagnostics"],
            "arms": arms_out,
        }

    sanitized: dict[str, Any] = _sanitize_json(payload)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(sanitized, indent=2, allow_nan=False), encoding="utf-8")
    _render_m15_inline_html(sanitized, curves_2015, output_html)
    return sanitized


def main() -> None:
    payload = run_m15_tournament()
    m = payload["meta"]
    print(
        f"M1.5 Complete | End: {m['end_date']} | N_cum={m['n_total_cumulative_trials']} "
        f"(M1={m['m1_trials']} + M1.5={m['m15_trials']}) | SR*={m['sr_star_cumulative_ann']:.3f}"
    )
    for wid, wd in payload["windows"].items():
        print(
            f"\n=== {wid} ({wd['start_date']}..{wd['end_date']}) | PBO={wd['pbo_window']:.3f} ==="
        )
        print(
            f"{'Arm':28s} {'AT CAGR':>8s} {'PT CAGR':>8s} {'AT Sh':>6s} {'2x Sh':>6s} "
            f"{'MaxDD':>8s} {'Cal':>5s} {'Turn':>6s} {'DSR':>6s} {'TaxSav':>8s} {'ShD':>6s} "
            f"{'Gate':>5s}"
        )
        for a in wd["arms"]:
            m1 = a["after_tax_1x"]
            mp = a["pre_tax_1x"]
            m2 = a["after_tax_2x"]
            aud = a["audit"]
            fc = a["fifo_comparison"]
            tsav = f"${fc['specid_tax_savings']:,.0f}" if fc else "-"
            shd = f"{fc['specid_sharpe_delta']:+.2f}" if fc else "-"
            gt = "BM" if a["role"] == "benchmark" else ("PASS" if a["all_gates_pass"] else "FAIL")
            print(
                f"{a['arm_id']:28s} {m1['cagr'] * 100:7.2f}% {mp['cagr'] * 100:7.2f}% "
                f"{m1['sharpe']:6.2f} {m2['sharpe']:6.2f} {m1['max_dd'] * 100:7.2f}% "
                f"{m1['calmar']:5.2f} {aud['annual_turnover']:5.2f}x {a['dsr_global']:6.3f} "
                f"{tsav:>8s} {shd:>6s} {gt:>5s}"
            )


if __name__ == "__main__":
    main()

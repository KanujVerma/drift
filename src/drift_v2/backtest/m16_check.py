"""Targeted M1.6 check: GLDM ballast (CORE_70_IBIT_20_GLDM_10) & IBIT LTCG tax-cliff guard."""

from __future__ import annotations

import html
import json
import math
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from drift_v2.backtest.engine import (
    BacktestConfig,
    Strategy,
    panel_from_stitched,
    run_backtest,
)
from drift_v2.backtest.m15_tournament import (
    M15_JSON_PATH,
    _pooled_expected_max_null_sharpe,
)
from drift_v2.backtest.metrics import (
    TRADING_DAYS_PER_YEAR,
    compute_crisis_breakdown,
    compute_deflated_sharpe_ratio,
    compute_pbo_cscv,
    compute_return_metrics,
    daily_rf_from_dtb3,
)
from drift_v2.backtest.strategies import (
    BuyAndHoldBenchmark,
    Core70Ibit20Gldm10Strategy,
    CryptoTrendStrategy,
    DriftingBuyAndHoldBenchmark,
    IbitTrendLtcgGuardStrategy,
    PassiveCorePlusIbitStrategy,
    RebalancedBenchmark,
)
from drift_v2.backtest.taxes import TaxRates
from drift_v2.backtest.tournament import (
    REPORTS_DIR,
    ArmSpec,
    _evaluate_gates,
    _excess_return_array,
    _metrics_dict,
    _sanitize_json,
)
from drift_v2.data import DEFAULT_CACHE_DIR, build_stitched_dataset, fetch_all_data

M16_JSON_PATH = REPORTS_DIR / "m16_check.json"
M16_HTML_PATH = REPORTS_DIR / "m16_inline_summary.html"


def _m16_perturbations(arm: ArmSpec) -> list[tuple[str, Strategy]]:
    s = arm.strategy
    out: list[tuple[str, Strategy]] = []
    if isinstance(s, Core70Ibit20Gldm10Strategy):
        for lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            g_w = s.gldm_weight * mult
            rem_vti = 0.80 - s.schg_weight - g_w
            out.append(
                (
                    f"{arm.arm_id}_ballast_{lbl}",
                    Core70Ibit20Gldm10Strategy(
                        name=f"{arm.arm_id}_ballast_{lbl}",
                        vti_weight=rem_vti,
                        schg_weight=s.schg_weight,
                        gldm_weight=g_w,
                        ibit_sleeve_weight=s.ibit_sleeve_weight,
                        target_vol=s.target_vol,
                        sleeve_deadband=s.sleeve_deadband,
                    ),
                )
            )
            out.append(
                (
                    f"{arm.arm_id}_volband_{lbl}",
                    Core70Ibit20Gldm10Strategy(
                        name=f"{arm.arm_id}_volband_{lbl}",
                        vti_weight=s.vti_weight,
                        schg_weight=s.schg_weight,
                        gldm_weight=s.gldm_weight,
                        ibit_sleeve_weight=s.ibit_sleeve_weight,
                        target_vol=s.target_vol * mult,
                        sleeve_deadband=s.sleeve_deadband * mult,
                    ),
                )
            )
    elif isinstance(s, IbitTrendLtcgGuardStrategy):
        for lbl, mult in (("m25", 0.75), ("p25", 1.25)):
            g_min = max(
                200, min(350, int(round(300 - (300 - 200) * (1.0 - mult) if mult < 1.0 else 325)))
            )
            out.append(
                (
                    f"{arm.arm_id}_guard_{lbl}",
                    IbitTrendLtcgGuardStrategy(
                        name=f"{arm.arm_id}_guard_{lbl}",
                        target_vol=s.target_vol,
                        guard_min_days=g_min,
                        guard_max_days=s.guard_max_days,
                        deep_donchian_exit=max(40, int(round(s.deep_donchian_exit * mult))),
                    ),
                )
            )
            out.append(
                (
                    f"{arm.arm_id}_tvol_{lbl}",
                    IbitTrendLtcgGuardStrategy(
                        name=f"{arm.arm_id}_tvol_{lbl}",
                        target_vol=s.target_vol * mult,
                        guard_min_days=s.guard_min_days,
                        guard_max_days=s.guard_max_days,
                        deep_donchian_exit=s.deep_donchian_exit,
                    ),
                )
            )
    return out


def _render_m16_inline_html(
    payload: dict[str, Any],
    m15_leaders: list[dict[str, Any]],
    curves: list[tuple[str, str, pd.Series]],
    output_path: Path,
) -> None:
    """Render compact <=728px, <850px T3-theme-native HTML combining M1.5 leaders + M1.6."""
    meta = payload["meta"]
    width, height = 700, 180
    pad_l, pad_r, pad_t, pad_b = 54, 14, 16, 24
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b
    all_t0 = min(s.index[0] for _, _, s in curves if len(s))
    all_t1 = max(s.index[-1] for _, _, s in curves if len(s))
    span_d = max(1.0, float((all_t1 - all_t0).days))
    ys: list[float] = []
    for _, _, s in curves:
        arr = s.to_numpy(dtype="float64")
        arr = arr[np.isfinite(arr) & (arr > 0.0)]
        ys.extend(np.log10(arr).tolist())
    y_lo, y_hi = min(ys) - 0.04, max(ys) + 0.04

    def _x(ts: pd.Timestamp) -> float:
        return pad_l + (float((ts - all_t0).days) / span_d) * pw

    def _y(val: float) -> float:
        return pad_t + ph - ((math.log10(max(val, 1e-6)) - y_lo) / (y_hi - y_lo)) * ph

    svg = [
        f"<svg viewBox='0 0 {width} {height}' style='width:100%;height:auto;display:block;' "
        "role='img' aria-label='M1.5 Leaders vs M1.6 Hypotheses (2015+ After-Tax Log)'>",
        f"<rect x='{pad_l}' y='{pad_t}' width='{pw}' height='{ph}' "
        "fill='none' stroke='var(--border)' stroke-width='1'/>",
    ]
    for i in range(4):
        frac = i / 3.0
        py = pad_t + ph - frac * ph
        dv = 10.0 ** (y_lo + frac * (y_hi - y_lo))
        lbl = f"${dv:,.0f}" if dv < 100_000 else f"${dv / 1000:,.0f}k"
        svg.append(
            f"<line x1='{pad_l}' y1='{py:.1f}' x2='{pad_l + pw}' y2='{py:.1f}' "
            "stroke='var(--border)' stroke-opacity='0.45' stroke-width='1'/>"
        )
        svg.append(
            f"<text x='{pad_l - 6}' y='{py + 3:.1f}' text-anchor='end' "
            "fill='var(--muted-foreground)' font-size='10' "
            f"font-family='var(--font-mono)'>{html.escape(lbl)}</text>"
        )
    for yr in (2015, 2018, 2021, 2024, 2026):
        ts = pd.Timestamp(f"{yr}-01-01")
        if all_t0 <= ts <= all_t1:
            svg.append(
                f"<text x='{_x(ts):.1f}' y='{pad_t + ph + 15}' text-anchor='middle' "
                "fill='var(--muted-foreground)' font-size='10' "
                f"font-family='var(--font-mono)'>{yr}</text>"
            )
    for aid, color_var, ser in curves:
        if len(ser) > 220:
            ser = ser.iloc[np.unique(np.linspace(0, len(ser) - 1, 220).astype(int))]
        pts = [
            f"{_x(pd.Timestamp(str(dt))):.1f},{_y(float(v)):.1f}"
            for dt, v in ser.items()
            if math.isfinite(float(v)) and float(v) > 0.0
        ]
        if len(pts) >= 2:
            dash = " stroke-dasharray='4,2'" if aid.startswith("BM_") else ""
            sw = "2.1" if aid in ("CORE_70_IBIT_20_GLDM_10", "IBIT_TREND_LTCG_GUARD") else "1.35"
            svg.append(
                f"<polyline fill='none' stroke='{color_var}' stroke-width='{sw}'{dash} "
                f"points='{' '.join(pts)}'/>"
            )
    svg.append("</svg>")
    legend = "".join(
        "<span style='display:inline-flex;align-items:center;gap:4px;'>"
        f"<span style='width:10px;height:3px;background:{c};display:inline-block;'></span>"
        f"{html.escape(aid)}</span>"
        for aid, c, _ in curves
    )

    def _row(a: dict[str, Any], tag: str) -> str:
        m1 = a["after_tax_1x"]
        aud = a["audit"]
        fc = a.get("fifo_comparison")
        tsav = "-"
        if fc is not None:
            v = fc["specid_tax_savings"]
            tsav = f"+${v:,.0f}" if v >= 0 else f"-${abs(v):,.0f}"
        bdg = (
            "<span class='bdg bm'>BM</span>"
            if a["role"] == "benchmark"
            else (
                "<span class='bdg ok'>PASS</span>"
                if a["all_gates_pass"]
                else "<span class='bdg no'>FAIL</span>"
            )
        )
        return (
            "<tr>"
            f"<td class='nm'>{html.escape(a['arm_id'])} "
            f"<span class='tag'>{html.escape(tag)}</span></td>"
            f"<td class='n'>{m1['cagr'] * 100:.1f}%</td>"
            f"<td class='n'>{m1['sharpe']:.2f}</td>"
            f"<td class='n'>{m1['max_dd'] * 100:.1f}%</td>"
            f"<td class='n'>{m1['calmar']:.2f}</td>"
            f"<td class='n'>{aud['annual_turnover']:.2f}x</td>"
            f"<td class='n'>{a['dsr_global']:.2f}</td>"
            f"<td class='n'>{tsav}</td>"
            f"<td class='c'>{bdg}</td>"
            "</tr>"
        )

    m16_rows = "".join(_row(a, "M1.6" if a.get("is_new_m16") else "ctrl") for a in payload["arms"])
    lead_rows = "".join(_row(a, "M1.5") for a in m15_leaders)

    ltcg_d = payload["comparisons"]["ltcg_guard_vs_volcap25"]
    bal_d = payload["comparisons"]["ballast_vs_passive_core25"]

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>M1.5 + M1.6 Summary</title>
<style>
  * {{ box-sizing:border-box; }}
  html, body {{
    margin:0; padding:0; background:transparent; color:var(--foreground);
    font-family:var(--font-sans, system-ui, sans-serif); font-size:11px; line-height:1.3;
  }}
  .wrap {{ max-width:728px; width:100%; overflow:hidden; }}
  .kpis {{ display:grid; grid-template-columns:repeat(4,1fr); gap:6px; margin-bottom:8px; }}
  .k {{
    border:1px solid var(--border); border-radius:var(--radius,6px);
    padding:6px 8px; background:var(--card,transparent);
  }}
  .kl {{
    font-size:9px; color:var(--muted-foreground);
    text-transform:uppercase; letter-spacing:0.04em;
  }}
  .kv {{ font-size:14px; font-weight:700; font-family:var(--font-mono,monospace); }}
  .box {{
    border:1px solid var(--border); border-radius:var(--radius,6px);
    padding:6px 8px; margin-bottom:8px; background:var(--card,transparent);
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
  th:first-child {{ text-align:left; width:35%; }}
  th:last-child, td.c {{ text-align:center; width:8%; }}
  td.nm {{ font-weight:600; text-align:left; }}
  td.n {{ text-align:right; font-family:var(--font-mono,monospace); }}
  .tag {{ font-size:8px; color:var(--muted-foreground); font-weight:500; }}
  .bdg {{
    display:inline-block; padding:1px 4px; border-radius:999px;
    font-size:8.5px; font-weight:700;
  }}
  .ok {{ color:var(--success); border:1px solid var(--success); }}
  .no {{ color:var(--destructive); border:1px solid var(--destructive); }}
  .bm {{ color:var(--muted-foreground); border:1px solid var(--border); }}
  .dl {{ display:grid; grid-template-columns:1fr 1fr; gap:6px; font-size:10px; }}
  .di {{
    border:1px solid var(--border); border-radius:var(--radius,6px);
    padding:5px 7px; background:var(--secondary,transparent);
  }}
  .ft {{ font-size:9.5px; color:var(--muted-foreground); margin-top:4px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="kpis">
    <div class="k"><div class="kl">Cumulative Trials</div>
      <div class="kv">{meta["n_total_cumulative_trials"]}</div></div>
    <div class="k"><div class="kl">Null Max SR*</div>
      <div class="kv">{meta["sr_star_cumulative_ann"]:.3f}</div></div>
    <div class="k"><div class="kl">M1.6 PBO (S=16)</div>
      <div class="kv">{payload["pbo_window"]:.3f}</div></div>
    <div class="k"><div class="kl">Cliff Triggers</div>
      <div class="kv">{ltcg_d["guard_triggers"]}</div></div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>2015+ After-Tax Curves: M1.6 Hypotheses vs Controls (Log)</span>
      <span class="sub">2015-01-01..{meta["end_date"]} • SpecID</span>
    </div>
    {"".join(svg)}
    <div class="leg">{legend}</div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>M1.6 Targeted Check (Common Window 2015+, Hard M1 Gates)</span>
      <span class="sub">N_cum=190+{meta["m16_new_trials"]}</span>
    </div>
    <table><thead><tr>
      <th>Arm</th><th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Cal</th>
      <th>Turn</th><th>DSR</th><th>TaxSav</th><th>Gate</th>
    </tr></thead><tbody>{m16_rows}</tbody></table>
  </div>
  <div class="box">
    <div class="hdr">
      <span>M1.5 Leaders Reference (SpecID)</span>
      <span class="sub">Unchanged M1.5 outputs</span>
    </div>
    <table><thead><tr>
      <th>Arm</th><th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Cal</th>
      <th>Turn</th><th>DSR</th><th>TaxSav</th><th>Gate</th>
    </tr></thead><tbody>{lead_rows}</tbody></table>
  </div>
  <div class="dl">
    <div class="di"><strong>GLDM Ballast vs Core+IBIT25:</strong>
      CAGR {bal_d["cagr_delta"] * 100:+.2f}%, Sh {bal_d["sharpe_delta"]:+.2f},
      DD {bal_d["max_dd_delta"] * 100:+.2f}%, Tax {bal_d["tax_delta"]:+,.0f}$</div>
    <div class="di"><strong>LTCG Guard vs VolCap25:</strong>
      CAGR {ltcg_d["cagr_delta"] * 100:+.2f}%, Sh {ltcg_d["sharpe_delta"]:+.2f},
      DD {ltcg_d["max_dd_delta"] * 100:+.2f}%, Tax {ltcg_d["tax_delta"]:+,.0f}$</div>
  </div>
  <div class="ft">
    Exact FIFO/SpecID • 35% STCG / 15% LTCG / 28% GLDM / 35% SGOV div •
    GFV=0 on all arms • Zero lookahead Day T close → T+1 open.
  </div>
</div>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(doc, encoding="utf-8")


def run_m16_check(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    m15_json_path: Path = M15_JSON_PATH,
    output_json: Path = M16_JSON_PATH,
    output_html: Path = M16_HTML_PATH,
) -> dict[str, Any]:
    """Run targeted M1.6 hypotheses against M1.5 controls with cumulative N_total=190+M1.6."""
    m15_data = json.loads(m15_json_path.read_text(encoding="utf-8"))
    prev_n = int(m15_data["meta"]["n_total_cumulative_trials"])
    prev_var = float(m15_data["meta"]["pooled_trial_variance_daily"])

    fetched = fetch_all_data(cache_dir=cache_dir, refresh=False)
    ds = build_stitched_dataset(fetched, write_metadata_path=None)
    panel = panel_from_stitched(ds, use_24_7_crypto=False)
    end_date = panel.dates[-1].strftime("%Y-%m-%d")
    sdate = "2015-01-01"
    rf = daily_rf_from_dtb3(ds.dtb3_daily_rate, panel.dates)
    ref_idx = panel.dates[
        (panel.dates >= pd.Timestamp(sdate)) & (panel.dates <= pd.Timestamp(end_date))
    ]

    arms = [
        ArmSpec("BM_SPY", "SPY Buy & Hold", "benchmark", BuyAndHoldBenchmark("BM_SPY", "SPY")),
        ArmSpec(
            "BM_60_40",
            "60/40 SPY/IEF",
            "benchmark",
            RebalancedBenchmark("BM_60_40", {"SPY": 0.60, "IEF": 0.40}, deadband=0.05),
        ),
        ArmSpec(
            "BM_50_50_SPY_QQQ",
            "50/50 SPY/QQQ B&H",
            "benchmark",
            DriftingBuyAndHoldBenchmark("BM_50_50_SPY_QQQ", {"SPY": 0.50, "QQQ": 0.50}),
        ),
        ArmSpec("BM_IBIT", "IBIT B&H", "benchmark", BuyAndHoldBenchmark("BM_IBIT", "IBIT")),
        ArmSpec(
            "IBIT_TREND_VOLCAP_25",
            "IBIT Trend Vol-Cap 25% (M1.5 control)",
            "crypto",
            CryptoTrendStrategy("IBIT_TREND_VOLCAP_25", ("IBIT",), "SGOV", target_vol=0.25),
        ),
        ArmSpec(
            "PASSIVE_CORE_PLUS_IBIT_25",
            "75% VTI/SCHG + 25% IBIT25 (M1.5 control)",
            "blend",
            PassiveCorePlusIbitStrategy(),
        ),
        ArmSpec(
            "CORE_70_IBIT_20_GLDM_10",
            "45/25 VTI/SCHG + 10% GLDM + 20% IBIT25",
            "blend",
            Core70Ibit20Gldm10Strategy(),
        ),
        ArmSpec(
            "IBIT_TREND_LTCG_GUARD",
            "IBIT Vol-Cap 25% + 300-365d LTCG Guard",
            "crypto",
            IbitTrendLtcgGuardStrategy(),
        ),
    ]
    new_m16_ids = {"CORE_70_IBIT_20_GLDM_10", "IBIT_TREND_LTCG_GUARD"}

    m16_new_trial_sharpes: list[float] = []
    raw: dict[str, dict[str, Any]] = {}
    win_ex_cols: list[np.ndarray] = []
    curves: list[tuple[str, str, pd.Series]] = []
    color_map = {
        "BM_SPY": "var(--muted-foreground)",
        "PASSIVE_CORE_PLUS_IBIT_25": "var(--chart-2)",
        "IBIT_TREND_VOLCAP_25": "var(--chart-3)",
        "CORE_70_IBIT_20_GLDM_10": "var(--chart-1)",
        "IBIT_TREND_LTCG_GUARD": "var(--chart-4)",
    }

    for arm in arms:
        cfg_spec = BacktestConfig(
            start_date=sdate,
            end_date=end_date,
            slippage_multiplier=1.0,
            taxes_enabled=True,
            tax_rates=TaxRates(),
            lot_selection="tax_optimal",
        )
        cfg_pre = BacktestConfig(start_date=sdate, end_date=end_date, taxes_enabled=False)
        cfg_2x = BacktestConfig(
            start_date=sdate,
            end_date=end_date,
            slippage_multiplier=2.0,
            taxes_enabled=True,
            tax_rates=TaxRates(),
            lot_selection="tax_optimal",
        )
        res_1x = run_backtest(panel, arm.strategy, cfg_spec)
        guard_triggers = (
            arm.strategy.guard_triggers
            if isinstance(arm.strategy, IbitTrendLtcgGuardStrategy)
            else 0
        )
        res_pre = run_backtest(panel, arm.strategy, cfg_pre)
        res_2x = run_backtest(panel, arm.strategy, cfg_2x)

        m_1x = compute_return_metrics(res_1x.equity, rf_daily=rf)
        m_pre = compute_return_metrics(res_pre.equity, rf_daily=rf)
        m_2x = compute_return_metrics(res_2x.equity, rf_daily=rf)
        crisis = compute_crisis_breakdown(res_1x.equity, rf_daily=rf)
        sr_daily = m_1x.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR)

        is_new = arm.arm_id in new_m16_ids
        if is_new:
            m16_new_trial_sharpes.append(sr_daily)

        fifo_cmp: dict[str, float] | None = None
        perturb_sharpes: list[float] = []
        pbo_fam: float | None = None

        if arm.role != "benchmark":
            cfg_fifo = BacktestConfig(
                start_date=sdate,
                end_date=end_date,
                slippage_multiplier=1.0,
                taxes_enabled=True,
                tax_rates=TaxRates(),
                lot_selection="fifo",
            )
            res_fifo = run_backtest(panel, arm.strategy, cfg_fifo)
            m_fifo = compute_return_metrics(res_fifo.equity, rf_daily=rf)
            fifo_cmp = {
                "fifo_at_cagr": m_fifo.cagr,
                "fifo_at_sharpe": m_fifo.sharpe,
                "fifo_taxes_paid": res_fifo.total_taxes_paid,
                "specid_tax_savings": res_fifo.total_taxes_paid - res_1x.total_taxes_paid,
                "specid_cagr_delta": m_1x.cagr - m_fifo.cagr,
                "specid_sharpe_delta": m_1x.sharpe - m_fifo.sharpe,
            }
            ex_col = _excess_return_array(res_1x.equity, rf, align_index=ref_idx)
            win_ex_cols.append(ex_col)

            if is_new:
                fam_cols = [ex_col]
                for _vn, vs in _m16_perturbations(arm):
                    vr = run_backtest(panel, vs, cfg_spec)
                    vm = compute_return_metrics(vr.equity, rf_daily=rf)
                    perturb_sharpes.append(vm.sharpe)
                    m16_new_trial_sharpes.append(vm.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR))
                    vx = _excess_return_array(vr.equity, rf, align_index=ref_idx)
                    win_ex_cols.append(vx)
                    fam_cols.append(vx)
                pbo_fam, _ = compute_pbo_cscv(np.column_stack(fam_cols), n_blocks=16)

        if arm.arm_id in color_map:
            curves.append((arm.arm_id, color_map[arm.arm_id], res_1x.equity))

        raw[arm.arm_id] = {
            "arm": arm,
            "is_new": is_new,
            "res_1x": res_1x,
            "m_1x": m_1x,
            "m_pre": m_pre,
            "m_2x": m_2x,
            "crisis": crisis,
            "sr_daily": sr_daily,
            "fifo_cmp": fifo_cmp,
            "perturb_sharpes": perturb_sharpes,
            "pbo_fam": pbo_fam,
            "guard_triggers": guard_triggers,
        }

    pbo_win, pbo_diag = compute_pbo_cscv(np.column_stack(win_ex_cols), n_blocks=16)
    n_total, var_pool, sr_star_daily = _pooled_expected_max_null_sharpe(
        m1_n=prev_n, m1_var=prev_var, m15_trial_sharpes=m16_new_trial_sharpes
    )
    sr_star_ann = sr_star_daily * math.sqrt(TRADING_DAYS_PER_YEAR)

    bm_spy_1x = _metrics_dict(raw["BM_SPY"]["m_1x"])
    bm_6040_1x = _metrics_dict(raw["BM_60_40"]["m_1x"])
    bm_spy_2x = _metrics_dict(raw["BM_SPY"]["m_2x"])

    arms_out: list[dict[str, Any]] = []
    for aid, b in raw.items():
        arm_s: ArmSpec = b["arm"]
        m_1x = b["m_1x"]
        m_2x = b["m_2x"]
        res_1x = b["res_1x"]
        dsr_cum = compute_deflated_sharpe_ratio(
            candidate_sharpe=float(b["sr_daily"]),
            expected_max_null_sharpe=sr_star_daily,
            sample_size_sessions=max(2, int(round(m_1x.years * TRADING_DAYS_PER_YEAR))),
            sample_skewness=m_1x.skewness,
            sample_kurtosis=m_1x.kurtosis,
        )
        ps: list[float] = b["perturb_sharpes"]
        p_min = p_mean = None
        if ps:
            ratios = [p / m_1x.sharpe for p in ps] if m_1x.sharpe > 1e-6 else [0.0] * len(ps)
            p_min = float(np.min(ratios))
            p_mean = float(np.mean(ratios))
        gates = _evaluate_gates(
            role=arm_s.role,
            after_1x=_metrics_dict(m_1x),
            after_2x=_metrics_dict(m_2x),
            bm_spy_1x=bm_spy_1x,
            bm_6040_1x=bm_6040_1x,
            bm_spy_2x=bm_spy_2x,
            dsr_global=dsr_cum,
            pbo_window=pbo_win,
            perturb_min_ret=p_min,
            perturb_mean_ret=p_mean,
            gfv_count=res_1x.gfv_count,
        )
        arms_out.append(
            {
                "arm_id": aid,
                "label": arm_s.label,
                "role": arm_s.role,
                "is_new_m16": bool(b["is_new"]),
                "after_tax_1x": _metrics_dict(m_1x),
                "pre_tax_1x": _metrics_dict(b["m_pre"]),
                "after_tax_2x": _metrics_dict(m_2x),
                "fifo_comparison": b["fifo_cmp"],
                "audit": {
                    "annual_turnover": res_1x.annual_turnover,
                    "trade_count": res_1x.trade_count,
                    "total_taxes_paid": res_1x.total_taxes_paid,
                    "total_slippage_drag": res_1x.total_slippage_drag,
                    "total_dividends_received": res_1x.total_dividends_received,
                    "gfv_count": res_1x.gfv_count,
                    "wash_sales_count": res_1x.wash_sales_count,
                    "guard_triggers": int(b["guard_triggers"]),
                },
                "crisis": b["crisis"],
                "dsr_global": dsr_cum,
                "pbo_window": pbo_win,
                "pbo_family": b["pbo_fam"],
                "perturb_count": len(ps),
                "perturb_min_retention": p_min,
                "perturb_mean_retention": p_mean,
                "gates": gates,
                "all_gates_pass": bool(gates) and all(bool(g["pass"]) for g in gates.values()),
            }
        )

    c_bal = raw["CORE_70_IBIT_20_GLDM_10"]
    c_pas = raw["PASSIVE_CORE_PLUS_IBIT_25"]
    c_grd = raw["IBIT_TREND_LTCG_GUARD"]
    c_v25 = raw["IBIT_TREND_VOLCAP_25"]

    payload: dict[str, Any] = {
        "meta": {
            "round": "M1.6",
            "window": "common_2015",
            "start_date": sdate,
            "end_date": end_date,
            "prev_m15_cumulative_trials": prev_n,
            "m16_new_trials": len(m16_new_trial_sharpes),
            "n_total_cumulative_trials": n_total,
            "pooled_trial_variance_daily": var_pool,
            "sr_star_cumulative_daily": sr_star_daily,
            "sr_star_cumulative_ann": sr_star_ann,
        },
        "pbo_window": pbo_win,
        "pbo_diagnostics": pbo_diag,
        "comparisons": {
            "ballast_vs_passive_core25": {
                "cagr_delta": c_bal["m_1x"].cagr - c_pas["m_1x"].cagr,
                "sharpe_delta": c_bal["m_1x"].sharpe - c_pas["m_1x"].sharpe,
                "max_dd_delta": c_bal["m_1x"].max_dd - c_pas["m_1x"].max_dd,
                "tax_delta": c_bal["res_1x"].total_taxes_paid - c_pas["res_1x"].total_taxes_paid,
            },
            "ltcg_guard_vs_volcap25": {
                "cagr_delta": c_grd["m_1x"].cagr - c_v25["m_1x"].cagr,
                "sharpe_delta": c_grd["m_1x"].sharpe - c_v25["m_1x"].sharpe,
                "max_dd_delta": c_grd["m_1x"].max_dd - c_v25["m_1x"].max_dd,
                "tax_delta": c_grd["res_1x"].total_taxes_paid - c_v25["res_1x"].total_taxes_paid,
                "guard_triggers": int(c_grd["guard_triggers"]),
            },
        },
        "splices": [asdict(s) for s in ds.splices],
        "arms": arms_out,
    }

    m15_leaders = [
        a
        for a in m15_data["windows"]["common_2015"]["arms"]
        if a["arm_id"] in ("IBIT_TREND_VOLCAP_20", "TAX_SMART_CORE_1X", "CORE_2X_SLOW_WEEKLY")
    ]
    sanitized: dict[str, Any] = _sanitize_json(payload)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(sanitized, indent=2, allow_nan=False), encoding="utf-8")
    _render_m16_inline_html(sanitized, m15_leaders, curves, output_html)
    return sanitized


def main() -> None:
    p = run_m16_check()
    m = p["meta"]
    print(
        f"M1.6 Check Complete | End: {m['end_date']} | N_cum={m['n_total_cumulative_trials']} "
        f"(M1+M1.5={m['prev_m15_cumulative_trials']} + M1.6={m['m16_new_trials']}) "
        f"| SR*={m['sr_star_cumulative_ann']:.3f} | PBO={p['pbo_window']:.3f}"
    )
    print(
        f"{'Arm':28s} {'AT CAGR':>8s} {'PT CAGR':>8s} {'AT Sh':>6s} {'MaxDD':>8s} "
        f"{'Cal':>5s} {'Turn':>6s} {'DSR':>6s} {'Tax$':>8s} {'Trig':>5s} {'Gate':>5s}"
    )
    for a in p["arms"]:
        m1 = a["after_tax_1x"]
        mp = a["pre_tax_1x"]
        aud = a["audit"]
        gt = "BM" if a["role"] == "benchmark" else ("PASS" if a["all_gates_pass"] else "FAIL")
        print(
            f"{a['arm_id']:28s} {m1['cagr'] * 100:7.2f}% {mp['cagr'] * 100:7.2f}% "
            f"{m1['sharpe']:6.2f} {m1['max_dd'] * 100:7.2f}% {m1['calmar']:5.2f} "
            f"{aud['annual_turnover']:5.2f}x {a['dsr_global']:6.3f} "
            f"${aud['total_taxes_paid']:7,.0f} {aud['guard_triggers']:5d} {gt:>5s}"
        )


if __name__ == "__main__":
    main()

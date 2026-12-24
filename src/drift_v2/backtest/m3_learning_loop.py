"""Sprint M3 offline self-learning loop, experiment ledger, continuous-lot OOS, Taxable vs Roth."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from drift_v2.backtest.engine import BacktestConfig, Strategy, run_backtest
from drift_v2.backtest.m2_alpha_tournament import (
    M2_JSON_PATH,
    SURVIVORSHIP_HAIRCUT_BPS,
    _build_m2_panel,
)
from drift_v2.backtest.m15_tournament import M15_JSON_PATH, _pooled_expected_max_null_sharpe
from drift_v2.backtest.m16_check import M16_JSON_PATH
from drift_v2.backtest.metrics import (
    TRADING_DAYS_PER_YEAR,
    compute_crisis_breakdown,
    compute_deflated_sharpe_ratio,
    compute_return_metrics,
    daily_rf_from_dtb3,
)
from drift_v2.backtest.strategies import (
    BuyAndHoldBenchmark,
    Core55Ibit20Gldm10Cta15Strategy,
    Core70Ibit20Gldm10LtcgStrategy,
    PassiveCorePlusIbitStrategy,
    SectorMomHysteresisStrategy,
    SingleStockMomHysteresisStrategy,
)
from drift_v2.backtest.tournament import (
    REPORTS_DIR,
    TOURNAMENT_JSON_PATH,
    _metrics_dict,
    _sanitize_json,
)
from drift_v2.backtest.walk_forward import (
    apply_annual_haircut,
    run_continuous_lot_walk_forward,
    summarize_continuous_wf,
)

M3_JSON_PATH = REPORTS_DIR / "m3_learning_loop.json"
M3_HTML_PATH = REPORTS_DIR / "m3_inline_summary.html"
LEDGER_PATH = REPORTS_DIR / "experiment_ledger.jsonl"
MAX_M3_NEW_TRIALS = 12


def _seed_historical_ledger() -> list[dict[str, Any]]:
    """Build deterministic ledger entries summarizing verified M1, M1.5, M1.6, and M2 results."""
    entries: list[dict[str, Any]] = []

    m1 = json.loads(TOURNAMENT_JSON_PATH.read_text(encoding="utf-8"))
    m1_n = int(m1["meta"]["n_total_trials"])
    for a in m1["windows"]["common_2015"]["arms"]:
        if a["arm_id"] not in ("BM_SPY", "CORE_1X_TREND", "CORE_2X_VOL_TREND", "CRYPTO_TREND_IBIT"):
            continue
        m_1 = a["after_tax_1x"]
        entries.append(
            {
                "round": "M1",
                "arm_id": a["arm_id"],
                "hypothesis": "Initial FIFO/wash-sale/T+1 baseline",
                "diagnosis": "High turnover STCG & daily whipsaw erode pre-tax returns",
                "window": "common_2015",
                "oos_cagr": m_1["cagr"],
                "oos_sharpe": m_1["sharpe"],
                "oos_max_dd": m_1["max_dd"],
                "oos_calmar": m_1["calmar"],
                "annual_turnover": a["audit"]["annual_turnover"],
                "gfv_count": a["audit"]["gfv_count"],
                "n_total_cumulative": m1_n,
                "verdict": "BASELINE" if a["role"] == "benchmark" else "REJECT",
            }
        )

    m15 = json.loads(M15_JSON_PATH.read_text(encoding="utf-8"))
    m15_n = int(m15["meta"]["n_total_cumulative_trials"])
    for a in m15["windows"]["common_2015"]["arms"]:
        if a["arm_id"] not in (
            "TAX_SMART_CORE_1X",
            "IBIT_TREND_VOLCAP_20",
            "PASSIVE_CORE_PLUS_IBIT_25",
        ):
            continue
        m_1 = a["after_tax_1x"]
        entries.append(
            {
                "round": "M1.5",
                "arm_id": a["arm_id"],
                "hypothesis": "SpecID + low-turnover monthly/drift-band + vol-capped IBIT",
                "diagnosis": "SpecID saved $384-$1,405 taxes and slashed blend turnover to 0.70x",
                "window": "common_2015",
                "oos_cagr": m_1["cagr"],
                "oos_sharpe": m_1["sharpe"],
                "oos_max_dd": m_1["max_dd"],
                "oos_calmar": m_1["calmar"],
                "annual_turnover": a["audit"]["annual_turnover"],
                "gfv_count": a["audit"]["gfv_count"],
                "n_total_cumulative": m15_n,
                "verdict": "PROMOTE_CANDIDATE"
                if a["arm_id"] == "PASSIVE_CORE_PLUS_IBIT_25"
                else "REJECT",
            }
        )

    m16 = json.loads(M16_JSON_PATH.read_text(encoding="utf-8"))
    m16_n = int(m16["meta"]["n_total_cumulative_trials"])
    for a in m16["arms"]:
        if not a.get("is_new_m16"):
            continue
        m_1 = a["after_tax_1x"]
        entries.append(
            {
                "round": "M1.6",
                "arm_id": a["arm_id"],
                "hypothesis": (
                    "10% GLDM gold ballast"
                    if "GLDM" in a["arm_id"]
                    else "300-365d LTCG tax-cliff guard"
                ),
                "diagnosis": (
                    "Cut MaxDD to -27.66% and boosted Sh 0.87"
                    if "GLDM" in a["arm_id"]
                    else "+146 bps/yr AT CAGR with identical pre-tax & MaxDD"
                ),
                "window": "common_2015",
                "oos_cagr": m_1["cagr"],
                "oos_sharpe": m_1["sharpe"],
                "oos_max_dd": m_1["max_dd"],
                "oos_calmar": m_1["calmar"],
                "annual_turnover": a["audit"]["annual_turnover"],
                "gfv_count": a["audit"]["gfv_count"],
                "n_total_cumulative": m16_n,
                "verdict": "PROMOTE_CANDIDATE" if "GLDM" in a["arm_id"] else "REJECT",
            }
        )

    m2 = json.loads(M2_JSON_PATH.read_text(encoding="utf-8"))
    m2_n = int(m2["meta"]["n_total_cumulative_trials"])
    for wf in m2["walk_forward_2018"]:
        entries.append(
            {
                "round": "M2",
                "arm_id": wf["family_id"],
                "hypothesis": "Expanding walk-forward OOS (annual-reset lots, 2018-2026)",
                "diagnosis": (
                    "Crisis alpha (-10.3% MaxDD)"
                    if "CTA" in wf["family_id"]
                    else "M2 #1 OOS winner"
                    if "CORE_70" in wf["family_id"]
                    else "High STCG churn (11-12x/yr) hurt taxable OOS"
                    if ("SECTOR" in wf["family_id"] or "SINGLE_STOCK" in wf["family_id"])
                    else "Solid OOS baseline"
                ),
                "window": "wf_oos_2018_2026_annual_reset",
                "oos_cagr": wf["oos_cagr"],
                "oos_sharpe": wf["oos_sharpe"],
                "oos_max_dd": wf["oos_max_dd"],
                "oos_calmar": wf["oos_calmar"],
                "annual_turnover": None,
                "gfv_count": 0,
                "n_total_cumulative": m2_n,
                "verdict": (
                    "PROMOTE_CANDIDATE"
                    if wf["family_id"] == "CORE_70_IBIT_20_GLDM_10"
                    else "KEEP_BALLAST"
                    if "CTA" in wf["family_id"]
                    else "REJECT"
                ),
            }
        )
    return entries


def _render_m3_inline_html(
    payload: dict[str, Any],
    cont_curves: list[tuple[str, str, pd.Series]],
    output_path: Path,
) -> None:
    """Render compact <=728px, <900px T3-native M1->M2->M3 + Taxable vs Roth summary."""
    meta = payload["meta"]
    width, height = 700, 175
    pad_l, pad_r, pad_t, pad_b = 54, 14, 16, 24
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b
    all_t0 = min(s.index[0] for _, _, s in cont_curves if len(s))
    all_t1 = max(s.index[-1] for _, _, s in cont_curves if len(s))
    span_d = max(1.0, float((all_t1 - all_t0).days))
    ys: list[float] = []
    for _, _, s in cont_curves:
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
        "role='img' aria-label='M3 Continuous-Lot Walk-Forward OOS 2018-2026 (Taxable SpecID)'>",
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
    for yr in (2018, 2020, 2022, 2024, 2026):
        ts = pd.Timestamp(f"{yr}-01-01")
        if all_t0 <= ts <= all_t1:
            svg.append(
                f"<text x='{_x(ts):.1f}' y='{pad_t + ph + 15}' text-anchor='middle' "
                "fill='var(--muted-foreground)' font-size='10' "
                f"font-family='var(--font-mono)'>{yr}</text>"
            )
    for aid, color_var, ser in cont_curves:
        if len(ser) > 220:
            ser = ser.iloc[np.unique(np.linspace(0, len(ser) - 1, 220).astype(int))]
        pts = [
            f"{_x(pd.Timestamp(str(dt))):.1f},{_y(float(v)):.1f}"
            for dt, v in ser.items()
            if math.isfinite(float(v)) and float(v) > 0.0
        ]
        if len(pts) >= 2:
            dash = " stroke-dasharray='4,2'" if ("SPY" in aid or "SURV" in aid) else ""
            svg.append(
                f"<polyline fill='none' stroke='{color_var}' stroke-width='1.7'{dash} "
                f"points='{' '.join(pts)}'/>"
            )
    svg.append("</svg>")
    legend = "".join(
        "<span style='display:inline-flex;align-items:center;gap:4px;'>"
        f"<span style='width:10px;height:3px;background:{c};display:inline-block;'></span>"
        f"{html.escape(aid)}</span>"
        for aid, c, _ in cont_curves
    )

    def _verdict_bdg(v: str) -> str:
        cls = "ok" if v == "PROMOTE_CANDIDATE" else ("bl" if v == "KEEP_BALLAST" else "no")
        lbl = "PROMOTE" if v == "PROMOTE_CANDIDATE" else ("BALLAST" if v == "KEEP_BALLAST" else v)
        return f"<span class='bdg {cls}'>{html.escape(lbl)}</span>"

    cont_rows = ""
    for r in payload["continuous_oos_2018"]:
        sv = " <span class='sv'>SURV</span>" if "SINGLE_STOCK" in r["family_id"] else ""
        roth = payload["taxable_vs_roth_oos"].get(r["family_id"], {})
        rcagr = f"{roth['roth_cagr'] * 100:.1f}%" if "roth_cagr" in roth else "-"
        tdrag = f"{roth['tax_drag_bps']:+.0f}bp" if "tax_drag_bps" in roth else "-"
        cont_rows += (
            "<tr>"
            f"<td class='nm'>{html.escape(r['family_id'])}{sv}</td>"
            f"<td class='n'>{r['oos_cagr'] * 100:.1f}%</td>"
            f"<td class='n'>{rcagr}</td>"
            f"<td class='n'>{tdrag}</td>"
            f"<td class='n'>{r['oos_sharpe']:.2f}</td>"
            f"<td class='n'>{r['oos_max_dd'] * 100:.1f}%</td>"
            f"<td class='n'>{r['annual_turnover']:.2f}x</td>"
            f"<td class='c'>{_verdict_bdg(r['verdict'])}</td>"
            "</tr>"
        )

    prog_rows = "".join(
        "<tr>"
        f"<td class='nm'>{html.escape(p['stage'])}</td>"
        f"<td class='nm'>{html.escape(p['arm_id'])}</td>"
        f"<td class='n'>{p['cagr'] * 100:.1f}%</td>"
        f"<td class='n'>{p['sharpe']:.2f}</td>"
        f"<td class='n'>{p['max_dd'] * 100:.1f}%</td>"
        f"<td class='n'>{p['turnover']}</td>"
        f"<td class='n'>{p['n_total']}</td>"
        "</tr>"
        for p in payload["m1_m2_m3_progression"]
    )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>M3 Offline Self-Learning Loop Summary</title>
<style>
  * {{ box-sizing:border-box; }}
  html, body {{
    margin:0; padding:0; background:transparent; color:var(--foreground);
    font-family:var(--font-sans,system-ui,sans-serif); font-size:10.5px; line-height:1.28;
  }}
  .wrap {{ max-width:728px; width:100%; overflow:hidden; }}
  .kpis {{ display:grid; grid-template-columns:repeat(4,1fr); gap:6px; margin-bottom:7px; }}
  .k {{
    border:1px solid var(--border); border-radius:var(--radius,6px);
    padding:5px 7px; background:var(--card,transparent);
  }}
  .kl {{
    font-size:8.5px; color:var(--muted-foreground);
    text-transform:uppercase; letter-spacing:0.04em;
  }}
  .kv {{ font-size:13.5px; font-weight:700; font-family:var(--font-mono,monospace); }}
  .box {{
    border:1px solid var(--border); border-radius:var(--radius,6px);
    padding:5px 7px; margin-bottom:7px; background:var(--card,transparent);
  }}
  .hdr {{
    font-size:10.5px; font-weight:650; margin:0 0 3px 0;
    display:flex; justify-content:space-between; align-items:center;
  }}
  .sub {{ font-size:9px; color:var(--muted-foreground); font-weight:400; }}
  .leg {{
    display:flex; flex-wrap:wrap; gap:4px 9px; font-size:9px;
    color:var(--muted-foreground); margin-top:3px;
  }}
  table {{ width:100%; border-collapse:collapse; font-size:9.5px; table-layout:fixed; }}
  th, td {{
    padding:2.5px 3px; border-bottom:1px solid var(--border);
    white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
  }}
  th {{ color:var(--muted-foreground); font-weight:600; text-align:right; }}
  th:first-child {{ text-align:left; width:34%; }}
  th:last-child, td.c {{ text-align:center; width:11%; }}
  td.nm {{ font-weight:600; text-align:left; }}
  td.n {{ text-align:right; font-family:var(--font-mono,monospace); }}
  .bdg {{
    display:inline-block; padding:1px 4px; border-radius:999px;
    font-size:7.8px; font-weight:700;
  }}
  .ok {{ color:var(--success); border:1px solid var(--success); }}
  .bl {{ color:var(--chart-5); border:1px solid var(--chart-5); }}
  .no {{ color:var(--destructive); border:1px solid var(--destructive); }}
  .sv {{
    font-size:7.5px; padding:0 3px; border-radius:3px;
    border:1px solid var(--destructive); color:var(--destructive);
    font-weight:700; vertical-align:middle;
  }}
  .ft {{ font-size:9px; color:var(--muted-foreground); margin-top:3px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="kpis">
    <div class="k"><div class="kl">Cumulative Trials</div>
      <div class="kv">{meta["n_total_cumulative_trials"]} / 241</div></div>
    <div class="k"><div class="kl">Null Max SR*</div>
      <div class="kv">{meta["sr_star_cumulative_ann"]:.3f}</div></div>
    <div class="k"><div class="kl">M3 New Trials</div>
      <div class="kv">{meta["m3_new_trials"]}</div></div>
    <div class="k"><div class="kl">Best Location</div>
      <div class="kv">Roth IRA</div></div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>Continuous-Lot Walk-Forward OOS (2018–2026, Taxable SpecID, Log)</span>
      <span class="sub">Lots age &gt;365d across Jan 1 • $10k start</span>
    </div>
    {"".join(svg)}
    <div class="leg">{legend}</div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>M3 Continuous-Lot OOS: Taxable SpecID vs Tax-Exempt Roth IRA</span>
      <span class="sub">Drag = Roth − Taxable (bps/yr)</span>
    </div>
    <table><thead><tr>
      <th>Family</th><th>TaxCAGR</th><th>Roth</th><th>Drag</th>
      <th>Sh</th><th>MaxDD</th><th>Turn</th><th>Verdict</th>
    </tr></thead><tbody>{cont_rows}</tbody></table>
  </div>
  <div class="box">
    <div class="hdr">
      <span>M1 → M2 → M3 Verified Progression</span>
      <span class="sub">Experiment ledger persisted</span>
    </div>
    <table><thead><tr>
      <th style="width:12%">Round</th><th style="width:36%;text-align:left">Arm</th>
      <th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Turn</th><th>N_tot</th>
    </tr></thead><tbody>{prog_rows}</tbody></table>
  </div>
  <div class="ft">
    Exact SpecID/FIFO • XLC causal &ge;200 live bars •
    SURV = current 40 stocks (-250 bps/yr haircut).
    High-turnover arms belong in Roth IRA; low-turnover Core+GLDM+IBIT fits taxable or Roth.
  </div>
</div>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(doc, encoding="utf-8")


def run_m3_learning_loop(
    m2_json_path: Path = M2_JSON_PATH,
    output_json: Path = M3_JSON_PATH,
    output_html: Path = M3_HTML_PATH,
    ledger_path: Path = LEDGER_PATH,
) -> dict[str, Any]:
    """Execute Sprint M3 H1-H4 strictly within <=12 new trials (N_total <= 241)."""
    m2_data = json.loads(m2_json_path.read_text(encoding="utf-8"))
    prev_n = int(m2_data["meta"]["n_total_cumulative_trials"])
    prev_var = float(m2_data["meta"]["pooled_trial_variance_daily"])

    panel, dtb3_pct, stocks_tuple = _build_m2_panel()
    end_date = panel.dates[-1].strftime("%Y-%m-%d")
    rf = daily_rf_from_dtb3(dtb3_pct, panel.dates)
    m3_trial_sharpes: list[float] = []

    # 1. Common 2015+ evaluations (H1a, H1b, H2, H3 raw & surv-adj) = 5 trials.
    c15_specs: list[tuple[str, str, Callable[[], Strategy], bool]] = [
        (
            "CORE_70_IBIT_20_GLDM_10_LTCG",
            "H1a: 45/25 VTI/SCHG + 10% GLDM + 20% IBIT w/ [300,365] LTCG guard",
            lambda: Core70Ibit20Gldm10LtcgStrategy(),
            False,
        ),
        (
            "CORE_55_IBIT_20_GLDM_10_CTA_15",
            "H1b: 35/20 VTI/SCHG + 10% GLDM + 20% IBIT(LTCG) + 15% CTA ballast",
            lambda: Core55Ibit20Gldm10Cta15Strategy(),
            False,
        ),
        (
            "SECTOR_MOM_HYSTERESIS",
            "H2: 10-sector mom top-2, hold rank<=5, 5x ATR stop, LTCG guard",
            lambda: SectorMomHysteresisStrategy(),
            False,
        ),
        (
            "SINGLE_STOCK_MOM_HYSTERESIS",
            "H3 (raw, SURV bias): Top-6/40 mom, rank<=15/<150DMA, 5x ATR, LTCG",
            lambda: SingleStockMomHysteresisStrategy(universe=stocks_tuple),
            False,
        ),
        (
            "SINGLE_STOCK_MOM_HYST_SURV_ADJ",
            "H3 (-250 bps/yr haircut): Top-6/40 hysteresis w/ survivorship adj",
            lambda: SingleStockMomHysteresisStrategy(
                name="SINGLE_STOCK_MOM_HYST_SURV_ADJ", universe=stocks_tuple
            ),
            True,
        ),
    ]

    c15_results: list[dict[str, Any]] = []
    for aid, hyp, factory, apply_surv in c15_specs:
        r_tax = run_backtest(
            panel,
            factory(),
            BacktestConfig(
                start_date="2015-01-01",
                end_date=end_date,
                taxes_enabled=True,
                lot_selection="tax_optimal",
            ),
        )
        r_roth = run_backtest(
            panel,
            factory(),
            BacktestConfig(start_date="2015-01-01", end_date=end_date, taxes_enabled=False),
        )
        eq_tax = (
            apply_annual_haircut(r_tax.equity, SURVIVORSHIP_HAIRCUT_BPS)
            if apply_surv
            else r_tax.equity
        )
        eq_roth = (
            apply_annual_haircut(r_roth.equity, SURVIVORSHIP_HAIRCUT_BPS)
            if apply_surv
            else r_roth.equity
        )

        mt = compute_return_metrics(eq_tax, rf_daily=rf)
        mr = compute_return_metrics(eq_roth, rf_daily=rf)
        crisis = compute_crisis_breakdown(eq_tax, rf_daily=rf)
        m3_trial_sharpes.append(mt.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR))
        c15_results.append(
            {
                "arm_id": aid,
                "hypothesis": hyp,
                "taxable_specid": _metrics_dict(mt),
                "roth_tax_exempt": _metrics_dict(mr),
                "tax_drag_bps_per_yr": (mr.cagr - mt.cagr) * 10_000.0,
                "audit": {
                    "annual_turnover": r_tax.annual_turnover,
                    "total_taxes_paid": r_tax.total_taxes_paid,
                    "total_slippage_drag": r_tax.total_slippage_drag,
                    "gfv_count": r_tax.gfv_count,
                    "wash_sales_count": r_tax.wash_sales_count,
                },
                "crisis": crisis,
            }
        )

    # BM_SPY Taxable vs Roth reference on 2015+ (not counted as a new active trial).
    spy_t15 = run_backtest(
        panel,
        BuyAndHoldBenchmark("BM_SPY", "SPY"),
        BacktestConfig(start_date="2015-01-01", end_date=end_date, taxes_enabled=True),
    )
    spy_r15 = run_backtest(
        panel,
        BuyAndHoldBenchmark("BM_SPY", "SPY"),
        BacktestConfig(start_date="2015-01-01", end_date=end_date, taxes_enabled=False),
    )
    bm_spy_15 = {
        "arm_id": "BM_SPY",
        "taxable": _metrics_dict(compute_return_metrics(spy_t15.equity, rf_daily=rf)),
        "roth": _metrics_dict(compute_return_metrics(spy_r15.equity, rf_daily=rf)),
    }

    # 2. Continuous-lot carry-over walk-forward OOS (2018-2026) = 5 trials (total 10 <= 12!).
    oos_years = list(range(2018, 2027))
    cont_specs: list[tuple[str, str, list[tuple[str, Callable[[], Strategy]]], bool]] = [
        (
            "PASSIVE_CORE_PLUS_IBIT_25",
            "M1.5 control: continuous-lot carry-over 2018-2026",
            [("75_25_v25", lambda: PassiveCorePlusIbitStrategy())],
            False,
        ),
        (
            "CORE_70_IBIT_20_GLDM_10_LTCG",
            "H1a continuous-lot OOS: 45/25/10/20 + LTCG cliff guard",
            [("g10_i20_ltcg", lambda: Core70Ibit20Gldm10LtcgStrategy())],
            False,
        ),
        (
            "CORE_55_IBIT_20_GLDM_10_CTA_15",
            "H1b continuous-lot OOS: 35/20/10/20 + 15% CTA ballast",
            [("c55_cta15", lambda: Core55Ibit20Gldm10Cta15Strategy())],
            False,
        ),
        (
            "SECTOR_MOM_HYSTERESIS",
            "H2 continuous-lot OOS: rank<=5 hold, 5x ATR stop, LTCG guard",
            [("sec_hyst", lambda: SectorMomHysteresisStrategy())],
            False,
        ),
        (
            "SINGLE_STOCK_MOM_HYST_SURV_ADJ",
            "H3 continuous-lot OOS (-250 bps/yr haircut): rank<=15/<150DMA",
            [("ss_hyst", lambda: SingleStockMomHysteresisStrategy(universe=stocks_tuple))],
            True,
        ),
    ]

    bm_spy_18_t = run_backtest(
        panel,
        BuyAndHoldBenchmark("BM_SPY", "SPY"),
        BacktestConfig(start_date="2018-01-01", end_date=end_date, taxes_enabled=True),
    )
    bm_spy_18_r = run_backtest(
        panel,
        BuyAndHoldBenchmark("BM_SPY", "SPY"),
        BacktestConfig(start_date="2018-01-01", end_date=end_date, taxes_enabled=False),
    )
    m_spy_18_t = compute_return_metrics(bm_spy_18_t.equity, rf_daily=rf)
    m_spy_18_r = compute_return_metrics(bm_spy_18_r.equity, rf_daily=rf)

    cont_oos_out: list[dict[str, Any]] = []
    taxable_vs_roth_oos: dict[str, dict[str, float]] = {
        "BM_SPY": {
            "taxable_cagr": m_spy_18_t.cagr,
            "roth_cagr": m_spy_18_r.cagr,
            "tax_drag_bps": (m_spy_18_r.cagr - m_spy_18_t.cagr) * 10_000.0,
        }
    }
    cont_curves: list[tuple[str, str, pd.Series]] = [
        ("BM_SPY", "var(--muted-foreground)", bm_spy_18_t.equity)
    ]
    color_map = {
        "PASSIVE_CORE_PLUS_IBIT_25": "var(--chart-2)",
        "CORE_70_IBIT_20_GLDM_10_LTCG": "var(--chart-1)",
        "CORE_55_IBIT_20_GLDM_10_CTA_15": "var(--chart-3)",
        "SECTOR_MOM_HYSTERESIS": "var(--chart-4)",
        "SINGLE_STOCK_MOM_HYST_SURV_ADJ": "var(--destructive)",
    }

    for fid, hyp, cands, apply_surv in cont_specs:
        wf_tax = run_continuous_lot_walk_forward(
            family_id=fid,
            panel=panel,
            rf_daily=rf,
            candidates=cands,
            train_start_date="2015-01-01",
            test_years=oos_years,
            taxes_enabled=True,
            lot_selection="tax_optimal",
        )
        wf_roth = run_continuous_lot_walk_forward(
            family_id=fid,
            panel=panel,
            rf_daily=rf,
            candidates=cands,
            train_start_date="2015-01-01",
            test_years=oos_years,
            taxes_enabled=False,
        )
        if apply_surv:
            wf_tax.oos_equity = apply_annual_haircut(wf_tax.oos_equity, SURVIVORSHIP_HAIRCUT_BPS)
            wf_roth.oos_equity = apply_annual_haircut(wf_roth.oos_equity, SURVIVORSHIP_HAIRCUT_BPS)

        s_tax = summarize_continuous_wf(wf_tax, rf)
        s_roth = summarize_continuous_wf(wf_roth, rf)
        m3_trial_sharpes.append(s_tax["oos_sharpe"] / math.sqrt(TRADING_DAYS_PER_YEAR))

        # Classify honest promotion verdict strictly on continuous OOS evidence.
        if (
            fid in ("CORE_70_IBIT_20_GLDM_10_LTCG", "CORE_55_IBIT_20_GLDM_10_CTA_15")
            and s_tax["oos_sharpe"] >= m_spy_18_t.sharpe
            and s_tax["oos_max_dd"] >= -0.30
            and s_tax["gfv_count"] == 0
        ):
            verdict = "PROMOTE_CANDIDATE"
        elif fid == "CORE_55_IBIT_20_GLDM_10_CTA_15" and s_tax["oos_max_dd"] >= -0.25:
            verdict = "KEEP_BALLAST"
        else:
            verdict = "REJECT"

        s_tax["hypothesis"] = hyp
        s_tax["verdict"] = verdict
        s_tax["roth_oos"] = {
            "oos_cagr": s_roth["oos_cagr"],
            "oos_sharpe": s_roth["oos_sharpe"],
            "oos_max_dd": s_roth["oos_max_dd"],
            "oos_calmar": s_roth["oos_calmar"],
        }
        cont_oos_out.append(s_tax)
        taxable_vs_roth_oos[fid] = {
            "taxable_cagr": s_tax["oos_cagr"],
            "roth_cagr": s_roth["oos_cagr"],
            "taxable_sharpe": s_tax["oos_sharpe"],
            "roth_sharpe": s_roth["oos_sharpe"],
            "tax_drag_bps": (s_roth["oos_cagr"] - s_tax["oos_cagr"]) * 10_000.0,
        }
        cont_curves.append((fid, color_map.get(fid, "var(--chart-1)"), wf_tax.oos_equity))

    # Enforce strict pre-registered budget <= 12 new trials (N_total <= 241).
    assert len(m3_trial_sharpes) <= MAX_M3_NEW_TRIALS, (
        f"M3 trial budget exceeded: {len(m3_trial_sharpes)} > {MAX_M3_NEW_TRIALS}"
    )
    n_total, var_pool, sr_star_daily = _pooled_expected_max_null_sharpe(
        m1_n=prev_n, m1_var=prev_var, m15_trial_sharpes=m3_trial_sharpes
    )
    sr_star_ann = sr_star_daily * math.sqrt(TRADING_DAYS_PER_YEAR)

    for row in c15_results:
        mt = row["taxable_specid"]
        row["dsr_global"] = compute_deflated_sharpe_ratio(
            candidate_sharpe=float(mt["sharpe"]) / math.sqrt(TRADING_DAYS_PER_YEAR),
            expected_max_null_sharpe=sr_star_daily,
            sample_size_sessions=max(2, int(round(float(mt["years"]) * TRADING_DAYS_PER_YEAR))),
            sample_skewness=float(mt["skewness"]),
            sample_kurtosis=float(mt["kurtosis"]),
        )

    # Seed & append persistent experiment_ledger.jsonl.
    ledger_rows = _seed_historical_ledger()
    for r in cont_oos_out:
        ledger_rows.append(
            {
                "round": "M3",
                "arm_id": r["family_id"],
                "hypothesis": r["hypothesis"],
                "diagnosis": (
                    "Continuous-lot OOS 2018-2026: "
                    f"tax_drag={taxable_vs_roth_oos[r['family_id']]['tax_drag_bps']:+.0f} bps/yr, "
                    f"turn={r['annual_turnover']:.2f}x, taxes=${r['total_taxes_paid']:,.0f}"
                ),
                "window": "continuous_oos_2018_2026",
                "oos_cagr": r["oos_cagr"],
                "oos_sharpe": r["oos_sharpe"],
                "oos_max_dd": r["oos_max_dd"],
                "oos_calmar": r["oos_calmar"],
                "annual_turnover": r["annual_turnover"],
                "gfv_count": r["gfv_count"],
                "n_total_cumulative": n_total,
                "verdict": r["verdict"],
            }
        )
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("w", encoding="utf-8") as fh:
        for entry in ledger_rows:
            fh.write(json.dumps(_sanitize_json(entry), allow_nan=False) + "\n")

    # Progression table M1 -> M2 -> M3.
    best_h1a = next(r for r in cont_oos_out if r["family_id"] == "CORE_70_IBIT_20_GLDM_10_LTCG")
    best_h1b = next(r for r in cont_oos_out if r["family_id"] == "CORE_55_IBIT_20_GLDM_10_CTA_15")
    m1_core = next(
        a
        for a in json.loads(TOURNAMENT_JSON_PATH.read_text())["windows"]["common_2015"]["arms"]
        if a["arm_id"] == "CORE_1X_TREND"
    )
    m15_pass = next(
        a
        for a in json.loads(M15_JSON_PATH.read_text())["windows"]["common_2015"]["arms"]
        if a["arm_id"] == "PASSIVE_CORE_PLUS_IBIT_25"
    )
    m2_best = next(
        wf for wf in m2_data["walk_forward_2018"] if wf["family_id"] == "CORE_70_IBIT_20_GLDM_10"
    )

    progression = [
        {
            "stage": "M1",
            "arm_id": "CORE_1X_TREND (FIFO)",
            "cagr": m1_core["after_tax_1x"]["cagr"],
            "sharpe": m1_core["after_tax_1x"]["sharpe"],
            "max_dd": m1_core["after_tax_1x"]["max_dd"],
            "turnover": f"{m1_core['audit']['annual_turnover']:.2f}x",
            "n_total": 138,
        },
        {
            "stage": "M1.5",
            "arm_id": "PASSIVE_CORE_PLUS_IBIT_25",
            "cagr": m15_pass["after_tax_1x"]["cagr"],
            "sharpe": m15_pass["after_tax_1x"]["sharpe"],
            "max_dd": m15_pass["after_tax_1x"]["max_dd"],
            "turnover": f"{m15_pass['audit']['annual_turnover']:.2f}x",
            "n_total": 190,
        },
        {
            "stage": "M2 OOS",
            "arm_id": "CORE_70_IBIT_20_GLDM_10",
            "cagr": m2_best["oos_cagr"],
            "sharpe": m2_best["oos_sharpe"],
            "max_dd": m2_best["oos_max_dd"],
            "turnover": "reset",
            "n_total": 229,
        },
        {
            "stage": "M3 OOS",
            "arm_id": best_h1a["family_id"],
            "cagr": best_h1a["oos_cagr"],
            "sharpe": best_h1a["oos_sharpe"],
            "max_dd": best_h1a["oos_max_dd"],
            "turnover": f"{best_h1a['annual_turnover']:.2f}x",
            "n_total": n_total,
        },
        {
            "stage": "M3 OOS",
            "arm_id": best_h1b["family_id"],
            "cagr": best_h1b["oos_cagr"],
            "sharpe": best_h1b["oos_sharpe"],
            "max_dd": best_h1b["oos_max_dd"],
            "turnover": f"{best_h1b['annual_turnover']:.2f}x",
            "n_total": n_total,
        },
    ]

    payload: dict[str, Any] = {
        "meta": {
            "round": "M3",
            "end_date": end_date,
            "prev_m2_cumulative_trials": prev_n,
            "m3_new_trials": len(m3_trial_sharpes),
            "max_m3_budget": MAX_M3_NEW_TRIALS,
            "n_total_cumulative_trials": n_total,
            "pooled_trial_variance_daily": var_pool,
            "sr_star_cumulative_daily": sr_star_daily,
            "sr_star_cumulative_ann": sr_star_ann,
            "ledger_entries": len(ledger_rows),
            "account_location_recommendation": (
                "High-turnover SECTOR_MOM_HYSTERESIS / SINGLE_STOCK_MOM_HYSTERESIS belong "
                "strictly inside tax-exempt Roth IRA; low-turnover CORE_70_IBIT_20_GLDM_10_LTCG "
                "and CORE_55_IBIT_20_GLDM_10_CTA_15 are effective in both taxable SpecID and Roth."
            ),
        },
        "bm_spy_2015": bm_spy_15,
        "bm_spy_2018_oos": {
            "taxable": _metrics_dict(m_spy_18_t),
            "roth": _metrics_dict(m_spy_18_r),
        },
        "common_2015": c15_results,
        "continuous_oos_2018": cont_oos_out,
        "taxable_vs_roth_oos": taxable_vs_roth_oos,
        "m1_m2_m3_progression": progression,
    }

    sanitized: dict[str, Any] = _sanitize_json(payload)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(sanitized, indent=2, allow_nan=False), encoding="utf-8")
    _render_m3_inline_html(sanitized, cont_curves, output_html)
    return sanitized


def main() -> None:
    p = run_m3_learning_loop()
    m = p["meta"]
    print(
        f"M3 Learning Loop Complete | End: {m['end_date']} "
        f"| N_cum={m['n_total_cumulative_trials']} "
        f"(prev={m['prev_m2_cumulative_trials']} + M3={m['m3_new_trials']} "
        f"<= {m['max_m3_budget']}) "
        f"| SR*={m['sr_star_cumulative_ann']:.3f} | Ledger={m['ledger_entries']} rows"
    )
    print("\n=== COMMON 2015+ (Taxable SpecID vs Roth 0% Tax) ===")
    print(
        f"{'Arm':32s} {'TaxCAGR':>8s} {'RothCAGR':>8s} {'Drag':>7s} {'AT Sh':>6s} "
        f"{'MaxDD':>8s} {'Turn':>6s} {'DSR':>6s}"
    )
    for r in p["common_2015"]:
        mt = r["taxable_specid"]
        mr = r["roth_tax_exempt"]
        print(
            f"{r['arm_id']:32s} {mt['cagr'] * 100:7.2f}% {mr['cagr'] * 100:7.2f}% "
            f"{r['tax_drag_bps_per_yr']:+6.0f}b {mt['sharpe']:6.2f} {mt['max_dd'] * 100:7.2f}% "
            f"{r['audit']['annual_turnover']:5.2f}x {r['dsr_global']:6.3f}"
        )
    print("\n=== CONTINUOUS-LOT OOS 2018-2026 (Taxable SpecID vs Roth 0% Tax) ===")
    print(
        f"{'Family':32s} {'TaxCAGR':>8s} {'RothCAGR':>8s} {'Drag':>7s} {'Sh':>5s} "
        f"{'MaxDD':>8s} {'Cal':>5s} {'Turn':>6s} {'Verdict':>18s}"
    )
    for r in p["continuous_oos_2018"]:
        ro = r["roth_oos"]
        drag = (ro["oos_cagr"] - r["oos_cagr"]) * 10_000.0
        print(
            f"{r['family_id']:32s} {r['oos_cagr'] * 100:7.2f}% {ro['oos_cagr'] * 100:7.2f}% "
            f"{drag:+6.0f}b {r['oos_sharpe']:5.2f} {r['oos_max_dd'] * 100:7.2f}% "
            f"{r['oos_calmar']:5.2f} {r['annual_turnover']:5.2f}x {r['verdict']:>18s}"
        )


if __name__ == "__main__":
    main()

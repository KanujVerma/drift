"""Self-contained zero-external-CDN HTML report with crisp inline SVG charts."""

from __future__ import annotations

import html
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from drift_v2.backtest.tournament import EvaluatedArm

PALETTE: dict[str, str] = {
    "BM_SPY": "#64748b",
    "BM_60_40": "#94a3b8",
    "BM_50_50_SPY_QQQ": "#cbd5e1",
    "CORE_1X_TREND": "#2563eb",
    "CORE_2X_VOL_TREND": "#059669",
    "CORE_2X_MODERN_SOFR": "#10b981",
    "SHORT_TERM_MEANREV": "#dc2626",
    "COMBINED_DISJOINT_BLEND": "#7c3aed",
    "CRYPTO_TREND_IBIT": "#f59e0b",
    "CRYPTO_TREND_IBIT_ETHA": "#f59e0b",
    "CRYPTO_TREND_SPOT_RH_BTC": "#ef4444",
    "CRYPTO_TREND_SPOT_RH_BTC_24_7": "#991b1b",
    "CRYPTO_TREND_SPOT_RH_BTC_ETH": "#ef4444",
    "CRYPTO_TREND_SPOT_RH_BTC_ETH_24_7": "#991b1b",
}


def _downsample_series(series: pd.Series, max_pts: int = 320) -> pd.Series:
    if len(series) <= max_pts:
        return series
    idx = np.linspace(0, len(series) - 1, max_pts).astype(int)
    idx = np.unique(idx)
    return series.iloc[idx]


def _svg_line_chart(
    curves: list[tuple[str, str, pd.Series]],
    *,
    title: str,
    y_label: str,
    log_scale: bool = False,
    is_pct: bool = False,
    width: int = 960,
    height: int = 340,
) -> str:
    if not curves:
        return f"<div class='empty-chart'>{html.escape(title)}: no data</div>"

    pad_l, pad_r, pad_t, pad_b = 72, 24, 34, 42
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    all_t0 = min(s.index[0] for _, _, s in curves if len(s))
    all_t1 = max(s.index[-1] for _, _, s in curves if len(s))
    span_days = max(1.0, float((all_t1 - all_t0).days))

    ys_all: list[float] = []
    for _, _, s in curves:
        arr = s.to_numpy(dtype="float64")
        arr = arr[np.isfinite(arr)]
        if log_scale:
            arr = arr[arr > 0.0]
            ys_all.extend(np.log10(arr).tolist())
        else:
            ys_all.extend(arr.tolist())
    if not ys_all:
        return f"<div class='empty-chart'>{html.escape(title)}: no valid values</div>"

    y_min = min(ys_all)
    y_max = max(ys_all)
    if abs(y_max - y_min) < 1e-9:
        y_min -= 1.0
        y_max += 1.0
    pad_y = 0.06 * (y_max - y_min)
    y_lo, y_hi = y_min - pad_y, y_max + pad_y

    def _x(ts: pd.Timestamp) -> float:
        return pad_l + (float((ts - all_t0).days) / span_days) * plot_w

    def _y(val: float) -> float:
        v = math.log10(max(val, 1e-6)) if log_scale else val
        return pad_t + plot_h - ((v - y_lo) / (y_hi - y_lo)) * plot_h

    parts: list[str] = [
        f"<svg viewBox='0 0 {width} {height}' class='chart-svg' role='img' "
        f"aria-label='{html.escape(title)}'>",
        f"<text x='{pad_l}' y='20' class='chart-title'>{html.escape(title)}</text>",
        f"<rect x='{pad_l}' y='{pad_t}' width='{plot_w}' height='{plot_h}' "
        "fill='#0f172a' stroke='#334155' stroke-width='1'/>",
    ]

    # Horizontal gridlines + Y labels.
    n_ticks = 5
    for i in range(n_ticks + 1):
        frac = i / n_ticks
        yv = y_lo + frac * (y_hi - y_lo)
        py = pad_t + plot_h - frac * plot_h
        parts.append(
            f"<line x1='{pad_l}' y1='{py:.1f}' x2='{pad_l + plot_w}' y2='{py:.1f}' "
            "stroke='#1e293b' stroke-width='1'/>"
        )
        if log_scale:
            disp_v = 10.0**yv
            lbl = f"${disp_v:,.0f}" if disp_v < 100_000 else f"${disp_v / 1000:,.0f}k"
        elif is_pct:
            lbl = f"{yv * 100:.0f}%"
        else:
            lbl = f"{yv:,.1f}"
        parts.append(
            f"<text x='{pad_l - 8}' y='{py + 4:.1f}' text-anchor='end' "
            f"class='axis-lbl'>{html.escape(lbl)}</text>"
        )

    # X year ticks.
    start_yr = all_t0.year
    end_yr = all_t1.year
    step = max(1, (end_yr - start_yr) // 8)
    for yr in range(start_yr, end_yr + 1, step):
        ts = pd.Timestamp(f"{yr}-01-01")
        if ts < all_t0 or ts > all_t1:
            continue
        px = _x(ts)
        parts.append(
            f"<line x1='{px:.1f}' y1='{pad_t}' x2='{px:.1f}' y2='{pad_t + plot_h}' "
            "stroke='#1e293b' stroke-width='1'/>"
        )
        parts.append(
            f"<text x='{px:.1f}' y='{pad_t + plot_h + 18}' text-anchor='middle' "
            f"class='axis-lbl'>{yr}</text>"
        )

    ymid = pad_t + plot_h / 2
    parts.append(
        f"<text x='16' y='{ymid:.1f}' text-anchor='middle' class='axis-lbl' "
        f"transform='rotate(-90 16 {ymid:.1f})'>{html.escape(y_label)}</text>"
    )

    # Polylines.
    for aid, color, series in curves:
        ds = _downsample_series(series.dropna())
        if len(ds) < 2:
            continue
        pts = [
            f"{_x(pd.Timestamp(str(dt))):.1f},{_y(float(v)):.1f}"
            for dt, v in ds.items()
            if math.isfinite(float(v)) and (not log_scale or float(v) > 0.0)
        ]
        if len(pts) < 2:
            continue
        dash = " stroke-dasharray='5,3'" if aid.startswith("BM_") or "SPOT_RH" in aid else ""
        stroke_w = (
            "2.2"
            if aid
            in (
                "COMBINED_DISJOINT_BLEND",
                "CORE_2X_VOL_TREND",
                "CORE_1X_TREND",
                "CRYPTO_TREND_IBIT",
                "CRYPTO_TREND_IBIT_ETHA",
            )
            else "1.5"
        )
        parts.append(
            f"<polyline fill='none' stroke='{color}' stroke-width='{stroke_w}'{dash} "
            f"points='{' '.join(pts)}'/>"
        )

    parts.append("</svg>")

    legend_items = "".join(
        f"<span class='legend-item'><span class='swatch' style='background:{color}'></span>"
        f"{html.escape(aid)}</span>"
        for aid, color, _ in curves
    )
    return f"<div class='chart-card'>{''.join(parts)}<div class='legend'>{legend_items}</div></div>"


def _compute_drawdown_series(eq: pd.Series) -> pd.Series:
    vals = eq.to_numpy(dtype="float64")
    rmax = np.maximum.accumulate(vals)
    dd = np.where(rmax > 0.0, vals / rmax - 1.0, 0.0)
    return pd.Series(dd, index=eq.index, dtype="float64")


def _fmt_pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:.2f}%"


def _fmt_num(v: float | None, digits: int = 2) -> str:
    return "-" if v is None else f"{v:.{digits}f}"


def _badge(passed: bool | None, text: str | None = None) -> str:
    if passed is None:
        return "<span class='badge badge-bm'>BM</span>"
    cls = "badge-pass" if passed else "badge-fail"
    lbl = text if text is not None else ("PASS" if passed else "FAIL")
    return f"<span class='badge {cls}'>{html.escape(lbl)}</span>"


def _scorecard_table(window_data: dict[str, Any]) -> str:
    rows: list[str] = []
    for a in window_data["arms"]:
        m1 = a["after_tax_1x"]
        mp = a["pre_tax_1x"]
        m2 = a["after_tax_2x"]
        aud = a["audit"]
        is_bm = a["role"] == "benchmark"
        verdict = _badge(None) if is_bm else _badge(bool(a["all_gates_pass"]))
        gate_pills = ""
        if not is_bm:
            pills = []
            short_map = {
                "after_tax_sharpe": "Sh",
                "calmar_beats_benchmarks": "Cal",
                "max_dd": "DD",
                "stress_2x_slippage": "2x",
                "dsr_global": "DSR",
                "pbo_cscv": "PBO",
                "perturb_robustness": "Pert",
                "gfv_zero": "GFV",
            }
            for gk, gv in a["gates"].items():
                pcls = "p-ok" if gv["pass"] else "p-no"
                tip = html.escape(gv["threshold"])
                pills.append(
                    f"<span class='pill {pcls}' title='{tip}'>{short_map.get(gk, gk)}</span>"
                )
            gate_pills = " ".join(pills)

        pbof_str = _fmt_num(a["pbo_family"], 2) if a["pbo_family"] is not None else "-"
        rows.append(
            "<tr>"
            f"<td><strong>{html.escape(a['arm_id'])}</strong>"
            f"<div class='sub'>{html.escape(a['label'])}</div></td>"
            f"<td class='num'>{_fmt_pct(m1['cagr'])}</td>"
            f"<td class='num'>{_fmt_pct(mp['cagr'])}</td>"
            f"<td class='num'>{_fmt_pct(m1['ann_vol'])}</td>"
            f"<td class='num'>{_fmt_num(m1['sharpe'])}</td>"
            f"<td class='num'>{_fmt_num(m2['sharpe'])}</td>"
            f"<td class='num'>{_fmt_num(m1['sortino'])}</td>"
            f"<td class='num'>{_fmt_num(m1['calmar'])}</td>"
            f"<td class='num'>{_fmt_pct(m1['max_dd'])}</td>"
            f"<td class='num'>{_fmt_pct(aud['annual_turnover'])}</td>"
            f"<td class='num'>${aud['total_taxes_paid']:,.0f}</td>"
            f"<td class='num'>${aud['total_slippage_drag']:,.0f}</td>"
            f"<td class='num'>{_fmt_num(a['dsr_global'], 3)}</td>"
            f"<td class='num'>{pbof_str}</td>"
            f"<td class='num'>{_fmt_pct(a['perturb_mean_retention'])}</td>"
            f"<td class='num'>{aud['gfv_count']}</td>"
            f"<td>{verdict}<div class='pills'>{gate_pills}</div></td>"
            "</tr>"
        )
    return (
        "<div class='table-wrap'><table><thead><tr>"
        "<th>Arm</th><th>AT CAGR</th><th>PT CAGR</th><th>Vol</th>"
        "<th>AT Sh</th><th>2x Sh</th><th>Sortino</th><th>Calmar</th><th>MaxDD</th>"
        "<th>Turn/yr</th><th>Taxes ($)</th><th>Slip ($)</th>"
        "<th>DSR (N)</th><th>PBO fam</th><th>Pert Ret</th><th>GFV</th><th>Gate</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def _crisis_table(full_window: dict[str, Any]) -> str:
    periods = ["2008_GFC", "2020_COVID", "2022_Bear", "2023_2026_Bull"]
    header = "".join(f"<th>{p} Ret / MaxDD</th>" for p in periods)
    rows: list[str] = []
    for a in full_window["arms"]:
        cells = []
        for p in periods:
            cd = a["crisis"].get(p)
            if not cd:
                cells.append("<td class='num'>-</td>")
            else:
                cells.append(
                    f"<td class='num'>{_fmt_pct(cd['total_return'])} "
                    f"/ {_fmt_pct(cd['max_dd'])}</td>"
                )
        rows.append(
            f"<tr><td><strong>{html.escape(a['arm_id'])}</strong></td>{''.join(cells)}</tr>"
        )
    return (
        "<div class='table-wrap'><table><thead><tr><th>Arm (Full 2007+)</th>"
        + header
        + "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></div>"
    )


def _splice_table(splices: list[dict[str, Any]]) -> str:
    rows = "".join(
        "<tr>"
        f"<td><strong>{html.escape(s['target_symbol'])}</strong></td>"
        f"<td>{html.escape(s['proxy_symbol'])}</td>"
        f"<td>{html.escape(s['proxy_start'])} .. {html.escape(s['proxy_end'])}</td>"
        f"<td>{html.escape(s['real_start'])}</td>"
        f"<td class='num'>{s['scale_factor']:.6f}</td>"
        f"<td class='num'>{s['annual_er_deducted'] * 100:.2f}%</td>"
        f"<td>{html.escape(s['anchor_method'])}</td>"
        f"<td class='sub'>{html.escape(s.get('notes', ''))}</td>"
        "</tr>"
        for s in splices
    )
    return (
        "<div class='table-wrap'><table><thead><tr>"
        "<th>Target</th><th>Proxy</th><th>Proxy Window</th><th>Real Start</th>"
        "<th>Scale</th><th>ER Drag</th><th>Anchor</th><th>Notes</th>"
        "</tr></thead><tbody>" + rows + "</tbody></table></div>"
    )


def render_html_report(
    payload: dict[str, Any],
    evaluated_by_window: dict[str, list[EvaluatedArm]],
    output_path: Path,
) -> None:
    """Render self-contained HTML report with zero external CDN dependencies."""
    meta = payload["meta"]
    full_arms = evaluated_by_window["full_2007"]
    w15_arms = evaluated_by_window["common_2015"]
    w18_arms = evaluated_by_window["common_2018"]

    eq_curves_full = [
        (ea.arm_id, PALETTE.get(ea.arm_id, "#38bdf8"), ea.equity_curve_1x) for ea in full_arms
    ]
    dd_curves_full = [
        (ea.arm_id, PALETTE.get(ea.arm_id, "#38bdf8"), _compute_drawdown_series(ea.equity_curve_1x))
        for ea in full_arms
    ]
    crypto_curves_15 = [
        (ea.arm_id, PALETTE.get(ea.arm_id, "#38bdf8"), ea.equity_curve_1x)
        for ea in w15_arms
        if ea.arm_id
        in (
            "BM_SPY",
            "CRYPTO_TREND_IBIT",
            "CRYPTO_TREND_SPOT_RH_BTC",
            "CRYPTO_TREND_SPOT_RH_BTC_24_7",
            "COMBINED_DISJOINT_BLEND",
        )
    ]
    crypto_curves_18 = [
        (ea.arm_id, PALETTE.get(ea.arm_id, "#38bdf8"), ea.equity_curve_1x)
        for ea in w18_arms
        if ea.arm_id
        in (
            "BM_SPY",
            "CRYPTO_TREND_IBIT_ETHA",
            "CRYPTO_TREND_SPOT_RH_BTC_ETH",
            "CRYPTO_TREND_SPOT_RH_BTC_ETH_24_7",
            "COMBINED_DISJOINT_BLEND",
        )
    ]

    niit_rows = "".join(
        f"<tr><td><strong>{html.escape(k)}</strong></td>"
        f"<td class='num'>{_fmt_pct(v['base_cagr'])}</td>"
        f"<td class='num'>{_fmt_pct(v['niit_cagr'])}</td>"
        f"<td class='num'>{_fmt_num(v['base_sharpe'])}</td>"
        f"<td class='num'>{_fmt_num(v['niit_sharpe'])}</td>"
        f"<td class='num'>${v['extra_taxes']:,.0f}</td></tr>"
        for k, v in payload["sensitivities"]["niit_3_8pct"].items()
    )
    timing_rows = "".join(
        f"<tr><td><strong>{html.escape(k)}</strong></td>"
        f"<td class='num'>{_fmt_pct(v['next_open_cagr'])}</td>"
        f"<td class='num'>{_fmt_pct(v['same_close_cagr'])}</td>"
        f"<td class='num'>{_fmt_num(v['next_open_sharpe'])}</td>"
        f"<td class='num'>{_fmt_num(v['same_close_sharpe'])}</td>"
        f"<td class='num'>{_fmt_num(v['illusion_delta_sharpe'], 3)}</td></tr>"
        for k, v in payload["sensitivities"]["timing_same_close_vs_next_open"].items()
    )

    end_dt = html.escape(meta["generated_end_date"])
    splg_note = html.escape(meta.get("splg_rename_note", ""))
    pbo_07 = payload["windows"]["full_2007"]["pbo_window"]
    pbo_15 = payload["windows"]["common_2015"]["pbo_window"]
    pbo_18 = payload["windows"]["common_2018"]["pbo_window"]
    k_07 = payload["windows"]["full_2007"]["window_trial_count"]
    k_15 = payload["windows"]["common_2015"]["window_trial_count"]
    k_18 = payload["windows"]["common_2018"]["window_trial_count"]
    ch_eq = _svg_line_chart(
        eq_curves_full,
        title="After-Tax Equity Curves (Log Scale, $10,000 Start — 2007+)",
        y_label="Portfolio Value ($)",
        log_scale=True,
    )
    ch_dd = _svg_line_chart(
        dd_curves_full,
        title="After-Tax Drawdowns (2007+)",
        y_label="Drawdown (%)",
        is_pct=True,
    )
    ch_c15 = _svg_line_chart(
        crypto_curves_15,
        title="Common Window 2015+: BTC/IBIT ETF vs RH Spot Crypto ($10,000 Start, Log)",
        y_label="Portfolio Value ($)",
        log_scale=True,
    )
    ch_c18 = _svg_line_chart(
        crypto_curves_18,
        title="Common Window 2018+: BTC+ETH / IBIT+ETHA vs RH Spot Crypto ($10,000 Start, Log)",
        y_label="Portfolio Value ($)",
        log_scale=True,
    )

    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Drift v2 M1 After-Tax Backtest Tournament</title>
<style>
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background:#020617; color:#e2e8f0; margin:0; padding:24px; line-height:1.45;
  }}
  h1, h2, h3 {{ margin:0 0 10px 0; font-weight:650; }}
  h1 {{ font-size:24px; color:#f8fafc; }}
  h2 {{
    font-size:18px; color:#93c5fd; margin-top:28px;
    border-bottom:1px solid #1e293b; padding-bottom:6px;
  }}
  .meta-grid {{
    display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr));
    gap:10px; margin:16px 0 22px;
  }}
  .kpi {{ background:#0f172a; border:1px solid #1e293b; border-radius:8px; padding:12px; }}
  .kpi .lbl {{
    font-size:11px; text-transform:uppercase; color:#94a3b8; letter-spacing:0.04em;
  }}
  .kpi .val {{ font-size:20px; font-weight:700; color:#f8fafc; margin-top:4px; }}
  .chart-card {{
    background:#0f172a; border:1px solid #1e293b; border-radius:10px;
    padding:12px; margin:14px 0;
  }}
  .chart-svg {{ width:100%; height:auto; display:block; }}
  .chart-title {{ fill:#f8fafc; font-size:14px; font-weight:600; }}
  .axis-lbl {{ fill:#94a3b8; font-size:11px; }}
  .legend {{
    display:flex; flex-wrap:wrap; gap:10px 14px; margin-top:8px;
    font-size:11px; color:#cbd5e1;
  }}
  .legend-item {{ display:inline-flex; align-items:center; gap:5px; }}
  .swatch {{ display:inline-block; width:12px; height:3px; border-radius:2px; }}
  .table-wrap {{
    overflow-x:auto; background:#0f172a; border:1px solid #1e293b;
    border-radius:8px; margin:12px 0;
  }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th, td {{
    padding:8px 10px; border-bottom:1px solid #1e293b;
    text-align:left; vertical-align:top;
  }}
  th {{ color:#94a3b8; font-weight:600; background:#111c32; white-space:nowrap; }}
  td.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
  .sub {{ font-size:10px; color:#94a3b8; margin-top:2px; max-width:240px; }}
  .badge {{
    display:inline-block; padding:2px 7px; border-radius:999px;
    font-size:10px; font-weight:700;
  }}
  .badge-pass {{ background:#064e3b; color:#6ee7b7; border:1px solid #10b981; }}
  .badge-fail {{ background:#450a0a; color:#fca5a5; border:1px solid #ef4444; }}
  .badge-bm {{ background:#1e293b; color:#cbd5e1; border:1px solid #475569; }}
  .pills {{ display:flex; flex-wrap:wrap; gap:3px; margin-top:4px; }}
  .pill {{ font-size:9px; padding:1px 4px; border-radius:3px; }}
  .p-ok {{ background:#052e16; color:#86efac; }}
  .p-no {{ background:#450a0a; color:#fca5a5; }}
  .note {{ font-size:12px; color:#94a3b8; margin:6px 0 12px; }}
</style>
</head>
<body>
<h1>Drift v2 — M1 After-Tax Backtest Tournament</h1>
<p class="note">Strict zero-lookahead Day T close signal → Day T+1 open fill •
Exact FIFO lots &amp; 30-day wash-sale basis adjustments • T+1 cash settlement •
Data through <strong>{end_dt}</strong></p>

<div class="meta-grid">
  <div class="kpi"><div class="lbl">Starting Capital</div><div class="val">$10,000</div></div>
  <div class="kpi"><div class="lbl">Cumulative Trials (N_total)</div>
    <div class="val">{meta["n_total_trials"]}</div></div>
  <div class="kpi"><div class="lbl">Expected Max Null SR*</div>
    <div class="val">{meta["sr_star_global_ann"]:.3f}</div></div>
  <div class="kpi"><div class="lbl">PBO (2007+ Window)</div>
    <div class="val">{pbo_07:.3f}</div></div>
  <div class="kpi"><div class="lbl">PBO (2015+ Window)</div>
    <div class="val">{pbo_15:.3f}</div></div>
  <div class="kpi"><div class="lbl">PBO (2018+ Window)</div>
    <div class="val">{pbo_18:.3f}</div></div>
</div>

<p class="note">Tax model: 35% STCG / 15% LTCG (equity ETFs &amp; IBIT/ETHA),
35% STCG / 28% LTCG (GLD/GLDM collectibles), 35% ordinary dividends (SGOV/BIL),
15% qualified dividends (equities), +3.8% NIIT sensitivity below.
Slippage: 3 bps/side ETFs, 4 bps/side IBIT/ETHA, 95 bps/side RH spot crypto (1x &amp; 2x stress).
{splg_note}</p>

<h2>1. Full-Window Equity Curves &amp; Drawdowns (2007-06-01 to {end_dt})</h2>
{ch_eq}
{ch_dd}

<h2>2. Full-Window Scorecard (2007-06-01+)</h2>
<p class="note">Window CSCV PBO (S=16): <strong>{pbo_07:.3f}</strong> | Trials: {k_07}</p>
{_scorecard_table(payload["windows"]["full_2007"])}

<h2>3. Crisis Sub-Periods (After-Tax Return / MaxDD)</h2>
{_crisis_table(payload["windows"]["full_2007"])}

<h2>4. IBIT/ETHA (4 bps) vs Robinhood Spot Crypto (95 bps/side)</h2>
{ch_c15}
{ch_c18}

<h2>5. Common-Window Scorecard: 2015-01-01+ (BTC/IBIT &amp; Disjoint Blend)</h2>
<p class="note">Window CSCV PBO (S=16): <strong>{pbo_15:.3f}</strong> | Trials: {k_15}</p>
{_scorecard_table(payload["windows"]["common_2015"])}

<h2>6. Common-Window Scorecard: 2018-01-01+ (BTC+ETH / IBIT+ETHA &amp; Full Blend)</h2>
<p class="note">Window CSCV PBO (S=16): <strong>{pbo_18:.3f}</strong> | Trials: {k_18}</p>
{_scorecard_table(payload["windows"]["common_2018"])}

<h2>7. Sensitivities: +3.8% NIIT &amp; Same-Day Close Illusion Check</h2>
<div class="table-wrap"><table><thead><tr>
  <th>Arm (NIIT Sensitivity, 2007+)</th><th>Base CAGR</th><th>+NIIT CAGR</th>
  <th>Base Sharpe</th><th>+NIIT Sharpe</th><th>Extra Taxes ($)</th>
</tr></thead><tbody>{niit_rows}</tbody></table></div>
<div class="table-wrap"><table><thead><tr>
  <th>Arm (Timing Check, 2007+)</th><th>Next-Open CAGR</th><th>Same-Close CAGR</th>
  <th>Next-Open Sh</th><th>Same-Close Sh</th><th>Close-Fill Delta Sh</th>
</tr></thead><tbody>{timing_rows}</tbody></table></div>

<h2>8. Proxy Stitching Lineage &amp; Splice Boundaries</h2>
{_splice_table(payload["splices"])}

</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html_doc, encoding="utf-8")

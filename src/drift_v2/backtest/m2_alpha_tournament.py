"""Sprint M2 multi-family alpha tournament and expanding-window walk-forward OOS."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from drift_v2.backtest.engine import (
    BacktestConfig,
    MarketPanel,
    Strategy,
    build_market_panel,
    run_backtest,
)
from drift_v2.backtest.m15_tournament import _pooled_expected_max_null_sharpe
from drift_v2.backtest.m16_check import M16_JSON_PATH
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
    DriftingBuyAndHoldBenchmark,
    IbitTrendLtcgGuardStrategy,
    MultiAssetCtaTrendStrategy,
    PassiveCorePlusIbitStrategy,
    RebalancedBenchmark,
    SectorMomRotationStrategy,
    SingleStockMomPeadStrategy,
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
from drift_v2.backtest.walk_forward import (
    WalkForwardResult,
    apply_annual_haircut,
    run_expanding_walk_forward,
    summarize_walk_forward,
)
from drift_v2.data import (
    DEFAULT_CACHE_DIR,
    STOCK_UNIVERSE_40,
    build_stitched_dataset,
    fetch_all_data,
    fetch_stock_universe,
)

M2_JSON_PATH = REPORTS_DIR / "m2_alpha_tournament.json"
M2_HTML_PATH = REPORTS_DIR / "m2_inline_summary.html"
SURVIVORSHIP_HAIRCUT_BPS = 250.0


def _build_m2_panel() -> tuple[MarketPanel, pd.Series, tuple[str, ...]]:
    fetched = fetch_all_data(cache_dir=DEFAULT_CACHE_DIR, refresh=False)
    ds = build_stitched_dataset(fetched, write_metadata_path=None)
    stock_frames, _ = fetch_stock_universe(refresh=False)

    combined_frames = dict(ds.nyse_frames)
    for sym, df in stock_frames.items():
        combined_frames[sym] = df

    cal_dates = pd.DatetimeIndex(ds.nyse_frames["SPY"].index)
    slip_overrides = {sym: 5.0 for sym in stock_frames}  # 5 bps/side (10 bps 2x stress)
    panel = build_market_panel(
        frames=combined_frames,
        dtb3_pct=ds.dtb3_daily_rate,
        calendar_dates=cal_dates,
        slippage_overrides=slip_overrides,
        splits_already_applied=True,
    )
    return panel, ds.dtb3_daily_rate, tuple(sorted(stock_frames.keys()))


def _render_m2_inline_html(
    payload: dict[str, Any],
    oos_curves_2018: list[tuple[str, str, pd.Series]],
    output_path: Path,
) -> None:
    """Render compact <=728px, <900px T3-theme-native HTML with 2018-2026 OOS chart."""
    meta = payload["meta"]
    w15 = payload["windows"]["common_2015"]
    w07 = payload["windows"]["full_2007"]

    width, height = 700, 180
    pad_l, pad_r, pad_t, pad_b = 54, 14, 16, 24
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b
    all_t0 = min(s.index[0] for _, _, s in oos_curves_2018 if len(s))
    all_t1 = max(s.index[-1] for _, _, s in oos_curves_2018 if len(s))
    span_d = max(1.0, float((all_t1 - all_t0).days))
    ys: list[float] = []
    for _, _, s in oos_curves_2018:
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
        "role='img' aria-label='2018-2026 Expanding Walk-Forward OOS Equity (Log)'>",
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
    for aid, color_var, ser in oos_curves_2018:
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
        for aid, c, _ in oos_curves_2018
    )

    def _wf_rows() -> str:
        rows: list[str] = []
        for wf in payload["walk_forward_2018"]:
            surv_badge = (
                " <span class='sv' title='Current 40 stocks; -250bps/yr haircut'>SURV</span>"
                if "SINGLE_STOCK" in wf["family_id"]
                else ""
            )
            y22 = wf["yearly_oos_returns"].get("2022")
            y22_str = f"{y22 * 100:+.1f}%" if y22 is not None else "-"
            rows.append(
                "<tr>"
                f"<td class='nm'>{html.escape(wf['family_id'])}{surv_badge}</td>"
                f"<td class='n'>{wf['oos_cagr'] * 100:.1f}%</td>"
                f"<td class='n'>{wf['oos_sharpe']:.2f}</td>"
                f"<td class='n'>{wf['oos_max_dd'] * 100:.1f}%</td>"
                f"<td class='n'>{wf['oos_calmar']:.2f}</td>"
                f"<td class='n'>{y22_str}</td>"
                f"<td class='n'>${wf['oos_end_value']:,.0f}</td>"
                "</tr>"
            )
        return "".join(rows)

    def _arm_rows(wdata: dict[str, Any], max_rows: int = 8) -> str:
        out: list[str] = []
        for a in wdata["arms"][:max_rows]:
            m1 = a["after_tax_1x"]
            aud = a["audit"]
            surv = " <span class='sv'>SURV</span>" if "SINGLE_STOCK" in a["arm_id"] else ""
            gfc = a["crisis"].get("2008_GFC")
            b22 = a["crisis"].get("2022_Bear")
            gfc_s = f"{gfc['total_return'] * 100:+.0f}%" if gfc else "-"
            b22_s = f"{b22['total_return'] * 100:+.0f}%" if b22 else "-"
            bdg = (
                "<span class='bdg bm'>BM</span>"
                if a["role"] == "benchmark"
                else (
                    "<span class='bdg ok'>PASS</span>"
                    if a["all_gates_pass"]
                    else "<span class='bdg no'>FAIL</span>"
                )
            )
            out.append(
                "<tr>"
                f"<td class='nm'>{html.escape(a['arm_id'])}{surv}</td>"
                f"<td class='n'>{m1['cagr'] * 100:.1f}%</td>"
                f"<td class='n'>{m1['sharpe']:.2f}</td>"
                f"<td class='n'>{m1['max_dd'] * 100:.1f}%</td>"
                f"<td class='n'>{aud['annual_turnover']:.2f}x</td>"
                f"<td class='n'>{a['dsr_global']:.2f}</td>"
                f"<td class='n'>{gfc_s}</td>"
                f"<td class='n'>{b22_s}</td>"
                f"<td class='c'>{bdg}</td>"
                "</tr>"
            )
        return "".join(out)

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>M2 Multi-Family Alpha &amp; OOS Summary</title>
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
  th:first-child {{ text-align:left; width:36%; }}
  th:last-child, td.c {{ text-align:center; width:8%; }}
  td.nm {{ font-weight:600; text-align:left; }}
  td.n {{ text-align:right; font-family:var(--font-mono,monospace); }}
  .bdg {{
    display:inline-block; padding:1px 4px; border-radius:999px;
    font-size:8px; font-weight:700;
  }}
  .ok {{ color:var(--success); border:1px solid var(--success); }}
  .no {{ color:var(--destructive); border:1px solid var(--destructive); }}
  .bm {{ color:var(--muted-foreground); border:1px solid var(--border); }}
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
      <div class="kv">{meta["n_total_cumulative_trials"]}</div></div>
    <div class="k"><div class="kl">Null Max SR*</div>
      <div class="kv">{meta["sr_star_cumulative_ann"]:.3f}</div></div>
    <div class="k"><div class="kl">PBO (2015+)</div>
      <div class="kv">{w15["pbo_window"]:.3f}</div></div>
    <div class="k"><div class="kl">PBO (2007+)</div>
      <div class="kv">{w07["pbo_window"]:.3f}</div></div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>2018–2026 Expanding Walk-Forward OOS (Unseen Yearly Folds, Log)</span>
      <span class="sub">Train strictly &lt; Y • $10k start</span>
    </div>
    {"".join(svg)}
    <div class="leg">{legend}</div>
  </div>
  <div class="box">
    <div class="hdr">
      <span>Walk-Forward OOS Scorecard (2018–2026)</span>
      <span class="sub">SURV = -250 bps/yr haircut disclosed</span>
    </div>
    <table><thead><tr>
      <th>Family</th><th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Cal</th>
      <th>2022</th><th>End $</th>
    </tr></thead><tbody>{_wf_rows()}</tbody></table>
  </div>
  <div class="box">
    <div class="hdr">
      <span>Full Multi-Family Scorecard (Common 2015+, SpecID, Hard M1 Gates)</span>
      <span class="sub">2015-01-01..{meta["end_date"]}</span>
    </div>
    <table><thead><tr>
      <th>Arm</th><th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Turn</th>
      <th>DSR</th><th>GFC</th><th>2022</th><th>Gate</th>
    </tr></thead><tbody>{_arm_rows(w15, max_rows=9)}</tbody></table>
  </div>
  <div class="box">
    <div class="hdr">
      <span>Full Equity Window 2007+ (Sector Mom &amp; CTA Crisis Test)</span>
      <span class="sub">2007-06-01..{meta["end_date"]}</span>
    </div>
    <table><thead><tr>
      <th>Arm</th><th>CAGR</th><th>Sh</th><th>MaxDD</th><th>Turn</th>
      <th>DSR</th><th>GFC</th><th>2022</th><th>Gate</th>
    </tr></thead><tbody>{_arm_rows(w07, max_rows=7)}</tbody></table>
  </div>
  <div class="ft">
    Exact SpecID/FIFO • XLC causal from Jun 2018 (live &ge;200 bars) •
    SURV = current 40 stocks (exploratory survivorship bias, -250 bps/yr haircut shown).
  </div>
</div>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(doc, encoding="utf-8")


def run_m2_alpha_tournament(
    m16_json_path: Path = M16_JSON_PATH,
    output_json: Path = M2_JSON_PATH,
    output_html: Path = M2_HTML_PATH,
) -> dict[str, Any]:
    """Execute Sprint M2 multi-family tournament + expanding walk-forward OOS."""
    m16_data = json.loads(m16_json_path.read_text(encoding="utf-8"))
    prev_n = int(m16_data["meta"]["n_total_cumulative_trials"])
    prev_var = float(m16_data["meta"]["pooled_trial_variance_daily"])

    panel, dtb3_pct, stock_syms = _build_m2_panel()
    end_date = panel.dates[-1].strftime("%Y-%m-%d")
    rf = daily_rf_from_dtb3(dtb3_pct, panel.dates)
    stocks_tuple = stock_syms if stock_syms else STOCK_UNIVERSE_40

    m2_trial_sharpes: list[float] = []
    win_raws: dict[str, dict[str, dict[str, Any]]] = {}
    win_pbos: dict[str, tuple[float, dict[str, float]]] = {}

    def _run_window_arms(wid: str, sdate: str, arms: list[ArmSpec]) -> None:
        ref_idx = panel.dates[
            (panel.dates >= pd.Timestamp(sdate)) & (panel.dates <= pd.Timestamp(end_date))
        ]
        raw: dict[str, dict[str, Any]] = {}
        ex_cols: list[np.ndarray] = []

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
            res_pre = run_backtest(panel, arm.strategy, cfg_pre)
            res_2x = run_backtest(panel, arm.strategy, cfg_2x)

            eq_1x = res_1x.equity
            eq_pre = res_pre.equity
            eq_2x = res_2x.equity
            if arm.arm_id == "SINGLE_STOCK_MOM_SURVIVOR_ADJ":
                eq_1x = apply_annual_haircut(eq_1x, SURVIVORSHIP_HAIRCUT_BPS)
                eq_pre = apply_annual_haircut(eq_pre, SURVIVORSHIP_HAIRCUT_BPS)
                eq_2x = apply_annual_haircut(eq_2x, SURVIVORSHIP_HAIRCUT_BPS)

            m_1x = compute_return_metrics(eq_1x, rf_daily=rf)
            m_pre = compute_return_metrics(eq_pre, rf_daily=rf)
            m_2x = compute_return_metrics(eq_2x, rf_daily=rf)
            crisis = compute_crisis_breakdown(eq_1x, rf_daily=rf)
            sr_daily = m_1x.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR)
            m2_trial_sharpes.append(sr_daily)

            fifo_cmp: dict[str, float] | None = None
            if arm.role != "benchmark" and arm.arm_id != "SINGLE_STOCK_MOM_SURVIVOR_ADJ":
                cfg_fifo = BacktestConfig(
                    start_date=sdate,
                    end_date=end_date,
                    slippage_multiplier=1.0,
                    taxes_enabled=True,
                    tax_rates=TaxRates(),
                    lot_selection="fifo",
                )
                r_fifo = run_backtest(panel, arm.strategy, cfg_fifo)
                m_fifo = compute_return_metrics(r_fifo.equity, rf_daily=rf)
                fifo_cmp = {
                    "fifo_at_cagr": m_fifo.cagr,
                    "fifo_at_sharpe": m_fifo.sharpe,
                    "fifo_taxes_paid": r_fifo.total_taxes_paid,
                    "specid_tax_savings": r_fifo.total_taxes_paid - res_1x.total_taxes_paid,
                    "specid_sharpe_delta": m_1x.sharpe - m_fifo.sharpe,
                }
            if arm.role != "benchmark":
                ex_cols.append(_excess_return_array(eq_1x, rf, align_index=ref_idx))

            raw[arm.arm_id] = {
                "arm": arm,
                "res_1x": res_1x,
                "m_1x": m_1x,
                "m_pre": m_pre,
                "m_2x": m_2x,
                "crisis": crisis,
                "sr_daily": sr_daily,
                "fifo_cmp": fifo_cmp,
            }

        pbo_w, pbo_d = (
            compute_pbo_cscv(np.column_stack(ex_cols), n_blocks=16)
            if len(ex_cols) >= 2
            else (1.0, {})
        )
        win_raws[wid] = raw
        win_pbos[wid] = (pbo_w, pbo_d)

    arms_07 = [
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
        ArmSpec(
            "SECTOR_MOM_ROTATION",
            "SPDR Sector Mom Top-2 Monthly (3x ATR)",
            "satellite",
            SectorMomRotationStrategy("SECTOR_MOM_ROTATION", top_k=2, rebalance_freq="monthly"),
        ),
        ArmSpec(
            "SECTOR_MOM_TOP3",
            "SPDR Sector Mom Top-3 Monthly (3x ATR)",
            "satellite",
            SectorMomRotationStrategy("SECTOR_MOM_TOP3", top_k=3, rebalance_freq="monthly"),
        ),
        ArmSpec(
            "SECTOR_MOM_WEEKLY",
            "SPDR Sector Mom Top-2 Weekly (3x ATR)",
            "satellite",
            SectorMomRotationStrategy("SECTOR_MOM_WEEKLY", top_k=2, rebalance_freq="weekly"),
        ),
        ArmSpec(
            "MULTI_ASSET_CTA_TREND",
            "Multi-Asset CTA Trend (6-ETF, +/-10%)",
            "core",
            MultiAssetCtaTrendStrategy("MULTI_ASSET_CTA_TREND"),
        ),
    ]
    arms_15 = [
        ArmSpec("BM_SPY", "SPY Buy & Hold", "benchmark", BuyAndHoldBenchmark("BM_SPY", "SPY")),
        ArmSpec(
            "BM_60_40",
            "60/40 SPY/IEF",
            "benchmark",
            RebalancedBenchmark("BM_60_40", {"SPY": 0.60, "IEF": 0.40}, deadband=0.05),
        ),
        ArmSpec("BM_IBIT", "IBIT Buy & Hold", "benchmark", BuyAndHoldBenchmark("BM_IBIT", "IBIT")),
        ArmSpec(
            "SECTOR_MOM_ROTATION",
            "SPDR Sector Mom Top-2 Monthly",
            "satellite",
            SectorMomRotationStrategy("SECTOR_MOM_ROTATION", top_k=2, rebalance_freq="monthly"),
        ),
        ArmSpec(
            "SECTOR_MOM_WEEKLY",
            "SPDR Sector Mom Top-2 Weekly",
            "satellite",
            SectorMomRotationStrategy("SECTOR_MOM_WEEKLY", top_k=2, rebalance_freq="weekly"),
        ),
        ArmSpec(
            "MULTI_ASSET_CTA_TREND",
            "Multi-Asset CTA (6-ETF)",
            "core",
            MultiAssetCtaTrendStrategy("MULTI_ASSET_CTA_TREND"),
        ),
        ArmSpec(
            "MULTI_ASSET_CTA_PLUS_IBIT",
            "Multi-Asset CTA + IBIT (7-ETF)",
            "blend",
            MultiAssetCtaTrendStrategy(
                "MULTI_ASSET_CTA_PLUS_IBIT",
                risk_tickers=("VTI", "VXUS", "GLDM", "DBC", "TLT", "TIP", "IBIT"),
            ),
        ),
        ArmSpec(
            "SINGLE_STOCK_MOM_PEAD",
            "Top-6 Large-Cap Mom+PEAD (RAW, SURVIVORSHIP)",
            "satellite",
            SingleStockMomPeadStrategy("SINGLE_STOCK_MOM_PEAD", universe=stocks_tuple),
            notes="EXPLORATORY: current 40 large-cap constituents carry survivorship bias",
        ),
        ArmSpec(
            "SINGLE_STOCK_MOM_SURVIVOR_ADJ",
            "Top-6 Large-Cap Mom+PEAD (-250 bps/yr HAIRCUT)",
            "satellite",
            SingleStockMomPeadStrategy("SINGLE_STOCK_MOM_SURVIVOR_ADJ", universe=stocks_tuple),
            notes="Explicit -250 bps/yr annualized survivorship haircut applied",
        ),
    ]
    arms_18 = [
        ArmSpec("BM_SPY", "SPY Buy & Hold", "benchmark", BuyAndHoldBenchmark("BM_SPY", "SPY")),
        ArmSpec(
            "BM_60_40",
            "60/40 SPY/IEF",
            "benchmark",
            RebalancedBenchmark("BM_60_40", {"SPY": 0.60, "IEF": 0.40}, deadband=0.05),
        ),
        ArmSpec(
            "SECTOR_MOM_ROTATION",
            "SPDR Sector Mom Top-2 (XLC live Apr 2019)",
            "satellite",
            SectorMomRotationStrategy("SECTOR_MOM_ROTATION", top_k=2, rebalance_freq="monthly"),
        ),
        ArmSpec(
            "MULTI_ASSET_CTA_PLUS_IBIT",
            "Multi-Asset CTA + IBIT (7-ETF)",
            "blend",
            MultiAssetCtaTrendStrategy(
                "MULTI_ASSET_CTA_PLUS_IBIT",
                risk_tickers=("VTI", "VXUS", "GLDM", "DBC", "TLT", "TIP", "IBIT"),
            ),
        ),
        ArmSpec(
            "SINGLE_STOCK_MOM_SURVIVOR_ADJ",
            "Top-6 Large-Cap Mom+PEAD (-250 bps/yr)",
            "satellite",
            SingleStockMomPeadStrategy("SINGLE_STOCK_MOM_SURVIVOR_ADJ", universe=stocks_tuple),
        ),
    ]

    _run_window_arms("full_2007", "2007-06-01", arms_07)
    _run_window_arms("common_2015", "2015-01-01", arms_15)
    _run_window_arms("common_2018", "2018-01-01", arms_18)

    # Expanding-window walk-forward OOS (strict train < test_year!).
    wf_2012_years = list(range(2012, 2027))
    wf_2018_years = list(range(2018, 2027))

    wf_specs_2012: list[tuple[str, list[tuple[str, Callable[[], Strategy]]]]] = [
        (
            "SECTOR_MOM_ROTATION",
            [
                (
                    "top2_m",
                    lambda: SectorMomRotationStrategy("s_t2m", top_k=2, rebalance_freq="monthly"),
                ),
                (
                    "top3_m",
                    lambda: SectorMomRotationStrategy("s_t3m", top_k=3, rebalance_freq="monthly"),
                ),
                (
                    "top2_w",
                    lambda: SectorMomRotationStrategy("s_t2w", top_k=2, rebalance_freq="weekly"),
                ),
            ],
        ),
        (
            "MULTI_ASSET_CTA_TREND",
            [
                ("db10", lambda: MultiAssetCtaTrendStrategy("c_10", deadband=0.10)),
                ("db15", lambda: MultiAssetCtaTrendStrategy("c_15", deadband=0.15)),
                ("db07", lambda: MultiAssetCtaTrendStrategy("c_07", deadband=0.07)),
            ],
        ),
    ]
    wf_specs_2018: list[tuple[str, list[tuple[str, Callable[[], Strategy]]]]] = [
        (
            "PASSIVE_CORE_PLUS_IBIT_25",
            [
                ("75_25_v25", lambda: PassiveCorePlusIbitStrategy("p_25", target_vol=0.25)),
                ("75_25_v20", lambda: PassiveCorePlusIbitStrategy("p_20", target_vol=0.20)),
                (
                    "70_30_v25",
                    lambda: PassiveCorePlusIbitStrategy(
                        "p_30",
                        vti_weight=0.4667,
                        schg_weight=0.2333,
                        ibit_sleeve_weight=0.30,
                        target_vol=0.25,
                    ),
                ),
            ],
        ),
        (
            "CORE_70_IBIT_20_GLDM_10",
            [
                ("g10_i20_v25", lambda: Core70Ibit20Gldm10Strategy("g_25", target_vol=0.25)),
                ("g10_i20_v20", lambda: Core70Ibit20Gldm10Strategy("g_20", target_vol=0.20)),
                (
                    "g15_i15_v25",
                    lambda: Core70Ibit20Gldm10Strategy(
                        "g_15",
                        vti_weight=0.45,
                        schg_weight=0.25,
                        gldm_weight=0.15,
                        ibit_sleeve_weight=0.15,
                    ),
                ),
            ],
        ),
        (
            "IBIT_TREND_LTCG_GUARD",
            [
                (
                    "g300_v25",
                    lambda: IbitTrendLtcgGuardStrategy("l_25", guard_min_days=300, target_vol=0.25),
                ),
                (
                    "g300_v20",
                    lambda: IbitTrendLtcgGuardStrategy("l_20", guard_min_days=300, target_vol=0.20),
                ),
                (
                    "g275_v25",
                    lambda: IbitTrendLtcgGuardStrategy(
                        "l_275", guard_min_days=275, target_vol=0.25
                    ),
                ),
            ],
        ),
        (
            "SECTOR_MOM_ROTATION",
            [
                (
                    "top2_m",
                    lambda: SectorMomRotationStrategy("s15_t2m", top_k=2, rebalance_freq="monthly"),
                ),
                (
                    "top3_m",
                    lambda: SectorMomRotationStrategy("s15_t3m", top_k=3, rebalance_freq="monthly"),
                ),
                (
                    "top2_w",
                    lambda: SectorMomRotationStrategy("s15_t2w", top_k=2, rebalance_freq="weekly"),
                ),
            ],
        ),
        (
            "MULTI_ASSET_CTA_PLUS_IBIT",
            [
                (
                    "db10",
                    lambda: MultiAssetCtaTrendStrategy(
                        "ci_10",
                        risk_tickers=("VTI", "VXUS", "GLDM", "DBC", "TLT", "TIP", "IBIT"),
                        deadband=0.10,
                    ),
                ),
                (
                    "db15",
                    lambda: MultiAssetCtaTrendStrategy(
                        "ci_15",
                        risk_tickers=("VTI", "VXUS", "GLDM", "DBC", "TLT", "TIP", "IBIT"),
                        deadband=0.15,
                    ),
                ),
            ],
        ),
        (
            "SINGLE_STOCK_MOM_SURVIVOR_ADJ",
            [
                (
                    "top6_s115",
                    lambda: SingleStockMomPeadStrategy(
                        "ss_115", universe=stocks_tuple, vol_surge_mult=1.15
                    ),
                ),
                (
                    "top6_s100",
                    lambda: SingleStockMomPeadStrategy(
                        "ss_100", universe=stocks_tuple, vol_surge_mult=1.00
                    ),
                ),
            ],
        ),
    ]

    wf_2012_out: list[dict[str, Any]] = []
    for fid, cands in wf_specs_2012:
        wfr: WalkForwardResult = run_expanding_walk_forward(
            family_id=fid,
            panel=panel,
            rf_daily=rf,
            candidates=cands,
            train_start_date="2007-06-01",
            test_years=wf_2012_years,
        )
        m_wf = compute_return_metrics(wfr.oos_equity, rf_daily=rf)
        m2_trial_sharpes.append(m_wf.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR))
        wf_2012_out.append(summarize_walk_forward(wfr, rf))

    wf_2018_out: list[dict[str, Any]] = []
    oos_curves_2018: list[tuple[str, str, pd.Series]] = []
    # Add BM_SPY curve over 2018..end for clean visual anchor.
    bm_spy_18 = run_backtest(
        panel,
        BuyAndHoldBenchmark("BM_SPY", "SPY"),
        BacktestConfig(start_date="2018-01-01", end_date=end_date, taxes_enabled=True),
    ).equity
    oos_curves_2018.append(("BM_SPY", "var(--muted-foreground)", bm_spy_18))

    curve_colors = {
        "PASSIVE_CORE_PLUS_IBIT_25": "var(--chart-1)",
        "CORE_70_IBIT_20_GLDM_10": "var(--chart-2)",
        "IBIT_TREND_LTCG_GUARD": "var(--chart-3)",
        "SECTOR_MOM_ROTATION": "var(--chart-4)",
        "MULTI_ASSET_CTA_PLUS_IBIT": "var(--chart-5)",
        "SINGLE_STOCK_MOM_SURVIVOR_ADJ": "var(--destructive)",
    }

    for fid, cands in wf_specs_2018:
        wfr = run_expanding_walk_forward(
            family_id=fid,
            panel=panel,
            rf_daily=rf,
            candidates=cands,
            train_start_date="2015-01-01",
            test_years=wf_2018_years,
        )
        if fid == "SINGLE_STOCK_MOM_SURVIVOR_ADJ":
            wfr.oos_equity = apply_annual_haircut(wfr.oos_equity, SURVIVORSHIP_HAIRCUT_BPS)
            wfr.yearly_oos_returns = {
                yr: (1.0 + r) * (1.0 - SURVIVORSHIP_HAIRCUT_BPS / 10_000.0) - 1.0
                for yr, r in wfr.yearly_oos_returns.items()
            }
        m_wf = compute_return_metrics(wfr.oos_equity, rf_daily=rf)
        m2_trial_sharpes.append(m_wf.sharpe / math.sqrt(TRADING_DAYS_PER_YEAR))
        wf_2018_out.append(summarize_walk_forward(wfr, rf))
        oos_curves_2018.append((fid, curve_colors.get(fid, "var(--chart-1)"), wfr.oos_equity))

    # Cumulative DSR across M1 + M1.5 + M1.6 + M2 trials.
    n_total, var_pool, sr_star_daily = _pooled_expected_max_null_sharpe(
        m1_n=prev_n, m1_var=prev_var, m15_trial_sharpes=m2_trial_sharpes
    )
    sr_star_ann = sr_star_daily * math.sqrt(TRADING_DAYS_PER_YEAR)

    windows_out: dict[str, Any] = {}
    for wid, raw in win_raws.items():
        pbo_w, pbo_d = win_pbos[wid]
        bm_spy_1x = _metrics_dict(raw["BM_SPY"]["m_1x"])
        bm_6040_1x = _metrics_dict(raw["BM_60_40"]["m_1x"])
        bm_spy_2x = _metrics_dict(raw["BM_SPY"]["m_2x"])
        arms_serialized: list[dict[str, Any]] = []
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
            gates = _evaluate_gates(
                role=arm_s.role,
                after_1x=_metrics_dict(m_1x),
                after_2x=_metrics_dict(m_2x),
                bm_spy_1x=bm_spy_1x,
                bm_6040_1x=bm_6040_1x,
                bm_spy_2x=bm_spy_2x,
                dsr_global=dsr_cum,
                pbo_window=pbo_w,
                perturb_min_ret=None,
                perturb_mean_ret=None,
                gfv_count=res_1x.gfv_count,
            )
            arms_serialized.append(
                {
                    "arm_id": aid,
                    "label": arm_s.label,
                    "role": arm_s.role,
                    "notes": arm_s.notes,
                    "after_tax_1x": _metrics_dict(m_1x),
                    "pre_tax_1x": _metrics_dict(b["m_pre"]),
                    "after_tax_2x": _metrics_dict(m_2x),
                    "fifo_comparison": b["fifo_cmp"],
                    "audit": {
                        "annual_turnover": res_1x.annual_turnover,
                        "trade_count": res_1x.trade_count,
                        "total_taxes_paid": res_1x.total_taxes_paid,
                        "total_slippage_drag": res_1x.total_slippage_drag,
                        "gfv_count": res_1x.gfv_count,
                        "wash_sales_count": res_1x.wash_sales_count,
                    },
                    "crisis": b["crisis"],
                    "dsr_global": dsr_cum,
                    "pbo_window": pbo_w,
                    "gates": gates,
                    "all_gates_pass": bool(gates) and all(bool(g["pass"]) for g in gates.values()),
                }
            )
        windows_out[wid] = {
            "pbo_window": pbo_w,
            "pbo_diagnostics": pbo_d,
            "arms": arms_serialized,
        }

    payload: dict[str, Any] = {
        "meta": {
            "round": "M2",
            "end_date": end_date,
            "prev_m16_cumulative_trials": prev_n,
            "m2_new_trials": len(m2_trial_sharpes),
            "n_total_cumulative_trials": n_total,
            "pooled_trial_variance_daily": var_pool,
            "sr_star_cumulative_daily": sr_star_daily,
            "sr_star_cumulative_ann": sr_star_ann,
            "stock_universe_count": len(stocks_tuple),
            "single_stock_slippage_bps_1x": 5.0,
            "survivorship_haircut_bps": SURVIVORSHIP_HAIRCUT_BPS,
            "xlc_note": "XLC launched 2018-06-19; strictly causal activation after >=200 live bars",
            "survivorship_warning": (
                "SINGLE_STOCK_MOM_PEAD uses 40 current large-cap leaders (survivorship bias); "
                "SINGLE_STOCK_MOM_SURVIVOR_ADJ deducts an explicit -250 bps/yr haircut."
            ),
        },
        "windows": windows_out,
        "walk_forward_2012": wf_2012_out,
        "walk_forward_2018": wf_2018_out,
    }

    sanitized: dict[str, Any] = _sanitize_json(payload)
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(sanitized, indent=2, allow_nan=False), encoding="utf-8")
    _render_m2_inline_html(sanitized, oos_curves_2018, output_html)
    return sanitized


def main() -> None:
    p = run_m2_alpha_tournament()
    m = p["meta"]
    print(
        f"M2 Alpha Complete | End: {m['end_date']} | N_cum={m['n_total_cumulative_trials']} "
        f"(prev={m['prev_m16_cumulative_trials']} + M2={m['m2_new_trials']}) "
        f"| SR*={m['sr_star_cumulative_ann']:.3f} | Stocks={m['stock_universe_count']}"
    )
    for wid in ("full_2007", "common_2015", "common_2018"):
        wd = p["windows"][wid]
        print(f"\n=== {wid} | PBO={wd['pbo_window']:.3f} ===")
        print(
            f"{'Arm':32s} {'AT CAGR':>8s} {'AT Sh':>6s} {'2x Sh':>6s} {'MaxDD':>8s} "
            f"{'Turn':>6s} {'DSR':>6s} {'GFC':>7s} {'2022':>7s} {'Gate':>5s}"
        )
        for a in wd["arms"]:
            m1 = a["after_tax_1x"]
            m2 = a["after_tax_2x"]
            aud = a["audit"]
            gfc = a["crisis"].get("2008_GFC")
            b22 = a["crisis"].get("2022_Bear")
            gs = f"{gfc['total_return'] * 100:+6.1f}%" if gfc else "     - "
            bs = f"{b22['total_return'] * 100:+6.1f}%" if b22 else "     - "
            gt = "BM" if a["role"] == "benchmark" else ("PASS" if a["all_gates_pass"] else "FAIL")
            print(
                f"{a['arm_id']:32s} {m1['cagr'] * 100:7.2f}% {m1['sharpe']:6.2f} "
                f"{m2['sharpe']:6.2f} {m1['max_dd'] * 100:7.2f}% {aud['annual_turnover']:5.2f}x "
                f"{a['dsr_global']:6.3f} {gs} {bs} {gt:>5s}"
            )
    print("\n=== EXPANDING WALK-FORWARD OOS (2018-2026) ===")
    for wf in p["walk_forward_2018"]:
        print(
            f"  {wf['family_id']:32s} OOS CAGR={wf['oos_cagr'] * 100:6.2f}% "
            f"Sh={wf['oos_sharpe']:5.2f} DD={wf['oos_max_dd'] * 100:6.2f}% "
            f"Cal={wf['oos_calmar']:4.2f} End=${wf['oos_end_value']:9,.0f}"
        )
    print("\n=== EXPANDING WALK-FORWARD OOS (2012-2026) ===")
    for wf in p["walk_forward_2012"]:
        print(
            f"  {wf['family_id']:32s} OOS CAGR={wf['oos_cagr'] * 100:6.2f}% "
            f"Sh={wf['oos_sharpe']:5.2f} DD={wf['oos_max_dd'] * 100:6.2f}% "
            f"Cal={wf['oos_calmar']:4.2f} End=${wf['oos_end_value']:9,.0f}"
        )


if __name__ == "__main__":
    main()

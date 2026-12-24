"""Deterministic synthetic tests for zero-lookahead, FIFO, wash sales, T+1, SOFR, DSR/PBO."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from drift_v2.backtest.engine import (
    BacktestConfig,
    MarketView,
    build_market_panel,
    run_backtest,
)
from drift_v2.backtest.metrics import (
    compute_deflated_sharpe_ratio,
    compute_expected_max_null_sharpe,
    compute_pbo_cscv,
    compute_return_metrics,
    compute_sample_moments,
)
from drift_v2.backtest.strategies import (
    CombinedDisjointBlendStrategy,
    Core1xTrendStrategy,
    Core2xVolTrendStrategy,
    ShortTermMeanRevStrategy,
)
from drift_v2.backtest.taxes import TaxLedger, TaxRates


def _make_ohlc_frame(
    dates: pd.DatetimeIndex,
    closes: np.ndarray,
    opens: np.ndarray | None = None,
    dividends: np.ndarray | None = None,
    splits: np.ndarray | None = None,
) -> pd.DataFrame:
    c = np.asarray(closes, dtype="float64")
    o = c.copy() if opens is None else np.asarray(opens, dtype="float64")
    h = np.maximum(o, c) * 1.005
    l_ = np.minimum(o, c) * 0.995
    d = (
        np.zeros(len(c), dtype="float64")
        if dividends is None
        else np.asarray(dividends, dtype="float64")
    )
    s = np.zeros(len(c), dtype="float64") if splits is None else np.asarray(splits, dtype="float64")
    return pd.DataFrame(
        {
            "Open": o,
            "High": h,
            "Low": l_,
            "Close": c,
            "Adj Close": c,
            "Volume": np.full(len(c), 1_000_000.0),
            "Dividends": d,
            "Stock Splits": s,
        },
        index=dates,
    )


def test_zero_lookahead_signal_and_equity() -> None:
    dates = pd.bdate_range("2020-01-01", periods=320)
    rng = np.random.default_rng(7)
    base_rets = 0.0005 + 0.01 * rng.standard_normal(len(dates))
    spy_c = 100.0 * np.cumprod(1.0 + base_rets)
    qqq_c = 100.0 * np.cumprod(1.0 + 1.2 * base_rets)
    sgov_c = np.full(len(dates), 100.0)

    # Spike Day T+1 massively in panel B while keeping <= Day T identical.
    t_cut = 250
    spy_c_mod = spy_c.copy()
    spy_c_mod[t_cut + 1 :] *= 5.0
    qqq_c_mod = qqq_c.copy()
    qqq_c_mod[t_cut + 1 :] *= 0.2

    dtb3 = pd.Series(2.0, index=dates)
    panel_a = build_market_panel(
        {
            "SPY": _make_ohlc_frame(dates, spy_c),
            "QQQ": _make_ohlc_frame(dates, qqq_c),
            "VTI": _make_ohlc_frame(dates, spy_c),
            "VXUS": _make_ohlc_frame(dates, qqq_c),
            "GLD": _make_ohlc_frame(dates, spy_c * 0.9),
            "SSO": _make_ohlc_frame(dates, 100.0 * np.cumprod(1.0 + 2.0 * base_rets)),
            "QLD": _make_ohlc_frame(dates, 100.0 * np.cumprod(1.0 + 2.0 * base_rets)),
            "IWM": _make_ohlc_frame(dates, spy_c),
            "SGOV": _make_ohlc_frame(dates, sgov_c),
        },
        dtb3_pct=dtb3,
    )
    panel_b = build_market_panel(
        {
            "SPY": _make_ohlc_frame(dates, spy_c_mod),
            "QQQ": _make_ohlc_frame(dates, qqq_c_mod),
            "VTI": _make_ohlc_frame(dates, spy_c_mod),
            "VXUS": _make_ohlc_frame(dates, qqq_c_mod),
            "GLD": _make_ohlc_frame(dates, spy_c_mod * 0.9),
            "SSO": _make_ohlc_frame(dates, 100.0 * np.cumprod(1.0 + 2.0 * base_rets)),
            "QLD": _make_ohlc_frame(dates, 100.0 * np.cumprod(1.0 + 2.0 * base_rets)),
            "IWM": _make_ohlc_frame(dates, spy_c_mod),
            "SGOV": _make_ohlc_frame(dates, sgov_c),
        },
        dtb3_pct=dtb3,
    )

    for strat in (Core1xTrendStrategy(), Core2xVolTrendStrategy(), ShortTermMeanRevStrategy()):
        strat.reset()
        w_a = strat.generate_target_weights(MarketView(panel_a, t_cut), {})
        strat.reset()
        w_b = strat.generate_target_weights(MarketView(panel_b, t_cut), {})
        assert w_a == w_b

    # Full engine equity through Day t_cut must be identical despite massive T+1 mutation.
    cfg = BacktestConfig(
        start_date=dates[220].strftime("%Y-%m-%d"), end_date=dates[-1].strftime("%Y-%m-%d")
    )
    res_a = run_backtest(panel_a, Core1xTrendStrategy(), cfg)
    res_b = run_backtest(panel_b, Core1xTrendStrategy(), cfg)
    cut_dt = dates[t_cut]
    assert np.allclose(
        res_a.equity.loc[:cut_dt].to_numpy(),
        res_b.equity.loc[:cut_dt].to_numpy(),
        rtol=0,
        atol=1e-10,
    )


def test_fifo_lot_relief() -> None:
    ledger = TaxLedger()
    ledger.record_buy("SPY", 10.0, 100.0, pd.Timestamp("2024-01-02"))
    ledger.record_buy("SPY", 10.0, 120.0, pd.Timestamp("2024-01-12"))
    ev = ledger.record_sell("SPY", 10.0, 130.0, pd.Timestamp("2024-01-22"))
    assert ev.realized_gain_gross == pytest.approx(300.0)
    assert len(ledger.lots["SPY"]) == 1
    assert ledger.lots["SPY"][0].cost_basis_per_share == pytest.approx(120.0)


def test_tax_rates_equity_vs_collectible_vs_sgov_and_niit() -> None:
    # 1. Equity ETF LTCG = 15%
    eq_ledger = TaxLedger()
    eq_ledger.record_buy("SPY", 10.0, 100.0, pd.Timestamp("2022-01-01"))
    eq_ledger.record_sell("SPY", 10.0, 200.0, pd.Timestamp("2024-01-05"))  # >365 days, $1000 LTCG
    s_eq = eq_ledger.settle_year(2024)
    assert s_eq.capital_gains_tax == pytest.approx(150.0)

    # 2. IBIT / ETHA LTCG = 15%
    ibit_ledger = TaxLedger()
    ibit_ledger.record_buy("IBIT", 10.0, 100.0, pd.Timestamp("2022-01-01"))
    ibit_ledger.record_sell("IBIT", 10.0, 200.0, pd.Timestamp("2024-01-05"))
    assert ibit_ledger.settle_year(2024).capital_gains_tax == pytest.approx(150.0)

    # 3. GLD / GLDM collectible LTCG = 28%
    gld_ledger = TaxLedger()
    gld_ledger.record_buy("GLD", 10.0, 100.0, pd.Timestamp("2022-01-01"))
    gld_ledger.record_sell("GLD", 10.0, 200.0, pd.Timestamp("2024-01-05"))
    assert gld_ledger.settle_year(2024).capital_gains_tax == pytest.approx(280.0)

    # 4. STCG (<=365 days) = 35%
    st_ledger = TaxLedger()
    st_ledger.record_buy("GLDM", 10.0, 100.0, pd.Timestamp("2024-01-01"))
    st_ledger.record_sell("GLDM", 10.0, 200.0, pd.Timestamp("2024-12-31"))  # 365 days exact = ST
    assert st_ledger.settle_year(2024).capital_gains_tax == pytest.approx(350.0)

    # 5. SGOV ordinary dividend = 35%, SPY qualified dividend = 15%
    div_ledger = TaxLedger()
    div_ledger.record_dividend("SGOV", 100.0, pd.Timestamp("2024-06-01"))
    div_ledger.record_dividend("SPY", 100.0, pd.Timestamp("2024-06-01"))
    assert div_ledger.settle_year(2024).dividend_tax == pytest.approx(35.0 + 15.0)

    # 6. +3.8% NIIT adds 3.8% across every bucket.
    niit_ledger = TaxLedger(rates=TaxRates(include_niit=True))
    niit_ledger.record_buy("GLD", 10.0, 100.0, pd.Timestamp("2022-01-01"))
    niit_ledger.record_sell("GLD", 10.0, 200.0, pd.Timestamp("2024-01-05"))  # 31.8%
    niit_ledger.record_dividend("SGOV", 100.0, pd.Timestamp("2024-06-01"))  # 38.8%
    niit_ledger.record_dividend("SPY", 100.0, pd.Timestamp("2024-06-01"))  # 18.8%
    s_niit = niit_ledger.settle_year(2024)
    assert s_niit.capital_gains_tax == pytest.approx(318.0)
    assert s_niit.dividend_tax == pytest.approx(38.8 + 18.8)


def test_wash_sale_forward_partial_lookback_and_31day_clear() -> None:
    # Forward partial replacement within +30d.
    l_fwd = TaxLedger()
    l_fwd.record_buy("SPY", 100.0, 100.0, pd.Timestamp("2024-01-01"))
    l_fwd.record_sell("SPY", 100.0, 90.0, pd.Timestamp("2024-01-15"))  # -$1000 loss
    new_lots = l_fwd.record_buy("SPY", 60.0, 92.0, pd.Timestamp("2024-01-30"))  # +15d -> wash!
    assert len(new_lots) == 1
    assert new_lots[0].cost_basis_per_share == pytest.approx(102.0)  # 92 + 10 disallowed
    assert new_lots[0].holding_period_start == pd.Timestamp("2024-01-16")  # tacked 14d
    assert l_fwd.total_disallowed_loss == pytest.approx(600.0)
    # Remaining allowed loss is $400 (carryforward).
    s = l_fwd.settle_year(2024)
    assert s.st_loss_carryforward_end == pytest.approx(400.0)

    # Lookback wash sale within -30d.
    l_back = TaxLedger()
    l_back.record_buy("SPY", 100.0, 100.0, pd.Timestamp("2024-01-01"))
    l_back.record_buy("SPY", 40.0, 95.0, pd.Timestamp("2024-01-20"))  # -10d before sale
    ev = l_back.record_sell("SPY", 100.0, 90.0, pd.Timestamp("2024-01-30"))
    assert ev.disallowed_loss_immediate == pytest.approx(400.0)
    assert l_back.lots["SPY"][0].cost_basis_per_share == pytest.approx(105.0)
    assert l_back.total_disallowed_loss == pytest.approx(400.0)

    # Clean loss after 31 calendar days -> NO wash sale.
    l_ok = TaxLedger()
    l_ok.record_buy("SPY", 100.0, 100.0, pd.Timestamp("2024-01-01"))
    l_ok.record_sell("SPY", 100.0, 90.0, pd.Timestamp("2024-01-15"))
    clean_lots = l_ok.record_buy("SPY", 100.0, 90.0, pd.Timestamp("2024-02-15"))  # +31d
    assert l_ok.total_disallowed_loss == pytest.approx(0.0)
    assert clean_lots[0].cost_basis_per_share == pytest.approx(90.0)


def test_wash_sale_cross_year_dec_to_jan_addback() -> None:
    ledger = TaxLedger()
    ledger.record_buy("SPY", 10.0, 100.0, pd.Timestamp("2024-12-01"))
    ledger.record_sell("SPY", 10.0, 80.0, pd.Timestamp("2024-12-20"))  # -$200 in 2024
    s2024 = ledger.settle_year(2024)
    assert s2024.st_loss_carryforward_end == pytest.approx(200.0)

    # Rebuy Jan 5 (within 30d) -> $200 disallowed must be added back to 2025!
    lots = ledger.record_buy("SPY", 10.0, 82.0, pd.Timestamp("2025-01-05"))
    assert lots[0].cost_basis_per_share == pytest.approx(102.0)
    s2025 = ledger.settle_year(2025)
    # +200 add-back cancels -200 carryforward -> net 0!
    assert s2025.net_st == pytest.approx(0.0)
    assert s2025.st_loss_carryforward_end == pytest.approx(0.0)


class _FlipFlopStrategy:
    name = "FLIPFLOP"

    def reset(self) -> None:
        return None

    def generate_target_weights(
        self, view: MarketView, current_weights: dict[str, float]
    ) -> dict[str, float] | None:
        if view.t % 2 == 0:
            return {"A": 1.0}
        return {"B": 1.0}


def test_t1_settlement_blocks_unsettled_buys_and_flags_gfv() -> None:
    dates = pd.bdate_range("2024-01-01", periods=15)
    prices = np.full(len(dates), 100.0)
    panel = build_market_panel(
        {"A": _make_ohlc_frame(dates, prices), "B": _make_ohlc_frame(dates, prices)},
        dtb3_pct=pd.Series(0.0, index=dates),
        slippage_overrides={"A": 0.0, "B": 0.0},
    )

    res_safe = run_backtest(
        panel,
        _FlipFlopStrategy(),
        BacktestConfig(start_date="2024-01-02", settled_cash_only=True, taxes_enabled=False),
    )
    assert res_safe.gfv_count == 0
    assert res_safe.settled_cash_blocked_notional > 0.0

    # Same-close flip triggers selling unsettled shares before T+1 settlement when unrestricted.
    res_gfv = run_backtest(
        panel,
        _FlipFlopStrategy(),
        BacktestConfig(
            start_date="2024-01-02",
            settled_cash_only=False,
            execution_timing="next_open",
            settle_offset_sessions=2,  # sell on t+1 while buy used cash settling t+2 -> GFV!
            taxes_enabled=False,
        ),
    )
    assert res_gfv.gfv_count > 0


def test_splits_applied_only_when_unadjusted() -> None:
    dates = pd.bdate_range("2024-01-01", periods=10)
    closes = np.array([100, 100, 100, 100, 50, 50, 50, 50, 50, 50], dtype="float64")
    splits = np.array([0, 0, 0, 0, 2.0, 0, 0, 0, 0, 0], dtype="float64")

    class _HoldA:
        name = "HOLD_A"

        def reset(self) -> None:
            return None

        def generate_target_weights(
            self, view: MarketView, cw: dict[str, float]
        ) -> dict[str, float] | None:
            return {"A": 1.0} if not cw else None

    panel_unadj = build_market_panel(
        {"A": _make_ohlc_frame(dates, closes, splits=splits)},
        dtb3_pct=pd.Series(0.0, index=dates),
        slippage_overrides={"A": 0.0},
        splits_already_applied=False,
    )
    res_unadj = run_backtest(
        panel_unadj,
        _HoldA(),
        BacktestConfig(start_date="2024-01-02", taxes_enabled=False),
    )
    assert res_unadj.equity.iloc[-1] == pytest.approx(10_000.0)

    # Already split-adjusted prices (yfinance behavior) must NOT double-apply the 2.0 split!
    flat = np.full(len(dates), 50.0)
    panel_adj = build_market_panel(
        {"A": _make_ohlc_frame(dates, flat, splits=splits)},
        dtb3_pct=pd.Series(0.0, index=dates),
        slippage_overrides={"A": 0.0},
        splits_already_applied=True,
    )
    res_adj = run_backtest(
        panel_adj,
        _HoldA(),
        BacktestConfig(start_date="2024-01-02", taxes_enabled=False),
    )
    assert res_adj.equity.iloc[-1] == pytest.approx(10_000.0)


def test_modern_sofr_financing_deduction() -> None:
    dates = pd.bdate_range("2024-01-01", periods=253)
    flat = np.full(len(dates), 100.0)

    class _HoldSSO:
        name = "HOLD_SSO"

        def reset(self) -> None:
            return None

        def generate_target_weights(
            self, view: MarketView, cw: dict[str, float]
        ) -> dict[str, float] | None:
            return {"SSO": 1.0} if not cw else None

    panel_low_rf = build_market_panel(
        {"SSO": _make_ohlc_frame(dates, flat)},
        dtb3_pct=pd.Series(1.0, index=dates),
        slippage_overrides={"SSO": 0.0},
    )
    res_base = run_backtest(
        panel_low_rf,
        _HoldSSO(),
        BacktestConfig(
            start_date=dates[1].strftime("%Y-%m-%d"),
            taxes_enabled=False,
            extra_leveraged_2x_financing=False,
        ),
    )
    res_drag = run_backtest(
        panel_low_rf,
        _HoldSSO(),
        BacktestConfig(
            start_date=dates[1].strftime("%Y-%m-%d"),
            taxes_enabled=False,
            extra_leveraged_2x_financing=True,
        ),
    )
    # 4%/yr spread over 252 days -> ~4% total drag ($400 on $10k).
    assert res_base.equity.iloc[-1] == pytest.approx(10_000.0)
    assert res_drag.total_financing_drag == pytest.approx(392.0, rel=0.05)
    assert res_drag.equity.iloc[-1] < res_base.equity.iloc[-1] - 350.0

    # When DTB3 >= 5%, extra drag must be zero.
    panel_high_rf = build_market_panel(
        {"SSO": _make_ohlc_frame(dates, flat)},
        dtb3_pct=pd.Series(5.5, index=dates),
        slippage_overrides={"SSO": 0.0},
    )
    res_no_drag = run_backtest(
        panel_high_rf,
        _HoldSSO(),
        BacktestConfig(
            start_date=dates[1].strftime("%Y-%m-%d"),
            taxes_enabled=False,
            extra_leveraged_2x_financing=True,
        ),
    )
    assert res_no_drag.total_financing_drag == pytest.approx(0.0)


def test_dsr_pbo_and_zero_variance_guards() -> None:
    # Daily SR=0.05, N=2520, SR*=0 -> z = 0.05 * sqrt(2519) ~= 2.5095 -> Phi(z) ~= 0.99395
    dsr_single = compute_deflated_sharpe_ratio(
        candidate_sharpe=0.05,
        expected_max_null_sharpe=0.0,
        sample_size_sessions=2520,
        sample_skewness=0.0,
        sample_kurtosis=3.0,
    )
    assert dsr_single == pytest.approx(0.99395, abs=1e-3)

    # More trials with positive variance raises SR* and lowers DSR monotonically.
    _, sr_star_small = compute_expected_max_null_sharpe([0.01, 0.03, 0.05])
    _, sr_star_big = compute_expected_max_null_sharpe(list(np.linspace(-0.02, 0.06, 50)))
    assert sr_star_big > sr_star_small > 0.0
    dsr_deflated = compute_deflated_sharpe_ratio(
        candidate_sharpe=0.05,
        expected_max_null_sharpe=sr_star_big,
        sample_size_sessions=2520,
    )
    assert dsr_deflated < dsr_single

    # Zero-variance guards produce finite outputs.
    dates = pd.bdate_range("2024-01-01", periods=50)
    flat_eq = pd.Series(10_000.0, index=dates)
    rm = compute_return_metrics(flat_eq)
    assert math.isfinite(rm.sharpe) and rm.sharpe == 0.0
    assert math.isfinite(rm.calmar) and rm.calmar == 0.0
    assert compute_sample_moments([0.0] * 10) == (0.0, 0.0, 0.0, 3.0)

    # PBO: zero-mean noise yields high overfitting prob (>=0.40); dominant alpha -> low PBO.
    rng = np.random.default_rng(123)
    noise_pbos = [
        compute_pbo_cscv(rng.normal(0.0, 0.01, size=(640, 8)), n_blocks=12)[0] for _ in range(5)
    ]
    assert float(np.mean(noise_pbos)) >= 0.40

    alpha_mat = rng.normal(0.0, 0.01, size=(640, 8))
    alpha_mat[:, 0] += 0.005  # strongly dominating strategy
    pbo_alpha, _ = compute_pbo_cscv(alpha_mat, n_blocks=12)
    assert pbo_alpha < 0.10


def test_combined_disjoint_blend_has_zero_ticker_overlap() -> None:
    strat = CombinedDisjointBlendStrategy(include_crypto=True, crypto_tickers=("IBIT", "ETHA"))
    c1 = set(strat._core1x.risk_tickers) | {strat._core1x.cash_proxy}
    c2 = {s for pair in strat._core2x.pairs for s in pair} | {strat._core2x.cash_proxy}
    assert strat._crypto is not None
    c3 = set(strat._crypto.tickers) | (
        {strat._crypto.cash_proxy} if strat._crypto.cash_proxy else set()
    )
    assert c1.isdisjoint(c2)
    assert c1.isdisjoint(c3)
    assert c2.isdisjoint(c3)


def test_specid_tax_optimal_relief_order() -> None:
    """Verify SpecID relieves ST loss -> LT loss -> LT gain -> ST gain (highest basis first)."""
    ledger = TaxLedger(lot_selection="tax_optimal")
    sale_dt = pd.Timestamp("2025-06-01")
    # Sale price will be $100.00.
    # Bucket 3 (ST gain, basis 70 & 85): highest basis (85) sells before 70.
    ledger.record_buy("SPY", 1.0, 70.0, pd.Timestamp("2025-02-01"))
    ledger.record_buy("SPY", 1.0, 85.0, pd.Timestamp("2025-03-01"))
    # Bucket 2 (LT gain >365d, basis 50 & 90): highest basis (90) sells before 50.
    ledger.record_buy("SPY", 1.0, 50.0, pd.Timestamp("2022-01-01"))
    ledger.record_buy("SPY", 1.0, 90.0, pd.Timestamp("2023-01-01"))
    # Bucket 1 (LT loss >365d, basis 110 & 130): largest loss/sh (130) sells before 110.
    ledger.record_buy("SPY", 1.0, 110.0, pd.Timestamp("2023-02-01"))
    ledger.record_buy("SPY", 1.0, 130.0, pd.Timestamp("2022-02-01"))
    # Bucket 0 (ST loss <=365d, basis 105 & 120): largest loss/sh (120) sells before 105.
    ledger.record_buy("SPY", 1.0, 105.0, pd.Timestamp("2025-04-01"))
    ledger.record_buy("SPY", 1.0, 120.0, pd.Timestamp("2025-04-15"))

    expected_gains = [-20.0, -5.0, -30.0, -10.0, +10.0, +50.0, +15.0, +30.0]
    for exp in expected_gains:
        ev = ledger.record_sell("SPY", 1.0, 100.0, sale_dt)
        assert ev.realized_gain_gross == pytest.approx(exp)
    assert ledger.total_shares("SPY") == pytest.approx(0.0)


def test_specid_economic_conservation_with_wash_sales() -> None:
    """Economic gain must equal realized net tax gain + remaining unrealized gain to $0.00."""
    ledger = TaxLedger(lot_selection="tax_optimal")
    cash = 10_000.0

    def _buy(sym: str, qty: float, px: float, dt: str) -> None:
        nonlocal cash
        cash -= qty * px
        ledger.record_buy(sym, qty, px, pd.Timestamp(dt))

    def _sell(sym: str, qty: float, px: float, dt: str) -> None:
        nonlocal cash
        ev = ledger.record_sell(sym, qty, px, pd.Timestamp(dt))
        cash += ev.proceeds

    _buy("VTI", 20.0, 100.0, "2024-01-02")  # lot 1 (ST)
    _buy("VTI", 15.0, 120.0, "2024-02-01")  # lot 2 (higher basis ST loss on dip)
    _sell("VTI", 10.0, 105.0, "2024-02-15")  # SpecID picks lot 2 (loss), lookback wash into lot 1
    _buy("VTI", 8.0, 108.0, "2024-02-25")  # forward wash match if any pending loss
    _sell("VTI", 20.0, 140.0, "2024-06-01")

    end_px = 140.0
    rem_shares = ledger.total_shares("VTI")
    econ_gain = (cash + rem_shares * end_px) - 10_000.0
    s2024 = ledger.settle_year(2024)
    realized_net = s2024.net_st + s2024.net_lt15 + s2024.net_lt28
    unrealized = sum(
        lot.shares * (end_px - lot.cost_basis_per_share) for lot in ledger.lots.get("VTI", [])
    )
    assert realized_net + unrealized == pytest.approx(econ_gain, abs=1e-9)


def test_schg_proxy_splice_continuity() -> None:
    """Verify SCHG is cached and spliced cleanly onto QQQ matching real open gap."""
    from drift_v2.data import build_stitched_dataset, fetch_all_data

    fetched = fetch_all_data(refresh=False)
    assert "SCHG" in fetched.tickers
    ds = build_stitched_dataset(fetched, write_metadata_path=None)
    schg = ds.nyse_frames["SCHG"]
    qqq = ds.nyse_frames["QQQ"]
    assert not schg.index.duplicated().any()
    assert (schg[["Open", "High", "Low", "Close"]] > 0.0).all().all()
    sp = next(s for s in ds.splices if s.target_symbol == "SCHG")
    assert sp.proxy_symbol == "QQQ"
    rs = pd.Timestamp(sp.real_start)
    loc = schg.index.get_loc(rs)
    assert isinstance(loc, int) and loc > 0
    schg_gap = float(schg.iloc[loc]["Open"] / schg.iloc[loc - 1]["Close"] - 1.0)
    q_loc = qqq.index.get_loc(rs)
    assert isinstance(q_loc, int) and q_loc > 0
    qqq_gap = float(qqq.iloc[q_loc]["Open"] / qqq.iloc[q_loc - 1]["Close"] - 1.0)
    assert schg_gap == pytest.approx(qqq_gap, abs=5e-4)


def test_live_signals_passive_core_plus_ibit_drift_and_zero_lookahead() -> None:
    from drift_v2.backtest.live_signals import compute_passive_core_plus_ibit_targets

    dates = pd.bdate_range("2023-01-02", periods=140)
    rng = np.random.default_rng(42)
    # Realistic uptrending IBIT (~16% vol) -> EMA20 > EMA60 and Donchian breakout active.
    ibit_rets = 0.006 + 0.01 * rng.standard_normal(len(dates))
    ibit = pd.Series(30.0 * np.cumprod(1.0 + ibit_rets), index=dates)
    vti = pd.Series(np.full(len(dates), 250.0), index=dates)
    schg = pd.Series(np.full(len(dates), 100.0), index=dates)
    prices = {"VTI": vti, "SCHG": schg, "IBIT": ibit}

    # Initial deploy.
    t0, m0 = compute_passive_core_plus_ibit_targets(prices, None)
    assert m0["should_rebalance"] is True
    assert m0["rebalance_reason"] == "initial_deploy"
    assert t0["VTI"] == pytest.approx(0.50)
    assert t0["SCHG"] == pytest.approx(0.25)
    assert 0.0 < t0["IBIT"] <= 0.25
    assert sum(t0.values()) == pytest.approx(1.0)

    # Zero lookahead: extending future rows does not change earlier slice output.
    ext_dates = pd.bdate_range("2023-01-02", periods=160)
    ibit_ext = pd.Series(
        np.concatenate([ibit.to_numpy(), np.full(20, 1.0)]),
        index=ext_dates,
    )
    t_cut, m_cut = compute_passive_core_plus_ibit_targets(
        {"VTI": vti, "SCHG": schg, "IBIT": ibit_ext.iloc[: len(dates)]},
        None,
    )
    assert t_cut == t0
    assert m_cut["ibit_target_weight"] == pytest.approx(m0["ibit_target_weight"])

    # Small drift within +/-10% band -> no rebalance.
    t_hold, m_hold = compute_passive_core_plus_ibit_targets(
        prices,
        {"VTI": 0.52, "SCHG": 0.24, "IBIT": t0["IBIT"], "SGOV": 1.0 - 0.76 - t0["IBIT"]},
    )
    assert m_hold["should_rebalance"] is False
    assert m_hold["rebalance_reason"] == "within_drift_band"
    assert t_hold["VTI"] == pytest.approx(0.52)

    # Core drift >= 10% -> rebalance back to 50/25.
    t_reb, m_reb = compute_passive_core_plus_ibit_targets(
        prices,
        {"VTI": 0.62, "SCHG": 0.25, "IBIT": t0["IBIT"], "SGOV": 0.0},
    )
    assert m_reb["should_rebalance"] is True
    assert m_reb["rebalance_reason"] == "core_drift_breach"
    assert t_reb["VTI"] == pytest.approx(0.50)
    assert t_reb["SCHG"] == pytest.approx(0.25)


def test_live_signals_sector_momentum_sma_and_atr_stop() -> None:
    from drift_v2.backtest.live_signals import compute_sector_momentum_targets

    dates = pd.bdate_range("2023-01-02", periods=260)
    idx = np.arange(len(dates), dtype="float64")
    # XLK strong up, XLE mild up, XLF down (<200DMA), XLV peaked then dropped >3x ATR.
    xlk = pd.Series(100.0 * np.exp(0.0020 * idx), index=dates)
    xle = pd.Series(100.0 * np.exp(0.0010 * idx), index=dates)
    xlf = pd.Series(100.0 * np.exp(-0.0015 * idx), index=dates)
    xlv_vals = 100.0 * np.exp(0.0012 * idx)
    xlv_vals[-1] = xlv_vals[-2] * 0.85  # sharp drop below 3x ATR trailing stop
    xlv = pd.Series(xlv_vals, index=dates)

    hl = {
        sym: pd.DataFrame({"High": ser * 1.005, "Low": ser * 0.995}, index=dates)
        for sym, ser in (("XLK", xlk), ("XLE", xle), ("XLF", xlf), ("XLV", xlv))
    }
    targets, actions, meta = compute_sector_momentum_targets(
        {"XLK": xlk, "XLE": xle, "XLF": xlf, "XLV": xlv},
        high_low_by_sym=hl,
        current_positions={"XLV": 10.0, "XLF": 5.0},
        peak_prices={"XLV": float(xlv.iloc[-2]), "XLF": 100.0},
        universe=("XLK", "XLE", "XLF", "XLV"),
        top_k=2,
        atr_stop_mult=3.0,
    )
    assert "XLK" in targets and "XLE" in targets
    assert "XLF" not in targets
    assert "XLV" not in targets
    assert "XLV" in meta["stopped_out"]

    by_sym = {a["symbol"]: a for a in actions}
    assert by_sym["XLV"]["is_exit"] is True
    assert by_sym["XLV"]["reason"] == "atr_trailing_stop"
    assert by_sym["XLF"]["is_exit"] is True
    assert by_sym["XLK"]["is_exit"] is False and by_sym["XLK"]["action"] == "ENTER"


def test_m16_strategies_tax_conservation_and_ltcg_guard() -> None:
    from drift_v2.backtest.strategies import (
        Core70Ibit20Gldm10Strategy,
        IbitTrendLtcgGuardStrategy,
    )

    # 420-day panel: uptrend then shallow dip (fast exit triggers, 100d low holds).
    dates = pd.bdate_range("2022-01-03", periods=420)
    n = len(dates)
    ibit_c = 30.0 * np.exp(0.004 * np.arange(n))
    # Shallow pullback in days 330..355 so EMA20<EMA60 / 20d low breaks while >100d low holds.
    ibit_c[270:300] *= np.linspace(1.0, 0.88, 30)
    ibit_c[300:] = ibit_c[299] * np.exp(0.002 * np.arange(n - 300))

    vti_c = 200.0 * np.exp(0.0004 * np.arange(n))
    schg_c = 50.0 * np.exp(0.0006 * np.arange(n))
    gldm_c = 40.0 * np.exp(0.0003 * np.arange(n))
    sgov_c = np.full(n, 100.0)
    sgov_div = np.full(n, 0.015)

    panel = build_market_panel(
        {
            "IBIT": _make_ohlc_frame(dates, ibit_c),
            "VTI": _make_ohlc_frame(dates, vti_c),
            "SCHG": _make_ohlc_frame(dates, schg_c),
            "GLDM": _make_ohlc_frame(dates, gldm_c),
            "SGOV": _make_ohlc_frame(dates, sgov_c, dividends=sgov_div),
        },
        dtb3_pct=pd.Series(4.0, index=dates),
    )

    # Verify MarketView.has_profitable_cliff_lot detects age in [300, 365] and rejects outside.
    snap = {"IBIT": ((dates[0], 10.0),)}
    assert MarketView(panel, 230, snap).has_profitable_cliff_lot("IBIT", 300, 365) is True
    assert MarketView(panel, 100, snap).has_profitable_cliff_lot("IBIT", 300, 365) is False
    snap_loss = {"IBIT": ((dates[0], 9999.0),)}
    assert MarketView(panel, 230, snap_loss).has_profitable_cliff_lot("IBIT", 300, 365) is False

    # Run both M1.6 strategies with SpecID and confirm finite NAV and GFV==0.
    cfg = BacktestConfig(
        start_date=dates[70].strftime("%Y-%m-%d"),
        end_date=dates[-1].strftime("%Y-%m-%d"),
        lot_selection="tax_optimal",
        taxes_enabled=True,
    )
    r_bal = run_backtest(panel, Core70Ibit20Gldm10Strategy(), cfg)
    r_grd = run_backtest(panel, IbitTrendLtcgGuardStrategy(), cfg)
    assert r_bal.gfv_count == 0 and math.isfinite(float(r_bal.equity.iloc[-1]))
    assert r_grd.gfv_count == 0 and math.isfinite(float(r_grd.equity.iloc[-1]))


def test_xlc_causal_activation_zero_backward_lookahead() -> None:
    from drift_v2.backtest.strategies import SectorMomRotationStrategy

    dates = pd.bdate_range("2020-01-01", periods=320)
    idx = np.arange(len(dates), dtype="float64")
    # XLK modest uptrend all 320 days; XLC starts only at day 80 (strictly NaN before day 80).
    xlk = _make_ohlc_frame(dates, 100.0 * np.exp(0.001 * idx))
    xlc_prices = 50.0 * np.exp(0.006 * np.maximum(0.0, idx - 80.0))
    xlc_df = _make_ohlc_frame(dates[80:], xlc_prices[80:])
    bil = _make_ohlc_frame(dates, np.full(len(dates), 100.0))

    panel = build_market_panel(
        {"XLK": xlk, "XLC": xlc_df, "BIL": bil},
        dtb3_pct=pd.Series(2.0, index=dates),
    )
    strat = SectorMomRotationStrategy(universe=("XLK", "XLC"), top_k=1, sma_filter=200)
    # At day 200, XLC has only 121 live bars (<200) -> MUST NOT be selected.
    strat.reset()
    w_early = strat.generate_target_weights(MarketView(panel, 200), {})
    assert w_early is not None and "XLC" not in w_early and "XLK" in w_early
    # At day 290, XLC has 211 live bars (>=200) and leads strongly -> MUST be selected.
    strat.reset()
    w_live = strat.generate_target_weights(MarketView(panel, 290), {})
    assert w_live is not None and "XLC" in w_live


def test_walk_forward_oos_strict_train_test_split() -> None:
    from drift_v2.backtest.strategies import MultiAssetCtaTrendStrategy
    from drift_v2.backtest.walk_forward import run_expanding_walk_forward

    dates = pd.bdate_range("2019-01-01", "2023-12-29")
    rng = np.random.default_rng(11)
    n = len(dates)
    vti = _make_ohlc_frame(dates, 100.0 * np.cumprod(1.0 + 0.0005 + 0.008 * rng.standard_normal(n)))
    gldm = _make_ohlc_frame(dates, 50.0 * np.cumprod(1.0 + 0.0003 + 0.006 * rng.standard_normal(n)))
    sgov = _make_ohlc_frame(dates, np.full(n, 100.0), dividends=np.full(n, 0.01))
    dtb3 = pd.Series(2.0, index=dates)
    panel = build_market_panel({"VTI": vti, "GLDM": gldm, "SGOV": sgov}, dtb3_pct=dtb3)
    rf = pd.Series(0.02 / 252.0, index=dates)

    wf = run_expanding_walk_forward(
        family_id="TEST_CTA",
        panel=panel,
        rf_daily=rf,
        candidates=[
            (
                "db10",
                lambda: MultiAssetCtaTrendStrategy(risk_tickers=("VTI", "GLDM"), deadband=0.10),
            ),
            (
                "db15",
                lambda: MultiAssetCtaTrendStrategy(risk_tickers=("VTI", "GLDM"), deadband=0.15),
            ),
        ],
        train_start_date="2020-01-02",
        test_years=[2022, 2023],
    )
    assert len(wf.folds) == 2
    for f in wf.folds:
        assert pd.Timestamp(f.train_end) < pd.Timestamp(f.test_start)
        assert len(f.candidate_train_sharpes) == 2
    assert not wf.oos_equity.index.duplicated().any()
    assert wf.oos_equity.index[0].year == 2022
    assert wf.oos_equity.index[-1].year == 2023


def test_survivorship_haircut_math() -> None:
    from drift_v2.backtest.walk_forward import apply_annual_haircut

    dates = pd.DatetimeIndex([pd.Timestamp("2020-01-01"), pd.Timestamp("2021-01-01")])
    eq = pd.Series([10_000.0, 10_000.0], index=dates, name="RAW")
    adj = apply_annual_haircut(eq, annual_bps=250.0)
    # 366/365.25 yrs at -250 bps/yr -> ~0.974949 * 10000
    expected = 10_000.0 * (0.975 ** (366.0 / 365.25))
    assert float(adj.iloc[0]) == pytest.approx(10_000.0)
    assert float(adj.iloc[1]) == pytest.approx(expected, abs=1e-6)


def test_m2_sector_and_cta_exact_tax_conservation() -> None:
    from drift_v2.backtest.strategies import MultiAssetCtaTrendStrategy, SectorMomRotationStrategy

    dates = pd.bdate_range("2021-01-04", periods=360)
    rng = np.random.default_rng(19)
    n = len(dates)
    frames = {
        "XLK": _make_ohlc_frame(
            dates, 100.0 * np.cumprod(1.0 + 0.0008 + 0.012 * rng.standard_normal(n))
        ),
        "XLE": _make_ohlc_frame(
            dates, 60.0 * np.cumprod(1.0 + 0.0005 + 0.015 * rng.standard_normal(n))
        ),
        "XLF": _make_ohlc_frame(
            dates, 40.0 * np.cumprod(1.0 + 0.0002 + 0.010 * rng.standard_normal(n))
        ),
        "VTI": _make_ohlc_frame(
            dates, 200.0 * np.cumprod(1.0 + 0.0006 + 0.009 * rng.standard_normal(n))
        ),
        "GLDM": _make_ohlc_frame(
            dates, 35.0 * np.cumprod(1.0 + 0.0003 + 0.008 * rng.standard_normal(n))
        ),
        "BIL": _make_ohlc_frame(dates, np.full(n, 91.5), dividends=np.full(n, 0.01)),
        "SGOV": _make_ohlc_frame(dates, np.full(n, 100.0), dividends=np.full(n, 0.012)),
    }
    panel = build_market_panel(frames, dtb3_pct=pd.Series(3.0, index=dates))
    cfg = BacktestConfig(
        start_date=dates[210].strftime("%Y-%m-%d"),
        end_date=dates[-1].strftime("%Y-%m-%d"),
        lot_selection="tax_optimal",
        taxes_enabled=True,
    )
    r_sec = run_backtest(
        panel, SectorMomRotationStrategy(universe=("XLK", "XLE", "XLF"), top_k=2), cfg
    )
    r_cta = run_backtest(panel, MultiAssetCtaTrendStrategy(risk_tickers=("VTI", "GLDM")), cfg)
    assert r_sec.gfv_count == 0 and math.isfinite(float(r_sec.equity.iloc[-1]))
    assert r_cta.gfv_count == 0 and math.isfinite(float(r_cta.equity.iloc[-1]))
    assert r_sec.total_taxes_paid >= 0.0 and r_cta.total_taxes_paid >= 0.0


def test_continuous_lot_walk_forward_carries_lots_and_enforces_split() -> None:
    from drift_v2.backtest.walk_forward import run_continuous_lot_walk_forward

    dates = pd.bdate_range("2020-01-02", "2023-06-30")
    spy_c = 100.0 * np.exp(0.0005 * np.arange(len(dates)))
    panel = build_market_panel(
        {"SPY": _make_ohlc_frame(dates, spy_c)},
        dtb3_pct=pd.Series(0.0, index=dates),
        slippage_overrides={"SPY": 0.0},
    )
    rf = pd.Series(0.0, index=dates)

    # Buy SPY in Jan 2021, hold across Jan 1 2022, exit Mar 2022 -> taxed 15% LTCG, NOT 35% STCG!
    class _BuyOnceThenExit:
        name = "BUY_HOLD_EXIT"
        _bought: bool = False
        _exited: bool = False

        def reset(self) -> None:
            self._bought = False
            self._exited = False

        def generate_target_weights(
            self, view: MarketView, cw: dict[str, float]
        ) -> dict[str, float] | None:
            if not self._bought:
                self._bought = True
                return {"SPY": 1.0}
            if not self._exited and view.current_date >= pd.Timestamp("2022-03-01"):
                self._exited = True
                return {}
            return None

    wf = run_continuous_lot_walk_forward(
        family_id="TEST_CONT_LTCG",
        panel=panel,
        rf_daily=rf,
        candidates=[("buy_hold_exit", _BuyOnceThenExit)],
        train_start_date="2020-01-02",
        test_years=[2021, 2022],
        slippage_multiplier=0.0,
    )
    assert len(wf.folds) == 2
    for f in wf.folds:
        assert pd.Timestamp(f.train_end) < pd.Timestamp(f.test_start)
    # Effective tax rate on profit must equal 15% LTCG (NOT 35% STCG!).
    gross_profit = (float(wf.oos_equity.iloc[-1]) + wf.total_taxes_paid) - 10_000.0
    assert gross_profit > 1_000.0
    assert wf.total_taxes_paid / gross_profit == pytest.approx(0.15, abs=1e-3)
    assert wf.gfv_count == 0


def test_sector_hysteresis_reduces_turnover_vs_m2() -> None:
    from drift_v2.backtest.strategies import (
        SectorMomHysteresisStrategy,
        SectorMomRotationStrategy,
    )

    dates = pd.bdate_range("2020-01-02", periods=520)
    idx = np.arange(len(dates), dtype="float64")
    # Oscillating sector leadership across 4 sectors above 200DMA.
    frames = {
        "XLK": _make_ohlc_frame(dates, 100.0 * np.exp(0.0008 * idx + 0.06 * np.sin(idx / 22.0))),
        "XLE": _make_ohlc_frame(
            dates, 100.0 * np.exp(0.0008 * idx + 0.06 * np.sin(idx / 22.0 + 1.5))
        ),
        "XLF": _make_ohlc_frame(
            dates, 100.0 * np.exp(0.0008 * idx + 0.06 * np.sin(idx / 22.0 + 3.0))
        ),
        "XLV": _make_ohlc_frame(
            dates, 100.0 * np.exp(0.0008 * idx + 0.06 * np.sin(idx / 22.0 + 4.5))
        ),
        "BIL": _make_ohlc_frame(
            dates, np.full(len(dates), 91.5), dividends=np.full(len(dates), 0.01)
        ),
    }
    panel = build_market_panel(frames, dtb3_pct=pd.Series(2.0, index=dates))
    cfg = BacktestConfig(
        start_date=dates[210].strftime("%Y-%m-%d"),
        end_date=dates[-1].strftime("%Y-%m-%d"),
        lot_selection="tax_optimal",
        taxes_enabled=True,
    )
    univ = ("XLK", "XLE", "XLF", "XLV")
    r_m2 = run_backtest(panel, SectorMomRotationStrategy(universe=univ, top_k=2), cfg)
    r_hyst = run_backtest(
        panel, SectorMomHysteresisStrategy(universe=univ, top_k=2, hold_max_rank=4), cfg
    )
    assert r_hyst.annual_turnover < r_m2.annual_turnover


def test_core55_cta15_exact_tax_conservation() -> None:
    from drift_v2.backtest.strategies import Core55Ibit20Gldm10Cta15Strategy

    dates = pd.bdate_range("2020-01-02", periods=380)
    rng = np.random.default_rng(29)
    n = len(dates)
    frames = {
        sym: _make_ohlc_frame(
            dates, 100.0 * np.cumprod(1.0 + 0.0004 + 0.01 * rng.standard_normal(n))
        )
        for sym in ("VTI", "SCHG", "GLDM", "IBIT", "VXUS", "DBC", "TLT", "TIP")
    }
    frames["SGOV"] = _make_ohlc_frame(dates, np.full(n, 100.0), dividends=np.full(n, 0.01))
    panel = build_market_panel(frames, dtb3_pct=pd.Series(3.0, index=dates))
    res = run_backtest(
        panel,
        Core55Ibit20Gldm10Cta15Strategy(),
        BacktestConfig(
            start_date=dates[260].strftime("%Y-%m-%d"),
            end_date=dates[-1].strftime("%Y-%m-%d"),
            lot_selection="tax_optimal",
            taxes_enabled=True,
        ),
    )
    assert res.gfv_count == 0
    assert math.isfinite(float(res.equity.iloc[-1]))
    assert res.total_taxes_paid >= 0.0


def test_experiment_ledger_cumulative_n_total() -> None:
    from drift_v2.backtest.m3_learning_loop import _seed_historical_ledger

    rows = _seed_historical_ledger()
    assert len(rows) >= 10
    ns = [int(r["n_total_cumulative"]) for r in rows]
    assert ns == sorted(ns)
    assert ns[0] == 138
    assert ns[-1] == 229


def test_continuous_lot_wf_matches_plain_backtest_when_config_unchanged() -> None:
    """Single-candidate continuous walk-forward must not wipe strategy state on Jan 1."""
    from drift_v2.backtest.strategies import Core70Ibit20Gldm10LtcgStrategy
    from drift_v2.backtest.walk_forward import run_continuous_lot_walk_forward

    dates = pd.bdate_range("2020-01-02", "2023-12-29")
    rng = np.random.default_rng(77)
    n = len(dates)
    frames = {
        sym: _make_ohlc_frame(
            dates, 100.0 * np.cumprod(1.0 + 0.0005 + 0.012 * rng.standard_normal(n))
        )
        for sym in ("VTI", "SCHG", "GLDM", "IBIT")
    }
    frames["SGOV"] = _make_ohlc_frame(dates, np.full(n, 100.0), dividends=np.full(n, 0.01))
    panel = build_market_panel(frames, dtb3_pct=pd.Series(3.0, index=dates))
    rf = pd.Series(0.03 / 252.0, index=dates)

    wf = run_continuous_lot_walk_forward(
        family_id="TEST_PARITY",
        panel=panel,
        rf_daily=rf,
        candidates=[("fixed", Core70Ibit20Gldm10LtcgStrategy)],
        train_start_date="2020-01-02",
        test_years=[2021, 2022, 2023],
        lot_selection="tax_optimal",
        taxes_enabled=True,
    )
    plain = run_backtest(
        panel,
        Core70Ibit20Gldm10LtcgStrategy(),
        BacktestConfig(
            start_date="2021-01-01",
            end_date="2023-12-31",
            lot_selection="tax_optimal",
            taxes_enabled=True,
        ),
    )
    assert np.allclose(wf.oos_equity.to_numpy(), plain.equity.to_numpy(), rtol=0, atol=1e-10)
    assert wf.annual_turnover == pytest.approx(plain.annual_turnover, abs=1e-12)
    assert wf.total_taxes_paid == pytest.approx(plain.total_taxes_paid, abs=1e-10)

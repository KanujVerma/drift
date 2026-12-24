"""Rule-based tournament strategies with strict causal MarketView access."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from drift_v2.backtest.engine import MarketView


def _valid_tail(arr: np.ndarray) -> np.ndarray:
    """Return contiguous finite suffix (handles tickers launched mid-panel)."""
    valid = np.isfinite(arr) & (arr > 0.0)
    if not valid.any():
        return np.empty(0, dtype="float64")
    if valid.all():
        return arr
    # Find last non-valid index and take everything after it.
    bad_idx = np.where(~valid)[0]
    return arr[int(bad_idx[-1]) + 1 :]


def _realized_vol(prices: np.ndarray, window: int, ann_factor: float = 252.0) -> float:
    if len(prices) < window + 1 or window < 2:
        return float("nan")
    sub = prices[-(window + 1) :]
    rets = sub[1:] / sub[:-1] - 1.0
    rets = rets[np.isfinite(rets)]
    if len(rets) < max(2, window // 2):
        return float("nan")
    std = float(np.std(rets, ddof=1))
    return std * math.sqrt(ann_factor)


def _ema_last(values: np.ndarray, span: int) -> float:
    if len(prices := values) < span:
        return float("nan")
    # Limit lookback tail for speed while keeping <1e-5 EMA tail truncation error.
    tail_len = min(len(prices), max(span * 5, 120))
    sub = prices[-tail_len:]
    alpha = 2.0 / (float(span) + 1.0)
    ema = float(sub[0])
    for v in sub[1:]:
        ema = alpha * float(v) + (1.0 - alpha) * ema
    return ema


def _wilder_rsi(closes: np.ndarray, period: int = 2) -> float:
    if len(closes) < period + 2:
        return float("nan")
    tail_len = min(len(closes), max(period * 20, 60))
    sub = closes[-tail_len:]
    deltas = np.diff(sub)
    gains = np.maximum(deltas, 0.0)
    losses = np.maximum(-deltas, 0.0)
    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + float(gains[i])) / period
        avg_loss = (avg_loss * (period - 1) + float(losses[i])) / period
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


@dataclass
class BuyAndHoldBenchmark:
    """100% single-ticker buy-and-hold benchmark with dividend reinvestment."""

    name: str = "BM_SPY"
    ticker: str = "SPY"
    cash_reinvest_threshold: float = 0.005

    def reset(self) -> None:
        return None

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        if not view.has_ticker(self.ticker):
            return None

        tail = _valid_tail(view.close(self.ticker))
        if len(tail) == 0:
            return None

        cur_w = current_weights.get(self.ticker, 0.0)
        if cur_w < 1.0 - self.cash_reinvest_threshold:
            return {self.ticker: 1.0}
        return None


@dataclass
class RebalancedBenchmark:
    """Static-weight quarterly-rebalanced benchmark with deadband (e.g. 60/40)."""

    name: str = "BM_60_40"
    target_weights: dict[str, float] = field(default_factory=lambda: {"SPY": 0.60, "IEF": 0.40})
    deadband: float = 0.05
    _initialized: bool = False

    def reset(self) -> None:
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        if not all(
            view.has_ticker(s) and len(_valid_tail(view.close(s))) > 0 for s in self.target_weights
        ):
            return None

        if not self._initialized:
            self._initialized = True
            return dict(self.target_weights)
        if not view.is_quarter_end():
            return None

        max_drift = max(
            abs(current_weights.get(s, 0.0) - w) for s, w in self.target_weights.items()
        )
        if max_drift >= self.deadband:
            return dict(self.target_weights)
        return None


@dataclass
class DriftingBuyAndHoldBenchmark:
    """Initial fixed-weight split (e.g. 50/50 SPY/QQQ) that drifts naturally."""

    name: str = "BM_50_50_SPY_QQQ"
    initial_weights: dict[str, float] = field(default_factory=lambda: {"SPY": 0.50, "QQQ": 0.50})
    cash_reinvest_threshold: float = 0.005
    _initialized: bool = False

    def reset(self) -> None:
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        if not self._initialized:
            if not all(
                view.has_ticker(s) and len(_valid_tail(view.close(s))) > 0
                for s in self.initial_weights
            ):
                return None

            self._initialized = True
            return dict(self.initial_weights)
        invested = sum(current_weights.get(s, 0.0) for s in self.initial_weights)
        if invested > 0.0 and (1.0 - invested) >= self.cash_reinvest_threshold:
            # Reinvest accumulated dividends pro-rata into existing drifted weights.
            return {s: current_weights.get(s, 0.0) / invested for s in self.initial_weights}
        return None


@dataclass
class Core1xTrendStrategy:
    """Continuous multi-horizon excess trend + inverse-vol weighting + SGOV cash sweep."""

    name: str = "CORE_1X_TREND"
    risk_tickers: tuple[str, ...] = ("VTI", "VXUS", "GLD")
    cash_proxy: str = "SGOV"
    horizons: tuple[int, ...] = (63, 126, 252)
    vol_lookback: int = 20
    ramp_z: float = 2.0
    deadband: float = 0.07
    _last_targets: dict[str, float] = field(default_factory=dict)

    def reset(self) -> None:
        self._last_targets = {}

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        tb_tr = (
            _valid_tail(view.tr(self.cash_proxy))
            if view.has_ticker(self.cash_proxy)
            else np.empty(0)
        )
        if len(tb_tr) < max(self.horizons) + 1:
            return (
                {self.cash_proxy: 1.0} if current_weights.get(self.cash_proxy, 0.0) < 0.99 else None
            )

        signals: dict[str, float] = {}
        inv_vols: dict[str, float] = {}
        for sym in self.risk_tickers:
            if not view.has_ticker(sym):
                continue
            tr = _valid_tail(view.tr(sym))
            if len(tr) < max(self.horizons) + 1:
                continue
            vol_fast = _realized_vol(tr, self.vol_lookback, ann_factor=252.0)
            if not math.isfinite(vol_fast) or vol_fast <= 1e-4:
                continue

            h_scores: list[float] = []
            for h in self.horizons:
                asset_ret = float(tr[-1] / tr[-(h + 1)] - 1.0)
                tb_ret = float(tb_tr[-1] / tb_tr[-(h + 1)] - 1.0)
                excess = asset_ret - tb_ret
                sigma_h = _realized_vol(tr, h, ann_factor=float(h))
                if not math.isfinite(sigma_h) or sigma_h <= 1e-4:
                    score = 1.0 if excess > 0.0 else 0.0
                else:
                    z = excess / sigma_h
                    score = max(0.0, min(1.0, 0.5 + z / self.ramp_z))
                h_scores.append(score)
            signals[sym] = float(np.mean(h_scores))
            inv_vols[sym] = 1.0 / vol_fast

        if not inv_vols:
            return {self.cash_proxy: 1.0}

        total_iv = sum(inv_vols.values())
        raw_targets: dict[str, float] = {}
        risk_sum = 0.0
        for sym, iv in inv_vols.items():
            w = (iv / total_iv) * signals[sym]
            if w > 1e-4:
                raw_targets[sym] = w
                risk_sum += w
        cash_w = max(0.0, 1.0 - risk_sum)
        if cash_w > 1e-4:
            raw_targets[self.cash_proxy] = cash_w

        if not self._last_targets:
            self._last_targets = dict(raw_targets)
            return raw_targets

        # Rebalance only if any active risk asset breaches the deadband or exits to zero.
        all_syms = set(self.risk_tickers) | {self.cash_proxy}
        breach = False
        for sym in all_syms:
            tgt_w = raw_targets.get(sym, 0.0)
            cur_w = current_weights.get(sym, 0.0)
            if (tgt_w == 0.0 and cur_w > 0.01) or (abs(tgt_w - cur_w) >= self.deadband):
                breach = True
                break
        if breach:
            self._last_targets = dict(raw_targets)
            return raw_targets
        return None


@dataclass
class Core2xVolTrendStrategy:
    """Trend + realized-vol hysteresis switching 2x (SSO/QLD) <-> 1x (SPY/QQQ) <-> cash."""

    name: str = "CORE_2X_VOL_TREND"
    pairs: tuple[tuple[str, str], ...] = (("SPY", "SSO"), ("QQQ", "QLD"))
    cash_proxy: str = "SGOV"
    sma_period: int = 200
    trend_band: float = 0.01
    vol_fast: int = 5
    vol_slow: int = 20
    vol_enter_2x: float = 0.18
    vol_stepdown_1x: float = 0.22
    vol_exit_cash: float = 0.28
    vol_reenter_1x: float = 0.24
    _trend_on: dict[str, bool] = field(default_factory=dict)
    _mode: dict[str, int] = field(default_factory=dict)  # 0=cash, 1=1x, 2=2x

    def reset(self) -> None:
        self._trend_on = {}
        self._mode = {}

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        if not self.pairs:
            return None

        sleeve_w = 1.0 / float(len(self.pairs))
        targets: dict[str, float] = {}
        cash_w = 0.0
        state_changed = False

        for sym_1x, sym_2x in self.pairs:
            if not view.has_ticker(sym_1x) or not view.has_ticker(sym_2x):
                cash_w += sleeve_w
                continue
            tr_1x = _valid_tail(view.tr(sym_1x))
            tr_2x_len = len(_valid_tail(view.tr(sym_2x)))
            need = max(self.sma_period, self.vol_slow + 1, self.vol_fast + 1)
            if len(tr_1x) < need or tr_2x_len < 2:
                cash_w += sleeve_w
                continue

            sma = float(np.mean(tr_1x[-self.sma_period :]))
            px = float(tr_1x[-1])
            prev_trend = self._trend_on.get(sym_1x, False)
            if px > sma * (1.0 + self.trend_band):
                trend = True
            elif px < sma * (1.0 - self.trend_band):
                trend = False
            else:
                trend = prev_trend
            self._trend_on[sym_1x] = trend

            v_f = _realized_vol(tr_1x, self.vol_fast, ann_factor=252.0)
            v_s = _realized_vol(tr_1x, self.vol_slow, ann_factor=252.0)
            rvol = max(v_f, v_s) if (math.isfinite(v_f) and math.isfinite(v_s)) else 1.0

            prev_mode = self._mode.get(sym_1x, -1)
            cur_mode = 0 if prev_mode < 0 else prev_mode
            if not trend:
                new_mode = 0
            elif cur_mode == 0:
                if rvol < self.vol_enter_2x:
                    new_mode = 2
                elif rvol < self.vol_reenter_1x:
                    new_mode = 1
                else:
                    new_mode = 0
            elif cur_mode == 1:
                if rvol < self.vol_enter_2x:
                    new_mode = 2
                elif rvol > self.vol_exit_cash:
                    new_mode = 0
                else:
                    new_mode = 1
            else:  # cur_mode == 2
                if rvol > self.vol_exit_cash:
                    new_mode = 0
                elif rvol > self.vol_stepdown_1x:
                    new_mode = 1
                else:
                    new_mode = 2

            if new_mode != prev_mode:
                state_changed = True
            self._mode[sym_1x] = new_mode

            if new_mode == 2:
                targets[sym_2x] = targets.get(sym_2x, 0.0) + sleeve_w
            elif new_mode == 1:
                targets[sym_1x] = targets.get(sym_1x, 0.0) + sleeve_w
            else:
                cash_w += sleeve_w

        if cash_w > 1e-6:
            targets[self.cash_proxy] = targets.get(self.cash_proxy, 0.0) + cash_w

        if state_changed:
            return targets
        # Also reinvest dividends or restore if initial deployment missed a leg.
        invested = sum(current_weights.values())
        if invested < 0.98:
            return targets
        return None


@dataclass
class CryptoTrendStrategy:
    """Dual EMA(20/60) + Donchian(60/20) trend with realized-vol targeting on crypto."""

    name: str = "CRYPTO_TREND_IBIT"
    tickers: tuple[str, ...] = ("IBIT",)
    cash_proxy: str | None = "SGOV"
    ema_fast: int = 20
    ema_slow: int = 60
    donchian_entry: int = 60
    donchian_exit: int = 20
    vol_lookback: int = 20
    target_vol: float = 0.40
    ann_factor: float = 252.0
    deadband: float = 0.05
    _don_state: dict[str, bool] = field(default_factory=dict)
    _initialized: bool = False

    def reset(self) -> None:
        self._don_state = {}
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        n_assets = len(self.tickers)
        if n_assets == 0:
            return None

        slot = 1.0 / float(n_assets)
        targets: dict[str, float] = {}
        total_risk = 0.0

        for sym in self.tickers:
            if not view.has_ticker(sym):
                continue
            closes = _valid_tail(view.close(sym))
            highs = _valid_tail(view.high(sym))
            lows = _valid_tail(view.low(sym))
            min_len = max(self.ema_slow, self.donchian_entry + 1, self.vol_lookback + 1)
            if len(closes) < min_len or len(highs) < min_len or len(lows) < min_len:
                continue

            ef = _ema_last(closes, self.ema_fast)
            es = _ema_last(closes, self.ema_slow)
            ema_sig = 1.0 if (math.isfinite(ef) and math.isfinite(es) and ef > es) else 0.0

            prev_don = self._don_state.get(sym, False)
            cur_c = float(closes[-1])
            entry_hi = float(np.max(highs[-(self.donchian_entry + 1) : -1]))
            exit_lo = float(np.min(lows[-(self.donchian_exit + 1) : -1]))
            if cur_c >= entry_hi:
                don_on = True
            elif cur_c <= exit_lo:
                don_on = False
            else:
                don_on = prev_don
            self._don_state[sym] = don_on
            don_sig = 1.0 if don_on else 0.0

            trend_sig = 0.5 * ema_sig + 0.5 * don_sig
            rvol = _realized_vol(closes, self.vol_lookback, ann_factor=self.ann_factor)
            vol_mult = (
                min(1.0, self.target_vol / rvol) if (math.isfinite(rvol) and rvol > 1e-4) else 0.0
            )

            w = slot * trend_sig * vol_mult
            if w > 1e-4:
                targets[sym] = w
                total_risk += w

        if self.cash_proxy is not None:
            cash_w = max(0.0, 1.0 - total_risk)
            if cash_w > 1e-4:
                targets[self.cash_proxy] = cash_w

        if not self._initialized:
            self._initialized = True
            return targets

        all_syms = set(self.tickers) | ({self.cash_proxy} if self.cash_proxy else set())
        for sym in all_syms:
            tw = targets.get(sym, 0.0)
            cw = current_weights.get(sym, 0.0)
            if (tw == 0.0 and cw > 0.005) or abs(tw - cw) >= self.deadband:
                return targets
        return None


@dataclass
class ShortTermMeanRevStrategy:
    """Connors RSI-2 < 10 + IBS < 0.20 above 200DMA; exit Close > 5DMA (settled cash only)."""

    name: str = "SHORT_TERM_MEANREV"
    tickers: tuple[str, ...] = ("SPY", "QQQ", "IWM")
    rsi_period: int = 2
    rsi_entry: float = 10.0
    ibs_entry: float = 0.20
    trend_sma: int = 200
    exit_sma: int = 5
    _in_trade: dict[str, bool] = field(default_factory=dict)

    def reset(self) -> None:
        self._in_trade = {}

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        slot = 1.0 / float(len(self.tickers))
        changed = False
        targets: dict[str, float] = {}

        for sym in self.tickers:
            if not view.has_ticker(sym):
                continue
            closes = _valid_tail(view.close(sym))
            highs = _valid_tail(view.high(sym))
            lows = _valid_tail(view.low(sym))
            need = max(self.trend_sma, self.exit_sma, self.rsi_period + 3)
            if len(closes) < need or len(highs) < 2 or len(lows) < 2:
                continue

            cur_c = float(closes[-1])
            cur_h = float(highs[-1])
            cur_l = float(lows[-1])
            sma_long = float(np.mean(closes[-self.trend_sma :]))
            sma_exit = float(np.mean(closes[-self.exit_sma :]))
            rng = cur_h - cur_l
            ibs = (cur_c - cur_l) / rng if rng > 1e-12 else 0.5
            rsi = _wilder_rsi(closes, self.rsi_period)

            was_in = self._in_trade.get(sym, False)
            now_in = was_in
            if was_in:
                if cur_c > sma_exit:
                    now_in = False
            else:
                if (
                    cur_c > sma_long
                    and math.isfinite(rsi)
                    and rsi < self.rsi_entry
                    and ibs < self.ibs_entry
                ):
                    now_in = True

            if now_in != was_in:
                changed = True
            self._in_trade[sym] = now_in
            if now_in:
                targets[sym] = slot

        return targets if changed else None


@dataclass
class CombinedDisjointBlendStrategy:
    """Static quarterly inverse-vol blend of disjoint-ticker sleeves (zero overlap!).

    Disjoint ticker partition:
    - Core 1x: VTI, VXUS, GLDM, SGOV
    - Core 2x: SSO, QLD, SPLG, QQQM, BIL
    - Crypto:  IBIT (and optionally ETHA), idle cash kept as cash
    """

    name: str = "COMBINED_DISJOINT_BLEND"
    include_crypto: bool = True
    crypto_tickers: tuple[str, ...] = ("IBIT", "ETHA")
    vol_lookback: int = 60
    deadband: float = 0.04
    _core1x: Core1xTrendStrategy = field(init=False)
    _core2x: Core2xVolTrendStrategy = field(init=False)
    _crypto: CryptoTrendStrategy | None = field(init=False)
    _sleeve_weights: dict[str, float] = field(default_factory=dict)
    _prev_sleeve_targets: dict[str, dict[str, float]] = field(default_factory=dict)
    _prev_prices: dict[str, float] = field(default_factory=dict)
    _sleeve_rets: dict[str, list[float]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._core1x = Core1xTrendStrategy(
            name="_sub_core1x",
            risk_tickers=("VTI", "VXUS", "GLDM"),
            cash_proxy="SGOV",
            deadband=0.07,
        )
        self._core2x = Core2xVolTrendStrategy(
            name="_sub_core2x",
            pairs=(("SPLG", "SSO"), ("QQQM", "QLD")),
            cash_proxy="BIL",
        )
        self._crypto = (
            CryptoTrendStrategy(
                name="_sub_crypto",
                tickers=self.crypto_tickers,
                cash_proxy=None,
                deadband=0.05,
            )
            if self.include_crypto
            else None
        )
        self.reset()

    def reset(self) -> None:
        self._core1x.reset()
        self._core2x.reset()
        if self._crypto is not None:
            self._crypto.reset()
        base_sleeves = ["core1x", "core2x"] + (["crypto"] if self.include_crypto else [])
        eq = 1.0 / float(len(base_sleeves))
        self._sleeve_weights = {s: eq for s in base_sleeves}
        self._prev_sleeve_targets = {s: {} for s in base_sleeves}
        self._prev_prices = {}
        self._sleeve_rets = {s: [] for s in base_sleeves}

    def _update_causal_sleeve_returns(self, view: MarketView) -> None:
        for s_name, prev_t in self._prev_sleeve_targets.items():
            if not prev_t:
                continue
            r_day = 0.0
            for sym, wt in prev_t.items():
                if not view.has_ticker(sym):
                    continue
                prev_px = self._prev_prices.get(sym)
                tr = view.tr(sym)
                cur_px = float(tr[-1])
                if prev_px is not None and prev_px > 0.0 and math.isfinite(cur_px) and cur_px > 0.0:
                    r_day += wt * (cur_px / prev_px - 1.0)
            self._sleeve_rets[s_name].append(r_day)

        for s_name in self._sleeve_rets:
            for sym in self._prev_sleeve_targets.get(s_name, {}):
                if view.has_ticker(sym):
                    tr = view.tr(sym)
                    px = float(tr[-1])
                    if math.isfinite(px) and px > 0.0:
                        self._prev_prices[sym] = px

    def _maybe_update_blend_weights(self, view: MarketView) -> bool:
        if not view.is_quarter_end():
            return False
        inv_vols: dict[str, float] = {}
        for s_name, rets in self._sleeve_rets.items():
            if len(rets) < self.vol_lookback:
                return False
            sub = np.asarray(rets[-self.vol_lookback :], dtype="float64")
            vol = float(np.std(sub, ddof=1) * math.sqrt(252.0))
            if not math.isfinite(vol) or vol <= 1e-4:
                return False
            inv_vols[s_name] = 1.0 / vol
        total = sum(inv_vols.values())
        if total <= 0.0:
            return False
        self._sleeve_weights = {s: v / total for s, v in inv_vols.items()}
        return True

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        self._update_causal_sleeve_returns(view)
        reweighted = self._maybe_update_blend_weights(view)

        sub_changed = False
        sub_outputs: list[tuple[str, dict[str, float] | None]] = [
            (
                "core1x",
                self._core1x.generate_target_weights(view, self._prev_sleeve_targets["core1x"]),
            ),
            (
                "core2x",
                self._core2x.generate_target_weights(view, self._prev_sleeve_targets["core2x"]),
            ),
        ]
        if self._crypto is not None:
            sub_outputs.append(
                (
                    "crypto",
                    self._crypto.generate_target_weights(view, self._prev_sleeve_targets["crypto"]),
                )
            )

        for s_name, out in sub_outputs:
            if out is not None:
                self._prev_sleeve_targets[s_name] = dict(out)
                sub_changed = True
                for sym in out:
                    if view.has_ticker(sym):
                        px = float(view.tr(sym)[-1])
                        if math.isfinite(px) and px > 0.0:
                            self._prev_prices[sym] = px

        if not sub_changed and not reweighted:
            return None

        combined: dict[str, float] = {}
        for s_name, sw in self._sleeve_weights.items():
            for sym, wt in self._prev_sleeve_targets.get(s_name, {}).items():
                val = sw * wt
                if val > 1e-5:
                    combined[sym] = combined.get(sym, 0.0) + val

        # Skip tiny noisy updates unless a ticker exited completely.
        all_syms = set(combined.keys()) | set(current_weights.keys())
        if any(
            (combined.get(s, 0.0) == 0.0 and current_weights.get(s, 0.0) > 0.01)
            or abs(combined.get(s, 0.0) - current_weights.get(s, 0.0)) >= self.deadband
            for s in all_syms
        ):
            return combined
        return None


@dataclass
class Core2xSlowWeeklyStrategy:
    """Weekly (Friday close) 2x trend + slow 20d vol hysteresis (cuts daily whipsaw)."""

    name: str = "CORE_2X_SLOW_WEEKLY"
    pairs: tuple[tuple[str, str], ...] = (("SPY", "SSO"), ("QQQ", "QLD"))
    cash_proxy: str = "SGOV"
    sma_period: int = 200
    trend_band: float = 0.01
    vol_lookback: int = 20
    vol_enter_2x: float = 0.18
    vol_stepdown_1x: float = 0.22
    vol_exit_cash: float = 0.28
    vol_reenter_1x: float = 0.24
    _inner: Core2xVolTrendStrategy = field(init=False)
    _initialized: bool = False

    def __post_init__(self) -> None:
        self._inner = Core2xVolTrendStrategy(
            name=self.name,
            pairs=self.pairs,
            cash_proxy=self.cash_proxy,
            sma_period=self.sma_period,
            trend_band=self.trend_band,
            vol_fast=self.vol_lookback,
            vol_slow=self.vol_lookback,
            vol_enter_2x=self.vol_enter_2x,
            vol_stepdown_1x=self.vol_stepdown_1x,
            vol_exit_cash=self.vol_exit_cash,
            vol_reenter_1x=self.vol_reenter_1x,
        )

    def reset(self) -> None:
        self._inner.reset()
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        if self._initialized and not view.is_week_end():
            return None

        self._initialized = True
        return self._inner.generate_target_weights(view, current_weights)


@dataclass
class TaxSmartCore1xStrategy:
    """Monthly-only, +/-15% deadband low-turnover 1x multi-horizon trend (VTI/VXUS/GLDM/SGOV)."""

    name: str = "TAX_SMART_CORE_1X"
    risk_tickers: tuple[str, ...] = ("VTI", "VXUS", "GLDM")
    cash_proxy: str = "SGOV"
    horizons: tuple[int, ...] = (63, 126, 252)
    vol_lookback: int = 20
    ramp_z: float = 2.0
    deadband: float = 0.15
    _inner: Core1xTrendStrategy = field(init=False)
    _initialized: bool = False

    def __post_init__(self) -> None:
        self._inner = Core1xTrendStrategy(
            name=self.name,
            risk_tickers=self.risk_tickers,
            cash_proxy=self.cash_proxy,
            horizons=self.horizons,
            vol_lookback=self.vol_lookback,
            ramp_z=self.ramp_z,
            deadband=self.deadband,
        )

    def reset(self) -> None:
        self._inner.reset()
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        if self._initialized and not view.is_month_end():
            return None

        self._initialized = True
        return self._inner.generate_target_weights(view, current_weights)


@dataclass
class PassiveCorePlusIbitStrategy:
    """Zero-turnover Roth-safe core (VTI/SCHG) + vol-capped IBIT trend sleeve (SGOV cash).

    Core tickers (VTI/SCHG) only rebalance when core-sleeve drift breaches
    ``sleeve_deadband`` (default +/-10%), isolating them from IBIT trend toggles.
    """

    name: str = "PASSIVE_CORE_PLUS_IBIT_25"
    vti_weight: float = 0.50
    schg_weight: float = 0.25
    ibit_sleeve_weight: float = 0.25
    ibit_ticker: str = "IBIT"
    cash_proxy: str = "SGOV"
    ema_fast: int = 20
    ema_slow: int = 60
    donchian_entry: int = 60
    donchian_exit: int = 20
    vol_lookback: int = 20
    target_vol: float = 0.25
    sleeve_deadband: float = 0.10
    ibit_deadband: float = 0.05
    _crypto: CryptoTrendStrategy = field(init=False)
    _initialized: bool = False

    def __post_init__(self) -> None:
        self._crypto = CryptoTrendStrategy(
            name="_sub_ibit",
            tickers=(self.ibit_ticker,),
            cash_proxy=self.cash_proxy,
            ema_fast=self.ema_fast,
            ema_slow=self.ema_slow,
            donchian_entry=self.donchian_entry,
            donchian_exit=self.donchian_exit,
            vol_lookback=self.vol_lookback,
            target_vol=self.target_vol,
            deadband=0.0,
        )

    def reset(self) -> None:
        self._crypto.reset()
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        if not (view.has_ticker("VTI") and view.has_ticker("SCHG")):
            return None

        if len(_valid_tail(view.close("VTI"))) == 0 or len(_valid_tail(view.close("SCHG"))) == 0:
            return None

        sub_out = self._crypto.generate_target_weights(view, {}) or {self.cash_proxy: 1.0}
        ibit_frac = float(sub_out.get(self.ibit_ticker, 0.0))
        tgt_ibit = self.ibit_sleeve_weight * ibit_frac
        core_tgt = self.vti_weight + self.schg_weight

        if not self._initialized:
            self._initialized = True
            targets: dict[str, float] = {
                "VTI": self.vti_weight,
                "SCHG": self.schg_weight,
            }
            if tgt_ibit > 1e-4:
                targets[self.ibit_ticker] = tgt_ibit
            tgt_cash = max(0.0, 1.0 - core_tgt - tgt_ibit)
            if tgt_cash > 1e-4:
                targets[self.cash_proxy] = tgt_cash
            return targets

        cur_vti = current_weights.get("VTI", 0.0)
        cur_schg = current_weights.get("SCHG", 0.0)
        cur_ibit = current_weights.get(self.ibit_ticker, 0.0)
        cur_core = cur_vti + cur_schg

        core_drift = max(
            abs(cur_core - core_tgt),
            abs(cur_vti - self.vti_weight),
            abs(cur_schg - self.schg_weight),
        )
        if core_drift >= self.sleeve_deadband:
            targets = {"VTI": self.vti_weight, "SCHG": self.schg_weight}
            if tgt_ibit > 1e-4:
                targets[self.ibit_ticker] = tgt_ibit
            tgt_cash = max(0.0, 1.0 - core_tgt - tgt_ibit)
            if tgt_cash > 1e-4:
                targets[self.cash_proxy] = tgt_cash
            return targets

        # Keep VTI and SCHG completely untouched when only the IBIT/SGOV sleeve updates.
        ibit_changed = (tgt_ibit == 0.0 and cur_ibit > 0.005) or (
            abs(tgt_ibit - cur_ibit) >= self.ibit_deadband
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
                targets[self.ibit_ticker] = clamped_ibit
            rem_cash = max(0.0, rem_budget - clamped_ibit)
            if rem_cash > 1e-4:
                targets[self.cash_proxy] = rem_cash
            return targets

        return None


@dataclass
class Core70Ibit20Gldm10Strategy:
    """70% Roth-safe core (45% VTI, 25% SCHG) + 10% GLDM ballast + 20% vol-25% IBIT trend.

    Rebalances VTI/SCHG/GLDM only when core+ballast drift breaches ``sleeve_deadband``
    (default +/-12%); outside breaches, only the IBIT/SGOV sleeve adjusts.
    """

    name: str = "CORE_70_IBIT_20_GLDM_10"
    vti_weight: float = 0.45
    schg_weight: float = 0.25
    gldm_weight: float = 0.10
    ibit_sleeve_weight: float = 0.20
    ibit_ticker: str = "IBIT"
    cash_proxy: str = "SGOV"
    target_vol: float = 0.25
    sleeve_deadband: float = 0.12
    ibit_deadband: float = 0.05
    _crypto: CryptoTrendStrategy = field(init=False)
    _initialized: bool = False

    def __post_init__(self) -> None:
        self._crypto = CryptoTrendStrategy(
            name="_sub_ibit_m16",
            tickers=(self.ibit_ticker,),
            cash_proxy=self.cash_proxy,
            target_vol=self.target_vol,
            deadband=0.0,
        )

    def reset(self) -> None:
        self._crypto.reset()
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        req = ("VTI", "SCHG", "GLDM")
        if not all(view.has_ticker(s) and len(_valid_tail(view.close(s))) > 0 for s in req):
            return None
        sub = self._crypto.generate_target_weights(view, {}) or {self.cash_proxy: 1.0}
        ibit_frac = float(sub.get(self.ibit_ticker, 0.0))
        tgt_ibit = self.ibit_sleeve_weight * ibit_frac
        core_tgt = self.vti_weight + self.schg_weight + self.gldm_weight

        if not self._initialized:
            self._initialized = True
            targets: dict[str, float] = {
                "VTI": self.vti_weight,
                "SCHG": self.schg_weight,
                "GLDM": self.gldm_weight,
            }
            if tgt_ibit > 1e-4:
                targets[self.ibit_ticker] = tgt_ibit
            rem = max(0.0, 1.0 - core_tgt - tgt_ibit)
            if rem > 1e-4:
                targets[self.cash_proxy] = rem
            return targets

        cur_vti = current_weights.get("VTI", 0.0)
        cur_schg = current_weights.get("SCHG", 0.0)
        cur_gldm = current_weights.get("GLDM", 0.0)
        cur_ibit = current_weights.get(self.ibit_ticker, 0.0)
        cur_core = cur_vti + cur_schg + cur_gldm

        drift = max(
            abs(cur_core - core_tgt),
            abs(cur_vti - self.vti_weight),
            abs(cur_schg - self.schg_weight),
            abs(cur_gldm - self.gldm_weight),
        )
        if drift >= self.sleeve_deadband:
            targets = {
                "VTI": self.vti_weight,
                "SCHG": self.schg_weight,
                "GLDM": self.gldm_weight,
            }
            if tgt_ibit > 1e-4:
                targets[self.ibit_ticker] = tgt_ibit
            rem = max(0.0, 1.0 - core_tgt - tgt_ibit)
            if rem > 1e-4:
                targets[self.cash_proxy] = rem
            return targets

        ibit_changed = (tgt_ibit == 0.0 and cur_ibit > 0.005) or (
            abs(tgt_ibit - cur_ibit) >= self.ibit_deadband
        )
        if ibit_changed:
            rem_budget = max(0.0, 1.0 - cur_core)
            clamped = min(tgt_ibit, rem_budget)
            targets = {}
            for s, w in (("VTI", cur_vti), ("SCHG", cur_schg), ("GLDM", cur_gldm)):
                if w > 1e-4:
                    targets[s] = w
            if clamped > 1e-4:
                targets[self.ibit_ticker] = clamped
            rem_cash = max(0.0, rem_budget - clamped)
            if rem_cash > 1e-4:
                targets[self.cash_proxy] = rem_cash
            return targets

        return None


@dataclass
class IbitTrendLtcgGuardStrategy:
    """IBIT_TREND_VOLCAP_25 with 300-365d LTCG tax-cliff guard.

    When a profitable IBIT lot is aged [300, 365] calendar days, suppresses
    sales triggered solely by the fast 20d/60d signal unless a deeper 60d/100d
    breakdown (EMA60 < EMA100 AND close <= 100d low) confirms the exit.
    """

    name: str = "IBIT_TREND_LTCG_GUARD"
    ticker: str = "IBIT"
    cash_proxy: str = "SGOV"
    target_vol: float = 0.25
    ema_fast: int = 20
    ema_slow: int = 60
    donchian_entry: int = 60
    donchian_exit: int = 20
    guard_min_days: int = 300
    guard_max_days: int = 365
    deep_ema_fast: int = 60
    deep_ema_slow: int = 100
    deep_donchian_exit: int = 100
    vol_lookback: int = 20
    deadband: float = 0.05
    _base: CryptoTrendStrategy = field(init=False)
    guard_triggers: int = 0

    def __post_init__(self) -> None:
        self._base = CryptoTrendStrategy(
            name="_sub_ibit_base",
            tickers=(self.ticker,),
            cash_proxy=self.cash_proxy,
            ema_fast=self.ema_fast,
            ema_slow=self.ema_slow,
            donchian_entry=self.donchian_entry,
            donchian_exit=self.donchian_exit,
            vol_lookback=self.vol_lookback,
            target_vol=self.target_vol,
            deadband=self.deadband,
        )

    def reset(self) -> None:
        self._base.reset()
        self.guard_triggers = 0

    def _deep_breakdown(self, view: MarketView) -> bool:
        closes = _valid_tail(view.close(self.ticker))
        lows = _valid_tail(view.low(self.ticker))
        need = max(self.deep_ema_slow, self.deep_donchian_exit + 1)
        if len(closes) < need or len(lows) < need:
            return False
        ef = _ema_last(closes, self.deep_ema_fast)
        es = _ema_last(closes, self.deep_ema_slow)
        ema_bear = math.isfinite(ef) and math.isfinite(es) and ef < es
        low_break = float(closes[-1]) <= float(np.min(lows[-(self.deep_donchian_exit + 1) : -1]))
        return ema_bear and low_break

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        proposed = self._base.generate_target_weights(view, current_weights)
        if proposed is None:
            return None
        cur_w = current_weights.get(self.ticker, 0.0)
        tgt_w = proposed.get(self.ticker, 0.0)
        if tgt_w < cur_w - 1e-4 and view.has_profitable_cliff_lot(
            self.ticker, min_days=self.guard_min_days, max_days=self.guard_max_days
        ):
            if not self._deep_breakdown(view):
                self.guard_triggers += 1
                # Hold existing IBIT allocation across the 300-365d LTCG cliff.
                return None
        return proposed


def _atr_from_arrays(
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
    tail = tr[-min(len(tr), max(period * 6, 90)) :]
    atr = float(np.mean(tail[:period]))
    for val in tail[period:]:
        atr = (atr * (period - 1) + float(val)) / float(period)
    return atr


@dataclass
class SectorMomRotationStrategy:
    """63d/126d risk-adjusted SPDR sector momentum + >200DMA + daily 3x ATR(14) trailing stop.

    Activates late-launching sectors (e.g., XLC from Jun 2018) purely causally once
    ``>= sma_filter`` live bars accumulate — zero backfill or lookahead.
    """

    name: str = "SECTOR_MOM_ROTATION"
    universe: tuple[str, ...] = (
        "XLK",
        "XLE",
        "XLF",
        "XLV",
        "XLI",
        "XLC",
        "XLY",
        "XLP",
        "XLU",
        "XLB",
    )
    cash_proxy: str = "BIL"
    top_k: int = 2
    sma_filter: int = 200
    mom_short: int = 63
    mom_long: int = 126
    atr_period: int = 14
    atr_stop_mult: float = 3.0
    rebalance_freq: str = "monthly"  # "monthly" or "weekly"
    _peak_prices: dict[str, float] = field(default_factory=dict)
    _held: set[str] = field(default_factory=set)
    _initialized: bool = False

    def reset(self) -> None:
        self._peak_prices = {}
        self._held = set()
        self._initialized = False

    def _is_rebal_day(self, view: MarketView) -> bool:
        if not self._initialized:
            return True
        if self.rebalance_freq == "weekly":
            return view.is_week_end()
        return view.is_month_end()

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        # 1. Check daily 3x ATR(14) trailing stops for currently held sectors.
        stopped: set[str] = set()
        for sym in list(self._held):
            if not view.has_ticker(sym):
                continue
            closes = _valid_tail(view.close(sym))
            highs = _valid_tail(view.high(sym))
            lows = _valid_tail(view.low(sym))
            if len(closes) < self.atr_period + 2 or len(highs) != len(closes):
                continue
            cur_c = float(closes[-1])
            peak = max(self._peak_prices.get(sym, cur_c), cur_c)
            self._peak_prices[sym] = peak
            atr = _atr_from_arrays(highs, lows, closes, period=self.atr_period)
            if math.isfinite(atr) and atr > 0.0 and cur_c <= peak - self.atr_stop_mult * atr:
                stopped.add(sym)

        rebal_now = self._is_rebal_day(view)
        if not rebal_now and not stopped:
            return None

        # On a stop-only day (not a rebalance day), exit stopped names into BIL without churning.
        if stopped and not rebal_now:
            targets: dict[str, float] = {}
            freed = 0.0
            for sym in list(self._held):
                if sym in stopped:
                    self._held.discard(sym)
                    self._peak_prices.pop(sym, None)
                    freed += current_weights.get(sym, 0.0)
                else:
                    w = current_weights.get(sym, 0.0)
                    if w > 1e-4:
                        targets[sym] = w
            cash_w = current_weights.get(self.cash_proxy, 0.0) + freed
            if cash_w > 1e-4:
                targets[self.cash_proxy] = cash_w
            return targets

        # Full monthly/weekly momentum ranking using strictly causal live bars.
        scores: dict[str, float] = {}
        min_len = max(self.sma_filter, self.mom_long + 1)
        for sym in self.universe:
            if sym in stopped or not view.has_ticker(sym):
                continue
            tr = _valid_tail(view.tr(sym))
            if len(tr) < min_len:
                continue
            cur_t = float(tr[-1])
            sma = float(np.mean(tr[-self.sma_filter :]))
            if cur_t <= sma:
                continue
            vs = _realized_vol(tr, self.mom_short, ann_factor=float(self.mom_short))
            vl = _realized_vol(tr, self.mom_long, ann_factor=float(self.mom_long))
            rs = float(cur_t / tr[-(self.mom_short + 1)] - 1.0)
            rl = float(cur_t / tr[-(self.mom_long + 1)] - 1.0)
            zs = rs / max(vs, 1e-4) if math.isfinite(vs) else 0.0
            zl = rl / max(vl, 1e-4) if math.isfinite(vl) else 0.0
            sc = 0.5 * (zs + zl)
            if sc > 0.0:
                scores[sym] = sc

        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        selected = [s for s, _ in ranked[: self.top_k]]
        new_held = set(selected)

        # Update peak tracker cleanly: drop exited/stopped names, seed new entries at close.
        for sym in list(self._peak_prices.keys()):
            if sym not in new_held:
                self._peak_prices.pop(sym, None)
        for sym in new_held:
            if sym not in self._held and view.has_ticker(sym):
                tail_c = _valid_tail(view.close(sym))
                if len(tail_c) > 0:
                    self._peak_prices[sym] = float(tail_c[-1])

        self._held = new_held
        self._initialized = True
        slot = 1.0 / float(self.top_k) if self.top_k > 0 else 0.0
        targets = {s: slot for s in selected}
        rem = max(0.0, 1.0 - slot * len(selected))
        if rem > 1e-4:
            targets[self.cash_proxy] = rem
        return targets


@dataclass
class MultiAssetCtaTrendStrategy:
    """Long-only multi-asset CTA trend (VTI/VXUS/GLDM/DBC/TLT/TIP [+IBIT]), monthly +/-10%."""

    name: str = "MULTI_ASSET_CTA_TREND"
    risk_tickers: tuple[str, ...] = ("VTI", "VXUS", "GLDM", "DBC", "TLT", "TIP")
    cash_proxy: str = "SGOV"
    horizons: tuple[int, ...] = (63, 126, 252)
    vol_lookback: int = 20
    ramp_z: float = 2.0
    deadband: float = 0.10
    _inner: TaxSmartCore1xStrategy = field(init=False)

    def __post_init__(self) -> None:
        self._inner = TaxSmartCore1xStrategy(
            name=self.name,
            risk_tickers=self.risk_tickers,
            cash_proxy=self.cash_proxy,
            horizons=self.horizons,
            vol_lookback=self.vol_lookback,
            ramp_z=self.ramp_z,
            deadband=self.deadband,
        )

    def reset(self) -> None:
        self._inner.reset()

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        return self._inner.generate_target_weights(view, current_weights)


@dataclass
class SingleStockMomPeadStrategy:
    """Exploratory Top-6 large-cap 126d-skip-10d momentum + >50DMA + volume-surge + 3x ATR stop.

    NOTE: Current large-cap 40-stock universe carries survivorship bias; always report
    alongside the explicit -250 bps/yr annualized survivorship haircut.
    """

    name: str = "SINGLE_STOCK_MOM_PEAD"
    universe: tuple[str, ...] = ()
    cash_proxy: str = "SGOV"
    top_k: int = 6
    max_weight_per_name: float = 0.20
    mom_lookback: int = 126
    skip_days: int = 10
    sma_filter: int = 50
    vol_lookback: int = 20
    vol_surge_mult: float = 1.15
    atr_period: int = 14
    atr_stop_mult: float = 3.0
    _peak_prices: dict[str, float] = field(default_factory=dict)
    _held: set[str] = field(default_factory=set)
    _initialized: bool = False

    def reset(self) -> None:
        self._peak_prices = {}
        self._held = set()
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        # 1. Daily 3x ATR(14) trailing stop check on held names.
        stopped: set[str] = set()
        for sym in list(self._held):
            if not view.has_ticker(sym):
                continue
            closes = _valid_tail(view.close(sym))
            highs = _valid_tail(view.high(sym))
            lows = _valid_tail(view.low(sym))
            if len(closes) < self.atr_period + 2 or len(highs) != len(closes):
                continue
            cur_c = float(closes[-1])
            peak = max(self._peak_prices.get(sym, cur_c), cur_c)
            self._peak_prices[sym] = peak
            atr = _atr_from_arrays(highs, lows, closes, period=self.atr_period)
            if math.isfinite(atr) and atr > 0.0 and cur_c <= peak - self.atr_stop_mult * atr:
                stopped.add(sym)

        rebal_now = (not self._initialized) or view.is_month_end()
        if not rebal_now and not stopped:
            return None

        if stopped and not rebal_now:
            targets: dict[str, float] = {}
            freed = 0.0
            for sym in list(self._held):
                if sym in stopped:
                    self._held.discard(sym)
                    self._peak_prices.pop(sym, None)
                    freed += current_weights.get(sym, 0.0)
                else:
                    w = current_weights.get(sym, 0.0)
                    if w > 1e-4:
                        targets[sym] = w
            cw = current_weights.get(self.cash_proxy, 0.0) + freed
            if cw > 1e-4:
                targets[self.cash_proxy] = cw
            return targets

        # 2. Monthly 126d-skip-10d momentum + >50DMA + PEAD-proxy volume surge.
        need = max(self.mom_lookback + self.skip_days + 1, self.sma_filter, 60)
        candidates: list[tuple[str, float, float]] = []
        for sym in self.universe:
            if sym in stopped or not view.has_ticker(sym):
                continue
            tr = _valid_tail(view.tr(sym))
            vols = view.volume(sym)
            if len(tr) < need or len(vols) < 60:
                continue
            cur_t = float(tr[-1])
            sma50 = float(np.mean(tr[-self.sma_filter :]))
            if cur_t <= sma50:
                continue
            # Require recent volume expansion (proxy for PEAD / institutional accumulation).
            v_recent = float(np.max(vols[-21:]))
            v_base = float(np.mean(vols[-60:]))
            if v_base <= 0.0 or v_recent < self.vol_surge_mult * v_base:
                continue
            t_end = tr[-(self.skip_days + 1)]
            t_start = tr[-(self.mom_lookback + self.skip_days + 1)]
            mom = float(t_end / t_start - 1.0)
            rvol = _realized_vol(tr, self.vol_lookback, ann_factor=252.0)
            if mom > 0.0 and math.isfinite(rvol) and rvol > 1e-4:
                candidates.append((sym, mom, 1.0 / rvol))

        candidates.sort(key=lambda x: (-x[1], x[0]))
        picked = candidates[: self.top_k]

        targets = {}
        if picked:
            total_iv = sum(iv for _, _, iv in picked)
            raw_w = {s: min(self.max_weight_per_name, iv / total_iv) for s, _, iv in picked}
            targets.update(raw_w)

        new_held = set(targets.keys())
        for sym in list(self._peak_prices.keys()):
            if sym not in new_held:
                self._peak_prices.pop(sym, None)
        for sym in new_held:
            if sym not in self._held and view.has_ticker(sym):
                tc = _valid_tail(view.close(sym))
                if len(tc) > 0:
                    self._peak_prices[sym] = float(tc[-1])

        self._held = new_held
        self._initialized = True
        rem = max(0.0, 1.0 - sum(targets.values()))
        if rem > 1e-4:
            targets[self.cash_proxy] = rem
        return targets


@dataclass
class Core70Ibit20Gldm10LtcgStrategy:
    """H1a: 45/25 VTI/SCHG + 10% GLDM + 20% vol-25% IBIT trend with [300,365] LTCG cliff guard."""

    name: str = "CORE_70_IBIT_20_GLDM_10_LTCG"
    vti_weight: float = 0.45
    schg_weight: float = 0.25
    gldm_weight: float = 0.10
    ibit_sleeve_weight: float = 0.20
    ibit_ticker: str = "IBIT"
    cash_proxy: str = "SGOV"
    target_vol: float = 0.25
    sleeve_deadband: float = 0.12
    ibit_deadband: float = 0.05
    _ibit_guard: IbitTrendLtcgGuardStrategy = field(init=False)
    _last_ibit_frac: float = 0.0
    _initialized: bool = False

    def __post_init__(self) -> None:
        self._ibit_guard = IbitTrendLtcgGuardStrategy(
            name="_sub_ibit_ltcg",
            ticker=self.ibit_ticker,
            cash_proxy=self.cash_proxy,
            target_vol=self.target_vol,
            deadband=0.0,
        )

    def reset(self) -> None:
        self._ibit_guard.reset()
        self._last_ibit_frac = 0.0
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        req = ("VTI", "SCHG", "GLDM")
        if not all(view.has_ticker(s) and len(_valid_tail(view.close(s))) > 0 for s in req):
            return None
        cur_ibit = current_weights.get(self.ibit_ticker, 0.0)
        sub_cw = {self.ibit_ticker: min(1.0, cur_ibit / max(1e-6, self.ibit_sleeve_weight))}
        sub_out = self._ibit_guard.generate_target_weights(view, sub_cw)
        if sub_out is not None:
            self._last_ibit_frac = float(sub_out.get(self.ibit_ticker, 0.0))
        tgt_ibit = self.ibit_sleeve_weight * self._last_ibit_frac
        core_tgt = self.vti_weight + self.schg_weight + self.gldm_weight

        if not self._initialized:
            self._initialized = True
            targets: dict[str, float] = {
                "VTI": self.vti_weight,
                "SCHG": self.schg_weight,
                "GLDM": self.gldm_weight,
            }
            if tgt_ibit > 1e-4:
                targets[self.ibit_ticker] = tgt_ibit
            rem = max(0.0, 1.0 - core_tgt - tgt_ibit)
            if rem > 1e-4:
                targets[self.cash_proxy] = rem
            return targets

        cur_vti = current_weights.get("VTI", 0.0)
        cur_schg = current_weights.get("SCHG", 0.0)
        cur_gldm = current_weights.get("GLDM", 0.0)
        cur_core = cur_vti + cur_schg + cur_gldm
        drift = max(
            abs(cur_core - core_tgt),
            abs(cur_vti - self.vti_weight),
            abs(cur_schg - self.schg_weight),
            abs(cur_gldm - self.gldm_weight),
        )
        if drift >= self.sleeve_deadband:
            targets = {
                "VTI": self.vti_weight,
                "SCHG": self.schg_weight,
                "GLDM": self.gldm_weight,
            }
            if tgt_ibit > 1e-4:
                targets[self.ibit_ticker] = tgt_ibit
            rem = max(0.0, 1.0 - core_tgt - tgt_ibit)
            if rem > 1e-4:
                targets[self.cash_proxy] = rem
            return targets

        ibit_changed = (tgt_ibit == 0.0 and cur_ibit > 0.005) or (
            abs(tgt_ibit - cur_ibit) >= self.ibit_deadband
        )
        if ibit_changed:
            rem_budget = max(0.0, 1.0 - cur_core)
            clamped = min(tgt_ibit, rem_budget)
            targets = {}
            for s, w in (("VTI", cur_vti), ("SCHG", cur_schg), ("GLDM", cur_gldm)):
                if w > 1e-4:
                    targets[s] = w
            if clamped > 1e-4:
                targets[self.ibit_ticker] = clamped
            rem_cash = max(0.0, rem_budget - clamped)
            if rem_cash > 1e-4:
                targets[self.cash_proxy] = rem_cash
            return targets
        return None


@dataclass
class Core55Ibit20Gldm10Cta15Strategy:
    """H1b: 35% VTI + 20% SCHG + 10% GLDM + 20% IBIT(LTCG guard) + 15% CTA ballast."""

    name: str = "CORE_55_IBIT_20_GLDM_10_CTA_15"
    vti_weight: float = 0.35
    schg_weight: float = 0.20
    gldm_weight: float = 0.10
    ibit_sleeve_weight: float = 0.20
    cta_sleeve_weight: float = 0.15
    cta_tickers: tuple[str, ...] = ("VXUS", "DBC", "TLT", "TIP")
    ibit_ticker: str = "IBIT"
    cash_proxy: str = "SGOV"
    target_vol: float = 0.25
    core_deadband: float = 0.12
    ibit_deadband: float = 0.05
    _ibit_guard: IbitTrendLtcgGuardStrategy = field(init=False)
    _cta: MultiAssetCtaTrendStrategy = field(init=False)
    _last_ibit_frac: float = 0.0
    _last_cta_weights: dict[str, float] = field(default_factory=dict)
    _initialized: bool = False

    def __post_init__(self) -> None:
        self._ibit_guard = IbitTrendLtcgGuardStrategy(
            name="_sub_h1b_ibit",
            ticker=self.ibit_ticker,
            cash_proxy=self.cash_proxy,
            target_vol=self.target_vol,
            deadband=0.0,
        )
        self._cta = MultiAssetCtaTrendStrategy(
            name="_sub_h1b_cta",
            risk_tickers=self.cta_tickers,
            cash_proxy=self.cash_proxy,
            deadband=0.10,
        )

    def reset(self) -> None:
        self._ibit_guard.reset()
        self._cta.reset()
        self._last_ibit_frac = 0.0
        self._last_cta_weights = {}
        self._initialized = False

    def _assemble(
        self,
        core_w: dict[str, float],
        tgt_ibit: float,
        cta_w: dict[str, float],
    ) -> dict[str, float]:
        targets: dict[str, float] = {}
        for s, w in core_w.items():
            if w > 1e-4:
                targets[s] = targets.get(s, 0.0) + w
        if tgt_ibit > 1e-4:
            targets[self.ibit_ticker] = targets.get(self.ibit_ticker, 0.0) + tgt_ibit
        for s in self.cta_tickers:
            cw = cta_w.get(s, 0.0) * self.cta_sleeve_weight
            if cw > 1e-4:
                targets[s] = targets.get(s, 0.0) + cw
        used = sum(targets.values())
        rem = max(0.0, 1.0 - used)
        if rem > 1e-4:
            targets[self.cash_proxy] = rem
        return targets

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        req = ("VTI", "SCHG", "GLDM")
        if not all(view.has_ticker(s) and len(_valid_tail(view.close(s))) > 0 for s in req):
            return None
        cur_ibit = current_weights.get(self.ibit_ticker, 0.0)
        sub_icw = {self.ibit_ticker: min(1.0, cur_ibit / max(1e-6, self.ibit_sleeve_weight))}
        ibit_out = self._ibit_guard.generate_target_weights(view, sub_icw)
        if ibit_out is not None:
            self._last_ibit_frac = float(ibit_out.get(self.ibit_ticker, 0.0))

        cta_cur = {
            s: current_weights.get(s, 0.0) / max(1e-6, self.cta_sleeve_weight)
            for s in self.cta_tickers
        }
        cta_out = self._cta.generate_target_weights(view, cta_cur)
        cta_changed = False
        if cta_out is not None:
            self._last_cta_weights = dict(cta_out)
            cta_changed = True

        tgt_ibit = self.ibit_sleeve_weight * self._last_ibit_frac
        core_tgt_map = {
            "VTI": self.vti_weight,
            "SCHG": self.schg_weight,
            "GLDM": self.gldm_weight,
        }
        core_tgt = sum(core_tgt_map.values())

        if not self._initialized:
            self._initialized = True
            return self._assemble(core_tgt_map, tgt_ibit, self._last_cta_weights)

        cur_core_map = {
            "VTI": current_weights.get("VTI", 0.0),
            "SCHG": current_weights.get("SCHG", 0.0),
            "GLDM": current_weights.get("GLDM", 0.0),
        }
        cur_core = sum(cur_core_map.values())
        drift = max(
            abs(cur_core - core_tgt),
            *(abs(cur_core_map[s] - core_tgt_map[s]) for s in core_tgt_map),
        )
        if drift >= self.core_deadband:
            return self._assemble(core_tgt_map, tgt_ibit, self._last_cta_weights)

        ibit_changed = (tgt_ibit == 0.0 and cur_ibit > 0.005) or (
            abs(tgt_ibit - cur_ibit) >= self.ibit_deadband
        )
        if ibit_changed or cta_changed:
            return self._assemble(cur_core_map, tgt_ibit, self._last_cta_weights)
        return None


@dataclass
class SectorMomHysteresisStrategy:
    """H2: Monthly SPDR sector momentum with rank>5 hysteresis, 5x ATR stop, and LTCG guard."""

    name: str = "SECTOR_MOM_HYSTERESIS"
    universe: tuple[str, ...] = (
        "XLK",
        "XLE",
        "XLF",
        "XLV",
        "XLI",
        "XLC",
        "XLY",
        "XLP",
        "XLU",
        "XLB",
    )
    cash_proxy: str = "BIL"
    top_k: int = 2
    hold_max_rank: int = 5
    sma_filter: int = 200
    mom_short: int = 63
    mom_long: int = 126
    atr_period: int = 14
    atr_stop_mult: float = 5.0
    guard_min_days: int = 300
    guard_max_days: int = 365
    _peak_prices: dict[str, float] = field(default_factory=dict)
    _held: set[str] = field(default_factory=set)
    _initialized: bool = False

    def reset(self) -> None:
        self._peak_prices = {}
        self._held = set()
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        # Daily catastrophe-only 5x ATR(14) trailing stop.
        stopped: set[str] = set()
        for sym in list(self._held):
            if not view.has_ticker(sym):
                continue
            closes = _valid_tail(view.close(sym))
            highs = _valid_tail(view.high(sym))
            lows = _valid_tail(view.low(sym))
            if len(closes) < self.atr_period + 2 or len(highs) != len(closes):
                continue
            cur_c = float(closes[-1])
            peak = max(self._peak_prices.get(sym, cur_c), cur_c)
            self._peak_prices[sym] = peak
            atr = _atr_from_arrays(highs, lows, closes, period=self.atr_period)
            if math.isfinite(atr) and atr > 0.0 and cur_c <= peak - self.atr_stop_mult * atr:
                stopped.add(sym)

        rebal_now = (not self._initialized) or view.is_month_end()
        if not rebal_now and not stopped:
            return None

        if stopped and not rebal_now:
            targets: dict[str, float] = {}
            freed = 0.0
            for sym in list(self._held):
                if sym in stopped:
                    self._held.discard(sym)
                    self._peak_prices.pop(sym, None)
                    freed += current_weights.get(sym, 0.0)
                else:
                    w = current_weights.get(sym, 0.0)
                    if w > 1e-4:
                        targets[sym] = w
            cw = current_weights.get(self.cash_proxy, 0.0) + freed
            if cw > 1e-4:
                targets[self.cash_proxy] = cw
            return targets

        scores: dict[str, float] = {}
        above_sma: set[str] = set()
        min_len = max(self.sma_filter, self.mom_long + 1)
        for sym in self.universe:
            if sym in stopped or not view.has_ticker(sym):
                continue
            tr = _valid_tail(view.tr(sym))
            if len(tr) < min_len:
                continue
            cur_t = float(tr[-1])
            sma = float(np.mean(tr[-self.sma_filter :]))
            if cur_t > sma:
                above_sma.add(sym)
            vs = _realized_vol(tr, self.mom_short, ann_factor=float(self.mom_short))
            vl = _realized_vol(tr, self.mom_long, ann_factor=float(self.mom_long))
            rs = float(cur_t / tr[-(self.mom_short + 1)] - 1.0)
            rl = float(cur_t / tr[-(self.mom_long + 1)] - 1.0)
            zs = rs / max(vs, 1e-4) if math.isfinite(vs) else 0.0
            zl = rl / max(vl, 1e-4) if math.isfinite(vl) else 0.0
            scores[sym] = 0.5 * (zs + zl)

        ranked_all = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        rank_map = {s: idx + 1 for idx, (s, _) in enumerate(ranked_all)}

        # Keep existing sector unless <200DMA or (rank > hold_max_rank and no LTCG cliff lot).
        keep: list[str] = []
        for sym in sorted(self._held):
            if sym in stopped or sym not in above_sma:
                continue
            rk = rank_map.get(sym, 999)
            if rk <= self.hold_max_rank:
                keep.append(sym)
            elif view.has_profitable_cliff_lot(sym, self.guard_min_days, self.guard_max_days):
                keep.append(sym)

        selected = list(keep[: self.top_k])
        for sym, sc in ranked_all:
            if len(selected) >= self.top_k:
                break
            if sym in selected or sym not in above_sma or sc <= 0.0:
                continue
            selected.append(sym)

        new_held = set(selected)
        changed = (not self._initialized) or (new_held != self._held)
        for sym in list(self._peak_prices.keys()):
            if sym not in new_held:
                self._peak_prices.pop(sym, None)
        for sym in new_held:
            if sym not in self._held and view.has_ticker(sym):
                tc = _valid_tail(view.close(sym))
                if len(tc) > 0:
                    self._peak_prices[sym] = float(tc[-1])
        self._held = new_held
        self._initialized = True

        if not changed:
            return None
        slot = 1.0 / float(self.top_k) if self.top_k > 0 else 0.0
        targets = {s: slot for s in selected}
        rem = max(0.0, 1.0 - slot * len(selected))
        if rem > 1e-4:
            targets[self.cash_proxy] = rem
        return targets


@dataclass
class SingleStockMomHysteresisStrategy:
    """H3: Top-6 large-cap mom with rank>15/<150DMA hysteresis, 5x ATR stop, and LTCG guard."""

    name: str = "SINGLE_STOCK_MOM_HYSTERESIS"
    universe: tuple[str, ...] = ()
    cash_proxy: str = "SGOV"
    top_k: int = 6
    hold_max_rank: int = 15
    entry_sma: int = 50
    hold_sma: int = 150
    max_weight_per_name: float = 0.20
    mom_lookback: int = 126
    skip_days: int = 10
    vol_lookback: int = 20
    vol_surge_mult: float = 1.15
    atr_period: int = 14
    atr_stop_mult: float = 5.0
    guard_min_days: int = 300
    guard_max_days: int = 365
    _peak_prices: dict[str, float] = field(default_factory=dict)
    _held: set[str] = field(default_factory=set)
    _initialized: bool = False

    def reset(self) -> None:
        self._peak_prices = {}
        self._held = set()
        self._initialized = False

    def generate_target_weights(
        self,
        view: MarketView,
        current_weights: dict[str, float],
    ) -> dict[str, float] | None:
        stopped: set[str] = set()
        for sym in list(self._held):
            if not view.has_ticker(sym):
                continue
            closes = _valid_tail(view.close(sym))
            highs = _valid_tail(view.high(sym))
            lows = _valid_tail(view.low(sym))
            if len(closes) < self.atr_period + 2 or len(highs) != len(closes):
                continue
            cur_c = float(closes[-1])
            peak = max(self._peak_prices.get(sym, cur_c), cur_c)
            self._peak_prices[sym] = peak
            atr = _atr_from_arrays(highs, lows, closes, period=self.atr_period)
            if math.isfinite(atr) and atr > 0.0 and cur_c <= peak - self.atr_stop_mult * atr:
                stopped.add(sym)

        rebal_now = (not self._initialized) or view.is_month_end()
        if not rebal_now and not stopped:
            return None

        if stopped and not rebal_now:
            targets: dict[str, float] = {}
            freed = 0.0
            for sym in list(self._held):
                if sym in stopped:
                    self._held.discard(sym)
                    self._peak_prices.pop(sym, None)
                    freed += current_weights.get(sym, 0.0)
                else:
                    w = current_weights.get(sym, 0.0)
                    if w > 1e-4:
                        targets[sym] = w
            cw = current_weights.get(self.cash_proxy, 0.0) + freed
            if cw > 1e-4:
                targets[self.cash_proxy] = cw
            return targets

        need = max(self.mom_lookback + self.skip_days + 1, self.hold_sma, 60)
        mom_map: dict[str, float] = {}
        inv_vol_map: dict[str, float] = {}
        entry_ok: set[str] = set()
        hold_ok: set[str] = set()

        for sym in self.universe:
            if sym in stopped or not view.has_ticker(sym):
                continue
            tr = _valid_tail(view.tr(sym))
            vols = view.volume(sym)
            if len(tr) < need or len(vols) < 60:
                continue
            cur_t = float(tr[-1])
            sma_ent = float(np.mean(tr[-self.entry_sma :]))
            sma_hld = float(np.mean(tr[-self.hold_sma :]))
            t_end = tr[-(self.skip_days + 1)]
            t_start = tr[-(self.mom_lookback + self.skip_days + 1)]
            mom = float(t_end / t_start - 1.0)
            rvol = _realized_vol(tr, self.vol_lookback, ann_factor=252.0)
            if not math.isfinite(rvol) or rvol <= 1e-4:
                continue
            mom_map[sym] = mom
            inv_vol_map[sym] = 1.0 / rvol
            if cur_t > sma_hld:
                hold_ok.add(sym)
            v_recent = float(np.max(vols[-21:]))
            v_base = float(np.mean(vols[-60:]))
            if (
                cur_t > sma_ent
                and mom > 0.0
                and v_base > 0.0
                and v_recent >= self.vol_surge_mult * v_base
            ):
                entry_ok.add(sym)

        ranked = sorted(mom_map.items(), key=lambda kv: (-kv[1], kv[0]))
        rank_map = {s: idx + 1 for idx, (s, _) in enumerate(ranked)}

        keep: list[str] = []
        for sym in sorted(self._held):
            if sym in stopped or sym not in hold_ok:
                continue
            rk = rank_map.get(sym, 999)
            if rk <= self.hold_max_rank:
                keep.append(sym)
            elif view.has_profitable_cliff_lot(sym, self.guard_min_days, self.guard_max_days):
                keep.append(sym)

        selected = list(keep[: self.top_k])
        for sym, _ in ranked:
            if len(selected) >= self.top_k:
                break
            if sym in selected or sym not in entry_ok:
                continue
            selected.append(sym)

        new_held = set(selected)
        changed = (not self._initialized) or (new_held != self._held)
        for sym in list(self._peak_prices.keys()):
            if sym not in new_held:
                self._peak_prices.pop(sym, None)
        for sym in new_held:
            if sym not in self._held and view.has_ticker(sym):
                tc = _valid_tail(view.close(sym))
                if len(tc) > 0:
                    self._peak_prices[sym] = float(tc[-1])
        self._held = new_held
        self._initialized = True

        if not changed:
            return None
        targets = {}
        if selected:
            total_iv = sum(inv_vol_map[s] for s in selected)
            for s in selected:
                targets[s] = min(self.max_weight_per_name, inv_vol_map[s] / total_iv)
        rem = max(0.0, 1.0 - sum(targets.values()))
        if rem > 1e-4:
            targets[self.cash_proxy] = rem
        return targets

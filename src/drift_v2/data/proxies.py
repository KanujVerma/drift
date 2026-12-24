"""Explicit proxy stitching with split-adjusted total-return continuity."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

import exchange_calendars as xc
import numpy as np
import pandas as pd

from drift_v2.data.fetcher import DEFAULT_CACHE_DIR, FetchResult

OHLC_COLS = ["Open", "High", "Low", "Close", "Adj Close", "Volume", "Dividends", "Stock Splits"]


@dataclass(frozen=True)
class SpliceRecord:
    """Explicit lineage record for a stitched ticker series."""

    target_symbol: str
    proxy_symbol: str
    proxy_start: str
    proxy_end: str
    real_start: str
    scale_factor: float
    annual_er_deducted: float
    anchor_method: str
    notes: str = ""


@dataclass
class StitchedDataset:
    """Aligned NYSE-day stitched ETF frames, raw 24/7 crypto, and FRED daily rates."""

    nyse_frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    crypto_24_7_frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    dtb3_daily_rate: pd.Series = field(default_factory=lambda: pd.Series(dtype="float64"))
    sofr_daily_rate: pd.Series = field(default_factory=lambda: pd.Series(dtype="float64"))
    splices: list[SpliceRecord] = field(default_factory=list)
    coverage: dict[str, dict[str, str | int]] = field(default_factory=dict)
    splits_already_applied: bool = True


def get_nyse_sessions(start: str, end: str) -> pd.DatetimeIndex:
    """Return exact NYSE trading sessions (naive normalized dates) within [start, end].

    Uses ``exchange_calendars`` XNYS for its supported range and falls back to
    weekday dates only prior to XNYS's first session (2006-12-18) for warm-up bars.
    """
    start_ts = pd.Timestamp(start).normalize()
    end_ts = pd.Timestamp(end).normalize()
    cal = xc.get_calendar("XNYS")
    cal_first = pd.Timestamp(cal.first_session).tz_localize(None).normalize()
    cal_last = pd.Timestamp(cal.last_session).tz_localize(None).normalize()

    parts: list[pd.DatetimeIndex] = []
    if start_ts < cal_first:
        pre_end = min(end_ts, cal_first - pd.Timedelta(days=1))
        if start_ts <= pre_end:
            parts.append(pd.bdate_range(start_ts, pre_end))

    if end_ts >= cal_first and start_ts <= cal_last:
        s_in = max(start_ts, cal_first)
        e_in = min(end_ts, cal_last)
        sessions = cal.sessions_in_range(s_in, e_in)
        parts.append(pd.DatetimeIndex(sessions).tz_localize(None).normalize())

    if not parts:
        return pd.DatetimeIndex([], name="Date")
    combined = parts[0]
    for p in parts[1:]:
        combined = combined.union(p)
    combined = combined.sort_values().unique()
    combined.name = "Date"
    return combined


def _validate_clean_ohlc(df: pd.DataFrame, label: str) -> None:
    if df.empty:
        raise ValueError(f"Series {label} is empty after stitching")
    if df.index.duplicated().any():
        raise ValueError(f"Series {label} contains duplicate dates")
    if not df.index.is_monotonic_increasing:
        raise ValueError(f"Series {label} index is not sorted ascending")
    for col in ("Open", "High", "Low", "Close"):
        vals = df[col].to_numpy(dtype="float64")
        if np.isnan(vals).any() or np.isinf(vals).any():
            raise ValueError(f"Series {label} has NaN/Inf in {col}")
        if (vals <= 0.0).any():
            raise ValueError(f"Series {label} has non-positive price in {col}")


def _build_tbill_proxy_frame(
    dtb3_pct: pd.Series,
    sessions: pd.DatetimeIndex,
    par_price: float = 100.0,
) -> pd.DataFrame:
    """Construct a constant-NAV T-bill ETF proxy accruing daily DTB3 yield as dividends.

    Paying accrued T-bill yield via ``Dividends`` (rather than price appreciation)
    preserves exact ordinary-income 35% tax treatment parity with ``SGOV``/``BIL``.
    """
    aligned_rate = dtb3_pct.reindex(sessions, method="ffill").bfill().fillna(0.0)
    rates = np.maximum(0.0, aligned_rate.to_numpy(dtype="float64")) / 100.0

    # Actual/360 calendar-day accrual between consecutive NYSE sessions.
    day_deltas = np.ones(len(sessions), dtype="float64")
    if len(sessions) > 1:
        diffs = (sessions[1:] - sessions[:-1]).days.to_numpy(dtype="float64")
        day_deltas[1:] = np.clip(diffs, 1.0, 10.0)
    dividends = par_price * rates * (day_deltas / 360.0)

    df = pd.DataFrame(
        {
            "Open": np.full(len(sessions), par_price, dtype="float64"),
            "High": np.full(len(sessions), par_price, dtype="float64"),
            "Low": np.full(len(sessions), par_price, dtype="float64"),
            "Close": np.full(len(sessions), par_price, dtype="float64"),
            "Adj Close": np.full(len(sessions), par_price, dtype="float64"),
            "Volume": np.zeros(len(sessions), dtype="float64"),
            "Dividends": dividends,
            "Stock Splits": np.zeros(len(sessions), dtype="float64"),
        },
        index=sessions,
    )
    df.index.name = "Date"
    return df


def _stitch_price_series(
    target_symbol: str,
    proxy_symbol: str,
    real_df: pd.DataFrame,
    proxy_df: pd.DataFrame,
    splice_date: pd.Timestamp | None = None,
    annual_er_drag: float = 0.0,
    anchor_on_open: bool = False,
    notes: str = "",
) -> tuple[pd.DataFrame, SpliceRecord | None]:
    """Prepend scaled proxy history strictly before the real series' splice boundary."""
    if real_df.empty:
        raise ValueError(f"Cannot stitch {target_symbol}: real frame is empty")
    real_start = real_df.index[0] if splice_date is None else max(real_df.index[0], splice_date)
    real_part = real_df.loc[real_df.index >= real_start].copy()
    if real_part.empty:
        raise ValueError(f"Cannot stitch {target_symbol}: no real rows on/after {real_start}")

    real_first = real_part.index[0]
    proxy_pre = proxy_df.loc[proxy_df.index < real_first].copy()
    if proxy_pre.empty:
        return real_part, None

    # Scale proxy prices & dividends identically to preserve returns and dividend yields.
    anchor_col = "Open" if anchor_on_open else "Close"
    if real_first in proxy_df.index:
        proxy_anchor = float(proxy_df.loc[real_first, anchor_col])
        real_anchor = float(real_part.loc[real_first, anchor_col])
        anchor_method = f"same_day_{anchor_col.lower()}"
    else:
        proxy_anchor = float(proxy_pre.iloc[-1]["Close"])
        real_anchor = float(real_part.iloc[0]["Open"])
        anchor_method = "prior_close_to_first_open"

    if proxy_anchor <= 0.0 or not math.isfinite(proxy_anchor):
        raise ValueError(f"Invalid anchor price for proxy {proxy_symbol}: {proxy_anchor}")
    scale = real_anchor / proxy_anchor

    for col in ("Open", "High", "Low", "Close", "Adj Close", "Dividends"):
        proxy_pre[col] = proxy_pre[col].to_numpy(dtype="float64") * scale

    if annual_er_drag > 0.0:
        # Anchor fee factor at 1.0 on real_first so moving forward deducts annual_er_drag/yr.
        days_before = (real_first - proxy_pre.index).days.to_numpy(dtype="float64")
        fee_factor = np.exp(annual_er_drag * (days_before / 365.25))
        for col in ("Open", "High", "Low", "Close", "Adj Close", "Dividends"):
            proxy_pre[col] = proxy_pre[col].to_numpy(dtype="float64") * fee_factor

    stitched = pd.concat([proxy_pre[OHLC_COLS], real_part[OHLC_COLS]], axis=0)
    stitched = stitched.sort_index()
    stitched = stitched.loc[~stitched.index.duplicated(keep="last")]
    stitched.index.name = "Date"

    rec = SpliceRecord(
        target_symbol=target_symbol,
        proxy_symbol=proxy_symbol,
        proxy_start=proxy_pre.index[0].strftime("%Y-%m-%d"),
        proxy_end=proxy_pre.index[-1].strftime("%Y-%m-%d"),
        real_start=real_first.strftime("%Y-%m-%d"),
        scale_factor=round(scale, 8),
        annual_er_deducted=annual_er_drag,
        anchor_method=anchor_method,
        notes=notes,
    )
    return stitched, rec


def _align_crypto_to_nyse(
    crypto_df: pd.DataFrame,
    nyse_sessions: pd.DatetimeIndex,
) -> pd.DataFrame:
    """Align 24/7 UTC crypto daily bars to NYSE trading days.

    Because Monday's UTC ``Open`` sits after Saturday and Sunday moves, Friday's
    Close -> Monday's Open naturally captures the full weekend gap.
    """
    start_c = crypto_df.index[0]
    end_c = crypto_df.index[-1]
    target_sessions = nyse_sessions[(nyse_sessions >= start_c) & (nyse_sessions <= end_c)]
    aligned = crypto_df[OHLC_COLS].reindex(target_sessions)
    # Forward-fill any rare holiday/missing UTC bar cleanly.
    aligned["Close"] = aligned["Close"].ffill()
    for col in ("Open", "High", "Low", "Adj Close"):
        aligned[col] = aligned[col].fillna(aligned["Close"])
    aligned["Volume"] = aligned["Volume"].fillna(0.0)
    aligned["Dividends"] = aligned["Dividends"].fillna(0.0)
    aligned["Stock Splits"] = aligned["Stock Splits"].fillna(0.0)
    aligned.index.name = "Date"
    return aligned


def build_stitched_dataset(
    fetched: FetchResult,
    warmup_start: str = "2005-01-03",
    write_metadata_path: Path | None = DEFAULT_CACHE_DIR / "proxies_metadata.json",
) -> StitchedDataset:
    """Construct all proxy-stitched NYSE-aligned series plus raw 24/7 crypto frames."""
    tickers = fetched.tickers
    dtb3 = fetched.fred["DTB3"].astype("float64")
    sofr = (
        fetched.fred["SOFR"].astype("float64")
        if "SOFR" in fetched.fred
        else pd.Series(dtype="float64")
    )

    spy = tickers["SPY"]
    end_date = spy.index[-1].strftime("%Y-%m-%d")
    nyse_sessions = get_nyse_sessions(warmup_start, end_date)

    dataset = StitchedDataset(
        dtb3_daily_rate=dtb3,
        sofr_daily_rate=sofr,
        splits_already_applied=True,
    )

    # Raw 24/7 crypto frames preserved for spot RH comparison.
    for csym in ("BTC-USD", "ETH-USD"):
        if csym in tickers and not tickers[csym].empty:
            cdf = tickers[csym][OHLC_COLS].copy()
            _validate_clean_ohlc(cdf, f"{csym}_24_7")
            dataset.crypto_24_7_frames[csym] = cdf

    # Start with unstitched base ETFs (XLC kept strictly un-backfilled from live launch).
    base_syms = (
        "SPY",
        "QQQ",
        "VTI",
        "EFA",
        "GLD",
        "SSO",
        "QLD",
        "IEF",
        "IWM",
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
        "DBC",
        "TLT",
        "TIP",
    )
    for sym in base_syms:
        if sym in tickers and not tickers[sym].empty:
            df = tickers[sym][OHLC_COLS].copy()
            _validate_clean_ohlc(df, sym)
            dataset.nyse_frames[sym] = df

    # 1. BIL <- DTB3 (pre-2007-05-30)
    bil_raw = tickers["BIL"][OHLC_COLS].copy()
    tbill_sessions = nyse_sessions[nyse_sessions <= bil_raw.index[-1]]
    tbill_proxy = _build_tbill_proxy_frame(dtb3, tbill_sessions, par_price=100.0)
    bil_stitched, rec_bil = _stitch_price_series(
        target_symbol="BIL",
        proxy_symbol="FRED:DTB3",
        real_df=bil_raw,
        proxy_df=tbill_proxy,
        splice_date=pd.Timestamp("2007-05-30"),
        anchor_on_open=True,
        notes="DTB3 daily accrued yield paid via Dividends (ordinary income tax parity)",
    )
    _validate_clean_ohlc(bil_stitched, "BIL")
    dataset.nyse_frames["BIL"] = bil_stitched
    if rec_bil:
        dataset.splices.append(rec_bil)

    # 2. SGOV <- BIL (pre-2020-05-29 / first real SGOV session) <- DTB3 (pre-2007-05-30)
    sgov_raw = tickers["SGOV"][OHLC_COLS].copy()
    sgov_splice = max(sgov_raw.index[0], pd.Timestamp("2020-05-29"))
    sgov_stitched, rec_sgov = _stitch_price_series(
        target_symbol="SGOV",
        proxy_symbol="BIL<-FRED:DTB3",
        real_df=sgov_raw,
        proxy_df=bil_stitched,
        splice_date=sgov_splice,
        anchor_on_open=True,
        notes="BIL pre-2020-05-29, DTB3 daily accrued dividends pre-2007-05-30",
    )
    _validate_clean_ohlc(sgov_stitched, "SGOV")
    dataset.nyse_frames["SGOV"] = sgov_stitched
    if rec_sgov:
        dataset.splices.append(rec_sgov)

    # 3. VXUS <- EFA (pre-2011-01-28)
    vxus_raw = tickers["VXUS"][OHLC_COLS].copy()
    vxus_stitched, rec_vxus = _stitch_price_series(
        target_symbol="VXUS",
        proxy_symbol="EFA",
        real_df=vxus_raw,
        proxy_df=tickers["EFA"][OHLC_COLS],
        splice_date=pd.Timestamp("2011-01-28"),
        anchor_on_open=False,
    )
    _validate_clean_ohlc(vxus_stitched, "VXUS")
    dataset.nyse_frames["VXUS"] = vxus_stitched
    if rec_vxus:
        dataset.splices.append(rec_vxus)

    # 4. SPLG (or SPYM renamed ticker) <- SPY (pre-inception if needed)
    splg_raw = tickers.get("SPLG")
    if splg_raw is not None and not splg_raw.empty:
        splg_note = ""
        meta = fetched.metadata.get("SPLG")
        if meta and meta.source_symbol and meta.source_symbol != "SPLG":
            splg_note = f"Using renamed ticker {meta.source_symbol} for SPLG"
        splg_stitched, rec_splg = _stitch_price_series(
            target_symbol="SPLG",
            proxy_symbol="SPY",
            real_df=splg_raw[OHLC_COLS],
            proxy_df=spy[OHLC_COLS],
            anchor_on_open=False,
            notes=splg_note,
        )
        _validate_clean_ohlc(splg_stitched, "SPLG")
        dataset.nyse_frames["SPLG"] = splg_stitched
        if rec_splg:
            dataset.splices.append(rec_splg)
        elif splg_note:
            dataset.splices.append(
                SpliceRecord(
                    target_symbol="SPLG",
                    proxy_symbol=meta.source_symbol if meta else "SPYM",
                    proxy_start=splg_raw.index[0].strftime("%Y-%m-%d"),
                    proxy_end=splg_raw.index[-1].strftime("%Y-%m-%d"),
                    real_start=splg_raw.index[0].strftime("%Y-%m-%d"),
                    scale_factor=1.0,
                    annual_er_deducted=0.0,
                    anchor_method="direct_rename",
                    notes=splg_note,
                )
            )
    else:
        dataset.nyse_frames["SPLG"] = spy[OHLC_COLS].copy()
        dataset.splices.append(
            SpliceRecord(
                target_symbol="SPLG",
                proxy_symbol="SPY",
                proxy_start=spy.index[0].strftime("%Y-%m-%d"),
                proxy_end=spy.index[-1].strftime("%Y-%m-%d"),
                real_start=spy.index[-1].strftime("%Y-%m-%d"),
                scale_factor=1.0,
                annual_er_deducted=0.0,
                anchor_method="full_fallback",
                notes="SPLG empty; fell back to SPY",
            )
        )

    # 5. QQQM <- QQQ (pre-2020-10-13)
    qqqm_raw = tickers["QQQM"][OHLC_COLS].copy()
    qqqm_stitched, rec_qqqm = _stitch_price_series(
        target_symbol="QQQM",
        proxy_symbol="QQQ",
        real_df=qqqm_raw,
        proxy_df=tickers["QQQ"][OHLC_COLS],
        splice_date=pd.Timestamp("2020-10-13"),
        anchor_on_open=False,
    )
    _validate_clean_ohlc(qqqm_stitched, "QQQM")
    dataset.nyse_frames["QQQM"] = qqqm_stitched
    if rec_qqqm:
        dataset.splices.append(rec_qqqm)

    # 6. GLDM <- GLD (pre-2018-06-25)
    gldm_raw = tickers["GLDM"][OHLC_COLS].copy()
    gldm_stitched, rec_gldm = _stitch_price_series(
        target_symbol="GLDM",
        proxy_symbol="GLD",
        real_df=gldm_raw,
        proxy_df=tickers["GLD"][OHLC_COLS],
        splice_date=pd.Timestamp("2018-06-25"),
        anchor_on_open=False,
    )
    _validate_clean_ohlc(gldm_stitched, "GLDM")
    dataset.nyse_frames["GLDM"] = gldm_stitched
    if rec_gldm:
        dataset.splices.append(rec_gldm)

    # 6b. SCHG <- QQQ (pre-launch, Roth-safe growth ETF)
    if "SCHG" in tickers and not tickers["SCHG"].empty:
        schg_raw = tickers["SCHG"][OHLC_COLS].copy()
        schg_stitched, rec_schg = _stitch_price_series(
            target_symbol="SCHG",
            proxy_symbol="QQQ",
            real_df=schg_raw,
            proxy_df=tickers["QQQ"][OHLC_COLS],
            anchor_on_open=True,
            notes="QQQ growth proxy pre-SCHG launch",
        )
        _validate_clean_ohlc(schg_stitched, "SCHG")
        dataset.nyse_frames["SCHG"] = schg_stitched
        if rec_schg:
            dataset.splices.append(rec_schg)

    # 7. NYSE-aligned BTC-USD / ETH-USD for RH spot comparison and ETF proxies
    btc_nyse = _align_crypto_to_nyse(tickers["BTC-USD"], nyse_sessions)
    eth_nyse = _align_crypto_to_nyse(tickers["ETH-USD"], nyse_sessions)
    _validate_clean_ohlc(btc_nyse, "BTC-USD_NYSE")
    _validate_clean_ohlc(eth_nyse, "ETH-USD_NYSE")
    dataset.nyse_frames["BTC-USD"] = btc_nyse
    dataset.nyse_frames["ETH-USD"] = eth_nyse

    # 8. IBIT <- BTC-USD (2014-09-17..2024-01-10) - 0.25%/yr ER, real IBIT from 2024-01-11
    ibit_raw = tickers["IBIT"][OHLC_COLS].copy()
    btc_proxy_slice = btc_nyse.loc[btc_nyse.index >= pd.Timestamp("2014-09-17")]
    ibit_stitched, rec_ibit = _stitch_price_series(
        target_symbol="IBIT",
        proxy_symbol="BTC-USD",
        real_df=ibit_raw,
        proxy_df=btc_proxy_slice,
        splice_date=pd.Timestamp("2024-01-11"),
        annual_er_drag=0.0025,
        anchor_on_open=True,
        notes="NYSE-aligned BTC-USD (weekend gap in Monday Open) minus 0.25%/yr ER",
    )
    _validate_clean_ohlc(ibit_stitched, "IBIT")
    dataset.nyse_frames["IBIT"] = ibit_stitched
    if rec_ibit:
        dataset.splices.append(rec_ibit)

    # 9. ETHA <- ETH-USD (2017-11-09..2024-07-22) - 0.25%/yr ER, real ETHA from 2024-07-23
    etha_raw = tickers["ETHA"][OHLC_COLS].copy()
    eth_proxy_slice = eth_nyse.loc[eth_nyse.index >= pd.Timestamp("2017-11-09")]
    etha_stitched, rec_etha = _stitch_price_series(
        target_symbol="ETHA",
        proxy_symbol="ETH-USD",
        real_df=etha_raw,
        proxy_df=eth_proxy_slice,
        splice_date=pd.Timestamp("2024-07-23"),
        annual_er_drag=0.0025,
        anchor_on_open=True,
        notes="NYSE-aligned ETH-USD (weekend gap in Monday Open) minus 0.25%/yr ER",
    )
    _validate_clean_ohlc(etha_stitched, "ETHA")
    dataset.nyse_frames["ETHA"] = etha_stitched
    if rec_etha:
        dataset.splices.append(rec_etha)

    for sym, df in sorted(dataset.nyse_frames.items()):
        dataset.coverage[sym] = {
            "rows": len(df),
            "start": df.index[0].strftime("%Y-%m-%d"),
            "end": df.index[-1].strftime("%Y-%m-%d"),
            "div_events": int((df["Dividends"] > 0.0).sum()),
            "raw_split_events": int((df["Stock Splits"] != 0.0).sum()),
        }

    if write_metadata_path is not None:
        write_metadata_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "splits_already_applied_in_ohlc": dataset.splits_already_applied,
            "splices": [asdict(s) for s in dataset.splices],
            "coverage": dataset.coverage,
        }
        write_metadata_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return dataset

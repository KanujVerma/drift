"""Fetch and cache historical daily OHLCV/dividends from yfinance and FRED rates."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CACHE_DIR = REPO_ROOT / "data_cache"

ALL_EQUITY_ETFS: tuple[str, ...] = (
    "SPY",
    "QQQ",
    "VTI",
    "VXUS",
    "EFA",
    "GLD",
    "GLDM",
    "SSO",
    "QLD",
    "SPLG",
    "QQQM",
    "SCHG",
    "BIL",
    "SGOV",
    "IEF",
    "IWM",
    "IBIT",
    "ETHA",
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
SECTOR_ETFS: tuple[str, ...] = (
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
STOCK_UNIVERSE_40: tuple[str, ...] = (
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "META",
    "GOOGL",
    "AVGO",
    "LLY",
    "JPM",
    "XOM",
    "UNH",
    "V",
    "MA",
    "COST",
    "HD",
    "PG",
    "JNJ",
    "ABBV",
    "MRK",
    "CVX",
    "CAT",
    "GE",
    "RTX",
    "LMT",
    "GS",
    "MS",
    "BLK",
    "NFLX",
    "AMD",
    "CRM",
    "ORCL",
    "ADBE",
    "QCOM",
    "TXN",
    "LIN",
    "NEE",
    "UNP",
    "DE",
    "WMT",
    "MCD",
)
CRYPTO_SPOT_TICKERS: tuple[str, ...] = ("BTC-USD", "ETH-USD")
ALL_TICKERS: tuple[str, ...] = ALL_EQUITY_ETFS + CRYPTO_SPOT_TICKERS

# State Street renamed SPLG -> SPYM; fallback cleanly when primary returns empty.
RENAMED_FALLBACKS: dict[str, str] = {
    "SPLG": "SPYM",
}

FRED_SERIES: tuple[str, ...] = ("DTB3", "SOFR")
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"

OHLC_COLUMNS: tuple[str, ...] = (
    "Open",
    "High",
    "Low",
    "Close",
    "Adj Close",
    "Volume",
    "Dividends",
    "Stock Splits",
)


@dataclass(frozen=True)
class TickerFetchMeta:
    """Metadata describing how a ticker CSV was fetched and validated."""

    requested_symbol: str
    source_symbol: str
    status: str
    rows: int
    start_date: str | None
    end_date: str | None
    non_zero_splits: int
    negative_or_zero_prices_dropped: int
    duplicate_dates_dropped: int
    notes: str = ""


@dataclass
class FetchResult:
    """In-memory bundle of cached yfinance ticker frames and FRED rate series."""

    tickers: dict[str, pd.DataFrame] = field(default_factory=dict)
    fred: dict[str, pd.Series] = field(default_factory=dict)
    metadata: dict[str, TickerFetchMeta] = field(default_factory=dict)
    fetched_at_utc: str = ""


def _safe_filename(symbol: str) -> str:
    return symbol.replace("/", "_").replace("^", "IDX_")


def _normalize_yf_frame(raw: pd.DataFrame, symbol: str) -> tuple[pd.DataFrame, int, int]:
    """Normalize yfinance output to naive sorted DatetimeIndex with strict float columns.

    yfinance ``auto_adjust=False`` returns OHLC already adjusted for stock splits
    (while NOT adjusted for dividends) and keeps the raw split ratio in ``Stock Splits``.
    Returns ``(clean_df, duplicates_dropped, bad_price_rows_dropped)``.
    """
    if raw.empty:
        empty = pd.DataFrame(columns=list(OHLC_COLUMNS), dtype=float)
        empty.index = pd.DatetimeIndex([], name="Date")
        return empty, 0, 0

    df = raw.copy()
    # Guard against unexpected MultiIndex columns even with Ticker.history.
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    idx = pd.DatetimeIndex(df.index)
    if idx.tz is not None:
        tz_target = "UTC" if symbol in CRYPTO_SPOT_TICKERS else "America/New_York"
        idx = idx.tz_convert(tz_target).tz_localize(None)
    df.index = idx.normalize()
    df.index.name = "Date"

    for col in OHLC_COLUMNS:
        if col not in df.columns:
            df[col] = 0.0
    df = df.loc[:, list(OHLC_COLUMNS)].copy()

    for col in OHLC_COLUMNS:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["Dividends"] = df["Dividends"].fillna(0.0)
    df["Stock Splits"] = df["Stock Splits"].fillna(0.0)
    df["Volume"] = df["Volume"].fillna(0.0)

    df = df.sort_index()
    dup_count = int(df.index.duplicated(keep="last").sum())
    if dup_count > 0:
        df = df.loc[~df.index.duplicated(keep="last")]

    price_cols = ["Open", "High", "Low", "Close"]
    valid_mask = df[price_cols].notna().all(axis=1) & (df[price_cols] > 0.0).all(axis=1)
    bad_count = int((~valid_mask).sum())
    df = df.loc[valid_mask].copy()

    # Keep Adj Close sane if occasionally missing on the latest intraday/partial row.
    df["Adj Close"] = df["Adj Close"].fillna(df["Close"])

    # Convert explicitly to numpy float64 for pandas 3.x consistency.
    for col in OHLC_COLUMNS:
        df[col] = df[col].astype("float64")

    return df, dup_count, bad_count


def _write_ticker_csv(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df.copy()
    out.index.name = "Date"
    out.to_csv(path, date_format="%Y-%m-%d")


def load_cached_ticker(symbol: str, cache_dir: Path = DEFAULT_CACHE_DIR) -> pd.DataFrame:
    """Load a previously cached ticker CSV into a normalized DataFrame."""
    path = cache_dir / f"{_safe_filename(symbol)}.csv"
    if not path.exists():
        raise FileNotFoundError(f"Cached ticker file missing: {path}")
    raw = pd.read_csv(path, parse_dates=["Date"], index_col="Date")
    df, _, _ = _normalize_yf_frame(raw, symbol)
    return df


def _parse_fred_csv(text: str, series_id: str) -> pd.Series:
    """Parse FRED CSV (supporting both DATE and observation_date headers)."""
    from io import StringIO

    df = pd.read_csv(StringIO(text))
    if df.shape[1] < 2:
        raise ValueError(f"Unexpected FRED CSV format for {series_id}: {list(df.columns)}")
    date_col = df.columns[0]
    val_col = series_id if series_id in df.columns else df.columns[1]
    dates = pd.to_datetime(df[date_col], errors="coerce").dt.normalize()
    values = pd.to_numeric(df[val_col], errors="coerce")
    series = pd.Series(
        values.to_numpy(dtype="float64"), index=pd.DatetimeIndex(dates), name=series_id
    )
    series = series.loc[series.index.notna()].sort_index()
    series = series.loc[~series.index.duplicated(keep="last")]
    series = series.ffill()
    series.index.name = "Date"
    return series


def load_cached_fred(series_id: str, cache_dir: Path = DEFAULT_CACHE_DIR) -> pd.Series:
    """Load a previously cached FRED daily rate CSV as a forward-filled float Series."""
    path = cache_dir / f"FRED_{series_id}.csv"
    if not path.exists():
        raise FileNotFoundError(f"Cached FRED file missing: {path}")
    return _parse_fred_csv(path.read_text(encoding="utf-8"), series_id)


def _fetch_single_ticker(symbol: str) -> tuple[pd.DataFrame, TickerFetchMeta]:
    """Fetch a single ticker from yfinance, handling renamed tickers cleanly."""
    candidates = [symbol]
    if symbol in RENAMED_FALLBACKS:
        candidates.append(RENAMED_FALLBACKS[symbol])

    notes: list[str] = []
    for idx, candidate in enumerate(candidates):
        try:
            raw = yf.Ticker(candidate).history(period="max", auto_adjust=False)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{candidate} error: {exc}")
            continue
        clean, dups, bads = _normalize_yf_frame(raw, symbol)
        if not clean.empty:
            status = "ok" if idx == 0 else f"renamed_fallback_from_{symbol}"
            if idx > 0:
                notes.append(f"{symbol} returned empty; mapped to {candidate}")
            non_zero_splits = int((clean["Stock Splits"] != 0.0).sum())
            meta = TickerFetchMeta(
                requested_symbol=symbol,
                source_symbol=candidate,
                status=status,
                rows=len(clean),
                start_date=clean.index[0].strftime("%Y-%m-%d"),
                end_date=clean.index[-1].strftime("%Y-%m-%d"),
                non_zero_splits=non_zero_splits,
                negative_or_zero_prices_dropped=bads,
                duplicate_dates_dropped=dups,
                notes="; ".join(notes),
            )
            return clean, meta
        notes.append(f"{candidate} returned 0 valid rows")

    empty, _, _ = _normalize_yf_frame(pd.DataFrame(), symbol)
    return (
        empty,
        TickerFetchMeta(
            requested_symbol=symbol,
            source_symbol="",
            status="empty",
            rows=0,
            start_date=None,
            end_date=None,
            non_zero_splits=0,
            negative_or_zero_prices_dropped=0,
            duplicate_dates_dropped=0,
            notes="; ".join(notes),
        ),
    )


def _fetch_fred_series(series_id: str, cache_dir: Path, timeout: float = 30.0) -> pd.Series:
    url = FRED_CSV_URL.format(series_id=series_id)
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        resp = client.get(url)
        resp.raise_for_status()
        text = resp.text
    series = _parse_fred_csv(text, series_id)
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"FRED_{series_id}.csv").write_text(text, encoding="utf-8")
    return series


def fetch_all_data(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    refresh: bool = False,
    tickers: tuple[str, ...] = ALL_TICKERS,
    fred_series: tuple[str, ...] = FRED_SERIES,
) -> FetchResult:
    """Fetch (or load from cache) all required tickers and FRED series."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    meta_path = cache_dir / "fetch_metadata.json"

    result = FetchResult(fetched_at_utc=datetime.now(UTC).isoformat())

    saved_meta: dict[str, Any] = {}
    if meta_path.exists() and not refresh:
        try:
            saved_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            saved_meta = {}

    for sym in tickers:
        csv_path = cache_dir / f"{_safe_filename(sym)}.csv"
        if not refresh and csv_path.exists():
            df = load_cached_ticker(sym, cache_dir)
            if not df.empty:
                result.tickers[sym] = df
                raw_m = saved_meta.get("tickers", {}).get(sym)
                if isinstance(raw_m, dict):
                    result.metadata[sym] = TickerFetchMeta(**raw_m)
                else:
                    result.metadata[sym] = TickerFetchMeta(
                        requested_symbol=sym,
                        source_symbol=sym,
                        status="cached",
                        rows=len(df),
                        start_date=df.index[0].strftime("%Y-%m-%d"),
                        end_date=df.index[-1].strftime("%Y-%m-%d"),
                        non_zero_splits=int((df["Stock Splits"] != 0.0).sum()),
                        negative_or_zero_prices_dropped=0,
                        duplicate_dates_dropped=0,
                    )
                continue

        logger.info("Fetching yfinance history for %s", sym)
        df, meta = _fetch_single_ticker(sym)
        result.metadata[sym] = meta
        if not df.empty:
            _write_ticker_csv(df, csv_path)
            result.tickers[sym] = df
        else:
            logger.warning("Ticker %s returned no rows: %s", sym, meta.notes)

    for sid in fred_series:
        fpath = cache_dir / f"FRED_{sid}.csv"
        if not refresh and fpath.exists():
            result.fred[sid] = load_cached_fred(sid, cache_dir)
            continue
        logger.info("Fetching FRED series %s", sid)
        result.fred[sid] = _fetch_fred_series(sid, cache_dir)

    payload: dict[str, Any] = {
        "fetched_at_utc": result.fetched_at_utc,
        "splits_already_applied_in_ohlc": True,
        "tickers": {sym: vars(meta) for sym, meta in result.metadata.items()},
        "fred": {
            sid: {
                "rows": int(len(s)),
                "start_date": s.index[0].strftime("%Y-%m-%d") if len(s) else None,
                "end_date": s.index[-1].strftime("%Y-%m-%d") if len(s) else None,
                "non_null_rows": int(s.notna().sum()),
            }
            for sid, s in result.fred.items()
        },
    }
    meta_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return result


def fetch_stock_universe(
    tickers: tuple[str, ...] = STOCK_UNIVERSE_40,
    cache_dir: Path = DEFAULT_CACHE_DIR / "stocks",
    refresh: bool = False,
    throttle_seconds: float = 0.08,
) -> tuple[dict[str, pd.DataFrame], dict[str, TickerFetchMeta]]:
    """Fetch (or load from cache) the exploratory 40 large-cap stock universe."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    meta_path = cache_dir / "fetch_metadata.json"
    saved_meta: dict[str, Any] = {}
    if meta_path.exists() and not refresh:
        try:
            saved_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            saved_meta = {}

    frames: dict[str, pd.DataFrame] = {}
    metas: dict[str, TickerFetchMeta] = {}
    for sym in tickers:
        csv_path = cache_dir / f"{_safe_filename(sym)}.csv"
        if not refresh and csv_path.exists():
            df = load_cached_ticker(sym, cache_dir)
            if not df.empty:
                frames[sym] = df
                raw_m = saved_meta.get("tickers", {}).get(sym)
                if isinstance(raw_m, dict):
                    metas[sym] = TickerFetchMeta(**raw_m)
                else:
                    metas[sym] = TickerFetchMeta(
                        requested_symbol=sym,
                        source_symbol=sym,
                        status="cached",
                        rows=len(df),
                        start_date=df.index[0].strftime("%Y-%m-%d"),
                        end_date=df.index[-1].strftime("%Y-%m-%d"),
                        non_zero_splits=int((df["Stock Splits"] != 0.0).sum()),
                        negative_or_zero_prices_dropped=0,
                        duplicate_dates_dropped=0,
                    )
                continue
        df, meta = _fetch_single_ticker(sym)
        metas[sym] = meta
        if not df.empty:
            _write_ticker_csv(df, csv_path)
            frames[sym] = df
        if throttle_seconds > 0.0:
            time.sleep(throttle_seconds)

    payload: dict[str, Any] = {
        "fetched_at_utc": datetime.now(UTC).isoformat(),
        "splits_already_applied_in_ohlc": True,
        "survivorship_warning": (
            "Exploratory current large-cap constituents ONLY; subject to survivorship bias."
        ),
        "tickers": {sym: vars(m) for sym, m in metas.items()},
    }
    meta_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return frames, metas

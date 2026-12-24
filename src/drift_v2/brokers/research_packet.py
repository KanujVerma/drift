"""Live market/macro/SEC research packet collector for paper-trading decision cycles."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import httpx
import numpy as np
import pandas as pd
import yfinance as yf

from drift_v2.brokers.alpaca_paper import AlpacaPaperAdapter

DEFAULT_DATA_CACHE = Path("/Users/krishverma/drift-v2/data_cache")
DEFAULT_RESEARCH_PACKET = Path("/Users/krishverma/drift-v2/paper_state/research_packet.json")
SEC_USER_AGENT = "DriftV2 research@example.com"
EXTRA_RESEARCH_TICKERS: tuple[str, ...] = ("SPY", "IAU", "DBMF")
_ET_TZ = ZoneInfo("America/New_York")
_XNYS_CAL: Any | None = None


def _get_xnys() -> Any:
    global _XNYS_CAL
    if _XNYS_CAL is None:
        _XNYS_CAL = xcals.get_calendar("XNYS")
    return _XNYS_CAL


def _drop_incomplete_session_bar(
    df: pd.DataFrame,
    *,
    now_utc: datetime | None = None,
    close_lead_minutes: int = 15,
) -> pd.DataFrame:
    """Drop today's partial intraday bar when strictly before XNYS close - lead minutes."""
    if df.empty:
        return df
    ts = pd.Timestamp(now_utc or datetime.now(UTC))
    if ts.tz is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    et_date = ts.tz_convert(_ET_TZ).date()
    cal = _get_xnys()
    et_iso = et_date.isoformat()
    if not bool(cal.is_session(et_iso)):
        return df
    session_close = cal.session_close(et_iso).tz_convert("UTC")
    if ts >= session_close - timedelta(minutes=close_lead_minutes):
        return df
    idx_dates = pd.to_datetime(df.index).date
    mask = idx_dates != et_date
    filtered: pd.DataFrame = df.loc[mask]
    return filtered


def _safe_float(val: float | int | None) -> float | None:
    if val is None:
        return None
    f = float(val)
    return round(f, 6) if math.isfinite(f) else None


def compute_indicators(df: pd.DataFrame) -> dict[str, Any]:
    """Compute SMA(20/60/200), vol(5/20), ATR(14), mom(63/126), and RSI(14) from OHLC bars."""
    if df.empty or "Close" not in df.columns:
        return {"bar_count": 0}
    ordered = df.sort_index()
    close = pd.to_numeric(ordered["Close"], errors="coerce").dropna()
    if close.empty:
        return {"bar_count": 0}
    n = len(close)
    log_ret = np.log(close / close.shift(1)).dropna()
    high = pd.to_numeric(ordered.get("High", close), errors="coerce").reindex(close.index)
    low = pd.to_numeric(ordered.get("Low", close), errors="coerce").reindex(close.index)
    prev_close = close.shift(1)
    tr = pd.concat(
        [(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    atr_14 = tr.rolling(14).mean().iloc[-1] if n >= 14 else None

    delta = close.diff()
    gain = delta.clip(lower=0.0).rolling(14).mean()
    loss = (-delta.clip(upper=0.0)).rolling(14).mean()
    rsi_14: float | None = None
    if n >= 15:
        avg_gain = float(gain.iloc[-1])
        avg_loss = float(loss.iloc[-1])
        if avg_loss == 0.0:
            rsi_14 = 100.0 if avg_gain > 0 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi_14 = 100.0 - (100.0 / (1.0 + rs))

    last_idx = close.index[-1]
    as_of_str = last_idx.date().isoformat() if isinstance(last_idx, pd.Timestamp) else str(last_idx)
    recent_tail = close.tail(60)
    recent_closes = [
        {
            "date": idx.date().isoformat() if isinstance(idx, pd.Timestamp) else str(idx),
            "close": _safe_float(float(val)),
        }
        for idx, val in recent_tail.items()
        if _safe_float(float(val)) is not None
    ]
    return {
        "bar_count": int(n),
        "as_of_date": as_of_str,
        "last_close": _safe_float(float(close.iloc[-1])),
        "recent_closes": recent_closes,
        "sma_20": _safe_float(float(close.rolling(20).mean().iloc[-1])) if n >= 20 else None,
        "sma_60": _safe_float(float(close.rolling(60).mean().iloc[-1])) if n >= 60 else None,
        "sma_200": _safe_float(float(close.rolling(200).mean().iloc[-1])) if n >= 200 else None,
        "vol_5d": (
            _safe_float(float(log_ret.rolling(5).std(ddof=1).iloc[-1] * math.sqrt(252)))
            if len(log_ret) >= 5
            else None
        ),
        "vol_20d": (
            _safe_float(float(log_ret.rolling(20).std(ddof=1).iloc[-1] * math.sqrt(252)))
            if len(log_ret) >= 20
            else None
        ),
        "atr_14": _safe_float(float(atr_14)) if atr_14 is not None else None,
        "mom_63d": (
            _safe_float(float(close.iloc[-1] / close.iloc[-64] - 1.0)) if n >= 64 else None
        ),
        "mom_126d": (
            _safe_float(float(close.iloc[-1] / close.iloc[-127] - 1.0)) if n >= 127 else None
        ),
        "rsi_14": _safe_float(rsi_14),
    }


def _bars_to_dataframe(bars: list[dict[str, Any]]) -> pd.DataFrame:
    if not bars:
        return pd.DataFrame()
    rows = []
    for b in bars:
        ts_raw = str(b.get("t", ""))
        if not ts_raw:
            continue
        ts = pd.Timestamp(ts_raw).tz_convert(None) if "Z" in ts_raw or "+" in ts_raw else (
            pd.Timestamp(ts_raw)
        )
        rows.append(
            {
                "Date": ts.normalize(),
                "Open": float(b["o"]),
                "High": float(b["h"]),
                "Low": float(b["l"]),
                "Close": float(b["c"]),
                "Volume": float(b.get("v", 0.0)),
            }
        )
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).drop_duplicates(subset=["Date"]).set_index("Date").sort_index()
    return df


def _load_cache_csv(symbol: str, cache_dir: Path) -> pd.DataFrame:
    path = cache_dir / f"{symbol.upper()}.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, parse_dates=["Date"]).set_index("Date").sort_index()
    return df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])


def _fetch_yfinance_bars(symbol: str, start: date) -> pd.DataFrame:
    hist = yf.Ticker(symbol.upper()).history(
        start=start.isoformat(), auto_adjust=False
    )
    if hist is None or hist.empty:
        return pd.DataFrame()
    idx = pd.to_datetime(hist.index)
    if idx.tz is not None:
        idx = idx.tz_convert(None)
    hist = hist.copy()
    hist.index = idx.normalize()
    cols = [c for c in ("Open", "High", "Low", "Close", "Volume") if c in hist.columns]
    cleaned: pd.DataFrame = hist[cols].dropna(subset=["Close"]).sort_index()
    return cleaned


async def fetch_symbol_bars(
    adapter: AlpacaPaperAdapter,
    symbol: str,
    *,
    min_bars: int = 260,
    cache_dir: Path = DEFAULT_DATA_CACHE,
    allow_yfinance: bool = True,
    now_utc: datetime | None = None,
) -> tuple[pd.DataFrame, str]:
    """Fetch >=min_bars daily OHLCV via Alpaca IEX, falling back to cache or yfinance."""
    start = date.today() - timedelta(days=440)
    try:
        raw_bars = await adapter.get_daily_bars(symbol, start=start, feed="iex", limit=1000)
        alp_df = _drop_incomplete_session_bar(_bars_to_dataframe(raw_bars), now_utc=now_utc)
        if len(alp_df) >= min_bars:
            return alp_df, "alpaca_iex"
    except Exception:
        alp_df = pd.DataFrame()

    cached = _load_cache_csv(symbol, cache_dir)
    if len(cached) >= min_bars:
        return cached.tail(400), "data_cache_csv"

    if allow_yfinance:
        try:
            yf_df = _drop_incomplete_session_bar(
                await asyncio.to_thread(_fetch_yfinance_bars, symbol, start),
                now_utc=now_utc,
            )
            if len(yf_df) >= min_bars:
                return yf_df, "yfinance"
            if len(yf_df) > len(alp_df) and len(yf_df) > len(cached):
                return yf_df, "yfinance_partial"
        except Exception:
            pass

    if not alp_df.empty:
        return alp_df, "alpaca_iex_partial"
    if not cached.empty:
        return cached.tail(400), "data_cache_csv_partial"
    return pd.DataFrame(), "unavailable"


async def fetch_fred_latest(
    series_id: str,
    *,
    cache_dir: Path = DEFAULT_DATA_CACHE,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fetch latest FRED daily rate (DTB3/SOFR) with local CSV cache fallback."""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    owns = client is None
    http = client or httpx.AsyncClient(timeout=10.0)
    try:
        resp = await http.get(url)
        if resp.status_code == 200 and resp.text:
            lines = [ln.strip() for ln in resp.text.splitlines()[1:] if ln.strip()]
            for ln in reversed(lines):
                parts = ln.split(",")
                if len(parts) == 2 and parts[1] not in ("", "."):
                    return {
                        "series_id": series_id,
                        "date": parts[0],
                        "value_pct": _safe_float(float(parts[1])),
                        "source": "fred_live",
                    }
    except Exception:
        pass
    finally:
        if owns:
            await http.aclose()

    cache_path = cache_dir / f"FRED_{series_id}.csv"
    if cache_path.exists():
        lines = [ln.strip() for ln in cache_path.read_text(encoding="utf-8").splitlines()[1:]]
        for ln in reversed(lines):
            parts = ln.split(",")
            if len(parts) >= 2 and parts[1] not in ("", "."):
                return {
                    "series_id": series_id,
                    "date": parts[0],
                    "value_pct": _safe_float(float(parts[1])),
                    "source": "data_cache_csv",
                }
    return {"series_id": series_id, "date": None, "value_pct": None, "source": "unavailable"}


async def fetch_sec_recent_filings(
    tickers: Iterable[str],
    *,
    max_per_sec: float = 5.0,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Optional SEC EDGAR recent filing check (<=5 req/s, compliant User-Agent)."""
    delay = 1.0 / max(max_per_sec, 0.5)
    headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
    owns = client is None
    http = client or httpx.AsyncClient(timeout=10.0, headers=headers)
    out: dict[str, Any] = {"status": "unavailable", "filings": {}}
    try:
        resp = await http.get("https://www.sec.gov/files/company_tickers.json", headers=headers)
        if resp.status_code != 200:
            out["status"] = f"http_{resp.status_code}"
            return out
        mapping_raw = resp.json()
        cik_map: dict[str, str] = {}
        if isinstance(mapping_raw, dict):
            for entry in mapping_raw.values():
                if isinstance(entry, dict) and entry.get("ticker") and entry.get("cik_str"):
                    cik_map[str(entry["ticker"]).upper()] = str(entry["cik_str"]).zfill(10)
        out["status"] = "ok"
        for sym in sorted({t.upper() for t in tickers}):
            cik = cik_map.get(sym)
            if not cik:
                out["filings"][sym] = {"status": "no_cik_etf_or_unlisted"}
                continue
            await asyncio.sleep(delay)
            try:
                sub = await http.get(
                    f"https://data.sec.gov/submissions/CIK{cik}.json", headers=headers
                )
                if sub.status_code != 200:
                    out["filings"][sym] = {"status": f"http_{sub.status_code}", "cik": cik}
                    continue
                recent = sub.json().get("filings", {}).get("recent", {})
                forms = list(recent.get("form", []))[:3]
                dates = list(recent.get("filingDate", []))[:3]
                out["filings"][sym] = {
                    "status": "ok",
                    "cik": cik,
                    "recent": [
                        {"form": f, "date": d} for f, d in zip(forms, dates, strict=False)
                    ],
                }
            except Exception as exc:
                out["filings"][sym] = {"status": "error", "error": type(exc).__name__}
    except Exception as exc:
        out["status"] = f"error_{type(exc).__name__}"
    finally:
        if owns:
            await http.aclose()
    return out


async def collect_research_packet(
    adapter: AlpacaPaperAdapter,
    tickers: Iterable[str],
    *,
    output_path: Path = DEFAULT_RESEARCH_PACKET,
    cache_dir: Path = DEFAULT_DATA_CACHE,
    min_bars: int = 260,
    fred_enabled: bool = True,
    sec_enabled: bool = True,
    allow_yfinance: bool = True,
) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    """Build and persist the daily research packet (returns packet JSON and raw OHLC frames)."""
    unique_tickers = tuple(dict.fromkeys(t.strip().upper() for t in tickers))
    bars_by_sym: dict[str, pd.DataFrame] = {}
    symbols_payload: dict[str, Any] = {}

    for sym in unique_tickers:
        df, source = await fetch_symbol_bars(
            adapter,
            sym,
            min_bars=min_bars,
            cache_dir=cache_dir,
            allow_yfinance=allow_yfinance,
        )
        bars_by_sym[sym] = df
        indicators = compute_indicators(df)
        indicators["data_source"] = source
        symbols_payload[sym] = indicators

    macro: dict[str, Any] = {}
    if fred_enabled:
        macro["DTB3"] = await fetch_fred_latest("DTB3", cache_dir=cache_dir)
        macro["SOFR"] = await fetch_fred_latest("SOFR", cache_dir=cache_dir)

    sec: dict[str, Any] = (
        await fetch_sec_recent_filings(unique_tickers) if sec_enabled else {"status": "skipped"}
    )

    packet: dict[str, Any] = {
        "schema_version": "1.0",
        "collected_at": datetime.now(UTC).isoformat(),
        "symbols": symbols_payload,
        "macro": macro,
        "sec_edgar": sec,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(packet, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return packet, bars_by_sym

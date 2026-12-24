"""Market data fetching, caching, and proxy-stitching utilities."""

from drift_v2.data.fetcher import (
    ALL_EQUITY_ETFS,
    ALL_TICKERS,
    CRYPTO_SPOT_TICKERS,
    DEFAULT_CACHE_DIR,
    FRED_SERIES,
    RENAMED_FALLBACKS,
    SECTOR_ETFS,
    STOCK_UNIVERSE_40,
    FetchResult,
    fetch_all_data,
    fetch_stock_universe,
    load_cached_fred,
    load_cached_ticker,
)
from drift_v2.data.proxies import (
    SpliceRecord,
    StitchedDataset,
    build_stitched_dataset,
    get_nyse_sessions,
)

__all__ = [
    "ALL_EQUITY_ETFS",
    "ALL_TICKERS",
    "CRYPTO_SPOT_TICKERS",
    "DEFAULT_CACHE_DIR",
    "FRED_SERIES",
    "RENAMED_FALLBACKS",
    "SECTOR_ETFS",
    "STOCK_UNIVERSE_40",
    "FetchResult",
    "SpliceRecord",
    "StitchedDataset",
    "build_stitched_dataset",
    "fetch_all_data",
    "fetch_stock_universe",
    "get_nyse_sessions",
    "load_cached_fred",
    "load_cached_ticker",
]

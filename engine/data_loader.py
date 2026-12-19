"""
DEPRECATED compatibility shim.

All data loading has been consolidated onto ``data.loader`` (with
stale-while-revalidate caching) and technical indicators onto
``analytics.indicators``. New code should import from those modules directly.
"""

import pandas as pd

from data import loader as _loader
from data.loader import (
    INDIAN_WATCHLIST,
    US_WATCHLIST,
    INDIAN_INDICES,
    US_INDICES,
    get_currency_symbol,
    get_stock_info,
    resolve_ticker,
)
from analytics.indicators import add_indicators


def fetch_stock_data(ticker_symbol: str, period: str = "6mo", interval: str = "1d") -> pd.DataFrame:
    """Deprecated wrapper delegating to ``data.loader.load_ohlcv`` with lowercase columns."""
    resolved = _loader.resolve_ticker(ticker_symbol)
    if interval != "1d":
        df = _loader.load_intraday(resolved, interval=interval, period=period)
    else:
        df = _loader.load_ohlcv(resolved, period=period)
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    out.columns = [str(c).lower() for c in out.columns]
    return out


def calculate_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Deprecated wrapper delegating to ``analytics.indicators.add_indicators`` with lowercase columns."""
    if df is None or df.empty or len(df) < 20:
        return df
    work = df.copy()
    rename_map = {
        "open": "Open",
        "high": "High",
        "low": "Low",
        "close": "Close",
        "volume": "Volume",
        "date": "Date",
    }
    work = work.rename(columns={k: v for k, v in rename_map.items() if k in work.columns})
    out = add_indicators(work)
    out.columns = [str(c).lower() for c in out.columns]
    if "macd" in out.columns and "macd_line" not in out.columns:
        out["macd_line"] = out["macd"]
    return out

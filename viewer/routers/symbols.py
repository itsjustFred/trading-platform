"""Viewer ``symbols`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd
from fastapi import (
    APIRouter,
    HTTPException,
    Query,
)
from sqlmodel import SQLModel

from viewer import http_helpers as _vh
from viewer.http_helpers import logger

router = APIRouter()



class SymbolsResponse(SQLModel):
    symbols: list[str]
    categories: dict[str, list[str]]

class BenchmarkPoint(SQLModel):
    time: float
    equity: float

class BenchmarkResponse(SQLModel):
    symbol: str
    timeframe: str
    equity: list[BenchmarkPoint]

def _symbols_payload() -> dict[str, Any]:
    return _vh._get_data_views().get("symbols_payload", {"symbols": [], "categories": {}})

@router.get("/api/symbols", response_model=SymbolsResponse)
async def list_symbols() -> SymbolsResponse:
    payload = await asyncio.to_thread(_symbols_payload)
    return SymbolsResponse(
        symbols=list(payload.get("symbols", [])),
        categories=dict(payload.get("categories", {})),
    )

_BENCHMARK_AGG = {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "volume": "sum",
}

def _resample_to_daily(df: pd.DataFrame) -> pd.DataFrame:
    """Resample an intraday frame to daily bars keyed by a `timestamp` column."""
    daily = (
        df.set_index("timestamp")
        .resample("1D")
        .agg(_BENCHMARK_AGG)
        .dropna()
        .reset_index()
    )
    return daily.rename(columns={"index": "timestamp"})

def _load_benchmark_daily_df(symbol: str, timeframe: str) -> tuple[pd.DataFrame | None, str]:
    """Frame for a benchmark request; intraday sources are resampled to 1d."""
    df = _vh.legacy_viewer._load_ohlcv_df(symbol, timeframe)
    if df is not None:
        return df, timeframe

    if timeframe != "1d":
        return None, timeframe

    for fallback_tf in ["4h", "1h", "15m"]:
        intraday = _vh.legacy_viewer._load_ohlcv_df(symbol, fallback_tf)
        if intraday is None:
            continue
        logger.info("Benchmark %s: using %s resampled to 1d", symbol, fallback_tf)
        return _resample_to_daily(intraday), "1d"
    return None, timeframe

def _filter_benchmark_df(
    df: pd.DataFrame, start: str, end: str
) -> pd.DataFrame:
    """Restrict a benchmark frame to the requested window."""
    if start and "timestamp" in df.columns:
        df = df[df["timestamp"] >= start]
    if end and "timestamp" in df.columns:
        df = df[df["timestamp"] <= end]
    return df

def _benchmark_equity_points(df: pd.DataFrame, initial: float = 100000.0) -> list[BenchmarkPoint]:
    """Buy-and-hold equity curve over the frame's closes."""
    first_close = float(df.iloc[0]["close"])
    shares = initial / first_close

    equity: list[BenchmarkPoint] = []
    for _, row in df.iterrows():
        ts = row["timestamp"]
        unix_ts = ts.timestamp() if hasattr(ts, "timestamp") else pd.Timestamp(ts).timestamp()
        equity.append(BenchmarkPoint(time=float(unix_ts), equity=round(float(row["close"]) * shares, 2)))
    return equity

def _benchmark_payload(
    symbol: str,
    start: str,
    end: str,
    timeframe: str,
) -> BenchmarkResponse:
    timeframe = _vh.normalize_timeframe(timeframe)
    df, timeframe = _load_benchmark_daily_df(symbol, timeframe)
    if df is None:
        raise HTTPException(status_code=404, detail=f"No data for {symbol}/{timeframe}")

    df = _filter_benchmark_df(df, start, end)
    if df.empty:
        raise HTTPException(status_code=404, detail="No data in range")

    return BenchmarkResponse(
        symbol=symbol, timeframe=timeframe, equity=_benchmark_equity_points(df)
    )

@router.get("/api/benchmark/{symbol}")
async def get_benchmark(
    symbol: str,
    start: str = Query(default=""),
    end: str = Query(default=""),
    timeframe: str = Query(default="1d"),
) -> BenchmarkResponse:
    return await asyncio.to_thread(_benchmark_payload, symbol, start, end, timeframe)


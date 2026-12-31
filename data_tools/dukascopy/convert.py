"""Convert raw Dukascopy m1 .bi5 day files into the two-sided dataset frames.

Ported from the out-of-repo pipeline (``~/tools/dukascopy-dl/convert.py``) so
the weekly update runs entirely in-repo. Conventions are unchanged:

- Flat filler minutes (volume 0 and O=H=L=C) are dropped.
- Higher timeframes are resampled from M1, left-closed and left-labelled,
  aligned to 00:00 UTC (H4 bars start at 00/04/08/12/16/20 UTC). Bins without
  any traded minute are omitted.
- W1 bars run Sunday 00:00 UTC to the next Sunday 00:00 UTC and are labelled
  with the starting Sunday.
- BID/ASK are outer-joined on timestamp; each side keeps its own OHLCV columns
  (``bid_open`` … ``ask_volume``), zstd-compressed parquet.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

# The instrument tables live in ``instruments.py``: the weekly-16 canonical
# map plus the full ~1600-instrument feed registry. Re-exported here so
# existing ``convert.INSTRUMENTS`` / ``convert.canonical_symbol`` callers
# keep working.
from data_tools.dukascopy import instruments as _instruments

CANONICAL_ALIASES = _instruments.CANONICAL_ALIASES
CANONICAL_SYMBOLS = _instruments.CANONICAL_SYMBOLS
INSTRUMENTS = _instruments.INSTRUMENTS
canonical_symbol = _instruments.canonical_symbol

# Platform timeframe tokens ("1m", "1h", ...) and the genesis/UI spellings
# ("m1", "h1", ...) the viewer download path and genesis index use. Both
# directions live here so the pipeline whitelist check and the viewer cannot
# drift when a new timeframe is added (#488).
_PLATFORM_TO_GENESIS_TIMEFRAME = {
    "sec": "s1",
    "s1": "s1",
    "tick": "tick",
    "1m": "m1",
    "5m": "m5",
    "15m": "m15",
    "30m": "m30",
    "1h": "h1",
    "4h": "h4",
    "1d": "d1",
    "1w": "w1",
    "mn1": "mn1",
    # ``monthly`` is the constants-layer alias for mn1 (TIMEFRAME_ALIASES /
    # GRID_TIMEFRAME_ALIASES). It is not a platform token, so it is excluded
    # from the reverse map below and pinned as an explicit alias in both
    # directions — otherwise requests spelled "monthly" would be refused
    # even though mn1 is served (#488).
    "monthly": "mn1",
}
_GENESIS_TO_PLATFORM_TIMEFRAME = {
    genesis: platform
    for platform, genesis in _PLATFORM_TO_GENESIS_TIMEFRAME.items()
    if platform not in {"sec", "monthly"}
}
_GENESIS_TO_PLATFORM_TIMEFRAME["monthly"] = "mn1"


def genesis_timeframe_spelling(timeframe: str) -> str:
    """Normalize a platform/raw timeframe spelling to the genesis/UI form."""
    normalized = str(timeframe or "").strip().lower()
    return _PLATFORM_TO_GENESIS_TIMEFRAME.get(normalized, normalized)


def platform_timeframe_spelling(timeframe: str) -> str:
    """Map a genesis/UI timeframe spelling back to the platform token."""
    normalized = str(timeframe or "").strip().lower()
    return _GENESIS_TO_PLATFORM_TIMEFRAME.get(normalized, normalized)


def genesis_spelling_known(timeframe: str) -> bool:
    """Whether ``timeframe``'s genesis spelling is an explicit map entry.

    Passthrough spellings (``2h`` -> ``2h``) are *not* known: a new
    timeframe must add both directions of the alias map or requests in the
    genesis spelling would be refused while the pipeline serves them (#488).
    """
    return genesis_timeframe_spelling(timeframe) in _GENESIS_TO_PLATFORM_TIMEFRAME


REC = np.dtype([("s", ">i4"), ("o", ">i4"), ("c", ">i4"), ("l", ">i4"), ("h", ">i4"), ("v", ">f4")])
# Native-endian view of REC: pandas/numpy take ops reject big-endian buffers.
REC_NATIVE = REC.newbyteorder("<")
AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}

#: The weekly job's published set — unchanged so the cron stays byte-identical.
TIMEFRAMES = ("M1", "M5", "M15", "H1", "H4", "D1", "W1")
#: Every timeframe derivable from stored/fetched M1 (adds M30 and monthly MN1).
RESAMPLED_TIMEFRAMES = ("M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1", "MN1")
#: Tick-native outputs built from the hourly ``*_ticks.bi5`` feed, stored as
#: monthly segment files (``<SYM>_<TF>_<YYYY>_<MM>.parquet``).
TICK_TIMEFRAMES = ("TICK", "S1")
RULES = {
    "M5": "5min",
    "M15": "15min",
    "M30": "30min",
    "H1": "1h",
    "H4": "4h",
    "D1": "1D",
    "W1": "W1",
    "MN1": "MN1",
}
assert set(RULES) == set(RESAMPLED_TIMEFRAMES) - {"M1"}, (
    "RULES must cover every non-M1 resampled timeframe"
)
OHLCV = ("open", "high", "low", "close", "volume")
SIDE_COLUMNS = [f"{side}_{c}" for side in ("bid", "ask") for c in OHLCV]
M1_COLUMNS = ["timestamp", *SIDE_COLUMNS]


def _empty_side_m1() -> pd.DataFrame:
    df = pd.DataFrame(columns=["timestamp", *OHLCV])
    df["timestamp"] = utc_timestamps(df["timestamp"])
    return df


def _price_decimals(factor: int) -> int:
    """Decimal places needed to recover prices; factors are powers of ten."""
    f, digits = factor, 0
    while f > 1:
        if f % 10:
            raise ValueError(f"dukascopy price factor must be a power of ten: {factor}")
        f //= 10
        digits += 1
    if f != 1:
        raise ValueError(f"dukascopy price factor must be a positive power of ten: {factor}")
    return digits


def decode_bi5_day(raw: bytes, day: date, factor: int) -> pd.DataFrame:
    """Decode one LZMA-compressed daily m1 candle .bi5 payload to a side frame.

    ``raw`` is the decompressed record stream; empty input yields an empty
    frame. Raises on a truncated payload.
    """
    if not raw:
        return _empty_side_m1()
    if len(raw) % REC.itemsize:
        raise ValueError(f"{day}: truncated payload ({len(raw)} bytes)")
    a = np.frombuffer(raw, dtype=REC).byteswap().view(REC_NATIVE)
    day0 = np.datetime64(f"{day.isoformat()}T00:00:00", "s")
    digits = _price_decimals(factor)
    df = pd.DataFrame({
        "timestamp": day0 + a["s"].astype("timedelta64[s]"),
        "open": a["o"], "high": a["h"], "low": a["l"], "close": a["c"],
        "volume": a["v"].astype(np.float64),
    })
    flat = (df.volume == 0) & (df.open == df.high) & (df.high == df.low) & (df.low == df.close)
    df = df.loc[~flat].copy()
    for c in ("open", "high", "low", "close"):
        df[c] = (df[c] / factor).round(digits)
    df["volume"] = df["volume"].round(8)
    df["timestamp"] = pd.to_datetime(df["timestamp"]).dt.tz_localize("UTC")
    return df.sort_values("timestamp").reset_index(drop=True)


def _bi5_file_date(path: Path) -> date:
    return date(int(path.parent.parent.name), int(path.parent.name), int(path.stem))


def load_m1_side(
    side_dir: Path,
    factor: int,
    *,
    start: date | None = None,
    end: date | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Load per-side M1 frames from a raw ``<SYM>/<SIDE>/<Y>/<M>/<D>.bi5`` tree.

    ``start``/``end`` bound the *file dates* read (``end`` exclusive), so an
    incremental run decodes only the days it fetched. Returns the frame plus
    the sorted list of days whose file was absent or empty.
    """
    import lzma

    parts, missing = [], []
    for f in sorted(side_dir.glob("*/*/*.bi5")):
        day = _bi5_file_date(f)
        if start is not None and day < start:
            continue
        if end is not None and day >= end:
            continue
        raw = f.read_bytes()
        if not raw:
            missing.append(day.isoformat())
            continue
        buf = lzma.decompress(raw)
        parts.append(decode_bi5_day(buf, day, factor))
    if not parts:
        return _empty_side_m1(), missing
    df = pd.concat(parts, ignore_index=True)
    df = df.sort_values("timestamp")
    if df.timestamp.duplicated().any():
        raise ValueError(f"{side_dir}: duplicate timestamps")
    bad = (df.high < df[["open", "close", "low"]].max(axis=1)) | (
        df.low > df[["open", "close"]].min(axis=1)
    )
    if bad.any():
        raise ValueError(f"{side_dir}: {int(bad.sum())} bars with inconsistent OHLC")
    return df.reset_index(drop=True), missing


def utc_timestamps(column: pd.Series) -> pd.Series:
    """The column as UTC timestamps.

    ``cache=False``: pandas otherwise looks for repeated values to reuse, which
    costs more than converting a column that already holds timestamps.
    """
    return pd.to_datetime(column, utc=True, cache=False)


def resample_side(m1: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample a one-sided M1 frame; ``rule`` is a pandas offset, ``W1`` or ``MN1``."""
    m1 = m1.copy()
    m1["timestamp"] = utc_timestamps(m1["timestamp"])
    s = m1.set_index("timestamp")
    if rule == "W1":
        ts = s.index
        week = ts.normalize() - pd.to_timedelta((ts.dayofweek + 1) % 7, unit="D")
        out = s.groupby(week).agg(AGG)
        out.index.name = "timestamp"
    elif rule == "MN1":
        # Calendar-month bins labelled with the first instant of the month,
        # like the native downloader's ``1MS`` resample. Computed arithmetically
        # (not via ``to_period``) so the UTC tz survives on the labels.
        month = s.index.normalize() - pd.to_timedelta(s.index.day - 1, unit="D")
        out = s.groupby(month).agg(AGG)
        out.index.name = "timestamp"
    else:
        out = s.resample(rule, closed="left", label="left").agg(AGG)
        out = out.dropna(subset=["open"])
    out["volume"] = out["volume"].round(8)
    return out.reset_index()


def combine_sides(bid: pd.DataFrame, ask: pd.DataFrame) -> pd.DataFrame:
    """Outer-join per-side frames into the published two-sided column layout."""
    for df in (bid, ask):
        df["timestamp"] = utc_timestamps(df["timestamp"])
    joined = bid.merge(
        ask,
        on="timestamp",
        how="outer",
        validate="one_to_one",
        suffixes=("_bid", "_ask"),
    )
    rename = {f"{c}_{side}": f"{side}_{c}" for side in ("bid", "ask") for c in OHLCV}
    joined = joined.rename(columns=rename).sort_values("timestamp")
    return joined.reset_index(drop=True)[M1_COLUMNS]


def frames_for(
    bid_m1: pd.DataFrame,
    ask_m1: pd.DataFrame,
    tfs: tuple[str, ...] = RESAMPLED_TIMEFRAMES,
) -> dict[str, pd.DataFrame]:
    """Resampled timeframe frames for one symbol from per-side M1 data."""
    return {
        tf: combine_sides(
            bid_m1 if tf == "M1" else resample_side(bid_m1, RULES[tf]),
            ask_m1 if tf == "M1" else resample_side(ask_m1, RULES[tf]),
        )
        for tf in tfs
    }


def split_combined_m1(combined: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split a stored two-sided M1 frame back into per-side M1 frames.

    Rows where a side's ``open`` is NaN simply did not trade that minute on
    that side, so dropping them loses nothing the resamplers could use.
    """
    for side in ("bid", "ask"):
        cols = [f"{side}_{c}" for c in OHLCV]
        na = combined[cols].isna().sum(axis=1)
        if ((na > 0) & (na < len(OHLCV))).any():
            raise ValueError(f"combined M1 has partial-side NaN rows ({side})")
    bid = combined.loc[combined["bid_open"].notna()].copy()
    ask = combined.loc[combined["ask_open"].notna()].copy()

    def _side(frame: pd.DataFrame, side: str) -> pd.DataFrame:
        out = frame[["timestamp", *[f"{side}_{c}" for c in OHLCV]]].rename(
            columns={f"{side}_{c}": c for c in OHLCV}
        )
        return out.reset_index(drop=True)

    return _side(bid, "bid"), _side(ask, "ask")


def week_floor(ts: pd.Timestamp) -> pd.Timestamp:
    """UTC instant of the Sunday 00:00 opening the W1 bin containing ``ts``."""
    ts = pd.Timestamp(ts)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.normalize() - pd.to_timedelta((ts.dayofweek + 1) % 7, unit="D")


def month_floor(ts: pd.Timestamp) -> pd.Timestamp:
    """UTC instant of the month start opening the MN1 bin containing ``ts``."""
    ts = pd.Timestamp(ts)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.normalize().replace(day=1)


def bin_floor(tf: str, ts: pd.Timestamp) -> pd.Timestamp:
    """Start of the ``tf`` bin containing ``ts`` (UTC, left-labelled)."""
    if tf == "W1":
        return week_floor(ts)
    if tf == "MN1":
        return month_floor(ts)
    rule = RULES[tf]
    ts = pd.Timestamp(ts)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    if rule == "1D":
        return ts.normalize()
    return ts.floor(rule)


def file_entry(df: pd.DataFrame) -> dict:
    if df.empty:
        return {"rows": 0}
    return {
        "rows": len(df),
        "first": str(df.timestamp.iloc[0]),
        "last": str(df.timestamp.iloc[-1]),
        # Stored so manifest-driven listings can report the schema (e.g. the
        # viewer's two-sided ``bid_*``/``ask_*`` marker) without opening the
        # parquet (#507/#488).
        "columns": [str(c) for c in df.columns],
    }


# ─── Hourly tick (.bi5) decoding ────────────────────────────────────────────
#
# ``{code}/{Y}/{m0}/{D}/{HH}h_ticks.bi5`` holds one LZMA stream of 20-byte
# records ``>3i2f`` = ``[ms_delta, ask_raw, bid_raw, ask_vol, bid_vol]`` where
# ``ms_delta`` is the millisecond offset from the hour start. Both offer
# sides travel in the same record, so one fetch serves TICK and S1.

TICK_REC = np.dtype(
    [("ms", ">i4"), ("ask", ">i4"), ("bid", ">i4"), ("ask_vol", ">f4"), ("bid_vol", ">f4")]
)
TICK_REC_NATIVE = TICK_REC.newbyteorder("<")


def _empty_side_ticks() -> pd.DataFrame:
    df = pd.DataFrame(columns=["timestamp", *OHLCV])
    df["timestamp"] = utc_timestamps(df["timestamp"])
    return df


def _tick_side_frame(
    ts: pd.Series, price: np.ndarray, volume: np.ndarray, factor: int
) -> pd.DataFrame:
    """One-sided tick frame: each tick is a degenerate bar (O=H=L=C=price)."""
    digits = _price_decimals(factor)
    valid = price > 0
    df = pd.DataFrame({
        "timestamp": pd.to_datetime(ts[valid], utc=True),
        "open": (price[valid] / factor).round(digits),
        "high": (price[valid] / factor).round(digits),
        "low": (price[valid] / factor).round(digits),
        "close": (price[valid] / factor).round(digits),
        "volume": volume[valid].astype(np.float64).round(8),
    })
    if df.empty:
        return _empty_side_ticks()
    # Several ticks can share a millisecond; keep the last quote and sum the
    # volumes so timestamps stay unique for the store contract.
    df = (
        df.groupby("timestamp", sort=True)
        .agg({"open": "last", "high": "last", "low": "last", "close": "last", "volume": "sum"})
        .reset_index()
    )
    return df.sort_values("timestamp").reset_index(drop=True)


def decode_tick_hour(raw: bytes, hour_start, factor: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Decode one hourly tick payload into ``(bid_ticks, ask_ticks)`` side frames.

    ``hour_start`` is the tz-aware UTC instant the file's ``ms`` offsets are
    relative to. Empty input yields two empty frames; a truncated payload
    raises. Prices are divided by ``factor`` exactly like candle decoding.
    """
    if not raw:
        return _empty_side_ticks(), _empty_side_ticks()
    if len(raw) % TICK_REC.itemsize:
        raise ValueError(f"tick payload truncated ({len(raw)} bytes)")
    a = np.frombuffer(raw, dtype=TICK_REC).byteswap().view(TICK_REC_NATIVE)
    hour_start = pd.Timestamp(hour_start)
    if hour_start.tzinfo is None:
        hour_start = hour_start.tz_localize("UTC")
    else:
        hour_start = hour_start.tz_convert("UTC")
    ts = hour_start + pd.to_timedelta(a["ms"].astype("int64"), unit="ms")
    bid = _tick_side_frame(ts, a["bid"].astype(np.float64), a["bid_vol"], factor)
    ask = _tick_side_frame(ts, a["ask"].astype(np.float64), a["ask_vol"], factor)
    return bid, ask


def _tick_file_hour(path: Path) -> datetime | None:
    """Hour instant a ``<Y>/<M>/<D>/<HH>.bi5`` tick file covers, or None."""
    try:
        return datetime(
            int(path.parent.parent.parent.name),
            int(path.parent.parent.name),
            int(path.parent.name),
            int(path.stem),
            tzinfo=timezone.utc,
        )
    except (ValueError, IndexError):
        return None


def _decode_tick_file(
    path: Path, factor: int, start_ts: pd.Timestamp | None, end_ts: pd.Timestamp | None
) -> tuple[pd.DataFrame, pd.DataFrame] | None:
    """Decoded (bid, ask) frames for one hourly tick file inside the window."""
    import lzma

    hour = _tick_file_hour(path)
    if hour is None:
        return None
    hour_ts = pd.Timestamp(hour)
    if start_ts is not None and hour_ts < start_ts:
        return None
    if end_ts is not None and hour_ts >= end_ts:
        return None
    raw = path.read_bytes()
    if not raw:
        return None
    return decode_tick_hour(lzma.decompress(raw), hour, factor)


def _concat_tick_parts(parts: list[pd.DataFrame]) -> pd.DataFrame:
    if not parts:
        return _empty_side_ticks()
    return (
        pd.concat(parts, ignore_index=True)
        .sort_values("timestamp")
        .reset_index(drop=True)
    )


def load_tick_sides(
    ticks_dir: Path,
    factor: int,
    *,
    start: date | None = None,
    end: date | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load per-side tick frames from a ``<SYM>/ticks/<Y>/<M>/<D>/<HH>.bi5`` tree.

    ``start``/``end`` bound the *hour instants* read (``end`` exclusive), so
    an incremental run decodes only the hours it fetched. Files are named by
    the hour they cover; an absent or empty file contributes nothing.
    """
    start_ts = pd.Timestamp(start.isoformat(), tz="UTC") if start else None
    end_ts = pd.Timestamp(end.isoformat(), tz="UTC") if end else None
    parts_bid: list[pd.DataFrame] = []
    parts_ask: list[pd.DataFrame] = []
    for f in sorted(ticks_dir.glob("*/*/*/*.bi5")):
        decoded = _decode_tick_file(f, factor, start_ts, end_ts)
        if decoded is None:
            continue
        bid, ask = decoded
        if not bid.empty:
            parts_bid.append(bid)
        if not ask.empty:
            parts_ask.append(ask)
    return _concat_tick_parts(parts_bid), _concat_tick_parts(parts_ask)


def tick_frames(bid_ticks: pd.DataFrame, ask_ticks: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """TICK and S1 frames from per-side tick series.

    TICK is the two-sided outer join of the degenerate per-tick bars; S1 is
    the same join after a 1-second OHLCV resample of each side.
    """
    tick = combine_sides(bid_ticks, ask_ticks)
    s1 = combine_sides(
        resample_side(bid_ticks, "1s") if not bid_ticks.empty else _empty_side_ticks(),
        resample_side(ask_ticks, "1s") if not ask_ticks.empty else _empty_side_ticks(),
    )
    return {"TICK": tick, "S1": s1}


def month_segment_label(ts: pd.Timestamp) -> str:
    """``YYYY_MM`` segment label for the month containing ``ts``."""
    ts = pd.Timestamp(ts)
    return f"{ts.year:04d}_{ts.month:02d}"

"""Content hashes for pinned OHLCV windows (#474).

CI syncs only the files a job needs from the R2 mirror, and the weekly
pipeline keeps appending to them — so a file hash would drift every week.
What must stay pinned is the *slice* a test or parity run consumes: the
exact rows of one ``(source, symbol, timeframe, start, end)`` window. This
module defines that slice's canonical form and its SHA-256 so a dataset
change inside the window fails loudly instead of silently re-baselining a
golden.

Canonical form (the hash input):

1. ``frame`` is ``shared.ohlcv_store.read_frame(entry, start=start,
   end=end)`` for the dataset ``find_dataset`` selects — i.e. the exact
   frame the engines consume: lowercase columns, UTC ``timestamp``,
   sorted ascending, ``open``/``high``/``low``/``close``/``volume`` filled
   from the ``bid_*`` side when absent, missing canonical columns present
   as null, ``start``/``end`` applied with the shared inclusive-bound
   convention (a date-only ``end`` covers the whole day).
2. Rows are sorted by ``timestamp`` (stable sort; ``read_frame`` already
   sorts, this makes the recipe independent of caller order) and the
   columns are emitted in lexicographic name order, so row and column
   order cannot change the hash.
3. The frame is serialized to a canonical byte string built here — no
   parquet or Arrow writer is involved, so the hash cannot drift with
   pandas/pyarrow versions (an earlier revision hashed Arrow IPC bytes,
   whose schema carried the writer's ``pandas``/``pyarrow`` version
   metadata; a routine Dependabot bump would have re-pinned every slice
   without any data change). The byte format, per column in name order:

   - ``u32`` little-endian column-name length, then the UTF-8 name;
   - one kind byte: ``T`` (temporal), ``F`` (numeric) or ``S`` (string);
   - ``u32`` little-endian row count (same for every column);
   - payload, ``n_rows`` entries:

     * ``T`` — ``int64`` little-endian nanoseconds since the Unix epoch.
       Any datetime64 dtype/tz is first normalized with
       ``pd.to_datetime(..., utc=True)``; ``NaT`` encodes as the int64
       minimum, matching numpy's ``datetime64`` cast.
     * ``F`` — ``float64`` little-endian IEEE-754. The column is converted
       with ``pd.to_numeric``; every missing value (``NaN``, ``pd.NA``,
       ``None``) and every NaN bit pattern encodes as the canonical NaN
       ``0x7FF8000000000000``. Integers are stored as float64, so an
       int→float dtype change with equal values does not move the hash.
     * ``S`` — per row, ``u32`` little-endian byte length followed by the
       UTF-8 ``str(value)``, or the length ``0xFFFFFFFF`` for a missing
       value. Used for any column that is neither temporal nor numeric.

4. ``sha256`` over the concatenated column encodings, lowercase hex.

Anything that changes the bytes — appended rows *inside* the window,
corrected prices, a renamed column, an added/removed column — changes the
hash. Rows appended *outside* ``[start, end]`` do not, which is what makes
the pin survive the weekly pipeline.
"""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

import numpy as np
import pandas as pd

from shared import ohlcv_store

__all__ = [
    "canonical_slice_bytes",
    "slice_frame",
    "slice_hash",
    "window_slice_hash",
]

_U32 = struct.Struct("<I")
_U8 = struct.Struct("<B")
_NULL_LENGTH = 0xFFFFFFFF  # u32 length sentinel for a missing string
# IEEE-754 quiet NaN, sign 0, exponent all-ones, quiet bit set, payload 0.
_CANONICAL_NAN_BITS = np.uint64(0x7FF8000000000000)


def slice_frame(
    data_root: str | Path,
    *,
    source: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
) -> pd.DataFrame:
    """The engine-view frame for one pinned window.

    ``data_root`` is the OHLCV store's data root (the directory whose
    ``ohlcv`` child holds the sources), matching every ``ohlcv_store``
    entry point. Raises ``LookupError`` when no dataset serves the
    coordinates — a pin against missing data must fail, not hash an empty
    frame.
    """
    entry = ohlcv_store.find_dataset(
        data_root, symbol, timeframe, data_source=source
    )
    # ``data_source`` also matches asset class and region; a pin names one
    # exact source, so any other source's dataset is a miss.
    if entry is not None and entry.source != ohlcv_store.source_name(source):
        entry = None
    if entry is None:
        raise LookupError(
            f"no {source} dataset for {symbol}/{timeframe} under {data_root}"
        )
    frame = ohlcv_store.read_frame(entry, start=start, end=end)
    if frame.empty:
        raise LookupError(
            f"{source} dataset for {symbol}/{timeframe} under {data_root} "
            f"has no rows in {start}..{end}"
        )
    return frame


def _encode_temporal(column: pd.Series) -> bytes:
    """``T`` payload: UTC int64 nanoseconds since the epoch, little-endian."""
    utc = pd.to_datetime(column, utc=True)
    naive_utc = utc.dt.tz_localize(None)
    nanos = naive_utc.to_numpy(dtype="datetime64[ns]").astype("int64")
    return np.asarray(nanos, dtype="<i8").tobytes()


def _encode_numeric(column: pd.Series) -> bytes:
    """``F`` payload: canonical-NaN float64 little-endian values."""
    values = pd.to_numeric(column, errors="raise").astype("float64")
    floats = np.ascontiguousarray(
        values.to_numpy(dtype="float64", na_value=np.nan), dtype="<f8"
    )
    # Write the NaN bit pattern explicitly: ``np.float64(np.nan)`` is not
    # guaranteed to be 0x7FF8000000000000 on every platform/version.
    bits = floats.view("<u8")
    bits = np.where(np.isnan(floats), _CANONICAL_NAN_BITS, bits)
    return np.ascontiguousarray(bits, dtype="<u8").tobytes()


def _encode_string(column: pd.Series) -> bytes:
    """``S`` payload: u32 length + UTF-8 bytes per row; 0xFFFFFFFF = null."""
    parts: list[bytes] = []
    for value in column:
        if pd.isna(value):
            parts.append(_U32.pack(_NULL_LENGTH))
            continue
        encoded = str(value).encode("utf-8")
        parts.append(_U32.pack(len(encoded)) + encoded)
    return b"".join(parts)


def _encode_column(name: str, column: pd.Series) -> bytes:
    name_bytes = name.encode("utf-8")
    head = _U32.pack(len(name_bytes)) + name_bytes
    if pd.api.types.is_datetime64_any_dtype(column.dtype):
        return head + _U8.pack(ord("T")) + _U32.pack(len(column)) + _encode_temporal(column)
    try:
        payload = _encode_numeric(column)
        kind = "F"
    except (TypeError, ValueError, OverflowError):
        payload = _encode_string(column)
        kind = "S"
    return head + _U8.pack(ord(kind)) + _U32.pack(len(column)) + payload


def canonical_slice_bytes(frame: pd.DataFrame) -> bytes:
    """Serialize ``frame`` in the canonical form documented above."""
    if "timestamp" not in frame.columns:
        raise ValueError("canonical_slice_bytes requires a 'timestamp' column")
    ordered = frame.sort_values("timestamp", kind="stable").reset_index(
        drop=True
    )
    ordered = ordered[sorted(ordered.columns)]
    return b"".join(
        _encode_column(str(name), ordered[name]) for name in ordered.columns
    )


def slice_hash(
    frame: pd.DataFrame,
) -> str:
    """SHA-256 (hex) of the canonical serialization of ``frame``."""
    return hashlib.sha256(canonical_slice_bytes(frame)).hexdigest()


def window_slice_hash(
    data_root: str | Path,
    *,
    source: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
) -> str:
    """``slice_hash`` of the ``(source, symbol, timeframe, start, end)`` window."""
    return slice_hash(
        slice_frame(
            data_root,
            source=source,
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
        )
    )

"""Content hashes for pinned OHLCV windows (#474).

CI syncs only the files a job needs from the R2 mirror, and the weekly
pipeline keeps appending to them — so a file hash would drift every week.
What must stay pinned is the *slice* a test or parity run consumes: the
exact rows of one ``(source, symbol, timeframe, start, end)`` window. This
module defines that slice's canonical form and its SHA-256 so a dataset
change inside the window fails loudly instead of silently re-baselining a
golden.

Canonical form (the hash input, in order):

1. ``frame`` is ``shared.ohlcv_store.read_frame(entry, start=start,
   end=end)`` for the dataset ``find_dataset`` selects — i.e. the exact
   frame the engines consume: lowercase columns, UTC ``timestamp``
   (``datetime64[ns, UTC]``), sorted ascending, ``open``/``high``/``low``/
   ``close``/``volume`` filled from the ``bid_*`` side when absent, missing
   canonical columns present as null, ``start``/``end`` applied with the
   shared inclusive-bound convention (a date-only ``end`` covers the whole
   day).
2. Rows are sorted by ``timestamp`` (stable sort; ``read_frame`` already
   sorts, this makes the recipe independent of caller order) and the
   columns are reordered lexicographically, so parquet column order cannot
   change the hash.
3. The frame is converted with ``pyarrow.Table.from_pandas(...,
   preserve_index=False)`` — dtypes are whatever the store read produced
   (``float64`` prices/volume, ``timestamp[ns, UTC]``), not re-coerced —
   and serialized as an Arrow IPC stream. Nulls (including the ``pd.NA``
   canonical columns) serialize deterministically.
4. ``sha256`` over the IPC bytes, lowercase hex.

Anything that changes the bytes — appended rows *inside* the window,
corrected prices, a dtype change, a renamed column — changes the hash. Rows
appended *outside* ``[start, end]`` do not, which is what makes the pin
survive the weekly pipeline.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd
import pyarrow as pa

from shared import ohlcv_store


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


def canonical_slice_bytes(frame: pd.DataFrame) -> bytes:
    """Serialize ``frame`` in the canonical form documented above."""
    ordered = frame.sort_values("timestamp", kind="stable").reset_index(
        drop=True
    )
    ordered = ordered[sorted(ordered.columns)]
    table = pa.Table.from_pandas(ordered, preserve_index=False)
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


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

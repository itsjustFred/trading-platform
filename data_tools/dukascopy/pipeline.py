"""Incremental update of the canonical Dukascopy dataset.

The dataset is the ``dukascopy`` source of the shared OHLCV store
(:mod:`shared.ohlcv_store`): ``update_dataset`` takes the store's
``data_root`` and reads/writes ``<data_root>/ohlcv/dukascopy/`` — the same
tree mirrored to the ``tp-ohlcv`` R2 bucket::

    <data_root>/ohlcv/dukascopy/manifest.json
    <data_root>/ohlcv/dukascopy/<SYM>/<SYM>_<TF>.parquet   TF in M1 M5 M15 H1 H4 D1 W1

All path and manifest access goes through ``shared.ohlcv_store``; the only
manifest write is the final atomic publish under the per-source manifest
lock.

Each run reads ``manifest.json``, verifies every published file still matches
its manifest entry (a crash between renames and the manifest write is
repaired from the stored M1 when it validates and strictly extends the
manifest span; a missing or shrunk M1 fails the run), fetches bi5 day files
from each
symbol's last M1 timestamp to the last complete UTC day, merges them into M1
without duplicate bars at the seam, re-resamples the higher timeframes from
the first affected bin, validates every frame — including the market-closed
gap check — then publishes staged files atomically with ``manifest.json``
written last. ``full=True`` rebuilds every symbol from :data:`DATASET_START`,
ignoring stored M1 and the raw cache. Nothing is published when any symbol
fails validation, fetch or gap check.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
import re
import stat as stat_mod
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    import pyarrow.parquet as pq

from data_tools.dukascopy import calendar as duk_calendar
from data_tools.dukascopy import convert, fetch, instruments, validate
from data_tools.dukascopy.convert import (
    CANONICAL_SYMBOLS,
    RESAMPLED_TIMEFRAMES,
    TICK_TIMEFRAMES,
    TIMEFRAMES,
)
from shared import ohlcv_store

#: Platform timeframe strings the pipeline can serve: every M1-resampled
#: timeframe plus the tick-native TICK/S1 pair, derived from the bi5 file
#: tokens so the two spellings cannot drift apart.
TIMEFRAME_WHITELIST = frozenset(
    ohlcv_store.platform_timeframe(token)
    for token in (*RESAMPLED_TIMEFRAMES, *TICK_TIMEFRAMES)
)

# The viewer validates download requests by mapping genesis spellings (m1,
# h1, ...) back to these platform tokens; a new timeframe without an explicit
# spelling alias would be refused even though the pipeline serves it (#488).
assert all(
    convert.genesis_spelling_known(token)
    and convert.platform_timeframe_spelling(convert.genesis_timeframe_spelling(token))
    == token
    for token in TIMEFRAME_WHITELIST
), "TIMEFRAME_WHITELIST token missing a genesis/platform spelling alias"

logger = logging.getLogger(__name__)

#: The OHLCV store source this pipeline owns.
SOURCE = "dukascopy"

# ``update_dataset`` honours the scope fields in ``SCOPED_FETCH_PARAMS``:
# ``timeframes`` selects the candle-resample and tick-native outputs.
# ``price_type``/``merge_tick``/``merge_s1`` are accepted for signature
# compatibility but do not change the published two-sided layout, so they
# are deliberately NOT scope: keying single-flight on them would split
# identical downloads into redundant concurrent runs. The viewer's
# single-flight key (``viewer/main.py``
# ``_download_request_key_for_source``) keys on exactly these fields via
# ``supports_scoped_fetch`` (#488).

#: First day of the published dataset (matches the R2 mirror).
DATASET_START = date(2015, 1, 1)
MANIFEST_NAME = "manifest.json"

# Every instrument the pipeline can emit must classify in the store's
# dukascopy fallback, or manifests would publish with an empty asset_class.
assert all(
    ohlcv_store.default_asset_class(SOURCE, s) for s in CANONICAL_SYMBOLS
), "dukascopy instruments missing a store asset class"

#: ``--full`` refuses to publish when the rebuilt M1 has fewer than this
#: fraction of the rows the manifest claimed — a guard against a truncated
#: fetch silently shrinking the dataset.
FULL_MIN_ROW_RATIO = 0.9

FetchFn = Callable[[Path, str, date, date], "fetch.FetchStats"]


class IncompleteFetchError(RuntimeError):
    """One or more bi5 day files could not be fetched or a frame failed validation."""


class CutoverRefusedError(RuntimeError):
    """Parquet data exists but the manifest is missing/empty.

    Almost always means the documented cutover move has not happened yet;
    running anyway would silently refetch the full history since
    ``DATASET_START``. ``--bootstrap`` is the explicit override.
    """


@dataclass
class SymbolReport:
    symbol: str
    dukascopy_symbol: str = ""
    status: str = "pending"  # updated | up-to-date | failed | incomplete
    fetched_files: int = 0
    new_m1_rows: int = 0
    one_sided_rows: dict[str, int] = field(default_factory=dict)
    error: str = ""
    file_entries: dict[str, dict] = field(default_factory=dict)
    missing_days: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class UpdateReport:
    root: Path
    symbols: list[SymbolReport] = field(default_factory=list)
    manifest_written: bool = False
    published: list[str] = field(default_factory=list)  # paths relative to root

    @property
    def ok(self) -> bool:
        return all(s.status in {"updated", "up-to-date"} for s in self.symbols)


def asset_class_for(symbol: str) -> str:
    """Canonical asset class for ``symbol``.

    Registry instruments carry their derived/declared class; anything else
    falls back to the store's dukascopy table.
    """
    inst = instruments.resolve(symbol)
    if inst is not None and inst.asset_class:
        return inst.asset_class
    return ohlcv_store.default_asset_class(SOURCE, symbol)


def _source_dir(data_root: Path) -> Path:
    return ohlcv_store.source_dir(data_root, SOURCE)


def _file_path(data_root: Path, symbol: str, tf: str) -> Path:
    """Store path for ``{symbol}_{tf}.parquet`` (``tf`` is a file token)."""
    return ohlcv_store.data_path(
        data_root, SOURCE, symbol, ohlcv_store.platform_timeframe(tf)
    )


#: ``{symbol}_{TF}_{YYYY}_{MM}.parquet`` — monthly segment files are only
#: used by the tick-native timeframes (TICK/S1).
_SEGMENT_FILE_RE = re.compile(r"^(.+)_(\d{4})_(\d{2})\.parquet$")
_SEGMENTED_TOKENS = frozenset(TICK_TIMEFRAMES)


def _segment_path(
    data_root: Path, symbol: str, tf: str, segment: str
) -> Path | None:
    """Store path for a monthly segment file, or None for non-segment TFs."""
    if tf not in _SEGMENTED_TOKENS:
        return None
    return ohlcv_store.data_path(
        data_root,
        SOURCE,
        symbol,
        ohlcv_store.platform_timeframe(tf),
        segment=segment,
    )


def _manifest_file_path(data_root: Path, symbol: str, fname: str) -> Path | None:
    """Store path for a manifest ``files`` key, or None for foreign names."""
    for tf in RESAMPLED_TIMEFRAMES:
        if fname == f"{symbol}_{tf}.parquet":
            return _file_path(data_root, symbol, tf)
    for tf in _SEGMENTED_TOKENS:
        match = _SEGMENT_FILE_RE.match(fname)
        if match and fname.startswith(f"{symbol}_{tf}_"):
            return _segment_path(data_root, symbol, tf, f"{match.group(2)}_{match.group(3)}")
    return None


def _m1_edge_ts(entry: dict, symbol: str, key: str) -> pd.Timestamp | None:
    files = entry.get("files") or {}
    info = files.get(f"{symbol}_M1.parquet") or {}
    if not info.get(key):
        return None
    ts = pd.to_datetime(str(info[key]), utc=True, errors="coerce")
    return None if pd.isna(ts) else pd.Timestamp(ts)


def _m1_last_ts(entry: dict, symbol: str) -> pd.Timestamp | None:
    return _m1_edge_ts(entry, symbol, "last")


def _m1_first_ts(entry: dict, symbol: str) -> pd.Timestamp | None:
    return _m1_edge_ts(entry, symbol, "first")


def _fingerprint(df: pd.DataFrame) -> int:
    """Dtype-stable content hash used to detect whether a rewrite is needed."""
    h = hashlib.blake2b(digest_size=16)
    ts = (
        pd.to_datetime(df["timestamp"], utc=True)
        .dt.as_unit("ms")
        .astype("int64")
        .to_numpy()
    )
    h.update(np.ascontiguousarray(ts).tobytes())
    for c in df.columns:
        if c == "timestamp":
            continue
        vals = pd.to_numeric(df[c], errors="coerce").to_numpy(dtype="float64")
        # NaN payloads differ between writers (IEEE-754 leaves payload bits
        # unspecified); hashing raw bytes would report a spurious diff and
        # rewrite the file on every run. Assigning np.nan writes the
        # canonical quiet-NaN pattern regardless of the incoming payload.
        nan_mask = np.isnan(vals)
        if nan_mask.any():
            vals = vals.copy()
            vals[nan_mask] = np.nan
        h.update(np.ascontiguousarray(vals).tobytes())
    return int.from_bytes(h.digest(), "little")


def _read_parquet(path: Path) -> pd.DataFrame | None:
    if not path.exists():
        return None
    return pd.read_parquet(path)


#: Plain OHLCV columns a single-side store writer (viewer JForex/native
#: downloads via ``downloaders/base._merge_and_store_single_file``) leaves
#: beside the two-sided ``bid_*``/``ask_*`` columns. Derived from
#: ``convert.OHLCV`` so the two lists can never drift apart.
_PLAIN_OHLCV_COLUMNS = list(convert.OHLCV)


def _canonical_stored_m1(df: pd.DataFrame, *, context: str) -> pd.DataFrame:
    """Stored M1 in the pipeline's two-sided column layout.

    Other writers into this source store single-side bars as plain
    ``open``..``volume`` columns, leaving rows whose ``bid_*``/``ask_*``
    columns are all NaN — rows ``split_combined_m1`` would silently drop.
    The store's readers treat the plain columns as the canonical
    bid-equivalent series (``ohlcv_store.normalize_ohlcv_frame``), so they
    are mapped onto the bid side and the minutes survive as ordinary
    one-sided rows.

    Anything the pipeline cannot represent faithfully — unexpected
    columns, a partially-present side, plain values on a row that also
    carries side data, or rows that stay both-sides-NaN — raises, so the
    run fails loudly instead of publishing a lossy M1.
    """
    allowed = {"timestamp", *convert.M1_COLUMNS, *_PLAIN_OHLCV_COLUMNS}
    extra = sorted(c for c in df.columns if c not in allowed)
    if extra:
        raise ValueError(f"{context}: unexpected columns {extra}")
    out = df.copy()
    bid_cols = [f"bid_{c}" for c in _PLAIN_OHLCV_COLUMNS]
    ask_cols = [f"ask_{c}" for c in _PLAIN_OHLCV_COLUMNS]
    side_cols = [*bid_cols, *ask_cols]
    present_side = [c for c in side_cols if c in out.columns]
    if present_side and len(present_side) != len(side_cols):
        missing_side = sorted(set(side_cols) - set(present_side))
        raise ValueError(f"{context}: partial side columns {missing_side}")
    if not present_side:
        # Plain-only frame (e.g. a native single-side download): every row
        # becomes a bid-side one-sided row.
        missing_plain = [c for c in _PLAIN_OHLCV_COLUMNS if c not in out.columns]
        if missing_plain:
            raise ValueError(f"{context}: missing columns {missing_plain}")
        for c in _PLAIN_OHLCV_COLUMNS:
            out[f"bid_{c}"] = out[c]
            out[f"ask_{c}"] = np.nan
    elif all(c in out.columns for c in _PLAIN_OHLCV_COLUMNS):
        bid_absent = out[bid_cols].isna().all(axis=1)
        ask_absent = out[ask_cols].isna().all(axis=1)
        plain_full = out[_PLAIN_OHLCV_COLUMNS].notna().all(axis=1)
        mask = bid_absent & ask_absent & plain_full
        conflicted = int((plain_full & ~mask).sum())
        if conflicted:
            raise ValueError(
                f"{context}: {conflicted} row(s) carry plain "
                "open..volume values together with side columns"
            )
        for c in _PLAIN_OHLCV_COLUMNS:
            out.loc[mask, f"bid_{c}"] = out.loc[mask, c]
    missing = [c for c in convert.M1_COLUMNS if c not in out.columns]
    if missing:
        raise ValueError(f"{context}: missing columns {missing}")
    return out[convert.M1_COLUMNS]


def _read_stored_m1(data_root: Path, symbol: str) -> pd.DataFrame | None:
    """Stored M1 normalized to the two-sided layout and contract-validated.

    Returns None when the file is absent or empty. Raises on content the
    pipeline cannot represent faithfully — the caller turns that into a
    failed symbol, so nothing lossy is ever published or uploaded.
    """
    df = _read_parquet(_file_path(data_root, symbol, "M1"))
    if df is None or df.empty:
        return df
    canonical = _canonical_stored_m1(df, context=f"{symbol} stored M1")
    validate.validate_frame(canonical, context=f"{symbol} stored M1")
    return canonical


def _parquet_footer(path: Path) -> dict | None:
    """``rows``/``first``/``last`` from parquet metadata, or None if unreadable."""
    import pyarrow.parquet as pq

    try:
        pf = pq.ParquetFile(path)
    except Exception:  # noqa: BLE001 - any read failure is a consistency problem
        return None
    md = pf.metadata
    names = list(pf.schema_arrow.names)
    if "timestamp" not in names:
        return {"rows": md.num_rows}
    if md.num_rows == 0:
        return {"rows": 0}
    idx = names.index("timestamp")
    # Frames are written time-sorted: first/last live in the outer row groups.
    first_stats = md.row_group(0).column(idx).statistics
    last_stats = md.row_group(md.num_row_groups - 1).column(idx).statistics
    if (
        first_stats is None
        or last_stats is None
        or not getattr(first_stats, "has_min_max", False)
        or not getattr(last_stats, "has_min_max", False)
    ):
        return {"rows": md.num_rows, **_edge_timestamps(pf)}
    return {
        "rows": md.num_rows,
        "first": str(pd.to_datetime(first_stats.min, utc=True)),
        "last": str(pd.to_datetime(last_stats.max, utc=True)),
    }


def _edge_timestamps(pf: pq.ParquetFile) -> dict[str, str]:
    """``first``/``last`` timestamps read from the outer row groups.

    Fallback for files written without column statistics: frames are stored
    time-sorted, so the span lives in the first and last row groups.
    """
    try:
        first = (
            pf.read_row_group(0, columns=["timestamp"]).column("timestamp")[0].as_py()
        )
        last = (
            pf.read_row_group(pf.metadata.num_row_groups - 1, columns=["timestamp"])
            .column("timestamp")[-1]
            .as_py()
        )
    except Exception:  # noqa: BLE001 - unreadable edges just skip the span check
        return {}
    return {
        "first": str(pd.to_datetime(first, utc=True)),
        "last": str(pd.to_datetime(last, utc=True)),
    }


def _file_drift_problem(path: Path, info: dict) -> str | None:
    """Drift description for one manifest file, or None when it matches."""
    footer = _parquet_footer(path)
    if footer is None:
        return "unreadable"
    if footer.get("rows") != info.get("rows"):
        return f"rows {footer.get('rows')} != manifest {info.get('rows')}"
    if "first" in footer and (
        footer.get("first") != info.get("first")
        or footer.get("last") != info.get("last")
    ):
        return "span mismatch"
    return None


def _entry_file_problems(
    data_root: Path, symbol: str, entry: dict
) -> list[tuple[str, str]]:
    """``(filename, problem)`` for every manifest file that is missing or drifted."""
    problems: list[tuple[str, str]] = []
    for fname, info in (entry.get("files") or {}).items():
        # Tick-native monthly segments cannot be rebuilt from M1: a drifted
        # segment is reported by ``verify_manifest`` after publish rather
        # than silently "repaired" into wrong data here.
        if _SEGMENT_FILE_RE.match(str(fname)):
            continue
        path = _manifest_file_path(data_root, symbol, str(fname))
        if path is None:
            # Not a pipeline-owned file (e.g. a viewer-written M30): the
            # store's own manifest checks cover it; it is not drift.
            continue
        if not path.exists():
            problems.append((fname, "missing file"))
            continue
        problem = _file_drift_problem(path, info)
        if problem is not None:
            problems.append((fname, problem))
    return problems


def _tmp_sibling(final: Path, prefix: str) -> Path:
    """Empty temp file next to ``final`` with mode ``0666 & ~umask``.

    The name comes from ``ohlcv_store.temp_sibling`` so the store and this
    pipeline share ONE publish-temp contract — orphan cleanup and the
    store's own sweeps recognise the same files (#488). ``open()`` creates
    the file exclusively so the kernel applies the process umask —
    ``mkstemp`` hard-codes 0600, and the parquet/json writers truncate the
    file in place, preserving the mode.
    """
    # The pid in the name lets _clean_stale_tmps tell a dead run's leftovers
    # from a concurrent live run's in-flight temps (#488).
    tmp = ohlcv_store.temp_sibling(final)
    try:
        open(tmp, "xb").close()
        return tmp
    except FileExistsError:
        # A same-named orphan can survive pid reuse; mkstemp gives a unique
        # sibling the orphan regex still recognises.
        pass
    fd, name = tempfile.mkstemp(
        prefix=prefix + f"{os.getpid()}.", suffix=".tmp", dir=str(final.parent)
    )
    os.close(fd)
    tmp = Path(name)
    tmp.unlink()
    open(tmp, "xb").close()
    return tmp


def _publish_mode(final: Path, tmp: Path) -> int:
    """Mode for a published file: keep the existing file's mode, else the temp's."""
    try:
        return stat_mod.S_IMODE(final.stat().st_mode)
    except OSError:
        return stat_mod.S_IMODE(tmp.stat().st_mode)


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_parquet_tmp(df: pd.DataFrame, final: Path) -> Path:
    """Write ``df`` to a temp sibling of ``final``; caller renames to publish."""
    tmp = _tmp_sibling(final, final.name + ".")
    try:
        df.reset_index(drop=True).to_parquet(tmp, index=False, compression="zstd")
        _fsync_file(tmp)
        os.chmod(tmp, _publish_mode(final, tmp))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _merge_side(stored: pd.DataFrame, fresh: pd.DataFrame) -> pd.DataFrame:
    """Append ``fresh`` M1 rows onto ``stored``; fresh wins on timestamp ties."""
    for name, df in (("stored", stored), ("fresh", fresh)):
        if df["timestamp"].duplicated().any():
            raise ValueError(f"{name} M1 frame has duplicate timestamps")
    if stored.empty:
        return fresh.reset_index(drop=True)
    if fresh.empty:
        return stored.reset_index(drop=True)
    kept = stored[~stored["timestamp"].isin(fresh["timestamp"])]
    merged = pd.concat([kept, fresh], ignore_index=True)
    merged = merged.sort_values("timestamp").reset_index(drop=True)
    merged["timestamp"] = pd.to_datetime(merged["timestamp"], utc=True)
    return merged


def _resample_all(bid_m1: pd.DataFrame, ask_m1: pd.DataFrame, tf: str) -> pd.DataFrame:
    if tf == "M1":
        return convert.combine_sides(bid_m1, ask_m1)
    rule = convert.RULES[tf]
    return convert.combine_sides(
        convert.resample_side(bid_m1, rule), convert.resample_side(ask_m1, rule)
    )


def _higher_tf_frame(
    existing: pd.DataFrame | None,
    bid_m1: pd.DataFrame,
    ask_m1: pd.DataFrame,
    tf: str,
    cutoff: pd.Timestamp,
) -> pd.DataFrame:
    """Stored bins before ``cutoff`` plus the resampled tail at/after it.

    ``existing`` must be a non-empty stored frame: a missing higher-TF file
    has to be rebuilt from the whole M1 history by the caller, since the
    ``bid_m1``/``ask_m1`` slices here may cover only the fetch tail.
    """
    if existing is None or existing.empty:
        raise ValueError("missing higher-TF frame must be rebuilt from full M1")
    rule = convert.RULES[tf]
    tail_bid = bid_m1.loc[bid_m1["timestamp"] >= cutoff]
    tail_ask = ask_m1.loc[ask_m1["timestamp"] >= cutoff]
    tail = convert.combine_sides(
        tail_bid if tail_bid.empty else convert.resample_side(tail_bid, rule),
        tail_ask if tail_ask.empty else convert.resample_side(tail_ask, rule),
    )
    head = existing.loc[existing["timestamp"] < cutoff]
    if head.empty:
        return tail
    out = pd.concat([head, tail], ignore_index=True)
    out = out.sort_values("timestamp").reset_index(drop=True)
    out["timestamp"] = pd.to_datetime(out["timestamp"], utc=True)
    return out


def _published_last_ts(
    entry: dict,
    symbol: str,
    last_ts: pd.Timestamp | None,
    m1_fallback: bool,
) -> pd.Timestamp | None:
    """Newest published timestamp for the dataset ``_symbol_window`` extends."""
    if last_ts is not None:
        return last_ts
    if m1_fallback:
        return _m1_last_ts(entry, symbol)
    return None


def _published_first_ts(
    entry: dict,
    symbol: str,
    first_ts: pd.Timestamp | None,
    m1_fallback: bool,
) -> pd.Timestamp | None:
    """Oldest published timestamp for the dataset ``_symbol_window`` extends."""
    if first_ts is not None:
        return first_ts
    if m1_fallback:
        return _m1_first_ts(entry, symbol)
    return None


def _window_gap_extension(
    *,
    full: bool,
    allow_gap: bool,
    start: date | None,
    end: date,
    last_day: date | None,
    first_day: date | None,
) -> tuple[date | None, date | None]:
    """``(extend_fetch_back_to, extend_fetch_end_to)`` for gap coverage.

    Candle frames merge across the whole stored span, so a request that
    does not touch the stored edges would publish across a hole. The
    backward extension refetches the whole last stored day; the forward
    one reaches ``first_day + 1`` — the whole first stored day — because
    ``end`` is exclusive. ``full`` rebuilds keep the exact requested
    window (the published-span check guards them) and ``allow_gap``
    segmented stores (tick/S1 monthly files) tolerate gaps by design.
    """
    if full or allow_gap:
        return None, None
    if start is not None and last_day is not None and start > last_day:
        return last_day, None
    if first_day is not None and end <= first_day:
        return None, first_day + timedelta(days=1)
    return None, None


def _window_fetch_start(
    *,
    full: bool,
    start: date | None,
    last_day: date | None,
    gap_extend_from: date | None,
    floor: date | None,
) -> date:
    """Fetch start: requested, gap-extended, stored edge or dataset floor."""
    if full:
        fetch_start = start or DATASET_START
    elif gap_extend_from is not None:
        fetch_start = gap_extend_from
    elif start is not None:
        fetch_start = start
    elif last_day is None:
        fetch_start = DATASET_START
    else:
        # Refetch the whole day containing the last bar: cheap, and covers
        # bars Dukascopy published late for that day.
        fetch_start = last_day
    if floor is not None:
        # The feed serves nothing before the instrument's ``start_tick``
        # (clamped to ``DATASET_START``), so earlier requests clamp to it
        # instead of fetching years of guaranteed-empty days.
        fetch_start = max(fetch_start, floor)
    return fetch_start


def _symbol_window(
    manifest: dict,
    symbol: str,
    *,
    full: bool,
    start: date | None,
    end: date,
    last_ts: pd.Timestamp | None = None,
    first_ts: pd.Timestamp | None = None,
    floor: date | None = None,
    m1_fallback: bool = True,
    allow_gap: bool = False,
    log: Callable[[str], None] | None = None,
) -> tuple[date, date] | None:
    """``(fetch_start, fetch_end)`` for one symbol, or None when up-to-date.

    ``last_ts``/``first_ts`` are the newest/oldest published timestamps for
    the dataset being extended (M1 for candle outputs, the newest tick
    segment for TICK/S1); ``floor`` is the earliest date the feed can serve
    for a symbol with no published data (``start_tick`` clamped to
    ``DATASET_START``). ``m1_fallback=False`` disables the M1-based edge
    lookups for callers whose dataset has never been published — a
    tick-first download must start at the floor, not at the M1 edges.

    A requested ``start`` after the last published day used to be refused
    outright. ``allow_gap=True`` (the segmented tick/S1 store, whose monthly
    files are independent) instead fetches only the requested window and
    leaves the gap unfilled; the default extends the fetch back to the last
    published day so candle frames never publish across a hole, and logs
    the extension (#488 review). The mirror case — a requested ``end`` at
    or before the first published day — extends the fetch forward through
    the first stored day for the same reason.
    """
    entry = manifest.get(symbol) or {}
    last = _published_last_ts(entry, symbol, last_ts, m1_fallback)
    last_day = last.date() if last is not None else None
    first = _published_first_ts(entry, symbol, first_ts, m1_fallback)
    first_day = first.date() if first is not None else None
    gap_extend_from, gap_extend_to = _window_gap_extension(
        full=full,
        allow_gap=allow_gap,
        start=start,
        end=end,
        last_day=last_day,
        first_day=first_day,
    )
    fetch_start = _window_fetch_start(
        full=full,
        start=start,
        last_day=last_day,
        gap_extend_from=gap_extend_from,
        floor=floor,
    )
    if gap_extend_from is not None and log is not None:
        log(
            f"{symbol}: requested start {start} is after the last "
            f"published bar ({last_day}); extending the fetch back to "
            f"{last_day} to cover the gap"
        )
    fetch_end = end
    if gap_extend_to is not None:
        if log is not None:
            log(
                f"{symbol}: requested end {end} is at or before the first "
                f"published bar ({first_day}); extending the fetch forward "
                f"to {gap_extend_to} to cover the gap"
            )
        fetch_end = gap_extend_to
    if fetch_start >= fetch_end:
        return None
    return fetch_start, fetch_end


def _resolve_symbol(key: str) -> "instruments.Instrument | None":
    """Map a canonical name, alias, code or display spelling to its registry entry."""
    return instruments.resolve(key)


def _frame_days(df: pd.DataFrame) -> set[date]:
    """Dates on which a one-sided M1 frame has any bar."""
    if df.empty:
        return set()
    return set(pd.to_datetime(df["timestamp"], utc=True).dt.date)


def _combined_side_days(df: pd.DataFrame, side: str) -> set[date]:
    """Dates on which a combined two-sided M1 frame has bars for ``side``."""
    col = f"{side}_open"
    if col not in df.columns:
        return set()
    mask = df[col].notna()
    if not mask.any():
        return set()
    return set(pd.to_datetime(df.loc[mask, "timestamp"], utc=True).dt.date)


def _gap_violations(
    symbol: str,
    bid_days: set[date],
    ask_days: set[date],
    fetch_start: date,
    fetch_end: date,
) -> list[str]:
    """Days in the fetch window that are empty while the market should be open."""
    bar_days = bid_days | ask_days
    problems: list[str] = []
    coverage = duk_calendar.empty_days_in_window(
        bid_days, ask_days, fetch_start, fetch_end
    )
    for iso in coverage["both"]:
        day = date.fromisoformat(iso)
        if not duk_calendar.market_closed(symbol, day, bar_days):
            problems.append(f"{symbol}: market gap on {iso} (no bars either side)")
    for key, empty_side in (("bid", "ask"), ("ask", "bid")):
        for iso in coverage[key]:
            day = date.fromisoformat(iso)
            if not duk_calendar.market_closed(symbol, day, bar_days):
                problems.append(
                    f"{symbol}: one-sided day on {iso} ({empty_side} side empty)"
                )
    return problems


def _merge_missing_days(entry: dict, missing: dict[str, list[str]]) -> None:
    for side, days in missing.items():
        key = f"missing_days_{side}"
        entry[key] = sorted(set(entry.get(key) or []) | set(days))


def _parse_date(value: str | date | None) -> date | None:
    """Parse a date bound. Naive values are interpreted as UTC — there is no
    local-time conversion, so a naive wall-clock datetime is treated as the
    UTC day it names (#488)."""
    if value is None or not str(value).strip():
        return None
    # datetime is a date subclass; normalize it to the UTC day callers mean.
    # A timezone-aware value must be converted before taking .date() or the
    # wall-clock date can shift the fetch window by a day (#488).
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        return value
    else:
        # Accept ISO datetimes as well as dates; callers only ever mean the day.
        parsed = datetime.fromisoformat(str(value).strip())
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.date()


def last_complete_utc_day() -> date:
    """The newest UTC day Dukascopy has fully published.

    The pipeline's default fetch window ends today (exclusive), i.e. it
    covers through yesterday; a request whose start is beyond that day can
    never be served (#488).
    """
    return datetime.now(timezone.utc).date() - timedelta(days=1)


def exclusive_end_for_inclusive(end: str | date | None) -> str | None:
    """Convert an inclusive end date to the exclusive ``end`` update_dataset expects.

    Callers that take a user-facing "through this date" range (the viewer's
    manual download, backtest auto-download) mean the end date is included;
    the pipeline fetch window is ``[start, end)``. ``end`` is date-granular:
    an ISO datetime is truncated to its day before the exclusive bound is
    computed, so a same-day time component never narrows the fetch.
    ``None`` stays ``None`` (pipeline default: through the last complete
    UTC day).
    """
    if end is None or not str(end).strip():
        return None
    parsed = _parse_date(end)
    if parsed is None:
        return None
    return (parsed + timedelta(days=1)).isoformat()


def _normalize_entry(
    symbol: str,
    base: dict | None,
    *,
    code: str | None = None,
    factor: int | None = None,
    files: dict[str, dict] | None = None,
    missing: dict[str, list[str]] | None = None,
) -> dict:
    """Manifest entry with the spec-required keys, preserving stored extras."""
    entry = dict(base or {})
    entry["asset_class"] = asset_class_for(symbol) or str(entry.get("asset_class") or "")
    entry["region"] = str(entry.get("region") or "")
    entry["source_symbol"] = (
        str(entry.get("source_symbol") or "")
        or str(entry.get("dukascopy_symbol") or "")
        or (code or symbol)
    )
    if code is not None:
        entry["dukascopy_symbol"] = code
    if factor is not None:
        entry["decimal_factor"] = factor
    if files is not None:
        entry["files"] = files
    if missing:
        _merge_missing_days(entry, missing)
    return entry


def _stage_changed(
    frames: dict[str, pd.DataFrame],
    data_root: Path,
    symbol: str,
    existing_frames: dict[str, pd.DataFrame | None],
    existing_fps: dict[str, int | None],
    staged: list[tuple[Path, Path]],
) -> None:
    """Stage every frame whose content differs from what is on disk."""
    for tf, df in frames.items():
        final = _file_path(data_root, symbol, tf)
        fp = _fingerprint(df)
        existing_fp = existing_fps.get(tf)
        if existing_fp is None:
            existing = existing_frames.get(tf)
            existing_fp = (
                _fingerprint(existing)
                if existing is not None and not existing.empty
                else None
            )
        if existing_fp == fp:
            continue
        tmp = _write_parquet_tmp(df, final)
        staged.append((tmp, final))


def _existing_m1_state(
    data_root: Path, symbol: str, full: bool
) -> tuple[pd.DataFrame | None, int | None, pd.Timestamp | None, set[date], set[date]]:
    """Stored M1 frame plus fingerprint, last timestamp and per-side bar days."""
    existing = None if full else _read_stored_m1(data_root, symbol)
    if existing is None or existing.empty:
        return None, None, None, set(), set()
    return (
        existing,
        _fingerprint(existing),
        pd.Timestamp(existing["timestamp"].iloc[-1]),
        _combined_side_days(existing, "bid"),
        _combined_side_days(existing, "ask"),
    )


def _merged_m1_sides(
    existing_m1: pd.DataFrame | None,
    bid_new: pd.DataFrame,
    ask_new: pd.DataFrame,
    *,
    full: bool,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Fresh-wins per-side merge of stored M1 with the newly fetched bars."""
    if full or existing_m1 is None or existing_m1.empty:
        return bid_new, ask_new
    bid_stored, ask_stored = convert.split_combined_m1(existing_m1)
    return _merge_side(bid_stored, bid_new), _merge_side(ask_stored, ask_new)


def _all_frames(
    symbol: str,
    data_root: Path,
    bid_m1: pd.DataFrame,
    ask_m1: pd.DataFrame,
    *,
    fetch_start: date,
    tfs: tuple[str, ...],
    tf_rebuild: bool,
    full: bool,
    coverage_floor: int,
    expected_span: tuple[pd.Timestamp | None, pd.Timestamp | None] | None,
    existing_m1_fp: int | None,
    existing_m1_last: pd.Timestamp | None,
    report: SymbolReport,
) -> tuple[
    dict[str, pd.DataFrame],
    dict[str, pd.DataFrame | None],
    dict[str, int | None],
] | None:
    """Every timeframe frame for ``symbol``, or None when nothing changed.

    Returns ``(frames, existing_frames, existing_fingerprints)`` for
    ``_stage_changed``. Sets ``report.status``/``report.error`` and returns
    None on up-to-date, validation failure or coverage-floor refusal.
    """
    combined_m1 = convert.combine_sides(bid_m1, ask_m1)
    if combined_m1.empty:
        report.status = "failed"
        report.error = "no M1 bars produced"
        return None
    report.one_sided_rows["M1"] = validate.validate_frame(
        combined_m1, context=f"{symbol} M1"
    )
    if (
        existing_m1_fp is not None
        and _fingerprint(combined_m1) == existing_m1_fp
        and not tf_rebuild
    ):
        report.status = "up-to-date"
        return None
    if full and coverage_floor and len(combined_m1) < coverage_floor:
        report.status = "failed"
        report.error = (
            f"full rebuild produced {len(combined_m1)} M1 rows, below the "
            f"{coverage_floor}-row coverage floor"
        )
        return None
    if full and expected_span is not None:
        span_error = _full_span_error(combined_m1, expected_span)
        if span_error is not None:
            report.status = "failed"
            report.error = span_error
            return None
    if existing_m1_last is not None:
        report.new_m1_rows = int(
            (combined_m1["timestamp"] > existing_m1_last).sum()
        )
    else:
        report.new_m1_rows = len(combined_m1)

    frames: dict[str, pd.DataFrame] = {"M1": combined_m1}
    existing_frames: dict[str, pd.DataFrame | None] = {}
    existing_fps: dict[str, int | None] = {"M1": existing_m1_fp}

    def read_existing(tf: str) -> pd.DataFrame | None:
        existing = _read_parquet(_file_path(data_root, symbol, tf))
        existing_frames[tf] = existing
        existing_fps[tf] = (
            _fingerprint(existing)
            if existing is not None and not existing.empty
            else None
        )
        return existing

    # Higher timeframes: rebuild from the first bin touched by the fetch
    # window — the bin containing fetch_start 00:00 UTC — unless stored
    # state is untrusted (tf_rebuild/full) or a higher-TF file is missing,
    # in which case resample all of M1: tail slices alone would truncate it.
    start_ts = pd.Timestamp(fetch_start.isoformat(), tz="UTC")
    stored_tfs = {tf: read_existing(tf) for tf in tfs[1:]}
    if (
        not tfs[1:]
        or tf_rebuild
        or full
        or any(df is None or df.empty for df in stored_tfs.values())
    ):
        for tf in tfs[1:]:
            frames[tf] = _resample_all(bid_m1, ask_m1, tf)
            report.one_sided_rows[tf] = validate.validate_frame(
                frames[tf], context=f"{symbol} {tf}"
            )
        del bid_m1, ask_m1
    else:
        # Only the M1 tail at/after the earliest cutoff is needed for the
        # re-resample; slice once instead of passing full history around.
        earliest = min(convert.bin_floor(tf, start_ts) for tf in tfs[1:])
        tail_bid = bid_m1.loc[bid_m1["timestamp"] >= earliest]
        tail_ask = ask_m1.loc[ask_m1["timestamp"] >= earliest]
        del bid_m1, ask_m1
        for tf in tfs[1:]:
            cutoff = convert.bin_floor(tf, start_ts)
            frames[tf] = _higher_tf_frame(
                stored_tfs[tf], tail_bid, tail_ask, tf, cutoff
            )
            report.one_sided_rows[tf] = validate.validate_frame(
                frames[tf], context=f"{symbol} {tf}"
            )
        del tail_bid, tail_ask
    return frames, existing_frames, existing_fps


@dataclass(frozen=True)
class _SymbolJob:
    """Identity and fetch window for one symbol's pipeline pass."""

    data_root: Path
    raw_dir: Path
    symbol: str
    dukascopy_symbol: str
    factor: int
    fetch_start: date
    fetch_end: date


def _process_symbol(
    job: _SymbolJob,
    *,
    full: bool,
    tf_rebuild: bool,
    tfs: tuple[str, ...],
    check_gaps: bool,
    coverage_floor: int,
    expected_span: tuple[pd.Timestamp | None, pd.Timestamp | None] | None,
    fetcher: FetchFn,
    staged: list[tuple[Path, Path]],
) -> SymbolReport:
    data_root = job.data_root
    raw_dir = job.raw_dir
    symbol = job.symbol
    dukascopy_symbol = job.dukascopy_symbol
    factor = job.factor
    fetch_start = job.fetch_start
    fetch_end = job.fetch_end
    report = SymbolReport(symbol=symbol, dukascopy_symbol=dukascopy_symbol)
    sym_dir = _file_path(data_root, symbol, "M1").parent
    sym_dir.mkdir(parents=True, exist_ok=True)

    stats = fetcher(raw_dir, dukascopy_symbol, fetch_start, fetch_end)
    if getattr(stats, "failed", None):
        report.status = "incomplete"
        report.error = f"{len(stats.failed)} bi5 files failed after retries"
        return report
    report.fetched_files = getattr(stats, "done", 0)

    bid_new, missing_bid = convert.load_m1_side(
        raw_dir / dukascopy_symbol / "BID", factor, start=fetch_start, end=fetch_end
    )
    ask_new, missing_ask = convert.load_m1_side(
        raw_dir / dukascopy_symbol / "ASK", factor, start=fetch_start, end=fetch_end
    )
    report.missing_days = {"bid": missing_bid, "ask": missing_ask}

    (
        existing_m1,
        existing_m1_fp,
        existing_m1_last,
        stored_bid_days,
        stored_ask_days,
    ) = _existing_m1_state(data_root, symbol, full)
    bid_days = stored_bid_days | _frame_days(bid_new)
    ask_days = stored_ask_days | _frame_days(ask_new)
    # The market-closed gap check is calibrated on symbols with published
    # history; a first download has none, so every legitimately quiet day
    # would read as a market gap. First publishes rely on fetch completeness
    # and frame validation instead.
    violations = (
        _gap_violations(symbol, bid_days, ask_days, fetch_start, fetch_end)
        if check_gaps
        else []
    )
    if violations:
        report.status = "failed"
        report.error = "; ".join(violations[:10])
        return report

    bid_m1, ask_m1 = _merged_m1_sides(
        existing_m1, bid_new, ask_new, full=full
    )
    del existing_m1, bid_new, ask_new
    built = _all_frames(
        symbol,
        data_root,
        bid_m1,
        ask_m1,
        fetch_start=fetch_start,
        tfs=tfs,
        tf_rebuild=tf_rebuild,
        full=full,
        coverage_floor=coverage_floor,
        expected_span=expected_span,
        existing_m1_fp=existing_m1_fp,
        existing_m1_last=existing_m1_last,
        report=report,
    )
    if built is None:
        return report
    frames, existing_frames, existing_fps = built

    # Stage every changed file; nothing is published until all symbols pass.
    _stage_changed(frames, data_root, symbol, existing_frames, existing_fps, staged)

    report.status = "updated"
    report.file_entries = {
        f"{symbol}_{tf}.parquet": convert.file_entry(df) for tf, df in frames.items()
    }
    return report


def _iter_months(start: date, end: date):
    """``(month_start, month_end_exclusive)`` pairs covering ``[start, end)``."""
    year, month = start.year, start.month
    last = end - timedelta(days=1)
    while (year, month) <= (last.year, last.month):
        m_start = date(year, month, 1)
        if month == 12:
            m_end = date(year + 1, 1, 1)
        else:
            m_end = date(year, month + 1, 1)
        yield m_start, m_end
        month += 1
        if month == 13:
            year, month = year + 1, 1


def _tick_last_ts(entry: dict, symbol: str) -> pd.Timestamp | None:
    """Newest ``last`` across the symbol's TICK/S1 manifest segment entries."""
    latest: pd.Timestamp | None = None
    for fname, info in (entry.get("files") or {}).items():
        name = str(fname)
        if not any(name.startswith(f"{symbol}_{tf}_") for tf in TICK_TIMEFRAMES):
            continue
        ts = _entry_ts((info or {}).get("last"))
        if ts is not None and (latest is None or ts > latest):
            latest = ts
    return latest


def _merge_window_frame(
    existing: pd.DataFrame | None,
    fresh: pd.DataFrame,
    win_start: pd.Timestamp,
    win_end: pd.Timestamp,
) -> pd.DataFrame:
    """``existing`` with rows inside ``[win_start, win_end)`` replaced by ``fresh``.

    Rows outside the fetch window are preserved untouched, so a scoped manual
    download can never shrink or overwrite data beyond its range.
    """
    if existing is None or existing.empty:
        return fresh.reset_index(drop=True)
    ts = pd.to_datetime(existing["timestamp"], utc=True)
    keep = existing.loc[(ts < win_start) | (ts >= win_end)]
    merged = pd.concat([keep, fresh], ignore_index=True, sort=False)
    merged = (
        merged.drop_duplicates(subset=["timestamp"], keep="last")
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    merged["timestamp"] = pd.to_datetime(merged["timestamp"], utc=True)
    return merged


def _segment_entries_on_disk(
    data_root: Path, symbol: str, tf: str
) -> dict[str, Path]:
    """``{filename: path}`` for every monthly segment file of ``symbol``/``tf``."""
    sym_dir = _file_path(data_root, symbol, "M1").parent
    out: dict[str, Path] = {}
    for path in sorted(sym_dir.glob(f"{symbol}_{tf}_*.parquet")):
        out[path.name] = path
    return out


def _stage_tick_segment(
    data_root: Path,
    symbol: str,
    tf: str,
    label: str,
    fresh: pd.DataFrame,
    win_start: pd.Timestamp,
    win_end: pd.Timestamp,
    report: SymbolReport,
    staged: list[tuple[Path, Path]],
    file_entries: dict[str, dict],
) -> bool:
    """Merge one month of fresh ticks into the stored segment; stage if changed.

    Returns True when the published segment content changed.
    """
    final = _segment_path(data_root, symbol, tf, label)
    if final is None:  # pragma: no cover - tfs are tick-native only
        return False
    existing = _read_parquet(final)
    merged = _merge_window_frame(existing, fresh, win_start, win_end)
    if merged.empty:
        return False
    one_sided = validate.validate_frame(merged, context=f"{symbol} {tf} {label}")
    report.one_sided_rows[tf] = max(report.one_sided_rows.get(tf, 0), one_sided)
    fp_existing = (
        _fingerprint(existing) if existing is not None and not existing.empty else None
    )
    if fp_existing != _fingerprint(merged):
        tmp = _write_parquet_tmp(merged, final)
        staged.append((tmp, final))
        file_entries[final.name] = convert.file_entry(merged)
        return True
    file_entries[final.name] = convert.file_entry(merged)
    return False


def _process_symbol_ticks(
    data_root: Path,
    raw_dir: Path,
    symbol: str,
    dukascopy_symbol: str,
    factor: int,
    fetch_start: date,
    fetch_end: date,
    *,
    tfs: tuple[str, ...],
    tick_fetcher: Callable[..., "fetch.FetchStats"],
    staged: list[tuple[Path, Path]],
    old_entry: dict,
) -> SymbolReport:
    """Fetch hourly tick files and publish TICK/S1 monthly segments.

    The tick window is day-granular like the candle fetch; each touched
    month segment is merged so rows outside ``[fetch_start, fetch_end)`` are
    preserved. Untouched segment files keep their manifest entries.
    """
    report = SymbolReport(symbol=symbol, dukascopy_symbol=dukascopy_symbol)
    # Segment publishes stage temps next to their final paths; the symbol
    # dir may not exist yet on a first tick download.
    _file_path(data_root, symbol, "M1").parent.mkdir(parents=True, exist_ok=True)
    ticks_dir = raw_dir / dukascopy_symbol / "ticks"
    win_start = pd.Timestamp(fetch_start.isoformat(), tz="UTC")
    win_end = pd.Timestamp(fetch_end.isoformat(), tz="UTC")

    stats = tick_fetcher(raw_dir, dukascopy_symbol, fetch_start, fetch_end)
    if getattr(stats, "failed", None):
        report.status = "incomplete"
        report.error = f"{len(stats.failed)} tick bi5 files failed after retries"
        return report
    report.fetched_files = getattr(stats, "done", 0)

    prior_files = old_entry.get("files") or {}
    file_entries: dict[str, dict] = {}
    changed = False
    touched_months = [
        (m_start, m_end)
        for m_start, m_end in _iter_months(fetch_start, fetch_end)
    ]
    touched_labels = {
        f"{m_start.year:04d}_{m_start.month:02d}" for m_start, _ in touched_months
    }
    for tf in tfs:
        # Untouched months keep their stored manifest entries verbatim.
        for fname in _segment_entries_on_disk(data_root, symbol, tf):
            label = fname[len(f"{symbol}_{tf}_") : -len(".parquet")]
            if label not in touched_labels and fname in prior_files:
                file_entries[fname] = dict(prior_files[fname])
    for m_start, m_end in touched_months:
        label = f"{m_start.year:04d}_{m_start.month:02d}"
        load_start = max(m_start, fetch_start)
        load_end = min(m_end, fetch_end)
        # Decode the month's hourly tick files once; TICK and S1 are both
        # derived from the same two-sided tick series.
        bid_ticks, ask_ticks = convert.load_tick_sides(
            ticks_dir, factor, start=load_start, end=load_end
        )
        fresh_frames = convert.tick_frames(bid_ticks, ask_ticks)
        del bid_ticks, ask_ticks
        for tf in tfs:
            changed = _stage_tick_segment(
                data_root,
                symbol,
                tf,
                label,
                fresh_frames[tf],
                win_start,
                win_end,
                report,
                staged,
                file_entries,
            ) or changed

    if not changed:
        report.status = "up-to-date"
        return report
    report.status = "updated"
    report.file_entries = file_entries
    return report


def _repair_symbol(
    data_root: Path,
    symbol: str,
    dukascopy_symbol: str,
    staged: list[tuple[Path, Path]],
    *,
    tfs: tuple[str, ...] = TIMEFRAMES,
) -> SymbolReport:
    """Rebuild higher TFs from the stored M1 after a crashed/inconsistent publish."""
    report = SymbolReport(symbol=symbol, dukascopy_symbol=dukascopy_symbol)
    m1 = _read_stored_m1(data_root, symbol)
    if m1 is None or m1.empty:
        report.status = "failed"
        report.error = "stored M1 missing; run with --full to rebuild"
        return report
    report.one_sided_rows["M1"] = validate.validate_frame(m1, context=f"{symbol} M1")
    bid_m1, ask_m1 = convert.split_combined_m1(m1)
    frames: dict[str, pd.DataFrame] = {"M1": m1}
    existing_frames: dict[str, pd.DataFrame | None] = {"M1": m1}
    existing_fps: dict[str, int | None] = {"M1": _fingerprint(m1)}
    for tf in tfs[1:]:
        frames[tf] = _resample_all(bid_m1, ask_m1, tf)
        report.one_sided_rows[tf] = validate.validate_frame(
            frames[tf], context=f"{symbol} {tf}"
        )
        existing = _read_parquet(_file_path(data_root, symbol, tf))
        existing_frames[tf] = existing
        existing_fps[tf] = (
            _fingerprint(existing)
            if existing is not None and not existing.empty
            else None
        )
    del bid_m1, ask_m1
    _stage_changed(frames, data_root, symbol, existing_frames, existing_fps, staged)
    report.status = "updated"
    report.file_entries = {
        f"{symbol}_{tf}.parquet": convert.file_entry(df) for tf, df in frames.items()
    }
    return report


# The pid-in-name contract is shared with ``ohlcv_store``'s temp naming
# (``*.parquet.<pid>.tmp`` / ``.manifest.json.<pid>.tmp``); a rename on
# either side silently disables orphan cleanup below (#488).
_TMP_PID_RE = re.compile(
    r"\.parquet\.(\d+)(?:\.[^.]+)*\.tmp$"
    r"|\.manifest\.json\.(\d+)(?:\.[^.]+)*\.tmp$"
)

# Import-time contract check: the pid regex must recognise the temp names
# both this pipeline (``_tmp_sibling``) and ``ohlcv_store`` actually
# produce — the store names come from its real ``temp_sibling`` helper,
# not hardcoded strings, so a rename on either side fails at import (#488).
for _probe in (
    ohlcv_store.temp_sibling(Path("EURUSD_M1.parquet")).name,
    ohlcv_store.temp_sibling(Path(MANIFEST_NAME)).name,
    f"EURUSD_M1.parquet.{os.getpid()}.abc123.tmp",  # pipeline _tmp_sibling
    # mkstemp-style names may grow extra dot-segments; cleanup must still
    # recognise them or orphan temps silently accumulate (#488).
    f"EURUSD_M1.parquet.{os.getpid()}.abc123.def456.tmp",
    f".manifest.json.{os.getpid()}.abc123.tmp",
):
    assert _TMP_PID_RE.search(_probe), f"temp naming contract broken: {_probe}"
del _probe


def _tmp_owner_pid(path: Path) -> int | None:
    """Pid embedded in a publish-temp name, or ``None`` when absent."""
    match = _TMP_PID_RE.search(path.name)
    if match is None:
        return None
    return int(match.group(1) or match.group(2))


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


#: Temps whose embedded pid is alive are kept as a concurrent run's
#: in-flight work — unless they are older than this, which means the pid
#: was recycled by an unrelated process and the temp is orphaned litter.
#: The threshold is deliberately far larger than any plausible run: pid
#: liveness is the primary guard and age is only the pid-reuse escape
#: hatch, so a long-but-alive run's temps are never swept (#488).
_TMP_ORPHAN_MAX_AGE_SECONDS = 30 * 24 * 3600


def _tmp_is_orphaned(tmp: Path, owner: int) -> bool:
    """True when ``tmp``'s owner pid is dead, or the temp is ancient litter.

    A live owner keeps its temps unless they are older than
    ``_TMP_ORPHAN_MAX_AGE_SECONDS`` — the pid-reuse escape hatch. An
    unreadable stat keeps the temp: deletion is the risky direction.
    """
    if not _pid_alive(owner):
        return True
    try:
        return time.time() - tmp.stat().st_mtime >= _TMP_ORPHAN_MAX_AGE_SECONDS
    except OSError:
        return False


def _clean_stale_tmps(src_dir: Path) -> int:
    """Remove leftover publish temps from an interrupted run.

    Only files matching the pipeline/store temp naming (``*.parquet.*.tmp``
    and ``.manifest.json.*.tmp`` — a reserved scratch pattern) are touched;
    any other ``*.tmp`` file in the dataset tree is left alone. Temps whose
    embedded pid is still alive belong to a concurrent run and are kept
    (#488).

    SAFETY INVARIANT: any change to this cleanup must preserve the
    owner-pid liveness guard and the orphan-age threshold — deleting a
    concurrent run's in-flight publish temps corrupts its parquet write
    (#488). Temps whose owner pid cannot be parsed are kept, not deleted.
    """
    removed = 0
    candidates = list(src_dir.glob(f".{MANIFEST_NAME}.*.tmp"))
    for sym_dir in src_dir.iterdir():
        if sym_dir.is_dir():
            candidates.extend(sym_dir.glob("*.parquet.*.tmp"))
    for tmp in candidates:
        if not tmp.is_file():
            continue
        owner = _tmp_owner_pid(tmp)
        if owner is None:
            # A temp matching the glob but carrying no parseable pid is
            # foreign to this pipeline/store — keep it rather than risk
            # deleting another tool's in-flight file (#488).
            logger.warning("keeping unrecognized publish temp %s", tmp)
            continue
        if not _tmp_is_orphaned(tmp, owner):
            continue
        tmp.unlink(missing_ok=True)
        removed += 1
    return removed


def _stored_m1_extends_manifest(
    data_root: Path, symbol: str, entry: dict
) -> bool:
    """True when the on-disk M1 validates and strictly extends the manifest.

    This is the shape an interrupted publish leaves behind: staged files are
    renamed M1-first and ``manifest.json`` is written last, so a crash can
    leave a stored M1 that is a superset of what the manifest describes.
    Such an M1 is adopted as the new baseline (higher TFs are rebuilt from
    it and the manifest entry is rewritten); anything else — missing,
    unreadable, invalid, shrunk or span-shifted — still requires ``--full``.
    """
    info = (entry.get("files") or {}).get(f"{symbol}_M1.parquet") or {}
    exp_rows = info.get("rows")
    exp_first = _entry_ts(info.get("first"))
    exp_last = _entry_ts(info.get("last"))
    if exp_rows is None or exp_first is None or exp_last is None:
        return False
    try:
        m1 = _read_stored_m1(data_root, symbol)
        if m1 is None or m1.empty:
            return False
    except Exception:  # noqa: BLE001 - unreadable/invalid M1 is not repairable
        return False
    ts = pd.to_datetime(m1["timestamp"], utc=True)
    got_first, got_last = ts.iloc[0], ts.iloc[-1]
    rows = len(m1)
    return (
        got_first == exp_first
        and got_last >= exp_last
        and rows >= int(exp_rows)
        and (rows > int(exp_rows) or got_last > exp_last)
    )


def _consistency_check(
    data_root: Path,
    symbol: str,
    code: str,
    old_entry: dict,
    *,
    full: bool,
    log: Callable[[str], None],
) -> tuple[SymbolReport | None, bool]:
    """``(failed report or None, tf_rebuild)`` for stored-vs-manifest drift.

    Drifted higher TFs are rebuilt from the stored M1 (crash repair). A
    drifted M1 is only repairable when the stored file validates and
    strictly extends the manifest span — the interrupted-publish shape —
    in which case the same M1-driven rebuild also rewrites the manifest
    entry; otherwise ``--full`` is required.
    """
    if full or not old_entry:
        return None, False
    problems = _entry_file_problems(data_root, symbol, old_entry)
    if not problems:
        return None, False
    m1_bad = any(fname.endswith("_M1.parquet") for fname, _ in problems)
    if m1_bad and not _stored_m1_extends_manifest(data_root, symbol, old_entry):
        return (
            SymbolReport(
                symbol=symbol,
                dukascopy_symbol=code,
                status="failed",
                error=(
                    "stored M1 missing or inconsistent "
                    f"({problems[0][1]}); run with --full to rebuild"
                ),
            ),
            False,
        )
    if m1_bad:
        log(
            f"{symbol}: stored M1 is newer than the manifest "
            "(interrupted publish); repairing from stored M1"
        )
    else:
        log(
            f"{symbol}: {len(problems)} published file(s) inconsistent; "
            "will rebuild higher timeframes from M1"
        )
    return None, True


def _coverage_floor(old_entry: dict, symbol: str, *, full: bool) -> int:
    """Minimum acceptable M1 row count for a ``--full`` rebuild."""
    if not full:
        return 0
    rows = ((old_entry.get("files") or {}).get(f"{symbol}_M1.parquet") or {}).get(
        "rows"
    )
    return int(int(rows) * FULL_MIN_ROW_RATIO) if rows else 0


def _entry_ts(value: object) -> pd.Timestamp | None:
    """Parse a manifest timestamp string; None when absent or unparseable."""
    if not value:
        return None
    try:
        ts = pd.Timestamp(str(value))
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts


def _expected_m1_span(
    entry: dict, symbol: str
) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
    """Published ``(first, last)`` M1 span from the manifest entry."""
    info = (entry.get("files") or {}).get(f"{symbol}_M1.parquet") or {}
    return _entry_ts(info.get("first")), _entry_ts(info.get("last"))


def _full_span_error(
    combined_m1: pd.DataFrame,
    expected_span: tuple[pd.Timestamp | None, pd.Timestamp | None],
) -> str | None:
    """Refuse a ``--full`` rebuild whose M1 span no longer covers the manifest."""
    exp_first, exp_last = expected_span
    got_first = combined_m1["timestamp"].iloc[0]
    got_last = combined_m1["timestamp"].iloc[-1]
    if (exp_first is not None and got_first > exp_first) or (
        exp_last is not None and got_last < exp_last
    ):
        return (
            f"full rebuild span {got_first}..{got_last} does not cover the "
            f"published span {exp_first}..{exp_last}"
        )
    return None


def _merge_manifest_entry(primary: dict, secondary: dict) -> dict:
    """Merge a legacy alias manifest entry into the canonical one.

    ``primary`` wins on scalar keys and per-timeframe ``files``; ``missing``
    day lists are unioned so neither side loses recorded gaps (#488).
    """
    merged = dict(secondary)
    for key, value in primary.items():
        if key == "files" and isinstance(value, dict) and isinstance(
            merged.get(key), dict
        ):
            merged[key] = {**merged[key], **value}
        elif key.startswith("missing_days") and isinstance(value, list) and isinstance(
            merged.get(key), list
        ):
            merged[key] = sorted({str(d) for d in merged[key]} | {str(d) for d in value})
        else:
            merged[key] = value
    return merged


def _primary_member_index(symbol: str, members: list[tuple[str, Any]]) -> int:
    """Index of the authoritative member of one canonical-symbol group.

    The entry stored under the canonical spelling wins; with no
    canonical-spelled member the primary is the lexicographically first raw
    key so the choice is deterministic regardless of manifest ordering
    (#488).
    """
    canonical_match = next(
        (i for i, (raw, _) in enumerate(members) if raw.upper() == symbol),
        None,
    )
    if canonical_match is not None:
        return canonical_match
    return min(range(len(members)), key=lambda i: members[i][0])


def _rebuild_manifest(
    manifest: dict, updated_entries: dict[str, tuple[dict, dict]]
) -> dict[str, dict]:
    """Manifest with spec-required keys for every known symbol.

    Symbols not updated in this run keep their stored file/missing-day info;
    updated symbols get fresh ``files``/``missing_days_*`` entries. Stored
    keys are canonicalized first so a legacy alias entry (US100) merges into
    its canonical symbol instead of surviving as a second dataset entry
    (#488).
    """
    grouped: dict[str, list[tuple[str, Any]]] = {}
    for symbol, entry in manifest.items():
        canonical_symbol = instruments.canonical_symbol(str(symbol))
        if canonical_symbol is None:
            logger.warning(
                "dukascopy manifest key %r is not a served symbol; "
                "keeping it unchanged",
                symbol,
            )
        canonical = canonical_symbol or str(symbol)
        grouped.setdefault(canonical, []).append((str(symbol), entry))

    new_manifest: dict[str, dict] = {}
    for symbol, members in grouped.items():
        # The entry stored under the canonical spelling is authoritative;
        # alias-spelled entries merge into it. With no canonical-spelled
        # member the primary is the lexicographically first raw key so the
        # choice is deterministic regardless of manifest ordering (#488).
        primary_index = _primary_member_index(symbol, members)
        entry = members[primary_index][1]
        for index, (_, other) in enumerate(members):
            if (
                index != primary_index
                and isinstance(entry, dict)
                and isinstance(other, dict)
            ):
                entry = _merge_manifest_entry(entry, other)
        if not isinstance(entry, dict):
            new_manifest[symbol] = entry
            continue
        files, missing = updated_entries.get(symbol, (None, None))
        if files is not None:
            # Merge, never replace: a scoped run only rewrites the
            # timeframes it fetched, so prior entries — pipeline candle
            # files outside the scope, untouched tick segments, and
            # files registered by other store writers (e.g. grid alias
            # copies via ``ohlcv_store.register_file``) — must survive.
            # New entries win on conflicts (#488).
            prior_files = entry.get("files")
            if isinstance(prior_files, dict):
                files = {**prior_files, **files}
        code = entry.get("dukascopy_symbol") or entry.get("source_symbol") or symbol
        resolved = _resolve_symbol(str(code))
        new_manifest[symbol] = _normalize_entry(
            symbol,
            entry,
            code=resolved.code if resolved else None,
            factor=resolved.decimal_factor if resolved else None,
            files=files,
            missing=missing,
        )
    for symbol, (files, missing) in updated_entries.items():
        if symbol in new_manifest:
            continue
        resolved = _resolve_symbol(symbol)
        new_manifest[symbol] = _normalize_entry(
            symbol,
            {},
            code=resolved.code if resolved else symbol,
            factor=resolved.decimal_factor if resolved else None,
            files=files,
            missing=missing,
        )
    return new_manifest


def _stray_parquet_count(src_dir: Path) -> int:
    """Parquet files under the source dir that no manifest can describe.

    ``rglob``: unmigrated layouts nest symbol dirs deeper than one level
    (e.g. the old JForex ``<class>/<symbol>/`` tree), and any parquet at
    any depth means the manifest cannot be describing the whole dir.
    """
    if not src_dir.is_dir():
        return 0
    return sum(1 for _ in src_dir.rglob("*.parquet"))


def _normalize_timeframes(
    timeframes: list[str] | str | None,
) -> tuple[frozenset[str], frozenset[str]]:
    """Split a requested timeframe scope into (candle tokens, tick tokens).

    Accepts platform spellings (``m1``, ``mn1``, ``1w``) and genesis
    spellings (``w1``). ``None`` or empty means the legacy candle set —
    tick/s1 are opt-in so the weekly job never touches tick data.
    """
    if timeframes is None:
        return frozenset(TIMEFRAMES), frozenset()
    if isinstance(timeframes, str):
        items = [part.strip() for part in timeframes.split(",")]
    else:
        items = [str(part).strip() for part in timeframes]
    items = [item for item in items if item]
    if not items:
        return frozenset(TIMEFRAMES), frozenset()
    candle: set[str] = set()
    tick: set[str] = set()
    for raw in items:
        try:
            token = ohlcv_store.tf_token(convert.platform_timeframe_spelling(raw))
        except ValueError as exc:
            raise ValueError(f"unknown Dukascopy timeframe: {raw!r}") from exc
        if token in TICK_TIMEFRAMES:
            tick.add(token)
        elif token in RESAMPLED_TIMEFRAMES:
            candle.add(token)
        else:  # pragma: no cover - tf_token already validated the token
            raise ValueError(f"unsupported Dukascopy timeframe: {raw!r}")
    return frozenset(candle), frozenset(tick)


_STATUS_RANK = {"pending": 0, "up-to-date": 1, "updated": 2, "incomplete": 3, "failed": 4}


def _merge_symbol_reports(primary: SymbolReport, secondary: SymbolReport) -> None:
    """Fold a per-path report (candle or tick) into the symbol's combined one."""
    if _STATUS_RANK.get(secondary.status, 0) > _STATUS_RANK.get(primary.status, 0):
        primary.status = secondary.status
    primary.fetched_files += secondary.fetched_files
    primary.new_m1_rows = max(primary.new_m1_rows, secondary.new_m1_rows)
    for tf, count in secondary.one_sided_rows.items():
        primary.one_sided_rows[tf] = max(primary.one_sided_rows.get(tf, 0), count)
    if secondary.error:
        primary.error = "; ".join(e for e in (primary.error, secondary.error) if e)
    primary.file_entries.update(secondary.file_entries)
    for side, days in secondary.missing_days.items():
        primary.missing_days[side] = sorted(
            set(primary.missing_days.get(side) or []) | set(days)
        )


def update_dataset(
    data_root: str | Path,  # NOSONAR - flat kwargs are the public API contract
    *,
    symbols: list[str] | str | None = None,
    full: bool = False,
    bootstrap: bool = False,
    start: str | date | None = None,
    end: str | date | None = None,
    raw_dir: str | Path | None = None,
    fetcher: FetchFn | None = None,
    tick_fetcher: Callable[..., "fetch.FetchStats"] | None = None,
    timeframes: list[str] | str | None = None,
    # Signature-compatibility fields the pipeline accepts and ignores: the
    # two-sided bid/ask layout is always published, so they cannot change
    # what is fetched — and must not split the viewer's single-flight key
    # into redundant identical runs (#488 review).
    price_type: str | None = None,
    merge_tick: bool = False,
    merge_s1: bool = False,
    concurrency: int = 8,
    log: Callable[[str], None] = logger.info,
) -> UpdateReport:
    """Run one incremental (or ``full``) dataset update.

    ``data_root`` is the OHLCV store root (``DATA_DIR``); the dataset lives at
    ``<data_root>/ohlcv/dukascopy``. ``end`` is exclusive and clamped to
    today's UTC date, so the fetch covers through the last complete UTC day
    even when the caller asks for today or later. A ``start`` beyond the
    last complete UTC day raises ``ValueError``.
    Returns an :class:`UpdateReport`; raises :class:`IncompleteFetchError`
    when any symbol failed, in which case nothing was published (staged temps
    removed, manifest untouched). Raises :class:`CutoverRefusedError` when
    the source dir already holds parquet files but ``manifest.json`` is
    missing or empty — the documented cutover move has not happened, and a
    run would silently refetch the full history; ``bootstrap=True`` is the
    explicit override for a deliberate full download.
    ``timeframes`` scopes the run: candle timeframes rebuild from M1 fetches
    (M1 is always included as the resample base), ``tick``/``s1`` fetch
    hourly bi5 tick files and publish monthly segment files. ``None`` keeps
    the weekly job's candle-only behaviour. Any NEW kwarg that changes what
    is fetched or published must be added to ``SCOPED_FETCH_PARAMS`` (or the
    non-scope list in ``test_update_dataset_kwargs_are_classified_scope_or_not``)
    so the viewer's single-flight key cannot coalesce distinct requests (#488).
    """
    data_root = Path(data_root)
    src_dir = _source_dir(data_root)
    src_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = Path(raw_dir) if raw_dir else src_dir / "_raw"
    fetch_fn: FetchFn = fetcher or (
        lambda rd, sym, s, e: fetch.fetch_bi5_range(
            rd, [sym], s, e, concurrency=concurrency
        )
    )
    tick_fetch_fn = tick_fetcher or (
        lambda rd, sym, s, e: fetch.fetch_tick_range(
            rd, [sym], s, e, concurrency=concurrency
        )
    )
    candle_req, tick_req = _normalize_timeframes(timeframes)
    # M1 is the resample base for every candle timeframe, so it is always
    # part of a candle-scoped run even when not explicitly requested — but
    # a tick-only request must not trigger a daily-candle fetch.
    candle_tfs = (
        tuple(tf for tf in RESAMPLED_TIMEFRAMES if tf in candle_req or tf == "M1")
        if candle_req
        else ()
    )
    tick_tfs = tuple(tf for tf in TICK_TIMEFRAMES if tf in tick_req)

    manifest = ohlcv_store.read_manifest(data_root, SOURCE)
    if not manifest and not bootstrap:
        stray = _stray_parquet_count(src_dir)
        if stray:
            raise CutoverRefusedError(
                f"{src_dir} holds {stray} parquet file(s) but "
                "manifest.json is missing or empty — this looks like an "
                "unmigrated dataset. Move the canonical dataset into place "
                "as described in docs/DATA_SOURCES.md (Dukascopy cutover; "
                "scripts/migrate_ohlcv_layout.py does not handle this "
                "source), or rerun with --bootstrap for a deliberate "
                "full-history download."
            )
    # ``end`` is exclusive and never runs past today: today's bi5 files are
    # still being published, so a request at or beyond today is clamped to
    # the last complete UTC day instead of failing the market-gap check
    # (#488). A ``start`` beyond that day is unsatisfiable and refused.
    today = datetime.now(timezone.utc).date()
    parsed_end = _parse_date(end)
    fetch_end = min(parsed_end, today) if parsed_end is not None else today
    fetch_start_req = _parse_date(start)
    if fetch_start_req is not None and fetch_start_req > last_complete_utc_day():
        raise ValueError(
            f"start {fetch_start_req} is after the last complete UTC day "
            f"({last_complete_utc_day()}); Dukascopy has published no data "
            "beyond it"
        )
    if tick_tfs and fetch_start_req is None:
        # Without an explicit start a tick/s1 run fetches every hourly tick
        # file since the instrument's first tick — years of data and GBs on
        # the store volume for a single symbol (#488 review). Candle scopes
        # keep the incremental default; tick/s1 must say where to start.
        raise ValueError(
            "tick/s1 downloads require an explicit start date: pass "
            "start=YYYY-MM-DD (or --start on the CLI)"
        )

    if isinstance(symbols, str):
        symbols = [symbols]
    raw_wanted = list(symbols) if symbols is not None else list(CANONICAL_SYMBOLS)
    # Different spellings can name one dataset (``US100`` and ``NAS100``);
    # fetch each resolved symbol once — a duplicate would download and
    # publish the same history twice in one run (#488).
    wanted: list[str] = []
    seen_canonical: set[str] = set()
    for item in raw_wanted:
        resolved = _resolve_symbol(str(item))
        dedup_key = resolved.symbol if resolved is not None else str(item)
        if dedup_key in seen_canonical:
            continue
        seen_canonical.add(dedup_key)
        wanted.append(item)

    cleaned = _clean_stale_tmps(src_dir)
    if cleaned:
        log(f"removed {cleaned} leftover temp file(s) from an interrupted run")

    report = UpdateReport(root=data_root)
    staged: list[tuple[Path, Path]] = []
    failures: list[str] = []
    updated_entries: dict[str, tuple[dict, dict]] = {}

    for item in wanted:
        resolved = _resolve_symbol(str(item))
        if resolved is None:
            report.symbols.append(
                SymbolReport(symbol=str(item), status="failed", error="unknown symbol")
            )
            failures.append(f"{item}: unknown symbol")
            continue
        symbol, code, factor = (
            resolved.symbol,
            resolved.code,
            resolved.decimal_factor,
        )

        old_entry = manifest.get(symbol) or {}
        # New instruments carry a ``start_tick`` floor from the registry.
        # An explicit ``start`` (a scoped/manual download) may reach back to
        # the feed inception; ``DATASET_START`` stays the floor only for
        # open-ended runs — the weekly job and ``--bootstrap`` (#489). A
        # requested start before inception can never be served, so the
        # symbol fails loudly instead of reporting a silent no-op.
        inception = resolved.start_tick
        if (
            fetch_start_req is not None
            and inception is not None
            and fetch_start_req < inception
        ):
            message = (
                f"requested start {fetch_start_req} precedes {symbol} "
                f"feed inception {inception.isoformat()}; Dukascopy serves "
                "nothing earlier"
            )
            log(f"{symbol}: {message}")
            report.symbols.append(
                SymbolReport(
                    symbol=symbol,
                    dukascopy_symbol=code,
                    status="failed",
                    error=message,
                )
            )
            failures.append(f"{symbol}: {message}")
            continue
        if fetch_start_req is not None:
            floor = inception
        elif inception is not None:
            floor = max(DATASET_START, inception)
        else:
            floor = DATASET_START
        failed_check, tf_rebuild = _consistency_check(
            data_root, symbol, code, old_entry, full=full, log=log
        )
        if failed_check is not None:
            report.symbols.append(failed_check)
            failures.append(f"{symbol}: {failed_check.error}")
            continue

        # A scoped request for a candle timeframe that was never published
        # must build it from the stored M1 even when M1 itself is current —
        # otherwise "download m5" on a symbol without M5 silently no-ops.
        stored_files = old_entry.get("files") or {}
        if candle_tfs[1:] and any(
            f"{symbol}_{tf}.parquet" not in stored_files
            and not _file_path(data_root, symbol, tf).exists()
            for tf in candle_tfs[1:]
        ):
            tf_rebuild = True

        candle_window = (
            _symbol_window(
                manifest,
                symbol,
                full=full,
                start=fetch_start_req,
                end=fetch_end,
                floor=floor,
                log=log,
            )
            if candle_tfs
            else None
        )
        tick_last = _tick_last_ts(old_entry, symbol) if tick_tfs else None
        tick_window = (
            _symbol_window(
                manifest,
                symbol,
                full=full,
                start=fetch_start_req,
                end=fetch_end,
                last_ts=tick_last,
                floor=floor,
                m1_fallback=False,
                # Monthly tick segments are independent files: a later
                # non-adjacent window fetches only itself instead of
                # failing on the gap (#488 review).
                allow_gap=True,
                log=log,
            )
            if tick_tfs
            else None
        )

        if candle_window is None and tick_window is None and not tf_rebuild:
            report.symbols.append(
                SymbolReport(symbol=symbol, dukascopy_symbol=code, status="up-to-date")
            )
            continue

        if candle_window is None and tick_window is None:
            # Data is current but published TFs drifted: repair from M1.
            # Stored candle tokens join the request so drifted files the
            # caller did not name are still rebuilt.
            stored_tokens = {
                tf
                for tf in RESAMPLED_TIMEFRAMES
                if f"{symbol}_{tf}.parquet" in (old_entry.get("files") or {})
            }
            repair_tfs = tuple(
                tf
                for tf in RESAMPLED_TIMEFRAMES
                if tf in stored_tokens or tf in candle_req or tf == "M1"
            )
            sym_report = _repair_symbol(
                data_root, symbol, code, staged, tfs=repair_tfs
            )
        else:
            sym_report = SymbolReport(symbol=symbol, dukascopy_symbol=code)
            if candle_window is not None:
                fetch_start, candle_fetch_end = candle_window
                coverage_floor = _coverage_floor(old_entry, symbol, full=full)
                # Gap rules are safe on a first publish only for symbols
                # whose holiday calendar is fully hardcoded (the FX majors);
                # for everything else a short first window would flag real
                # market holidays as gaps. Once M1 history exists the
                # recurrence rules calibrate themselves.
                check_gaps = bool(
                    (old_entry.get("files") or {}).get(f"{symbol}_M1.parquet")
                ) or symbol in duk_calendar.FX_SYMBOLS
                log(
                    f"{symbol}: fetching {code} {fetch_start} -> "
                    f"{candle_fetch_end}"
                )
                try:
                    candle_report = _process_symbol(
                        _SymbolJob(
                            data_root=data_root,
                            raw_dir=raw_dir,
                            symbol=symbol,
                            dukascopy_symbol=code,
                            factor=factor,
                            fetch_start=fetch_start,
                            fetch_end=candle_fetch_end,
                        ),
                        full=full,
                        tf_rebuild=tf_rebuild,
                        tfs=candle_tfs,
                        check_gaps=check_gaps,
                        coverage_floor=coverage_floor,
                        expected_span=_expected_m1_span(old_entry, symbol),
                        fetcher=fetch_fn,
                        staged=staged,
                    )
                except Exception as exc:  # noqa: BLE001 - collect per-symbol failures
                    logger.exception("Dukascopy update failed for %s", symbol)
                    candle_report = SymbolReport(
                        symbol=symbol,
                        dukascopy_symbol=code,
                        status="failed",
                        error=str(exc),
                    )
                _merge_symbol_reports(sym_report, candle_report)
            if tick_window is not None:
                fetch_start, _ = tick_window
                log(
                    f"{symbol}: fetching {code} ticks "
                    f"{fetch_start} -> {fetch_end}"
                )
                try:
                    tick_report = _process_symbol_ticks(
                        data_root,
                        raw_dir,
                        symbol,
                        code,
                        factor,
                        fetch_start,
                        fetch_end,
                        tfs=tick_tfs,
                        tick_fetcher=tick_fetch_fn,
                        staged=staged,
                        old_entry=old_entry,
                    )
                except Exception as exc:  # noqa: BLE001 - collect per-symbol failures
                    logger.exception(
                        "Dukascopy tick update failed for %s", symbol
                    )
                    tick_report = SymbolReport(
                        symbol=symbol,
                        dukascopy_symbol=code,
                        status="failed",
                        error=str(exc),
                    )
                _merge_symbol_reports(sym_report, tick_report)
            if sym_report.status == "pending":
                sym_report.status = "up-to-date"
        report.symbols.append(sym_report)

        if sym_report.status == "updated":
            updated_entries[symbol] = (
                sym_report.file_entries,
                sym_report.missing_days,
            )
        elif sym_report.status in {"failed", "incomplete"}:
            failures.append(f"{symbol}: {sym_report.error or sym_report.status}")

    if failures:
        for tmp, _final in staged:
            tmp.unlink(missing_ok=True)
        raise IncompleteFetchError("; ".join(failures))

    # Atomic publish under the per-source manifest lock: rename every staged
    # temp into place, then write the manifest last. The manifest is re-read
    # inside the lock so a concurrent writer's entries are not clobbered.
    with ohlcv_store.manifest_update_lock(data_root, SOURCE):
        current = ohlcv_store.read_manifest(data_root, SOURCE)
        new_manifest = _rebuild_manifest(current, updated_entries)
        for tmp, final in staged:
            os.replace(tmp, final)
            report.published.append(str(final.relative_to(src_dir)))
        ohlcv_store.write_manifest(data_root, SOURCE, new_manifest)
    report.manifest_written = True
    report.published.append(MANIFEST_NAME)
    return report


#: ``update_dataset`` kwargs that carry request scope. Any new kwarg that
#: changes what is fetched or published must be added here, or the viewer's
#: single-flight key will coalesce requests that should not coalesce (#488).
#: Ignored compatibility kwargs (``price_type``/``merge_tick``/``merge_s1``)
#: stay OUT: identical work must share one key. ``supports_scoped_fetch``
#: derives capability from exactly this list, and the viewer's
#: single-flight key honours exactly these fields — one definition shared
#: by both sides so they cannot drift (#488).
SCOPED_FETCH_PARAMS = ("timeframes",)


def supports_scoped_fetch() -> bool:
    """True when ``update_dataset`` accepts every scope field the viewer keys on.

    Derived from the signature — not a settable flag — so the capability
    and the viewer's key collapse cannot drift: adding the params flips
    this automatically, and ``viewer/main.py``'s
    ``_download_request_key_for_source`` must honour
    ``SCOPED_FETCH_PARAMS`` in the same change (#488).
    """
    params = inspect.signature(update_dataset).parameters
    return all(field in params for field in SCOPED_FETCH_PARAMS)


# Lockstep guard (#488): if a scope field is renamed or dropped on either
# side, ``supports_scoped_fetch()`` flips False and the viewer's
# single-flight key silently stops distinguishing scoped requests — a
# tick-only download would then coalesce with a monthly one. Fail at import
# instead of at request time.
assert supports_scoped_fetch(), (
    "SCOPED_FETCH_PARAMS must name real update_dataset parameters"
)


def verify_manifest(data_root: str | Path) -> list[str]:
    """Check manifest ``rows``/``first``/``last`` against parquet metadata.

    Returns a list of human-readable mismatches (empty when consistent).
    Reads only parquet footers — cheap enough to run after every publish.
    """
    data_root = Path(data_root)
    manifest = ohlcv_store.read_manifest(data_root, SOURCE)
    problems: list[str] = []
    for symbol, entry in manifest.items():
        if not isinstance(entry, dict):
            continue
        for fname, info in (entry.get("files") or {}).items():
            path = _manifest_file_path(data_root, str(symbol), str(fname))
            if path is None:
                # Foreign file (e.g. a viewer-written M30): not this
                # pipeline's publish, so not its consistency problem.
                continue
            if not path.exists():
                problems.append(f"{symbol}/{fname}: missing file")
                continue
            footer = _parquet_footer(path)
            if footer is None:
                problems.append(f"{symbol}/{fname}: unreadable")
                continue
            if footer.get("rows") != info.get("rows"):
                problems.append(
                    f"{symbol}/{fname}: rows {footer.get('rows')} != manifest {info.get('rows')}"
                )
                continue
            if "first" in footer and (
                footer.get("first") != info.get("first")
                or footer.get("last") != info.get("last")
            ):
                problems.append(
                    f"{symbol}/{fname}: span {footer.get('first')}..{footer.get('last')} "
                    f"!= manifest {info.get('first')}..{info.get('last')}"
                )
    return problems

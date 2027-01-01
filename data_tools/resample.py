"""
Resample Tool — Generate higher timeframes from lower ones.

Given M1 (or any source timeframe) data, generate M5, M15, M30, H1, H4, D1.
OHLCV rules: Open=first, High=max, Low=min, Close=last, Volume=sum.

Usage:
    python -m data_tools.resample --source ~/data/ohlcv/dukascopy/EURUSD/EURUSD_H1.parquet \
        --timeframes 4h,1d
    python -m data_tools.resample --source ~/data/ohlcv/dukascopy/EURUSD/EURUSD_M1.parquet \
        --timeframes 5m,15m,30m,1h,4h,1d
    python -m data_tools.resample --source-dir ~/data/ohlcv/dukascopy/ \
        --from 1h --timeframes 4h,1d
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import numpy as np
import pandas as pd

from data_tools.path_safety import validate_dataset_component
from shared import ohlcv_store

logger = logging.getLogger(__name__)

# Map our timeframe names to pandas offset aliases
TIMEFRAME_MAP = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1h",
    "4h": "4h",
    "1d": "1D",
    # `W-MON`, not `1W`. They are the same frequency but not the same *labelling*: `1W` is
    # W-SUN **right-closed**, so pandas labels a weekly bar with the Sunday its week *ends* on.
    # `shared/market_calendar.py` states the rule this repo works to - "A bar's timestamp is the
    # *start* of the interval it summarises" - and says a weekly bar is "stamped on Monday".
    # `live_runner/signal_sources/execution_timing.py::_next_candle_close` anchors weeks on
    # Monday for the same reason. `1W` was the single outlier on all three counts.
    #
    # A plain left/left W-MON bucket is [Monday 00:00, next Monday 00:00), which puts the FX/CFD
    # week open (Sunday ~21:00-22:00 UTC) in the *previous* week. `resample_with_origin` therefore
    # shifts weekly input by `WEEKLY_SHIFT` first - see there.
    #
    # Migration: weekly files written before this change carry Sunday labels. They cannot be
    # merged with new Monday-labelled bars (that would store the same week twice), so
    # `merge_resampled_history` refuses them - see `assert_no_legacy_weekly_labels`.
    "1w": "W-MON",
}

#: Weekly bars are bucketed on a week that starts at **Sunday 00:00 UTC** and is stamped with the
#: following Monday. The FX/CFD week opens on Sunday evening (~21:00-22:00 UTC) and belongs to the
#: week it opens, not the one that just closed; US equities trade Monday-Friday and are unaffected.
#: Implemented as a one-day shift of the input before a Monday-anchored left/left bucket, which
#: leaves the label numerically equal to the Monday that follows the bucket's Sunday start.
#: Post-market bars that cross midnight UTC on Friday land on Saturday and stay in their own week.
WEEKLY_RULE = TIMEFRAME_MAP["1w"]
WEEKLY_SHIFT = pd.Timedelta(days=1)

# Ordering for validation (lower index = smaller timeframe)
TIMEFRAME_ORDER = ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]


def _sum_preserving_missing(values: pd.Series) -> float:
    total = values.sum(min_count=1)
    return float(total) if pd.notna(total) else float("nan")


#: Most volume cells gathered at once by :func:`_bucket_volume_sums`.
_GATHER_CELLS = 1_000_000
#: Buckets this long are summed one by one: gathering them costs more than the call.
_DIRECT_SUM_ROWS = 500


def _bucket_volume_sums(volume: pd.Series, bucket_sizes: np.ndarray) -> np.ndarray:
    """:func:`_sum_preserving_missing` of every bucket, without one Python call per bucket.

    ``volume`` is sorted by bucket and ``bucket_sizes`` holds the row count of each bucket in
    order. The totals must keep their exact bits, because stored bars are hashed. pandas' own
    grouped ``"sum"`` rounds differently and moves the last digit of many volumes, so buckets of
    equal size are stacked into a matrix and summed along its rows: the same NumPy pairwise sum
    ``Series.sum`` runs on a single bucket.
    """
    values = volume.to_numpy(dtype=np.float64)
    present = ~np.isnan(values)
    filled = np.where(present, values, 0.0)
    starts = np.cumsum(bucket_sizes) - bucket_sizes
    totals = np.full(len(bucket_sizes), np.nan)
    for size in np.unique(bucket_sizes[bucket_sizes > 0]):
        same_size = np.flatnonzero(bucket_sizes == size)
        if size >= _DIRECT_SUM_ROWS:
            for bucket in same_size:
                rows = slice(starts[bucket], starts[bucket] + size)
                if present[rows].any():
                    totals[bucket] = filled[rows].sum()
            continue
        step = max(1, _GATHER_CELLS // int(size))
        for first in range(0, len(same_size), step):
            chosen = same_size[first : first + step]
            cells = starts[chosen][:, None] + np.arange(size)
            sums = filled[cells].sum(axis=1)
            sums[~present[cells].any(axis=1)] = np.nan
            totals[chosen] = sums
    return totals


def _aggregation_for(columns: list[str]) -> dict[str, str | object]:
    """OHLCV aggregation with retention for extra columns (C5).

    Spread / bid_* / ask_* OHLCV siblings aggregate like their plain
    counterparts (high→max, low→min, open→first, close→last, volume→sum),
    so resampled bid/ask ranges stay true ranges instead of last-ticks.
    Other numeric extras ride along with "last"; non-numeric extras keep
    "first". ``zero_volume_bar`` is excluded here and recomputed from the
    merged volume after resampling (a merged bucket is zero-volume only
    when every sub-bucket was).
    """
    agg: dict[str, str | object] = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": _sum_preserving_missing,
    }
    for column in columns:
        if column in agg or column == "timestamp" or column == "zero_volume_bar":
            continue
        lowered = column.lower()
        if lowered.endswith(("_high", ".high")):
            agg[column] = "max"
        elif lowered.endswith(("_low", ".low")):
            agg[column] = "min"
        elif lowered.endswith(("_open", ".open")):
            agg[column] = "first"
        elif lowered.endswith(("_close", ".close")):
            agg[column] = "last"
        elif "volume" in lowered or lowered.endswith("_vol"):
            agg[column] = "sum"
        elif lowered == "spread":
            # Current spread, not the bucket's first tick.
            agg[column] = "last"
        else:
            agg[column] = "first"
    return agg


def _resample_kwargs(rule: str, origin: str) -> dict[str, object]:
    """The `resample()` keyword arguments for one rule, and why `origin` may be absent.

    `label`/`closed` are pinned rather than left to pandas, because the defaults are *per
    frequency*: intraday and daily offsets default to left/left, while weekly, monthly and
    quarterly default to right/right. Left alone, one function labelled daily bars by their
    first day and weekly bars by their last. Measured: forcing left/left is bit-identical for
    1min/5min/15min/30min/1h/4h/1D, and only `1w` changes.

    `origin` is a **tick-only** parameter. It shifts buckets for h/m/s/ms/us/ns and is silently
    ignored for everything else - D, W, M and the fixed frequencies - while making pandas emit
    `RuntimeWarning: The 'origin' keyword does not take effect ...`. So it is passed only where
    it has effect: for the rest of the table it did nothing except produce a warning on every
    call, and a warning that always fires is one an operator learns to skip.

    Named and separate so the rule is directly testable. Asserting on the *absence of a warning*
    is not: pandas' warning is not reliably capturable in-process, and the property that actually
    matters - which rules receive `origin` - is a pure function of the rule.
    """
    kwargs: dict[str, object] = {"label": "left", "closed": "left"}
    # `isinstance(..., Tick)` rather than reading `offset.nanos`: `nanos` *raises* for a non-fixed
    # frequency, and does so inconsistently - `Week` raises while `Day` returns a value - so
    # probing it is not a reliable test of tick-likeness.
    if isinstance(pd.tseries.frequencies.to_offset(rule), pd.tseries.offsets.Tick):
        kwargs["origin"] = origin
    return kwargs


def resample_with_origin(
    df: pd.DataFrame,
    rule: str,
    *,
    origin: str = "start_day",
    timestamp_col: str = "timestamp",
) -> pd.DataFrame:
    """Shared resample helper with explicit bucket origin (C5).

    Empty buckets are dropped LOUDLY (count-logged, so gaps stay visible instead
    of vanishing); extra columns (spread, bid_*/ask_*) are retained via
    :func:`_aggregation_for`.

    **``origin`` only applies to tick-like rules**, which is a narrower claim than this
    docstring used to make. It used to say "Buckets align to UTC via ``origin``", implying it
    governed every rule. Measured: ``origin`` shifts buckets for ``h``/``m``/``s``/``ms``/``us``/
    ``ns`` and is **silently ignored for everything else** - ``D``, ``W``, ``M`` and the fixed
    frequencies - while emitting ``RuntimeWarning: The 'origin' keyword does not take effect when
    resampling with a 'freq' that is not Tick-like``. So for half this module's table the parameter
    did nothing except produce a warning on every call.

    Measured on data deliberately not starting on a bucket boundary: with ``origin="start_day"`` an
    hourly series buckets at 05:00 and with ``origin="start"`` at 05:17 - the parameter works. The
    same comparison for ``1D`` and ``1W`` gives identical buckets for every origin.

    So ``origin`` is now passed only where it has effect. That is behaviour-identical for all eight
    rules - verified bucket-for-bucket, index and aggregate - and it removes a warning that would
    otherwise fire on every daily and weekly resample. A warning that always fires is a warning an
    operator learns to skip, which is the trade this module already avoids elsewhere by *counting*
    dropped buckets rather than passing over them in silence.
    """
    frame = df.copy()
    frame[timestamp_col] = pd.to_datetime(frame[timestamp_col], utc=True)
    frame = frame.set_index(timestamp_col).sort_index()
    if rule == WEEKLY_RULE:
        # See WEEKLY_SHIFT: Sunday-evening bars join the week that follows them. The labels that
        # come out are the Mondays of the *shifted* index, which are the Mondays of the real week.
        frame.index = frame.index + WEEKLY_SHIFT
    had_zero_volume_flag = "zero_volume_bar" in frame.columns
    # `label`/`closed` are pinned rather than left to pandas, because the defaults are *per
    # frequency*: intraday and daily offsets default to left/left, while weekly, monthly, quarterly
    # and yearly default to right/right. Left alone, this one function labelled daily bars by
    # their first day and weekly bars by their last - so a daily bar and a weekly bar in the same
    # frame could not be read with the same expression, against the documented rule above.
    #
    # Measured: forcing left/left is bit-identical for 1min/5min/15min/30min/1h/4h/1D. Only `1w`
    # changes, which is the point.
    # Named once and used at both call sites below, because the two have to agree: if the
    # `zero_volume_bar` fallback resampled on different boundaries its flags would silently stop
    # lining up with the bars they describe. That call is currently unreachable, so nothing
    # enforces the pairing except this.
    resample_kwargs = _resample_kwargs(rule, origin)
    resampler = frame.resample(rule, **resample_kwargs)
    aggregation = _aggregation_for([str(column) for column in frame.columns])
    # Other dtypes (integer, object, nullable) keep the per-bucket call and its result dtype.
    volume = frame["volume"] if "volume" in frame.columns else None
    fast_volume = isinstance(volume, pd.Series) and volume.dtype == np.float64
    if fast_volume:
        aggregation["volume"] = "sum"  # keeps the column's place; replaced below
    resampled = resampler.agg(aggregation)
    if fast_volume:
        resampled["volume"] = _bucket_volume_sums(volume, resampler.size().to_numpy())
    if had_zero_volume_flag:
        if "volume" in resampled.columns:
            # Recompute from merged volume: zero only when every
            # sub-bucket was zero (CodeRabbit round).
            resampled["zero_volume_bar"] = (
                pd.to_numeric(resampled["volume"], errors="coerce").fillna(0.0) <= 0.0
            )
        else:
            resampled["zero_volume_bar"] = (
                frame[["zero_volume_bar"]]
                .resample(rule, **resample_kwargs)
                .min()
            )
    empty_buckets = int(resampled["open"].isna().sum()) if "open" in resampled else 0
    if empty_buckets:
        logger.warning(
            "Resample %s dropped %d empty bucket(s); gaps stay visible in coverage checks",
            rule,
            empty_buckets,
        )
    return resampled.dropna(subset=["open"]).reset_index()


def resample_ohlcv(df: pd.DataFrame, target_tf: str) -> pd.DataFrame:
    """Resample OHLCV DataFrame to a higher timeframe.

    Args:
        df: DataFrame with 'timestamp', 'open', 'high', 'low', 'close', 'volume' columns.
        target_tf: Target timeframe (e.g., '5m', '1h', '4h', '1d').

    Returns:
        Resampled DataFrame.
    """
    if target_tf not in TIMEFRAME_MAP:
        raise ValueError(f"Unknown timeframe '{target_tf}'. Use: {list(TIMEFRAME_MAP.keys())}")

    return resample_with_origin(df, TIMEFRAME_MAP[target_tf])


class LegacyWeeklyLabelError(ValueError):
    """A stored weekly file uses a different week labelling from the current resampler."""


def assert_no_legacy_weekly_labels(existing: pd.DataFrame, source: Path | str) -> None:
    """Refuse to merge into a weekly series whose bars are not Monday 00:00 UTC.

    Weekly bars used to be stamped with the Sunday their week *ended* on (pandas' right-closed
    ``1W``). Merging recomputed Monday-stamped bars into such a file keeps both labels, so every
    overlapping week is stored twice - once from each convention, with different open and volume.
    That cannot be repaired by merging: the old bars are aggregates, and their week cannot be
    recomputed from the partial source in hand, while relabelling them would guess which Sunday
    session belonged to which week. Dropping them would silently discard history.

    So this fails closed. Regenerate the file from daily or intraday source data (delete the old
    ``1w.parquet`` and resample again), then merge as normal.
    """
    if existing.empty or "timestamp" not in existing.columns:
        return
    stamps = pd.to_datetime(existing["timestamp"], utc=True, errors="coerce").dropna()
    off_monday = stamps[(stamps.dt.weekday != 0) | (stamps != stamps.dt.normalize())]
    if off_monday.empty:
        return
    raise LegacyWeeklyLabelError(
        f"{source} holds {len(off_monday)} weekly bar(s) not stamped Monday 00:00 UTC "
        f"(first: {off_monday.iloc[0].isoformat()}); it predates the Monday-start weekly "
        "convention. Merging would store the same weeks twice. Delete the file and re-resample "
        "it from the daily/intraday source."
    )


def assert_stored_weekly_file_current(path: Path) -> None:
    """Apply :func:`assert_no_legacy_weekly_labels` to a stored ``1w`` parquet, if one exists.

    For writers that merge resampled weekly bars through their own path. Only the timestamp
    column is read. A file that cannot be read is left for the writer's own error handling.
    """
    if not path.exists():
        return
    try:
        stored = pd.read_parquet(path, columns=["timestamp"])
    except (OSError, ValueError, KeyError):
        return
    assert_no_legacy_weekly_labels(stored, path)


def merge_resampled_history(
    existing_path: Path, resampled: pd.DataFrame, timeframe: str | None = None
) -> pd.DataFrame:
    """Merge freshly resampled bars with the stored higher-timeframe history.

    Resampling only sees the rows of the source file it was given, so writing
    the result directly over an existing {tf}.parquet would silently drop any
    older history that is no longer present in the source. Merging keeps the
    union of both, with the newer resampled values winning on duplicate
    timestamps (DV-B23).

    For ``timeframe="1w"`` the stored file must already follow the Monday-start convention or
    :class:`LegacyWeeklyLabelError` is raised; see :func:`assert_no_legacy_weekly_labels`.
    """
    try:
        existing = pd.read_parquet(existing_path)
    except (OSError, ValueError) as exc:
        logger.warning("Could not read existing resample target %s: %s", existing_path, exc)
        return resampled

    if existing.empty:
        return resampled

    existing = existing.copy()
    existing.columns = [str(column).lower() for column in existing.columns]
    if "timestamp" not in existing.columns:
        return resampled

    existing["timestamp"] = pd.to_datetime(existing["timestamp"], utc=True, errors="coerce")
    existing = existing.dropna(subset=["timestamp"])
    if timeframe == "1w":
        assert_no_legacy_weekly_labels(existing, existing_path)

    combined = (
        pd.concat([existing, resampled], ignore_index=True, sort=False)
        .sort_values("timestamp")
        .drop_duplicates(subset=["timestamp"], keep="last")
        .reset_index(drop=True)
    )
    return combined


def _store_dataset_root(source_path: Path) -> Path | None:
    """The ``ohlcv`` directory containing ``source_path``, if any."""
    return next(
        (parent for parent in (source_path, *source_path.parents) if parent.name == "ohlcv"),
        None,
    )


def _dataset_identity(
    source_path: Path, data_root: Path | None
) -> tuple[Path, str, str, ohlcv_store.DatasetEntry | None] | None:
    """``(data_root, source, symbol, manifest entry)`` for a store parquet.

    The manifest entry supplies ``asset_class``/``region``/``source_symbol``
    when the source dataset is declared; an undeclared file still resamples
    but writes with empty metadata (``validate_manifest`` will flag it).
    """
    ohlcv_dir = _store_dataset_root(source_path)
    if ohlcv_dir is None:
        return None
    root = Path(data_root) if data_root is not None else ohlcv_dir.parent
    parsed = ohlcv_store.parse_dataset_path(root, source_path)
    if parsed is None:
        return None
    source, symbol, _filename = parsed
    entry = ohlcv_store.entry_for_path(root, source_path)
    return root, source, symbol, entry


def resample_file(
    source_path: Path,
    timeframes: list[str],
    *,
    data_root: Path | None = None,
    symbol: str | None = None,
    asset_class: str | None = None,
    region: str | None = None,
    source_symbol: str | None = None,
) -> list[Path]:
    """Resample a store parquet to higher timeframes, writing via the manifest.

    Args:
        source_path: Path to a source OHLCV parquet inside the store
            (``<root>/ohlcv/<source>/<SYMBOL>/<SYMBOL>_<TF>.parquet``).
        timeframes: List of target timeframes (e.g., ['5m', '15m', '1h']).
        data_root: Data root override; inferred from ``source_path``.
        symbol: Write targets under this symbol instead of the source's
            (alias resampling, e.g. requested-name copies of canonical data).
        asset_class/region/source_symbol: Manifest metadata overrides; the
            source dataset's manifest entry supplies them otherwise.

    Returns:
        List of output file paths.
    """
    identity = _dataset_identity(Path(source_path), data_root)
    if identity is None:
        raise ValueError(
            f"{source_path} is not an OHLCV store dataset; resample_file writes "
            "through shared.ohlcv_store and needs a manifest-declared source"
        )
    root, source, src_symbol, entry = identity

    df = pd.read_parquet(source_path)

    # Normalize columns
    df.columns = [c.lower() for c in df.columns]
    required = {"timestamp", "open", "high", "low", "close", "volume"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Missing columns: {missing}")

    target_symbol = str(symbol or src_symbol)
    entry_asset_class = entry.asset_class if entry is not None else ""
    entry_region = entry.region if entry is not None else ""
    entry_source_symbol = entry.source_symbol if entry is not None else ""
    target_asset_class = str(asset_class) if asset_class is not None else entry_asset_class
    target_region = str(region) if region is not None else entry_region
    target_source_symbol = (
        str(source_symbol) if source_symbol is not None else entry_source_symbol
    )

    results = []

    for tf in timeframes:
        out_path = ohlcv_store.data_path(root, source, target_symbol, tf)
        resampled = resample_ohlcv(df, tf)
        if out_path.exists():
            resampled = merge_resampled_history(out_path, resampled, tf)
        ohlcv_store.write_frame(
            root,
            source,
            target_symbol,
            tf,
            resampled,
            asset_class=target_asset_class,
            region=target_region,
            source_symbol=target_source_symbol,
        )
        logger.info("  %s: %d → %d rows → %s", tf, len(df), len(resampled), out_path)
        results.append(out_path)

    return results


def _resolve_store_root(source_dir: Path) -> tuple[Path, str] | None:
    """``(data_root, source)`` for a directory argument.

    Accepts a data root (contains ``ohlcv/``), an ``ohlcv`` root, or one
    source directory inside it. Returns None for anything else.
    """
    path = Path(source_dir)
    if (path / "ohlcv").is_dir():
        return path, ""
    if path.name == "ohlcv":
        return path.parent, ""
    if path.parent.name == "ohlcv":
        return path.parent.parent, path.name
    return None


def resample_directory(source_dir: Path, from_tf: str, timeframes: list[str]) -> list[Path]:
    """Resample every store dataset at ``from_tf`` under a data/source dir.

    ``source_dir`` may be the data root, the ``ohlcv`` root, or a single
    source directory; datasets come from the manifest, never a filesystem
    glob.
    """
    validate_dataset_component(from_tf, name="source timeframe")
    for timeframe in timeframes:
        validate_dataset_component(timeframe, name="target timeframe")
    resolved = _resolve_store_root(Path(source_dir))
    if resolved is None:
        logger.warning("%s is not an OHLCV store directory", source_dir)
        return []
    data_root, source = resolved

    datasets = ohlcv_store.list_datasets(data_root, source=source, timeframe=from_tf)
    if not datasets:
        logger.warning("No %s datasets found under %s", from_tf, source_dir)
        return []

    all_results = []
    for dataset in datasets:
        logger.info("Resampling %s/%s (%s)...", dataset.source, dataset.symbol, dataset.timeframe)
        try:
            frame = ohlcv_store.read_frame(dataset)
            for tf in timeframes:
                out_path = ohlcv_store.data_path(data_root, dataset.source, dataset.symbol, tf)
                resampled = resample_ohlcv(frame, tf)
                if out_path.exists():
                    resampled = merge_resampled_history(out_path, resampled, tf)
                ohlcv_store.write_frame(
                    data_root,
                    dataset.source,
                    dataset.symbol,
                    tf,
                    resampled,
                    asset_class=dataset.asset_class,
                    region=dataset.region,
                    source_symbol=dataset.source_symbol,
                )
                logger.info("  %s: %d → %d rows → %s", tf, len(frame), len(resampled), out_path)
                all_results.append(out_path)
        except Exception:
            logger.exception("  Resampling %s failed", dataset.symbol)

    return all_results


def update_catalog(data_dir: Path | None = None):
    """Rebuild the catalog after resampling."""
    try:
        from data_tools.catalog_builder import build_catalog
        from shared.constants import DATA_DIR as _DEFAULT_DATA_DIR

        root = data_dir or _DEFAULT_DATA_DIR
        catalog = build_catalog(root)
        from data_tools.catalog_builder import write_catalog_json

        write_catalog_json(root / "catalog.json", catalog)
        logger.info("Catalog updated: %d datasets", catalog["summary"]["total_datasets"])
    except Exception as e:
        logger.warning("Could not update catalog: %s", e)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
    parser = argparse.ArgumentParser(description="Resample OHLCV data to higher timeframes")
    parser.add_argument("--source", type=str, help="Source parquet file path")
    parser.add_argument(
        "--source-dir", type=str, help="Source directory (resample all matching files)"
    )
    parser.add_argument(
        "--from", dest="from_tf", default="1m", help="Source timeframe (for --source-dir)"
    )
    parser.add_argument(
        "--timeframes",
        required=True,
        help="Comma-separated target timeframes (5m,15m,30m,1h,4h,1d)",
    )
    parser.add_argument(
        "--output",
        type=str,
        help="(unsupported) resampled datasets are always written into the "
        "OHLCV store next to their source",
    )
    parser.add_argument(
        "--update-catalog", action="store_true", help="Update catalog.json after resampling"
    )
    args = parser.parse_args(argv)

    timeframes = [t.strip() for t in args.timeframes.split(",")]

    if args.output:
        parser.error(
            "--output is not supported: resampled datasets are written into the "
            "OHLCV store next to their source dataset"
        )

    if args.source:
        source = Path(args.source)
        if not source.exists():
            parser.error(f"Source file not found: {source}")
        logger.info("Resampling %s → %s", source, timeframes)
        resample_file(source, timeframes)

    elif args.source_dir:
        source_dir = Path(args.source_dir)
        if not source_dir.exists():
            parser.error(f"Source directory not found: {source_dir}")
        logger.info("Resampling all %s files under %s → %s", args.from_tf, source_dir, timeframes)
        resample_directory(source_dir, args.from_tf, timeframes)

    else:
        parser.error("Either --source or --source-dir required")

    if args.update_catalog:
        update_catalog()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Download the default multi-asset grid market data from Dukascopy.

Canonical requested universe:
  XAUUSD, SP500, NAS100, EURUSD, USDJPY, OIL

Dukascopy symbols are canonicalized before download:
  SP500  -> pipeline canonical SP500
  NAS100 -> pipeline canonical NAS100
  OIL    -> pipeline canonical CRUDE (or BRENT with --oil-type UKOIL/BRENT)

The script routes every fetch through the Dukascopy pipeline
(``data_tools.dukascopy.pipeline.update_dataset``) — the only writer of
``ohlcv/dukascopy`` — which stores two-sided bid/ask M1 and rebuilds every
higher timeframe from M1. There is no per-timeframe or single-side download
mode: ``--price-type ask`` is meaningless here because both sides are always
stored, so ask-side consumers read the ``ask_*`` columns. The pipeline's own
timeframe set is M1/M5/M15/H1/H4/D1/W1; this tool additionally derives 30m
from the stored M1 and materializes byte-identical alias copies under the
requested symbol names (e.g. ``OIL`` for ``CRUDE``) so
``runner.backtest_grid`` can backtest the exact requested grid.
"""
from __future__ import annotations

import argparse
import json
import shutil
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from data_tools.file_fingerprint import file_fingerprint, files_have_same_content
from data_tools.resample import merge_resampled_history, resample_ohlcv
from shared import ohlcv_store
from shared.atomic_io import atomic_replace, write_parquet_atomically
from shared.constants import (
    DATA_DIR,
    GRID_TIMEFRAME_ALIASES,
    VALID_TIMEFRAMES,
    normalize_timeframe,
)

DEFAULT_SYMBOLS = ["XAUUSD", "SP500", "NAS100", "EURUSD", "USDJPY", "OIL"]
# The canonical granularity order is owned by shared.constants; this module takes
# the subset it can actually serve rather than restating it. The old comment here
# claimed the list was "every normalized timeframe we support" and that it "must
# stay in sync", which was a hand-copied literal that had already drifted - tick,
# s1 and 1w were missing while the other tools handled all three.
#
# tick and s1 are excluded on purpose: every series here is resampled from a
# 1-minute source, and nothing can be resampled to something finer than its input.
# 1w is excluded too, but for a different reason: the same resampler produces 4h
# and 1d from 1m, and data_tools/resample.py lists 1w, so weekly bars look
# derivable and the exclusion may be an oversight. That is a decision about this
# pipeline rather than something to settle by editing a constant, so the set is
# pinned by a test and the question is left visible.
# mn1 is excluded because data_tools/resample.py's TIMEFRAME_MAP has no monthly
# rule; the Dukascopy pipeline resamples MN1 itself (#488).
UNSUPPORTED_TIMEFRAMES = frozenset({"tick", "s1", "1w", "mn1"})
TIMEFRAME_ORDER = [tf for tf in VALID_TIMEFRAMES if tf not in UNSUPPORTED_TIMEFRAMES]
# The CLI default is the served set, not a fourth copy of the same list.
DEFAULT_TIMEFRAMES = list(TIMEFRAME_ORDER)
SUPPORTED_TIMEFRAMES = frozenset(TIMEFRAME_ORDER)
DEFAULT_START = "2020-01-01"
CANONICAL_SYMBOLS = {
    "SP500": "US500",
    "NAS100": "USTEC",
    "OIL": "USOIL",
}
OIL_ALIASES = {
    "USOIL": "USOIL",
    "WTI": "USOIL",
    "CL": "USOIL",
    "UKOIL": "UKOIL",
    "BRENT": "UKOIL",
}
# One definition, in shared.constants. See the note there for why this is
# deliberately wider than TIMEFRAME_ALIASES.
TIMEFRAME_ALIASES = GRID_TIMEFRAME_ALIASES


def parse_csv_list(raw: str) -> list[str]:
    return [item.strip().upper() for item in raw.split(",") if item.strip()]


def normalize_symbol(symbol: str, oil_alias: str = "USOIL") -> str:
    cleaned = str(symbol or "").strip().upper()
    if cleaned == "OIL":
        return OIL_ALIASES.get(oil_alias.upper(), oil_alias.upper())
    return CANONICAL_SYMBOLS.get(cleaned, cleaned)


def normalize_timeframe_value(value: str) -> str:
    lowered = str(value or "").strip().lower()
    return normalize_timeframe(TIMEFRAME_ALIASES.get(lowered, lowered))


def _timeframe_sort_key(timeframe: str) -> tuple[int, str]:
    """Stable sort key for timeframes.

    Unknown timeframes sort after all known ones instead of raising a
    ``ValueError`` (the previous ``list.index`` based sort aborted the entire
    download batch when an unmapped timeframe such as ``30m`` slipped through).
    """
    try:
        return (TIMEFRAME_ORDER.index(timeframe), timeframe)
    except ValueError:
        return (len(TIMEFRAME_ORDER), timeframe)


#: Provenance column recording which quote side fed each canonical bar (C5).
OHLCV_SOURCE_COLUMN = "ohlcv_source_side"


def normalize_ohlcv_columns(path: Path) -> None:
    """Fill canonical OHLCV columns from bid/ask columns with bid priority (C5).

    Bid wins wherever present (trades lift the bid side convention used
    downstream); ask only fills bid gaps. The winning side per bar is
    recorded in ``OHLCV_SOURCE_COLUMN`` instead of being dropped with the
    source columns.
    """
    if not path.exists() or path.stat().st_size == 0:
        return
    df = pd.read_parquet(path)
    df.columns = [c.lower() for c in df.columns]
    if "timestamp" not in df.columns:
        return
    sides = pd.Series("unresolved", index=df.index)
    for target in ("open", "high", "low", "close", "volume"):
        sides = _resolve_bid_ask_side(df, sides, target)
    for col in ["open", "high", "low", "close", "volume"]:
        if col not in df.columns:
            df[col] = pd.NA
    df[OHLCV_SOURCE_COLUMN] = sides
    canonical = ["timestamp", "open", "high", "low", "close", "volume"]
    # ``bid_*`` columns are dropped: canonical OHLCV already carries the
    # bid-priority values and ``ohlcv_source_side`` records which side fed
    # each bar. ``ask_*`` columns MUST survive (maintainer decision
    # 2026-11-22): the slippage bar-spread model prices FX/CFD fills off
    # the quoted ask-minus-bid spread, so dropping them would silently
    # degrade every spread-aware run to the fixed-bps fallback.
    raw_quote_columns = {
        f"bid_{field}"
        for field in ("open", "high", "low", "close", "volume")
    }
    metadata_columns = [
        column
        for column in df.columns
        if column not in canonical
        and column not in raw_quote_columns
        and column != OHLCV_SOURCE_COLUMN
    ]
    keep = [*canonical, *metadata_columns, OHLCV_SOURCE_COLUMN]
    df = df[[col for col in keep if col in df.columns]]
    write_parquet_atomically(path, df)


def _resolve_bid_ask_side(df: pd.DataFrame, sides: pd.Series, target: str) -> pd.Series:
    """Fill one canonical column with bid priority; return updated sides."""

    bid_col, ask_col = f"bid_{target}", f"ask_{target}"
    has_bid = bid_col in df.columns
    has_ask = ask_col in df.columns
    if target not in df.columns:
        if has_bid:
            df[target] = df[bid_col]
        elif has_ask:
            df[target] = df[ask_col]
        else:
            df[target] = pd.NA
            return sides
    if has_bid:
        df[target] = df[target].fillna(df[bid_col])
    if has_ask:
        df[target] = df[target].fillna(df[ask_col])
    if has_bid:
        sides = sides.mask(df[bid_col].notna(), "bid")
    if has_ask:
        sides = sides.mask(sides.eq("unresolved") & df[ask_col].notna(), "ask")
    return sides


def parquet_rows(path: Path) -> int:
    if not path.exists() or path.stat().st_size == 0:
        return 0
    return len(pd.read_parquet(path, columns=["timestamp"]))


def symbol_asset_class(canonical_symbol: str) -> str:
    # Resolve Dukascopy aliases/codes to the pipeline's canonical name so the
    # store's asset-class table applies; this tool's own legacy spellings
    # (US500/USTEC/USOIL/UKOIL) are the fallback (#488).
    from data_tools.dukascopy.convert import canonical_symbol as _dukascopy_name
    from shared import ohlcv_store

    resolved_name = _dukascopy_name(canonical_symbol) or canonical_symbol
    resolved = ohlcv_store.default_asset_class("dukascopy", resolved_name)
    if resolved:
        return resolved
    if canonical_symbol in {"US500", "USTEC"}:
        return "indices"
    if canonical_symbol in {"USOIL", "UKOIL"}:
        return "energy"
    return "forex"


def ensure_alias_copy(
    canonical_path: Path,
    requested_symbol: str,
    timeframe: str,
    asset_class: str,
    output_dir: Path,
    *,
    source_symbol: str = "",
) -> Path:
    """Copy the canonical parquet under the requested symbol name.

    The alias is a byte-identical copy declared in the dukascopy manifest via
    :func:`shared.ohlcv_store.register_file`, so ``runner.backtest_grid`` can
    backtest the exact requested grid.

    Equal file size is not freshness: a re-download that merges or replaces rows
    can produce a byte-identical size while the content changed (DV-B30). The
    alias is refreshed whenever the canonical file is newer than the copy.

    Assumes every writer under ``ohlcv/dukascopy/`` goes through this module:
    external restores (rsync -a, tar, git checkout) can reorder mtimes without
    changing content, which would make a stale alias look fresh.
    """
    alias_path = ohlcv_store.data_path(output_dir, "dukascopy", requested_symbol, timeframe)
    canonical_fingerprint = file_fingerprint(canonical_path)
    if (
        alias_path.exists()
        and canonical_fingerprint is not None
        and (
            file_fingerprint(alias_path) == canonical_fingerprint
            or files_have_same_content(canonical_path, alias_path)
        )
    ):
        # Refresh the manifest entry (idempotent) so a fresh file is
        # always manifest-declared even if the manifest was rebuilt.
        ohlcv_store.register_file(
            output_dir,
            "dukascopy",
            requested_symbol,
            timeframe,
            alias_path,
            asset_class=asset_class,
            source_symbol=source_symbol,
        )
        return alias_path
    alias_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_replace(alias_path, lambda target: shutil.copy2(canonical_path, target))
    ohlcv_store.register_file(
        output_dir,
        "dukascopy",
        requested_symbol,
        timeframe,
        alias_path,
        asset_class=asset_class,
        source_symbol=source_symbol,
    )
    return alias_path


def _pipeline_symbol(tool_symbol: str) -> str | None:
    """Pipeline canonical name for this tool's fetch symbol, or None."""
    from data_tools.dukascopy.convert import canonical_symbol

    return canonical_symbol(tool_symbol)


def _fill_canonical_from_ask(frame: pd.DataFrame) -> pd.DataFrame:
    """Fill still-empty canonical OHLCV from ``ask_*`` (bid already applied).

    Pipeline M1 outer-joins the two sides, so a minute only the ask side
    traded has NaN canonical columns after the bid fill; without this the
    30m resample would drop those bars entirely.
    """
    for column in ("open", "high", "low", "close", "volume"):
        ask_col = f"ask_{column}"
        if ask_col not in frame.columns:
            continue
        if column in frame.columns:
            frame[column] = frame[column].fillna(frame[ask_col])
        else:
            frame[column] = frame[ask_col]
    return frame


def _resample_m1_to_30m(
    output_dir: Path,
    *,
    target_symbol: str,
    pipeline_symbol: str,
    asset_class: str,
    start: str | None,
    end: str | None,
) -> Path:
    """Derive the 30m dataset from the pipeline's stored two-sided M1.

    The pipeline publishes M1/M5/M15/H1/H4/D1/W1 only; 30m is a derived
    store dataset (manifest-registered via ``write_frame``), resampled from
    M1 with the same merge-with-history semantics ``resample_file`` used.
    """
    entry = ohlcv_store.find_dataset(
        output_dir, pipeline_symbol, "1m", data_source="dukascopy"
    )
    if entry is None:
        raise ValueError(
            f"no dukascopy {pipeline_symbol}/1m dataset under {output_dir} "
            "after the pipeline update"
        )
    frame = ohlcv_store.read_frame(entry, start=start, end=end)
    frame = _fill_canonical_from_ask(frame)
    resampled = resample_ohlcv(frame, "30m")
    out_path = ohlcv_store.data_path(output_dir, "dukascopy", target_symbol, "30m")
    if out_path.exists():
        resampled = merge_resampled_history(out_path, resampled, "30m")
    return ohlcv_store.write_frame(
        output_dir,
        "dukascopy",
        target_symbol,
        "30m",
        resampled,
        asset_class=asset_class,
        source_symbol=pipeline_symbol,
    )


def _materialize_timeframe(
    output_dir: Path,
    *,
    requested_symbol: str,
    pipeline_symbol: str,
    timeframe: str,
    asset_class: str,
    start: str | None,
    end: str | None,
) -> Path:
    """Path of the store dataset serving ``(requested_symbol, timeframe)``.

    Pipeline-published timeframes are already stored under the canonical
    name; when the requested spelling differs (``OIL`` for ``CRUDE``) a
    byte-identical alias copy is registered in the manifest. 30m is derived
    from M1 on demand.
    """
    if timeframe == "30m":
        return _resample_m1_to_30m(
            output_dir,
            target_symbol=requested_symbol,
            pipeline_symbol=pipeline_symbol,
            asset_class=asset_class,
            start=start,
            end=end,
        )
    canonical_path = ohlcv_store.data_path(
        output_dir, "dukascopy", pipeline_symbol, timeframe
    )
    if not canonical_path.exists():
        raise ValueError(
            f"pipeline published no {pipeline_symbol}/{timeframe} dataset "
            f"at {canonical_path}"
        )
    if requested_symbol == pipeline_symbol:
        return canonical_path
    return ensure_alias_copy(
        canonical_path,
        requested_symbol,
        timeframe,
        asset_class,
        output_dir,
        source_symbol=pipeline_symbol,
    )


def download_symbol(
    *,
    requested_symbol: str,
    canonical_symbol: str,
    timeframes: list[str],
    output_dir: Path,
    start: str,
    end: str | None,
    force: bool,
) -> dict[str, Any]:
    """Fetch one grid symbol through the Dukascopy pipeline and materialize
    the requested symbol/timeframe datasets.

    ``canonical_symbol`` is this tool's fetch spelling (``US500``, ``USTEC``,
    ``USOIL``, ``UKOIL``, or a pipeline name); ``requested_symbol`` is the
    name ``runner.backtest_grid`` asks for. ``end`` is inclusive; the
    pipeline's exclusive bound is derived here. ``force`` maps to the
    pipeline's ``full`` rebuild.
    """
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    pipeline_symbol = _pipeline_symbol(canonical_symbol)
    asset_class = symbol_asset_class(pipeline_symbol or canonical_symbol)
    requested_timeframes = sorted(set(timeframes), key=_timeframe_sort_key)
    known_timeframes = [tf for tf in requested_timeframes if tf in SUPPORTED_TIMEFRAMES]
    timeframe_errors: dict[str, str] = {
        tf: f"unsupported timeframe {tf!r}. Valid: {sorted(SUPPORTED_TIMEFRAMES)}"
        for tf in requested_timeframes
        if tf not in SUPPORTED_TIMEFRAMES
    }

    started_at = datetime.now(timezone.utc).isoformat()
    result: dict[str, Any] = {
        "symbol": requested_symbol,
        "canonical_symbol": canonical_symbol,
        "pipeline_symbol": pipeline_symbol,
        "asset_class": asset_class,
        "requested_timeframes": requested_timeframes,
        "source": "dukascopy",
        "status": "pending",
        "started_at": started_at,
        "paths": {},
    }

    try:
        if pipeline_symbol is None:
            raise ValueError(
                f"Dukascopy pipeline does not serve symbol {canonical_symbol!r}"
            )
        if known_timeframes:
            # Scoped fetch: this symbol only, the requested range, no
            # upload — the weekly cron owns the R2 mirror (#488).
            report = dukascopy_pipeline.update_dataset(
                output_dir,
                symbols=[pipeline_symbol],
                start=start or None,
                end=dukascopy_pipeline.exclusive_end_for_inclusive(end),
                full=force,
            )
            result["pipeline"] = {
                "ok": report.ok,
                "symbols": {
                    entry.symbol: entry.status for entry in report.symbols
                },
            }
            for timeframe in known_timeframes:
                path = _materialize_timeframe(
                    output_dir,
                    requested_symbol=requested_symbol,
                    pipeline_symbol=pipeline_symbol,
                    timeframe=timeframe,
                    asset_class=asset_class,
                    start=start or None,
                    # ``end`` is inclusive here; read_frame's date-only end
                    # bound is inclusive of the day too (#488).
                    end=end or None,
                )
                result["paths"][timeframe] = str(path)
                result["paths"][f"rows_{timeframe}"] = parquet_rows(path)

        if timeframe_errors:
            result["timeframe_errors"] = timeframe_errors
            result["status"] = "failed" if not result["paths"] else "partial"
        elif result["paths"]:
            result["status"] = "ok"
        else:
            result["status"] = "failed"
            result["error"] = "no servable timeframes requested"
    except Exception as exc:
        result["status"] = "failed"
        result["error"] = str(exc)
        if timeframe_errors:
            result["timeframe_errors"] = timeframe_errors

    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Download Dukascopy data for the backtest grid")
    parser.add_argument(
        "--symbols", default=",".join(DEFAULT_SYMBOLS), help="Comma-separated requested symbols"
    )
    parser.add_argument(
        "--timeframes",
        default=",".join(DEFAULT_TIMEFRAMES),
        help="Comma-separated timeframes",
    )
    parser.add_argument("--start", default=DEFAULT_START, help="Start date, default 2020-01-01")
    parser.add_argument(
        "--end",
        default="",
        help="End date, inclusive, empty = last complete UTC day",
    )
    parser.add_argument("--output", type=Path, default=DATA_DIR, help="Data root directory")
    parser.add_argument("--workers", type=int, default=6, help="Parallel symbols")
    parser.add_argument(
        "--oil-type", choices=sorted(OIL_ALIASES), default="USOIL"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Full pipeline rebuild of the whole history (expensive); "
        "without it the pipeline incrementally refreshes through the "
        "last complete UTC day",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Print planned downloads without fetching"
    )

    args = parser.parse_args()

    output_dir = args.output.expanduser().resolve()
    requested_symbols = parse_csv_list(args.symbols)
    symbols = [normalize_symbol(symbol, oil_alias=args.oil_type) for symbol in requested_symbols]
    timeframes = [normalize_timeframe_value(tf) for tf in parse_csv_list(args.timeframes)]
    end = args.end or None
    workers = max(1, args.workers)

    planned = [
        {
            "requested_symbol": requested,
            "canonical_symbol": normalize_symbol(requested, oil_alias=args.oil_type),
            "pipeline_symbol": _pipeline_symbol(
                normalize_symbol(requested, oil_alias=args.oil_type)
            ),
            "timeframes": timeframes,
        }
        for requested in requested_symbols
    ]
    if args.dry_run:
        print(
            json.dumps(
                {
                    "planned": planned,
                    "output_dir": str(output_dir),
                    "start": args.start,
                    "end": end,
                },
                indent=2,
            )
        )
        return

    rows: list[dict[str, Any]] = []
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    download_symbol,
                    requested_symbol=item["requested_symbol"],
                    canonical_symbol=item["canonical_symbol"],
                    timeframes=item["timeframes"],
                    output_dir=output_dir,
                    start=args.start,
                    end=end,
                    force=args.force,
                )
                for item in planned
            ]
            rows.extend(future.result() for future in as_completed(futures))
    else:
        rows = [
            download_symbol(
                requested_symbol=item["requested_symbol"],
                canonical_symbol=item["canonical_symbol"],
                timeframes=item["timeframes"],
                output_dir=output_dir,
                start=args.start,
                end=end,
                force=args.force,
            )
            for item in planned
        ]

    rows.sort(key=lambda row: row.get("symbol", ""))
    summary = {
        "started_at": min((row.get("started_at", "") for row in rows), default=""),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "requested_symbols": symbols,
        "timeframes": timeframes,
        "start": args.start,
        "end": end,
        "output_dir": str(output_dir),
        "workers": workers,
        "force": args.force,
        "ok": sum(1 for row in rows if row.get("status") == "ok"),
        "failed": sum(1 for row in rows if row.get("status") == "failed"),
        "results": rows,
    }
    log_dir = Path.cwd() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    summary_path = log_dir / "grid_market_data_download_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

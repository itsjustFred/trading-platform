"""
Migrate existing CSV data into the configured DATA_DIR (resolved once at import
from the environment; default: <repo>/data) as Parquet.

Sources:
  1. custom_lean_integration/data/ — XAUUSD (Dukascopy), US equities H1/M15/daily
  2. stockkit_ai_bot/data/*.csv    — 76 US equity 5-min bars (yfinance)
  3. custom_lean_integration/universe_sp500.txt → <DATA_DIR>/universes/sp500_changes.txt

Usage:
    python -m data_tools.migrate_csv              # dry-run (default)
    python -m data_tools.migrate_csv --execute    # actually migrate

The sources default to ~/Desktop/<project> as listed above; --lean-data,
--stockkit-data and --lean-universe point the importer elsewhere. A source
given on the command line must exist and hold files the importer recognises. A
default that does not is skipped with a warning, and a run without any source
is refused.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from data_tools.path_safety import build_dataset_path, ensure_dataset_path_within
from shared import ohlcv_store
from shared.atomic_io import write_parquet_atomically, write_text_atomically
from shared.constants import DATA_DIR

logger = logging.getLogger(__name__)

LEAN_DATA = Path.home() / "Desktop" / "custom_lean_integration" / "data"
STOCKKIT_DATA = Path.home() / "Desktop" / "stockkit_ai_bot" / "data"
LEAN_UNIVERSE = Path.home() / "Desktop" / "custom_lean_integration" / "universe_sp500.txt"

#: File names the importer recognises below the LEAN data directory.
XAUUSD_PATTERNS = {"XAUUSD_H1_*.csv": "1h", "XAUUSD_M15_*.csv": "15m"}
EQUITY_H1_PATTERN = "*_H1_730d.csv"
EQUITY_M15_PATTERN = "*_M15_*.csv"
EQUITY_DAILY_PATTERN = "equity/*_daily.csv"


def _has_lean_csv(lean_data: Path) -> bool:
    patterns = (*XAUUSD_PATTERNS, EQUITY_H1_PATTERN, EQUITY_M15_PATTERN, EQUITY_DAILY_PATTERN)
    return any(any(lean_data.glob(pattern)) for pattern in patterns)


def _stockkit_csvs(stockkit_data: Path) -> list[Path]:
    """Files named after a ticker; anything else there (bot_state...) is not OHLCV."""
    return [
        path for path in stockkit_data.glob("*.csv") if re.match(r"^[A-Z]{1,5}$", path.stem)
    ]


def migrate_dukascopy_xauusd(lean_data: Path, dry_run: bool, force: bool = False) -> int:
    """Migrate XAUUSD H1 and M15 CSVs from lean integration."""
    count = 0
    for pattern, tf in XAUUSD_PATTERNS.items():
        for csv_path in lean_data.glob(pattern):
            dest = ohlcv_store.data_path(DATA_DIR, "dukascopy", "XAUUSD", tf)
            count += _convert_ohlcv(
                csv_path, dest, dry_run, force=force, timestamp_col="timestamp",
                source="dukascopy", symbol="XAUUSD", timeframe=tf,
                asset_class="forex", region="GLOBAL",
            )
    return count


def migrate_lean_equities_h1(lean_data: Path, dry_run: bool, force: bool = False) -> int:
    """Migrate US equity H1 CSVs (730d files)."""
    count = 0
    for csv_path in lean_data.glob(EQUITY_H1_PATTERN):
        symbol = csv_path.name.split("_")[0]
        dest = ohlcv_store.data_path(DATA_DIR, "yfinance", symbol, "1h")
        count += _convert_ohlcv(
            csv_path, dest, dry_run, force=force, timestamp_col="timestamp",
            source="yfinance", symbol=symbol, timeframe="1h",
            asset_class="equity", region="US",
        )
    return count


def migrate_lean_equities_m15(lean_data: Path, dry_run: bool, force: bool = False) -> int:
    """Migrate US equity M15 CSVs."""
    count = 0
    for csv_path in lean_data.glob(EQUITY_M15_PATTERN):
        name = csv_path.name
        if name.startswith("XAUUSD"):
            continue  # handled by dukascopy migration
        symbol = name.split("_")[0]
        dest = ohlcv_store.data_path(DATA_DIR, "yfinance", symbol, "15m")
        count += _convert_ohlcv(
            csv_path, dest, dry_run, force=force, timestamp_col="timestamp",
            source="yfinance", symbol=symbol, timeframe="15m",
            asset_class="equity", region="US",
        )
    return count


def migrate_lean_equities_daily(lean_data: Path, dry_run: bool, force: bool = False) -> int:
    """Migrate daily equity CSVs from lean integration/data/equity/."""
    count = 0
    for csv_path in lean_data.glob(EQUITY_DAILY_PATTERN):
        symbol = csv_path.name.replace("_daily.csv", "")
        dest = ohlcv_store.data_path(DATA_DIR, "yfinance", symbol, "1d")
        count += _convert_ohlcv(
            csv_path, dest, dry_run, force=force,
            source="yfinance", symbol=symbol, timeframe="1d",
            asset_class="equity", region="US",
        )
    return count


def migrate_stockkit_5m(stockkit_data: Path, dry_run: bool, force: bool = False) -> int:
    """Migrate stockkit 5-min equity CSVs."""
    count = 0
    for csv_path in _stockkit_csvs(stockkit_data):
        symbol = csv_path.stem
        dest = ohlcv_store.data_path(DATA_DIR, "yfinance", symbol, "5m")
        count += _convert_ohlcv(
            csv_path, dest, dry_run, force=force, datetime_col="Datetime",
            source="yfinance", symbol=symbol, timeframe="5m",
            asset_class="equity", region="US",
        )
    return count


def migrate_universe(universe: Path, dry_run: bool, force: bool = False) -> int:
    """Copy SP500 universe file."""
    dest = build_dataset_path(DATA_DIR, "universes", "sp500_changes.txt")
    if dest.exists() and not force:
        logger.info("[SKIP] %s (already exists)", dest)
        return 0
    if dry_run:
        logger.info("[DRY] %s → %s", universe, dest)
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    import shutil

    if dest.exists() and force:
        backup = dest.with_name(
            f"{dest.stem}.bak.{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}{dest.suffix}"
        )
        shutil.copy2(dest, backup)
        logger.info("Backed up %s → %s", dest, backup)
    shutil.copy2(universe, dest)
    logger.info("Copied %s → %s", universe, dest)
    return 1


def _looks_like_timestamp(val: str) -> bool:
    """Check if a string looks like a timestamp (starts with digit, contains '-')."""
    return len(val) > 8 and val[0].isdigit() and "-" in val


def _source_fingerprint(csv_path: Path) -> str:
    """Short SHA256 + row estimate identifying the migration source (B3)."""
    import hashlib

    digest = hashlib.sha256()
    rows = 0
    try:
        with csv_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        with csv_path.open("r", encoding="utf-8", errors="replace") as handle:
            rows = sum(1 for _ in handle) - 1
    except OSError:
        return "unreadable"
    return f"sha256:{digest.hexdigest()[:16]} rows~{max(rows, 0)}"


def _migration_metadata_path(dest: Path) -> Path:
    return dest.with_name(f"{dest.name}.migration.json")


def _read_migration_metadata(dest: Path) -> dict:
    metadata_path = _migration_metadata_path(dest)
    try:
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_migration_metadata(
    dest: Path,
    *,
    csv_path: Path,
    source_fingerprint: str,
    rows: int,
) -> None:
    write_text_atomically(
        _migration_metadata_path(dest),
        json.dumps(
            {
                "source": str(csv_path),
                "source_fingerprint": source_fingerprint,
                "rows": rows,
                "migrated_at": datetime.now(timezone.utc).isoformat(),
            },
            indent=2,
            sort_keys=True,
        ),
    )


def _convert_ohlcv(
    csv_path: Path,
    dest: Path,
    dry_run: bool,
    timestamp_col: str | None = None,
    datetime_col: str | None = None,
    force: bool = False,
    source: str | None = None,
    symbol: str | None = None,
    timeframe: str | None = None,
    asset_class: str = "",
    region: str = "",
) -> int:
    """Convert a single OHLCV CSV to Parquet."""
    dest = ensure_dataset_path_within(dest.parent, dest.name)
    if dest.exists() and not force:
        metadata = _read_migration_metadata(dest)
        current_fingerprint = _source_fingerprint(csv_path)
        recorded_fingerprint = str(metadata.get("source_fingerprint") or "")
        if not recorded_fingerprint:
            raise RuntimeError(
                f"Migration artifact {dest} has no source fingerprint; refusing "
                "to skip an unverifiable legacy artifact. Re-run with --force "
                "to replace it after reviewing the source."
            )
        if recorded_fingerprint != current_fingerprint:
            raise RuntimeError(
                f"Migration artifact {dest} was created from a different source "
                "fingerprint; refusing to skip stale data. Re-run with --force "
                "to replace it after reviewing the source change."
            )
        logger.info("[SKIP] %s (already exists)", dest)
        return 0

    if dry_run:
        logger.info("[DRY] %s → %s", csv_path.name, dest)
        return 1

    try:
        df = pd.read_csv(csv_path)

        # Normalize column names to lowercase
        df.columns = [c.lower().strip() for c in df.columns]

        # Handle yfinance multi-header format: first col "price" is actually datetime,
        # rows contain "Ticker"/symbol name and "Datetime" label as metadata
        if "price" in df.columns and len(df) > 2:
            first_val = str(df.iloc[0].get("price", ""))
            if first_val in ("Ticker", "Datetime") or first_val.isupper():
                # Skip metadata rows (Ticker row + Datetime row)
                skip = 0
                for r in range(min(3, len(df))):
                    val = str(df.iloc[r].get("price", ""))
                    if not _looks_like_timestamp(val):
                        skip = r + 1
                    else:
                        break
                df = df.iloc[skip:].reset_index(drop=True)
            df = df.rename(columns={"price": "timestamp"})

        # Determine timestamp column
        ts_col = None
        if timestamp_col and timestamp_col.lower() in df.columns:
            ts_col = timestamp_col.lower()
        elif datetime_col and datetime_col.lower() in df.columns:
            ts_col = datetime_col.lower()
        elif "datetime" in df.columns:
            ts_col = "datetime"
        elif "timestamp" in df.columns:
            ts_col = "timestamp"
        elif "date" in df.columns:
            ts_col = "date"

        # Convert OHLCV columns to numeric, drop rows that can't be converted
        for col in ("open", "high", "low", "close", "volume"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["open", "high", "low", "close"])

        if ts_col:
            df[ts_col] = pd.to_datetime(df[ts_col], utc=True, errors="coerce")
            df = df.rename(columns={ts_col: "timestamp"})

        # Ensure standard OHLCV columns exist
        for col in ("open", "high", "low", "close"):
            if col not in df.columns:
                logger.warning("Missing column '%s' in %s", col, csv_path)
                return 0

        # Select and order columns
        keep = ["timestamp"] if "timestamp" in df.columns else []
        keep += ["open", "high", "low", "close"]
        if "volume" in df.columns:
            keep.append("volume")
        df = df[keep]

        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and force:
            # B3: --force overwrites back up the previous artifact with a
            # timestamped backup instead of destroying it.
            backup = dest.with_name(
                f"{dest.stem}.bak.{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}{dest.suffix}"
            )
            import shutil

            shutil.copy2(dest, backup)
            logger.info("Backed up %s → %s", dest, backup)
        source_fingerprint = _source_fingerprint(csv_path)
        write_parquet_atomically(dest, df)
        if source and symbol and timeframe:
            ohlcv_store.register_file(
                DATA_DIR, source, symbol, timeframe, dest,
                asset_class=asset_class, region=region,
                extra_meta={"source_fingerprint": source_fingerprint},
            )
        _write_migration_metadata(
            dest,
            csv_path=csv_path,
            source_fingerprint=source_fingerprint,
            rows=len(df),
        )
        logger.info(
            "Converted %s → %s (%d rows, source %s)",
            csv_path.name,
            dest,
            len(df),
            source_fingerprint,
        )
        return 1

    except Exception as e:
        logger.error("Failed to convert %s: %s", csv_path, e)
        return 0


def _resolve_source(
    parser: argparse.ArgumentParser,
    flag: str,
    configured: Path | None,
    default: Path,
    *,
    has_files: Callable[[Path], object] | None = None,
) -> Path | None:
    """The source to read, or ``None`` when only the machine default is unusable.

    ``has_files`` marks a source directory and tells whether it holds anything
    to import; without it the source is a single file. A path given on the
    command line must be usable: skipping it would report a migration that
    never read what the operator asked for.
    """
    path = default if configured is None else configured
    kind = "file" if has_files is None else "directory"
    if not (path.is_file() if has_files is None else path.is_dir()):
        problem = f"no such {kind}: {path}"
    elif has_files is not None and not has_files(path):
        problem = f"no importable CSV in {path}"
    else:
        return path
    if configured is not None:
        parser.error(f"{flag}: {problem}")
    logger.warning("[SKIP] default source: %s; set it with %s", problem, flag)
    return None


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
    parser = argparse.ArgumentParser(
        description="Migrate CSV data into the configured DATA_DIR as Parquet"
    )
    parser.add_argument(
        "--execute", action="store_true", help="Actually perform the migration (default: dry-run)"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-migrate existing destinations (backs the previous artifact up as *.bak.<ts>)",
    )
    parser.add_argument(
        "--lean-data", type=Path, help=f"LEAN integration data directory (default: {LEAN_DATA})"
    )
    parser.add_argument(
        "--stockkit-data", type=Path, help=f"Stockkit CSV directory (default: {STOCKKIT_DATA})"
    )
    parser.add_argument(
        "--lean-universe", type=Path, help=f"SP500 universe file (default: {LEAN_UNIVERSE})"
    )
    args = parser.parse_args(argv)

    # Every source is resolved before the first write, so a wrong path never
    # leaves half a migration behind.
    lean_data = _resolve_source(
        parser, "--lean-data", args.lean_data, LEAN_DATA, has_files=_has_lean_csv
    )
    stockkit_data = _resolve_source(
        parser, "--stockkit-data", args.stockkit_data, STOCKKIT_DATA, has_files=_stockkit_csvs
    )
    universe = _resolve_source(parser, "--lean-universe", args.lean_universe, LEAN_UNIVERSE)
    if lean_data is None and stockkit_data is None and universe is None:
        parser.error(
            "no source found; set at least one of --lean-data, --stockkit-data, --lean-universe"
        )

    dry_run = not args.execute
    if dry_run:
        logger.info("=== DRY RUN (use --execute to actually migrate) ===\n")

    total = 0
    if lean_data is not None:
        total += migrate_dukascopy_xauusd(lean_data, dry_run, force=args.force)
        total += migrate_lean_equities_h1(lean_data, dry_run, force=args.force)
        total += migrate_lean_equities_m15(lean_data, dry_run, force=args.force)
        total += migrate_lean_equities_daily(lean_data, dry_run, force=args.force)
    if stockkit_data is not None:
        total += migrate_stockkit_5m(stockkit_data, dry_run, force=args.force)
    if universe is not None:
        total += migrate_universe(universe, dry_run, force=args.force)

    action = "Would migrate" if dry_run else "Migrated"
    logger.info("\n%s %d files total.", action, total)


if __name__ == "__main__":
    main()

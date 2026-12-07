"""Regenerate the backtest corpus from the strategies directory.

For every strategy file in the strategies directory this script picks a
symbol/timeframe from the local OHLCV parquet index, runs the matching backtest
engine and writes the result to SQLite plus ``DATA_DIR/backtests/*.trades.json``.

The previous corpus is destroyed in the process, so the script is guarded:

- ``--dry-run`` is the default: prints which strategy would run on which
  symbol/timeframe and touches neither SQLite nor the JSON files.
- A confirmation prompt is required unless ``--yes`` is passed.
- Before the first deletion, every SQLite backtest row set and every
  ``*.trades.json`` file is copied into a backup directory outside
  ``DATA_DIR/backtests``. If the run produces **no** successful regeneration, the
  previous corpus is restored automatically, so a failing batch can never leave
  the repository without historical results. Use
  ``scripts.regenerate_backtests.restore_backups`` to restore a backup manually.
- A strategy whose ``STRATEGY_META.parameters`` declares its own cost model is
  refused during planning — before the snapshot and purge — because the
  gross-parity override (``fees='zero'``/``slippage='none'``) would otherwise
  silently discard that declaration.

Usage:
    python -m scripts.regenerate_backtests                     # dry run (default)
    python -m scripts.regenerate_backtests --yes               # regenerate, with backup
    python -m scripts.regenerate_backtests --yes --strategy X  # limit to one strategy
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import pandas as pd
import pyarrow.parquet as pq
from dotenv import load_dotenv
from pydantic import ValidationError
from sqlalchemy import delete

# isort: split

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of mutating another tree's schema. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.regenerate_backtests
import sys as _sys
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("regenerate_backtests")
# --- end import-origin guard ---
# The guard module performs `import shared` itself, so this line is no longer read at run time -
# it is the anchor `tests/test_script_import_origin.py` scans for when it builds the roster of
# scripts that must carry the guard. Kept deliberately, and silenced rather than removed:
# dropping it would take this script off the roster and out of the gate that keeps it alive.
import shared  # noqa: F401
from runner.cli import get_engine
from runner.engines.base import resolve_strategy_parameters
from runner.fees import (
    FEE_MODEL_PARAM_KEY,
    FEE_RATE_PARAM_KEYS,
    FEES_PARAM_KEY,
    fee_declared,
)
from runner.run_request import EngineRunRequest, build_backtest_config
from runner.slippage import SLIPPAGE_COST_PARAM_KEYS, slippage_declared
from runner.stats import compute_stats_for_result
from shared import backtest_store, ohlcv_store
from shared.backtest_store import BACKTESTS_DIR, backtests_dir_for_data_dir
from shared.db import core as _db_core
from shared.db.core import DB_FILENAME, get_session, init_db
from shared.db.models import (
    BacktestRecord,
    DrawingRecord,
    EquityPoint,
    IndicatorRecord,
    TradeRecord,
)
from shared.models import StrategyType
from shared.strategy_registry import (
    DEFAULT_STRATEGIES_DIR,
    detect_strategy_type,
    iter_strategy_files,
    load_strategy_meta,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

_data_dir_env = os.environ.get("DATA_DIR") or os.environ.get("TRADING_DATA_DIR")
DATA_DIR = (
    Path(_data_dir_env).expanduser().resolve()
    if _data_dir_env
    else (PROJECT_ROOT / "data").resolve()
)
TIMEFRAME_PRIORITY = ["1h", "4h", "1d", "15m", "5m", "30m", "1m"]

_SQLITE_BACKUP_TABLES = (
    "backtests",
    "trades",
    "equity_points",
    "drawings",
    "indicators",
)


def _build_symbol_index(data_dir: Path) -> dict[str, dict[str, list[Path]]]:
    index: dict[str, dict[str, list[Path]]] = {}
    for entry in ohlcv_store.list_datasets(data_dir):
        index.setdefault(entry.symbol.upper(), {}).setdefault(
            entry.timeframe, []
        ).extend(entry.segments)
    return index



ASSET_CLASS_CANDIDATES: list[tuple[tuple[str, ...], list[str]]] = [
    (("forex", "metal"), ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY"]),
    (("equit", "stock"), ["SPY", "AAPL", "QQQ"]),
    (("etf",), ["SPY", "QQQ", "GLD"]),
    (("index", "future"), ["US500", "SPY", "VIX"]),
    (("multi",), ["SPY", "QQQ", "EURUSD", "XAUUSD"]),
]
DEFAULT_CANDIDATE_SYMBOLS = ["EURUSD", "XAUUSD", "SPY", "AAPL"]


def _asset_class_tokens(meta: dict[str, Any]) -> list[str]:
    """Normalize the strategy's ``asset_class`` tags into lowercase tokens."""
    tags = meta.get("tags", {}) if isinstance(meta, dict) else {}
    raw_assets = tags.get("asset_class", []) if isinstance(tags, dict) else []
    if isinstance(raw_assets, str):
        return [raw_assets.lower()]
    if isinstance(raw_assets, list):
        return [str(item).lower() for item in raw_assets]
    return []


def _candidate_symbols(meta: dict[str, Any]) -> list[str]:
    assets = _asset_class_tokens(meta)
    ordered: list[str] = []
    for tokens, symbols in ASSET_CLASS_CANDIDATES:
        if any(token in asset for asset in assets for token in tokens):
            ordered.extend(symbols)
    if not ordered:
        ordered.extend(DEFAULT_CANDIDATE_SYMBOLS)

    seen: set[str] = set()
    return [symbol for symbol in ordered if not (symbol in seen or seen.add(symbol))]


def _select_symbol_timeframe(
    meta: dict[str, Any], symbol_index: dict[str, dict[str, list[Path]]]
) -> tuple[str, str, Path] | None:
    for symbol in _candidate_symbols(meta):
        timeframe_map = symbol_index.get(symbol)
        if not timeframe_map:
            continue
        for timeframe in TIMEFRAME_PRIORITY:
            if timeframe_map.get(timeframe):
                return symbol, timeframe, timeframe_map[timeframe][0]
        first_timeframe = min(timeframe_map)
        return symbol, first_timeframe, timeframe_map[first_timeframe][0]

    if not symbol_index:
        return None

    fallback_symbol = min(symbol_index)
    timeframe_map = symbol_index[fallback_symbol]
    if not timeframe_map:
        return None
    first_timeframe = min(timeframe_map)
    return fallback_symbol, first_timeframe, timeframe_map[first_timeframe][0]


def _select_timestamp_column(columns: list[str]) -> str | None:
    lowered = {column.lower(): column for column in columns}
    for candidate in ("timestamp", "datetime", "date", "time"):
        if candidate in lowered:
            return lowered[candidate]
    return None


def _read_parquet_date_range(parquet_path: Path) -> tuple[str, str]:
    parquet_file = pq.ParquetFile(parquet_path)
    metadata = parquet_file.metadata
    if metadata is None or metadata.num_rows == 0 or metadata.num_row_groups == 0:
        raise RuntimeError(f"File {parquet_path} has no rows")

    columns = list(parquet_file.schema_arrow.names)
    timestamp_column = _select_timestamp_column(columns)
    if timestamp_column is None:
        raise RuntimeError(f"No timestamp-like column in {parquet_path}")

    column_index = columns.index(timestamp_column)
    first_stats = metadata.row_group(0).column(column_index).statistics
    last_stats = metadata.row_group(metadata.num_row_groups - 1).column(column_index).statistics

    start_value = (
        first_stats.min
        if (first_stats is not None and getattr(first_stats, "has_min_max", False))
        else None
    )
    end_value = (
        last_stats.max
        if (last_stats is not None and getattr(last_stats, "has_min_max", False))
        else None
    )

    if start_value is None:
        first_group = parquet_file.read_row_group(0, columns=[timestamp_column])
        if first_group.num_rows == 0:
            raise RuntimeError(f"Could not determine start timestamp for {parquet_path}")
        start_value = first_group.column(0)[0].as_py()
    if end_value is None:
        last_group = parquet_file.read_row_group(
            metadata.num_row_groups - 1,
            columns=[timestamp_column],
        )
        if last_group.num_rows == 0:
            raise RuntimeError(f"Could not determine end timestamp for {parquet_path}")
        end_value = last_group.column(0)[last_group.num_rows - 1].as_py()

    start_ts = pd.to_datetime(start_value, utc=True, errors="coerce")
    end_ts = pd.to_datetime(end_value, utc=True, errors="coerce")
    if pd.isna(start_ts) or pd.isna(end_ts):
        raise RuntimeError(f"Could not parse timestamp range for {parquet_path}")
    return start_ts.date().isoformat(), end_ts.date().isoformat()


@dataclass
class RegenerationPlan:
    """What a regeneration run would do, without touching anything."""

    entries: list[dict[str, str]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    cost_conflicts: list[str] = field(default_factory=list)
    sqlite_backtests: int = 0
    json_backtests: int = 0
    no_data: bool = False

    @property
    def runnable(self) -> int:
        return len(self.entries)


@dataclass
class RegenerationOutcome:
    successes: int = 0
    skipped: int = 0
    failures: int = 0
    failure_messages: list[str] = field(default_factory=list)
    backup_dir: Path | None = None
    restored: bool = False


TRADES_JSON_GLOB = "*.trades.json"


def _sqlite_db_path(*, require_exists: bool) -> Path:
    """Resolve the SQLite file backing the active engine, refusing unsafe URLs."""
    from shared.db.core import get_engine, sqlite_url_file

    engine = get_engine()
    url = str(engine.url)
    dialect_name = getattr(getattr(engine, "dialect", None), "name", "")
    if dialect_name != "sqlite":
        raise SystemExit(f"Refusing unsafe database engine: URL {url!r} is not SQLite")
    raw_file = sqlite_url_file(url)
    if not raw_file or raw_file == ":memory:":
        raise SystemExit(
            f"Refusing unsafe database engine: SQLite URL {url!r} names no database file"
        )
    path = Path(raw_file)
    if not path.is_absolute():
        raise SystemExit(
            "Refusing unsafe database engine: SQLite URL "
            f"{url!r} resolves to a path that is not absolute: {path}"
        )
    if require_exists and not path.exists():
        raise SystemExit(
            "Refusing unsafe database engine: SQLite database file "
            f"{path} does not exist (URL {url!r})"
        )
    return path


def _existing_db_path() -> Path:
    """Resolve the existing SQLite database file backing the active engine.

    Unsafe engine URLs — non-SQLite, in-memory, relative, or a missing file —
    refuse instead of falling back to ``DB_PATH``: backing up or purging the
    wrong database is worse than stopping.
    """
    return _sqlite_db_path(require_exists=True)


def _db_path_for_data_dir(data_dir: Path, *, require_exists: bool) -> Path:
    """Resolve the SQLite file a corpus rooted at ``data_dir`` backs up to.

    For the live ``_db_core.DATA_DIR`` this is the engine's own URL —
    backup, purge and restore must all hit that one file. For any other
    requested data dir the corpus is treated as standalone: its database is
    ``<data_dir>/backtests.db`` (the ``DATABASE_URL``/engine override belongs
    to the live corpus only), so a restore aimed at another root never splits
    JSON artifacts under ``other/backtests`` from a database written to the
    live engine.
    """

    resolved = Path(data_dir).expanduser().resolve()
    live = Path(_db_core.DATA_DIR).expanduser().resolve()
    if resolved == live:
        return _sqlite_db_path(require_exists=require_exists)
    path = resolved / _db_core.DB_FILENAME
    if require_exists and not path.exists():
        raise SystemExit(
            "Refusing unsafe database path: SQLite database file "
            f"{path} does not exist"
        )
    return path


def _ensure_sqlite_schema(db_path: Path) -> None:
    """Create the current schema in ``db_path``, then run the app migrations.

    ``create_all`` alone leaves an older database without the columns the
    migration steps own (stat columns, ``tags``, ``equity_curve``, ...), so
    the row copy would fail on INSERT. ``_migrate_schema`` — the same path
    ``init_db`` uses — brings an unmigrated target up first, so a manual
    restore into an older DB gets both halves.
    """
    from sqlalchemy import create_engine
    from sqlmodel import SQLModel


    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    try:
        SQLModel.metadata.create_all(engine)
        _db_core._migrate_schema(engine)
    finally:
        engine.dispose()


def _dump_sqlite_backup(db_path: Path, backup_dir: Path) -> Path | None:
    if not db_path.exists():
        return None
    # The snapshot name is canonical so restore can find it regardless of the
    # live engine's filename (DATABASE_URL may point at e.g. engine.db while a
    # standalone data dir restores into backtests.db).
    destination = backup_dir / DB_FILENAME
    # Snapshot the live database with SQLite's online backup API instead of
    # copying the file: the engine runs in WAL mode, so a raw copy can miss
    # commits that still live in ``<db>-wal`` and can tear mid-checkpoint.
    source = sqlite3.connect(db_path)
    target = sqlite3.connect(destination)
    try:
        source.backup(target)
        # Leave the snapshot in rollback-journal mode so it is a single
        # self-contained file (the backup inherits the live database's WAL mode).
        target.execute("PRAGMA journal_mode=DELETE")
        target.commit()
    finally:
        target.close()
        source.close()
    return destination


def _restore_sqlite_backup(db_path: Path, backup_file: Path) -> None:
    """Restore backtest tables from a backup database file.

    Only backtest-related tables are overwritten, so unrelated tables written
    during the failed run (live executions, background tasks, ...) survive.
    """
    if not backup_file.exists():
        return
    # ``init_db`` only prepares the live engine's database; a restore aimed at
    # another data dir writes a different file, so ensure the target schema
    # directly instead of relying on the cached engine.
    _ensure_sqlite_schema(db_path)
    target = sqlite3.connect(db_path)
    source = sqlite3.connect(backup_file)
    try:
        for table in _SQLITE_BACKUP_TABLES:
            target.execute(f'DELETE FROM "{table}"')
            source_rows = _read_table_rows(source, (table,))
            table_rows = source_rows.get(table, [])
            if not table_rows:
                continue
            columns = list(table_rows[0])
            placeholders = ", ".join("?" for _ in columns)
            quoted = ", ".join(f'"{column}"' for column in columns)
            statement = f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders})'
            target.executemany(
                statement,
                [tuple(row[column] for column in columns) for row in table_rows],
            )
        target.commit()
    finally:
        source.close()
        target.close()


def _read_table_rows(source: sqlite3.Connection, tables: Iterable[str]) -> dict[str, list[dict]]:
    rows: dict[str, list[dict]] = {}
    for table in tables:
        try:
            cursor = source.execute(f'SELECT * FROM "{table}"')
            columns = [description[0] for description in cursor.description]
            rows[table] = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        except sqlite3.OperationalError:
            rows[table] = []
    return rows


def _backup_json_files(backtests_dir: Path, backup_dir: Path) -> int:
    if not backtests_dir.exists():
        return 0
    copied = 0
    for path in backtests_dir.glob(TRADES_JSON_GLOB):
        destination = backup_dir / "backtests" / path.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
        copied += 1
    return copied


def _corpus_json_dir(data_dir: Path) -> Path:
    """The artifact directory a ``data_dir`` maps to, in the store's layout.

    Not an ad-hoc ``data_dir / "backtests"`` join: the store owns that suffix
    now, and this script's snapshot and purge both go through
    ``BACKTESTS_DIR``. Deriving the restore target any other way would let the
    restore write into a corpus that was never purged — and the restore
    *unlinks* what the snapshot does not name, so a drifted root would delete
    live artifacts.
    """
    return backtests_dir_for_data_dir(data_dir)


def _restore_json_backups(
    backtests_dir: Path,
    backup_dir: Path,
    *,
    drop_unsnapshotted: bool = False,
) -> int:
    """Copy the snapshotted artifacts back; optionally drop the rest.

    By default nothing is unlinked: ``restore_backups`` is the documented
    *manual* entry point, and an operator restoring an older snapshot days
    later must not lose the backtests created since — the SQLite half of the
    restore already drops those rows, so the artifact is the last copy, and a
    blanket unlink here is permanent data loss.

    ``drop_unsnapshotted`` removes every ``*.trades.json`` the snapshot does
    not name. Only ``_restore_empty_run`` passes it, and only because the
    purge ran before the snapshot: at that point anything left in the corpus
    was written by the run that just failed, and letting it survive would put
    a backtest the run never produced into the restored corpus. A failed
    strategy also unlinks its own artifact (see :func:`_run_strategy`), so the
    sweep is a backstop, not the primary mechanism.
    """
    source_dir = backup_dir / "backtests"
    if not source_dir.exists():
        if not drop_unsnapshotted:
            return 0
        snapshoted_names: set[str] = set()
    else:
        snapshoted_names = {entry.name for entry in source_dir.glob(TRADES_JSON_GLOB)}
    backtests_dir.mkdir(parents=True, exist_ok=True)
    if drop_unsnapshotted:
        for stale in sorted(backtests_dir.glob(TRADES_JSON_GLOB)):
            if stale.name not in snapshoted_names:
                # Named, not silent: if a drifted root ever pointed this at a
                # live corpus, the log says which files went.
                print(f"Removing artifact the snapshot does not hold: {stale}")
                stale.unlink()
    restored = 0
    for path in sorted(source_dir.glob(TRADES_JSON_GLOB)):
        shutil.copy2(path, backtests_dir / path.name)
        restored += 1
    return restored


def _is_backtest_snapshot(db_path: Path) -> bool:
    """Whether ``db_path`` looks like a regeneration snapshot.

    A snapshot is a full copy of the live database, so it must carry the
    ``backtests`` table. Anything else — an unrelated SQLite file dropped
    into the backup dir — must refuse: ``_restore_sqlite_backup`` deletes
    every backtest table in the target before reading the source, so a bogus
    source would empty the corpus while reporting a successful restore.
    """
    try:
        with sqlite3.connect(db_path) as connection:
            row = connection.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'backtests'"
            ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _find_backup_db(resolved_backup_dir: Path) -> Path | None:
    """Locate the SQLite snapshot inside ``resolved_backup_dir``.

    Current snapshots are named ``DB_FILENAME``; pre-#570 snapshots were
    named ``db_path.name`` — the ``DATABASE_URL`` file, which need not end
    in ``.db`` — so every regular file carrying the backtest schema is a
    candidate, not just ``*.db``. Multiple valid candidates prefer the
    canonical name; a directory whose files are all bogus refuses rather
    than restoring the JSON half against an empty database.
    """
    candidates = sorted(
        path for path in resolved_backup_dir.glob("*") if path.is_file()
    )
    if not candidates:
        return None
    valid = [path for path in candidates if _is_backtest_snapshot(path)]
    canonical = resolved_backup_dir / DB_FILENAME
    if canonical in valid:
        return canonical
    if len(valid) > 1:
        raise SystemExit(
            f"Refusing ambiguous backup: {resolved_backup_dir} holds "
            f"{len(valid)} backtest snapshots and none named {DB_FILENAME}"
        )
    if len(valid) == 1:
        return valid[0]
    raise SystemExit(
        f"Refusing backup: {resolved_backup_dir} holds {len(candidates)} "
        "file(s) but none is a backtest snapshot"
    )


def restore_backups(
    backup_dir: Path,
    *,
    data_dir: Path | None = None,
    drop_unsnapshotted: bool = False,
) -> tuple[int, int]:
    """Restore a regeneration backup into ``data_dir``. Returns (sqlite, json) counts.

    Artifacts the snapshot does not name survive unless ``drop_unsnapshotted``
    is set, which only :func:`_restore_empty_run` does (see
    :func:`_restore_json_backups`).
    """
    resolved_backup_dir = _validate_backup_dir(backup_dir)
    resolved_data_dir = data_dir if data_dir is not None else DATA_DIR
    db_path = _db_path_for_data_dir(resolved_data_dir, require_exists=False)
    backup_db = _find_backup_db(resolved_backup_dir)
    sqlite_restored = 0
    # The SQLite half restores first: it is one transaction, so a schema
    # mismatch rolls back leaving the corpus untouched — restoring the JSON
    # half first would split it from a database that then fails to restore.
    if backup_db is not None:
        # Name the chosen snapshot: with several valid-looking files in the
        # backup dir, "restored" counts alone cannot show which one won.
        print(f"Restoring SQLite snapshot: {backup_db}")
        _restore_sqlite_backup(db_path, backup_db)
        sqlite_restored = 1
    corpus_dir = _corpus_json_dir(resolved_data_dir)
    json_restored = _restore_json_backups(
        corpus_dir, resolved_backup_dir, drop_unsnapshotted=drop_unsnapshotted
    )
    return sqlite_restored, json_restored


def _purge_sqlite_backtests() -> None:
    with get_session() as session:
        session.exec(delete(TradeRecord))
        session.exec(delete(EquityPoint))
        session.exec(delete(DrawingRecord))
        session.exec(delete(IndicatorRecord))
        session.exec(delete(BacktestRecord))
        session.commit()


def _purge_json_backtests(backtests_dir: Path) -> int:
    if not backtests_dir.exists():
        return 0
    deleted = 0
    for path in backtests_dir.glob(TRADES_JSON_GLOB):
        path.unlink()
        deleted += 1
    return deleted


def _strategy_paths(strategies: list[str] | None) -> list[Path]:
    if strategies:
        return [Path(entry) for entry in strategies]
    return iter_strategy_files(DEFAULT_STRATEGIES_DIR)


def plan_regeneration(
    *,
    strategies: list[str] | None = None,
) -> RegenerationPlan:
    """Dry-run helper: describe the planned runs and the corpus at risk.

    Must be called *before* ``_purge_sqlite_backtests()``/``_purge_json_backtests()``
    for the reported ``sqlite_backtests``/``json_backtests`` counts to describe the
    live corpus — counting them afterwards always yields 0.
    """
    resolved_data_dir = DATA_DIR
    # Derived from the same binding as the store's ``BACKTESTS_DIR``: a test
    # that patches only one of the two must not split the corpus root from
    # the artifacts it counts and purges.
    backtests_dir = BACKTESTS_DIR
    plan = RegenerationPlan(
        sqlite_backtests=_count_sqlite_backtests(),
        json_backtests=len(list(backtests_dir.glob(TRADES_JSON_GLOB)))
        if backtests_dir.exists()
        else 0,
    )

    symbol_index = _build_symbol_index(resolved_data_dir)
    if not symbol_index:
        plan.no_data = True
        plan.skipped.append(f"No OHLCV data found under {resolved_data_dir / 'ohlcv'}")
        return plan

    for strategy_path in _strategy_paths(strategies):
        strategy_type = detect_strategy_type(strategy_path, DEFAULT_STRATEGIES_DIR)
        if strategy_type == StrategyType.SIGNAL_PROCESSOR:
            plan.skipped.append(f"{strategy_path.name}: skipped signal_processor strategy")
            continue

        meta = load_strategy_meta(strategy_path, DEFAULT_STRATEGIES_DIR)
        selection = _select_symbol_timeframe(meta, symbol_index)
        if selection is None:
            plan.skipped.append(f"{strategy_path.name}: no available symbol/timeframe in DATA_DIR")
            continue

        symbol, timeframe, parquet_path = selection
        try:
            start_date, end_date = _read_parquet_date_range(parquet_path)
        except (OSError, ValueError, RuntimeError) as exc:
            plan.skipped.append(f"{strategy_path.name}: could not determine date range ({exc})")
            continue

        engine_name = "pynecore" if strategy_path.stem.startswith("pynecore_") else "native"
        plan.entries.append(
            {
                "strategy": strategy_path.stem,
                "path": str(strategy_path),
                "engine": engine_name,
                "symbol": symbol,
                "timeframe": timeframe,
                "start": start_date,
                "end": end_date,
            }
        )

    for entry in plan.entries:
        cost_keys = _strategy_declared_cost_keys(Path(entry["path"]))
        if cost_keys is None:
            plan.cost_conflicts.append(
                f"{entry['strategy']}: could not resolve STRATEGY_META.parameters "
                "for the cost-model check"
            )
        elif cost_keys:
            plan.cost_conflicts.append(
                f"{entry['strategy']}: STRATEGY_META.parameters declares its own "
                f"cost model ({', '.join(cost_keys)})"
            )
    return plan


def _count_sqlite_backtests() -> int:
    from shared.backtest_store import list_backtest_ids

    return len(list_backtest_ids())


def _engine_declares_sizing(engine_name: str, parameters: dict[str, Any]) -> bool:
    """Whether the engine would size without ``config.risk_per_trade_pct``.

    Mirrors the native engine's rule via ``_configured_risk_amount``: only a
    positive ``fixed_risk_amount`` counts — ``0.0``/absent is the documented
    "off" idiom. ``risk_per_trade_pct`` inside ``parameters`` is intentionally
    ignored by the engine (strategy parameters must not rewrite engine risk
    policy), and the frozen engines size solely from
    ``config.risk_per_trade_pct``, so neither declares sizing here.
    """
    if engine_name != "native":
        return False
    # Share the engine's own fixed-risk resolution (#170) so accepted
    # spellings and validation can never drift apart; an unusable declared
    # value is a config error the engine names itself at run time, so it
    # counts as "no usable sizing" here and the 1% fallback still applies.
    from runner.engine_pkg.trading_engine import _configured_risk_amount  # noqa: PLC2701

    try:
        return _configured_risk_amount(parameters) > 0
    except ValueError:
        return False


def _declared_fee_keys(parameters: dict[str, Any]) -> list[str]:
    """The fee-declaration keys present in ``parameters``.

    Names come from the resolver-exported constants so the message can
    never disagree with ``resolve_fee_model`` about which keys exist.
    """
    matched: list[str] = []
    if parameters.get(FEE_MODEL_PARAM_KEY) is not None:
        matched.append(FEE_MODEL_PARAM_KEY)
    matched.extend(key for key in FEE_RATE_PARAM_KEYS if key in parameters)
    fees = parameters.get(FEES_PARAM_KEY)
    if fees is not None and str(fees).strip().lower() != "zero":
        matched.append(FEES_PARAM_KEY)
    return matched


def _declared_slippage_keys(parameters: dict[str, Any]) -> list[str]:
    """The ``SLIPPAGE_COST_PARAM_KEYS`` entries carrying a value."""
    return [
        key
        for key in SLIPPAGE_COST_PARAM_KEYS
        if parameters.get(key) is not None and parameters.get(key) != {}
    ]


def _declared_cost_keys(parameters: dict[str, Any]) -> list[str]:
    """Cost-model keys in ``parameters`` that the gross override would hide.

    Detects the same cost-model keys that ``runner.fees.resolve_fee_model``
    and ``runner.slippage.slippage_declared`` treat as declarations;
    validation is left to the run-time resolvers. Gross-equivalent
    spellings (``fees='zero'``, ``slippage='none'``) agree with the
    override and are not conflicts; anything costed is. When a resolver
    predicate (``fee_declared``/``slippage_declared``) recognises a
    declaration that none of the resolver-exported keys name — a cost key
    added to a resolver later — the conflict is still reported under a
    placeholder rather than silently overridden.
    """
    keys: list[str] = []
    if fee_declared(parameters):
        keys.extend(_declared_fee_keys(parameters) or ["fee (declared)"])
    if slippage_declared(parameters):
        keys.extend(_declared_slippage_keys(parameters) or ["slippage (declared)"])
    return keys


def _strategy_declared_cost_keys(strategy_path: Path) -> list[str] | None:
    """Declared cost keys for planning, before anything is destroyed.

    ``None`` when the parameters cannot be resolved: such a strategy
    cannot be proven cost-clean either, so the plan reports it as a
    conflict rather than discovering the failure after the purge.
    """
    try:
        parameters = resolve_strategy_parameters(strategy_path, {})
    except (OSError, RuntimeError, ValueError, KeyError, ImportError):
        return None
    return _declared_cost_keys(parameters)


def _run_strategy(
    entry: dict[str, str],
    strategy_path: Path,
    *,
    data_dir: Path,
    backtests_dir: Path,
) -> None:
    """Run one planned strategy entry. Raises BacktestRunError on failure."""
    engine_name = entry["engine"]
    strategy_name = entry["strategy"]
    engine = get_engine(engine_name)
    parameters = resolve_strategy_parameters(strategy_path, {})
    declared_cost_keys = _declared_cost_keys(parameters)
    if declared_cost_keys:
        raise BacktestRunError(
            f"{strategy_name}: STRATEGY_META.parameters declares its own cost "
            f"model ({', '.join(declared_cost_keys)}); regeneration forces the "
            "gross-parity declarations fees='zero'/slippage='none' and refuses "
            "to override them silently"
        )
    # #84: explicit no-cost declaration — regeneration preserves the
    # canonical gross-parity artifacts until a realistic fee model lands.
    # ``slippage: "none"`` is the matching explicit opt-out (#130): the
    # auto per-class model refuses datasets whose manifest carries no
    # asset_class, and a gross-parity corpus must not silently pick up
    # per-class costs either.
    parameters = {**parameters, "fees": "zero", "slippage": "none"}
    declares_sizing = _engine_declares_sizing(engine_name, parameters)

    try:
        # Shared request->config builder (#556): ``signal_exit_fill`` stays
        # unset so the builder declares the engine's fill — next_open on
        # native, the legacy close fill the frozen engines (pynecore here)
        # simulate and refuse to deviate from, so meta stays truthful.
        config = build_backtest_config(
            EngineRunRequest(
                engine_name=engine_name,
                strategy_name=strategy_name,
                symbols=(entry["symbol"],),
                timeframe=entry["timeframe"],
                start_date=entry["start"],
                end_date=entry["end"],
                initial_capital=100_000.0,
                modeling_resolution="open_close",
                # The engine refuses a run with no sizing declaration
                # (C1): fall back to 1% only when the engine would otherwise
                # refuse — a declared sizing rule, or the C1/config error the
                # engine names itself, must stand rather than be re-sized.
                risk_per_trade_pct=None if declares_sizing else 0.01,
                data_dir=str(data_dir),
                parameters=parameters,
            ),
            engine=engine,
        )
    except ValidationError as exc:
        raise BacktestRunError(f"{strategy_name}: invalid config ({exc})") from exc

    validation_errors = engine.validate_config(config)
    if validation_errors:
        raise BacktestRunError(
            f"{strategy_name}: validation failed ({'; '.join(validation_errors)})"
        )

    try:
        result = engine.run(config, str(strategy_path))
        result.stats = {**(result.stats or {}), **compute_stats_for_result(result)}
        output_name = f"{result.meta.id}.trades.json"
        try:
            backtest_store.save(result, path=backtests_dir / output_name)
        except backtest_store.BacktestSqlitePersistError as exc:
            # The artifact lands before the row is written, so a failed
            # SQLite half has already left a JSON file behind. The run counts
            # as failed (the failure is reported below), so the artifact must
            # go with it: a failed strategy's JSON would otherwise be imported
            # by the next startup ``migrate_json_to_sqlite`` as a backtest the
            # run never produced, and a corpus restore would keep it as an
            # extra entry the corpus never had.
            (backtests_dir / output_name).unlink(missing_ok=True)
            raise BacktestRunError(f"{strategy_name}: run failed ({exc})") from exc
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        ImportError,
        ArithmeticError,
    ) as exc:
        raise BacktestRunError(f"{strategy_name}: run failed ({exc})") from exc

    print(
        f"✅ {strategy_name} ({engine_name}) symbol={entry['symbol']} "
        f"timeframe={entry['timeframe']} rows={len(result.trades)} id={result.meta.id}"
    )


class BacktestRunError(Exception):
    """A single strategy regeneration failed."""


def _confirm_regeneration(_input: Callable[[str], str]) -> None:
    """Abort unless the operator explicitly confirms the destructive purge."""
    answer = _input(
        "Regenerating deletes ALL existing SQLite backtests and *.trades.json files. "
        "Continue? [y/N] "
    )
    if answer.strip().lower() not in {"y", "yes"}:
        raise SystemExit("Aborted — the existing backtest corpus is unchanged.")


def _validate_backup_dir(backup_dir: Path) -> Path:
    """Validate a backup directory before it is used for writes.

    ``--backup-dir`` arrives from the command line (or from an LLM-driven caller),
    so it is checked before it is resolved and before anything touches the file
    system: it must be an absolute path, must not be the repository root, not
    ``DATA_DIR`` itself, and not inside the live ``DATA_DIR/backtests`` corpus it
    is supposed to back up.
    """
    expanded = backup_dir.expanduser()
    if not expanded.is_absolute():
        raise ValueError(f"Backup directory must be an absolute path: {backup_dir}")
    resolved = expanded.resolve()
    if resolved in (PROJECT_ROOT, DATA_DIR):
        raise ValueError(f"Refusing to use {resolved} as backup directory")
    if resolved == BACKTESTS_DIR or BACKTESTS_DIR in resolved.parents:
        raise ValueError(
            f"Backup directory {resolved} must live outside {BACKTESTS_DIR} — a snapshot "
            "inside the corpus would be deleted by the purge it precedes."
        )
    return resolved


def _snapshot_corpus(resolved_backup_dir: Path) -> None:
    """Copy the SQLite backtest tables and JSON artifacts into ``resolved_backup_dir``."""
    resolved_backup_dir.mkdir(parents=True, exist_ok=True)
    db_path = _db_path_for_data_dir(DATA_DIR, require_exists=True)
    _dump_sqlite_backup(db_path, resolved_backup_dir)
    json_backed_up = _backup_json_files(BACKTESTS_DIR, resolved_backup_dir)
    print(f"Backup snapshot: {resolved_backup_dir} ({json_backed_up} JSON file(s))")


def _execute_runs(plan: RegenerationPlan) -> tuple[int, int, list[str]]:
    """Run the planned strategies, returning (successes, skipped, failures)."""
    failures: list[str] = []
    successes = 0
    skipped = len(plan.skipped)
    for message in plan.skipped:
        print(f"  - {message}")

    if plan.no_data:
        return successes, skipped, failures

    for entry in plan.entries:
        strategy_path = Path(entry["path"])
        try:
            _run_strategy(entry, strategy_path, data_dir=DATA_DIR, backtests_dir=BACKTESTS_DIR)
            successes += 1
        except BacktestRunError as exc:
            failures.append(str(exc))
        except (OSError, RuntimeError, ValueError, KeyError, ImportError) as exc:
            failures.append(f"{entry['strategy']}: run failed ({exc})")
    return successes, skipped, failures


def _restore_empty_run(
    resolved_backup_dir: Path, outcome: RegenerationOutcome
) -> RegenerationOutcome:
    """Put the previous corpus back when not a single strategy regenerated."""
    try:
        restored_sqlite, restored_json = restore_backups(
            resolved_backup_dir, data_dir=DATA_DIR, drop_unsnapshotted=True
        )
    except Exception as exc:
        # The purge already ran: never let a failed restore fail silently —
        # name the kept backup so the corpus can be recovered by hand.
        print(
            "⛔ Corpus restore FAILED "
            f"({exc}). The purge already ran — restore manually from the kept "
            f"backup: {resolved_backup_dir}"
        )
        raise
    outcome.restored = True
    print(
        "⚠️  No strategy regenerated successfully — previous corpus restored from backup "
        f"(sqlite={restored_sqlite}, json={restored_json})."
    )
    print(f"Backup kept for inspection: {resolved_backup_dir}")
    return outcome


def regenerate(
    *,
    dry_run: bool,
    assume_yes: bool,
    strategies: list[str] | None = None,
    backup_dir: Path | None = None,
    _input: Callable[[str], str] = input,
) -> RegenerationOutcome | RegenerationPlan:
    """Plan or execute the corpus regeneration.

    ``dry_run=True`` returns a :class:`RegenerationPlan` without touching anything.
    ``dry_run=False`` requires ``assume_yes=True`` or a positive interactive answer;
    otherwise it raises ``SystemExit`` without destroying anything.
    """
    if dry_run:
        return plan_regeneration(strategies=strategies)

    if not assume_yes:
        _confirm_regeneration(_input)

    outcome = RegenerationOutcome()
    resolved_backup_dir = _validate_backup_dir(
        backup_dir if backup_dir is not None else _default_backup_dir()
    )
    # Refuse an unsafe engine URL before ``init_db``/backup/purge: a non-SQLite
    # or file-less URL must never reach the destructive path. The corpus root
    # must also resolve to that same file — a DATA_DIR that disagrees with the
    # live engine would split the backup/purge target from the JSON corpus.
    engine_db = _sqlite_db_path(require_exists=False)
    corpus_db = _db_path_for_data_dir(DATA_DIR, require_exists=False)
    if corpus_db != engine_db:
        raise SystemExit(
            "Refusing unsafe regeneration target: DATA_DIR "
            f"{DATA_DIR} resolves to {corpus_db} but the engine database is "
            f"{engine_db}; backup, purge and restore must target one file"
        )
    # The purge deletes from every backtest table, so the schema must exist
    # even on a fresh DATA_DIR — ``init_db`` is otherwise only reached later
    # through ``plan_regeneration``/``list_backtest_ids``.
    init_db()
    plan = plan_regeneration(strategies=strategies)
    if plan.cost_conflicts:
        # The conflict is knowable before anything is destroyed: refuse the
        # whole run so a cost-declaring strategy never loses its existing
        # results to a regeneration that exits non-zero after the purge.
        raise SystemExit(
            "Refusing to regenerate — strategy cost-model declarations would "
            "be silently overridden by the gross-parity declarations "
            "fees='zero'/slippage='none':\n"
            + "\n".join(f"  - {message}" for message in plan.cost_conflicts)
            + "\nThe existing corpus is unchanged (nothing was snapshotted "
            "or purged)."
        )
    _snapshot_corpus(resolved_backup_dir)
    outcome.backup_dir = resolved_backup_dir

    _purge_sqlite_backtests()
    BACKTESTS_DIR.mkdir(parents=True, exist_ok=True)
    purged_json = _purge_json_backtests(BACKTESTS_DIR)
    print(f"Purged existing corpus: sqlite backtests + {purged_json} JSON file(s)")

    successes, skipped, failures = _execute_runs(plan)

    outcome.successes = successes
    outcome.skipped = skipped
    outcome.failures = len(failures)
    outcome.failure_messages = failures

    print(
        "Regeneration summary:",
        f"successes={successes}",
        f"skipped={skipped}",
        f"failures={len(failures)}",
    )
    for message in failures:
        print(f"  - {message}")

    if successes == 0:
        return _restore_empty_run(resolved_backup_dir, outcome)

    return outcome


def _default_backup_dir() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return DATA_DIR / f"backtests-regeneration-backup-{stamp}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Regenerate backtests (dry run unless --yes is passed)."
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="Print the plan without deleting or running anything (default).",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Run for real (still writes a restorable backup snapshot first).",
    )
    parser.add_argument(
        "--strategy",
        action="append",
        default=[],
        dest="strategies",
        help="Limit regeneration to these strategy paths (repeatable).",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help=(
            "Directory for the backup snapshot "
            "(default: DATA_DIR/backtests-regeneration-backup-<timestamp>)."
        ),
    )
    args = parser.parse_args(argv)

    print(f"Regenerating backtests with DATA_DIR={DATA_DIR}")

    if not args.yes:
        plan = plan_regeneration(strategies=args.strategies or None)
        print(f"Dry run (default): {plan.runnable} strategy run(s) would be executed:")
        for entry in plan.entries:
            print(
                f"  - {entry['strategy']} engine={entry['engine']} symbol={entry['symbol']} "
                f"timeframe={entry['timeframe']} {entry['start']}..{entry['end']}"
            )
        for message in plan.skipped:
            print(f"  ! skipped: {message}")
        for message in plan.cost_conflicts:
            print(f"  ! refused: {message}")
        print(
            f"At risk: sqlite_backtests={plan.sqlite_backtests} "
            f"json_backtests={plan.json_backtests}. Pass --yes to regenerate."
        )
        return 0

    outcome = regenerate(
        dry_run=False,
        assume_yes=True,
        strategies=args.strategies or None,
        backup_dir=args.backup_dir,
    )
    return 1 if isinstance(outcome, RegenerationOutcome) and outcome.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

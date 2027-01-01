from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

# isort: split

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of mutating another tree's schema. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.recalculate_backtest_stats
import sys as _sys
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("recalculate_backtest_stats")
# --- end import-origin guard ---
# The guard module performs `import shared` itself, so this line is no longer read at run time -
# it is the anchor `tests/test_script_import_origin.py` scans for when it builds the roster of
# scripts that must carry the guard. Kept deliberately, and silenced rather than removed:
# dropping it would take this script off the roster and out of the gate that keeps it alive.
import shared  # noqa: F401
from runner.job_grid import COLLECTED_KEY
from runner.stats import compute_stats_for_result
from shared.atomic_io import write_text_atomically
from shared.backtest_store import list_backtest_ids, load_backtest_result, save_result_to_sqlite
from shared.constants import DATA_DIR
from shared.db.core import init_db
from shared.models import EQUITY_STORAGE_META_KEY, BacktestResult


def _skip_unrecomputable(result: BacktestResult, label: object) -> bool:
    """Skip a result whose stats cannot be recomputed from what it holds."""
    data = result.meta.data or {}
    if data.get(COLLECTED_KEY):
        reason = "collected from GitHub Actions without its bar-level equity curve"
    elif data.get(EQUITY_STORAGE_META_KEY):
        reason = "its equity curve was saved with one point per day"
    else:
        return False
    print(f"skipped {label}: {reason}; its stats stay as the run computed them")
    return True


def _iter_json_backtests(backtests_dir: Path) -> list[Path]:
    if not backtests_dir.exists():
        return []
    return sorted(backtests_dir.glob("*.trades.json"))


def _recalculate_sqlite_backtests(*, dry_run: bool) -> tuple[int, int, int]:
    ids = list_backtest_ids()
    scanned = 0
    updated = 0
    failed = 0

    for backtest_id in ids:
        scanned += 1
        try:
            result = load_backtest_result(backtest_id)
            if result is None:
                failed += 1
                print(f"⚠️ SQLite backtest not found during recalc: {backtest_id}")
                continue
            if _skip_unrecomputable(result, backtest_id):
                continue

            existing_stats = dict(result.stats or {})
            recalculated_stats = compute_stats_for_result(result)
            merged_stats = {**existing_stats, **recalculated_stats}

            if merged_stats == existing_stats:
                continue

            if not dry_run:
                result.stats = merged_stats
                save_result_to_sqlite(result)
            updated += 1
        except Exception as exc:
            failed += 1
            print(f"❌ SQLite recalc failed for {backtest_id}: {exc}")

    return scanned, updated, failed


def _load_json_payload(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_result_payload(payload: dict[str, Any]):
    return BacktestResult.from_dict(payload)


def _serialize_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _recalculate_json_backtests(backtests_dir: Path, *, dry_run: bool) -> tuple[int, int, int]:
    files = _iter_json_backtests(backtests_dir)
    scanned = 0
    updated = 0
    failed = 0

    for path in files:
        scanned += 1
        try:
            payload = _load_json_payload(path)
            result = _parse_result_payload(payload)
            if _skip_unrecomputable(result, path):
                continue
            existing_stats = dict(result.stats or {})
            recalculated_stats = compute_stats_for_result(result)
            merged_stats = {**existing_stats, **recalculated_stats}

            if merged_stats == existing_stats:
                continue

            if not dry_run:
                payload["stats"] = merged_stats
                # The write target is the file this loop just read, and the write goes through
                # the shared atomic helper: it stages a temp file in the same directory and
                # renames it, so a read-only file no longer needs the old `.rewrite` fallback
                # and a crash cannot truncate the artifact.
                write_text_atomically(path, _serialize_payload(payload))
            updated += 1
        except Exception as exc:
            failed += 1
            print(f"❌ JSON recalc failed for {path.name}: {exc}")

    return scanned, updated, failed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Recalculate persisted backtest stats (including CAGR) in SQLite and JSON storage."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DATA_DIR,
        help="Data directory containing backtests.db and backtests/*.trades.json",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and report affected backtests without writing changes",
    )
    parser.add_argument(
        "--skip-json",
        action="store_true",
        help="Skip recalculating JSON backtest files",
    )
    parser.add_argument(
        "--skip-sqlite",
        action="store_true",
        help="Skip recalculating SQLite backtests",
    )
    args = parser.parse_args()

    data_dir = args.data_dir.expanduser().resolve()
    if data_dir != DATA_DIR:
        raise ValueError(
            f"Resolved DATA_DIR is {DATA_DIR}, but --data-dir={data_dir} was provided. "
            "Set DATA_DIR/TRADING_DATA_DIR before running this script."
        )

    backtests_dir = data_dir / "backtests"
    init_db()

    print(f"Recalculating backtest stats in DATA_DIR={data_dir}")
    print(f"Dry run: {'yes' if args.dry_run else 'no'}")

    sqlite_scanned = sqlite_updated = sqlite_failed = 0
    json_scanned = json_updated = json_failed = 0

    if not args.skip_sqlite:
        sqlite_scanned, sqlite_updated, sqlite_failed = _recalculate_sqlite_backtests(dry_run=args.dry_run)
    if not args.skip_json:
        json_scanned, json_updated, json_failed = _recalculate_json_backtests(
            backtests_dir,
            dry_run=args.dry_run,
        )

    print(
        "SQLite:",
        f"scanned={sqlite_scanned}",
        f"updated={sqlite_updated}",
        f"failed={sqlite_failed}",
    )
    print(
        "JSON:",
        f"scanned={json_scanned}",
        f"updated={json_updated}",
        f"failed={json_failed}",
    )

    total_failed = sqlite_failed + json_failed
    if total_failed > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

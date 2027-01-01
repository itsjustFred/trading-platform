#!/usr/bin/env python3
"""Run a strategy backtest over a symbol × timeframe grid.

The runner intentionally delegates each cell to ``runner.cli run`` so every
backtest uses the same validation, statistics calculation, risk sizing, output
format, and SQLite persistence path as a normal manual backtest.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from pydantic import ValidationError

from data_tools.auto_download import ensure_backtest_data
from runner.agent_process import build_backtest_child_env
from runner.approval_gate import require_generated_strategy_approval
from runner.daily_equity import (
    apply_equity_resolution,
    attach_daily_equity,
    check_equity_resolution,
)
from runner.engines.base import (
    native_strategy_parameter_errors,
    resolve_legacy_max_position_kwarg,
    resolve_strategy_parameters,
)
from runner.engines.contract import resolve_intrabar_timeframe
from runner.engines.registry import get_engine
from runner.engines.rules import (
    RULES_ARG_HELP,
    BacktestRuleSet,
    RuleSetInput,
    canonical_rule_set,
    normalize_rule_set,
    parse_rules_arg,
)
from runner.grid_identity import (
    GRID_IDENTITY_KEY,
    UNRESOLVED_IMPORTS_KEY,
    cell_identity,
    identity_from_result_meta,
    identity_matches,
    strategy_imports,
    strategy_source_sha256,
)
from runner.job import JobSpec, JobSpecError, ManifestMismatchError, run_job
from runner.job_grid import (
    COLLECTED_KEY,
    ROUTING_MARKERS,
    collected_columns,
    log_pin_fallback,
    probe_cell_job_spec,
    stamp_venue_context,
)
from runner.run_request import (
    EngineRunRequest,
    build_backtest_config,
    check_engine_applies_rules,
)
from runner.slippage import assert_slippage_supported, engine_supports_slippage
from runner.stats import merge_canonical_stats
from runner.window_workers import (
    MAX_WORKERS_ARG_HELP,
    RunPool,
    open_pool,
    runs_at_once,
)
from shared import backtest_store, loaded_code, ohlcv_store
from shared.constants import DATA_DIR, GRID_TIMEFRAME_ALIASES, normalize_timeframe
from shared.logging import ensure_log_dir, get_logger
from shared.models import (
    EQUITY_STORAGE_META_KEY,
    BacktestResult,
    StrategyType,
)
from shared.strategy_registry import detect_strategy_type

GRID_SYMBOLS = ["XAUUSD", "SP500", "NAS100", "EURUSD", "USDJPY", "OIL"]
GRID_TIMEFRAMES = ["1m", "5m", "15m", "1h", "4h", "1d"]
GRID_START = "2020-01-01"
DEFAULT_OUTPUT_DIR = DATA_DIR / "backtests" / "grid_runner"
logger = get_logger("runner.grid")
# One definition, in shared.constants. Kept as a module-level name because the
# grid CLI and its tests read it from here.
TIMEFRAME_ALIASES = GRID_TIMEFRAME_ALIASES
#: Returns the finished result of a cell that ran elsewhere (#651).
CellResultLoader = Callable[[JobSpec], BacktestResult]


def refuse_loader_in_subprocess(
    load_result: CellResultLoader | None, use_subprocess: bool
) -> None:
    """A subprocess cell runs the engine itself and would ignore the loader."""
    if load_result is not None and use_subprocess:
        raise ValueError("load_result cannot be combined with use_subprocess")


def refuse_unusable_processes(
    use_processes: bool, load_result: CellResultLoader | None, use_subprocess: bool
) -> None:
    """Worker processes run the engine in-process; the other two modes do not."""
    if use_processes and (load_result is not None or use_subprocess):
        raise ValueError("use_processes cannot be combined with load_result or use_subprocess")


def parse_csv_list(raw: str | Iterable[str]) -> list[str]:
    """Parse comma-separated CLI input while accepting already-split values."""
    if isinstance(raw, str):
        return [item.strip().upper() for item in raw.split(",") if item.strip()]
    values: list[str] = []
    for item in raw:
        values.extend(parse_csv_list(str(item)))
    return values


def normalize_symbol(symbol: str) -> str:
    return str(symbol or "").strip().upper()


def normalize_timeframe_value(value: str) -> str:
    lowered = str(value or "").strip().lower()
    return normalize_timeframe(TIMEFRAME_ALIASES.get(lowered, lowered))


def sanitize(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", value).strip("_") or "item"


def parse_params(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    params = json.loads(raw)
    if not isinstance(params, dict):
        raise ValueError("--params must decode to a JSON object")
    return params


def output_path_for(output_dir: Path, run_id: str) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir / f"{run_id}.trades.json"


def backtest_id_from_output_path(path: Path) -> str:
    name = path.name
    if name.endswith(".trades.json"):
        return name[: -len(".trades.json")]
    return path.stem


def read_backtest_stats(path: Path) -> dict[str, Any]:
    """Read the canonical stats from a persisted run JSON.

    One canonical key per metric (F40). ``net_profit_pct`` is **derived** from
    ``total_return`` explicitly — it is not a ``BacktestStats`` field and must
    never be read from the stats dict, where an unrelated or missing value
    would silently masquerade as the derived percentage.
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    stats = payload.get("stats", {}) if isinstance(payload, dict) else {}
    trades = payload.get("trades", []) if isinstance(payload, dict) else []
    meta = payload.get("meta", {}) if isinstance(payload, dict) else {}
    backtest_id = str(meta.get("id") or "").strip() if isinstance(meta, dict) else ""
    return {
        "backtest_id": backtest_id or backtest_id_from_output_path(path),
        "trade_data_available": isinstance(trades, list),
        "total_trades": len(trades) if isinstance(trades, list) else 0,
        "total_pnl": stats.get("total_pnl"),
        "total_return": stats.get("total_return"),
        "net_profit_pct": _derive_net_profit_pct(stats.get("total_return")),
        "sharpe_ratio": stats.get("sharpe_ratio"),
        "cagr": stats.get("cagr"),
        "max_drawdown_pct": stats.get("max_drawdown_pct"),
        "win_rate": stats.get("win_rate"),
        "daily_return_count": stats.get("daily_return_count", 0),
    }


def _derive_net_profit_pct(total_return: Any) -> float | None:
    """Derive net_profit_pct from the canonical total_return stat (F40).

    ``net_profit_pct`` is not a ``BacktestStats`` field; it is always the
    total-return value expressed as a percentage, or nothing when the run
    never produced a total return.
    """
    if total_return is None:
        return None
    try:
        derived = float(total_return) * 100.0
    except (TypeError, ValueError):
        return None
    return derived


def build_run_id(strategy: str, symbol: str, timeframe: str) -> str:
    strategy_slug = sanitize(Path(strategy).stem)
    return f"grid_{strategy_slug}_{symbol.lower()}_{timeframe}"


def build_cli_command(
    *,
    strategy: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    engine: str,
    capital: float,
    risk_pct: float | None,
    max_position_exposure_pct: float | None = None,
    max_position_pct: float | None = None,
    max_leverage: float | None = None,
    intrabar_resolution: str = "open_close",
    params: dict[str, Any] | None = None,
    output_path: Path | None = None,
    data_dir: str = "",
    save_sqlite: bool = True,
    keep_indicators: bool = False,
    result_id: str = "",
    rules: RuleSetInput = None,
) -> list[str]:
    folded_max_position_exposure_pct = resolve_legacy_max_position_kwarg(
        max_position_exposure_pct,
        max_position_pct,
        caller="build_cli_command",
    )
    if folded_max_position_exposure_pct is not None:
        max_position_exposure_pct = folded_max_position_exposure_pct
    cmd = [
        sys.executable,
        "-m",
        "runner.cli",
        "run",
        "--engine",
        engine,
        "--strategy",
        strategy,
        "--symbols",
        symbol,
        "--timeframe",
        timeframe,
        "--start",
        start,
        "--capital",
        str(capital),
        "--intrabar-resolution",
        intrabar_resolution,
        "--output",
        str(output_path),
    ]
    if end:
        cmd.extend(["--end", end])
    if risk_pct is not None:
        cmd.extend(["--risk-pct", str(risk_pct)])
    if max_position_exposure_pct is not None:
        cmd.extend(["--max-position-exposure-pct", str(max_position_exposure_pct)])
    if max_leverage is not None:
        cmd.extend(["--max-leverage", str(max_leverage)])
    if params:
        cmd.extend(["--params", json.dumps(params, separators=(",", ":"))])
    canonical_rules = canonical_rule_set(rules)
    if canonical_rules is not None:
        # #431: the child must run the SAME rules the parent stamps into the
        # cell identity — the canonical (defaults-resolved) form, not a
        # re-spelling that could drift.
        cmd.extend(
            ["--rules", json.dumps(canonical_rules, separators=(",", ":"))]
        )
    if data_dir:
        cmd.extend(["--data-dir", data_dir])
    if not save_sqlite:
        cmd.append("--skip-sqlite")
    # The child always saves every bar: the parent recomputes the stats with
    # the venue context and only then applies the requested resolution.
    cmd.extend(["--equity-resolution", "full"])
    if keep_indicators:
        cmd.append("--keep-indicators")
    if result_id:
        cmd.extend(["--result-id", result_id])
    return cmd


def _detect_date_range(symbol: str, timeframe: str, data_dir: str) -> tuple[str, str]:
    """Detect one symbol's covered period, or raise instead of fabricating one.

    Single-symbol facet of ``runner.cli._detect_date_range`` (which intersects
    several symbols on top of the same parquet scan). Kept here so grid cells
    resolve dates without importing runner.cli; both share the loud-failure
    contract (F19): no fabricated range may ever flow into a backtest.

    Detection ranks datasets like ``find_dataset`` does; a caller's
    ``--data-source`` filter is not applied here (it was not applied before
    either), so with that flag set the detected window can still describe a
    different source than the one the engines load.
    """
    data_root = Path(data_dir) if data_dir else DATA_DIR
    ohlcv_root = ohlcv_store.store_root(data_root)
    entry = ohlcv_store.find_dataset(data_root, symbol, timeframe)
    if entry is None:
        # Same fallback as the old scan: the best-ranked dataset at any
        # timeframe still contributes a covered period.
        candidates = ohlcv_store.find_datasets(data_root, symbol)
        entry = candidates[0] if candidates else None
    if entry is None:
        raise ValueError(
            f"No OHLCV data found for {symbol}/{timeframe} under {ohlcv_root}; "
            "refusing to fabricate a backtest date range"
        )
    bounds = ohlcv_store.dataset_bounds(entry)
    if bounds is None:
        # Same contract as runner.cli._detect_date_range: a dataset without
        # readable timestamp bounds cannot contribute a date range.
        raise ValueError(
            f"OHLCV data for {symbol}/{timeframe} under {ohlcv_root} has no "
            "valid timestamps; refusing to fabricate a backtest date range"
        )
    return bounds[0].strftime("%Y-%m-%d"), bounds[1].strftime("%Y-%m-%d")


def _resolve_dates_for_equity(
    symbol: str,
    timeframe: str,
    data_dir: str,
    start: str,
    end: str,
) -> tuple[str, str]:
    """Resolve start/end dates for equity curve attachment."""
    start_date = start
    end_date = end
    normalized_timeframe = normalize_timeframe_value(timeframe)
    if not start_date or not end_date:
        detected_start, detected_end = _detect_date_range(symbol, normalized_timeframe, data_dir)
        start_date = start_date or detected_start
        end_date = end_date or detected_end
    return start_date, end_date


def _failed_cell(
    request: CellRequest,
    *,
    error_class: str,
    error: str,
) -> dict[str, Any]:
    """A minimal failed cell record for preambles that cannot complete.

    ``start``/``end`` carry the *requested* window by construction: resolution
    failed, so no resolved window exists to report (pre-mortem 16-B #9).
    """
    run_id = build_run_id(request.strategy, request.symbol, request.timeframe)
    return {
        "run_id": run_id,
        "symbol": request.symbol,
        "timeframe": request.timeframe,
        "start": request.start,
        "end": request.end,
        "output": str(output_path_for(request.output_dir, run_id)),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "status": "failed",
        "error_class": error_class,
        "error": error,
    }


def _cell_identity(
    request: "CellRequest",
    resolved_start: str,
    resolved_end: str,
    *,
    imports: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The identity of a cell: its request plus the data behind it.

    One helper so the reuse decision (:func:`_init_cell_result`) and the
    artifact's own stamp (:func:`_run_backtest_in_process_body`,
    :func:`_stamp_cell_identity`) can never describe the same cell differently.
    """
    normalized_timeframe = normalize_timeframe_value(request.timeframe)
    return cell_identity(
        engine=request.engine,
        strategy=request.strategy,
        symbol=request.symbol,
        timeframe=normalized_timeframe,
        start=resolved_start,
        end=resolved_end,
        capital=request.capital,
        risk_pct=request.risk_pct,
        max_position_exposure_pct=request.max_position_exposure_pct,
        max_leverage=request.max_leverage,
        intrabar_resolution=request.intrabar_resolution or "open_close",
        params=request.params or {},
        data_dir=request.data_dir,
        intrabar_timeframe=resolve_intrabar_timeframe(
            normalized_timeframe, request.intrabar_resolution or "open_close"
        )
        or "",
        rules=request.rules,
        imports=imports,
    )


def _executed_code(
    request: "CellRequest", source_before: str | None, imports: Mapping[str, Any]
) -> dict[str, Any]:
    """The identity entries for the code of a finished cell (#911).

    ``source_before`` is the strategy file's hash from before the run. A file
    that differs since then leaves open which version ran: it gets no hash, so
    the cell is stored but never reused.
    """
    source = strategy_source_sha256(request.strategy)
    if source != source_before:
        logger.warning(
            "backtest_grid: %s changed while its cell %s %s ran; the next --resume recomputes it",
            request.strategy,
            request.symbol,
            request.timeframe,
        )
        source = None
    return {**imports, "strategy_sha256": source}


def _stamp_cell_identity(
    path: Path,
    identity: Mapping[str, Any],
    extra_meta: Mapping[str, Any] | None = None,
    *,
    data_root: str = "",
    save_sqlite: bool = False,
    equity_resolution: str = "daily",
) -> bool | None:
    """Write a cell's identity into its persisted artifact.

    ``extra_meta`` carries routing-provenance markers (e.g.
    ``spec_inexpressible``) the subprocess path cannot set any other way —
    ``runner.cli`` knows nothing about job-spec routing, so the parent
    stamps them here and ``--resume`` can rebuild the row's markers from
    the artifact.

    Returns whether the SQLite row landed, like :func:`_finalize_cell_artifact`
    (a skipped write counts as persisted); a missing row does not fail the cell.
    Returns ``None`` when the artifact could not be stamped, which the caller must
    treat as a failed cell: an unstamped artifact is one that the next
    ``--resume`` is obliged to refuse, so shipping it as a finished cell only
    buys a silent recompute later. A save failure must not raise: in the serial
    fan-out it would otherwise abort the whole grid over one cell.
    """
    try:
        backtest_result = BacktestResult.load(path)
        data = (
            backtest_result.meta.data
            if isinstance(backtest_result.meta.data, dict)
            else {}
        )
        backtest_result.meta.data = {
            **data,
            GRID_IDENTITY_KEY: dict(identity),
            **dict(extra_meta or {}),
        }
        # Same venue inputs as an in-process cell records, then recompute.
        config = identity["config"]
        stamp_venue_context(
            backtest_result,
            data_root=data_root,
            symbol=config["symbol"],
            timeframe=config["timeframe"],
        )
        merge_canonical_stats(backtest_result)
        apply_equity_resolution(backtest_result, equity_resolution)
        backtest_store.save(backtest_result, path=path, sqlite=save_sqlite)
    except backtest_store.BacktestSqlitePersistError as exc:
        logger.warning("Stamped %s, but its SQLite row was not written: %s", path, exc)
        return False
    except (ValidationError, OSError, ValueError) as exc:
        logger.warning("Could not stamp the grid identity on %s: %s", path, exc)
        return None
    return True


def _init_cell_result(request: CellRequest) -> dict[str, Any]:
    """Build the shared cell record and honor the skip-existing shortcut.

    Returns the cell record; its ``status`` is ``pending`` unless the existing
    output was reused (``skipped_existing``) or turned out to be unreadable
    (``failed``). The resolved window is computed once here so the reported
    cell window, the CLI command and ``attach_daily_equity`` all see the same
    dates — callers must not re-resolve. Resolution errors fail only this cell
    (like every other preamble error); they must not escape into the grid.
    """
    run_id = build_run_id(request.strategy, request.symbol, request.timeframe)
    path = output_path_for(request.output_dir, run_id)
    try:
        resolved_start, resolved_end = _resolve_dates_for_equity(
            request.symbol, request.timeframe, request.data_dir, request.start, request.end
        )
    except (OSError, ValueError) as exc:
        return _failed_cell(request, error_class="no_data", error=str(exc))
    identity = _cell_identity(request, resolved_start, resolved_end)
    result: dict[str, Any] = {
        "run_id": run_id,
        "symbol": request.symbol,
        "timeframe": request.timeframe,
        "start": resolved_start,
        "end": resolved_end,
        "output": str(path),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "pending",
    }

    if request.skip_existing and path.exists():
        reused = _reuse_existing_cell_result(
            request,
            result,
            path,
            resolved_start=resolved_start,
            resolved_end=resolved_end,
            identity=identity,
        )
        if reused is not None:
            return reused

    return result


def _reuse_existing_cell_result(
    request: CellRequest,
    result: dict[str, Any],
    path: Path,
    *,
    resolved_start: str,
    resolved_end: str,
    identity: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Finish ``result`` from the existing artifact, or return ``None``.

    ``None`` means the artifact is stale — the caller proceeds with the
    pending record and recomputes. A reusable artifact yields the
    ``skipped_existing`` record; an unreadable one yields ``failed``.
    """
    try:
        backtest_result = BacktestResult.load(path)
        stale_reason = _stale_cell_reason(
            backtest_result, request, resolved_start, resolved_end, identity
        )
        if stale_reason is not None:
            logger.info(
                "Existing cell output is stale (%s); recomputing instead of "
                "selling it as fresh.",
                stale_reason,
                extra={"data": {"run_id": result["run_id"]}},
            )
            return None
        # ``attach_daily_equity`` is not idempotent (see the cell
        # body below): artifacts this code wrote already carry
        # ``equity_frequency``, and re-attaching would feed the
        # adopted curve back in as the engine curve. Older
        # artifacts lacking the stamp still get attached here.
        existing_meta = (
            backtest_result.meta.data
            if isinstance(backtest_result.meta.data, dict)
            else {}
        )
        if "equity_frequency" not in existing_meta:
            attach_daily_equity(
                backtest_result, start=resolved_start, end=resolved_end
            )
        merge_canonical_stats(backtest_result)
        # An artifact carrying NO routing marker and NO routed provenance
        # (``job_spec`` is stamped by ``run_job`` on every routed cell —
        # see ``docs/backtest_job_spec.md``) predates routing or was
        # written by a legacy writer: the cell ran with no manifest pin
        # and no ``fills: bid_ask`` enforcement. Stamp
        # ``reused_unpinned`` on the artifact BEFORE the re-save so the
        # next ``--resume`` still counts it, and let the marker loop
        # below copy it onto this row — otherwise a resumed grid reports
        # zero unpinned cells for artifacts that ran entirely unpinned.
        reused_unpinned = not any(
            existing_meta.get(marker) for marker in ROUTING_MARKERS
        ) and not existing_meta.get("job_spec")
        if reused_unpinned:
            backtest_result.meta.data = {
                **existing_meta,
                "reused_unpinned": True,
            }
            existing_meta = backtest_result.meta.data
        backtest_result.save(path)
        result.update(read_backtest_stats(path))
        # Routing provenance lives on the artifact (``pin_fallback``
        # and ``spec_inexpressible`` are stamped by the cell body,
        # ``subprocess_unpinned`` by the subprocess stamp, and
        # ``reused_unpinned`` by the reuse decision above) — copy it
        # onto the reused row or a resumed grid would report zero
        # unpinned cells for artifacts that ran unpinned.
        for marker in ROUTING_MARKERS:
            if existing_meta.get(marker):
                result[marker] = True
        # ``spec_inexpressible_reason`` is provenance DETAIL, not a
        # marker — copy it next to the marker it explains.
        if existing_meta.get("spec_inexpressible_reason"):
            result["spec_inexpressible_reason"] = existing_meta[
                "spec_inexpressible_reason"
            ]
        result.update(
            {
                "status": "skipped_existing",
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "grid_identity": identity["fingerprint"],
            }
        )
        return result
    except (ValidationError, OSError, ValueError) as exc:
        result.update({"status": "failed", "error": f"existing output is invalid: {exc}"})
        return result


def _validate_max_workers(max_workers: Any) -> int:
    """Validate the grid fan-out width (C3)."""
    try:
        workers = int(1 if max_workers is None else max_workers)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_workers must be an integer, got {max_workers!r}.") from exc
    if workers < 1:
        raise ValueError(f"max_workers must be >= 1, got {workers}.")
    if workers > 64:
        logger.warning(
            "Clamping max_workers %d to 64 (unbounded threads + pandas frames).",
            workers,
        )
        workers = 64
    return workers


def grid_cells_at_once(max_workers: int | None, use_processes: bool) -> int:
    """The number of cells to run at the same time.

    Left open (``None``), it is what the machine has room for in worker
    processes, and 1 without them.
    """
    if max_workers is None and use_processes:
        return runs_at_once(None)
    return _validate_max_workers(max_workers)


def _existing_cell_matches_request(
    backtest_result: BacktestResult,
    request: CellRequest,
    resolved_start: str,
    resolved_end: str,
) -> bool:
    """Whether a persisted cell artifact's own metadata matches the request (C3).

    This is the *artifact schema* half of the staleness decision: engine,
    symbol, timeframe, resolved window, capital and strategy parameters must
    all agree. The grid identity
    (:func:`runner.grid_identity.cell_identity`) is the other half and covers
    what the schema cannot: the strategy (``meta.strategies`` holds display
    names, the identity its folder name and source bytes), the risk/modelling
    knobs and the data the run actually read. Both must pass.
    """
    meta = backtest_result.meta
    try:
        if str(meta.engine or "").strip().lower() != str(request.engine or "").strip().lower():
            return False
        data = meta.data if isinstance(meta.data, dict) else {}
        symbols = [str(symbol).upper() for symbol in (data.get("symbols") or [])]
        if symbols and request.symbol.upper() not in symbols:
            return False
        timeframes = [str(timeframe) for timeframe in (data.get("timeframes") or [])]
        if timeframes and request.timeframe not in timeframes:
            return False
        if str(meta.backtest_start or "") != str(resolved_start or ""):
            return False
        if str(meta.backtest_end or "") != str(resolved_end or ""):
            return False
        if float(meta.initial_capital or 0.0) != float(request.capital or 0.0):
            return False
        stored_params = meta.parameters if isinstance(meta.parameters, dict) else {}
        wanted_params = request.params or {}
        for key, value in wanted_params.items():
            if key not in stored_params:
                return False
            if json.dumps(stored_params[key], sort_keys=True, default=str) != json.dumps(
                value, sort_keys=True, default=str
            ):
                return False
    except (TypeError, ValueError):
        return False
    return True


def _stale_cell_reason(
    backtest_result: BacktestResult,
    request: CellRequest,
    resolved_start: str,
    resolved_end: str,
    identity: Mapping[str, Any],
) -> str | None:
    """Why a persisted cell may not be reused, or None when it may be.

    Two independent gates, either of which refuses:

    1. the artifact's own metadata vs. the request (C3), and
    2. the recorded grid identity vs. the identity of the request as it stands
       now -- which is what catches a re-downloaded frame or an edited strategy
       file, neither of which changes a single artifact field.
    """
    if not _existing_cell_matches_request(
        backtest_result, request, resolved_start, resolved_end
    ):
        return "engine/params/window/capital mismatch"
    matched, reason = identity_matches(
        identity_from_result_meta(backtest_result.meta), identity
    )
    if not matched:
        return reason
    if (backtest_result.meta.data or {}).get(COLLECTED_KEY):
        # Reuse recomputes the stats, and this artifact lacks the bar-level curve.
        return "collected from GitHub Actions without its bar-level equity curve"
    if request.equity_resolution == "full" and (backtest_result.meta.data or {}).get(
        EQUITY_STORAGE_META_KEY
    ):
        return "its equity curve was saved daily and every bar is requested"
    if identity["config"]["strategy_sha256"] is None:
        # Two unknown sources compare equal, but unknown is not unchanged.
        return "the strategy source could not be read; pass the strategy as a file path"
    return None


@dataclass(frozen=True)
class CellRequest:
    """One grid cell's request: the knobs that always travel together between
    the grid runner, the shared cell preamble and the engine call."""

    strategy: str
    symbol: str
    timeframe: str
    start: str
    end: str
    engine: str
    capital: float
    risk_pct: float | None
    max_position_exposure_pct: float | None = None
    max_leverage: float | None = None
    intrabar_resolution: str = "open_close"
    params: dict[str, Any] | None = None
    output_dir: Path | None = None
    data_dir: str = ""
    skip_existing: bool = False
    save_sqlite: bool = True
    keep_indicators: bool = False
    equity_resolution: str = "daily"
    max_position_pct: float | None = None
    #: #431 rule set, already normalised (``None`` = rule-free). Part of the
    #: cell identity, the job spec and the legacy ``EngineRunRequest`` alike.
    rules: BacktestRuleSet | None = None
    #: When set, the cell's result comes from here instead of an engine run.
    load_result: CellResultLoader | None = None


def _run_routed_cell_spec(
    spec: Any,
    data_dir: str,
    symbol: str,
    timeframe: str,
    routing: dict[str, bool],
    *,
    keep_indicators: bool = False,
) -> BacktestResult | None:
    """Run an expressible cell through ``run_job``; None means legacy path.

    A pin race (``ManifestMismatchError``) records ``routing["pin_fallback"]``
    and returns None; any other ``JobSpecError`` propagates and fails the cell.
    """
    backtest_result: BacktestResult | None = None
    # run_job writes its own artifact layout into a scratch dir; the
    # cell contract below re-persists the SAME BacktestResult at the
    # grid's ``{run_id}.trades.json`` path with the identity stamp, so
    # viewers and --resume see an identical artifact either way.
    with tempfile.TemporaryDirectory(prefix="tp_grid_cell_") as scratch:
        try:
            job_result = run_job(
                spec, scratch, data_dir=data_dir, keep_indicators=keep_indicators
            )
        except ManifestMismatchError as exc:
            # A sibling cell's auto-download rewrote the manifest
            # between this cell's pin and run_job's re-verify. The
            # legacy path never pins, so fall through to it rather
            # than fail a cell that would have run fine pre-#556.
            # WARNING, not INFO: the cell record and artifact cannot
            # distinguish a pinned from an unpinned run afterwards, so
            # a degraded (persistently mismatching) pin must be loud.
            log_pin_fallback(logger, "Grid", symbol, timeframe, exc)
            routing["pin_fallback"] = True
        else:
            backtest_result = BacktestResult.load(job_result.result_path)
    return backtest_result


def _run_legacy_cell(
    request: CellRequest,
    *,
    normalized_timeframe: str,
    start_date: str,
    end_date: str,
) -> BacktestResult:
    """Run one cell on the direct engine path (spec-inexpressible or pin race)."""
    strategy = request.strategy
    symbol = request.symbol
    data_dir = request.data_dir
    intrabar_resolution = request.intrabar_resolution
    engine_adapter = get_engine(request.engine)
    resolved_parameters = resolve_strategy_parameters(
        strategy, dict(request.params or {})
    )
    # Shared request->config builder (#556): identical mapping to the one
    # run_job and runner.cli run use. ``signal_exit_fill`` stays unset so the
    # builder applies the engine's declared default — next_open on native,
    # the only engine since #318 — keeping the persisted meta truthful
    # exactly like the inline construction did.
    config = build_backtest_config(
        EngineRunRequest(
            engine_name=request.engine,
            strategy_name=Path(strategy).stem,
            symbols=(symbol,),
            timeframe=normalized_timeframe,
            start_date=start_date,
            end_date=end_date,
            initial_capital=request.capital,
            risk_per_trade_pct=request.risk_pct,
            max_position_exposure_pct=request.max_position_exposure_pct,
            max_leverage=request.max_leverage,
            modeling_resolution=intrabar_resolution or "open_close",
            data_dir=data_dir,
            parameters=resolved_parameters,
            rules=request.rules,
            keep_indicators=request.keep_indicators,
        ),
        engine=engine_adapter,
    )
    errors = engine_adapter.validate_config(config)
    if errors:
        raise ValueError("; ".join(errors))

    return engine_adapter.run(config, strategy)


def _stamp_cell_provenance(
    backtest_result: BacktestResult,
    engine: str,
    *,
    pin_fallback: bool,
    spec_inexpressible: bool,
    spec_inexpressible_reason: str = "",
) -> None:
    """Stamp the routing markers and the #130 slippage note on the artifact."""
    if pin_fallback:
        # The cell record flag lives in the grid row; stamp the artifact
        # too so a persisted trades.json shows on its own that the run
        # was unpinned — no cross-referencing grid_summary.json needed.
        backtest_result.meta.data["pin_fallback"] = True
    if spec_inexpressible:
        # Same provenance stamp as ``pin_fallback``: the artifact alone
        # must show the cell ran without a manifest pin, and ``--resume``
        # rebuilds the row marker from it.
        backtest_result.meta.data["spec_inexpressible"] = True
        # WHY the spec refused — next to the marker, so a store/probe
        # fault stays distinguishable from a designed legacy engine or
        # an unpinnable data shape after the fact.
        if spec_inexpressible_reason:
            backtest_result.meta.data["spec_inexpressible_reason"] = (
                spec_inexpressible_reason
            )
    # #130: engines outside the slippage scope record an explicit "not
    # modeled" note on every cell artifact — the same record `runner.cli
    # run` writes — never silence. Slippage-capable engines (native)
    # already recorded their per-symbol models and setdefault keeps them.
    if not engine_supports_slippage(engine):
        backtest_result.meta.data.setdefault(
            "slippage",
            {
                "models": {},
                "note": (
                    f"engine '{engine}' does not apply a slippage "
                    "model (#130 scope: native)"
                ),
            },
        )


def _finalize_cell_artifact(
    backtest_result: BacktestResult,
    request: CellRequest,
    routing: dict[str, bool],
    *,
    start_date: str,
    end_date: str,
    source_before: str | None,
) -> tuple[dict[str, Any], bool]:
    """Stamp identity/provenance, attach equity and stats, persist the artifact.

    Returns the cell identity the grid row reports and whether the SQLite
    row landed (``False`` only when the artifact saved but the row did not;
    a skipped SQLite write counts as persisted, like main's cell path).
    """
    backtest_result.meta.id = build_run_id(request.strategy, request.symbol, request.timeframe)
    if not request.keep_indicators:
        backtest_result.indicators = []
    # Stamp the identity AFTER the run (and after any auto-download above) so
    # it describes the data this artifact was actually computed from.
    identity = _cell_identity(
        request,
        start_date,
        end_date,
        imports=_executed_code(
            request, source_before, strategy_imports(request.strategy, executed_here=True)
        ),
    )
    meta_data = (
        backtest_result.meta.data
        if isinstance(backtest_result.meta.data, dict)
        else {}
    )
    backtest_result.meta.data = {**meta_data, GRID_IDENTITY_KEY: identity}
    _stamp_cell_provenance(
        backtest_result,
        request.engine,
        pin_fallback=bool(routing.get("pin_fallback")),
        spec_inexpressible=bool(routing.get("spec_inexpressible")),
        spec_inexpressible_reason=str(
            routing.get("spec_inexpressible_reason") or ""
        ),
    )
    # ``attach_daily_equity`` is NOT idempotent: a second pass feeds the
    # curve the first pass adopted (calendar fill or reconciled engine
    # daily) back in as the engine curve, which diverges whenever that
    # curve fails the density gate. A routed cell already had it applied
    # inside ``run_job`` before ``result.json`` was written. Every attach
    # path stamps ``meta.data["equity_frequency"]`` and no engine sets it,
    # so deriving the skip from the artifact — not a routing flag — stays
    # correct even if ``run_job``'s post-processing order ever changes.
    # ``merge_canonical_stats`` IS idempotent (canonical keys always win
    # over a fresh recompute). Both paths carry the venue inputs in
    # ``execution_context``, so both annualise under the manifest class.
    cell_meta = (
        backtest_result.meta.data
        if isinstance(backtest_result.meta.data, dict)
        else {}
    )
    if "equity_frequency" not in cell_meta:
        attach_daily_equity(backtest_result, start=start_date, end=end_date)
    merge_canonical_stats(backtest_result)
    return identity, _save_cell_artifact(backtest_result, request)


def _save_cell_artifact(backtest_result: BacktestResult, request: CellRequest) -> bool:
    """Persist a cell artifact; False when only its SQLite row is missing."""
    apply_equity_resolution(backtest_result, request.equity_resolution)
    # Save to the exact path the cell record reports (result["output"]), so the
    # persisted artifact and the grid row can never diverge.
    try:
        backtest_store.save(
            backtest_result,
            path=output_path_for(request.output_dir, backtest_result.meta.id),
            sqlite=request.save_sqlite,
        )
    except backtest_store.BacktestSqlitePersistError as exc:
        logger.warning("Could not persist grid cell to SQLite: %s", exc, exc_info=True)
        return False
    return True


def _probe_request_spec(
    request: CellRequest, timeframe: str, start_date: str, end_date: str
) -> tuple[JobSpec | None, str | None]:
    """The one definition of "grid cell -> job spec" (see ``probe_cell_job_spec``)."""
    return probe_cell_job_spec(
        engine_name=request.engine,
        strategy=request.strategy,
        symbol=request.symbol,
        timeframe=timeframe,
        start=start_date,
        end=end_date,
        params=dict(request.params or {}),
        capital=request.capital,
        risk_per_trade_pct=request.risk_pct,
        max_position_exposure_pct=request.max_position_exposure_pct,
        max_leverage=request.max_leverage,
        modeling_resolution=request.intrabar_resolution or "open_close",
        data_root=request.data_dir,
        rules=request.rules,
    )


def _persist_loaded_cell(
    request: CellRequest,
    load_result: CellResultLoader,
    timeframe: str,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    """Persist a cell that ran elsewhere; returns the extra cell fields.

    The stats stay as the run computed them: the loaded result has no bar-level
    equity curve to recompute them from.
    """
    spec, reason = _probe_request_spec(request, timeframe, start_date, end_date)
    if spec is None:
        raise JobSpecError(f"no job spec can express this cell: {reason}")
    result = load_result(spec)
    if not request.keep_indicators:
        result.indicators = []
    result.meta.id = build_run_id(request.strategy, request.symbol, request.timeframe)
    identity = _cell_identity(request, start_date, end_date)
    result.meta.data[GRID_IDENTITY_KEY] = identity
    return {
        "grid_identity": identity["fingerprint"],
        "sqlite_persisted": _save_cell_artifact(result, request),
        **({COLLECTED_KEY: True} if result.meta.data.get(COLLECTED_KEY) else {}),
        **({} if "daily_returns" in result.stats else {"daily_returns_withheld": True}),
    }


def _resolve_cell_dates(request: CellRequest, normalized_timeframe: str) -> tuple[str, str]:
    """The cell's start/end, filling a missing bound from the stored data."""
    start_date = request.start
    end_date = request.end
    if not start_date or not end_date:
        detected_start, detected_end = _detect_date_range(
            request.symbol, normalized_timeframe, request.data_dir
        )
        start_date = start_date or detected_start
        end_date = end_date or detected_end
    return start_date, end_date


def _run_backtest_in_process_body(
    request: CellRequest, routing: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Run the engine for one cell and persist the result.

    Reads the cell knobs through ``request`` (single source of truth); only the
    short-lived locals used several times in a row are unpacked. Returns the
    extra cell fields (e.g. ``auto_downloaded_data``); raising propagates to
    the caller's failure classification. ``routing`` receives the
    ``pin_fallback``/``spec_inexpressible`` markers as soon as they are known,
    so a cell that degraded and then failed still counts as unpinned.
    """
    routing = {} if routing is None else routing
    strategy = request.strategy
    source_before = strategy_source_sha256(strategy)
    require_generated_strategy_approval(strategy)
    symbol = request.symbol
    timeframe = request.timeframe
    data_dir = request.data_dir
    intrabar_resolution = request.intrabar_resolution
    strategy_type = detect_strategy_type(Path(strategy).resolve())
    if strategy_type == StrategyType.SIGNAL_PROCESSOR:
        raise ValueError(
            "Detected signal_processor strategy. runner.cli run currently supports market_data strategies only."
        )

    normalized_timeframe = normalize_timeframe_value(timeframe)
    start_date, end_date = _resolve_cell_dates(request, normalized_timeframe)
    if request.load_result is not None:
        return _persist_loaded_cell(
            request, request.load_result, normalized_timeframe, start_date, end_date
        )

    downloaded = ensure_backtest_data(
        symbols=[symbol],
        timeframe=normalized_timeframe,
        start=start_date,
        end=end_date,
        data_dir=data_dir,
        modeling_resolution=intrabar_resolution or "open_close",
        log_callback=logger.info,
    )

    # Expressible cells run through the job-spec entry point (#556): the
    # spec pins the data manifest, enforces ``fills: bid_ask`` and gets the
    # same parameter/cost resolution as every other platform backtest.
    # ``cell_job_spec`` returns None for runs the spec cannot express
    # (non-native engine, unresolvable strategy, missing/single-price
    # data) — those keep the legacy direct engine path below. The spec
    # takes the RAW cell params: ``run_job`` resolves strategy defaults
    # itself (``_engine_parameters``), exactly like ``resolve_strategy_
    # parameters`` does for the legacy config.
    logger.info("Running grid cell: engine=%s strategy=%s symbol=%s timeframe=%s", request.engine, strategy, symbol, timeframe)
    spec, inexpressible_reason = _probe_request_spec(
        request, normalized_timeframe, start_date, end_date
    )
    spec_inexpressible = spec is None
    if spec_inexpressible:
        routing["spec_inexpressible"] = True
        # WHY the spec refused — ``store_fault`` is a degraded pin
        # guarantee, not the same design decision as ``data_shape``.
        routing["spec_inexpressible_reason"] = inexpressible_reason
    backtest_result = (
        None
        if spec is None
        else _run_routed_cell_spec(
            spec,
            data_dir,
            symbol,
            timeframe,
            routing,
            keep_indicators=request.keep_indicators,
        )
    )
    pin_fallback = bool(routing.get("pin_fallback"))
    if backtest_result is None:
        backtest_result = _run_legacy_cell(
            request,
            normalized_timeframe=normalized_timeframe,
            start_date=start_date,
            end_date=end_date,
        )
        stamp_venue_context(
            backtest_result,
            data_root=data_dir,
            symbol=symbol,
            timeframe=normalized_timeframe,
        )
    identity, sqlite_persisted = _finalize_cell_artifact(
        backtest_result,
        request,
        routing,
        start_date=start_date,
        end_date=end_date,
        source_before=source_before,
    )

    return {
        "grid_identity": identity["fingerprint"],
        # A cell whose JSON landed but whose row did not is not a failure —
        # the corpus scripts treat the same error as one — but the caller
        # cannot tell from status/returncode alone, so the flag rides along.
        "sqlite_persisted": sqlite_persisted,
        **({"auto_downloaded_data": downloaded} if downloaded else {}),
        # Marks the DEGRADED case only: a spec was built and its pin
        # failed mid-run, so this cell ran unpinned. Cells that were
        # never expressible carry no marker — they are legacy by design,
        # not degraded.
        **({"pin_fallback": True} if pin_fallback else {}),
        # Routing provenance: the spec could not express this cell at
        # all, so it ran unpinned by definition. Mutually exclusive with
        # ``pin_fallback`` (a spec WAS built and its pin failed) and with
        # ``subprocess_unpinned`` (the subprocess path never attempts a
        # spec — a distinct marker so --subprocess grids do not inflate
        # this count).
        **({"spec_inexpressible": True} if spec_inexpressible else {}),
        # Recorded next to the marker on BOTH the row and the artifact —
        # a store/probe fault must be distinguishable from a designed
        # legacy engine or an unpinnable data shape.
        **(
            {"spec_inexpressible_reason": routing["spec_inexpressible_reason"]}
            if spec_inexpressible
            else {}
        ),
    }


def run_one_backtest_in_process(request: CellRequest, cell: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run one grid cell in-process; ``request`` carries the whole cell.

    ``cell`` may carry a record already built by :func:`_init_cell_result`
    (skip-existing already honored); when omitted, the preamble runs here.
    """
    if cell is None:
        cell = _init_cell_result(request)
    result = cell
    if result["status"] != "pending":
        return result

    # Routing markers survive a failed row, like grid_tester/backtest_matrix.
    routing: dict[str, Any] = {}
    try:
        result.update(_run_backtest_in_process_body(request, routing))
        result.update(read_backtest_stats(Path(result["output"])))
        result.update({"status": "ok", "returncode": 0})
    except ValidationError as exc:
        result.update({"status": "failed", "returncode": 2, "error": str(exc), **routing})
    except Exception as exc:  # except-kind: loop-survival - failure recorded as a failed row
        error = f"{exc}\n{traceback.format_exc()[-4000:]}"
        result.update({"status": "failed", "returncode": 1, "error": error, **routing})

    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    return result


def run_one_backtest(
    *,
    strategy: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    engine: str,
    capital: float,
    risk_pct: float | None,
    max_position_exposure_pct: float | None,
    max_leverage: float | None,
    intrabar_resolution: str,
    params: dict[str, Any] | None,
    output_dir: Path,
    data_dir: str,
    timeout_seconds: int,
    skip_existing: bool,
    use_subprocess: bool = False,
    save_sqlite: bool = True,
    keep_indicators: bool = False,
    rules: RuleSetInput = None,
    load_result: CellResultLoader | None = None,
    equity_resolution: str = "daily",
) -> dict[str, Any]:
    # start/end are resolve-or-detect as a pair: _resolve_dates_for_equity fills
    # both-or-neither from the same detection, so the reported window and the
    # engine window can never diverge. Don't fill only one of them at a call site.
    require_generated_strategy_approval(strategy)
    request = CellRequest(
        strategy=strategy,
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        engine=engine,
        capital=capital,
        risk_pct=risk_pct,
        max_position_exposure_pct=max_position_exposure_pct,
        max_leverage=max_leverage,
        intrabar_resolution=intrabar_resolution,
        params=params,
        output_dir=output_dir,
        data_dir=data_dir,
        skip_existing=skip_existing,
        save_sqlite=save_sqlite,
        keep_indicators=keep_indicators,
        equity_resolution=equity_resolution,
        rules=normalize_rule_set(rules),
        load_result=load_result,
    )
    result = _init_cell_result(request)
    if result["status"] != "pending":
        return result

    run_id = result["run_id"]
    path = Path(result["output"])
    resolved_start, resolved_end = result["start"], result["end"]

    if not use_subprocess:
        # The preamble already ran above; pass it through so dates and the
        # skip-existing decision are resolved exactly once per cell.
        return run_one_backtest_in_process(request, cell=result)

    cmd = build_cli_command(
        strategy=strategy,
        symbol=symbol,
        timeframe=timeframe,
        start=resolved_start,
        end=resolved_end,
        engine=engine,
        capital=capital,
        risk_pct=risk_pct,
        max_position_exposure_pct=max_position_exposure_pct,
        max_leverage=max_leverage,
        intrabar_resolution=intrabar_resolution,
        params=params,
        output_path=path,
        data_dir=data_dir,
        save_sqlite=save_sqlite,
        keep_indicators=keep_indicators,
        result_id=run_id,
        rules=request.rules,
    )
    result["cmd"] = " ".join(cmd)
    source_before = strategy_source_sha256(strategy)
    imports = strategy_imports(strategy)

    env = build_backtest_child_env()
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout_seconds,
            env=env,
        )
        result["returncode"] = proc.returncode
        result["finished_at"] = datetime.now(timezone.utc).isoformat()

        if proc.returncode == 0 and path.exists():
            # `runner.cli` knows nothing about grid identity, so the parent
            # stamps it here. An unstamped artifact is a cell the next
            # --resume must refuse, so it is a failed cell, not a slow one.
            # The subprocess path never attempts ``cell_job_spec`` — every
            # subprocess cell ran without a manifest pin BY REQUESTED MODE,
            # so it carries ``subprocess_unpinned`` (not
            # ``spec_inexpressible``, which stays meaningful as "the spec
            # could not express this cell"); the grid summary counts it
            # and a later --resume rebuilds the marker from the artifact.
            if strategy_imports(strategy) != imports:
                imports = {UNRESOLVED_IMPORTS_KEY: "an imported module changed during the run"}
            identity = _cell_identity(
                request,
                resolved_start,
                resolved_end,
                imports=_executed_code(request, source_before, imports),
            )
            sqlite_persisted = _stamp_cell_identity(
                path,
                identity,
                extra_meta={"subprocess_unpinned": True},
                data_root=data_dir,
                save_sqlite=save_sqlite,
                equity_resolution=equity_resolution,
            )
            if sqlite_persisted is None:
                result["status"] = "failed"
                result["error"] = (
                    f"grid identity could not be stamped on {path}; the cell is "
                    "not resumable and is reported as failed"
                )
                return result
            result.update(read_backtest_stats(path))
            result["grid_identity"] = identity["fingerprint"]
            result["subprocess_unpinned"] = True
            result["sqlite_persisted"] = sqlite_persisted
            result["status"] = "ok"
        else:
            result["status"] = "failed"
            result["error"] = proc.stdout[-4000:] if proc.stdout else "no output captured"
    except subprocess.TimeoutExpired:
        result["status"] = "failed"
        result["returncode"] = -1
        result["error_class"] = "timeout"
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        result["error"] = f"subprocess cell timed out after {timeout_seconds}s"
        return result
    except OSError as exc:
        result["status"] = "failed"
        result["returncode"] = -1
        result["error_class"] = "subprocess_error"
        result["finished_at"] = datetime.now(timezone.utc).isoformat()
        result["error"] = f"subprocess could not be launched: {exc}"
        return result
    return result


@dataclass(frozen=True)
class _CellRun:
    """One grid cell for a :class:`RunPool`; the cell saves its own artifact."""

    cell: dict[str, Any]

    def measure(self) -> dict[str, Any]:
        return run_one_backtest(**self.cell)


def _escaped_cell_row(exc: Exception) -> dict[str, Any]:
    """The row of a cell that raised outside its own error handling."""
    return {
        "status": "failed",
        "error": f"grid cell raised outside isolation: {exc}",
        "error_class": "fanout",
    }


def _run_cells_in_pool(tasks: list[dict[str, Any]], pool: RunPool) -> list[dict[str, Any]]:
    """The row of every cell, measured by ``pool``.

    A cell a worker did not deliver runs here. It writes the same paths, so
    it replaces whatever a lost worker left behind.
    """
    rows: list[dict[str, Any]] = []
    for pending in pool.start([_CellRun(task) for task in tasks]):
        try:
            rows.append(pending.outcome())
        except Exception as exc:  # except-kind: loop-survival - becomes a failed row
            rows.append(_escaped_cell_row(exc))
    return rows


def write_matrix_csv(output_dir: Path, rows: list[dict[str, Any]]) -> Path:
    path = output_dir / "grid_matrix.csv"
    fieldnames = [
        "symbol",
        "timeframe",
        "status",
        "backtest_id",
        "trade_data_available",
        "total_trades",
        "total_pnl",
        "total_return",
        "net_profit_pct",
        "sharpe_ratio",
        "cagr",
        "max_drawdown_pct",
        "win_rate",
        "daily_return_count",
        "grid_identity",
        # Routing-provenance markers — the shared list, same as
        # ``backtest_matrix.write_matrix_csv``.
        *ROUTING_MARKERS,
        "output",
        "error",
        *collected_columns(rows),
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fieldnames})
    return path


def _assert_native_strategy_parameters(engine: str, strategy: str, params: dict[str, Any]) -> None:
    if str(engine).strip().lower() != "native":
        return
    # Every grid cell runs with this same ``params`` dict (cells differ only by
    # symbol/timeframe — there is no per-cell parameter sweep), so checking it
    # once here refuses a trailing-stop request up front for the whole grid.
    # ``NativeAdapter.run`` repeats the check per cell as a backstop.
    parameter_errors = native_strategy_parameter_errors(strategy, params)
    if parameter_errors:
        raise ValueError("; ".join(parameter_errors))


def _summarize_grid_rows(
    summary: dict[str, Any], rows: list[dict[str, Any]], *, requested: int
) -> None:
    """Sort the cell rows into ``summary`` and fill the run counts.

    Also emits the unpinned-cell WARNING/INFO lines — an unpinned grid
    must be loud, not just countable.
    """
    rows.sort(key=lambda row: (row.get("symbol", ""), row.get("timeframe", "")))
    summary["runs"] = rows
    summary["completed_at"] = datetime.now(timezone.utc).isoformat()
    summary["requested"] = requested
    summary["ok"] = sum(1 for row in rows if row.get("status") == "ok")
    summary["failed"] = sum(1 for row in rows if row.get("status") == "failed")
    summary["skipped_existing"] = sum(1 for row in rows if row.get("status") == "skipped_existing")
    # Cells whose manifest/content pin failed mid-run and degraded to the
    # unpinned legacy path — a nonzero count means the grid ran partly
    # without the #556 pin guarantee.
    summary["pin_fallback_cells"] = sum(
        1 for row in rows if row.get("pin_fallback")
    )
    # Cells the spec could not express at all — unpinned legacy path by
    # definition (in-process cells only; failed cells report
    # status=failed already). A nonzero count means the grid published
    # "ok" rows without the #556 pin guarantee.
    summary["spec_inexpressible_cells"] = sum(
        1 for row in rows if row.get("spec_inexpressible")
    )
    # ``--subprocess`` cells never attempt the spec — unpinned by the
    # requested mode, counted separately so they cannot mask (or be
    # masked by) genuinely inexpressible in-process cells.
    summary["subprocess_unpinned_cells"] = sum(
        1 for row in rows if row.get("subprocess_unpinned")
    )
    # ``--resume`` cells whose artifact predates routing (no marker, no
    # ``job_spec`` provenance): they ran with no manifest pin and no
    # ``fills: bid_ask`` enforcement, so they count as unpinned too —
    # counted separately because the run itself was not degraded, only
    # its provenance is missing.
    summary["reused_unpinned_cells"] = sum(
        1 for row in rows if row.get("reused_unpinned")
    )
    if summary["reused_unpinned_cells"]:
        logger.warning(
            "backtest_grid: %d/%d cells were reused from pre-routing "
            "artifacts with no manifest pin and no bid_ask enforcement",
            summary["reused_unpinned_cells"],
            requested,
        )
    if summary["spec_inexpressible_cells"]:
        # An unpinned grid must be loud, not just countable.
        logger.warning(
            "backtest_grid: %d/%d in-process cells are "
            "spec-inexpressible and ran unpinned (legacy path — no "
            "manifest pin, no bid_ask enforcement)",
            summary["spec_inexpressible_cells"],
            requested,
        )
    if summary["subprocess_unpinned_cells"]:
        logger.info(
            "backtest_grid: %d/%d cells ran via --subprocess without a "
            "manifest pin (requested mode — no pin, no bid_ask enforcement)",
            summary["subprocess_unpinned_cells"],
            requested,
        )


@ohlcv_store.frames_kept()
def run_backtest_grid(
    *,
    strategy: str,
    symbols: list[str] | None = None,
    timeframes: list[str] | None = None,
    start: str = GRID_START,
    end: str = "",
    engine: str = "native",
    capital: float = 100_000.0,
    risk_pct: float | None = 0.01,
    max_position_exposure_pct: float | None = None,
    max_leverage: float | None = None,
    intrabar_resolution: str = "open_close",
    params: dict[str, Any] | None = None,
    output_dir: Path | None = None,
    data_dir: str = "",
    max_workers: int | None = 1,
    timeout_seconds: int = 1800,
    skip_existing: bool = False,
    use_subprocess: bool = False,
    save_sqlite: bool = True,
    keep_indicators: bool = False,
    max_position_pct: float | None = None,
    rules: RuleSetInput = None,
    load_result: CellResultLoader | None = None,
    equity_resolution: str = "daily",
    use_processes: bool = False,
    pool: RunPool | None = None,
) -> dict[str, Any]:
    """Run one strategy across every symbol/timeframe combination.

    Sizing semantics (Cleanup 16-E): ``risk_pct`` is the maximum loss per
    trade; ``max_position_exposure_pct`` caps the notional of ONE position as
    a fraction of equity. ``max_position_pct`` is a deprecated alias of
    ``max_position_exposure_pct``.

    ``rules`` (#431) is the per-run rule set every cell applies — on the
    job-spec route, the legacy direct route and the ``--subprocess`` route
    (``runner.cli run --rules``) alike — and it is part of every cell's
    identity. An engine that cannot apply it refuses the whole grid up
    front rather than failing (or, worse, silently ignoring it in) each cell.

    ``load_result`` makes every cell take its result from that callable
    instead of an engine run: ``scripts/dispatch_backtest_grid.py`` collects a
    grid that ran on GitHub Actions this way (#651). The cell gets the identity
    of this checkout's code and data, so the callable must return only results
    it has verified against both.

    ``use_processes`` runs the cells in worker processes instead of threads,
    which take turns on one core. Rows and artifacts are the same
    (``runner.window_workers``). ``max_workers`` is then the number of cells at
    the same time, ``None`` for as many as the machine has room for. The matrix
    hands every strategy's grid the same ``pool``, which replaces both.
    """
    refuse_loader_in_subprocess(load_result, use_subprocess)
    check_equity_resolution(equity_resolution)
    refuse_unusable_processes(use_processes, load_result, use_subprocess)
    max_position_exposure_pct = resolve_legacy_max_position_kwarg(
        max_position_exposure_pct,
        max_position_pct,
        caller="run_backtest_grid",
    )

    normalized_symbols = [normalize_symbol(symbol) for symbol in (symbols or GRID_SYMBOLS)]
    normalized_timeframes = [normalize_timeframe_value(tf) for tf in (timeframes or GRID_TIMEFRAMES)]
    if not normalized_symbols:
        raise ValueError("At least one symbol is required")
    if not normalized_timeframes:
        raise ValueError("At least one timeframe is required")

    output_dir = output_dir or DEFAULT_OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    # Before the first cell: the identity compares the modules a cell ran with
    # the files on disk (#848).
    loaded_code.install()
    params = dict(params or {})
    # #130: an engine outside the slippage scope must refuse a declared
    # model up front rather than run every cell gross while the user
    # believes slippage was applied.
    assert_slippage_supported(engine, params)
    _assert_native_strategy_parameters(engine, strategy, params)
    rule_set = normalize_rule_set(rules)
    if rule_set is not None:
        check_engine_applies_rules(get_engine(engine), rule_set, engine_label=engine)

    summary: dict[str, Any] = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "strategy": strategy,
        "symbols": normalized_symbols,
        "timeframes": normalized_timeframes,
        "start": start,
        "end": end,
        "engine": engine,
        "capital": capital,
        "risk_pct": risk_pct,
        "max_position_exposure_pct": max_position_exposure_pct,
        "max_leverage": max_leverage,
        "intrabar_resolution": intrabar_resolution,
        "params": params,
        "output_dir": str(output_dir),
        "data_dir": data_dir,
        "max_workers": max_workers,
        "skip_existing": skip_existing,
        "use_subprocess": use_subprocess,
        "save_sqlite": save_sqlite,
        # Only a ruled grid grows the key: a rule-free summary stays as it was.
        **({"rules": canonical_rule_set(rule_set)} if rule_set is not None else {}),
        "runs": [],
    }

    tasks = [
        {
            "strategy": strategy,
            "symbol": symbol,
            "timeframe": timeframe,
            "start": start,
            "end": end,
            "engine": engine,
            "capital": capital,
            "risk_pct": risk_pct,
            "max_position_exposure_pct": max_position_exposure_pct,
            "max_leverage": max_leverage,
            "intrabar_resolution": intrabar_resolution,
            "params": params,
            "output_dir": output_dir,
            "data_dir": data_dir,
            "timeout_seconds": timeout_seconds,
            "skip_existing": skip_existing,
            "use_subprocess": use_subprocess,
            "save_sqlite": save_sqlite,
            "keep_indicators": keep_indicators,
            "equity_resolution": equity_resolution,
            "rules": rule_set,
            "load_result": load_result,
        }
        for symbol in normalized_symbols
        for timeframe in normalized_timeframes
    ]

    rows: list[dict[str, Any]] = []
    # C3: validated fan-out — unvalidated max_workers (0/negative/huge)
    # either silently serialized or exploded thread counts; one escaping
    # cell exception no longer aborts the whole grid.
    workers = grid_cells_at_once(max_workers, use_processes)
    summary["max_workers"] = workers
    if pool is not None:
        rows = _run_cells_in_pool(tasks, pool)
    elif workers > 1 and use_processes:
        with open_pool(workers, len(tasks)) as own_pool:
            rows = _run_cells_in_pool(tasks, own_pool)
    elif workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(run_one_backtest, **task) for task in tasks]
            for future in as_completed(futures):
                try:
                    rows.append(future.result())
                except Exception as exc:  # except-kind: loop-survival - becomes a failed row
                    rows.append(_escaped_cell_row(exc))
    else:
        rows = [run_one_backtest(**task) for task in tasks]

    _summarize_grid_rows(summary, rows, requested=len(tasks))
    summary["matrix_csv"] = str(write_matrix_csv(output_dir, rows))

    summary_path = output_dir / "grid_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a strategy backtest grid")
    parser.add_argument("--strategy", "-s", required=True, help="Path to strategy file")
    parser.add_argument("--symbols", default=",".join(GRID_SYMBOLS), help="Comma-separated symbols")
    parser.add_argument("--timeframes", default=",".join(GRID_TIMEFRAMES), help="Comma-separated timeframes")
    parser.add_argument("--start", default=GRID_START, help="Start date, default 2020-01-01")
    parser.add_argument("--end", default="", help="End date, empty lets runner.cli auto-detect")
    parser.add_argument("--engine", default="native", help="Backtest engine")
    parser.add_argument("--capital", type=float, default=100_000.0, help="Initial capital")
    parser.add_argument("--risk-pct", type=float, default=0.01, help="Risk per trade, e.g. 0.01")
    # Sizing flags (Cleanup 16-E semantics): the canonical
    # --max-position-exposure-pct plus its deprecated alias
    # --max-position-pct. Both spellings map onto the canonical
    # max_position_exposure_pct keyword inside run_backtest_grid(); the alias
    # emits a DeprecationWarning there, and passing both spellings is rejected.
    parser.add_argument(
        "--max-position-exposure-pct",
        dest="max_position_exposure_pct",
        type=float,
        default=None,
        help="Max notional of ONE position / equity (e.g. 1.0 = 100%%)",
    )
    parser.add_argument(
        "--max-position-pct",
        dest="legacy_max_position_pct",
        type=float,
        default=None,
        help="Deprecated alias of --max-position-exposure-pct",
    )
    parser.add_argument("--max-leverage", type=float, default=None)
    parser.add_argument("--intrabar-resolution", default="open_close")
    parser.add_argument("--params", default="", help='Strategy params JSON, e.g. \'{"fast": 10}\'')
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--data-dir", default="", help="Override data directory")
    parser.add_argument("--max-workers", type=int, default=None, help=MAX_WORKERS_ARG_HELP)
    parser.add_argument("--timeout-seconds", type=int, default=1800, help="Timeout per cell")
    parser.add_argument("--resume", action="store_true", help="Skip cells with existing output JSON")
    parser.add_argument("--subprocess", action="store_true", help="Run each grid cell via runner.cli subprocess instead of in-process")
    parser.add_argument("--skip-sqlite", action="store_true", help="Do not persist grid cells to SQLite")
    parser.add_argument("--rules", default="", help=RULES_ARG_HELP)
    return parser


def run_options(args: argparse.Namespace) -> dict[str, Any]:
    """The ``run_backtest_grid`` arguments the CLI flags ask for."""
    return dict(
        strategy=args.strategy,
        symbols=parse_csv_list(args.symbols),
        timeframes=parse_csv_list(args.timeframes),
        start=args.start,
        end=args.end,
        engine=args.engine,
        capital=args.capital,
        risk_pct=args.risk_pct,
        # The alias flag stores under legacy_max_position_pct and is folded
        # onto the canonical keyword by run_backtest_grid()'s shared resolver
        # (DeprecationWarning + rejection of a double spelling).
        max_position_exposure_pct=args.max_position_exposure_pct,
        max_position_pct=getattr(args, "legacy_max_position_pct", None),
        max_leverage=args.max_leverage,
        intrabar_resolution=args.intrabar_resolution,
        params=parse_params(args.params),
        output_dir=args.output_dir,
        data_dir=args.data_dir,
        max_workers=args.max_workers,
        timeout_seconds=args.timeout_seconds,
        skip_existing=args.resume,
        use_subprocess=args.subprocess,
        save_sqlite=not args.skip_sqlite,
        rules=parse_rules_arg(args.rules),
    )


def main() -> None:
    args = build_parser().parse_args()
    ensure_log_dir()

    summary = run_backtest_grid(**run_options(args), use_processes=not args.subprocess)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    # Not this copy of the module: a worker process loads the runs it is handed
    # by their module's name, which here would be ``__main__``.
    from runner.backtest_grid import main as run_main

    run_main()

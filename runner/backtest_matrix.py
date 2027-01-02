#!/usr/bin/env python3
"""Run the backtest grid matrix across every market-data strategy.

This module wraps ``runner.backtest_grid.run_backtest_grid`` and produces:
- ``matrix_summary.json``: all strategy/cell results
- ``matrix_matrix.csv``: one row per strategy × symbol × timeframe cell
- ``matrix_daily_equity.csv``: daily equity and daily returns for every OK or reused cell

The daily equity file is intended for downstream portfolio allocation / BayesOpt:
each row is a strategy cell at a calendar date with equity and pct return.

It also hosts the legacy single-strategy quick grid (``run_strategy_grid``),
which persists its matrix to SQLite for portfolio optimizer consumption.
``runner/backtest_grid.py`` remains the canonical grid execution engine; this
module is the multi-strategy orchestration/aggregation wrapper over it.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from uuid import uuid4

from runner.approval_gate import require_generated_strategy_approval
from runner.backtest_grid import (
    GRID_SYMBOLS,
    GRID_TIMEFRAMES,
    CellResultLoader,
    _derive_net_profit_pct,
    _validate_max_workers,
    build_run_id,
    get_engine,
    normalize_symbol,
    normalize_timeframe_value,
    parse_csv_list,
    parse_params,
    refuse_loader_in_subprocess,
    refuse_unusable_processes,
    run_backtest_grid,
    wants_processes,
)
from runner.daily_equity import check_equity_resolution
from runner.engines.base import (
    resolve_legacy_max_position_kwarg,
    resolve_strategy_parameters,
)
from runner.engines.rules import (
    RULES_ARG_HELP,
    BacktestRuleSet,
    RuleSetInput,
    canonical_rule_set,
    normalize_rule_set,
    parse_rules_arg,
)
from runner.job import ManifestMismatchError
from runner.job_grid import (
    ROUTING_MARKERS,
    cell_stats,
    collected_columns,
    legacy_cell_stats,
    log_pin_fallback,
    probe_cell_job_spec,
    run_cell_job,
)
from runner.run_request import (
    EngineRunRequest,
    build_backtest_config,
    check_engine_applies_rules,
)
from runner.slippage import assert_slippage_supported
from runner.window_workers import MAX_WORKERS_ARG_HELP, RunPool, open_pool, workers_arg
from shared.backtest_store import save_grid_result
from shared.constants import DATA_DIR
from shared.logging import ensure_log_dir, get_logger
from shared.strategy_registry import (
    StrategyEntry,
    find_strategy_entry,
    iter_strategy_files,
    load_strategy_meta,
    strategy_documentation_path,
    strategy_relative_file,
    strategy_slug_for_path,
)

logger = get_logger("runner.matrix")

MATRIX_OUTPUT_DIR = DATA_DIR / "backtests" / "matrix_runner"
GRID_RESULTS_DIR = DATA_DIR / "grid_results"


def load_grid_results(limit: int = 100) -> list[dict[str, Any]]:
    """Load persisted grid results from SQLite (patch seam for tests)."""
    from shared.backtest_store import get_grid_results

    return get_grid_results(limit=limit)


def run_strategy_grid(
    strategy_slug: str,
    symbols: list[str],
    timeframes: list[str],
    start: str,
    end: str,
    engine_name: str = "native",
    capital: float = 100_000.0,
    risk_per_trade_pct: float = 0.01,
    progress_callback: Callable[[float, str], None] | None = None,
) -> dict[str, Any]:
    """Run a strategy across all symbol/timeframe combinations.

    Returns a grid matrix showing which combinations work best.
    """
    entry = find_strategy_entry(strategy_slug)
    if entry is None:
        return {"status": "error", "message": f"Strategy {strategy_slug} not found"}

    require_generated_strategy_approval(str(entry.file_path))
    engine = get_engine(engine_name)
    results_matrix: dict[str, dict[str, dict[str, Any]]] = {sym: {} for sym in symbols}

    total_runs = len(symbols) * len(timeframes)
    completed = 0

    for symbol in symbols:
        for timeframe in timeframes:
            completed += 1
            progress = completed / total_runs * 100
            msg = f"{symbol}/{timeframe}"
            if progress_callback:
                progress_callback(progress, msg)

            # Try to run backtest
            pin_fallback = False
            spec_inexpressible = False
            spec_inexpressible_reason = ""
            try:
                # Expressible cells run through the job-spec entry point
                # (#556); inexpressible ones keep the direct engine path,
                # with the probe's reason recorded next to the marker.
                spec, inexpressible_reason = probe_cell_job_spec(
                    engine_name=engine_name,
                    strategy=strategy_slug,
                    symbol=symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    capital=capital,
                    risk_per_trade_pct=risk_per_trade_pct,
                )
                job_result = None
                spec_inexpressible = spec is None
                spec_inexpressible_reason = inexpressible_reason or ""
                if spec is not None:
                    try:
                        job_result = run_cell_job(spec, data_root=DATA_DIR)
                    except ManifestMismatchError as exc:
                        # A concurrent data refresh rewrote the manifest
                        # between the spec pin and run_job's re-verify —
                        # same fallback as ``backtest_grid``: the unpinned
                        # legacy path below. Log it at WARNING: the cell
                        # record cannot distinguish pinned from unpinned,
                        # so a degraded pin must be loud.
                        log_pin_fallback(logger, "Matrix", symbol, timeframe, exc)
                        job_result = None
                        pin_fallback = True
                if job_result is not None:
                    stats = cell_stats(job_result)
                else:
                    # Shared request->config builder (#556);
                    # ``signal_exit_fill`` stays unset so the builder
                    # applies the engine's declared default — next_open on
                    # native, the only engine since #318 — same as the
                    # inline construction did.
                    config = build_backtest_config(
                        EngineRunRequest(
                            engine_name=engine_name,
                            strategy_name=strategy_slug,
                            symbols=(symbol,),
                            timeframe=timeframe,
                            start_date=start,
                            end_date=end,
                            initial_capital=capital,
                            risk_per_trade_pct=risk_per_trade_pct,
                            # The parameter resolution the grid runners
                            # have always used — STRATEGY_META.parameters
                            # defaults merged under the (empty) cell
                            # params — which ``probe_cell_job_spec``
                            # reproduces for a routed cell (raw params
                            # forwarded, ``modeling_resolution`` pinned to
                            # the historical ``"main_timeframe"``), so
                            # routed and legacy cells hand the engine
                            # identical parameters.
                            parameters=resolve_strategy_parameters(
                                entry.file_path, {}
                            ),
                        ),
                        engine=engine,
                    )
                    result = engine.run(config, str(entry.file_path))
                    stats = legacy_cell_stats(
                        result,
                        data_root=DATA_DIR,
                        symbol=symbol,
                        timeframe=timeframe,
                        start=start,
                        end=end,
                    )

                # C3: None-preserving reads — a missing metric stays None
                # (missing data), never a fabricated 0.0 that outranks real
                # losers. The sharpe key is read under both spellings
                # ('sharpe' and the canonical 'sharpe_ratio'); net_profit_pct
                # is DERIVED from total_return (F40, same as backtest_grid),
                # never read raw.
                def _num_or_none(*keys: str) -> float | None:
                    for key in keys:
                        value = stats.get(key)  # noqa: B023 - helper is only called within this iteration
                        if value is None:
                            continue
                        try:
                            return float(value)
                        except (TypeError, ValueError):
                            continue
                    return None

                cell = {
                    "status": "success",
                    "sharpe": _num_or_none("sharpe", "sharpe_ratio"),
                    "cagr": _num_or_none("cagr"),
                    "max_drawdown_pct": _num_or_none("max_drawdown_pct"),
                    "win_rate": _num_or_none("win_rate"),
                    "total_trades": _num_or_none("total_trades"),
                    "net_profit_pct": _derive_net_profit_pct(stats.get("total_return")),
                    "stats": stats,
                }
                # Marks the DEGRADED case only: a spec was built and its
                # pin failed mid-run, so this cell ran unpinned.
                # Never-expressible cells carry no marker.
                if pin_fallback:
                    cell["pin_fallback"] = True
                # Routing provenance: the spec could not express this
                # cell at all, so it ran unpinned by definition.
                # Mutually exclusive with ``pin_fallback``. The reason
                # (store fault vs data shape vs non-native engine) is
                # recorded next to the marker.
                if spec_inexpressible:
                    cell["spec_inexpressible"] = True
                    if spec_inexpressible_reason:
                        cell["spec_inexpressible_reason"] = (
                            spec_inexpressible_reason
                        )
                results_matrix[symbol][timeframe] = cell
            except Exception as e:  # except-kind: loop-survival - error recorded in output
                logger.exception("Matrix cell failed: %s/%s", symbol, timeframe)
                error_cell: dict[str, Any] = {
                    "status": "error",
                    "error": str(e),
                }
                # Keep the routing markers on error rows too — a degraded
                # or inexpressible cell that then fails must still count
                # as unpinned.
                if pin_fallback:
                    error_cell["pin_fallback"] = True
                if spec_inexpressible:
                    error_cell["spec_inexpressible"] = True
                    if spec_inexpressible_reason:
                        error_cell["spec_inexpressible_reason"] = (
                            spec_inexpressible_reason
                        )
                results_matrix[symbol][timeframe] = error_cell

    inexpressible = sum(
        1
        for cells in results_matrix.values()
        for cell in cells.values()
        if cell.get("spec_inexpressible")
    )
    if inexpressible:
        # An unpinned grid must be loud, not just countable: these cells
        # published "ok" rows with no manifest pin and no bid_ask
        # enforcement — by design for inexpressible engines/datasets,
        # degraded when the cause is unpinnable data.
        logger.warning(
            "backtest_matrix: %d/%d cells are spec-inexpressible and ran "
            "unpinned (legacy path — no manifest pin, no bid_ask "
            "enforcement)",
            inexpressible,
            len(symbols) * len(timeframes),
        )

    # Save grid results
    GRID_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    # Use microseconds + UUID to avoid collisions in parallel runs
    grid_id = f"grid_{strategy_slug}_{now.strftime('%Y%m%d_%H%M%S_%f')}_{uuid4().hex[:8]}"
    output_path = GRID_RESULTS_DIR / f"{grid_id}.json"

    payload = {
        "id": grid_id,
        "strategy": strategy_slug,
        "created_at": now.isoformat(),
        "symbols": symbols,
        "timeframes": timeframes,
        "results": results_matrix,
        "engine": engine_name,
        # Cells whose manifest/content pin failed mid-run and degraded to
        # the unpinned legacy path — a nonzero count means the grid ran
        # partly without the #556 pin guarantee.
        "pin_fallback_cells": sum(
            1
            for cells in results_matrix.values()
            for cell in cells.values()
            if cell.get("pin_fallback")
        ),
        # Cells the spec could not express at all — they ran the
        # unpinned legacy path by definition; a nonzero count means the
        # grid published "ok" rows without the #556 pin guarantee.
        "spec_inexpressible_cells": sum(
            1
            for cells in results_matrix.values()
            for cell in cells.values()
            if cell.get("spec_inexpressible")
        ),
    }

    output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Also save to SQLite
    save_grid_result(
        grid_id=grid_id,
        strategy=strategy_slug,
        symbols=symbols,
        timeframes=timeframes,
        results=results_matrix,
        engine=engine_name,
    )

    return payload


def _strategy_matches(entry, identifiers: Iterable[str] | None) -> bool:
    if not identifiers:
        return True
    needles = {_identifier_key(item) for item in identifiers if item}
    if not needles:
        return True
    aliases = {
        entry.slug,
        entry.relative_file,
        entry.file_path.name,
        entry.file_path.stem,
        entry.display_name,
    }
    return {_identifier_key(alias) for alias in aliases} & needles


def _identifier_key(value: str) -> str:
    return " ".join(ch.lower() if ch.isalnum() else " " for ch in str(value))


def _field(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.10g}"
    return value


def _load_daily_rows(
    path: Path, *, strategy: str, symbol: str, timeframe: str
) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    returns = payload.get("stats", {}).get("daily_returns", [])
    if not isinstance(returns, list):
        return []
    run_id = build_run_id(str(Path(strategy)), symbol, timeframe)
    rows: list[dict[str, Any]] = []
    for row in returns:
        if not isinstance(row, dict):
            continue
        rows.append(
            {
                "strategy": strategy,
                "symbol": symbol,
                "timeframe": timeframe,
                "run_id": run_id,
                "time": row.get("date", row.get("time", "")),
                "equity": row.get("equity", ""),
                "daily_return": row.get("return", ""),
            }
        )
    return rows


def _run_strategy_matrix_cell(
    *,
    entry: StrategyEntry,
    normalized_symbols: list[str],
    normalized_timeframes: list[str],
    start: str,
    end: str,
    engine: str,
    capital: float,
    risk_pct: float | None,
    max_position_exposure_pct: float | None,
    max_leverage: float | None,
    intrabar_resolution: str,
    params: dict[str, Any],
    output_dir: Path,
    data_dir: str,
    max_workers: int,
    timeout_seconds: int,
    skip_existing: bool,
    use_subprocess: bool,
    save_sqlite: bool,
    keep_indicators: bool,
    rules: BacktestRuleSet | None = None,
    load_result: CellResultLoader | None = None,
    equity_resolution: str = "daily",
    pool: RunPool | None = None,
) -> dict[str, Any]:
    strategy_engine = engine or entry.engine
    require_generated_strategy_approval(str(entry.file_path))
    strategy_output_dir = output_dir / entry.slug
    strategy_output_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Running matrix strategy=%s engine=%s", entry.slug, strategy_engine)
    summary = run_backtest_grid(
        strategy=str(entry.file_path),
        symbols=normalized_symbols,
        timeframes=normalized_timeframes,
        start=start,
        end=end,
        engine=strategy_engine,
        capital=capital,
        risk_pct=risk_pct,
        max_position_exposure_pct=max_position_exposure_pct,
        max_leverage=max_leverage,
        intrabar_resolution=intrabar_resolution,
        params=params,
        output_dir=strategy_output_dir,
        data_dir=data_dir,
        max_workers=max_workers,
        pool=pool,
        timeout_seconds=timeout_seconds,
        skip_existing=skip_existing,
        use_subprocess=use_subprocess,
        save_sqlite=save_sqlite,
        keep_indicators=keep_indicators,
        rules=rules,
        load_result=load_result,
        equity_resolution=equity_resolution,
    )
    (strategy_output_dir / "grid_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    rows: list[dict[str, Any]] = []
    daily_rows: list[dict[str, Any]] = []
    for row in summary.get("runs", []):
        enriched = {"strategy": entry.slug, "strategy_name": entry.display_name, **row}
        if enriched.get("backtest_id"):
            enriched["backtest_url"] = f"/backtests/{enriched['backtest_id']}"
            enriched["trades_url"] = f"/api/backtest/{enriched['backtest_id']}/trades"
        enriched["matrix_node_id"] = (
            f"{entry.slug}:{enriched.get('symbol', '')}:{enriched.get('timeframe', '')}"
        )
        rows.append(enriched)
        # A reused cell has the same daily series as one computed now; without it
        # a resumed matrix hands the sleeve allocator an incomplete file.
        if row.get("status") in {"ok", "skipped_existing"} and row.get("output"):
            daily_rows.extend(
                _load_daily_rows(
                    Path(str(row["output"])),
                    strategy=entry.slug,
                    symbol=str(row.get("symbol", "")),
                    timeframe=str(row.get("timeframe", "")),
                )
            )
    return {
        "summary": summary,
        "rows": rows,
        "daily_rows": daily_rows,
    }


def write_matrix_csv(output_dir: Path, rows: list[dict[str, Any]]) -> Path:
    path = output_dir / "matrix_matrix.csv"
    fieldnames = [
        "strategy",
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
        "output",
        "error",
        # Routing-provenance markers — the shared list, so a marker added
        # to ``ROUTING_MARKERS`` lands here (and in
        # ``_reuse_existing_cell_result``) instead of being dropped
        # silently.
        *ROUTING_MARKERS,
        *collected_columns(rows),
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _field(row.get(key)) for key in fieldnames})
    return path


def write_daily_equity_csv(output_dir: Path, rows: list[dict[str, Any]]) -> Path:
    path = output_dir / "matrix_daily_equity.csv"
    fieldnames = ["strategy", "symbol", "timeframe", "run_id", "time", "equity", "daily_return"]
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _field(row.get(key)) for key in fieldnames})
    return path


def _safe_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def build_strategy_overview(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_strategy: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        strategy = str(row.get("strategy") or "unknown")
        by_strategy.setdefault(strategy, []).append(row)

    overview: list[dict[str, Any]] = []
    for strategy, strategy_rows in by_strategy.items():
        # A cell reused by a resumed run carries the same measured stats as one
        # computed now, so both are ranked.
        measured_rows = [
            row for row in strategy_rows if row.get("status") in {"ok", "skipped_existing"}
        ]
        sharpe_values = [_safe_float(row.get("sharpe_ratio")) for row in measured_rows]
        sharpe_values = [value for value in sharpe_values if value is not None]
        trade_values = [_safe_float(row.get("total_trades")) for row in measured_rows]
        trade_values = [int(value) for value in trade_values if value is not None]
        return_values = [_safe_float(row.get("net_profit_pct")) for row in measured_rows]
        return_values = [value for value in return_values if value is not None]
        ranked_rows = [
            row for row in measured_rows if _safe_float(row.get("sharpe_ratio")) is not None
        ]
        # Without a measured Sharpe no cell is the best one.
        best_row = max(
            ranked_rows, key=lambda row: float(row["sharpe_ratio"]), default=None
        )
        # C3: no cross-capital aggregation — total_pnl summed across
        # different capitals and arithmetic avg_sharpe over incomparable
        # cells ranked overfit noise as signal. The overview reports
        # per-cell bests (Sharpe is scale-free, hence comparable) plus
        # counts; any cross-cell aggregation must normalize capital first.
        overview.append(
            {
                "strategy": strategy,
                "strategy_name": measured_rows[0].get("strategy_name")
                if measured_rows
                else strategy_rows[0].get("strategy_name"),
                "ok_cells": sum(1 for row in strategy_rows if row.get("status") == "ok"),
                "failed_cells": sum(1 for row in strategy_rows if row.get("status") == "failed"),
                "skipped_existing_cells": sum(
                    1 for row in strategy_rows if row.get("status") == "skipped_existing"
                ),
                "total_trades": sum(trade_values),
                "best_sharpe": max(sharpe_values) if sharpe_values else None,
                "best_net_profit_pct": max(return_values) if return_values else None,
                "best_symbol": best_row.get("symbol") if best_row else None,
                "best_timeframe": best_row.get("timeframe") if best_row else None,
                "best_run_id": best_row.get("run_id") if best_row else None,
            }
        )
    overview.sort(
        key=lambda row: (
            float("-inf") if row["best_sharpe"] is None else row["best_sharpe"]
        ),
        reverse=True,
    )
    return overview


def run_backtest_matrix(
    *,
    strategy_identifiers: list[str] | None = None,
    symbols: list[str] | None = None,
    timeframes: list[str] | None = None,
    start: str = "2020-01-01",
    end: str = "",
    engine: str = "",
    capital: float = 100_000.0,
    risk_pct: float | None = 0.01,
    max_position_exposure_pct: float | None = None,
    max_leverage: float | None = None,
    intrabar_resolution: str = "open_close",
    params: dict[str, Any] | None = None,
    output_dir: Path | None = None,
    data_dir: str = "",
    max_workers: int = 1,
    strategy_workers: int | None = None,
    worker_budget: int | None = None,
    timeout_seconds: int = 1800,
    skip_existing: bool = False,
    use_subprocess: bool = False,
    save_sqlite: bool = True,
    keep_indicators: bool = False,
    strategies_dir: Path = Path("strategies"),
    max_position_pct: float | None = None,
    rules: RuleSetInput = None,
    load_result: CellResultLoader | None = None,
    equity_resolution: str = "daily",
    use_processes: bool = False,
) -> dict[str, Any]:
    """Run every selected strategy over the symbol/timeframe grid.

    Sizing semantics (Cleanup 16-E): ``risk_pct`` is the maximum loss per
    trade; ``max_position_exposure_pct`` caps the notional of ONE position as
    a fraction of equity. ``max_position_pct`` is a deprecated alias of
    ``max_position_exposure_pct``.

    ``rules`` (#431) is handed to every strategy's
    :func:`runner.backtest_grid.run_backtest_grid`; every strategy's engine
    must apply it — checked for all of them before any cell runs.
    ``load_result`` is handed on too: see ``run_backtest_grid``.

    ``use_processes`` runs the cells of all strategies in one pool of worker
    processes. ``max_workers`` is then the number of cells at the same time in
    the WHOLE matrix.
    """
    refuse_loader_in_subprocess(load_result, use_subprocess)
    refuse_unusable_processes(use_processes, load_result, use_subprocess)
    if use_processes:
        max_workers = _validate_max_workers(max_workers)
    check_equity_resolution(equity_resolution)
    rule_set = normalize_rule_set(rules)
    max_position_exposure_pct = resolve_legacy_max_position_kwarg(
        max_position_exposure_pct,
        max_position_pct,
        caller="run_backtest_matrix",
    )

    output_dir = output_dir or MATRIX_OUTPUT_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    normalized_symbols = [normalize_symbol(symbol) for symbol in (symbols or GRID_SYMBOLS)]
    normalized_timeframes = [
        normalize_timeframe_value(tf) for tf in (timeframes or GRID_TIMEFRAMES)
    ]
    params = dict(params or {})

    skipped_strategies: list[dict[str, Any]] = []
    entries: list[StrategyEntry] = []
    for path in iter_strategy_files(strategies_dir):
        slug = strategy_slug_for_path(path, strategies_dir)
        probe = StrategyEntry(
            slug=slug,
            file_path=path,
            relative_file=strategy_relative_file(path, strategies_dir),
            directory=path.parent,
            documentation_path=None,
            meta={},
        )
        if not _strategy_matches(probe, strategy_identifiers):
            continue
        try:
            meta = load_strategy_meta(path, strategies_dir)
        except Exception as exc:  # except-kind: loop-survival - meta failure recorded as skipped
            skipped_strategies.append(
                {"strategy": slug, "status": "skipped_unavailable", "error": str(exc)}
            )
            continue
        entries.append(
            StrategyEntry(
                slug=slug,
                file_path=path,
                relative_file=strategy_relative_file(path, strategies_dir),
                directory=path.parent,
                documentation_path=strategy_documentation_path(path, strategies_dir),
                meta=meta,
            )
        )
    if not entries:
        raise ValueError("No matching strategies found")

    # #130: fail fast when a declared slippage model cannot be honoured —
    # each strategy may resolve to a different engine (``--engine`` empty
    # means the strategy's own detected engine), and run_backtest_grid
    # repeats the check per strategy as a second line of defence.
    for entry in entries:
        assert_slippage_supported(engine or entry.engine, params)
        # #431: same fail-fast for a rule set — a strategy whose engine
        # cannot apply it must refuse the matrix, not run rule-free.
        if rule_set is not None:
            check_engine_applies_rules(
                get_engine(engine or entry.engine),
                rule_set,
                engine_label=engine or entry.engine,
            )

    all_rows: list[dict[str, Any]] = []
    all_daily_rows: list[dict[str, Any]] = []
    strategy_summaries: list[dict[str, Any]] = []
    started_at = datetime.now(timezone.utc).isoformat()

    # With worker processes a strategy's thread only waits for its cells. As many
    # threads as cells at once keep the pool busy when every strategy has one cell.
    strategy_worker_count = strategy_workers or min(
        len(entries), max_workers if use_processes else max(1, os.cpu_count() or 1)
    )
    strategy_worker_count = max(1, min(strategy_worker_count, len(entries)))

    # The two pools multiply. Each of the `strategy_worker_count` outer tasks
    # calls run_backtest_grid, which builds its own pool of `max_workers`
    # threads, and every one of those threads can hold several pandas frames. Both
    # numbers are independently bounded and nothing related them, so
    # `--max-workers 8` with four strategies asked for 32 concurrent workers on a
    # 4-core host. That is the multiplication: it is a property of the request,
    # not of any one worker, so it is bounded here, once, in the parent.
    #
    # A previous attempt at this guarded inside each worker instead. That is both
    # more expensive and less reliable -- it is per-worker rather than per-run --
    # and its tests were heavy enough to OOM-kill the host twice, so the work was
    # discarded. This is O(1) arithmetic and spawns nothing.
    # With a single strategy there is no second pool, so there is nothing to
    # multiply and the request is honoured as given -- clamping it here would be a
    # behaviour change nobody asked for, on a run that was never at risk.
    worker_budget = max(1, worker_budget if worker_budget is not None else (os.cpu_count() or 1))
    per_strategy_workers = max_workers
    if strategy_worker_count > 1 and not use_processes:
        per_strategy_workers = max(1, min(max_workers, worker_budget // strategy_worker_count))
    if per_strategy_workers < max_workers:
        logger.info(
            "Reducing per-strategy workers %d -> %d so the total stays within the "
            "budget of %d (%d strategies x %d workers would be %d)",
            max_workers,
            per_strategy_workers,
            worker_budget,
            strategy_worker_count,
            max_workers,
            strategy_worker_count * max_workers,
        )
    strategy_tasks = [
        {
            "entry": entry,
            "normalized_symbols": normalized_symbols,
            "normalized_timeframes": normalized_timeframes,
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
            "max_workers": per_strategy_workers,
            "timeout_seconds": timeout_seconds,
            "skip_existing": skip_existing,
            "use_subprocess": use_subprocess,
            "save_sqlite": save_sqlite,
            "keep_indicators": keep_indicators,
            "equity_resolution": equity_resolution,
            "rules": rule_set,
            "load_result": load_result,
        }
        for entry in entries
    ]

    def handle_strategy_result(entry: StrategyEntry, result: dict[str, Any]) -> None:
        strategy_summaries.append(result["summary"])
        all_rows.extend(result["rows"])
        all_daily_rows.extend(result["daily_rows"])

    def run_strategies(pool: RunPool | None) -> None:
        if strategy_worker_count > 1:
            with ThreadPoolExecutor(max_workers=strategy_worker_count) as executor:
                futures = {
                    executor.submit(_run_strategy_matrix_cell, pool=pool, **task): task["entry"]
                    for task in strategy_tasks
                }
                for future in as_completed(futures):
                    entry = futures[future]
                    try:
                        handle_strategy_result(entry, future.result())
                    except Exception as exc:  # except-kind: loop-survival - logged; failed row
                        logger.exception("Matrix strategy failed: %s", entry.slug)
                        all_rows.append(
                            {
                                "strategy": entry.slug,
                                "strategy_name": entry.display_name,
                                "symbol": "",
                                "timeframe": "",
                                "status": "failed",
                                "error": str(exc),
                            }
                        )
        else:
            for task in strategy_tasks:
                entry = task["entry"]
                assert isinstance(entry, StrategyEntry)
                try:
                    handle_strategy_result(entry, _run_strategy_matrix_cell(pool=pool, **task))
                except Exception as exc:  # except-kind: loop-survival - logged; failed row
                    logger.exception("Matrix strategy failed: %s", entry.slug)
                    all_rows.append(
                        {
                            "strategy": entry.slug,
                            "strategy_name": entry.display_name,
                            "symbol": "",
                            "timeframe": "",
                            "status": "failed",
                            "error": str(exc),
                        }
                    )

    cells = len(entries) * len(normalized_symbols) * len(normalized_timeframes)
    with open_pool(max_workers, cells) if use_processes else nullcontext() as shared_pool:
        run_strategies(shared_pool)

    all_rows.sort(
        key=lambda row: (row.get("strategy", ""), row.get("symbol", ""), row.get("timeframe", ""))
    )
    all_daily_rows.sort(
        key=lambda row: (
            row.get("strategy", ""),
            row.get("symbol", ""),
            row.get("timeframe", ""),
            row.get("time", ""),
        )
    )
    matrix_csv = write_matrix_csv(output_dir, all_rows)
    daily_csv = write_daily_equity_csv(output_dir, all_daily_rows)

    # Routing-provenance marker counts, derived from ``ROUTING_MARKERS``
    # so EVERY marker the per-strategy ``grid_summary.json`` files count
    # (``<marker>_cells`` there) lands at the top level too — a marker
    # added to the shared list cannot be dropped silently here again,
    # and a resumed matrix of pre-routing artifacts cannot report zero
    # unpinned cells in the file people actually read.
    routing_marker_counts = {
        f"{marker}_cells": sum(1 for row in all_rows if row.get(marker))
        for marker in ROUTING_MARKERS
    }

    summary: dict[str, Any] = {
        "started_at": started_at,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "strategies": [entry.slug for entry in entries],
        "strategy_names": [entry.display_name for entry in entries],
        "skipped_strategies": skipped_strategies,
        "symbols": normalized_symbols,
        "timeframes": normalized_timeframes,
        "start": start,
        "end": end,
        "engine": engine or "auto",
        "capital": capital,
        "risk_pct": risk_pct,
        "max_position_exposure_pct": max_position_exposure_pct,
        "max_leverage": max_leverage,
        "intrabar_resolution": intrabar_resolution,
        "params": params,
        "output_dir": str(output_dir),
        "data_dir": data_dir,
        "max_workers": max_workers,
        "per_strategy_max_workers": per_strategy_workers,
        "worker_budget": worker_budget,
        "effective_total_workers": (
            max_workers if use_processes else strategy_worker_count * per_strategy_workers
        ),
        "strategy_workers": strategy_worker_count,
        "timeout_seconds": timeout_seconds,
        "skip_existing": skip_existing,
        "use_subprocess": use_subprocess,
        "save_sqlite": save_sqlite,
        # Only a ruled matrix grows the key: a rule-free summary is unchanged.
        **({"rules": canonical_rule_set(rule_set)} if rule_set is not None else {}),
        "requested_cells": len(entries) * len(normalized_symbols) * len(normalized_timeframes),
        "ok_cells": sum(1 for row in all_rows if row.get("status") == "ok"),
        "failed_cells": sum(1 for row in all_rows if row.get("status") == "failed"),
        "skipped_existing_cells": sum(
            1 for row in all_rows if row.get("status") == "skipped_existing"
        ),
        # ``<marker>_cells`` for every ``ROUTING_MARKERS`` entry — see
        # ``routing_marker_counts`` above. ``pin_fallback_cells`` counts
        # cells degraded to the unpinned legacy path after a mid-run pin
        # failure (``backtest_grid``'s summary reports the same); the
        # rest count cells that ran unpinned by spec refusal,
        # subprocess mode, or pre-routing reuse.
        **routing_marker_counts,
        "daily_equity_rows": len(all_daily_rows),
        "matrix_csv": str(matrix_csv),
        "daily_equity_csv": str(daily_csv),
        "strategy_overview": build_strategy_overview(all_rows),
        "runs": all_rows,
        "strategy_summaries": strategy_summaries,
    }
    summary_path = output_dir / "matrix_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run backtest grid matrix for all strategies")
    parser.add_argument(
        "--strategy",
        "-s",
        action="append",
        default=[],
        help="Strategy slug/name/path to include; repeatable. Default: all.",
    )
    parser.add_argument("--strategies-dir", type=Path, default=Path("strategies"))
    parser.add_argument("--symbols", default=",".join(GRID_SYMBOLS), help="Comma-separated symbols")
    parser.add_argument(
        "--timeframes", default=",".join(GRID_TIMEFRAMES), help="Comma-separated timeframes"
    )
    parser.add_argument("--start", default="2020-01-01", help="Start date")
    parser.add_argument("--end", default="", help="End date, empty lets runner.cli auto-detect")
    parser.add_argument(
        "--engine", default="", help="Override engine. Empty uses each strategy's detected engine."
    )
    parser.add_argument("--capital", type=float, default=100_000.0, help="Initial capital")
    parser.add_argument("--risk-pct", type=float, default=0.01, help="Risk per trade, e.g. 0.01")
    # Sizing flags (Cleanup 16-E semantics): the canonical
    # --max-position-exposure-pct plus its deprecated alias
    # --max-position-pct. Both spellings map onto the canonical
    # max_position_exposure_pct keyword inside run_backtest_matrix(); the
    # alias emits a DeprecationWarning there, and passing both spellings is
    # rejected.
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
    parser.add_argument("--params", default="", help="Strategy params JSON")
    parser.add_argument("--output-dir", type=Path, default=MATRIX_OUTPUT_DIR)
    parser.add_argument("--data-dir", default="", help="Override data directory")
    parser.add_argument(
        "--max-workers", type=workers_arg, default=1, help=MAX_WORKERS_ARG_HELP
    )
    parser.add_argument(
        "--strategy-workers",
        type=int,
        default=None,
        help="Parallel strategies in the matrix runner",
    )
    parser.add_argument("--timeout-seconds", type=int, default=1800, help="Timeout per cell")
    parser.add_argument(
        "--resume", action="store_true", help="Skip/rehydrate cells with existing output JSON"
    )
    parser.add_argument(
        "--subprocess", action="store_true", help="Run each grid cell via runner.cli subprocess"
    )
    parser.add_argument(
        "--skip-sqlite", action="store_true", help="Do not persist grid cells to SQLite"
    )
    parser.add_argument("--rules", default="", help=RULES_ARG_HELP)
    return parser


def run_options(args: argparse.Namespace) -> dict[str, Any]:
    """The ``run_backtest_matrix`` arguments the CLI flags ask for."""
    return dict(
        strategy_identifiers=args.strategy,
        symbols=parse_csv_list(args.symbols),
        timeframes=parse_csv_list(args.timeframes),
        start=args.start,
        end=args.end,
        engine=args.engine,
        capital=args.capital,
        risk_pct=args.risk_pct,
        # The alias flag stores under legacy_max_position_pct and is folded
        # onto the canonical keyword by run_backtest_matrix()'s shared
        # resolver (DeprecationWarning + rejection of a double spelling).
        max_position_exposure_pct=args.max_position_exposure_pct,
        max_position_pct=getattr(args, "legacy_max_position_pct", None),
        max_leverage=args.max_leverage,
        intrabar_resolution=args.intrabar_resolution,
        params=parse_params(args.params),
        output_dir=args.output_dir,
        data_dir=args.data_dir,
        max_workers=args.max_workers,
        strategy_workers=args.strategy_workers,
        timeout_seconds=args.timeout_seconds,
        skip_existing=args.resume,
        use_subprocess=args.subprocess,
        save_sqlite=not args.skip_sqlite,
        strategies_dir=args.strategies_dir,
        rules=parse_rules_arg(args.rules),
    )


def main() -> None:
    args = build_parser().parse_args()
    ensure_log_dir()

    summary = run_backtest_matrix(**run_options(args), use_processes=wants_processes(args))
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["failed_cells"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

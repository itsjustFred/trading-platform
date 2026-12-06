"""Grid Strategy Tester - Tests strategies across symbols/timeframes.

Generates a performance matrix to identify strategy strength/symbol combinations.
Saves results to SQLite for portfolio optimizer consumption.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from runner.approval_gate import require_generated_strategy_approval
from runner.cli import get_engine
from runner.engines.base import resolve_strategy_parameters
from runner.job import ManifestMismatchError
from runner.job_grid import cell_stats, probe_cell_job_spec, run_cell_job
from runner.run_request import EngineRunRequest, build_backtest_config
from shared.backtest_store import get_grid_results
from shared.constants import DATA_DIR
from shared.logging import get_logger
from shared.strategy_registry import find_strategy_entry

logger = get_logger("runner.grid_tester")

GRID_RESULTS_DIR = DATA_DIR / "grid_results"

# Engine-provided stats keys mapped onto their canonical counterparts. The first
# match wins, so engine-native keys are surfaced under the canonical name (F40).
_CANONICAL_STAT_KEYS: tuple[tuple[str, str], ...] = (
    ("sharpe_ratio", "sharpe_ratio"),
    ("sharpe", "sharpe_ratio"),
    ("cagr", "cagr"),
    ("max_drawdown_pct", "max_drawdown_pct"),
    ("win_rate", "win_rate"),
    ("total_return", "total_return"),
)


def load_grid_results(limit: int = 100) -> list[dict[str, Any]]:
    """Load persisted grid results from SQLite."""
    return get_grid_results(limit=limit)


def _run_routed_cell(
    *,
    engine_name: str,
    strategy_slug: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    capital: float,
    risk_per_trade_pct: float,
) -> tuple[Any | None, bool, bool, str]:
    """Try the job-spec path for one cell.

    Returns ``(job_result, pin_fallback, spec_inexpressible,
    spec_inexpressible_reason)``: ``job_result`` is the completed
    ``JobResult`` or ``None`` when the legacy path must run;
    ``pin_fallback`` marks a spec whose pin failed mid-run (degraded);
    ``spec_inexpressible`` marks a cell the spec cannot express at all
    (legacy by design) and ``spec_inexpressible_reason`` records WHY
    (``store_fault`` vs ``data_shape`` vs ``engine_not_expressible`` —
    see ``runner.job_grid``). Any non-``ManifestMismatchError``
    failure — including store faults, which are NOT pin races — propagates
    so the cell fails loudly instead of degrading silently.
    """
    # Expressible cells run through the job-spec entry point (#556):
    # same manifest pinning, fills enforcement and canonical stats as
    # every other platform backtest. ``probe_cell_job_spec`` returns
    # ``(None, reason)`` for runs the spec cannot express (non-native
    # engine, unresolvable strategy, missing/single-price data) — those
    # keep the legacy direct engine path, with the reason recorded next
    # to the marker.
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
    if spec is None:
        return None, False, True, inexpressible_reason or ""
    try:
        return run_cell_job(spec, data_root=DATA_DIR), False, False, ""
    except ManifestMismatchError as exc:
        # A concurrent data refresh rewrote the manifest between
        # the spec pin and run_job's re-verify — same fallback as
        # ``backtest_grid``: the unpinned legacy path. Log it
        # at WARNING: the cell record cannot distinguish pinned
        # from unpinned, so a degraded pin must be loud.
        logger.warning(
            "Grid cell %s/%s fell back to the legacy path: %s",
            symbol, timeframe, exc,
        )
        return None, True, False, ""


def _stamp_routing_markers(
    cell: dict[str, Any],
    *,
    pin_fallback: bool,
    spec_inexpressible: bool,
    spec_inexpressible_reason: str = "",
) -> dict[str, Any]:
    """Copy the routing markers onto a cell record.

    ``pin_fallback`` marks the DEGRADED case only: a spec was built and
    its pin failed mid-run, so this cell ran unpinned. Never-expressible
    cells carry no ``pin_fallback`` — they are legacy by design, not
    degraded. ``spec_inexpressible`` is routing provenance: the spec
    could not express this cell at all, so it ran unpinned by
    definition. Mutually exclusive with ``pin_fallback``. Markers are
    kept on error rows too — a degraded or inexpressible cell that then
    fails must still count as unpinned. ``spec_inexpressible_reason``
    records WHY the spec refused (store fault vs data shape vs
    non-native engine) next to the marker.
    """
    if pin_fallback:
        cell["pin_fallback"] = True
    if spec_inexpressible:
        cell["spec_inexpressible"] = True
        if spec_inexpressible_reason:
            cell["spec_inexpressible_reason"] = spec_inexpressible_reason
    return cell


def _run_grid_cell(
    engine: Any,
    strategy_path: str,
    *,
    strategy_slug: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    capital: float,
    risk_per_trade_pct: float,
) -> dict[str, Any]:
    """Run a single grid cell and classify it as success / no_trades / error."""
    pin_fallback = False
    spec_inexpressible = False
    spec_inexpressible_reason = ""
    try:
        require_generated_strategy_approval(strategy_path)
        (
            job_result,
            pin_fallback,
            spec_inexpressible,
            spec_inexpressible_reason,
        ) = _run_routed_cell(
            engine_name=str(getattr(engine, "name", "") or ""),
            strategy_slug=strategy_slug,
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            capital=capital,
            risk_per_trade_pct=risk_per_trade_pct,
        )
        if job_result is not None:
            # ``cell_stats`` is the engine's own stats dict — identical to
            # what the legacy ``engine.run`` path below returns. The job
            # path's canonical merge must not leak extra metrics into cell
            # payloads (surfacing them deliberately is follow-up work).
            return _cell_from_stats(
                cell_stats(job_result),
                has_trades=job_result.trade_count > 0,
                trade_count=job_result.trade_count,
            )
        # Shared request->config builder (#556); ``signal_exit_fill`` stays
        # unset so the builder declares the engine default — the legacy
        # close fill on frozen engines, next_open on native.
        config = build_backtest_config(
            EngineRunRequest(
                engine_name=str(getattr(engine, "name", "") or "native"),
                strategy_name=strategy_slug,
                symbols=(symbol,),
                timeframe=timeframe,
                start_date=start,
                end_date=end,
                initial_capital=capital,
                risk_per_trade_pct=risk_per_trade_pct,
                # Same resolution ``run_job`` applies for a routed cell —
                # STRATEGY_META.parameters defaults merged under the (empty)
                # cell params — so routed and legacy cells hand the engine
                # identical parameters.
                parameters=resolve_strategy_parameters(strategy_path, {}),
            ),
            engine=engine,
        )
        validate = getattr(engine, "validate_config", None)
        if callable(validate):
            errors = validate(config)
            if errors:
                raise ValueError("; ".join(errors))
        result = engine.run(config, strategy_path)
    except Exception as exc:  # noqa: BLE001  # except-kind: loop-survival - cell error row
        return _stamp_routing_markers(
            {"status": "error", "error": str(exc)},
            pin_fallback=pin_fallback,
            spec_inexpressible=spec_inexpressible,
            spec_inexpressible_reason=spec_inexpressible_reason,
        )

    cell = _cell_from_stats(
        result.stats if result.stats else {},
        has_trades=bool(result.trades),
        trade_count=len(result.trades),
    )
    return _stamp_routing_markers(
        cell,
        pin_fallback=pin_fallback,
        spec_inexpressible=spec_inexpressible,
        spec_inexpressible_reason=spec_inexpressible_reason,
    )


def _cell_from_stats(
    stats: dict[str, Any],
    *,
    has_trades: bool,
    trade_count: int,
) -> dict[str, Any]:
    """Build the cell payload from engine stats.

    Canonical stats keys only — never fabricate zero metrics for missing keys.
    A no-trade run is distinguishable from a success (and from an error), but
    only trades observed on the result decide that status: an engine that
    trades yet reports no stats must not be flattened into ``no_trades``
    (F40 — never fabricate a zero).
    """
    cell: dict[str, Any] = {
        "status": "no_trades" if not has_trades else "success",
        "total_trades": _total_trades_from(stats, has_trades, trade_count),
    }
    for source_key, canonical_key in _CANONICAL_STAT_KEYS:
        # First valid match wins: a later alias row (e.g. legacy "sharpe") must
        # not overwrite the canonical key already mapped from "sharpe_ratio".
        if canonical_key in cell:
            continue
        value = stats.get(source_key)
        if value is None:
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            # A non-numeric engine stat is skipped, not a grid-wide failure.
            continue
        if not isfinite(numeric):
            continue
        cell[canonical_key] = numeric
    return cell


def _total_trades_from(
    stats: dict[str, Any],
    has_trades: bool,
    trade_count: int,
) -> int | None:
    """Best-effort trade count from engine stats.

    A count present in the stats is surfaced as-is (an explicit zero for a
    no-trade run is observed, not fabricated). A missing or unparseable count
    falls back to the number of trades observed on the result; only when
    neither source knows is it ``None`` — never a fabricated zero or minimum.
    """
    raw = stats.get("total_trades")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    if has_trades:
        return trade_count
    return 0 if not stats else None


def _all_cells_failed(results_matrix: dict[str, dict[str, dict[str, Any]]]) -> bool:
    total_cells = sum(len(cells) for cells in results_matrix.values())
    error_cells = sum(
        1
        for cells in results_matrix.values()
        for cell in cells.values()
        if cell.get("status") == "error"
    )
    return bool(total_cells) and error_cells == total_cells


def _grid_payload(
    *,
    grid_id: str,
    strategy_slug: str,
    symbols: list[str],
    timeframes: list[str],
    results_matrix: dict[str, dict[str, dict[str, Any]]],
    engine_name: str,
    now: datetime,
) -> dict[str, Any]:
    """Build the grid payload written to JSON, SQLite and the caller."""
    return {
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
        # Cells the spec could not express at all — designed-legacy
        # engines/datasets or data the pin cannot cover. They ran the
        # unpinned legacy path by definition; a nonzero count means the
        # grid published "ok" rows without the #556 pin guarantee.
        "spec_inexpressible_cells": sum(
            1
            for cells in results_matrix.values()
            for cell in cells.values()
            if cell.get("spec_inexpressible")
        ),
    }


def _persist_grid_result(payload: dict[str, Any]) -> None:
    """Write the grid payload to JSON and SQLite."""
    output_path = GRID_RESULTS_DIR / f"{payload['id']}.json"
    output_path.write_text(json.dumps(payload, indent=2))

    from shared.backtest_store import save_grid_result as _save_grid_result

    _save_grid_result(
        grid_id=payload["id"],
        strategy=payload["strategy"],
        symbols=payload["symbols"],
        timeframes=payload["timeframes"],
        results=payload["results"],
        engine=payload["engine"],
    )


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

    strategy_path = str(Path(entry.file_path).resolve())
    engine = get_engine(engine_name)
    results_matrix: dict[str, dict[str, dict[str, Any]]] = {
        sym: {} for sym in symbols
    }

    total_runs = len(symbols) * len(timeframes)
    completed = 0

    for symbol in symbols:
        for timeframe in timeframes:
            completed += 1
            if progress_callback:
                progress_callback(completed / total_runs * 100, f"{symbol}/{timeframe}")

            results_matrix[symbol][timeframe] = _run_grid_cell(
                engine,
                strategy_path,
                strategy_slug=strategy_slug,
                symbol=symbol,
                timeframe=timeframe,
                start=start,
                end=end,
                capital=capital,
                risk_per_trade_pct=risk_per_trade_pct,
            )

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
            "grid_tester: %d/%d cells are spec-inexpressible and ran "
            "unpinned (legacy path — no manifest pin, no bid_ask "
            "enforcement)",
            inexpressible,
            total_runs,
        )

    # A grid where every cell failed is a failed run, not a completed one:
    # never persist a successful-looking artifact for it (Decision Record).
    if _all_cells_failed(results_matrix):
        failed = sum(
            1
            for cells in results_matrix.values()
            for cell in cells.values()
            if cell.get("status") == "error"
        )
        return {
            "status": "error",
            "message": (
                f"All {failed} grid cells failed for {strategy_slug}; "
                "refusing to persist the all-error matrix as a completed run"
            ),
            "results": results_matrix,
            "engine": engine_name,
        }

    # Save grid results
    GRID_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    # Use microseconds + UUID to avoid collisions in parallel runs
    grid_id = f"grid_{strategy_slug}_{now.strftime('%Y%m%d_%H%M%S_%f')}_{uuid4().hex[:8]}"
    payload = _grid_payload(
        grid_id=grid_id,
        strategy_slug=strategy_slug,
        symbols=symbols,
        timeframes=timeframes,
        results_matrix=results_matrix,
        engine_name=engine_name,
        now=now,
    )
    _persist_grid_result(payload)

    return payload


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--timeframes", nargs="+", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--engine", default="native")
    args = parser.parse_args()

    result = run_strategy_grid(
        args.strategy,
        args.symbols,
        args.timeframes,
        args.start,
        args.end,
        engine_name=args.engine,
    )
    print(json.dumps(result, indent=2))

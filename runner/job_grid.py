"""Grid/matrix cell runs through the job-spec entry point (#556).

``runner.job.run_job`` is the single backtest entry point; the grid and
matrix cell runners used to invoke ``engine.run`` directly. This module is
the adapter between the two worlds: it expresses ONE symbol×timeframe cell
as a single-job :class:`runner.job.JobSpec` and runs it through
:func:`runner.job.run_job`, so a grid cell gets the same manifest pinning,
``fills: bid_ask`` enforcement, parameter resolution and canonical-stats
pipeline as every other platform backtest. Cells that stay on the legacy
path get the same stats post-processing (:func:`legacy_cell_stats`), so
every cell reports one convention (#596).

A cell is only expressible as a job spec when ALL of these hold; otherwise
``cell_job_spec`` returns ``None`` and the caller keeps its legacy direct
engine path (the spec contract must never degrade a run the legacy path
could execute without an explicit, logged fallback):

- the engine is ``native`` — the spec's ``platform`` engine (#490). Other
  engines and test doubles stay on the legacy path until the spec grows
  engine coverage.
- the strategy resolves through the registry (slug/alias or the
  ``strategies/<slug>/<slug>.py`` convention) — arbitrary ``.py`` paths are
  refused by design (#541).
- the symbol/timeframe dataset exists under a source whose
  ``manifest.json`` can be hashed for the spec's ``data`` pin.
- the loaded frame is two-sided — ``fills: bid_ask`` is enforced, so a
  single-price feed stays on the legacy path rather than failing loudly.
- the window parses as ISO dates.

Callers that need per-cell error isolation (grid semantics) run
``run_job`` per expanded job themselves — ``run_jobs`` is fail-fast and
would abort the whole grid on the first bad cell.
"""

from __future__ import annotations

import json
import logging
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from runner.daily_equity import DAILY_EQUITY_META_KEYS, attach_daily_equity
from runner.engines._shared import frame_has_ask_side
from runner.engines.contract import resolve_intrabar_timeframe
from runner.engines.rules import BacktestRuleSet
from runner.job import (
    JobResult,
    JobSpec,
    JobSpecError,
    annotate_job_result,
    job_engine_request,
    manifest_sha256,
    resolve_strategy_path,
    run_job,
)
from runner.run_request import build_engine_run
from runner.stats import merge_canonical_stats
from shared import ohlcv_store
from shared.constants import DATA_DIR, normalize_timeframe
from shared.models import (
    EQUITY_STORAGE_META_KEY,
    STORE_TIMEFRAMES,
    BacktestMeta,
    BacktestResult,
    EquityPoint,
    Trade,
)
from shared.strategy_registry import (
    DEFAULT_STRATEGIES_DIR,
    StrategyEntry,
    find_strategy_entry,
    iter_strategy_entries,
)

#: Engine names the job spec can express. ``platform`` is the spec spelling
#: of the registry's ``native`` adapter; ``native`` is accepted so callers
#: holding the engine-registry name don't have to translate. Eligibility
#: also requires the engine to resolve its data through ``ohlcv_store``
#: (the manifest pin and ``_pinned_source_matches_legacy`` assume it) —
#: an engine reading data elsewhere (e.g. a project directory) is
#: ineligible until the spec grows engine coverage, and each addition
#: needs its own routed-vs-legacy differential.
_JOB_EXPRESSIBLE_ENGINES = frozenset({"native", "platform"})

#: Routing-provenance markers a grid cell artifact/row may carry — ONE
#: list every consumer reads: ``backtest_grid._reuse_existing_cell_result``
#: copies them onto ``--resume`` rows, ``backtest_matrix.write_matrix_csv``
#: emits them as columns, and the grid summaries count the spec-failure
#: pair. Adding a marker here without wiring it everywhere fails the
#: round-trip guard test, not a ``DictWriter`` at summary time.
#: ``reused_unpinned`` is the odd one out: it is stamped at REUSE time on
#: an artifact that predates routing (no marker, no ``job_spec``
#: provenance), never by a cell run.
ROUTING_MARKERS = (
    "pin_fallback",
    "spec_inexpressible",
    "subprocess_unpinned",
    "reused_unpinned",
)

#: ``spec_inexpressible_reason`` values ``probe_cell_job_spec`` reports —
#: WHY the spec refused the cell, recorded next to the
#: ``spec_inexpressible`` marker so a degraded pin guarantee (a store or
#: probe fault) is distinguishable from a design decision (non-native
#: engine) or a data verdict (single-price frame, missing dataset):
#:
#: - ``engine_not_expressible``: engine outside ``_JOB_EXPRESSIBLE_ENGINES``.
#: - ``strategy_unresolvable``: no registry entry, path outside the
#:   strategies tree, or a slug round-trip collision.
#: - ``window_unparseable``: ``start``/``end`` are not ISO dates.
#: - ``store_fault``: an ``ohlcv_store``/manifest/frame read RAISED —
#:   transient, not a verdict on the data; the legacy path re-reads the
#:   same store and reports its own error.
#: - ``data_shape``: the data legitimately cannot carry the pin —
#:   missing dataset, no source, a timeframe ``ohlcv_store`` cannot
#:   resolve, a single-price frame the ``bid_ask`` fill model cannot
#:   run on, or an intrabar timeframe the pinned source does not
#:   select.
#: - ``spec_invalid``: the assembled ``JobSpec`` failed validation.


def _spec_strategy_entry(strategy: str) -> StrategyEntry | None:
    """The registry entry a cell's ``strategy`` value resolves to, or None.

    Accepts a registry slug/alias directly, or a path inside the strategies
    tree (matched against each entry's resolved file path) so callers that
    only hold ``strategy_file`` paths — ``backtest_grid``, walk-forward —
    can still express the run. Anything else is inexpressible: the spec
    deliberately refuses arbitrary ``.py`` paths (#541).
    """
    text = str(strategy or "").strip()
    if not text:
        return None
    entry = find_strategy_entry(text)
    if entry is not None:
        return entry
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = (Path.cwd() / candidate)
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    for entry in iter_strategy_entries(DEFAULT_STRATEGIES_DIR):
        try:
            if entry.file_path.resolve() == resolved:
                return entry
        except OSError:
            continue
    return None


def _iso_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def _cell_data_pin(
    root: Path,
    symbol: str,
    timeframe: str,
    range_start: date,
    range_end: date,
) -> tuple[tuple[str, str] | None, str | None]:
    """The ``(source, manifest_sha)`` pin for one cell's dataset, or ``None``.

    Returns ``((source, manifest_sha), None)`` on success and
    ``(None, reason)`` for every refusal — the reason is one of the
    ``spec_inexpressible_reason`` codes above (``store_fault`` for a
    raised store/probe fault, ``data_shape`` for a dataset the pin
    legitimately cannot cover). Returning ``None`` for every
    data-shape problem the spec would refuse — missing dataset,
    unreadable manifest, or a frame ``fills: bid_ask`` cannot be
    enforced on — lets the caller keep its legacy path and produce its
    own error/success exactly as before.
    """
    # ``find_dataset`` raises ``ValueError`` for a timeframe it cannot
    # resolve — that is a DATA verdict (``data_shape``), not a raised
    # store fault, so check the coordinate BEFORE the store read with
    # the same normalization ``_platform_timeframe`` applies. Every
    # fault the store read itself raises stays ``store_fault``.
    if normalize_timeframe(str(timeframe or "").strip()) not in STORE_TIMEFRAMES:
        return None, "data_shape"
    try:
        entry = ohlcv_store.find_dataset(root, symbol, timeframe)
    except Exception:  # noqa: BLE001  # except-kind: best-effort - any store fault means inexpressible
        return None, "store_fault"
    if entry is None:
        return None, "data_shape"
    source = str(entry.source or "").strip()
    if not source:
        return None, "data_shape"
    try:
        manifest_sha = manifest_sha256(root, source)
    except JobSpecError:
        # An unreadable manifest is a store fault, not a data verdict —
        # the same transient class the parity probe reports.
        return None, "store_fault"
    # ``fills: bid_ask`` is enforced by run_job; probe the same frame now so
    # a single-price feed keeps the legacy path instead of failing the cell.
    # An empty frame is not a refusal (the engine reports no-data itself).
    try:
        two_sided = _frame_has_two_sided_prices(entry, range_start, range_end)
    except Exception:  # noqa: BLE001  # except-kind: best-effort - any read fault means inexpressible
        return None, "store_fault"
    if not two_sided:
        return None, "data_shape"
    return (source, manifest_sha), None


def _frame_has_two_sided_prices(
    entry: ohlcv_store.DatasetEntry,
    range_start: date,
    range_end: date,
) -> bool:
    """``fills: bid_ask`` probe shared by ``_cell_data_pin`` and
    ``_pinned_source_matches_legacy``: an EMPTY frame is not a refusal
    (the engine reports no-data itself); a populated frame must carry
    ask-side prices. Read errors propagate to each caller's own
    ``(ValueError, OSError)`` handling."""
    frame = ohlcv_store.read_frame(
        entry,
        start=range_start.isoformat(),
        end=range_end.isoformat(),
    )
    return frame.empty or frame_has_ask_side(frame)


def _pinned_source_matches_legacy(
    root: Path,
    symbol: str,
    timeframe: str,
    modeling_resolution: str,
    source: str,
    range_start: date,
    range_end: date,
) -> bool:
    """Whether the pinned ``source`` selects the same datasets the legacy cell loads.

    Boolean wrapper over :func:`_pinned_source_mismatch_reason` — kept for
    callers/tests that only need the verdict.
    """
    return (
        _pinned_source_mismatch_reason(
            root, symbol, timeframe, modeling_resolution, source,
            range_start, range_end,
        )
        is None
    )


def _pinned_source_mismatch_reason(
    root: Path,
    symbol: str,
    timeframe: str,
    modeling_resolution: str,
    source: str,
    range_start: date,
    range_end: date,
) -> str | None:
    """``None`` when the pinned ``source`` selects the same datasets the
    legacy cell loads, else the ``spec_inexpressible_reason`` code.

    A job spec pins ONE data source; the legacy cell resolves every
    timeframe unfiltered. The spec can only express the run when the
    pinned source selects the SAME dataset the legacy path would load -
    for the base timeframe AND for the intrabar timeframe
    ``modeling_resolution`` selects. Without this check a 1m intrabar
    stored only under another source would be silently dropped on the
    job path (``native_adapter`` filters by ``data_source``), changing
    fills while reporting success. The intrabar frame must also be
    two-sided: ``fills: bid_ask`` is probed and enforced on the base
    timeframe only, so a single-price intrabar frame would fill the
    intrabar walk on one price while the artifact claims ``bid_ask``.
    """
    intrabar_timeframe = resolve_intrabar_timeframe(timeframe, modeling_resolution)
    candidates = [timeframe] + ([intrabar_timeframe] if intrabar_timeframe else [])
    try:
        for candidate in dict.fromkeys(candidates):
            legacy_entry = ohlcv_store.find_dataset(root, symbol, candidate)
            if legacy_entry is None:
                continue  # no dataset anywhere: both paths see no frame
            pinned_entry = ohlcv_store.find_dataset(
                root, symbol, candidate, data_source=source
            )
            if (
                pinned_entry is None
                or pinned_entry.path.resolve() != legacy_entry.path.resolve()
            ):
                return "data_shape"
            if candidate == timeframe:
                continue  # two-sidedness already probed by ``_cell_data_pin``
            if not _frame_has_two_sided_prices(
                pinned_entry, range_start, range_end
            ):
                return "data_shape"
    except Exception:  # noqa: BLE001  # except-kind: best-effort - any store fault means inexpressible
        return "store_fault"
    return None


def cell_job_spec(
    *,
    engine_name: str,
    strategy: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    params: dict[str, Any] | None = None,
    capital: float = 100_000.0,
    risk_per_trade_pct: float | None = None,
    max_position_exposure_pct: float | None = None,
    max_leverage: float | None = None,
    modeling_resolution: str = "main_timeframe",
    warmup_start: str = "",
    data_root: str | Path = "",
    rules: BacktestRuleSet | None = None,
) -> JobSpec | None:
    """Express one grid cell as a single-job spec, or ``None``.

    Thin wrapper over :func:`probe_cell_job_spec` for callers that only
    need the verdict; cell runners that record WHY a cell is
    inexpressible call the probe directly.
    """
    return probe_cell_job_spec(
        engine_name=engine_name,
        strategy=strategy,
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        params=params,
        capital=capital,
        risk_per_trade_pct=risk_per_trade_pct,
        max_position_exposure_pct=max_position_exposure_pct,
        max_leverage=max_leverage,
        modeling_resolution=modeling_resolution,
        warmup_start=warmup_start,
        data_root=data_root,
        rules=rules,
    )[0]


def probe_cell_job_spec(
    *,
    engine_name: str,
    strategy: str,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    params: dict[str, Any] | None = None,
    capital: float = 100_000.0,
    risk_per_trade_pct: float | None = None,
    max_position_exposure_pct: float | None = None,
    max_leverage: float | None = None,
    modeling_resolution: str = "main_timeframe",
    warmup_start: str = "",
    data_root: str | Path = "",
    rules: BacktestRuleSet | None = None,
) -> tuple[JobSpec | None, str | None]:
    """Express one grid cell as a single-job spec, or ``None`` + reason.

    Returns ``(spec, None)`` when the cell is expressible and
    ``(None, reason)`` otherwise — ``reason`` is one of the
    ``spec_inexpressible_reason`` codes documented at
    ``ROUTING_MARKERS`` so the cell row and artifact can record WHY the
    spec refused (a ``store_fault`` is a degraded pin guarantee, NOT the
    same design decision as ``engine_not_expressible``/``data_shape``).

    ``None`` means "the spec cannot express this run" — the caller must
    keep its legacy direct engine path. Data-shape problems the spec
    WOULD refuse (missing dataset, single-price frame, unreadable
    manifest) also return ``None`` so the legacy path produces its own
    error/success exactly as before; only genuinely spec-expressible,
    two-sided, pinned runs take the job path.

    ``modeling_resolution`` defaults to ``"main_timeframe"`` — the
    ``EngineRunRequest`` default the ``grid_tester``/``backtest_matrix``
    cell runners have always used — NOT the ``JobSpec`` field default
    (``"open_close"``). Each caller therefore resolves the same
    ``modeling_resolution`` its legacy cell path resolves:
    ``grid_tester``/``backtest_matrix`` through this default (their legacy
    ``EngineRunRequest`` omits the field), ``backtest_grid`` through its
    own explicit ``intrabar_resolution or "open_close"`` argument.
    ``warmup_start`` passes through to the spec verbatim; an invalid value
    fails validation and returns ``(None, "spec_invalid")`` (the cell
    keeps its legacy path, which has no warmup knob either).
    ``rules`` (#431) rides on the spec verbatim; the legacy path forwards
    the same rule set to ``EngineRunRequest.rules``, so a ruled cell is
    ruled on either route.
    """
    if str(engine_name or "").strip().lower() not in _JOB_EXPRESSIBLE_ENGINES:
        return None, "engine_not_expressible"
    # Canonicalise the coordinate ONCE, before the pin, the intrabar parity
    # probe and the spec read it. ``H1``/``M1`` are accepted store aliases:
    # ``find_dataset`` and ``JobSpec`` both resolve them to ``1h``/``1m``,
    # but ``resolve_intrabar_timeframe`` matches ``TIMEFRAME_ORDER``
    # literally — a raw alias resolved to "no intrabar frame" and skipped
    # the intrabar parity probe while the spec still ran on the canonical
    # timeframe, silently dropping an intrabar dataset pinned under another
    # source.
    timeframe = normalize_timeframe(str(timeframe or "").strip())
    entry = _spec_strategy_entry(strategy)
    if entry is None:
        return None, "strategy_unresolvable"
    # The spec carries only the slug; ``run_job`` resolves it through
    # ``find_strategy_entry``, which returns the FIRST alias match. Two
    # same-stem files in different directories share a slug — without
    # this round-trip a path request for the second file would silently
    # run the first. Mismatch means inexpressible: keep the legacy path,
    # which resolves the caller's own value.
    resolved_entry = find_strategy_entry(entry.slug, DEFAULT_STRATEGIES_DIR)
    if (
        resolved_entry is None
        # ``.resolve()`` canonicalises both sides so a symlinked strategies
        # dir cannot fake a slug collision (or hide a real one).
        or resolved_entry.file_path.resolve() != entry.file_path.resolve()
    ):
        return None, "strategy_unresolvable"
    slug = entry.slug
    range_start = _iso_date(start)
    range_end = _iso_date(end)
    if range_start is None or range_end is None:
        return None, "window_unparseable"

    root = Path(data_root) if str(data_root or "").strip() else DATA_DIR
    pin, pin_reason = _cell_data_pin(
        root, symbol, timeframe, range_start, range_end
    )
    if pin is None:
        return None, pin_reason
    source, manifest_sha = pin

    parity_reason = _pinned_source_mismatch_reason(
        root, symbol, timeframe, modeling_resolution, source,
        range_start, range_end,
    )
    if parity_reason is not None:
        return None, parity_reason

    try:
        return (
            JobSpec.model_validate(
                {
                    "version": 1,
                    "strategy": slug,
                    "engine": "platform",
                    "params": dict(params or {}),
                    "symbols": [str(symbol)],
                    "timeframes": [str(timeframe)],
                    "range": {
                        "from": range_start.isoformat(),
                        "to": range_end.isoformat(),
                    },
                    # ``root`` records the store the pin was taken against;
                    # ``run_job`` refuses the spec if it is run against a
                    # different root, so pin-root and run-root cannot diverge.
                    "data": {
                        "source": source,
                        "manifest_sha": manifest_sha,
                        "root": str(root),
                    },
                    "fills": "bid_ask",
                    "initial_capital": float(capital),
                    "risk_per_trade_pct": risk_per_trade_pct,
                    "max_position_exposure_pct": max_position_exposure_pct,
                    "max_leverage": max_leverage,
                    "modeling_resolution": modeling_resolution,
                    "warmup_start": warmup_start,
                    "rules": rules,
                }
            ),
            None,
        )
    except (ValueError, TypeError):
        return None, "spec_invalid"


#: Stats keys that are not cell metrics: the per-day series (kept on the
#: artifact), the job path's fill record, and the engine's pre-canonical
#: ``sharpe`` spelling, which must not shadow the canonical ``sharpe_ratio``.
_NON_CELL_STATS = frozenset({"daily_returns", "price_basis", "sharpe"})


def _cell_payload_stats(stats: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in stats.items() if key not in _NON_CELL_STATS}


def cell_stats(job_result: JobResult) -> dict[str, Any]:
    """The stats a grid/matrix cell reports for a routed ``JobResult``."""
    return _cell_payload_stats(job_result.stats)


def stamp_venue_context(
    result: BacktestResult,
    *,
    data_root: str | Path,
    symbol: str,
    timeframe: str,
) -> None:
    """Record on a direct ``engine.run`` result the venue inputs stats read.

    ``run_job`` writes these on a routed cell; without them
    ``runner.stats.book_asset_class`` cannot reach the manifest and the cell
    would annualise by symbol shape. ``data_source`` is the source of the
    dataset the unfiltered store lookup selects, i.e. the one the engine read.
    """
    root = Path(data_root) if str(data_root or "").strip() else DATA_DIR
    entry = ohlcv_store.find_dataset(root, symbol, timeframe)
    data = result.meta.data if isinstance(result.meta.data, dict) else {}
    result.meta.data = {
        **data,
        "execution_context": {
            **(data.get("execution_context") or {}),
            "data_dir": str(root),
            "data_source": str(entry.source) if entry is not None else "",
            "symbols": [symbol],
            "timeframe": timeframe,
        },
    }


def legacy_cell_stats(
    result: Any,
    *,
    data_root: str | Path,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
) -> dict[str, Any]:
    """The stats a cell reports for a direct ``engine.run`` result.

    Same post-processing as ``run_job``, so a cell's metrics do not depend
    on the path it took. A duck-typed result that is not a
    ``BacktestResult`` carries nothing to compute from and keeps its own.
    """
    if not isinstance(result, BacktestResult):
        return dict(result.stats or {})
    stamp_venue_context(
        result, data_root=data_root, symbol=symbol, timeframe=timeframe
    )
    attach_daily_equity(result, start=start, end=end)
    merge_canonical_stats(result)
    return _cell_payload_stats(result.stats)


def run_cell_job(
    spec: JobSpec,
    *,
    data_root: str | Path,
    strategies_root: str | Path = DEFAULT_STRATEGIES_DIR,
) -> JobResult:
    """Run one cell spec through :func:`run_job` into a scratch directory.

    ``data_root`` is REQUIRED and shares ``cell_job_spec``'s name on
    purpose: a caller that pins the spec against a non-default store must
    pass the SAME root here — a defaulted root would let a future store
    knob pin one store while the engine runs another, and the manifest
    pin would self-verify against the wrong store so nothing would
    notice. Callers with no store knob pass their runner's store
    explicitly (``DATA_DIR`` today).

    Callers consume :func:`cell_stats` and ``JobResult.trade_count`` for
    cell payloads. The
    ``JobResult`` artifact paths (``result_path``, ``stats_path``,
    ``trades_path``) point into the temporary directory, which is deleted
    before this function returns. Callers that need the persisted
    artifacts call :func:`run_job` themselves into their own directory and
    re-save the result where their artifact layout expects it — that is
    the pattern ``runner.backtest_grid`` already follows: ``run_job``
    writes into a scratch directory and the cell re-persists the same
    result at its own grid path.
    """
    with tempfile.TemporaryDirectory(prefix="tp_grid_job_") as scratch:
        return run_job(
            spec,
            scratch,
            data_dir=data_root,
            strategies_dir=strategies_root,
        )


#: ``meta.data`` key of a result rebuilt from a ``backtest-job`` artifact. Holds
#: the run, its commit and, as ``missing``, what a local result has and this one
#: does not. Its stats must never be recomputed from its equity curve.
COLLECTED_KEY = "collected_from_actions"


def collected_columns(rows: list[dict[str, Any]]) -> list[str]:
    """The extra CSV column of a grid with collected cells; none for a local one."""
    return [COLLECTED_KEY] if any(row.get(COLLECTED_KEY) for row in rows) else []


#: Plain names are ``meta.data`` keys unless they name another result field.
_ALWAYS_MISSING = (
    "bar_level_equity_curve",
    "stats.pending_entry_orders",
    "slippage",
    "datasets",
    "total_bars",
    "indicators",
    "drawings",
    "shared_equity",
    "equity_curve_basis",
    *DAILY_EQUITY_META_KEYS,
)


def load_collected_result(
    job_dir: Path, *, data_root: str | Path, origin: dict[str, Any]
) -> BacktestResult:
    """Rebuild a ``BacktestResult`` from a downloaded, verified job directory.

    ``scripts/ci/sanitize_backtest_results.py`` keeps the trades, the scalar
    stats and, for intraday jobs, the daily series. The meta block is built
    here from the job spec. The equity curve is the daily one, so the stats
    must be used as they are and never recomputed from it. ``origin`` names the
    run and is stored under ``COLLECTED_KEY`` with the list of missing parts.
    """
    job = JobSpec.model_validate_json((job_dir / "job.json").read_text(encoding="utf-8"))
    payload = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
    root = Path(data_root) if str(data_root or "").strip() else DATA_DIR
    strategy_path = resolve_strategy_path(job.strategy)
    entry = find_strategy_entry(job.strategy)
    engine, config = build_engine_run(
        job_engine_request(job, strategy_path=strategy_path, data_root=root)
    )
    daily_curve = payload.get("daily_equity_curve") or []
    # The configured rules, as the engine publishes them; the optimizer and the
    # viewer's re-run read them. The limits it resolved are not in the artifact.
    rules = job.rules.model_dump(exclude_none=True) if job.rules is not None else {}
    missing = [
        *_ALWAYS_MISSING,
        *([] if "daily_returns" in payload["stats"] else ["stats.daily_returns"]),
        *([] if daily_curve else ["daily_equity_curve"]),
        *(["rules"] if rules else []),
    ]
    result = BacktestResult(
        meta=BacktestMeta(
            id=job_dir.name,
            created_at=datetime.now(timezone.utc).isoformat(),
            engine=engine.name,
            strategies=[entry.display_name if entry else job.strategy],
            backtest_start=config.start_date,
            backtest_end=config.end_date,
            duration_days=(
                date.fromisoformat(config.end_date) - date.fromisoformat(config.start_date)
            ).days,
            data={
                "timeframes": list(job.timeframes),
                "symbols": list(job.symbols),
                "universe": "",
                "source": job.data.source,
                "slippage": {"models": {}, "note": "not part of the Actions artifact"},
                COLLECTED_KEY: {**origin, "missing": missing},
                **({"rules_config": rules} if rules else {}),
                # The stats come from the bar-level curve, which stayed on
                # the runner: nothing may recompute them from this one.
                **(
                    {
                        "daily_equity_curve": daily_curve,
                        EQUITY_STORAGE_META_KEY: {"resolution": "daily"},
                    }
                    if daily_curve
                    else {}
                ),
            },
            initial_capital=config.initial_capital,
            risk_per_trade_pct=config.risk_per_trade_pct,
            max_position_exposure_pct=config.max_position_exposure_pct,
            max_leverage=config.max_leverage,
            modeling_resolution=config.modeling_resolution,
            signal_exit_fill=config.signal_exit_fill,
            allow_fallback_stop=config.allow_fallback_stop,
            reject_missing_stop=config.reject_missing_stop,
            require_explicit_column_roles=config.require_explicit_column_roles,
            parameters=dict(config.parameters),
        ),
        trades=[Trade.from_dict(trade) for trade in payload["trades"]],
        equity_curve=[EquityPoint.from_dict(point) for point in daily_curve],
        stats=payload["stats"],
    )
    annotate_job_result(
        result, job, config, root, engine.name, strategy_path, DEFAULT_STRATEGIES_DIR
    )
    return result


def log_pin_fallback(
    log: logging.Logger, kind: str, symbol: str, timeframe: str, exc: Exception
) -> None:
    """Log a cell that fell back to the legacy path after a pin failure.

    A dataset that drifted mid-run (``DatasetContentDriftError``) logs at
    ERROR: the legacy rerun re-reads the rewritten data, so its result is
    internally consistent but no longer matches the data the cell was
    pinned to. A manifest race logs at WARNING. Both are stamped
    ``pin_fallback`` by the caller.
    """
    from runner.job import DatasetContentDriftError

    if isinstance(exc, DatasetContentDriftError):
        log.error(
            "%s cell %s/%s: dataset content drifted mid-run; the legacy "
            "rerun reads the rewritten data, unpinned: %s",
            kind, symbol, timeframe, exc,
        )
        return
    log.warning(
        "%s cell %s/%s fell back to the legacy path: %s",
        kind, symbol, timeframe, exc,
    )

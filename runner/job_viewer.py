"""Viewer backtest dispatch through the job-spec path (#556).

``viewer.routers.backtests.run_backtest`` (``POST /api/backtests/run``) used to shell out
to ``python -m runner.cli run`` for every request. Requests a ``JobSpec``
can express — single symbol, native engine, explicit dates, a registry
strategy, a pinned two-sided OHLCV source — now dispatch to::

    python -m runner.job_viewer run --spec <file> --name <slug> \\
        --data-dir <dir> --backtests-dir <dir> [--progress-stdout]

which runs :func:`runner.job.run_job` and then persists the result in the
exact contract the viewer parses from the legacy ``runner.cli run`` child:
``PROGRESS:<percent>:<message>`` lines, a ``Saved to: <path>`` log line, a
``<BACKTESTS_DIR>/<name>_<ts>.trades.json`` artifact and a best-effort
SQLite row.

:func:`viewer_job_spec` is the expressibility gate, called in the viewer
process before dispatch. It returns ``None`` — and the viewer keeps the
legacy ``runner.cli run`` command — for anything the spec cannot express
without changing semantics: multi-symbol runs (a spec expands to one job
PER symbol with its own capital, which is not the shared-capital run the
viewer asked for), non-native engines, missing/auto-detected dates,
``data_source`` filters (the ``run`` subcommand has no such flag), single-
price feeds (``fills: bid_ask`` is enforced, not degraded), strategies
outside the registry tree, modeling resolutions that request a different
intrabar frame (the legacy path owns that download and source selection),
stored coverage the shared internal-gap gate refuses, and spec-field
values ``JobSpec`` validation rejects. The gate NEVER weakens a request
into a different run: when in doubt it declines and the legacy path
preserves today's behaviour, including today's error surface.
"""

from __future__ import annotations

# ruff: noqa: E402 - the collector has to pause before the imports below.
from shared.startup_gc import pause_collection, resume_without_loaded_objects

if __name__ == "__main__":
    pause_collection()

import argparse
import shutil
import sys
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from data_tools.auto_download import check_backtest_data_gaps
from runner import job as _job
from runner.daily_equity import (
    EQUITY_RESOLUTIONS,
    apply_equity_resolution,
    check_equity_resolution,
)
from runner.engines._shared import ASK_COLUMNS, frame_has_ask_side
from runner.engines.contract import is_plain_bar_modeling_resolution
from runner.job import (
    JobDateRange,
    JobSpec,
    JobSpecError,
    emit_progress_stdout,
    expand_jobs,
    load_spec,
    run_job,
)
from shared import backtest_store as _backtest_store
from shared import ohlcv_store
from shared.backtest_store import BACKTESTS_DIR
from shared.constants import DATA_DIR
from shared.logging import get_logger
from shared.models import BacktestResult, StrategyType
from shared.paths import PathContainmentError, safe_join
from shared.strategy_registry import (
    DEFAULT_STRATEGIES_DIR,
    detect_strategy_type,
    strategy_slug_for_path,
)

# Same service logger ``runner.cli`` uses: the viewer parses this child's
# stdout, and ``Saved to:`` must arrive as the same JSON log line the CLI
# path emits.
logger = get_logger("runner")

#: Where the persisted ``*.trades.json`` lands — the same directory
#: ``viewer`` scans for backtest artifacts. The viewer passes its own
#: ``BACKTESTS_DIR`` explicitly so a child resolving a different ``DATA_DIR``
#: cannot scatter results outside the tree the UI reads. It is the store's
#: own constant, not a second definition: the store owns the artifact
#: directory, and re-deriving it here is exactly the split
#: ``BacktestStore`` exists to remove (#284 / S04).


def _registry_strategy(
    strategy_path: Path, strategies_dir: Path
) -> tuple[str, Path] | None:
    """``(slug, resolved_path)`` for a registry strategy, else ``None``.

    ``JobSpec.strategy`` only accepts registry identifiers — an arbitrary
    ``.py`` path is refused by ``runner.job`` on purpose (#541). The slug is
    derived from the path, then round-tripped through the same resolver the
    child will use: a slug that resolves to a different file (name collision,
    non-convention layout) declines the spec path rather than silently
    running other code. Signal processors are declined too — ``run_job``
    refuses them, so they keep the legacy command's own error surface.
    """
    slug = strategy_slug_for_path(strategy_path, strategies_dir)
    try:
        resolved = _job.resolve_strategy_path(slug, strategies_dir)
    except Exception:  # except-kind: best-effort - unresolvable slug declines spec path
        return None
    try:
        if resolved.resolve() != Path(strategy_path).resolve():
            return None
    except OSError:
        return None
    if detect_strategy_type(resolved, strategies_dir) == StrategyType.SIGNAL_PROCESSOR:
        return None
    return slug, resolved


def _pinned_source(
    data_root: Path, symbol: str, timeframe: str
) -> tuple[str, str, Any] | None:
    """``(source, manifest_sha, entry)`` for the dataset the legacy lookup picks.

    The unfiltered ``find_dataset`` call mirrors what the native engine does
    with an empty ``data_source``: the same deterministic ranking decides the
    dataset, and the spec then PINS that source's manifest hash so any later
    store change fails loudly instead of silently repricing the run. The
    pinned re-lookup repeats ``run_job``'s own check that the filtered
    resolution really lands on the named source.
    """
    try:
        entry = ohlcv_store.find_dataset(data_root, symbol, timeframe)
    except Exception:  # except-kind: best-effort - malformed store keeps legacy path
        return None
    if entry is None:
        return None
    source = str(getattr(entry, "source", "") or "").strip()
    if not source:
        return None
    try:
        pinned = ohlcv_store.find_dataset(
            data_root, symbol, timeframe, data_source=source
        )
        if pinned is None or str(pinned.source).strip().lower() != source.lower():
            return None
        sha = _job.manifest_sha256(data_root, source)
    except Exception:  # except-kind: best-effort - unreadable manifest declines spec path
        return None
    return source, sha, entry


def _stat_timestamp(value: Any) -> pd.Timestamp:
    stamp = pd.Timestamp(str(value))
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC")


def _window_probe_entry(entry: Any, start: str, end: str) -> Any:
    """``entry`` narrowed to manifest-declared segments overlapping the window.

    ``read_frame`` concatenates EVERY declared segment before the date
    filter runs, so the unfiltered probe loads the dataset's full history
    into the viewer process on each dispatch. ``file_stats`` carries
    per-file ``(rows, first, last)`` coverage, so segments that cannot
    hold an in-window row are dropped before the read. Any metadata gap
    keeps the segment — the probe fails toward today's full read, never
    toward a narrower answer than ``run_job``'s own probe would give.
    """
    segments = tuple(getattr(entry, "segments", ()) or ())
    stats = getattr(entry, "file_stats", None) or {}
    if not segments or not stats:
        return entry
    try:
        low = ohlcv_store.parse_date_bound(start, is_end=False)
        high = ohlcv_store.parse_date_bound(end, is_end=True)
    except Exception:  # except-kind: best-effort - unparseable bounds keep the full probe
        return entry
    keep: list[Any] = []
    for segment in segments:
        declared = stats.get(Path(segment).name)
        if declared is None:
            keep.append(segment)
            continue
        _rows, first, last = declared
        try:
            first_ts = _stat_timestamp(first)
            last_ts = _stat_timestamp(last)
        except (TypeError, ValueError):
            keep.append(segment)
            continue
        if last_ts < low or first_ts > high:
            continue
        keep.append(segment)
    if not keep or len(keep) == len(segments):
        return entry
    return replace(entry, segments=tuple(keep))


def _manifest_rules_out_ask_side(entry: Any) -> bool:
    """True when every segment's declared columns lack the ``ask_*`` quotes.

    Writers record each file's schema in the manifest at publish time, so
    a dataset whose files declare no ``ASK_COLUMNS`` cannot produce the
    non-NaN ask side ``frame_has_ask_side`` requires — the frame read is
    skipped entirely. Any segment without declared columns makes the
    answer unknown and the probe falls through to the real read.
    """
    columns_map = getattr(entry, "file_columns", None) or {}
    segments = tuple(getattr(entry, "segments", ()) or ())
    if not segments or not columns_map:
        return False
    for segment in segments:
        declared = columns_map.get(Path(segment).name)
        if declared is None:
            return False
        if any(str(column).lower() in ASK_COLUMNS for column in declared):
            return False
    return True


def _frame_is_two_sided(entry: Any, start: str, end: str) -> bool:
    """Mirror ``run_job``'s ``fills: bid_ask`` probe on the same window."""
    probe = _window_probe_entry(entry, start, end)
    if _manifest_rules_out_ask_side(probe):
        return False
    try:
        frame = ohlcv_store.read_frame(probe, start=start, end=end)
    except Exception:  # except-kind: best-effort - unreadable frame declines spec path
        return False
    return not frame.empty and frame_has_ask_side(frame)


@dataclass(frozen=True)
class ViewerJobSpecRequest:
    """One ``POST /api/backtests/run`` payload as the spec gate sees it."""

    strategy_path: Path | str
    engine: str
    symbols: list[str]
    timeframe: str
    start: str
    end: str
    capital: float
    risk_per_trade_pct: float | None
    max_position_pct: float | None
    max_leverage: float | None
    modeling_resolution: str
    parameters: dict[str, Any]
    #: #635 explicit cost declarations, named and shaped exactly like the
    #: ``JobSpec`` fields of the same name (no second cost model). ``None``
    #: = not declared: the emitted spec and the legacy command are then
    #: byte-identical to what they were before these fields existed.
    fees: str | dict[str, Any] | None = None
    slippage: str | None = None
    slippage_bps: float | None = None
    slippage_default_bps: float | None = None
    #: #431 rule set in the ``JobSpec.rules`` shape (already validated by
    #: ``BacktestRunRequest``). ``None`` = rule-free: no ``rules`` key.
    rules: dict[str, Any] | None = None


def legacy_cost_parameters(
    parameters: dict[str, Any] | None,
    *,
    fees: Any = None,
    slippage: str | None = None,
    slippage_bps: float | None = None,
    slippage_default_bps: float | None = None,
) -> dict[str, Any]:
    """``parameters`` with the explicit cost fields laid in as engine params.

    The legacy ``runner.cli run`` projection of the #635 cost fields: that
    command has no per-field cost flags in the viewer's argv, it reads the
    engine cost keys (``fee_rate``, ``slippage_bps`` ...) out of ``--params``.
    The translation is :func:`runner.job.cost_engine_params` — the same one
    ``run_job`` applies to the spec's cost fields — so both paths hand the
    engine the same parameters. A cost already declared in ``parameters`` is
    refused (``ValueError``), not overridden. With no cost field set the
    result equals ``parameters`` (a copy).
    """
    return _job.merge_cost_params(
        parameters,
        _job.cost_engine_params(
            fees=fees,
            slippage=slippage,
            slippage_bps=slippage_bps,
            slippage_default_bps=slippage_default_bps,
        ),
    )


def _single_clean_symbol(symbols: list[str]) -> str | None:
    clean = [str(s).strip() for s in symbols or [] if str(s).strip()]
    return clean[0] if len(clean) == 1 else None


def _plain_bar_modeling_resolution(modeling_resolution: Any, timeframe: str) -> bool:
    """Thin alias for the shared contract predicate (see
    ``runner.engines.contract.is_plain_bar_modeling_resolution``)."""
    return is_plain_bar_modeling_resolution(modeling_resolution, timeframe)


def _iso_date_range(start: str, end: str) -> tuple[str, str] | None:
    """The request's range when the spec range accepts it, else ``None``.

    Exactly the ``JobDateRange`` grammar: ``YYYY-MM-DD`` dates or UTC
    datetimes (#556; viewer requests may carry datetimes since #637, #650).
    A naive or non-UTC datetime, a compact date, or an unordered range
    declines to the legacy path, which keeps its own reading of them.
    """
    start_text = str(start or "").strip()
    end_text = str(end or "").strip()
    if not start_text or not end_text:
        return None
    try:
        JobDateRange.model_validate({"from": start_text, "to": end_text})
    except ValueError:
        return None
    return start_text, end_text


def _spec_payload(
    request: ViewerJobSpecRequest,
    *,
    slug: str,
    symbol: str,
    start_text: str,
    end_text: str,
    source: str,
    sha: str,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "version": 1,
        "strategy": slug,
        "engine": "platform",
        "params": dict(request.parameters or {}),
        "symbols": [symbol],
        "timeframes": [request.timeframe],
        "range": {"from": start_text, "to": end_text},
        "data": {"source": source, "manifest_sha": sha},
        "fills": "bid_ask",
        "initial_capital": float(request.capital),
        "modeling_resolution": str(request.modeling_resolution or "open_close"),
    }
    if request.risk_per_trade_pct is not None:
        payload["risk_per_trade_pct"] = request.risk_per_trade_pct
    if request.max_position_pct is not None:
        payload["max_position_exposure_pct"] = request.max_position_pct
    if request.max_leverage is not None:
        payload["max_leverage"] = request.max_leverage
    # #635: costs map one-to-one onto the spec's own cost fields.
    if request.fees is not None:
        payload["fees"] = request.fees
    if request.slippage is not None:
        payload["slippage"] = request.slippage
    if request.slippage_bps is not None:
        payload["slippage_bps"] = request.slippage_bps
    if request.slippage_default_bps is not None:
        payload["slippage_default_bps"] = request.slippage_default_bps
    if request.rules is not None:
        payload["rules"] = request.rules
    return payload


def viewer_job_spec(
    request: ViewerJobSpecRequest,
    *,
    data_dir: str | Path = "",
    strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR,
    data_source: str = "",
) -> JobSpec | None:
    """The ``JobSpec`` for a viewer ``BacktestRunRequest``, or ``None``.

    ``None`` means "not spec-expressible": the caller keeps the legacy
    ``runner.cli run`` subprocess. Every check here fails CLOSED toward the
    legacy path — the spec is only emitted when the job path is provably the
    same run the flags would have produced. Each decline is logged so a gate
    that starts refusing everything is visible instead of silently falling
    back forever.
    """

    def _decline(reason: str) -> JobSpec | None:
        logger.info("job-spec gate declined spec dispatch: %s", reason)
        return None

    # engine: only the platform's native engine maps onto spec engine
    # "platform"; anything else stays on the legacy command.
    if str(request.engine or "").strip().casefold() != "native":
        return _decline(f"engine {request.engine!r} is not native")
    # data_source: ``runner.cli run`` has no --data-source flag (the viewer's
    # flag is a pre-existing dead end), so a filtered request can never be
    # expressed — keep today's behaviour, error surface included.
    if str(data_source or "").strip():
        return _decline(f"data_source {data_source!r} has no spec equivalent")
    # Single symbol only: a spec expands symbols into SEPARATE single-symbol
    # jobs, each with its own capital — not the shared-capital multi-symbol
    # run the viewer's --symbols list means.
    symbol = _single_clean_symbol(request.symbols)
    # The spec range is mandatory; empty start/end means the legacy path's
    # auto-detection, which the spec cannot express.
    dates = _iso_date_range(request.start, request.end)
    if symbol is None or dates is None:
        return _decline(
            f"symbols {request.symbols!r} / range {request.start!r}..{request.end!r} "
            "are not a single symbol with ISO dates"
        )
    start_text, end_text = dates

    if not _plain_bar_modeling_resolution(request.modeling_resolution, request.timeframe):
        return _decline(
            f"modeling_resolution {request.modeling_resolution!r} is not plain-bar"
        )

    registry = _registry_strategy(Path(request.strategy_path), Path(strategies_dir))
    if registry is None:
        return _decline(f"strategy {request.strategy_path} is not registry-resolvable")
    slug, _resolved = registry

    data_root = Path(data_dir) if str(data_dir or "").strip() else DATA_DIR
    pinned = _pinned_source(data_root, symbol, request.timeframe)
    if pinned is None:
        return _decline(f"no pinnable two-sided dataset for {symbol}/{request.timeframe}")
    source, sha, entry = pinned
    if not _frame_is_two_sided(entry, start_text, end_text):
        return _decline(f"{symbol}/{request.timeframe} window is not two-sided")

    try:
        check_backtest_data_gaps(
            symbols=[symbol],
            timeframe=request.timeframe,
            start=start_text,
            end=end_text,
            data_dir=data_root,
            modeling_resolution=request.modeling_resolution or "open_close",
        )
    except RuntimeError as exc:
        # ``check_backtest_data_gaps`` raises RuntimeError on coverage
        # failures; anything else (a bug in the check itself) propagates to
        # the caller's fallback catch with a full traceback instead of being
        # silently relabelled "inexpressible".
        return _decline(f"coverage check failed for {symbol}/{request.timeframe}: {exc}")

    try:
        return JobSpec.model_validate(
            _spec_payload(
                request,
                slug=slug,
                symbol=symbol,
                start_text=start_text,
                end_text=end_text,
                source=source,
                sha=sha,
            )
        )
    except Exception as exc:  # except-kind: best-effort - invalid spec keeps legacy dispatch
        logger.info("job-spec gate spec validation failed: %s", exc)
        return None


def run_spec_backtest(
    spec_path: str | Path,
    *,
    name: str,
    data_dir: str | Path = "",
    backtests_dir: str | Path | None = None,
    strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR,
    progress_stdout: bool = False,
    equity_resolution: str = "daily",
    keep_indicators: bool = False,
) -> Path:
    """Run one viewer job spec and persist the ``runner.cli run`` contract.

    Returns the ``*.trades.json`` path that was written and announced with
    ``Saved to:``. Raises whatever ``run_job``/persistence raises — the
    viewer's task wrapper records the failure exactly like a non-zero CLI
    exit.
    """
    check_equity_resolution(equity_resolution)
    spec = load_spec(spec_path)
    if not spec.is_single_job:
        raise JobSpecError(
            "viewer job dispatch requires a spec that expands to exactly "
            f"one job; this spec expands to {len(expand_jobs(spec))}"
        )
    job = expand_jobs(spec)[0]
    out_dir = Path(backtests_dir) if backtests_dir else BACKTESTS_DIR
    # S8707: --backtests-dir is CLI-influenced; confine the artifact
    # directory to the data root this run reads so a crafted value cannot
    # make the child mkdir/write outside the store it was pointed at.
    data_root = Path(data_dir) if str(data_dir or "").strip() else DATA_DIR
    try:
        out_dir = safe_join(
            data_root, out_dir.expanduser().resolve(), allow_absolute=True
        )
    except PathContainmentError as exc:
        raise ValueError(f"backtests dir escapes data root: {out_dir}") from exc

    if not _plain_bar_modeling_resolution(job.modeling_resolution, job.timeframes[0]):
        raise JobSpecError(
            "viewer job dispatch requires plain-bar modeling_resolution; "
            f"got {job.modeling_resolution!r} for {job.timeframes[0]}"
        )
    check_backtest_data_gaps(
        symbols=list(job.symbols),
        timeframe=job.timeframes[0],
        start=job.range.start.isoformat(),
        end=job.range.end.isoformat(),
        data_dir=data_root,
        modeling_resolution=job.modeling_resolution,
    )

    work_dir = Path(tempfile.mkdtemp(prefix="runner-job-viewer-"))
    progress = emit_progress_stdout if progress_stdout else None
    try:
        job_result = run_job(
            spec,
            work_dir,
            data_dir=data_dir,
            strategies_dir=strategies_dir,
            progress_callback=progress,
            keep_indicators=keep_indicators,
        )

        result = BacktestResult.load(job_result.result_path)
        # Same persisted-artifact rules as ``runner.cli cmd_run``: indicator
        # arrays and per-bar equity are saved only when asked for.
        if not keep_indicators:
            result.indicators = []
        apply_equity_resolution(result, equity_resolution)
        out_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name) or "backtest"
        output_path = safe_join(out_dir, f"{safe_name}_{timestamp}.trades.json")
        # The store owns the artifact+SQLite pair, so this child writes it the
        # same way ``runner.cli cmd_run`` does: artifact first, then the row.
        # A SQLite failure (most plausibly a lock held by the viewer process
        # that dispatched us) is best-effort — the artifact is on disk and the
        # viewer's run task imports the row on the finish path — so the typed
        # error is caught and warned about rather than failing a run that
        # succeeded.
        try:
            _backtest_store.save(result, path=output_path)
        except _backtest_store.BacktestSqlitePersistError as exc:
            logger.warning("Could not persist backtest to SQLite: %s", exc, exc_info=True)
        logger.info("Saved to: %s", output_path)
        if progress_stdout:
            emit_progress_stdout(100.0, f"Completed - {len(result.trades)} trades found")
        return output_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m runner.job_viewer",
        description="Run one viewer job spec and persist the viewer contract.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="Run a single-job spec for the viewer")
    run_p.add_argument("--spec", required=True, help="Path to the job spec JSON")
    run_p.add_argument(
        "--name",
        required=True,
        help="Strategy name used in the *.trades.json filename",
    )
    run_p.add_argument("--data-dir", default="", help="OHLCV store root override")
    run_p.add_argument(
        "--backtests-dir",
        default=str(BACKTESTS_DIR),
        help="Directory the *.trades.json artifact is written to",
    )
    run_p.add_argument(
        "--strategies-dir",
        default=str(DEFAULT_STRATEGIES_DIR),
        help="Strategy registry root (must match the viewer's STRATEGIES_DIR)",
    )
    run_p.add_argument(
        "--progress-stdout",
        action="store_true",
        help="Emit progress updates on stdout as PROGRESS:<percent>:<message>",
    )
    run_p.add_argument(
        "--equity-resolution",
        choices=EQUITY_RESOLUTIONS,
        default="daily",
        help="Equity curve points to save: one per UTC day (default) or every bar",
    )
    run_p.add_argument(
        "--keep-indicators", action="store_true", help="Save indicator arrays"
    )
    return parser


def _cleanup_spec_file(spec_path: str | Path) -> None:
    """Delete the viewer's ``delete=False`` temp spec after it was loaded.

    ``--spec`` is a CLI argument, so the delete target is rebuilt through
    ``safe_join`` under the temp dir and only removed when it IS the
    viewer-named file the caller pointed at — never an arbitrary path
    (S8707).
    """
    spec_file = Path(spec_path)
    name = spec_file.name
    if not (name.startswith("viewer-job-") and name.endswith(".job.json")):
        return
    temp_root = Path(tempfile.gettempdir()).resolve()
    try:
        confined = safe_join(temp_root, name)
    except PathContainmentError:
        return
    if spec_file.resolve() != confined.resolve():
        return
    confined.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "run":
        try:
            run_spec_backtest(
                args.spec,
                name=args.name,
                data_dir=args.data_dir,
                backtests_dir=args.backtests_dir,
                strategies_dir=args.strategies_dir,
                progress_stdout=bool(args.progress_stdout),
                equity_resolution=args.equity_resolution,
                keep_indicators=args.keep_indicators,
            )
        finally:
            _cleanup_spec_file(args.spec)
        return 0
    return 2


if __name__ == "__main__":
    resume_without_loaded_objects()
    sys.exit(main())

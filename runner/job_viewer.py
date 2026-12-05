"""Viewer backtest dispatch through the job-spec path (#556).

``viewer.main.run_backtest`` (``POST /api/backtests/run``) used to shell out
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
outside the registry tree, and spec-field values ``JobSpec`` validation
rejects. The gate NEVER weakens a request into a different run: when in
doubt it declines and the legacy path preserves today's behaviour,
including today's error surface.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from runner import job as _job
from runner.engines._shared import frame_has_ask_side
from runner.job import JobSpec, JobSpecError, expand_jobs, load_spec, run_job
from shared import ohlcv_store
from shared.constants import DATA_DIR
from shared.database import save_result_to_sqlite
from shared.logging import get_logger
from shared.models import BacktestResult, StrategyType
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
#: ``viewer.main`` scans for backtest artifacts. The viewer passes its own
#: ``BACKTESTS_DIR`` explicitly so a child resolving a different ``DATA_DIR``
#: cannot scatter results outside the tree the UI reads.
BACKTESTS_DIR = DATA_DIR / "backtests"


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
    except Exception:  # JobSpecError and friends -> inexpressible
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
    except Exception:  # malformed store -> let the legacy path report it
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
    except Exception:
        return None
    return source, sha, entry


def _frame_is_two_sided(entry: Any, start: str, end: str) -> bool:
    """Mirror ``run_job``'s ``fills: bid_ask`` probe on the same window."""
    try:
        frame = ohlcv_store.read_frame(entry, start=start, end=end)
    except Exception:
        return False
    return bool(frame.empty) or frame_has_ask_side(frame)


def viewer_job_spec(
    *,
    strategy_path: Path | str,
    engine: str,
    symbols: list[str],
    timeframe: str,
    start: str,
    end: str,
    capital: float,
    risk_per_trade_pct: float | None,
    max_position_pct: float | None,
    max_leverage: float | None,
    modeling_resolution: str,
    parameters: dict[str, Any],
    data_dir: str | Path = "",
    strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR,
    data_source: str = "",
) -> JobSpec | None:
    """The ``JobSpec`` for a viewer ``BacktestRunRequest``, or ``None``.

    ``None`` means "not spec-expressible": the caller keeps the legacy
    ``runner.cli run`` subprocess. Every check here fails CLOSED toward the
    legacy path — the spec is only emitted when the job path is provably the
    same run the flags would have produced.
    """
    # engine: only the platform's native engine maps onto spec engine
    # "platform"; lean/pynecore are frozen and stay on the legacy command.
    if str(engine or "").strip().casefold() != "native":
        return None
    # data_source: ``runner.cli run`` has no --data-source flag (the viewer's
    # flag is a pre-existing dead end), so a filtered request can never be
    # expressed — keep today's behaviour, error surface included.
    if str(data_source or "").strip():
        return None
    # Single symbol only: a spec expands symbols into SEPARATE single-symbol
    # jobs, each with its own capital — not the shared-capital multi-symbol
    # run the viewer's --symbols list means.
    clean_symbols = [str(s).strip() for s in symbols or [] if str(s).strip()]
    if len(clean_symbols) != 1:
        return None
    symbol = clean_symbols[0]
    # The spec range is mandatory; empty start/end means the legacy path's
    # auto-detection, which the spec cannot express.
    start_text = str(start or "").strip()
    end_text = str(end or "").strip()
    if not start_text or not end_text:
        return None
    try:
        date.fromisoformat(start_text)
        date.fromisoformat(end_text)
    except ValueError:
        return None

    strategies_root = Path(strategies_dir)
    registry = _registry_strategy(Path(strategy_path), strategies_root)
    if registry is None:
        return None
    slug, _resolved = registry

    data_root = Path(data_dir) if str(data_dir or "").strip() else DATA_DIR
    pinned = _pinned_source(data_root, symbol, timeframe)
    if pinned is None:
        return None
    source, sha, entry = pinned
    if not _frame_is_two_sided(entry, start_text, end_text):
        return None

    payload: dict[str, Any] = {
        "version": 1,
        "strategy": slug,
        "engine": "platform",
        "params": dict(parameters or {}),
        "symbols": [symbol],
        "timeframes": [timeframe],
        "range": {"from": start_text, "to": end_text},
        "data": {"source": source, "manifest_sha": sha},
        "fills": "bid_ask",
        "initial_capital": float(capital),
        "modeling_resolution": str(modeling_resolution or "open_close"),
    }
    if risk_per_trade_pct is not None:
        payload["risk_per_trade_pct"] = risk_per_trade_pct
    if max_position_pct is not None:
        payload["max_position_exposure_pct"] = max_position_pct
    if max_leverage is not None:
        payload["max_leverage"] = max_leverage

    try:
        return JobSpec.model_validate(payload)
    except Exception:  # ValidationError and friends -> legacy path
        return None


def _progress_stdout_line(percent: float, message: str) -> None:
    print(f"PROGRESS:{percent:.2f}:{message}", flush=True)


def run_spec_backtest(
    spec_path: str | Path,
    *,
    name: str,
    data_dir: str | Path = "",
    backtests_dir: str | Path | None = None,
    strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR,
    progress_stdout: bool = False,
) -> Path:
    """Run one viewer job spec and persist the ``runner.cli run`` contract.

    Returns the ``*.trades.json`` path that was written and announced with
    ``Saved to:``. Raises whatever ``run_job``/persistence raises — the
    viewer's task wrapper records the failure exactly like a non-zero CLI
    exit.
    """
    spec = load_spec(spec_path)
    if not spec.is_single_job:
        raise JobSpecError(
            "viewer job dispatch requires a spec that expands to exactly "
            f"one job; this spec expands to {len(expand_jobs(spec))}"
        )
    work_dir = Path(tempfile.mkdtemp(prefix="runner-job-viewer-"))
    progress = _progress_stdout_line if progress_stdout else None
    job_result = run_job(
        spec,
        work_dir,
        data_dir=data_dir,
        strategies_dir=strategies_dir,
        progress_callback=progress,
    )

    result = BacktestResult.load(job_result.result_path)
    # Same persisted-artifact rule as ``runner.cli cmd_run``: indicator
    # arrays never reach the viewer's trades.json.
    result.indicators = []
    out_dir = Path(backtests_dir) if backtests_dir else BACKTESTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name) or "backtest"
    output_path = out_dir / f"{safe_name}_{timestamp}.trades.json"
    result.save(output_path)
    try:
        save_result_to_sqlite(result)
    except Exception as exc:  # except-kind: best-effort - SQLite persist is best-effort
        logger.warning("Could not persist backtest to SQLite: %s", exc, exc_info=True)
    logger.info("Saved to: %s", output_path)
    if progress_stdout:
        _progress_stdout_line(100.0, f"Completed - {len(result.trades)} trades found")
    return output_path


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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "run":
        run_spec_backtest(
            args.spec,
            name=args.name,
            data_dir=args.data_dir,
            backtests_dir=args.backtests_dir,
            strategies_dir=args.strategies_dir,
            progress_stdout=bool(args.progress_stdout),
        )
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())

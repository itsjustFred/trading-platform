"""Differential harness: legacy backtest entry points vs ``runner.job.run_job`` (#556).

#556 requires results to stay byte-identical where nothing should change. The
synthetic differentials live next to the builder (``tests/test_run_request.py``);
this module lets the same comparison run on a *golden* slice
(``strategies/<name>/reference/native_golden.json``), so the dataset-backed
``tests/strategies/test_native_golden_entrypoints.py`` and its offline proof
(``tests/test_native_golden_entrypoints.py``) share one implementation.

Each ``*_outputs`` function builds the run the way that entry point does, with
no knob copied from ``run_job`` that the entry point could not express itself:

- :func:`cli_outputs` drives the real ``runner.cli`` ``run`` subcommand
  (argparse → ``cmd_run`` → ``build_backtest_config`` → engine);
- :func:`grid_cell_outputs` drives ``runner.backtest_grid.run_one_backtest``
  in-process for one cell;
- :func:`run_job_outputs` is the reference (``scripts.generate_native_goldens
  .run_golden``, i.e. exactly what the golden test pins).

TODO(#589): grid cells are not routed through ``run_job`` on main yet, so the
grid cell is compared with the single (legacy) in-process branch. When #589
lands, run the cell once forced down the legacy branch and once routed.
TODO(#648): compare an optimizer/walk-forward window with
``runner/job_trials.py::route_window_config`` disabled vs enabled once #648 is
on main (the module does not exist there yet).

Two legitimate differences are normalised, nothing else:

- ``data.source``: neither ``runner.cli run`` nor a grid cell takes a source,
  they let the store resolve the dataset for the symbol/timeframe, while
  ``run_job`` pins ``data.source`` explicitly. The data root of a golden run
  holds exactly one source, so both read the same bars; nothing is rewritten
  for this, it is just not passed.
- ``price_basis`` is a ``run_job``-only stats key (``_record_price_basis``
  copies the engine's realized fill basis out of ``meta.data`` into stats), so
  a legacy path must report a *subset* of ``run_job``'s stat keys whose only
  extra key is ``price_basis``.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from runner import backtest_grid, cli
from runner.job import JobSpec, resolve_strategy_path
from scripts import generate_native_goldens as gen

#: Stats keys only ``run_job`` writes (see module docstring).
RUN_JOB_ONLY_STATS_KEYS = frozenset({"price_basis"})

_TRADE_FIELDS = (
    "id",
    "symbol",
    "direction",
    "entry_time",
    "entry_price",
    "quantity",
    "pnl",
    "net_pnl",
    "fees",
)
_EXIT_FIELDS = ("time", "price", "quantity", "pnl", "reason")


@dataclass(frozen=True)
class RunOutputs:
    """The persisted ``trades`` and ``stats`` of one run, as parsed JSON."""

    trades: list[dict[str, Any]]
    stats: dict[str, Any]


class UnsupportedGoldenError(AssertionError):
    """A golden declares a knob the legacy entry point cannot express.

    Raised (not skipped) so a golden that grows e.g. ``warmup_start`` forces a
    conscious decision here instead of silently dropping the comparison.
    """


def _outputs_from_saved_result(path: Path) -> RunOutputs:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return RunOutputs(trades=payload["trades"], stats=payload["stats"])


def run_job_outputs(
    golden: dict[str, Any],
    data_root: str | Path,
    strategies_dir: str | Path,
) -> RunOutputs:
    """The reference: ``run_job`` on the golden's spec (what the golden pins)."""
    outputs = gen.run_golden(golden, data_root, strategies_dir=strategies_dir)
    return RunOutputs(trades=outputs["trades"], stats=outputs["stats"])


def _require_expressible(spec: JobSpec, entry_point: str, *, forbidden: tuple[str, ...]) -> None:
    unsupported = [name for name in forbidden if getattr(spec, name)]
    if unsupported:
        raise UnsupportedGoldenError(
            f"golden uses {unsupported} which `{entry_point}` cannot express; "
            "extend tests/helpers/entrypoint_differential.py deliberately "
            "rather than dropping the comparison"
        )


def _cost_params(spec: JobSpec) -> dict[str, Any]:
    """Fee/slippage declarations as the engine-parameter keys the CLI emits."""
    params: dict[str, Any] = {}
    fees = spec.fees
    if fees == "zero":
        params["fees"] = "zero"
    elif isinstance(fees, dict):
        if fees.get("rate") is not None:
            params["fee_rate"] = float(fees["rate"])
        if fees.get("flat_per_trade") is not None:
            params["fee_flat_per_trade"] = float(fees["flat_per_trade"])
    elif fees is not None:
        raise UnsupportedGoldenError(f"unsupported fees declaration {fees!r}")
    if spec.slippage is not None:
        params["slippage"] = spec.slippage
    if spec.slippage_bps is not None:
        params["slippage_bps"] = float(spec.slippage_bps)
    if spec.slippage_default_bps is not None:
        params["slippage_default_bps"] = float(spec.slippage_default_bps)
    return params


def _cli_argv(
    spec: JobSpec, strategy_path: Path, data_root: Path, output: Path
) -> list[str]:
    job = spec
    argv = [
        "run",
        "--engine", "native",
        "--strategy", str(strategy_path),
        "--symbols", job.symbols[0],
        "--timeframe", job.timeframes[0],
        "--start", job.range.start.isoformat(),
        "--end", job.range.end.isoformat(),
        "--capital", repr(float(job.initial_capital)),
        "--intrabar-resolution", job.modeling_resolution,
        "--data-dir", str(data_root),
        "--output", str(output),
        "--skip-sqlite",
    ]
    params = dict(job.params) if isinstance(job.params, dict) else {}
    if params:
        argv += ["--params", json.dumps(params)]
    for flag, value in (
        ("--risk-pct", job.risk_per_trade_pct),
        ("--max-position-exposure-pct", job.max_position_exposure_pct),
        ("--max-leverage", job.max_leverage),
        ("--slippage-bps", job.slippage_bps),
        ("--slippage-default-bps", job.slippage_default_bps),
    ):
        if value is not None:
            argv += [flag, repr(float(value))]
    if job.signal_exit_fill is not None:
        argv += ["--signal-exit-fill", job.signal_exit_fill]
    if job.slippage is not None:
        argv += ["--slippage", job.slippage]
    if job.rules is not None:
        # #431: ``runner.cli run --rules`` takes the rule set as JSON.
        argv += ["--rules", job.rules.model_dump_json()]
    if job.fees == "zero":
        argv.append("--fees-zero")
    elif isinstance(job.fees, dict):
        if job.fees.get("rate") is not None:
            argv += ["--fee-rate", repr(float(job.fees["rate"]))]
        if job.fees.get("flat_per_trade") is not None:
            argv += ["--fee-flat-per-trade", repr(float(job.fees["flat_per_trade"]))]
    return argv


def cli_outputs(
    golden: dict[str, Any],
    data_root: str | Path,
    strategies_dir: str | Path,
    work_dir: Path,
) -> RunOutputs:
    """``python -m runner.cli run …`` for the golden's spec, in process."""
    spec = gen.job_spec_for_golden(golden, data_root)
    _require_expressible(spec, "runner.cli run", forbidden=("warmup_start",))
    strategy_path = resolve_strategy_path(spec.strategy, strategies_dir)
    output = work_dir / "cli_run.trades.json"
    args = cli.build_parser().parse_args(
        _cli_argv(spec, strategy_path, Path(data_root), output)
    )
    # The data is already on disk; never let a missing-data auto-download run
    # from a test.
    with mock.patch.object(cli, "ensure_backtest_data", return_value=[]):
        cli.cmd_run(args)
    return _outputs_from_saved_result(output)


def grid_cell_outputs(
    golden: dict[str, Any],
    data_root: str | Path,
    strategies_dir: str | Path,
    work_dir: Path,
) -> RunOutputs:
    """One ``runner.backtest_grid`` cell for the golden's spec, in process.

    A grid cell has no fee/slippage flags: cost declarations travel inside the
    cell's ``params`` (merged over strategy defaults like the CLI does).
    """
    spec = gen.job_spec_for_golden(golden, data_root)
    _require_expressible(
        spec,
        "runner.backtest_grid cell",
        forbidden=("warmup_start", "signal_exit_fill"),
    )
    strategy_path = resolve_strategy_path(spec.strategy, strategies_dir)
    params = {
        **(dict(spec.params) if isinstance(spec.params, dict) else {}),
        **_cost_params(spec),
    }
    with mock.patch.object(backtest_grid, "ensure_backtest_data", return_value=[]):
        cell = backtest_grid.run_one_backtest(
            strategy=str(strategy_path),
            symbol=spec.symbols[0],
            timeframe=spec.timeframes[0],
            start=spec.range.start.isoformat(),
            end=spec.range.end.isoformat(),
            engine="native",
            capital=float(spec.initial_capital),
            risk_pct=spec.risk_per_trade_pct,
            max_position_exposure_pct=spec.max_position_exposure_pct,
            max_leverage=spec.max_leverage,
            intrabar_resolution=spec.modeling_resolution,
            params=params,
            output_dir=work_dir,
            data_dir=str(data_root),
            timeout_seconds=0,
            skip_existing=False,
            use_subprocess=False,
            save_sqlite=False,
            rules=spec.rules,
        )
    if cell.get("status") != "ok":
        raise AssertionError(f"grid cell did not complete: {cell.get('error')}")
    return _outputs_from_saved_result(Path(cell["output"]))


def _same_number(left: Any, right: Any) -> bool:
    """Exact equality, with NaN == NaN (a pinned NaN must not read as drift)."""
    if isinstance(left, float) and isinstance(right, float):
        return left == right or (math.isnan(left) and math.isnan(right))
    return bool(left == right)


def _trade_view(trade: dict[str, Any]) -> dict[str, Any]:
    view: dict[str, Any] = {name: trade.get(name) for name in _TRADE_FIELDS}
    view["exits"] = [
        {name: leg.get(name) for name in _EXIT_FIELDS}
        for leg in trade.get("exits") or []
    ]
    return view


def trade_differences(
    legacy: list[dict[str, Any]], reference: list[dict[str, Any]]
) -> list[str]:
    """Field-by-field, exact differences between two trade lists."""
    if len(legacy) != len(reference):
        return [f"trade count: legacy {len(legacy)} != run_job {len(reference)}"]
    problems: list[str] = []
    for index, (left, right) in enumerate(zip(legacy, reference, strict=True)):
        left_view, right_view = _trade_view(left), _trade_view(right)
        for name in (*_TRADE_FIELDS, "exits"):
            lv, rv = left_view[name], right_view[name]
            if name == "exits":
                same = len(lv) == len(rv) and all(
                    _same_number(a[f], b[f])
                    for a, b in zip(lv, rv, strict=True)
                    for f in _EXIT_FIELDS
                )
            else:
                same = _same_number(lv, rv)
            if not same:
                problems.append(
                    f"trade[{index}].{name}: legacy {lv!r} != run_job {rv!r}"
                )
    return problems


def stats_differences(legacy: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    """Differences over the stat keys the legacy path reports."""
    problems: list[str] = []
    extra = (set(reference) - set(legacy)) - RUN_JOB_ONLY_STATS_KEYS
    if extra:
        problems.append(f"stats keys only in run_job: {sorted(extra)}")
    for key in sorted(legacy):
        if key not in reference:
            problems.append(f"stats key {key!r} missing from run_job")
        elif json.dumps(legacy[key], sort_keys=True) != json.dumps(
            reference[key], sort_keys=True
        ):
            problems.append(
                f"stats[{key!r}]: legacy {legacy[key]!r} != run_job {reference[key]!r}"
            )
    return problems


def differences(legacy: RunOutputs, reference: RunOutputs) -> list[str]:
    return [
        *trade_differences(legacy.trades, reference.trades),
        *stats_differences(legacy.stats, reference.stats),
    ]


#: Entry-point name -> runner, in the order the dataset test parametrizes them.
ENTRY_POINTS: dict[str, Callable[[dict[str, Any], str | Path, str | Path, Path], RunOutputs]] = {
    "cli_run": cli_outputs,
    "grid_cell": grid_cell_outputs,
}


def assert_entry_point_matches_run_job(
    entry_point: str,
    golden: dict[str, Any],
    data_root: str | Path,
    strategies_dir: str | Path,
    work_dir: Path,
) -> RunOutputs:
    """Run ``entry_point`` and ``run_job`` on ``golden`` and require identical output.

    Also requires at least one trade: an empty-vs-empty comparison proves
    nothing. Returns the reference outputs for further assertions.
    """
    reference = run_job_outputs(golden, data_root, strategies_dir)
    legacy = ENTRY_POINTS[entry_point](golden, data_root, strategies_dir, work_dir)
    problems = differences(legacy, reference)
    if problems:
        shown = "\n  ".join(problems[:20])
        raise AssertionError(
            f"{entry_point} diverges from run_job "
            f"({len(problems)} difference(s)):\n  {shown}"
        )
    if not reference.trades:
        raise AssertionError(
            f"{entry_point}: run_job produced no trades, the differential "
            "compared nothing"
        )
    return reference
